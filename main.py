import os
import sys
import json
import sqlite3
import asyncio
import base64
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dotenv import load_dotenv

import aiohttp
import pyotp
import discord
from discord import app_commands
from discord.ext import tasks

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


# ----------------- DISCORD BOT CONTROLLER -----------------
class ChensSword(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True        
        intents.presences = True      
        intents.voice_states = True   
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        async def _interaction_gate(interaction: discord.Interaction) -> bool:
            if interaction.user and (is_banned(interaction.user.id) or is_discord_blacklisted(interaction.user.id)):
                raise app_commands.CheckFailure("blocked")
            return True
        self.tree.interaction_check = _interaction_gate

    async def on_ready(self):
        init_db()
        print(f"{BOT_NAME} is active! Connected to Discord as: {self.user}")

        if not self.auto_sync_discord_roster.is_running():
            self.auto_sync_discord_roster.start()
        if not self.vrc_roster_sync.is_running():
            self.vrc_roster_sync.start()
        if not self.ban_expiry_sweep.is_running():
            self.ban_expiry_sweep.start()
        
        # Optimized Command Synchronization Check
        if FORCE_SYNC_COMMANDS:
            print("📡 Syncing slash commands globally with Discord...")
            try:
                synced = await self.tree.sync()
                print(f"✅ Successfully synced {len(synced)} slash command(s).")
            except Exception as e:
                print(f"⚠️ Slash command sync failed: {e}")
            # Guild-level syncs propagate instantly, bypassing the global cache delay
            for guild in self.guilds:
                try:
                    await self.tree.sync(guild=guild)
                    print(f"✅ Guild commands synced instantly for {guild.name}.")
                except Exception as e:
                    print(f"⚠️ Guild sync failed for {guild.name}: {e}")
        else:
            print("⏩ Skipping command sync (using cached Discord layout to save rate limits).")

    # VC join announcements disabled — no message sent when members join voice.
    # --- AUTOMATIC ROSTER & ANALYTICS LOOP ---
    @tasks.loop(minutes=5)
    async def auto_sync_discord_roster(self):
        if get_setting("background_sync", "true") != "true":
            return
        print(f"{BOT_NAME} is performing an automatic sync and logging analytics...")
        try:
            for guild in self.guilds:
                sync_count = 0
                online_count = 0
                voice_count = 0
                
                async for member in guild.fetch_members(limit=None):
                    if member.bot:
                        continue
                        
                    discord_id = str(member.id)
                    username = member.name
                    display_name = member.display_name
                    top_role = member.top_role.name if member.top_role else "No Role"
                    status = str(member.status) if hasattr(member, "status") else "offline"
                    
                    if status in ["online", "idle", "dnd"]:
                        online_count += 1
                        
                    if member.voice:
                        voice_count += 1
                        
                    sync_discord_member_to_db(
                        discord_id=discord_id,
                        username=username,
                        display_name=display_name,
                        top_role=top_role,
                        status=status
                    )
                    sync_count += 1
                
                # Log global snapshot to analytics ledger
                log_server_analytics(str(guild.id), sync_count, online_count, voice_count)
                print(f"Metrics cached for {guild.name}: {online_count} online, {voice_count} in voice chat.")
                
        except Exception as e:
            print(f"Error encountered during sync loop: {e}")

    # --- VRCHAT GROUP ROSTER SYNC LOOP ---
    @tasks.loop(hours=1)
    async def vrc_roster_sync(self):
        if get_setting("vrc_sync", "true") != "true":
            return
        if not VRCHAT_GROUPS:
            return
        for group in VRCHAT_GROUPS:
            try:
                members = await fetch_vrchat_group_members(group["id"])
                self_id = await fetch_vrchat_self_id(group["id"])
                sync_vrc_members_to_db(members, self_id, group["id"])
                auto_flag_suspects(members)
                print(f"VRChat roster synced [{group['name']}]: {len(members)} members cached to database.")
            except Exception as e:
                print(f"VRChat roster sync failed [{group['name']}]: {e}")

    # --- BAN EXPIRY SWEEP (Discord unban + VRChat unban) ---
    @tasks.loop(minutes=15)
    async def ban_expiry_sweep(self):
        try:
            expired = get_expired_bans()
        except Exception as e:
            print(f"Ban sweep query failed: {e}")
            return
        for ban in expired:
            discord_id = ban["discord_id"]
            for guild in self.guilds:
                try:
                    await guild.unban(discord.Object(id=int(discord_id)),
                                      reason=f"{BOT_NAME} ban duration expired")
                except (discord.NotFound, discord.Forbidden):
                    pass
                except Exception as e:
                    print(f"Discord unban failed for {discord_id} in {guild.name}: {e}")
            if ban.get("vrc_user_id"):
                for g in VRCHAT_GROUPS:
                    try:
                        ok, detail = await vrchat_unban_user(ban["vrc_user_id"], g["id"])
                        print(f"VRChat unban [{g['name']}] for {ban.get('vrc_name') or ban['vrc_user_id']}: {detail}")
                    except Exception as e:
                        print(f"VRChat unban error [{g['name']}] for {ban['vrc_user_id']}: {e}")
            deactivate_ban(ban["id"])
            print(f"Ban #{ban['id']} expired — {ban.get('discord_name')} ({discord_id}) released.")

bot = ChensSword()

# ----------------- ACCESS CONTROL -----------------
def authorized_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        return is_authorized_user(interaction.user.id)
    return app_commands.check(predicate)

# ----------------- ADMIN COMMANDS (CONFIG & MANAGEMENT) -----------------
@bot.tree.command(name="setup-alerts", description=f"Set the text channel where {BOT_NAME} pings VC joins.")
@app_commands.checks.has_permissions(manage_guild=True)
@authorized_only()
async def setup_alerts(interaction: discord.Interaction, channel: discord.TextChannel):
    set_notification_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(
        f"Configuration Saved! VC alert logs mapped straight to {channel.mention}.", ephemeral=True
    )

# ----------------- ANALYTICS COMMAND PANEL -----------------
@bot.tree.command(name="analytics-summary", description="View the server's current growth and voice performance statistics.")
@authorized_only()
async def analytics_summary(interaction: discord.Interaction):
    stats = get_latest_analytics(str(interaction.guild_id))
    if not stats:
        await interaction.response.send_message("📊 No records logged yet. Please allow the background system a few minutes to complete a cycle.", ephemeral=True)
        return
        
    total, online, voice, timestamp = stats
    embed = discord.Embed(title=f"🗡️ {interaction.guild.name} Analytics", color=discord.Color.red())
    embed.add_field(name="👥 Total Members", value=str(total), inline=True)
    embed.add_field(name="🟢 Currently Online", value=str(online), inline=True)
    embed.add_field(name="🔊 Users in VC", value=str(voice), inline=True)
    embed.set_footer(text=f"Last calculated: {timestamp} UTC")
    
    await interaction.response.send_message(embed=embed)

def search_vrc_members(query: str, limit: int = 10, group_id: str = None):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    sql = '''
        SELECT vrc_members.group_id, vrc_members.user_id, vrc_members.display_name, vrc_members.status,
               vrc_members.first_seen, vrc_members.last_synced, vrc_members.is_member,
               vrc_members.vrc_joined_at, vrc_members.last_post_read_at,
               vrc_members.subscribed_announcements, vrc_members.subscribed_events,
               (vrc_blacklist.user_id IS NOT NULL) AS blacklisted
        FROM vrc_members
        LEFT JOIN vrc_blacklist ON vrc_blacklist.user_id = vrc_members.user_id
        WHERE vrc_members.display_name LIKE ?
    '''
    params = [f"%{query}%"]
    if group_id:
        sql += " AND vrc_members.group_id = ?"
        params.append(group_id)
    sql += " ORDER BY vrc_members.is_member DESC, vrc_members.display_name LIMIT ?"
    params.append(limit)
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    conn.close()
    return rows


def _vrc_group_name(group_id: str) -> str:
    for g in VRCHAT_GROUPS:
        if g["id"] == group_id:
            return g["name"]
    return "VRChat Group"

_VRC_GROUP_CHOICES = [
    app_commands.Choice(name=g["name"], value=g["id"]) for g in VRCHAT_GROUPS
]

def _maybe_group_choices(func):
    """Apply group dropdown choices only when VRChat groups are configured."""
    if _VRC_GROUP_CHOICES:
        return app_commands.choices(group=_VRC_GROUP_CHOICES)(func)
    return func

# ----------------- VRCHAT GROUP ROSTER -----------------
@bot.tree.command(name="vrc-members", description="View the current roster of a linked VRChat group, with live online status.")
@authorized_only()
@app_commands.describe(group="Which VRChat group to view")
@_maybe_group_choices
async def vrc_members(interaction: discord.Interaction, group: str = None):
    await interaction.response.defer(ephemeral=True)
    group_id = group or (VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else None)
    group_name = _vrc_group_name(group_id)
    try:
        members = await fetch_vrchat_group_members(group_id)
    except Exception as e:
        await interaction.followup.send(f"⚠️ VRChat API error: {e}", ephemeral=True)
        return
    if not members:
        await interaction.followup.send(f"🕶️ No members found in **{group_name}**.", ephemeral=True)
        return

    online = [m for m in members if m["status"] != "offline"]
    offline = [m for m in members if m["status"] == "offline"]
    bl_ids = {r[0] for r in get_vrc_blacklist()}

    def display_name(m):
        return f"🚫 {m['name']}" if m["id"] in bl_ids else m["name"]

    def status_icon(status):
        return {"active": "🟢", "join me": "🔗", "ask me": "❓", "busy": "🔴"}.get(status, "⚪")

    lines = []
    for m in online:
        lines.append(f"{status_icon(m['status'])} **{display_name(m)}** — {m['status']}")
    if offline:
        lines.append("\n**Offline:**")
        shown_offline = offline[:25]
        lines.extend(f"⚪ {display_name(m)}" for m in shown_offline)
        if len(offline) > len(shown_offline):
            lines.append(f"⚪ ... and {len(offline) - len(shown_offline)} more offline")

    description = "\n".join(lines)
    if len(description) > 4000:
        description = description[:4000] + "\n... (list truncated)"

    embed = discord.Embed(
        title=f"🕶️ {group_name} — VRChat Roster",
        description=description,
        color=discord.Color.dark_purple(),
    )
    embed.add_field(name="👥 Total Members", value=str(len(members)), inline=True)
    embed.add_field(name="🟢 Online Now", value=str(len(online)), inline=True)
    embed.set_footer(text="Powered by VRChat API • statuses refresh on each command use")
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-find", description="Look up a VRChat group member and view their engagement metrics.")
@authorized_only()
@app_commands.describe(member="Name or partial name to search for", group="Limit search to one group (blank = all groups)")
@_maybe_group_choices
async def vrc_find(interaction: discord.Interaction, member: str, group: str = None):
    await interaction.response.defer(ephemeral=True)
    rows = search_vrc_members(member.strip(), group_id=group or None)
    if not rows:
        await interaction.followup.send(f"🔍 No VRChat group member matching **{member}** found in the database yet. The roster syncs hourly — try again shortly.", ephemeral=True)
        return

    def fmt_date(value):
        return value[:10] if value else "Unknown"

    for row in rows[:5]:
        (group_id, user_id, name, status, first_seen, last_synced, is_member,
         vrc_joined, last_read, sub_ann, sub_evt, blacklisted) = row
        badge = " 🚫 BLACKLISTED" if blacklisted else ""
        embed = discord.Embed(title=f"🕶️ {name}{badge}", color=discord.Color.dark_red() if blacklisted else discord.Color.dark_purple())
        embed.add_field(name="👥 Group", value=_vrc_group_name(group_id), inline=True)
        embed.add_field(name="🆔 VRChat ID", value=f"`{user_id}`", inline=False)
        embed.add_field(name="📡 Status", value=status or "unknown", inline=True)
        embed.add_field(name="👥 Roster", value="Active member" if is_member else "No longer in roster", inline=True)
        embed.add_field(name="📅 VRChat Joined", value=fmt_date(vrc_joined), inline=True)
        embed.add_field(name="🕐 First Tracked", value=fmt_date(first_seen), inline=True)
        embed.add_field(name="🔄 Last Synced", value=fmt_date(last_synced), inline=True)
        embed.add_field(name="📢 Announcements", value="Subscribed ✅" if sub_ann else "Not subscribed ❌", inline=True)
        embed.add_field(name="🎉 Event Alerts", value="Subscribed ✅" if sub_evt else "Not subscribed ❌", inline=True)
        embed.add_field(name="📰 Last Post Read", value=fmt_date(last_read), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    if len(rows) > 5:
        await interaction.followup.send(f"ℹ️ {len(rows) - 5} more match(es) found — try a more specific name.", ephemeral=True)

# ----------------- GEMINI CHAT COMMAND -----------------
@bot.tree.command(name="ask", description=f"Ask {BOT_NAME} AI anything (remembers the conversation per user).")
@authorized_only()
@app_commands.describe(question="Your question or message", reset="Set true to clear this conversation's memory")
async def ask(interaction: discord.Interaction, question: str, reset: bool = False):
    if not GEMINI_API_KEY:
        await interaction.response.send_message("⚠️ Gemini API key not configured — set GEMINI_API_KEY in the bot's .env.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    key = (interaction.guild_id, interaction.channel_id, interaction.user.id)
    if reset:
        _gemini_histories.pop(key, None)
        await interaction.followup.send("🧹 Conversation memory cleared.", ephemeral=True)
        return
    history = _gemini_histories.setdefault(key, [])
    try:
        answer = await gemini_ask(question, history)
    except Exception as e:
        await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        return
    history.append({"role": "user", "parts": [{"text": question}]})
    history.append({"role": "model", "parts": [{"text": answer}]})
    if len(history) > 20:
        _gemini_histories[key] = history[-20:]
    if len(answer) > 1900:
        answer = answer[:1900] + "…"
    embed = discord.Embed(description=answer, color=discord.Color.dark_green())
    embed.set_author(name=f"{BOT_NAME} AI — {interaction.user.display_name}")
    embed.set_footer(text="Context resets on bot restart • /ask reset:true to clear memory")
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- BROADCAST & PERSONALIZED MESSAGE CORE -----------------
@bot.tree.command(name="dm-user", description=f"Transmit a direct messaging notice to a member via {BOT_NAME}.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def dm_user(interaction: discord.Interaction, target: discord.Member, message: str):
    await interaction.response.defer(ephemeral=True)
    try:
        embed = discord.Embed(title=f"⚔️ Notification from {BOT_NAME}", description=message, color=discord.Color.gold())
        embed.set_footer(text=f"Sent from the leadership of {interaction.guild.name}")
        await target.send(embed=embed)
        await interaction.followup.send(f"✅ Secure transmission sent successfully to {target.mention}.", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send(f"❌ Cannot DM {target.name}. They may have direct messages disabled for this server.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Transmission error: {e}", ephemeral=True)

@bot.tree.command(name="broadcast-role", description="Broadcast a warning/update to all members holding a specific role in a channel.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def broadcast_role(interaction: discord.Interaction, role: discord.Role, channel: discord.TextChannel, message: str):
    embed = discord.Embed(title=f"📢 Broadcast Update: {interaction.guild.name}", description=message, color=discord.Color.red())
    embed.set_footer(text=f"Automated dispatch via {BOT_NAME} Core • Targeted role: {role.name}")
    try:
        await channel.send(content=role.mention, embed=embed)
        # Relay the announcement to the configured cross-server webhook (no pings, bot stays out of that server)
        webhook_url = get_relay_webhook_url(interaction.guild_id)
        if webhook_url:
            try:
                webhook = discord.Webhook.from_url(webhook_url, session=bot.http.session)
                await webhook.send(embed=embed)
            except Exception as e:
                print(f"Relay webhook failed for guild {interaction.guild_id}: {e}")
        await interaction.response.send_message(
            f"📋 Broadcast sent to {channel.mention} targeting **{role.name}** ({len([m for m in role.members if not m.bot])} members).",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(f"❌ {BOT_NAME} lacks permission to post in {channel.mention}.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"⚠️ Transmission error: {e}", ephemeral=True)

# ----------------- AUTHORIZED ROSTER MANAGEMENT -----------------
@bot.tree.command(name="authorize-user", description=f"Grant a member access to {BOT_NAME} commands.")
@app_commands.checks.has_permissions(administrator=True)
async def authorize_user(interaction: discord.Interaction, target: discord.Member):
    add_authorized_user(target.id)
    await interaction.response.send_message(f"🗡️ **{target.display_name}** has been granted access to {BOT_NAME} commands.", ephemeral=True)

@bot.tree.command(name="deauthorize-user", description=f"Revoke a member's access to {BOT_NAME} commands.")
@app_commands.checks.has_permissions(administrator=True)
async def deauthorize_user(interaction: discord.Interaction, target: discord.Member):
    if remove_authorized_user(target.id):
        await interaction.response.send_message(f"🗡️ **{target.display_name}** has been removed from the authorized roster.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ **{target.display_name}** was not on the authorized roster.", ephemeral=True)

@bot.tree.command(name="authorized-list", description="View the current authorized users roster.")
@app_commands.checks.has_permissions(administrator=True)
async def authorized_list(interaction: discord.Interaction):
    user_ids = get_authorized_users()
    if not user_ids:
        await interaction.response.send_message("📜 The authorized roster is empty. Use `/authorize-user` to grant access.", ephemeral=True)
        return
    mentions = []
    for uid in user_ids:
        member = interaction.guild.get_member(uid)
        mentions.append(member.mention if member else f"`{uid}` (not in server)")
    embed = discord.Embed(title="🗡️ Authorized Roster", description="\n".join(mentions), color=discord.Color.dark_red())
    embed.set_footer(text=f"{len(user_ids)} authorized user(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ----------------- ANNOUNCEMENT RELAY CONFIG -----------------
@bot.tree.command(name="set-relay", description="Forward this server's announcements to a webhook in another server.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def set_relay(interaction: discord.Interaction, webhook_url: str):
    if not webhook_url.startswith("https://discord.com/api/webhooks/"):
        await interaction.response.send_message("❌ That doesn't look like a Discord webhook URL. In the target server: channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL.", ephemeral=True)
        return
    set_relay_webhook(interaction.guild_id, webhook_url)
    await interaction.response.send_message("📡 Announcements from this server will now be relayed to the configured webhook.", ephemeral=True)

@bot.tree.command(name="remove-relay", description="Stop forwarding this server's announcements to another server.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def remove_relay(interaction: discord.Interaction):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM announcement_relays WHERE guild_id = ?', (str(interaction.guild_id),))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    if removed:
        await interaction.response.send_message("📡 Announcement relay disabled for this server.", ephemeral=True)
    else:
        await interaction.response.send_message("❌ No relay was configured for this server.", ephemeral=True)

# ----------------- RUNTIME TOGGLE COMMANDS -----------------
_FEATURE_CHOICES = [
    app_commands.Choice(name=label, value=key)
    for key, (_, label) in TOGGLEABLE_SETTINGS.items()
]

@bot.tree.command(name="true", description=f"Enable a {BOT_NAME} runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to enable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def enable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "true")
    await interaction.response.send_message(f"🟢 **{label}** enabled.", ephemeral=True)

@bot.tree.command(name="false", description=f"Disable a {BOT_NAME} runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to disable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def disable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "false")
    await interaction.response.send_message(f"🔴 **{label}** disabled.", ephemeral=True)

# ----------------- SYSTEM CONTROL -----------------
@bot.tree.command(name="shutdown", description=f"Power down {BOT_NAME} Core.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def shutdown(interaction: discord.Interaction):
    await interaction.response.send_message(f"🗡️ Powering down {BOT_NAME} Core. Goodbye!", ephemeral=True)
    await asyncio.sleep(1)
    await bot.close()

# ----------------- MALICIOUS GROUP WATCHLIST & USER SCAN -----------------
@bot.tree.command(name="mal-group-add", description="Add a VRChat group to the malicious watchlist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(group="grp_... ID or group name", reason="Why this group is flagged")
async def mal_group_add(interaction: discord.Interaction, group: str, reason: str = "No reason given"):
    await interaction.response.defer(ephemeral=True)
    group = group.strip()
    if group.startswith("grp_"):
        gid, gname = group, ""
    else:
        matches = await search_vrchat_groups(group)
        exact = [m for m in matches if m["name"].lower() == group.lower()]
        pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
        if not pick:
            await interaction.followup.send(
                f"🔍 Could not uniquely match VRChat group **{group}**. Use the `grp_...` ID instead.",
                ephemeral=True)
            return
        gid, gname = pick["id"], pick["name"]
    if not gname:
        # resolve display name from configured groups or leave blank
        gname = next((g["name"] for g in VRChat_GROUPS if g["id"] == gid), "")
    add_malicious_group(gid, gname, reason, interaction.user.display_name)
    await interaction.followup.send(
        f"🚩 **{gname or gid}** (`{gid}`) added to the malicious group watchlist — {reason}",
        ephemeral=True)

@bot.tree.command(name="mal-group-remove", description="Remove a VRChat group from the malicious watchlist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(group="grp_... ID to remove")
async def mal_group_remove(interaction: discord.Interaction, group: str):
    if remove_malicious_group(group.strip()):
        await interaction.response.send_message(f"✅ `{group.strip()}` removed from the watchlist.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ `{group.strip()}` is not on the watchlist.", ephemeral=True)

@bot.tree.command(name="mal-group-list", description="View the malicious VRChat group watchlist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def mal_group_list(interaction: discord.Interaction):
    rows = get_malicious_groups()
    if not rows:
        await interaction.response.send_message("📋 The malicious group watchlist is empty.", ephemeral=True)
        return
    lines = [f"🚩 **{name or gid}** (`{gid}`) — {reason} *(by {by}, {added[:10]})*"
             for gid, name, reason, by, added in rows[:20]]
    embed = discord.Embed(title="🚩 Malicious Group Watchlist", description="\n".join(lines), color=discord.Color.dark_red())
    embed.set_footer(text=f"{len(rows)} flagged group(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-scan", description="Scan a VRChat user for membership in malicious groups; flag and optionally kick.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(
    member="VRChat display name or usr_... ID",
    kick="Ban them from our VRChat groups if malicious groups are found",
)
async def vrc_scan(interaction: discord.Interaction, member: str, kick: bool = False):
    await interaction.response.defer(ephemeral=True)
    member = member.strip()

    # Resolve to a VRChat user ID: direct ID, DB roster, then live API search
    vrc_user_id, vrc_name = "", member
    if member.startswith("usr_"):
        vrc_user_id = member
    else:
        matches = find_vrc_member_by_name(member)
        exact = [m for m in matches if m[1].lower() == member.lower()]
        pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
        if pick:
            vrc_user_id, vrc_name = pick
        else:
            api_hits = await search_vrchat_users(member)
            exact_api = [u for u in api_hits if u["name"].lower() == member.lower()]
            pick_api = exact_api[0] if exact_api else (api_hits[0] if len(api_hits) == 1 else None)
            if not pick_api:
                await interaction.followup.send(
                    f"🔍 Could not uniquely identify VRChat user **{member}**. Use their `usr_...` ID.",
                    ephemeral=True)
                return
            vrc_user_id, vrc_name = pick_api["id"], pick_api["name"]

    try:
        user_groups = await fetch_vrchat_user_groups(vrc_user_id)
    except Exception as e:
        await interaction.followup.send(f"⚠️ VRChat lookup failed: {e}", ephemeral=True)
        return

    malicious = {g[0]: g for g in get_malicious_groups()}
    hits = [g for g in user_groups if g["groupId"] in malicious]

    embed = discord.Embed(title=f"🔍 Scan: {vrc_name}", color=discord.Color.orange())
    embed.add_field(name="🆔 VRChat ID", value=f"`{vrc_user_id}`", inline=False)
    embed.add_field(name="👥 Groups found", value=str(len(user_groups)), inline=True)

    if not hits:
        embed.add_field(name="✅ Result", value="No malicious group memberships detected.", inline=False)
        embed.color = discord.Color.green()
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    hit_lines = []
    for g in hits:
        mal = malicious[g["groupId"]]
        hit_lines.append(f"🚩 **{g['name']}** (`{g['groupId']}`) — {mal[2]}")
    embed.add_field(name=f"🚩 Malicious memberships ({len(hits)})", value="\n".join(hit_lines[:10]), inline=False)
    embed.color = discord.Color.dark_red()

    # Flag the user
    flag_vrc_user(vrc_user_id, vrc_name,
                  f"member of malicious group(s): {', '.join(g['name'] for g in hits[:5])}",
                  interaction.user.display_name, auto=False)

    results = [f"🚩 User flagged in vrc_flags."]
    if kick:
        for grp in VRCHAT_GROUPS:
            try:
                ok, detail = await vrchat_ban_user(vrc_user_id, grp["id"])
                results.append(f"{'✅' if ok else '❌'} Kick/ban ({grp['name']}): {detail}")
            except Exception as e:
                results.append(f"❌ Kick error ({grp['name']}): {e}")
    embed.add_field(name="⚡ Actions", value="\n".join(results), inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- MANUAL BLACKLIST COMMANDS -----------------
@bot.tree.command(name="blacklist-user", description=f"Manually blacklist a Discord user from all {BOT_NAME} commands.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(member="User to blacklist", reason="Why they are being blacklisted")
async def blacklist_user(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    add_discord_blacklist(member.id, member.name, reason, interaction.user.display_name)
    await interaction.response.send_message(
        f"🚫 **{member.display_name}** has been blacklisted from {BOT_NAME}. They can no longer use any commands.",
        ephemeral=True)

@bot.tree.command(name="unblacklist-user", description=f"Remove a Discord user from the {BOT_NAME} blacklist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(member="User to remove from blacklist")
async def unblacklist_user(interaction: discord.Interaction, member: discord.User):
    if remove_discord_blacklist(member.id):
        await interaction.response.send_message(f"✅ **{member}** has been removed from the blacklist.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ **{member}** is not on the blacklist.", ephemeral=True)

@bot.tree.command(name="blacklist-list", description=f"View the current {BOT_NAME} Discord blacklist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def blacklist_list(interaction: discord.Interaction):
    rows = get_discord_blacklist()
    if not rows:
        await interaction.response.send_message("📋 The Discord blacklist is empty.", ephemeral=True)
        return
    lines = [f"🚫 **{name}** (`{uid}`) — {reason} *(by {by}, {added[:10]})*"
             for uid, name, reason, by, added in rows[:20]]
    embed = discord.Embed(title="🚫 Discord Blacklist", description="\n".join(lines), color=discord.Color.dark_red())
    embed.set_footer(text=f"{len(rows)} blacklisted user(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-blacklist-add", description="Blacklist a VRChat user by display name or usr_ ID.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(member="VRChat display name or usr_... ID", reason="Why they are being blacklisted")
async def vrc_blacklist_add(interaction: discord.Interaction, member: str, reason: str = "No reason given"):
    await interaction.response.defer(ephemeral=True)
    member = member.strip()
    if member.startswith("usr_"):
        vrc_user_id, vrc_name = member, ""
    else:
        matches = find_vrc_member_by_name(member)
        exact = [m for m in matches if m[1].lower() == member.lower()]
        pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
        if not pick:
            await interaction.followup.send(
                f"🔍 Could not uniquely match **{member}** in the VRChat roster. "
                "Use their `usr_...` ID instead (visible via `/vrc-find`).", ephemeral=True)
            return
        vrc_user_id, vrc_name = pick
    add_vrc_blacklist(vrc_user_id, vrc_name or member, reason, interaction.user.display_name)
    await interaction.followup.send(
        f"🚫 **{vrc_name or member}** (`{vrc_user_id}`) has been added to the VRChat blacklist.",
        ephemeral=True)

@bot.tree.command(name="vrc-blacklist-remove", description="Remove a VRChat user from the blacklist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(member="VRChat display name or usr_... ID")
async def vrc_blacklist_remove(interaction: discord.Interaction, member: str):
    await interaction.response.defer(ephemeral=True)
    member = member.strip()
    if member.startswith("usr_"):
        vrc_user_id = member
    else:
        matches = find_vrc_blacklist_by_name(member)
        exact = [m for m in matches if m[1].lower() == member.lower()]
        pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
        if not pick:
            await interaction.followup.send(f"❌ No blacklist entry matching **{member}**.", ephemeral=True)
            return
        vrc_user_id = pick[0]
    if remove_vrc_blacklist(vrc_user_id):
        await interaction.followup.send(f"✅ `{vrc_user_id}` has been removed from the VRChat blacklist.", ephemeral=True)
    else:
        await interaction.followup.send(f"❌ `{vrc_user_id}` is not on the VRChat blacklist.", ephemeral=True)

@bot.tree.command(name="vrc-blacklist-list", description="View the current VRChat blacklist.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def vrc_blacklist_list(interaction: discord.Interaction):
    rows = get_vrc_blacklist()
    if not rows:
        await interaction.response.send_message("📋 The VRChat blacklist is empty.", ephemeral=True)
        return
    lines = [f"🚫 **{name or uid}** (`{uid}`) — {reason} *(by {by}, {added[:10]})*"
             for uid, name, reason, by, added in rows[:20]]
    embed = discord.Embed(title="🚫 VRChat Blacklist", description="\n".join(lines), color=discord.Color.dark_red())
    embed.set_footer(text=f"{len(rows)} blacklisted user(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ----------------- MODERATION COMMANDS -----------------
BAN_DURATION_CHOICES = [
    app_commands.Choice(name=f"{d} days", value=d) for d in (5, 10, 15, 20, 25, 30)
]

class BanReasonModal(discord.ui.Modal, title="Ban Reason"):
    reason = discord.ui.TextInput(
        label="Why is this user being banned?",
        style=discord.TextStyle.long,
        placeholder="e.g. harassment in VC, spam, ToS violation...",
        max_length=500,
        required=True,
    )

    def __init__(self, target_id: int, target_name: str, days: int, vrc_name: str,
                 banned_by_id: int, banned_by_name: str):
        super().__init__()
        self.target_id = target_id
        self.target_name = target_name
        self.days = days
        self.vrc_name = vrc_name
        self.banned_by_id = banned_by_id
        self.banned_by_name = banned_by_name

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        reason = str(self.reason)
        expires_at = int(datetime.now(timezone.utc).timestamp()) + self.days * 86400
        expires_str = datetime.fromtimestamp(expires_at, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

        # Resolve VRChat identity: explicit name first, else fuzzy-match the Discord name
        vrc_user_id, vrc_display = "", ""
        queries = [self.vrc_name] if self.vrc_name else [self.target_name]
        for q in queries:
            if not q:
                continue
            matches = find_vrc_member_by_name(q)
            exact = [m for m in matches if m[1].lower() == q.lower()]
            pick = exact[0] if exact else (matches[0] if len(matches) == 1 else None)
            if pick:
                vrc_user_id, vrc_display = pick
                break

        results = []

        # 1. Discord server ban
        try:
            await interaction.guild.ban(
                discord.Object(id=self.target_id),
                reason=f"[{BOT_NAME}] {reason} ({self.days} days)",
                delete_message_seconds=86400,
            )
            results.append("✅ Discord server ban")
        except discord.Forbidden:
            results.append("❌ Discord ban failed — bot lacks Ban Members permission")
        except discord.NotFound:
            results.append("⚠️ Discord ban skipped — user not found / already gone")
        except Exception as e:
            results.append(f"❌ Discord ban error: {e}")

        # 2. VRChat group ban (all configured groups)
        if vrc_user_id:
            for g in VRCHAT_GROUPS:
                try:
                    ok, detail = await vrchat_ban_user(vrc_user_id, g["id"])
                    results.append(f"{'✅' if ok else '❌'} VRChat ({g['name']}): {detail}")
                except Exception as e:
                    results.append(f"❌ VRChat ban error ({g['name']}): {e}")
        else:
            results.append("➖ VRChat ban skipped — no matching roster member found")

        if vrc_user_id and is_vrc_blacklisted(vrc_user_id):
            results.append("⚠️ Target is on the VRChat blacklist — review before proceeding.")

        # 3. Record in ban ledger
        add_ban(
            discord_id=self.target_id,
            discord_name=self.target_name,
            reason=reason,
            banned_by=self.banned_by_name,
            days=self.days,
            vrc_user_id=vrc_user_id,
            vrc_name=vrc_display,
        )

        embed = discord.Embed(
            title=f"🔨 {self.target_name} banned for {self.days} days",
            description="\n".join(results),
            color=discord.Color.dark_red(),
        )
        embed.add_field(name="📋 Reason", value=reason, inline=False)
        embed.add_field(name="⏳ Expires", value=expires_str, inline=True)
        embed.add_field(name="🛡️ Issued by", value=self.banned_by_name, inline=True)
        if vrc_display:
            embed.add_field(name="🕶️ VRChat", value=f"{vrc_display} (`{vrc_user_id}`)", inline=False)
        embed.set_footer(text=f"{BOT_NAME} moderation • /unban for early release")
        await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="ban", description=f"Ban a member from this server and the VRChat group for a set duration.")
@app_commands.checks.has_permissions(ban_members=True)
@authorized_only()
@app_commands.describe(
    member="Member to ban",
    duration="How long the ban lasts",
    vrc_name="VRChat display name (auto-matched from Discord name if blank)",
)
@app_commands.choices(duration=BAN_DURATION_CHOICES)
async def ban_member(interaction: discord.Interaction, member: discord.Member, duration: int, vrc_name: str = ""):
    await interaction.response.send_modal(
        BanReasonModal(
            target_id=member.id,
            target_name=member.display_name,
            days=duration,
            vrc_name=vrc_name.strip(),
            banned_by_id=interaction.user.id,
            banned_by_name=interaction.user.display_name,
        )
    )

@bot.tree.command(name="unban", description=f"Lift an active {BOT_NAME} ban early (Discord + VRChat).")
@app_commands.checks.has_permissions(ban_members=True)
@authorized_only()
@app_commands.describe(member="Banned user to release")
async def unban_member(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    ban = get_ban_by_discord_id(member.id)
    if not ban:
        await interaction.followup.send(f"❌ No active {BOT_NAME} ban found for **{member}**.", ephemeral=True)
        return

    results = []
    try:
        for guild in interaction.client.guilds:
            await guild.unban(member, reason=f"[{BOT_NAME}] manual unban by {interaction.user.display_name}")
        results.append("✅ Discord unban")
    except discord.NotFound:
        results.append("⚠️ Discord: user was not banned (already released)")
    except discord.Forbidden:
        results.append("❌ Discord unban failed — bot lacks Ban Members permission")
    except Exception as e:
        results.append(f"❌ Discord unban error: {e}")

    if ban.get("vrc_user_id"):
        for g in VRCHAT_GROUPS:
            try:
                ok, detail = await vrchat_unban_user(ban["vrc_user_id"], g["id"])
                results.append(f"{'✅' if ok else '❌'} VRChat ({g['name']}): {detail}")
            except Exception as e:
                results.append(f"❌ VRChat unban error ({g['name']}): {e}")

    deactivate_ban(ban["id"])
    embed = discord.Embed(
        title=f"🕊️ {member} unbanned",
        description="\n".join(results),
        color=discord.Color.green(),
    )
    embed.add_field(name="📋 Original reason", value=ban["reason"], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- APP COMMAND ERROR HANDLER -----------------
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Command locked: You lack the security clearance required to authorize this command."
    elif isinstance(error, app_commands.CheckFailure):
        uid = interaction.user.id if interaction.user else None
        if uid and is_discord_blacklisted(uid):
            msg = f"⛔ Access denied: you are blacklisted from {BOT_NAME}."
        elif uid and is_banned(uid):
            msg = f"⛔ Access denied: you are currently banned from {BOT_NAME}."
        else:
            msg = f"⛔ Access denied: your signature is not on {BOT_NAME}'s authorized roster."
    else:
        print(f"Unhandled app command error: {error}")
        msg = f"⚠️ Command execution error: {error}"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.NotFound:
        pass  # Interaction token expired; nothing we can respond to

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
</form>"""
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
            if APP_MODE not in ("discord", "all"):
                print(f"⚠️ Unknown APP_MODE '{APP_MODE}' — defaulting to 'all'.")
            bot.run(DISCORD_TOKEN)
