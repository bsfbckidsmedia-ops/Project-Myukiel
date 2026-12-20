import os
import sys
import json
import sqlite3
import asyncio
import base64
import threading
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dotenv import load_dotenv

import aiohttp
import pyotp

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
VRCHAT_USERNAME = os.getenv("VRCHAT_USERNAME")
VRCHAT_PASSWORD = os.getenv("VRCHAT_PASSWORD")
VRCHAT_TOTP_SECRET = os.getenv("VRCHAT_TOTP_SECRET")
BOT_NAME = os.getenv("BOT_NAME", "Angel Vision")
DB_FILE = os.getenv("DB_FILE", "angel_vision.db")

def _load_vrchat_groups():
    """Configured VRChat groups: VRCHAT_GROUP_ID (+_NAME), VRCHAT_GROUP_ID_2/3 (+_NAME_2/3)."""
    groups = []
    gid = os.getenv("VRCHAT_GROUP_ID")
    if gid:
        groups.append({"id": gid, "name": os.getenv("VRCHAT_GROUP_NAME", "Angel Hoppous")})
    for i in (2, 3):
        gid = os.getenv(f"VRCHAT_GROUP_ID_{i}")
        if gid:
            groups.append({"id": gid, "name": os.getenv(f"VRCHAT_GROUP_NAME_{i}", f"VRChat Group {i}")})
    return groups

VRCHAT_GROUPS = _load_vrchat_groups()
VRCHAT_GROUP_ID = VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else None  # primary group (bans, legacy refs)
VRCHAT_AUTH_COOKIE = os.getenv("VRCHAT_AUTH_COOKIE")
VRCHAT_TFA_COOKIE = os.getenv("VRCHAT_TFA_COOKIE")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")

# FORCE_SYNC_COMMANDS: Set to True ONLY when you add new commands or alter descriptions.
# Leave as False during normal reboots to prevent Discord API rate-limiting blocks.
FORCE_SYNC_COMMANDS = True

# ----------------- SQL DATABASE MANAGEMENT -----------------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 1. Server settings table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS server_settings (
            guild_id TEXT PRIMARY KEY,
            notification_channel_id TEXT
        )
    ''')
    
    # 2. Member ledger table
    # If a legacy VRChat-sync members table exists (vrc_user_id schema), preserve it aside
    existing_tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "members" in existing_tables:
        member_cols = {row[1] for row in cursor.execute("PRAGMA table_info(members)")}
        if "vrc_user_id" in member_cols:
            cursor.execute("ALTER TABLE members RENAME TO members_vrc_legacy")
            print("Legacy VRChat members table preserved as 'members_vrc_legacy'.")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS members (
            discord_id TEXT PRIMARY KEY,
            username TEXT,
            display_name TEXT,
            top_role TEXT,
            status TEXT,
            last_synced TEXT
        )
    ''')
    
    # 3. NEW: Server analytics timeline logs
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS server_analytics (
            timestamp TEXT PRIMARY KEY,
            guild_id TEXT,
            total_members INTEGER,
            online_count INTEGER,
            voice_count INTEGER
        )
    ''')
    
    # 4. Authorized users roster
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS authorized_users (
            user_id TEXT PRIMARY KEY,
            added_at TEXT
        )
    ''')
    
    # 5. Runtime feature toggles
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('background_sync', 'true')
    ''')
    
    # 6. Cross-server announcement relay webhooks (one per source guild)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS announcement_relays (
            guild_id TEXT PRIMARY KEY,
            webhook_url TEXT
        )
    ''')
    
    # 7. VRChat group roster history (multi-group: keyed by group_id + user_id)
    vrc_tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "vrc_members" in vrc_tables:
        vrc_existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(vrc_members)")}
        if "group_id" not in vrc_existing_cols:
            # Pre-multi-group schema (user_id PRIMARY KEY) — preserve rows under the primary group
            cursor.execute("ALTER TABLE vrc_members RENAME TO vrc_members_pre_group")
            vrc_tables.discard("vrc_members")
            vrc_tables.add("vrc_members_pre_group")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vrc_members (
            group_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            display_name TEXT,
            status TEXT,
            first_seen TEXT,
            last_synced TEXT,
            is_member INTEGER DEFAULT 1,
            vrc_joined_at TEXT,
            last_post_read_at TEXT,
            subscribed_announcements INTEGER DEFAULT 0,
            subscribed_events INTEGER DEFAULT 0,
            PRIMARY KEY (group_id, user_id)
        )
    ''')
    if "vrc_members_pre_group" in vrc_tables:
        primary_gid = VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else ""
        cursor.execute('''
            INSERT INTO vrc_members (group_id, user_id, display_name, status, first_seen, last_synced,
                                     is_member, vrc_joined_at, last_post_read_at,
                                     subscribed_announcements, subscribed_events)
            SELECT ?, user_id, display_name, status, first_seen, last_synced, is_member,
                   vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events
            FROM vrc_members_pre_group
        ''', (primary_gid,))
        cursor.execute("DROP TABLE vrc_members_pre_group")
    # 8. Moderation ban ledger (Discord + VRChat, timed bans)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id TEXT,
            discord_name TEXT,
            vrc_user_id TEXT,
            vrc_name TEXT,
            reason TEXT,
            banned_by TEXT,
            banned_at INTEGER,
            expires_at INTEGER,
            active INTEGER DEFAULT 1
        )
    ''')
    # 9. Manual Discord user blacklist (blocks all bot commands, no expiry)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS discord_blacklist (
            user_id TEXT PRIMARY KEY,
            username TEXT,
            reason TEXT,
            added_by TEXT,
            added_at TEXT
        )
    ''')
    # 10. Manual VRChat user blacklist (flags roster/find, aids moderation)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vrc_blacklist (
            user_id TEXT PRIMARY KEY,
            display_name TEXT,
            reason TEXT,
            added_by TEXT,
            added_at TEXT
        )
    ''')
    # 11. VRChat bot/suspect flags (dashboard + heuristics)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vrc_flags (
            user_id TEXT PRIMARY KEY,
            display_name TEXT,
            reason TEXT,
            flagged_by TEXT,
            created_at TEXT,
            auto INTEGER DEFAULT 0
        )
    ''')
    # 12. Predetermined malicious VRChat group watchlist
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS malicious_groups (
            group_id TEXT PRIMARY KEY,
            group_name TEXT,
            reason TEXT,
            added_by TEXT,
            added_at TEXT
        )
    ''')
    # Migrate older vrc_members tables missing engagement columns
    vrc_cols = {row[1] for row in cursor.execute("PRAGMA table_info(vrc_members)")}
    for col, col_type in [
        ("vrc_joined_at", "TEXT"),
        ("last_post_read_at", "TEXT"),
        ("subscribed_announcements", "INTEGER DEFAULT 0"),
        ("subscribed_events", "INTEGER DEFAULT 0"),
    ]:
        if col not in vrc_cols:
            cursor.execute(f"ALTER TABLE vrc_members ADD COLUMN {col} {col_type}")
    conn.commit()
    conn.close()
    print("Database tables checked/initialized successfully.")

def set_notification_channel(guild_id: int, channel_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO server_settings (guild_id, notification_channel_id)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET notification_channel_id = excluded.notification_channel_id
    ''', (str(guild_id), str(channel_id)))
    conn.commit()
    conn.close()

def get_notification_channel(guild_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT notification_channel_id FROM server_settings WHERE guild_id = ?', (str(guild_id),))
    row = cursor.fetchone()
    conn.close()
    return int(row[0]) if row else None

def sync_discord_member_to_db(discord_id: str, username: str, display_name: str, top_role: str, status: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO members (discord_id, username, display_name, top_role, status, last_synced)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(discord_id) DO UPDATE SET 
            username = excluded.username,
            display_name = excluded.display_name,
            top_role = excluded.top_role,
            status = excluded.status,
            last_synced = excluded.last_synced
    ''', (discord_id, username, display_name, top_role, status, now))
    conn.commit()
    conn.close()

def log_server_analytics(guild_id: str, total: int, online: int, voice: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO server_analytics (timestamp, guild_id, total_members, online_count, voice_count)
        VALUES (?, ?, ?, ?, ?)
    ''', (now, guild_id, total, online, voice))
    conn.commit()
    conn.close()

def get_latest_analytics(guild_id: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT total_members, online_count, voice_count, timestamp 
        FROM server_analytics 
        WHERE guild_id = ? 
        ORDER BY timestamp DESC LIMIT 1
    ''', (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return row


# ----------------- AUTHORIZED USERS ROSTER -----------------
def is_authorized_user(user_id: int) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM authorized_users WHERE user_id = ?', (str(user_id),))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_authorized_user(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO authorized_users (user_id, added_at)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO NOTHING
    ''', (str(user_id), now))
    conn.commit()
    conn.close()

def remove_authorized_user(user_id: int) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM authorized_users WHERE user_id = ?', (str(user_id),))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed

def get_authorized_users():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id FROM authorized_users ORDER BY added_at')
    rows = cursor.fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


# ----------------- MODERATION BANS -----------------
def is_banned(discord_id) -> bool:
    """True if the user has an active, unexpired ban record."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT 1 FROM bans
        WHERE discord_id = ? AND active = 1 AND expires_at > ?
        LIMIT 1
    ''', (str(discord_id), int(datetime.now(timezone.utc).timestamp())))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_ban(discord_id: str, discord_name: str, reason: str, banned_by: str,
            days: int, vrc_user_id: str = "", vrc_name: str = "") -> int:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = int(datetime.now(timezone.utc).timestamp())
    cursor.execute('''
        INSERT INTO bans (discord_id, discord_name, vrc_user_id, vrc_name, reason,
                          banned_by, banned_at, expires_at, active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
    ''', (str(discord_id), discord_name, vrc_user_id, vrc_name, reason,
          str(banned_by), now, now + days * 86400))
    ban_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return ban_id

def get_active_bans():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE active = 1 ORDER BY expires_at')
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_ban_by_discord_id(discord_id) -> dict | None:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE discord_id = ? AND active = 1 ORDER BY id DESC LIMIT 1',
                   (str(discord_id),))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    keys = ["id", "discord_id", "discord_name", "vrc_user_id", "vrc_name",
            "reason", "banned_by", "banned_at", "expires_at", "active"]
    return dict(zip(keys, row))

def get_expired_bans():
    now = int(datetime.now(timezone.utc).timestamp())
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE active = 1 AND expires_at <= ?', (now,))
    rows = cursor.fetchall()
    conn.close()
    keys = ["id", "discord_id", "discord_name", "vrc_user_id", "vrc_name",
            "reason", "banned_by", "banned_at", "expires_at", "active"]
    return [dict(zip(keys, r)) for r in rows]

def deactivate_ban(ban_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('UPDATE bans SET active = 0 WHERE id = ?', (ban_id,))
    conn.commit()
    conn.close()

def find_vrc_member_by_name(query: str):
    """Best-effort match of a Discord display name against the VRChat roster cache."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT user_id, display_name FROM vrc_members
        WHERE is_member = 1 AND (display_name LIKE ? OR display_name = ?)
        ORDER BY display_name LIMIT 5
    ''', (f"%{query}%", query))
    rows = cursor.fetchall()
    conn.close()
    return rows


# ----------------- MANUAL BLACKLISTS -----------------
def is_discord_blacklisted(discord_id) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM discord_blacklist WHERE user_id = ?', (str(discord_id),))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_discord_blacklist(discord_id, username: str, reason: str, added_by: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO discord_blacklist (user_id, username, reason, added_by, added_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET username = excluded.username,
            reason = excluded.reason, added_by = excluded.added_by, added_at = excluded.added_at
    ''', (str(discord_id), username, reason, str(added_by), now))
    conn.commit()
    conn.close()

def remove_discord_blacklist(discord_id) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM discord_blacklist WHERE user_id = ?', (str(discord_id),))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed

def get_discord_blacklist():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id, username, reason, added_by, added_at FROM discord_blacklist ORDER BY added_at DESC')
    rows = cursor.fetchall()
    conn.close()
    return rows

def is_vrc_blacklisted(vrc_user_id: str) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM vrc_blacklist WHERE user_id = ?', (vrc_user_id,))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_vrc_blacklist(vrc_user_id: str, display_name: str, reason: str, added_by: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO vrc_blacklist (user_id, display_name, reason, added_by, added_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name,
            reason = excluded.reason, added_by = excluded.added_by, added_at = excluded.added_at
    ''', (vrc_user_id, display_name, reason, str(added_by), now))
    conn.commit()
    conn.close()

def remove_vrc_blacklist(vrc_user_id: str) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM vrc_blacklist WHERE user_id = ?', (vrc_user_id,))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed

def get_vrc_blacklist():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id, display_name, reason, added_by, added_at FROM vrc_blacklist ORDER BY added_at DESC')
    rows = cursor.fetchall()
    conn.close()
    return rows

def find_vrc_blacklist_by_name(query: str):
    """Look up a VRChat blacklist entry by display name fragment."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id, display_name FROM vrc_blacklist WHERE display_name LIKE ? LIMIT 5',
                   (f"%{query}%",))
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_vrc_flags():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id, display_name, reason, flagged_by, created_at, auto FROM vrc_flags ORDER BY created_at DESC')
    rows = cursor.fetchall()
    conn.close()
    return rows

def flag_vrc_user(user_id: str, display_name: str, reason: str, flagged_by: str = "dashboard", auto: bool = False):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO vrc_flags (user_id, display_name, reason, flagged_by, created_at, auto)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET display_name = excluded.display_name,
            reason = excluded.reason, flagged_by = excluded.flagged_by,
            created_at = excluded.created_at, auto = excluded.auto
    ''', (user_id, display_name, reason, flagged_by, now, int(auto)))
    conn.commit()
    conn.close()

def unflag_vrc_user(user_id: str) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM vrc_flags WHERE user_id = ?', (user_id,))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed


# ----------------- MALICIOUS GROUP WATCHLIST -----------------
def add_malicious_group(group_id: str, group_name: str, reason: str, added_by: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO malicious_groups (group_id, group_name, reason, added_by, added_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(group_id) DO UPDATE SET group_name = excluded.group_name,
            reason = excluded.reason, added_by = excluded.added_by, added_at = excluded.added_at
    ''', (group_id, group_name, reason, str(added_by), now))
    conn.commit()
    conn.close()

def remove_malicious_group(group_id: str) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM malicious_groups WHERE group_id = ?', (group_id,))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed

def get_malicious_groups():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT group_id, group_name, reason, added_by, added_at FROM malicious_groups ORDER BY added_at DESC')
    rows = cursor.fetchall()
    conn.close()
    return rows


# ----------------- SUSPECT BOT HEURISTICS -----------------
import re as _re

def suspect_reason(display_name: str, status: str = "") -> str:
    """Lightweight heuristics ported from Angel Vision's bot indicators.
    Returns a reason string if the name looks bot-like, else empty."""
    name = (display_name or "").strip()
    if not name:
        return ""
    reasons = []
    if _re.search(r"bot\b|_bot|bot_|robot|automated", name, _re.IGNORECASE):
        reasons.append("name contains 'bot'")
    # Long alphanumeric names with heavy digit content or camelCase alternation
    # are typical of generated/bot accounts
    if len(name) >= 16 and _re.fullmatch(r"[a-zA-Z0-9_.\-]+", name):
        digits = sum(c.isdigit() for c in name)
        if digits >= 4 or _re.search(r"[a-z][A-Z]", name):
            reasons.append("generated-looking name")
    if len(name) >= 20 and len(set(name.lower())) <= 8:
        reasons.append("low-entropy name")
    return "; ".join(reasons)


# ----------------- ANNOUNCEMENT RELAY -----------------
def set_relay_webhook(guild_id: int, webhook_url: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO announcement_relays (guild_id, webhook_url)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET webhook_url = excluded.webhook_url
    ''', (str(guild_id), webhook_url))
    conn.commit()
    conn.close()

def get_relay_webhook_url(guild_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT webhook_url FROM announcement_relays WHERE guild_id = ?', (str(guild_id),))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None


# ----------------- VRCHAT API -----------------
VRCHAT_API = "https://api.vrchat.cloud/api/1"
VRCHAT_UA = f"{BOT_NAME.replace(chr(39), '').replace(' ', '')}/1.0 (Discord bot; contact: server admin)"

def _vrchat_cookies() -> dict:
    """Return session cookies — env vars take priority, DB is the persistent fallback."""
    cookies = {}
    auth = VRCHAT_AUTH_COOKIE or get_setting("vrc_auth_cookie")
    tfa = VRCHAT_TFA_COOKIE or get_setting("vrc_tfa_cookie")
    if auth:
        cookies["auth"] = auth
    if tfa:
        cookies["twoFactorAuth"] = tfa
    return cookies

def _save_vrchat_cookies(cookies: dict):
    if cookies.get("auth"):
        set_setting("vrc_auth_cookie", cookies["auth"])
    if cookies.get("twoFactorAuth"):
        set_setting("vrc_tfa_cookie", cookies["twoFactorAuth"])

async def _vrchat_reauth(session: aiohttp.ClientSession) -> dict:
    """Full re-login: basic auth + TOTP 2FA verify. Requires VRCHAT_TOTP_SECRET."""
    if not all([VRCHAT_USERNAME, VRCHAT_PASSWORD]):
        raise RuntimeError("VRChat session expired and VRCHAT_USERNAME/VRCHAT_PASSWORD are not in .env — cannot auto re-auth.")
    if not VRCHAT_TOTP_SECRET:
        raise RuntimeError("VRChat session expired and VRCHAT_TOTP_SECRET is not set — cannot auto re-auth.")
    basic = "Basic " + base64.b64encode(
        f"{urllib.parse.quote(VRCHAT_USERNAME)}:{urllib.parse.quote(VRCHAT_PASSWORD)}".encode()
    ).decode()
    headers = {"Authorization": basic, "User-Agent": VRCHAT_UA}
    async with session.get(f"{VRCHAT_API}/auth/user", headers=headers) as r:
        data = await r.json()
        login_cookie = r.cookies.get("auth")
        if r.status != 200 or not login_cookie:
            raise RuntimeError(f"VRChat re-login failed ({r.status}): {str(data)[:200]}")
        rta = data.get("requiresTwoFactorAuth") or []
        if "totp" not in rta:
            raise RuntimeError(f"VRChat wants {rta} 2FA but only TOTP auto-auth is configured.")

    code = pyotp.TOTP(VRCHAT_TOTP_SECRET).now()
    async with session.post(
        f"{VRCHAT_API}/auth/twofactorauth/totp/verify",
        json={"code": code},
        headers={"User-Agent": VRCHAT_UA, "Content-Type": "application/json"},
        cookies={"auth": login_cookie.value},
    ) as r:
        body = await r.text()
        if r.status != 200:
            raise RuntimeError(f"VRChat TOTP verify failed ({r.status}): {body[:200]}")
        tfa = r.cookies.get("twoFactorAuth")
        if not tfa:
            raise RuntimeError("VRChat TOTP verified but no twoFactorAuth cookie returned.")
    cookies = {"auth": login_cookie.value, "twoFactorAuth": tfa.value}
    _save_vrchat_cookies(cookies)
    return cookies

async def fetch_vrchat_group_members(group_id: str = None):
    """Return list of {name, status} for every member of a VRChat group."""
    group_id = group_id or VRCHAT_GROUP_ID
    if not group_id or not _vrchat_cookies():
        raise RuntimeError("VRChat session not paired — set VRCHAT_AUTH_COOKIE (and VRCHAT_TFA_COOKIE) in .env, or VRCHAT_TOTP_SECRET for auto-auth.")
    cookies = _vrchat_cookies()
    members = []
    offset = 0
    reauthed = False
    async with aiohttp.ClientSession() as session:
        while True:
            async with session.get(
                f"{VRCHAT_API}/groups/{group_id}/members",
                params={"n": 100, "offset": offset},
                cookies=cookies,
                headers={"User-Agent": VRCHAT_UA},
            ) as r:
                if r.status == 401 and not reauthed:
                    reauthed = True
                    cookies = await _vrchat_reauth(session)
                    continue
                if r.status != 200:
                    body = await r.text()
                    if "Two-Factor" in body or "twoFactor" in body or r.status == 401:
                        raise RuntimeError("VRChat session expired — re-pair via _vrc_pair3.py or set VRCHAT_TOTP_SECRET.")
                    raise RuntimeError(f"VRChat API error ({r.status}): {body[:200]}")
                batch = await r.json()
            if not batch:
                break
            for m in batch:
                user = m.get("user") or {}
                uid = user.get("id") or ""
                # VRChat offset pagination drifts and returns duplicates — keep first occurrence per user
                if uid and any(x["id"] == uid for x in members):
                    continue
                members.append({
                    "id": user.get("id") or "",
                    "name": user.get("displayName") or user.get("username") or "Unknown",
                    "status": user.get("status") or "offline",
                    "vrc_joined_at": m.get("joinedAt"),
                    "last_post_read_at": m.get("lastPostReadAt"),
                    "sub_announce": bool(m.get("isSubscribedToAnnouncements")),
                    "sub_events": bool(m.get("isSubscribedToEventAnnouncements")),
                })
            if len(batch) < 100:
                break
            offset += 100
    return members

async def fetch_vrchat_self_id(group_id: str = None) -> str:
    """Return the VRChat user ID of the authenticated account (excluded from member lists)."""
    group_id = group_id or VRCHAT_GROUP_ID
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{VRCHAT_API}/groups/{group_id}",
            cookies=cookies,
            headers={"User-Agent": VRCHAT_UA},
        ) as r:
            if r.status != 200:
                return ""
            data = await r.json()
            return (data.get("myMember") or {}).get("userId") or ""


async def _vrchat_write(method: str, path: str, json_body: dict = None):
    """Authenticated VRChat write request with one automatic re-auth retry on 401.
    Returns (status_code, response_text)."""
    if not _vrchat_cookies():
        raise RuntimeError("VRChat session not configured.")
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        for attempt in range(2):
            headers = {"User-Agent": VRCHAT_UA}
            kwargs = {"cookies": cookies, "headers": headers}
            if json_body is not None:
                kwargs["json"] = json_body
                headers["Content-Type"] = "application/json"
            async with session.request(method, f"{VRCHAT_API}{path}", **kwargs) as r:
                if r.status == 401 and attempt == 0:
                    cookies = await _vrchat_reauth(session)
                    continue
                return r.status, await r.text()
    return 0, "request failed"

async def vrchat_ban_user(vrc_user_id: str, group_id: str = None):
    """Ban a user from a VRChat group. Returns (ok, detail)."""
    group_id = group_id or VRCHAT_GROUP_ID
    status, body = await _vrchat_write(
        "POST", f"/groups/{group_id}/bans", {"userId": vrc_user_id}
    )
    if status == 200:
        return True, "banned from VRChat group"
    if status == 400 and "already banned" in body.lower():
        return True, "already banned in VRChat"
    return False, f"VRChat ban failed ({status}): {body[:200]}"

async def vrchat_unban_user(vrc_user_id: str, group_id: str = None):
    """Remove a VRChat group ban. Returns (ok, detail)."""
    group_id = group_id or VRCHAT_GROUP_ID
    status, body = await _vrchat_write(
        "DELETE", f"/groups/{group_id}/bans/{vrc_user_id}"
    )
    if status == 200:
        return True, "unbanned from VRChat group"
    return False, f"VRChat unban failed ({status}): {body[:200]}"


async def _vrchat_get_json(path: str):
    """Authenticated VRChat GET with one automatic re-auth retry on 401.
    Returns (status_code, parsed_json_or_text)."""
    if not _vrchat_cookies():
        raise RuntimeError("VRChat session not configured.")
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        for attempt in range(2):
            async with session.get(
                f"{VRCHAT_API}{path}", cookies=cookies, headers={"User-Agent": VRCHAT_UA}
            ) as r:
                if r.status == 401 and attempt == 0:
                    cookies = await _vrchat_reauth(session)
                    continue
                try:
                    return r.status, await r.json()
                except Exception:
                    return r.status, await r.text()
    return 0, "request failed"

async def fetch_vrchat_user_groups(vrc_user_id: str):
    """Return list of {groupId, name} for every VRChat group a user belongs to."""
    status, data = await _vrchat_get_json(f"/users/{vrc_user_id}/groups")
    if status != 200 or not isinstance(data, list):
        raise RuntimeError(f"VRChat user-groups lookup failed ({status}): {str(data)[:200]}")
    return [{"groupId": g.get("groupId") or "", "name": g.get("name") or g.get("groupId") or "?"}
            for g in data]

async def search_vrchat_users(query: str, limit: int = 5):
    """Search VRChat users by name. Returns [{id, name}]."""
    from urllib.parse import quote
    status, data = await _vrchat_get_json(f"/users?search={quote(query)}&n={limit}&order=hot&sort=displayName")
    if status != 200 or not isinstance(data, list):
        return []
    return [{"id": u.get("id") or "", "name": u.get("displayName") or u.get("username") or "?"}
            for u in data if u.get("id")]

async def search_vrchat_groups(query: str, limit: int = 5):
    """Search VRChat groups by name. Returns [{id, name}]."""
    from urllib.parse import quote
    status, data = await _vrchat_get_json(f"/groups?search={quote(query)}&n={limit}")
    if status != 200 or not isinstance(data, list):
        return []
    return [{"id": g.get("id") or "", "name": g.get("name") or "?"} for g in data if g.get("id")]

async def fetch_vrchat_self_info():
    """Return the authenticated user's profile incl. current instance location."""
    status, data = await _vrchat_get_json("/auth/user")
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f"VRChat auth/user failed ({status})")
    return data

async def fetch_instance_details(location: str):
    """Instance metadata: capacity, owner, region, worldId, groupAccessType."""
    status, data = await _vrchat_get_json(
        "/instances/" + urllib.parse.quote(location, safe=""))
    if status != 200 or not isinstance(data, dict):
        return {}
    return data

async def fetch_world_info(world_id: str):
    """World metadata: name, author, capacity, visits, favorites."""
    if not world_id:
        return {}
    status, data = await _vrchat_get_json(f"/worlds/{urllib.parse.quote(world_id, safe='')}")
    if status != 200 or not isinstance(data, dict):
        return {}
    return data

async def fetch_user_brief(vrc_user_id: str):
    """Minimal user lookup: displayName, status, bio tags."""
    if not vrc_user_id:
        return {}
    status, data = await _vrchat_get_json(f"/users/{urllib.parse.quote(vrc_user_id, safe='')}")
    if status != 200 or not isinstance(data, dict):
        return {}
    return data

async def fetch_instance_occupants(location: str):
    """Return users currently in an instance. location = 'wrld_...:123~region(type)'."""
    status, data = await _vrchat_get_json(
        "/instances/" + urllib.parse.quote(location, safe="") + "/occupants")
    if status != 200 or not isinstance(data, list):
        raise RuntimeError(f"Instance occupants lookup failed ({status}): {str(data)[:200]}")
    return [{"id": u.get("id") or "", "name": u.get("displayName") or u.get("username") or "?",
             "status": u.get("status") or "offline"} for u in data if u.get("id")]


# ----------------- OSC COMPANION -----------------
# VRChat OSC: VRChat listens for commands on UDP :9000 (chatbox, avatar params).
# We listen on UDP :9001 for OSC messages sent *to* us by OSC-enabled avatars/tools.
OSC_LISTEN_PORT = int(os.getenv("OSC_LISTEN_PORT", "9001"))
OSC_SEND_PORT = int(os.getenv("OSC_SEND_PORT", "9000"))
OSC_ENABLED = os.getenv("OSC_ENABLED", "true").lower() in ("1", "true", "yes")
OSC_FEED = deque(maxlen=50)
OSC_LOCK = threading.Lock()

def _osc_capture(address, *args):
    with OSC_LOCK:
        OSC_FEED.appendleft({
            "ts": datetime.now(timezone.utc).strftime('%H:%M:%S'),
            "addr": address,
            "args": [str(a) for a in args],
        })
    print(f"📡 OSC {address} {args}")

def start_osc_listener():
    """Background UDP listener for incoming OSC messages (port 9001 by default)."""
    if not OSC_ENABLED:
        print("📡 OSC companion disabled (OSC_ENABLED=false).")
        return
    try:
        from pythonosc.dispatcher import Dispatcher
        from pythonosc.osc_server import ThreadingOSCUDPServer
    except ImportError:
        print("⚠️ python-osc not installed — OSC companion disabled. Run: pip install python-osc")
        return
    dispatcher = Dispatcher()
    dispatcher.set_default_handler(_osc_capture)
    try:
        server = ThreadingOSCUDPServer(("0.0.0.0", OSC_LISTEN_PORT), dispatcher)
    except OSError as e:
        print(f"⚠️ OSC listener failed on port {OSC_LISTEN_PORT}: {e}")
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"📡 OSC companion listening on UDP :{OSC_LISTEN_PORT} (VRChat commands → :{OSC_SEND_PORT})")

def send_osc_chatbox(message: str, notify: bool = False):
    """Send a chatbox message to VRChat via OSC (/chatbox/input)."""
    try:
        from pythonosc.udp_client import SimpleUDPClient
        client = SimpleUDPClient("127.0.0.1", OSC_SEND_PORT)
        client.send_message("/chatbox/typing", [True])
        client.send_message("/chatbox/input", [message[:144], notify])
        return True
    except Exception as e:
        print(f"OSC chatbox send failed: {e}")
        return False

def _osc_feed_html(limit: int = 15):
    with OSC_LOCK:
        items = list(OSC_FEED)[:limit]
    if not items:
        return '<p class="dim">No OSC messages yet — waiting on UDP :' + str(OSC_LISTEN_PORT) + '.</p>'
    lis = "".join(
        f'<li><span class="dim">{i["ts"]}Z</span> <code>{_esc(i["addr"])}</code> '
        f'{_esc(" ".join(i["args"]))}</li>' for i in items)
    return f"<ul>{lis}</ul>"

async def scan_current_instance():
    """Scan everyone in our current VRChat instance; flag members of malicious
    groups that are NOT our own configured groups. Returns a result dict."""
    self_info = await fetch_vrchat_self_info()
    location = self_info.get("location") or ""
    self_id = self_info.get("id") or ""
    if not location:
        raise RuntimeError("Authenticated user has no active VRChat location (not in an instance?).")
    occupants = await fetch_instance_occupants(location)

    malicious = {g[0]: g for g in get_malicious_groups()}
    own_groups = {g["id"] for g in VRCHAT_GROUPS}
    flagged, checked, errors = [], 0, 0
    for u in occupants:
        if u["id"] == self_id:
            continue
        try:
            groups = await fetch_vrchat_user_groups(u["id"])
            hits = [g for g in groups
                    if g["groupId"] in malicious and g["groupId"] not in own_groups]
            checked += 1
            if hits:
                reason = "instance scan: member of " + ", ".join(g["name"] for g in hits[:5])
                flag_vrc_user(u["id"], u["name"], reason, "instance-scanner", auto=False)
                flagged.append({"name": u["name"], "id": u["id"],
                                "hits": [{"name": g["name"], "reason": malicious[g["groupId"]][2]}
                                         for g in hits]})
        except Exception:
            errors += 1
        await asyncio.sleep(0.15)  # be polite to the API

    result = {
        "location": location,
        "world": location.split(":")[0],
        "total": len(occupants),
        "checked": checked,
        "errors": errors,
        "flagged": flagged,
        "scanned_at": datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
    }
    set_setting("last_instance_scan", json.dumps(result))
    return result


# ----------------- GEMINI AI -----------------
_gemini_histories = {}  # (guild_id, channel_id, user_id) -> list of content turns
GEMINI_SYSTEM_PROMPT = f"You are {BOT_NAME}, an AI assistant embedded in the Hoppous Discord community server. Be concise, friendly, and helpful. Keep answers under 1500 characters when possible."

async def gemini_ask(question: str, history: list) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    contents = history + [{"role": "user", "parts": [{"text": question}]}]
    payload = {
        "systemInstruction": {"parts": [{"text": GEMINI_SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048},
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, params={"key": GEMINI_API_KEY}, json=payload) as r:
            data = await r.json()
            if r.status != 200:
                msg = (data.get("error") or {}).get("message", str(data)[:200])
                raise RuntimeError(f"Gemini API error ({r.status}): {msg}")
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts).strip()


# ----------------- VRCHAT ROSTER SYNC -----------------
def sync_vrc_members_to_db(members: list, self_id: str = "", group_id: str = ""):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    # The API never returns the caller — don't mark our own account as having left
    if self_id:
        cursor.execute('UPDATE vrc_members SET is_member = 0 WHERE group_id = ? AND user_id != ?', (group_id, self_id))
        cursor.execute('UPDATE vrc_members SET is_member = 1 WHERE group_id = ? AND user_id = ?', (group_id, self_id))
    else:
        cursor.execute('UPDATE vrc_members SET is_member = 0 WHERE group_id = ?', (group_id,))
    for m in members:
        if not m.get("id"):
            continue
        cursor.execute('''
            INSERT INTO vrc_members (group_id, user_id, display_name, status, first_seen, last_synced, is_member,
                                     vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                display_name = excluded.display_name,
                status = excluded.status,
                last_synced = excluded.last_synced,
                is_member = 1,
                vrc_joined_at = excluded.vrc_joined_at,
                last_post_read_at = excluded.last_post_read_at,
                subscribed_announcements = excluded.subscribed_announcements,
                subscribed_events = excluded.subscribed_events
        ''', (group_id, m["id"], m["name"], m["status"], now, now,
              m.get("vrc_joined_at"), m.get("last_post_read_at"),
              int(m.get("sub_announce", False)), int(m.get("sub_events", False))))
    conn.commit()
    conn.close()


# ----------------- RUNTIME SETTINGS -----------------
TOGGLEABLE_SETTINGS = {
    "background-sync": ("background_sync", "Member roster sync & analytics loop"),
    "vrc-sync": ("vrc_sync", "VRChat group roster sync"),
}

def get_setting(key: str, default: str = "false") -> str:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT value FROM bot_settings WHERE key = ?', (key,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO bot_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    ''', (key, value))
    conn.commit()
    conn.close()


# ----------------- DUAL-MODE ENTRY POINT -----------------
# Usage: python main.py [discord|vrc|all]   (or APP_MODE env var)
#   discord -> Discord bot only (all slash commands + VRChat sync)
#   vrc     -> VRChat tracker only + local web dashboard (no Discord needed)
#   all     -> Discord bot + dashboard (default)
APP_MODE = (sys.argv[1].lower() if len(sys.argv) > 1 else os.getenv("APP_MODE", "all")).lower()
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8377"))


# ----------------- LOCAL VRCHAT DASHBOARD (stdlib only) -----------------
DASHBOARD_HOST = os.getenv("DASHBOARD_HOST", "127.0.0.1")  # set 0.0.0.0 for LAN/Quest access

def _roster_rows(group_id: str, limit: int = 300):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT vm.user_id, vm.display_name, vm.status, vm.is_member,
               (bl.user_id IS NOT NULL) AS blacklisted,
               (fl.user_id IS NOT NULL) AS flagged, fl.reason AS flag_reason
        FROM vrc_members vm
        LEFT JOIN vrc_blacklist bl ON bl.user_id = vm.user_id
        LEFT JOIN vrc_flags fl ON fl.user_id = vm.user_id
        WHERE vm.group_id = ?
        ORDER BY flagged DESC, blacklisted DESC, vm.is_member DESC, vm.display_name
        LIMIT ?
    ''', (group_id, limit))
    rows = cursor.fetchall()
    conn.close()
    return rows


def _dashboard_data():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    out = {"groups": [], "discord_blacklist": 0, "vrc_blacklist": 0, "vrc_flags": 0, "active_bans": 0}
    for g in VRCHAT_GROUPS:
        cursor.execute('''
            SELECT COUNT(*),
                   SUM(CASE WHEN is_member = 1 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN is_member = 1 AND status != 'offline' THEN 1 ELSE 0 END)
            FROM vrc_members WHERE group_id = ?
        ''', (g["id"],))
        total, members, online = cursor.fetchone()
        cursor.execute('''
            SELECT COUNT(*) FROM vrc_members vm
            JOIN vrc_blacklist bl ON bl.user_id = vm.user_id
            WHERE vm.group_id = ? AND vm.is_member = 1
        ''', (g["id"],))
        bl = cursor.fetchone()[0]
        out["groups"].append({
            "name": g["name"], "id": g["id"],
            "tracked": total or 0, "members": members or 0,
            "online": online or 0, "blacklisted": bl or 0,
            "roster": _roster_rows(g["id"]),
        })
    out["discord_blacklist"] = cursor.execute("SELECT COUNT(*) FROM discord_blacklist").fetchone()[0]
    out["vrc_blacklist"] = cursor.execute("SELECT COUNT(*) FROM vrc_blacklist").fetchone()[0]
    out["vrc_flags"] = cursor.execute("SELECT COUNT(*) FROM vrc_flags").fetchone()[0]
    out["malicious"] = get_malicious_groups()
    out["vrc_blacklist_rows"] = get_vrc_blacklist()
    try:
        raw = get_setting("last_instance_scan", "")
        out["last_scan"] = json.loads(raw) if raw else None
    except Exception:
        out["last_scan"] = None
    out["active_bans"] = cursor.execute(
        "SELECT COUNT(*) FROM bans WHERE active = 1 AND expires_at > ?",
        (int(datetime.now(timezone.utc).timestamp()),)).fetchone()[0]
    conn.close()
    return out


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _dashboard_html(data):
    group_sections = ""
    for g in data["groups"]:
        rows_html = ""
        for uid, name, status, is_member, blacklisted, flagged, flag_reason in g["roster"]:
            if not is_member:
                continue
            badges = ""
            if blacklisted:
                badges += ' <span class="bl">🚫</span>'
            if flagged:
                badges += f' <span class="fl" title="{_esc(flag_reason)}">🚩</span>'
            status_icon = {"active": "🟢", "join me": "🔗", "ask me": "❓", "busy": "🔴"}.get(status, "⚪")
            flag_btn = (f'<form method="post" action="/unflag" style="display:inline">'
                        f'<input type="hidden" name="uid" value="{_esc(uid)}">'
                        f'<input type="hidden" name="name" value="{_esc(name)}">'
                        f'<button class="btn unflag" title="Remove flag">Unflag</button></form>'
                        if flagged else
                        f'<form method="post" action="/flag" style="display:inline">'
                        f'<input type="hidden" name="uid" value="{_esc(uid)}">'
                        f'<input type="hidden" name="name" value="{_esc(name)}">'
                        f'<input name="reason" placeholder="suspect..." class="reason">'
                        f'<button class="btn flag" title="Flag as suspect">Flag</button></form>')
            bl_btn = (f'<form method="post" action="/vbl-remove" style="display:inline">'
                      f'<input type="hidden" name="uid" value="{_esc(uid)}">'
                      f'<button class="btn unflag" title="Remove from VRChat blacklist">Un-🚫</button></form>'
                      if blacklisted else
                      f'<form method="post" action="/vbl-add" style="display:inline">'
                      f'<input type="hidden" name="uid" value="{_esc(uid)}">'
                      f'<input type="hidden" name="name" value="{_esc(name)}">'
                      f'<input name="reason" placeholder="reason..." class="reason">'
                      f'<button class="btn blbtn" title="Add to VRChat blacklist">🚫</button></form>')
            rows_html += (f'<tr><td>{status_icon} {_esc(name)}{badges}</td>'
                          f'<td class="dim">{_esc(status)}</td>'
                          f'<td style="white-space:nowrap">{flag_btn} {bl_btn}</td></tr>')
        group_sections += f"""
<h2>{_esc(g['name'])} <small>({g['members']} members · {g['online']} online · {g['blacklisted']} 🚫 · {len(g['roster'])} shown)</small></h2>
<table class="roster"><tr><th>Member</th><th>Status</th><th></th></tr>{rows_html}</table>"""
    mal_rows = ""
    for gid, gname, reason, by, added in data.get("malicious", []):
        mal_rows += (f'<tr><td>🚩 {_esc(gname or gid)}</td><td class="dim">{_esc(gid)}</td>'
                     f'<td>{_esc(reason)}</td>'
                     f'<td><form method="post" action="/mal-remove" style="display:inline">'
                     f'<input type="hidden" name="gid" value="{_esc(gid)}">'
                     f'<button class="btn unflag">Remove</button></form></td></tr>')
    mal_section = f"""
<h2>🚩 Malicious Group Watchlist <small>({len(data.get('malicious', []))} groups)</small></h2>
<table class="roster"><tr><th>Group</th><th>ID</th><th>Reason</th><th></th></tr>{mal_rows}</table>
<form method="post" action="/mal-add" class="addform">
<input name="gid" placeholder="grp_... ID" required>
<input name="gname" placeholder="Group name (optional)">
<input name="reason" placeholder="Reason" required>
<button class="btn flag">Add group</button>
</form>
<h2>🔍 Scan a VRChat user</h2>
<form method="get" action="/scan" class="addform">
<input name="user" placeholder="Display name or usr_... ID" required>
<button class="btn flag">Scan</button>
</form>
<h2>🚩 Flag a VRChat user manually</h2>
<form method="post" action="/manual-flag" class="addform">
<input name="user" placeholder="Display name or usr_... ID" required>
<input name="reason" placeholder="Reason (e.g. suspected bot, warn)" required>
<button class="btn flag">Flag user</button>
</form>
<h2>🚫 Blacklist a VRChat user manually</h2>
<form method="post" action="/manual-vbl" class="addform">
<input name="user" placeholder="Display name or usr_... ID" required>
<input name="reason" placeholder="Reason" required>
<button class="btn blbtn">Blacklist user</button>
</form>
<h2>🛰️ Instance scan</h2>
<form method="post" action="/instance-scan" class="addform">
<button class="btn flag">Scan current VRChat instance</button>
<button class="btn" onclick="location.href='/instance-users'">👥 List instance users</button>
<span class="dim">checks everyone in your instance vs the watchlist (runs in background)</span>
</form>
<h2>📡 OSC Companion</h2>
<form method="post" action="/osc-chatbox" class="addform">
<input name="msg" placeholder="Chatbox message to send in VRChat (needs OSC enabled in-game)" maxlength="144" required>
<button class="btn flag">Send chatbox</button>
</form>
<h2>📡 OSC feed <small>(last messages on UDP :{OSC_LISTEN_PORT})</small></h2>
{_osc_feed_html()}"""
    last_scan = data.get("last_scan")
    if last_scan:
        fl = "".join(
            f"<li>🚩 {_esc(f['name'])} — {_esc(', '.join(h['name'] for h in f['hits'][:3]))}</li>"
            for f in last_scan.get("flagged", [])[:15])
        scan_html = f"""
<h2>🛰️ Last instance scan <small>({last_scan.get('scanned_at','')} UTC)</small></h2>
<p class="dim">{last_scan.get('checked',0)} checked • {len(last_scan.get('flagged',[]))} flagged • instance <code>{_esc(last_scan.get('location',''))}</code></p>
{'<ul>' + fl + '</ul>' if fl else '<p class=dim>No flags this scan.</p>'}"""
    else:
        scan_html = ""
    bl_rows = ""
    for uid, bname, reason, by, added in data.get("vrc_blacklist_rows", []):
        bl_rows += (f'<tr><td>🚫 {_esc(bname or uid)}</td><td class="dim">{_esc(uid)}</td>'
                    f'<td>{_esc(reason)}</td>'
                    f'<td><form method="post" action="/vbl-remove" style="display:inline">'
                    f'<input type="hidden" name="uid" value="{_esc(uid)}">'
                    f'<button class="btn unflag">Remove</button></form></td></tr>')
    bl_section = f"""
<h2>🚫 VRChat User Blacklist <small>({len(data.get('vrc_blacklist_rows', []))} users)</small></h2>
<table class="roster"><tr><th>User</th><th>ID</th><th>Reason</th><th></th></tr>{bl_rows}</table>"""
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{BOT_NAME} — VRChat Tracker</title>
<style>
body{{background:#0d0d12;color:#e8e8f0;font-family:system-ui;margin:0;padding:16px}}
h1{{color:#ff5c8a;font-size:1.4em}} h2{{font-size:1.05em;margin-top:28px}}
small{{color:#888;font-weight:normal}}
table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #26262f;padding:7px 10px;text-align:left;font-size:.95em}}
.dim{{color:#888}} .bl{{color:#ff5470}} .fl{{color:#ffb84d}}
.btn{{background:#2a2a38;color:#e8e8f0;border:1px solid #444;border-radius:6px;
 padding:4px 10px;cursor:pointer;font-size:.85em}}
.btn.flag{{border-color:#8a5a2a}} .btn.unflag{{border-color:#2a6a4a}}
.btn.blbtn{{border-color:#8a2a3a;color:#ff8ba0}}
.reason{{background:#1a1a24;border:1px solid #333;color:#ccc;border-radius:6px;
 padding:4px 8px;font-size:.8em;width:130px}}
.addform{{margin:10px 0;display:flex;gap:8px;flex-wrap:wrap}}
.addform input{{background:#1a1a24;border:1px solid #333;color:#ccc;border-radius:6px;
 padding:6px 10px;font-size:.9em;flex:1;min-width:140px}}
.stat{{display:inline-block;background:#16161f;border:1px solid #2a2a38;border-radius:10px;
 padding:8px 14px;margin:4px 6px 4px 0;font-size:.9em}}
</style></head><body>
<h1>🕶️ {BOT_NAME} — VRChat Tracker</h1>
<div>
<span class="stat">Discord 🚫 {data['discord_blacklist']}</span>
<span class="stat">VRChat 🚫 {data['vrc_blacklist']}</span>
<span class="stat">🚩 Flags {data['vrc_flags']}</span>
<span class="stat">Active bans {data['active_bans']}</span>
</div>
{group_sections}
{mal_section}
{bl_section}
{scan_html}
<p><small>Auto-refreshes on reload • JSON: <a style=color:#8ab href=/api/summary>/api/summary</a></small></p>
</body></html>"""


class _DashboardHandler(BaseHTTPRequestHandler):
    def _send(self, body: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self):
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def do_GET(self):
        try:
            if self.path.startswith("/scan"):
                self._handle_scan()
                return
            if self.path.startswith("/instance-users"):
                self._handle_instance_users()
                return
            data = _dashboard_data()
            if self.path.startswith("/api/"):
                # strip bulky roster rows from JSON, keep counts
                slim = {k: v for k, v in data.items() if k != "groups"}
                slim["groups"] = [{k: v for k, v in g.items() if k != "roster"} for g in data["groups"]]
                self._send(json.dumps(slim, indent=2).encode(), "application/json")
            else:
                self._send(_dashboard_html(data).encode(), "text/html; charset=utf-8")
        except Exception as e:
            self._send(f"error: {e}".encode(), "text/plain")

    def _handle_instance_users(self):
        """GET /instance-users — list everyone in the bot account's current instance."""
        try:
            info = asyncio.run(fetch_vrchat_self_info())
            location = info.get("location") or ""
            if not location:
                self._send(b"<h3>Not in a VRChat instance right now.</h3>", "text/html")
                return
            occupants = asyncio.run(fetch_instance_occupants(location))
            details = asyncio.run(fetch_instance_details(location))
            world_info = asyncio.run(fetch_world_info(details.get("worldId") or ""))
            owner_info = asyncio.run(fetch_user_brief(details.get("ownerId") or ""))
            flagged_ids = {r[0] for r in get_vrc_flags()}
            bl_ids = {r[0] for r in get_vrc_blacklist()}
            rows = ""
            for u in occupants:
                badges = ""
                if u["id"] in flagged_ids:
                    badges += ' <span class="fl">🚩</span>'
                if u["id"] in bl_ids:
                    badges += ' <span class="bl">🚫</span>'
                icon = {"active": "🟢", "join me": "🔗", "ask me": "❓", "busy": "🔴"}.get(u["status"], "⚪")
                rows += f'<tr><td>{icon} {_esc(u["name"])}{badges}</td><td class="dim">{_esc(u["status"])}</td></tr>'
            world_name = world_info.get("name") or details.get("worldId") or location.split(":")[0]
            capacity = details.get("capacity") or "?"
            n_users = details.get("n_users") or details.get("userCount") or len(occupants)
            region = details.get("region") or "?"
            owner = owner_info.get("displayName") or details.get("ownerId") or "?"
            visits = world_info.get("visits")
            info_html = f"""
<div class="stat">🌍 {_esc(world_name)}</div>
<div class="stat">👥 {n_users}/{capacity} users</div>
<div class="stat">🏠 {_esc(owner)}</div>
<div class="stat">📍 {_esc(region)}</div>
{f'<div class="stat">👁 {_esc(visits):,} visits</div>' if visits else ''}"""
            body = f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>body{{background:#0d0d12;color:#e8e8f0;font-family:system-ui;padding:20px;max-width:640px;margin:auto}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #26262f;padding:8px 10px;text-align:left}}
.dim{{color:#888}} .bl{{color:#ff5470}} .fl{{color:#ffb84d}} a{{color:#8ab}}
.stat{{display:inline-block;background:#16161f;border:1px solid #2a2a38;border-radius:10px;padding:6px 12px;margin:4px 6px 4px 0;font-size:.85em}}
</style>
</head><body><h2>👥 Instance occupants ({len(occupants)})</h2>
{info_html}
<p class="dim"><code>{_esc(location)}</code></p>
<table><tr><th>User</th><th>Status</th></tr>{rows}</table>
<p><a href="/">← back to dashboard</a></p></body></html>"""
            self._send(body.encode(), "text/html; charset=utf-8")
        except Exception as e:
            self._send(f"error: {e}".encode(), "text/plain")

    def _handle_scan(self):
        """GET /scan?user=<name or usr_id> — check a VRChat user's groups vs the watchlist."""
        try:
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query).get("user", [""])[0].strip()
            if not query:
                self._send(b"missing user", "text/plain")
                return
            resolved = asyncio.run(resolve_vrc_user(query))
            if not resolved:
                self._send(f"<h3>Could not identify VRChat user '{_esc(query)}'</h3>".encode(), "text/html")
                return
            vrc_user_id, vrc_name = resolved

            user_groups = asyncio.run(fetch_vrchat_user_groups(vrc_user_id))
            malicious = {g[0]: g for g in get_malicious_groups()}
            hits = [g for g in user_groups if g["groupId"] in malicious]

            if hits:
                flag_vrc_user(vrc_user_id, vrc_name,
                              "member of malicious group(s): " + ", ".join(g["name"] for g in hits[:5]),
                              "dashboard-scan", auto=False)
            hit_html = "".join(
                f"<li>🚩 {_esc(g['name'])} — {_esc(malicious[g['groupId']][2])}</li>"
                for g in hits)
            body = f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>body{{background:#0d0d12;color:#e8e8f0;font-family:system-ui;padding:20px;max-width:640px;margin:auto}}</style>
</head><body><h2>🔍 Scan: {_esc(vrc_name)}</h2>
<p><code>{vrc_user_id}</code> — {len(user_groups)} group(s) found</p>
{'<h3 style=color:#ff5470>🚩 Malicious memberships:</h3><ul>' + hit_html + '</ul><p>User flagged.</p>' if hits else '<h3 style=color:#6f6>✅ No malicious group memberships.</h3>'}
<p><a style=color:#8ab href=/>← back to dashboard</a></p></body></html>"""
            self._send(body.encode(), "text/html; charset=utf-8")
        except Exception as e:
            self._send(f"scan error: {e}".encode(), "text/plain")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            form = urllib.parse.parse_qs(self.rfile.read(length).decode())
            uid = form.get("uid", [""])[0].strip()
            name = form.get("name", [""])[0].strip()
            if self.path == "/flag" and uid:
                reason = form.get("reason", ["flagged via dashboard"])[0].strip() or "flagged via dashboard"
                flag_vrc_user(uid, name, reason, "dashboard", auto=False)
            elif self.path == "/unflag" and uid:
                unflag_vrc_user(uid)
            elif self.path == "/vbl-add" and uid:
                reason = form.get("reason", ["blacklisted via dashboard"])[0].strip() or "blacklisted via dashboard"
                add_vrc_blacklist(uid, name, reason, "dashboard")
            elif self.path == "/vbl-remove" and uid:
                remove_vrc_blacklist(uid)
            elif self.path == "/mal-add":
                gid = form.get("gid", [""])[0].strip()
                gname = form.get("gname", [""])[0].strip()
                reason = form.get("reason", ["flagged via dashboard"])[0].strip() or "flagged via dashboard"
                if gid.startswith("grp_"):
                    add_malicious_group(gid, gname, reason, "dashboard")
            elif self.path == "/mal-remove":
                remove_malicious_group(form.get("gid", [""])[0].strip())
            elif self.path == "/manual-flag":
                query = form.get("user", [""])[0].strip()
                reason = form.get("reason", ["manual flag"])[0].strip() or "manual flag"
                if query:
                    resolved = asyncio.run(resolve_vrc_user(query))
                    if resolved:
                        flag_vrc_user(resolved[0], resolved[1], reason, "dashboard", auto=False)
            elif self.path == "/manual-vbl":
                query = form.get("user", [""])[0].strip()
                reason = form.get("reason", ["blacklisted via dashboard"])[0].strip() or "blacklisted via dashboard"
                if query:
                    resolved = asyncio.run(resolve_vrc_user(query))
                    if resolved:
                        add_vrc_blacklist(resolved[0], resolved[1], reason, "dashboard")
            elif self.path == "/instance-scan":
                def _bg_scan():
                    try:
                        asyncio.run(scan_current_instance())
                    except Exception as e:
                        print(f"Dashboard instance scan failed: {e}")
                threading.Thread(target=_bg_scan, daemon=True).start()
            elif self.path == "/osc-chatbox":
                msg = form.get("msg", [""])[0].strip()
                if msg:
                    send_osc_chatbox(msg)
            self._redirect()
        except Exception:
            self._redirect()

    def log_message(self, *args):
        pass


def start_dashboard():
    try:
        server = ThreadingHTTPServer((DASHBOARD_HOST, DASHBOARD_PORT), _DashboardHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host_label = "this PC" if DASHBOARD_HOST == "127.0.0.1" else f"LAN ({DASHBOARD_HOST})"
        print(f"📊 Local dashboard: http://localhost:{DASHBOARD_PORT} [{host_label}]")
    except OSError as e:
        print(f"⚠️ Dashboard failed to start on {DASHBOARD_HOST}:{DASHBOARD_PORT}: {e}")


def auto_flag_suspects(members: list):
    """Flag roster members whose display names trip bot heuristics (once per user)."""
    try:
        already = {r[0] for r in get_vrc_flags()}
        for m in members:
            uid = m.get("id")
            if not uid or uid in already:
                continue
            reason = suspect_reason(m.get("name", ""), m.get("status", ""))
            if reason:
                flag_vrc_user(uid, m.get("name", ""), f"auto: {reason}", "heuristic", auto=True)
    except Exception as e:
        print(f"Suspect scan failed: {e}")


# ----------------- VRCHAT-ONLY SYNC LOOP -----------------
async def resolve_vrc_user(query: str):
    """Resolve a name or usr_ ID to (vrc_user_id, display_name). None if ambiguous/not found."""
    query = query.strip()
    if not query:
        return None
    if query.startswith("usr_"):
        return query, query
    matches = find_vrc_member_by_name(query)
    exact = [m for m in matches if m[1].lower() == query.lower()]
    pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
    if pick:
        return pick[0], pick[1]
    api_hits = await search_vrchat_users(query)
    exact_api = [u for u in api_hits if u["name"].lower() == query.lower()]
    pick_api = exact_api[0] if exact_api else (api_hits[0] if len(api_hits) == 1 else None)
    if pick_api:
        return pick_api["id"], pick_api["name"]
    return None


async def _vrchat_sync_loop():
    """Standalone hourly roster sync for vrc-only mode (no Discord client needed)."""
    if not VRCHAT_GROUPS:
        print("⚠️ No VRCHAT_GROUP_ID configured — VRChat sync disabled.")
        return
    while True:
        for group in VRCHAT_GROUPS:
            try:
                members = await fetch_vrchat_group_members(group["id"])
                self_id = await fetch_vrchat_self_id(group["id"])
                sync_vrc_members_to_db(members, self_id, group["id"])
                auto_flag_suspects(members)
                print(f"VRChat roster synced [{group['name']}]: {len(members)} members cached.")
            except Exception as e:
                print(f"VRChat roster sync failed [{group['name']}]: {e}")
        await asyncio.sleep(3600)


async def run_vrchat_mode():
    init_db()
    start_dashboard()
    start_osc_listener()
    print(f"{BOT_NAME} running in VRChat-only mode (no Discord connection). Ctrl+C to stop.")
    try:
        await _vrchat_sync_loop()
    except asyncio.CancelledError:
        pass


# ----------------- ENTRY POINT -----------------
if __name__ == "__main__":
    if APP_MODE == "vrc":
        asyncio.run(run_vrchat_mode())
    else:
        if not DISCORD_TOKEN:
            print("Error: DISCORD_TOKEN is missing from your .env file!")
        else:
            start_dashboard()
            start_osc_listener()
            if APP_MODE not in ("discord", "all"):
                print(f"⚠️ Unknown APP_MODE '{APP_MODE}' — defaulting to 'all'.")
            import discord_bot
            discord_bot.run()
