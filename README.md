# Angel Vision

Lightweight Python Discord bot — full Chen's Sword capability parity plus manual blacklists for Discord and VRChat users. Tracks multiple VRChat groups, AI chat, timed moderation bans, and cross-server announcement relay.

## Commands

| Command | Access | Purpose |
|---|---|---|
| `/setup-alerts` | admin + roster | Map VC alert channel |
| `/analytics-summary` | roster | Server member/voice stats from SQLite |
| `/dm-user` | admin + roster | DM a member |
| `/broadcast-role` | admin + roster | Post announcement embed to a channel, relays to webhook if configured |
| `/set-relay` / `/remove-relay` | admin + roster | Forward announcements to another server's webhook |
| `/authorize-user` / `/deauthorize-user` / `/authorized-list` | admin | Manage command access roster |
| `/true` / `/false` | admin + roster | Toggle runtime features (`background-sync`, `vrc-sync`) |
| `/shutdown` | admin + roster | Power down the bot |
| `/vrc-members` | roster | Live VRChat group roster with status (group picker when multiple configured) |
| `/vrc-find` | roster | Look up a member's engagement metrics (optional group filter, 🚫 blacklist badge) |
| `/ask` | roster | Gemini AI chat (per-user memory, `reset:true` clears) |
| `/ban` | ban perm + roster | Ban member from Discord server AND all VRChat groups; reason modal, 5–30 day presets, auto-expiry |
| `/unban` | ban perm + roster | Lift an active ban early (Discord + VRChat) |
| `/blacklist-user` / `/unblacklist-user` / `/blacklist-list` | admin + roster | Manual Discord blacklist — blocks ALL commands permanently |
| `/vrc-blacklist-add` / `/vrc-blacklist-remove` / `/vrc-blacklist-list` | admin + roster | Manual VRChat blacklist by name or `usr_` ID — badges in roster/find, warns on ban |

## Stack

- `discord.py` 2.7 + `app_commands` (slash commands)
- SQLite (`angel_vision.db`) — members, analytics, authorized roster, settings, VRChat roster (multi-group), bans, blacklists
- VRChat API — group roster sync (hourly, multi-group), TOTP auto-auth, group ban/unban
- Google Gemini API — `/ask` chat

## Configuration (`.env`, never committed)

```
DISCORD_TOKEN=...              # Angel Vision bot token (create in Discord Dev Portal)
VRCHAT_USERNAME=...
VRCHAT_PASSWORD=...
VRCHAT_GROUP_ID=grp_...
VRCHAT_GROUP_NAME=Angel Hoppous
VRCHAT_GROUP_ID_2=grp_...     # optional extra groups (up to 3)
VRCHAT_GROUP_NAME_2=The Hoppou of the Stars
VRCHAT_AUTH_COOKIE=...
VRCHAT_TFA_COOKIE=...
VRCHAT_TOTP_SECRET=...
GEMINI_API_KEY=...
GEMINI_MODEL=gemini-3.5-flash
BOT_NAME=Angel Vision         # optional
DB_FILE=angel_vision.db       # optional
```

## Modes (choose from menu in `start_angel_vision.bat` — one process at a time)

| Option | Mode | What runs |
|---|---|---|
| `1` | `discord` | Discord bot only — all slash commands + VRChat sync |
| `2` | `vrc` | VRChat tracker only — hourly roster sync + local dashboard, **no Discord token needed** |
| `3` | `all` | Everything — Discord bot + dashboard (default) |

Or run directly: `python main.py [discord|vrc|all]` (or `APP_MODE` env var).

The VRChat-only mode serves a local dashboard (default `http://localhost:8377`,
change with `DASHBOARD_PORT`; set `DASHBOARD_HOST=0.0.0.0` for LAN/Quest access)
showing per-group rosters with live status, 🚫 blacklist and 🚩 bot-flag badges,
manual flag/unflag buttons, suspect-name auto-flagging, blacklist totals, and
active bans. JSON API at `/api/summary`.

### Quest 3 / mobile access

The dashboard is a web page — any device on the same Wi-Fi can open it:

1. On the PC, set `DASHBOARD_HOST=0.0.0.0` in `.env` and start mode `2` or `3`.
2. Find the PC's LAN IP: `ipconfig` → **IPv4 Address** (e.g. `192.168.1.42`).
3. On Quest 3: open the **Browser** app (Horizon OS v74+, in the app library or via search).
4. Navigate to `http://<PC-IP>:8377` — e.g. `http://192.168.1.42:8377`.

Notes:
- First connection may trigger a Windows Firewall prompt for `python.exe` — allow **Private networks**.
- Verify on a phone browser first if the Quest can't connect.
- If the Quest has no Browser app, sideload **Pigasus**/**CloudHead** via SideQuest, or view the dashboard through PCVR.
- `127.0.0.1` (default) = this PC only; `0.0.0.0` = whole LAN.

## Setup

```bash
python -m venv venv
venv\Scripts\activate          # Windows
pip install -r requirements.txt
# fill in .env, then:
python main.py
```

Set `FORCE_SYNC_COMMANDS = True` in `main.py` for the first boot so slash commands register, then set it back to `False`.

## Access model

- **Authorized roster** (`/authorize-user`): gates most commands.
- **Timed bans** (`/ban`): Discord + VRChat, auto-expire.
- **Discord blacklist** (`/blacklist-user`): permanent, blocks every command — independent of bans/roster.
- **VRChat blacklist** (`/vrc-blacklist-add`): flags users in roster/find output and warns during `/ban`.
