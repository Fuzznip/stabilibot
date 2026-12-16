"""Join gate: new members get the Unverified role until they verify.

Everything is derived from Discord state (roles, join dates, channel topics), so
nothing is lost on restart and no database is involved. The gate is inert until
a role named VERIFY_UNVERIFIED_ROLE exists in the guild.
"""
import asyncio
import os
import random
import re
from datetime import timedelta

import aiohttp
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

from cogs.tickets import STAFF_ROLE, TicketPanel, find_ticket_channel, post_panel

load_dotenv()

GUILD_ID = int(os.getenv("GUILD_ID", "0"))
UNVERIFIED_ROLE = os.getenv("VERIFY_UNVERIFIED_ROLE", "Unverified")
GUEST_ROLE = os.getenv("VERIFY_GUEST_ROLE", "Guest")
APPLICANT_ROLE = os.getenv("VERIFY_APPLICANT_ROLE", "Applicant")
LOG_CHANNEL_ID = int(os.getenv("VERIFY_LOG_CHANNEL_ID") or 0)
VOUCH_TIMEOUT_HOURS = float(os.getenv("VERIFY_VOUCH_TIMEOUT_HOURS") or 24)
# 0 disables the auto-kick.
KICK_AFTER_HOURS = float(os.getenv("VERIFY_KICK_AFTER_HOURS") or 48)
# Total level an account needs to join the clan.
MIN_TOTAL_LEVEL = int(os.getenv("VERIFY_MIN_TOTAL_LEVEL") or 1750)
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

RSN_PATTERN = re.compile(r"[A-Za-z0-9 _-]{1,12}")
HISCORES_URL = "https://secure.runescape.com/m=hiscore_oldschool/index_lite.ws"
HISCORES_ATTEMPTS = 4
HISCORES_RETRY_DELAY = 1.5
TOPIC_PATTERN = re.compile(r"^verify-vouch newcomer=(\d+) friend=(\d+)$")


def valid_rsn(text: str) -> bool:
    return bool(RSN_PATTERN.fullmatch(text)) and bool(text.strip())


def parse_total_level(body: str):
    """Total level from an index_lite response (first line is `rank,level,xp` for Overall), else None."""
    try:
        return max(int(body.splitlines()[0].split(",")[1]), 0)
    except (IndexError, ValueError):
        return None


async def hiscores_total(rsn: str):
    """The account's total level, False if the name is not on the OSRS hiscores, None if the lookup failed."""
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "stabilibot"}) as session:
        # The endpoint intermittently answers 502 for names that exist, so retry.
        for attempt in range(HISCORES_ATTEMPTS):
            if attempt:
                await asyncio.sleep(HISCORES_RETRY_DELAY)
            try:
                async with session.get(HISCORES_URL, params={"player": rsn}) as response:
                    if response.status == 200:
                        return parse_total_level(await response.text())
                    if response.status == 404:
                        return False
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
    return None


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


def vouch_problem(newcomer, friend, unverified):
    """Why `friend` cannot vouch for `newcomer`, or None if they can."""
    if not isinstance(friend, discord.Member):
        return "That person is not in this server."
    if friend.id == newcomer.id:
        return "You can't pick yourself."
    if friend.bot:
        return "You can't pick a bot."
    if unverified in friend.roles:
        return "That person hasn't been verified yet, so they can't vouch for you."
    return None


def find_vouch_channel(guild, newcomer_id):
    for channel in guild.text_channels:
        parsed = parse_vouch_topic(channel.topic)
        if parsed and parsed[0] == newcomer_id:
            return channel
    return None


async def log(guild, text):
    channel = guild.get_channel(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None
    if channel is None:
        print(f"[verify] {text}")
        return
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as error:
        print(f"[verify] {text} (log channel failed: {error})")


async def admit(member, role_name, reason):
    """Swap Unverified for `role_name`. Returns False if the role is missing."""
    guild = member.guild
    role = get_role(guild, role_name)
    if role is None:
        return False
    await member.add_roles(role, reason=reason)
    unverified = get_role(guild, UNVERIFIED_ROLE)
    if unverified in member.roles:
        await member.remove_roles(unverified, reason=reason)
    return True


async def welcome(member):
    """Announce a newly verified member, like Discord's join message. Never raises."""
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID) if WELCOME_CHANNEL_ID else None
    if channel is None:
        return
    text = random.choice(WELCOME_MESSAGES).format(user=member.mention)
    try:
        # Discord's join message shows the mention without pinging; so does this.
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as error:
        print(f"[verify] welcome for {member} failed: {error}")


async def needs_verifying(interaction):
    """True if the clicker is Unverified; otherwise tells them and returns False."""
    unverified = get_role(interaction.guild, UNVERIFIED_ROLE)
    if unverified is not None and unverified in interaction.user.roles:
        return True
    await interaction.response.send_message("You're already verified.", ephemeral=True)
    return False


class RsnModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Looking for a clan")
        self.rsn = discord.ui.InputText(label="Your RuneScape name", min_length=1, max_length=12)
        self.add_item(self.rsn)

    async def callback(self, interaction: discord.Interaction):
        rsn = (self.rsn.value or "").strip()
        if not valid_rsn(rsn):
            await interaction.response.send_message(
                "That doesn't look like a RuneScape name. Press the button again to retry.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        member = interaction.user
        total = await hiscores_total(rsn)
        if total is None:
            await interaction.followup.send(
                "Couldn't reach the hiscores to check that name. Try again in a few minutes, "
                "or open a ticket and a staff member will verify you.", view=TicketPanel(), ephemeral=True)
            await log(interaction.guild, f"Hiscores lookup failed while verifying {member.mention} (RSN `{rsn}`).")
            return
        if total is False:
            await interaction.followup.send(
                f"`{rsn}` couldn't be found on the OSRS hiscores. Please reach out to a staff member "
                "by opening a ticket below.", view=TicketPanel(), ephemeral=True)
            await log(interaction.guild, f"{member.mention} tried to verify with `{rsn}`, which isn't on the hiscores.")
            return
        if not await admit(member, APPLICANT_ROLE, f"Verified with RSN {rsn}"):
            await interaction.followup.send("Verification isn't set up correctly. Please tell a staff member.", ephemeral=True)
            await log(interaction.guild, f"Role `{APPLICANT_ROLE}` is missing; could not verify {member.mention}.")
            return
        renamed = await set_nickname(member, rsn)
        await welcome(member)
        nickname_note = f" Your nickname is now `{rsn}`." if renamed else ""
        if total < MIN_TOTAL_LEVEL:
            result = (
                f"You're verified.{nickname_note} However, `{rsn}` has a total level of {total}, and the clan "
                f"needs {MIN_TOTAL_LEVEL} to join, so you don't meet the minimum requirements yet.")
        else:
            result = f"You're verified. Welcome!{nickname_note}"
        await interaction.followup.send(result, ephemeral=True)
        if interaction.channel.overwrites_for(interaction.guild.default_role).view_channel is False:
            # The verify channel is hidden from verified members, so the reply above
            # vanishes with it. Repeat it in a DM, if they accept DMs.
            try:
                await member.send(result)
            except discord.HTTPException:
                pass
        await log(
            interaction.guild,
            f"{member.mention} verified as looking for a clan. RSN: `{rsn}`, total level {total}"
            + ("" if total >= MIN_TOTAL_LEVEL else f" (below the {MIN_TOTAL_LEVEL} requirement)")
            + ("" if renamed else ". Could not set their nickname"))


class FriendModal(discord.ui.DesignerModal):
    def __init__(self):
        self.friend = discord.ui.Select(discord.ComponentType.user_select, placeholder="Search for your friend")
        super().__init__(
            discord.ui.Label("Who invited you?", self.friend, description="They'll be asked to confirm they know you."),
            title="Invited by a friend",
        )

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        newcomer = interaction.user
        unverified = get_role(guild, UNVERIFIED_ROLE)
        friend = self.friend.values[0] if self.friend.values else None
        problem = vouch_problem(newcomer, friend, unverified)
        if problem:
            await interaction.response.send_message(f"{problem} Press the button again to retry.", ephemeral=True)
            return
        existing = find_vouch_channel(guild, newcomer.id)
        if existing is not None:
            await interaction.response.send_message(
                f"You already have a request waiting in {existing.mention}.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        allow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        channel = await guild.create_text_channel(
            f"vouch-{newcomer.name}",
            category=interaction.channel.category,
            topic=vouch_topic(newcomer.id, friend.id),
            overwrites={
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
                newcomer: allow,
                friend: allow,
            },
            reason=f"Vouch request from {newcomer}",
        )
        await channel.send(
            f"{friend.mention}, {newcomer.mention} says you invited them to the server. Do you know them?\n"
            f"This channel closes once you answer, or <t:{int((channel.created_at + timedelta(hours=VOUCH_TIMEOUT_HOURS)).timestamp())}:R> if you don't.",
            view=VouchView(),
            allowed_mentions=discord.AllowedMentions(users=[friend]),
        )
        await interaction.followup.send(f"Asked {friend.mention} to confirm in {channel.mention}.", ephemeral=True)
        await log(guild, f"{newcomer.mention} asked {friend.mention} to vouch for them.")


class VerifyPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="I'm looking for a clan", style=discord.ButtonStyle.green, custom_id="verify:clan")
    async def clan(self, button, interaction: discord.Interaction):
        if await needs_verifying(interaction):
            await interaction.response.send_modal(RsnModal())

    @discord.ui.button(label="I was invited by a friend", style=discord.ButtonStyle.blurple, custom_id="verify:friend")
    async def friend(self, button, interaction: discord.Interaction):
        if await needs_verifying(interaction):
            await interaction.response.send_modal(FriendModal())


class VouchView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def resolve(self, interaction):
        """Return the newcomer if the clicker may answer this request, else None."""
        parsed = parse_vouch_topic(interaction.channel.topic)
        if parsed is None:
            await interaction.response.send_message("This request is no longer valid.", ephemeral=True)
            return None
        newcomer_id, friend_id = parsed
        is_staff = interaction.user.guild_permissions.kick_members
        if interaction.user.id != friend_id and not is_staff:
            await interaction.response.send_message("Only the person who was asked can answer.", ephemeral=True)
            return None
        await interaction.response.defer()
        newcomer = interaction.guild.get_member(newcomer_id)
        if newcomer is None:
            await interaction.channel.delete(reason="Vouch request: newcomer left")
        return newcomer

    @discord.ui.button(label="Yes, I invited them", style=discord.ButtonStyle.green, custom_id="verify:vouch:yes")
    async def yes(self, button, interaction: discord.Interaction):
        newcomer = await self.resolve(interaction)
        if newcomer is None:
            return
        if not await admit(newcomer, GUEST_ROLE, f"Vouched for by {interaction.user}"):
            await interaction.followup.send("Verification isn't set up correctly. Please tell a staff member.")
            await log(interaction.guild, f"Role `{GUEST_ROLE}` is missing; could not verify {newcomer.mention}.")
            return
        await welcome(newcomer)
        await log(interaction.guild, f"{newcomer.mention} verified as a guest, vouched for by {interaction.user.mention}.")
        await interaction.channel.delete(reason="Vouch request approved")

    @discord.ui.button(label="No, I don't know them", style=discord.ButtonStyle.red, custom_id="verify:vouch:no")
    async def no(self, button, interaction: discord.Interaction):
        newcomer = await self.resolve(interaction)
        if newcomer is None:
            return
        await newcomer.kick(reason=f"Vouch request declined by {interaction.user}")
        await log(interaction.guild, f"{newcomer.mention} (`{newcomer}`) kicked: {interaction.user.mention} said they don't know them.")
        await interaction.channel.delete(reason="Vouch request declined")


class Verify(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.views_added = False

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.views_added:
            self.bot.add_view(VerifyPanel())
            self.bot.add_view(VouchView())
            self.views_added = True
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

    @discord.slash_command(
        name="verify-panel", description="Staff: post the verification buttons in this channel",
        guild_ids=[GUILD_ID], default_member_permissions=discord.Permissions(manage_guild=True))
    async def verify_panel(self, ctx):
        # Once verified there is nothing left to do here, so only the unverified
        # (and staff) see the channel. Without the role the gate is inert: leave it visible.
        unverified = get_role(ctx.guild, UNVERIFIED_ROLE)
        visible_to = [role for role in (unverified, get_role(ctx.guild, STAFF_ROLE)) if role is not None]
        await post_panel(
            ctx, "**Welcome!** Pick one to get access to the server.", VerifyPanel(),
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
                try:
                    await member.send(
                        f"You were removed from {guild.name} because you didn't verify within "
                        f"{KICK_AFTER_HOURS:g} hours. You're welcome to rejoin and verify any time.")
                except discord.HTTPException:
                    pass
                await member.kick(reason=f"Did not verify within {KICK_AFTER_HOURS:g} hours")
                await log(guild, f"{member.mention} (`{member}`) kicked: did not verify within {KICK_AFTER_HOURS:g} hours.")
