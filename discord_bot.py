"""Discord bot module — only imported in discord/all modes.
All shared helpers (DB, VRChat API, OSC, Gemini) come from main.py (__main__).
"""
import sys
import discord
from discord import app_commands
from discord.ext import tasks

_core = sys.modules.get("__main__")
if _core is None or not hasattr(_core, "get_setting"):
    import main as _core
globals().update({k: v for k, v in vars(_core).items() if not k.startswith("__")})
del _core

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

@bot.tree.command(name="vrc-instance-scan", description="Scan everyone in your current VRChat instance for malicious group membership.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def vrc_instance_scan(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        result = await scan_current_instance()
    except Exception as e:
        await interaction.followup.send(f"⚠️ Instance scan failed: {e}", ephemeral=True)
        return
    embed = discord.Embed(title="🔍 Instance Scan Complete", color=discord.Color.orange())
    embed.add_field(name="👥 Instance", value=f"`{result['location']}`", inline=False)
    embed.add_field(name="👤 Occupants", value=str(result["total"]), inline=True)
    embed.add_field(name="🔎 Checked", value=str(result["checked"]), inline=True)
    embed.add_field(name="🚩 Flagged", value=str(len(result["flagged"])), inline=True)
    if result["errors"]:
        embed.add_field(name="⚠️ Errors", value=str(result["errors"]), inline=True)
    if result["flagged"]:
        lines = []
        for f in result["flagged"][:10]:
            hits = ", ".join(h["name"] for h in f["hits"][:3])
            lines.append(f"🚩 **{f['name']}** — {hits}")
        embed.add_field(name="Flagged users", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="✅ Result", value="No malicious group memberships found in this instance.", inline=False)
    embed.set_footer(text=f"Scanned {result['scanned_at']} UTC • flags applied automatically")
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-instance-users", description="List everyone in your current VRChat instance.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def vrc_instance_users(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        info = await fetch_vrchat_self_info()
        location = info.get("location") or ""
        if not location:
            await interaction.followup.send("🕶️ You're not in a VRChat instance right now.", ephemeral=True)
            return
        occupants = await fetch_instance_occupants(location)
        details = await fetch_instance_details(location)
        world_info = await fetch_world_info(details.get("worldId") or "")
        owner_info = await fetch_user_brief(details.get("ownerId") or "")
    except Exception as e:
        await interaction.followup.send(f"⚠️ Lookup failed: {e}", ephemeral=True)
        return
    flagged_ids = {r[0] for r in get_vrc_flags()}
    bl_ids = {r[0] for r in get_vrc_blacklist()}
    lines = []
    for u in occupants:
        badges = (" 🚩" if u["id"] in flagged_ids else "") + (" 🚫" if u["id"] in bl_ids else "")
        icon = {"active": "🟢", "join me": "🔗", "ask me": "❓", "busy": "🔴"}.get(u["status"], "⚪")
        lines.append(f"{icon} **{u['name']}** — {u['status']}{badges}")
    if len(lines) > 40:
        lines = lines[:40] + [f"... and {len(occupants) - 40} more"]
    world_name = world_info.get("name") or details.get("worldId") or location.split(":")[0]
    capacity = details.get("capacity") or "?"
    n_users = details.get("n_users") or details.get("userCount") or len(occupants)
    region = details.get("region") or "?"
    owner = owner_info.get("displayName") or details.get("ownerId") or "?"
    embed = discord.Embed(title=f"👥 Instance Occupants ({len(occupants)})",
                          description="\n".join(lines), color=discord.Color.dark_purple())
    embed.add_field(name="🌍 World", value=_esc(world_name)[:256], inline=True)
    embed.add_field(name="👥 Users", value=f"{n_users}/{capacity} • {region}", inline=True)
    embed.add_field(name="🏠 Owner", value=_esc(owner)[:256], inline=True)
    embed.set_footer(text=location)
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


def run():
    """Entry point for discord/all modes — starts the Discord gateway connection."""
    bot.run(DISCORD_TOKEN)
