"""Clan check-in: members press a button within a window; staff get the list of who didn't.

The announcement message is the only record of a round: its creation time is the
start, the embed timestamp is the deadline, the footer counts reminders sent, and
an enabled button means the round is open. Who has checked in is the Checked In
role. Nothing is stored anywhere else, so restarts lose nothing.

The bot only reports. Removing anyone is left to staff.
"""
import os
import re
from datetime import timedelta

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

GUILD_ID = int(os.getenv("GUILD_ID", "0"))
CHANNEL_ID = int(os.getenv("CHECKIN_CHANNEL_ID") or 0)
REPORT_CHANNEL_ID = int(os.getenv("CHECKIN_REPORT_CHANNEL_ID") or 0)
MEMBER_ROLE = os.getenv("CHECKIN_MEMBER_ROLE", "Member")
CHECKED_IN_ROLE = os.getenv("CHECKIN_ROLE", "Checked In")
# Members who joined less than this many days before a round starts are exempt.
NEW_MEMBER_DAYS = float(os.getenv("CHECKIN_NEW_MEMBER_DAYS") or 30)

BUTTON_ID = "checkin:done"
FINAL_REMINDER = timedelta(days=3)
FOOTER_PATTERN = re.compile(r"Reminders sent: (\d+)")
MESSAGE_LIMIT = 1900


def get_role(guild, name):
    return discord.utils.get(guild.roles, name=name)


def reminders_due(start, deadline, now):
    """How many reminders should have gone out by `now`: one at halfway, one 3 days before the end."""
    halfway = start + (deadline - start) / 2
    final = deadline - FINAL_REMINDER
    due = 0
    if now >= halfway:
        due += 1
    if final > halfway and now >= final:
        due += 1
    return due


def reminders_sent(embed):
    match = FOOTER_PATTERN.search((embed.footer.text if embed.footer else None) or "")
    return int(match.group(1)) if match else 0


def pending_members(guild, start):
    """Clan members who still owe a check-in for a round that began at `start`."""
    member_role = get_role(guild, MEMBER_ROLE)
    checked_in = get_role(guild, CHECKED_IN_ROLE)
    if member_role is None or checked_in is None:
        return []
    cutoff = start - timedelta(days=NEW_MEMBER_DAYS)
    pending = [
        m for m in member_role.members
        if not m.bot and checked_in not in m.roles and m.joined_at is not None and m.joined_at <= cutoff
    ]
    return sorted(pending, key=lambda m: m.display_name.lower())


def chunk_lines(lines, separator="\n", limit=MESSAGE_LIMIT):
    """Join `lines` into as few strings as possible, each within Discord's message limit."""
    chunks, current = [], ""
    for line in lines:
        candidate = f"{current}{separator}{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def is_open(message):
    """True if `message` is a check-in announcement whose button is still enabled."""
    for row in message.components:
        for item in getattr(row, "children", []):
            if getattr(item, "custom_id", None) == BUTTON_ID:
                return not item.disabled
    return False


def build_embed(deadline, sent=0, closed=False):
    stamp = int(deadline.timestamp())
    embed = discord.Embed(
        title="Clan check-in",
        description=(
            "Press the button below to confirm you're still with us.\n\n"
            + (f"This check-in closed <t:{stamp}:D>." if closed else
               f"**Deadline: <t:{stamp}:F> (<t:{stamp}:R>).** Members who haven't checked in by then may be removed from the clan.")
        ),
        timestamp=deadline,
        colour=discord.Colour.dark_grey() if closed else discord.Colour.green(),
    )
    embed.set_footer(text=f"Reminders sent: {sent} • Closes")
    return embed


class CheckinView(discord.ui.View):
    def __init__(self, closed=False):
        super().__init__(timeout=None)
        if closed:
            self.done.disabled = True
            self.done.label = "Check-in closed"

    @discord.ui.button(label="I'm here", style=discord.ButtonStyle.green, custom_id=BUTTON_ID)
    async def done(self, button, interaction: discord.Interaction):
        member = interaction.user
        checked_in = get_role(interaction.guild, CHECKED_IN_ROLE)
        if checked_in is None:
            await interaction.response.send_message("Check-in isn't set up correctly. Please tell a staff member.", ephemeral=True)
        elif checked_in in member.roles:
            await interaction.response.send_message("You've already checked in.", ephemeral=True)
        elif get_role(interaction.guild, MEMBER_ROLE) not in member.roles:
            await interaction.response.send_message("This check-in is only for clan members. Nothing you need to do.", ephemeral=True)
        else:
            await member.add_roles(checked_in, reason="Clan check-in")
            await interaction.response.send_message("Checked in. Thanks!", ephemeral=True)


class Checkin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.view_added = False

    checkin = discord.SlashCommandGroup(
        "checkin", "Staff: clan check-in", guild_ids=[GUILD_ID],
        default_member_permissions=discord.Permissions(manage_guild=True))

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.view_added:
            self.bot.add_view(CheckinView())
            self.view_added = True
        if not self.tick.is_running():
            self.tick.start()

    def cog_unload(self):
        self.tick.cancel()

    async def find_round(self, guild):
        """The open announcement message, or None."""
        channel = guild.get_channel(CHANNEL_ID)
        if channel is None:
            return None
        async for message in channel.history(limit=100):
            if message.author.id == self.bot.user.id and message.embeds and is_open(message):
                return message
        return None

    def setup_problem(self, guild):
        if guild.get_channel(CHANNEL_ID) is None:
            return "`CHECKIN_CHANNEL_ID` is not set to a channel in this server."
        if guild.get_channel(REPORT_CHANNEL_ID) is None:
            return "`CHECKIN_REPORT_CHANNEL_ID` is not set to a channel in this server."
        for name in (MEMBER_ROLE, CHECKED_IN_ROLE):
            if get_role(guild, name) is None:
                return f"There is no role named `{name}`."
        return None

    @checkin.command(name="start", description="Start a check-in round and post the announcement")
    async def start(self, ctx, days: discord.Option(int, "Days until the deadline", min_value=1, max_value=90, default=28)):
        guild = ctx.guild
        problem = self.setup_problem(guild)
        if problem:
            await ctx.respond(problem, ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        if await self.find_round(guild) is not None:
            await ctx.followup.send("A check-in is already open. Wait for it to close first.", ephemeral=True)
            return
        # Clear the previous round's check-ins.
        checked_in = get_role(guild, CHECKED_IN_ROLE)
        for member in list(checked_in.members):
            await member.remove_roles(checked_in, reason="New check-in round")
        deadline = discord.utils.utcnow() + timedelta(days=days)
        channel = guild.get_channel(CHANNEL_ID)
        message = await channel.send(embed=build_embed(deadline), view=CheckinView())
        owing = len(pending_members(guild, message.created_at))
        await ctx.followup.send(f"Check-in posted in {channel.mention}. {owing} members need to check in.", ephemeral=True)

    @checkin.command(name="status", description="Show who hasn't checked in yet")
    async def status(self, ctx):
        await ctx.defer(ephemeral=True)
        message = await self.find_round(ctx.guild)
        if message is None:
            await ctx.followup.send("No check-in is open.", ephemeral=True)
            return
        pending = pending_members(ctx.guild, message.created_at)
        header = f"{len(pending)} members haven't checked in (deadline <t:{int(message.embeds[0].timestamp.timestamp())}:R>)."
        for chunk in chunk_lines([header] + [f"{m.mention} {m.display_name}" for m in pending]):
            await ctx.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @tasks.loop(minutes=30)
    async def tick(self):
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None or self.setup_problem(guild):
            return
        try:
            message = await self.find_round(guild)
            if message is not None:
                await self.advance(guild, message)
        except Exception as error:  # keep the loop alive
            print(f"[checkin] tick failed: {error!r}")

    @tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()

    async def advance(self, guild, message):
        """Send a due reminder or close the round, based on the announcement message."""
        embed = message.embeds[0]
        start, deadline, now = message.created_at, embed.timestamp, discord.utils.utcnow()
        pending = pending_members(guild, start)
        sent = reminders_sent(embed)

        if now >= deadline:
            # Report before closing: if this fails part-way the next tick retries.
            report = guild.get_channel(REPORT_CHANNEL_ID)
            header = (f"**Clan check-in closed.** {len(pending)} members did not check in. "
                      "Nobody has been removed; that's up to staff.")
            for chunk in chunk_lines([header] + [f"{m.mention} {m.display_name} (`{m.id}`)" for m in pending]):
                await report.send(chunk, allowed_mentions=discord.AllowedMentions.none())
            await message.edit(embed=build_embed(deadline, sent, closed=True), view=CheckinView(closed=True))
            return

        due = reminders_due(start, deadline, now)
        if sent >= due:
            return
        if pending:
            lead = f"Reminder: you haven't done the clan check-in yet. Press the button on {message.jump_url} before <t:{int(deadline.timestamp())}:F>."
            for chunk in chunk_lines([m.mention for m in pending], separator=" ", limit=MESSAGE_LIMIT - len(lead) - 1):
                await message.channel.send(f"{lead}\n{chunk}", allowed_mentions=discord.AllowedMentions(users=True))
        # Jump straight to `due` so a bot that was down doesn't send two reminders back to back.
        await message.edit(embed=build_embed(deadline, due))
