"""Join gate: new members get the Unverified role until they verify.

The website verifies applicants and the backend records referral decisions.
The gate is inert until a role named VERIFY_UNVERIFIED_ROLE exists in the guild.
"""
import asyncio
import os
import random
import re
from datetime import timedelta

import aiohttp
import discord
from backend import BACKEND_HEADERS
from discord.ext import commands, tasks
from dotenv import load_dotenv

from cogs.tickets import STAFF_ROLE, find_ticket_channel, post_panel

load_dotenv()

GUILD_ID = int(os.getenv("GUILD_ID", "0"))
UNVERIFIED_ROLE = os.getenv("VERIFY_UNVERIFIED_ROLE", "Unverified")
APPLICANT_ROLE = os.getenv("VERIFY_APPLICANT_ROLE", "Applicant")
GUEST_ROLE = os.getenv("VERIFY_GUEST_ROLE", "Guest")
LOG_CHANNEL_ID = int(os.getenv("VERIFY_LOG_CHANNEL_ID") or 0)
VOUCH_TIMEOUT_HOURS = float(os.getenv("VERIFY_VOUCH_TIMEOUT_HOURS") or 24)
# 0 disables the auto-kick.
KICK_AFTER_HOURS = float(os.getenv("VERIFY_KICK_AFTER_HOURS") or 48)
# Where newly verified members are announced. 0 disables the announcement.
WELCOME_CHANNEL_ID = int(os.getenv("VERIFY_WELCOME_CHANNEL_ID") or 0)

# Discord's own random join messages, posted once someone verifies instead of
# when they join (turn off Discord's join message in the server settings).
WELCOME_MESSAGES = (
    "{user} joined the party.",
    "{user} is here.",
    "Welcome, {user}. We hope you brought pizza.",
    "A wild {user} appeared.",
    "{user} just landed.",
    "{user} just slid into the server.",
    "{user} just showed up!",
    "Welcome {user}. Say hi!",
    "{user} hopped into the server.",
    "Everyone welcome {user}!",
    "Glad you're here, {user}.",
    "Good to see you, {user}.",
    "Yay you made it, {user}!",
)

TOPIC_PATTERN = re.compile(r"^verify-vouch newcomer=(\d+) friend=(\d+)$")

# How each newcomer joined: "vanity" (the server's custom link), "invite" (anyone's
# own invite) or "unknown". Discord doesn't tell bots, so compare invite use counts
# before and after each join. Kept in memory: after a restart, earlier joins are unknown.
VANITY = object()
join_sources = {}
_invite_uses = None
_invite_lock = asyncio.Lock()


async def invite_uses(guild):
    """Use count per invite code, plus the vanity link. Needs Manage Server."""
    uses = {invite.code: invite.uses or 0 for invite in await guild.invites()}
    if "VANITY_URL" in guild.features:
        vanity = await guild.vanity_invite()
        if vanity is not None:
            uses[VANITY] = vanity.uses or 0
    return uses


async def snapshot_invites(guild):
    global _invite_uses
    async with _invite_lock:
        try:
            _invite_uses = await invite_uses(guild)
        except Exception as error:  # never let invite tracking break startup
            _invite_uses = None
            print(f"[verify] can't read invites, join sources will be unknown: {error!r}")


async def record_join(member):
    global _invite_uses
    async with _invite_lock:
        before = _invite_uses
        try:
            after = await invite_uses(member.guild)
        except Exception as error:  # never let invite tracking break the join gate
            print(f"[verify] can't read invites on join: {error!r}")
            after = None
        _invite_uses = after
        source = "unknown"
        if before is not None and after is not None:
            # Exactly one count went up when one person joined. Simultaneous joins,
            # or an invite deleted on its last use, leave the source unknown.
            used = [code for code, count in after.items() if count > before.get(code, 0)]
            if len(used) == 1:
                source = "vanity" if used[0] is VANITY else "invite"
        join_sources[member.id] = source


async def set_nickname(member, rsn):
    """Set the member's nickname to their RSN. Returns False if Discord refused."""
    try:
        await member.edit(nick=rsn, reason="Verified RSN")
        return True
    except discord.HTTPException:
        # Forbidden for the server owner and anyone above the bot's top role.
        return False


def vouch_topic(newcomer_id: int, friend_id: int) -> str:
    return f"verify-vouch newcomer={newcomer_id} friend={friend_id}"


def parse_vouch_topic(topic):
    """Return (newcomer_id, friend_id) for a vouch channel, else None."""
    match = TOPIC_PATTERN.match(topic or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def get_role(guild, name):
    return discord.utils.get(guild.roles, name=name)


async def log(guild, text):
    channel = guild.get_channel(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None
    if channel is None:
        print(f"[verify] {text}")
        return
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as error:
        print(f"[verify] {text} (log channel failed: {error})")


async def welcome(member):
    """Announce a newly verified member, like Discord's join message. Never raises."""
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID) if WELCOME_CHANNEL_ID else None
    if channel is None:
        return
    text = random.choice(WELCOME_MESSAGES).format(user=member.mention)
    try:
        # Include the user in Discord's resolved mentions, even for clients
        # that haven't cached this new guild member yet.
        await channel.send(text, allowed_mentions=discord.AllowedMentions(
            users=[member], roles=False, everyone=False, replied_user=False))
    except discord.HTTPException as error:
        print(f"[verify] welcome for {member} failed: {error}")


class VouchView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def resolve(self, interaction, accept):
        channel = interaction.channel
        parsed = parse_vouch_topic(channel.topic)
        if (not parsed or interaction.guild.id != GUILD_ID or interaction.user.id != parsed[1]
                or get_role(interaction.guild, UNVERIFIED_ROLE) in interaction.user.roles):
            await interaction.response.send_message("Only the invited referrer can answer.", ephemeral=True)
            return
        if discord.utils.utcnow() - channel.created_at > timedelta(hours=VOUCH_TIMEOUT_HOURS):
            await interaction.response.send_message("This request expired.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        payload = {"channel": str(channel.id), "friend": str(interaction.user.id),
                   "discord_id": str(parsed[0]), "accept": accept}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                async with session.post(f"{os.getenv('BACKEND_URL')}/verification/answer",
                                        headers=BACKEND_HEADERS, json=payload) as response:
                    if response.status == 200:
                        await channel.delete(reason="Referral resolved")
                        return
                    if not accept and response.status == 503:
                        await interaction.followup.send(
                            "Couldn’t confirm the kick. Please retry the decline.", ephemeral=True)
                        return
        except (aiohttp.ClientError, TimeoutError):
            pass
        await interaction.followup.send("Couldn’t resolve this request. It may have expired.", ephemeral=True)

    @discord.ui.button(label="Yes, I invited them", style=discord.ButtonStyle.green, custom_id="website:accept")
    async def yes(self, button, interaction):
        await self.resolve(interaction, True)

    @discord.ui.button(label="No, decline and kick", style=discord.ButtonStyle.red, custom_id="website:decline")
    async def no(self, button, interaction):
        await self.resolve(interaction, False)


def eligible_inviter(friend, user_id, unverified):
    return friend.id != user_id and not friend.bot and unverified not in friend.roles


def search_inviters(guild, user_id, query):
    member = guild.get_member(user_id)
    unverified = get_role(guild, UNVERIFIED_ROLE)
    query = query.strip().removeprefix("@").casefold()
    if (not member or member.bot or not unverified or unverified not in member.roles
            or not 2 <= len(query) <= 32):
        return []
    matches = []
    for friend in guild.members:
        if not eligible_inviter(friend, user_id, unverified):
            continue
        names = [friend.name.casefold(), friend.display_name.casefold()]
        if any(query in name for name in names):
            rank = 0 if query in names else 1 if any(n.startswith(query) for n in names) else 2
            matches.append((rank, friend.name, friend))
    matches.sort(key=lambda item: item[:2])
    return [{"id": str(friend.id), "name": friend.name, "display": friend.display_name}
            for _, _, friend in matches[:8]]


async def request_referral(guild, member, friend_id, unverified):
    friend = await guild.fetch_member(friend_id)
    if not eligible_inviter(friend, member.id, unverified):
        return "invalid_friend"
    allow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                        mention_everyone=False)
    channel = await guild.create_text_channel(
        f"vouch-{member.id}", topic=vouch_topic(member.id, friend.id),
        overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False),
                    guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
                    member: allow, friend: allow}, reason="Verified referral request")
    try:
        await channel.send(
            f"{friend.mention}, {member.mention} says you invited them. "
            "Accept to give them Guest access. Declining will kick them from the server.",
            view=VouchView(), allowed_mentions=discord.AllowedMentions(users=[friend], roles=False, everyone=False))
    except discord.HTTPException:
        await channel.delete(reason="Could not post referral")
        raise
    expires = channel.created_at + timedelta(hours=VOUCH_TIMEOUT_HOURS)
    return {"status": "waiting", "channel": str(channel.id), "expires": expires.isoformat()}


async def verify_member(guild, user_id, rsn, mode="applicant", friend=None, channel_id=None):
    # Read current roles from Discord, including after retries and rejoins.
    member = await guild.fetch_member(user_id)
    unverified = get_role(guild, UNVERIFIED_ROLE)
    if mode == "decline":
        channel = guild.get_channel(channel_id)
        if (not unverified or not channel or not friend
                or parse_vouch_topic(channel.topic) != (user_id, friend)):
            return "misconfigured"
        # A stale referral must never remove someone who rejoined or gained access.
        if (member.bot or unverified not in member.roles or not member.joined_at
                or member.joined_at > channel.created_at
                or any(role.name in (APPLICANT_ROLE, GUEST_ROLE, STAFF_ROLE) for role in member.roles)):
            return "ineligible"
        await member.kick(reason=f"Referral declined by Discord member {friend} in channel {channel_id}")
        return "kicked"
    if mode == "status":
        if not unverified or member.bot:
            return "misconfigured"
        if unverified not in member.roles:
            return "verified"
        return {"status": "unverified", "join": join_sources.get(user_id, "unknown")}
    role = get_role(guild, APPLICANT_ROLE if mode == "applicant" else GUEST_ROLE)
    if not unverified or not role or unverified == role:
        return "misconfigured"
    if member.bot or unverified not in member.roles:
        return "ineligible"
    if mode != "guest" and any(parsed and parsed[0] == user_id
                               for parsed in (parse_vouch_topic(c.topic) for c in guild.text_channels)):
        return "pending"
    if mode == "request" and friend:
        return await request_referral(guild, member, friend, unverified)
    if mode not in ("guest", "applicant") or (mode == "applicant" and not rsn):
        return "ineligible"
    await member.add_roles(role, reason="Website verification")
    await member.remove_roles(unverified, reason="Website verification")
    if mode == "applicant":
        await set_nickname(member, rsn)
    join_sources.pop(user_id, None)
    await welcome(member)
    return "verified"


class VerifyPanel(discord.ui.View):
    def __init__(self, url):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Verify with Stability", url=url))


class Verify(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.views_added = False

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.views_added:
            self.bot.add_view(VouchView())
            self.views_added = True
        guild = self.bot.get_guild(GUILD_ID)
        if guild is not None:
            await snapshot_invites(guild)
        if not self.sweep.is_running():
            self.sweep.start()

    def cog_unload(self):
        self.sweep.cancel()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.guild.id != GUILD_ID or member.bot:
            return
        unverified = get_role(member.guild, UNVERIFIED_ROLE)
        if unverified is not None:
            await member.add_roles(unverified, reason="New member")
        await record_join(member)

    @discord.slash_command(
        name="verify-panel", description="Staff: post the verification link in this channel",
        guild_ids=[GUILD_ID], default_member_permissions=discord.Permissions(manage_guild=True))
    async def verify_panel(self, ctx):
        url = os.getenv("VERIFY_URL", "")
        if not url.startswith("https://"):
            await ctx.respond("Configure VERIFY_URL with the HTTPS verification page first.", ephemeral=True)
            return
        # Once verified there is nothing left to do here, so only the unverified
        # (and staff) see the channel. Without the role the gate is inert: leave it visible.
        unverified = get_role(ctx.guild, UNVERIFIED_ROLE)
        visible_to = [role for role in (unverified, get_role(ctx.guild, STAFF_ROLE)) if role is not None]
        await post_panel(
            ctx, "**Welcome to Stability!** Sign in with Discord and complete the security check "
            "on our website. Then enter your RSN or choose the friend who invited you.", VerifyPanel(url),
            only_visible_to=visible_to if unverified is not None else None)

    @tasks.loop(minutes=10)
    async def sweep(self):
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None:
            return
        try:
            await self.run_sweep(guild)
        except Exception as error:  # keep the loop alive; one bad pass must not end the gate
            print(f"[verify] sweep failed: {error!r}")

    @sweep.before_loop
    async def before_sweep(self):
        await self.bot.wait_until_ready()

    async def run_sweep(self, guild):
        unverified = get_role(guild, UNVERIFIED_ROLE)
        if unverified is None:
            return
        now = discord.utils.utcnow()

        # Close vouch requests that timed out or whose newcomer has left.
        for channel in guild.text_channels:
            parsed = parse_vouch_topic(channel.topic)
            if parsed is None:
                continue
            newcomer = guild.get_member(parsed[0])
            if newcomer is None:
                await channel.delete(reason="Vouch request: newcomer left")
            elif now - channel.created_at > timedelta(hours=VOUCH_TIMEOUT_HOURS):
                await channel.delete(reason="Vouch request timed out")
                await log(guild, f"Vouch request from {newcomer.mention} to <@{parsed[1]}> timed out.")

        for member in list(guild.members):
            # Only ever act on people who joined after the gate existed, so
            # long-standing members are never tagged or kicked by this loop.
            if member.bot or member.joined_at is None or member.joined_at < unverified.created_at:
                continue
            if len(member.roles) == 1:
                # Joined while the bot was down or the join event was missed.
                await member.add_roles(unverified, reason="New member (missed on join)")
            elif unverified in member.roles and KICK_AFTER_HOURS > 0 \
                    and now - member.joined_at > timedelta(hours=KICK_AFTER_HOURS):
                if find_ticket_channel(guild, member.id) is not None:
                    continue  # waiting on staff, not idle
                await member.kick(reason=f"Did not verify within {KICK_AFTER_HOURS:g} hours")
                await log(guild, f"{member.mention} (`{member}`) kicked: did not verify within {KICK_AFTER_HOURS:g} hours.")
