"""Staff tickets: an "Open a ticket" button that creates a private channel with staff.

Like the join gate, everything is derived from Discord state (the channel topic
names the opener), so nothing is lost on restart and no database is involved.

Only staff can close a ticket. The opener pressing "Close ticket" pings staff
instead. Closing posts a transcript to the transcript channel, then deletes the
ticket channel.
"""
import io
import os
import re
from datetime import timedelta

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

GUILD_ID = int(os.getenv("GUILD_ID", "0"))
STAFF_ROLE = os.getenv("STAFF_ROLE_NAME", "Staff")  # same role cogs/staff_sync.py uses
LOG_CHANNEL_ID = int(os.getenv("VERIFY_LOG_CHANNEL_ID") or 0)
# Where transcripts of closed tickets go; falls back to the log channel.
TRANSCRIPT_CHANNEL_ID = int(os.getenv("TICKET_TRANSCRIPT_CHANNEL_ID") or 0) or LOG_CHANNEL_ID

# How often the opener can ping staff by pressing "Close ticket".
CLOSE_REQUEST_COOLDOWN = timedelta(minutes=10)
close_requests = {}  # ticket channel id -> when the opener last asked staff to close it
opening = set()  # ids of members whose ticket channel is being created right now

TOPIC_PATTERN = re.compile(r"^staff-ticket opener=(\d+)$")


def ticket_topic(opener_id: int) -> str:
    return f"staff-ticket opener={opener_id}"


def parse_ticket_topic(topic):
    """Return the opener's id for a ticket channel, else None."""
    match = TOPIC_PATTERN.match(topic or "")
    return int(match.group(1)) if match else None


def find_ticket_channel(guild, opener_id):
    for channel in guild.text_channels:
        if parse_ticket_topic(channel.topic) == opener_id:
            return channel
    return None


def is_staff(member, staff_role):
    return (staff_role is not None and staff_role in member.roles) or member.guild_permissions.manage_channels


async def log(guild, text):
    channel = guild.get_channel(LOG_CHANNEL_ID) if LOG_CHANNEL_ID else None
    if channel is None:
        print(f"[tickets] {text}")
        return
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as error:
        print(f"[tickets] {text} (log channel failed: {error})")


async def post_panel(ctx, text, view, only_visible_to=None):
    """Post a button panel in the command's channel and turn off emoji reactions there.

    With `only_visible_to` (a list of roles), the channel is also hidden from
    everyone except those roles and the bot.
    """
    channel = ctx.channel
    await channel.send(text, view=view)
    everyone = ctx.guild.default_role
    reason = "Button panel channel"
    try:
        if only_visible_to:
            # Grant before hiding, so the bot never locks itself out.
            for target in (ctx.guild.me, *only_visible_to):
                overwrite = channel.overwrites_for(target)
                overwrite.view_channel = True
                await channel.set_permissions(target, overwrite=overwrite, reason=reason)
        overwrite = channel.overwrites_for(everyone)  # keep whatever else is set for @everyone
        overwrite.add_reactions = False
        if only_visible_to:
            overwrite.view_channel = False
        await channel.set_permissions(everyone, overwrite=overwrite, reason=reason)
    except discord.HTTPException:
        await ctx.respond(
            "Posted, but I couldn't change this channel's permissions. Give me Manage Permissions in this "
            "channel and run the command again, or set the permissions by hand.", ephemeral=True)
        return
    if only_visible_to:
        names = ", ".join(f"`{role.name}`" for role in only_visible_to)
        await ctx.respond(f"Posted. Reactions are off, and only {names} can see this channel now.", ephemeral=True)
    else:
        await ctx.respond("Posted. Reactions are now off in this channel.", ephemeral=True)


class TicketPanel(discord.ui.View):
    """The "Open a ticket" button. Works on the panel message and on any other
    message it is attached to; the ticket is created in that channel's category."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open a ticket", style=discord.ButtonStyle.blurple, custom_id="ticket:open")
    async def open(self, button, interaction: discord.Interaction):
        guild = interaction.guild
        opener = interaction.user
        existing = find_ticket_channel(guild, opener.id)
        if existing is not None:
            await interaction.response.send_message(
                f"You already have a ticket open in {existing.mention}.", ephemeral=True)
            return

        if opener.id in opening:  # a second click before the first one's channel exists
            await interaction.response.send_message("Your ticket is already being created.", ephemeral=True)
            return
        opening.add(opener.id)
        try:
            await self.create_ticket(interaction)
        finally:
            opening.discard(opener.id)

    async def create_ticket(self, interaction):
        guild = interaction.guild
        opener = interaction.user
        await interaction.response.defer(ephemeral=True)
        staff = discord.utils.get(guild.roles, name=STAFF_ROLE)
        allow = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
            opener: allow,
        }
        if staff is not None:
            overwrites[staff] = allow
        channel = await guild.create_text_channel(
            f"ticket-{opener.name}",
            category=interaction.channel.category,
            topic=ticket_topic(opener.id),
            overwrites=overwrites,
            reason=f"Ticket opened by {opener}",
        )
        staff_mention = staff.mention if staff is not None else "Staff"
        await channel.send(
            f"{opener.mention}, thanks for reaching out. Tell us what you need and {staff_mention} will be with you.\n"
            "Staff will close this ticket once it's resolved; press the button below to let them know you're done.",
            view=TicketView(),
            allowed_mentions=discord.AllowedMentions(users=[opener], roles=[staff] if staff is not None else False),
        )
        await interaction.followup.send(f"Your ticket is open in {channel.mention}.", ephemeral=True)
        await log(guild, f"{opener.mention} opened a ticket: {channel.mention}")
        if staff is None:
            await log(guild, f"Role `{STAFF_ROLE}` is missing, so only admins can see {channel.mention}.")


def format_transcript(channel_name, opener_id, closer, messages) -> str:
    """Plain-text transcript of a ticket, oldest message first."""
    lines = [
        f"Transcript of #{channel_name}",
        f"Opened by user id {opener_id}",
        f"Closed by {closer.display_name} ({closer.id})",
        "",
    ]
    for message in messages:
        stamp = message.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        author = message.author
        lines.append(f"[{stamp}] {author.display_name} ({author.id}): {message.clean_content}")
        # Attachment links die with the channel, so only the names are worth keeping.
        lines.extend(f"    [attachment: {attachment.filename}]" for attachment in message.attachments)
        for embed in message.embeds:
            summary = " - ".join(part for part in (embed.title, embed.description) if part)
            lines.append(f"    [embed: {summary}]" if summary else "    [embed]")
    return "\n".join(lines) + "\n"


async def save_transcript(channel, opener_id, closer):
    """Post the ticket's transcript to the transcript channel.

    Returns the channel it was posted in, or None when no transcript channel is
    configured. Raises TranscriptError when one is configured but the transcript
    could not be saved, so the caller can keep the ticket open.
    """
    if not TRANSCRIPT_CHANNEL_ID:
        print(f"[tickets] No transcript channel configured; #{channel.name} closed without a transcript.")
        return None
    destination = channel.guild.get_channel(TRANSCRIPT_CHANNEL_ID)
    if destination is None:
        raise TranscriptError(f"transcript channel {TRANSCRIPT_CHANNEL_ID} not found")
    try:
        messages = [message async for message in channel.history(limit=None, oldest_first=True)]
        text = format_transcript(channel.name, opener_id, closer, messages)
        await destination.send(
            f"Ticket `#{channel.name}` from <@{opener_id}> closed by {closer.mention} ({len(messages)} messages).",
            file=discord.File(io.BytesIO(text.encode("utf-8")), filename=f"{channel.name}.txt"),
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as error:
        raise TranscriptError(str(error)) from error
    return destination


class TranscriptError(Exception):
    pass


class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.red, custom_id="ticket:close")
    async def close(self, button, interaction: discord.Interaction):
        channel = interaction.channel
        opener_id = parse_ticket_topic(channel.topic)
        if opener_id is None:
            await interaction.response.send_message("This isn't a ticket channel.", ephemeral=True)
            return
        staff = discord.utils.get(interaction.guild.roles, name=STAFF_ROLE)
        if not is_staff(interaction.user, staff):
            if interaction.user.id != opener_id:
                await interaction.response.send_message("Only staff can close a ticket.", ephemeral=True)
                return
            await self.request_close(interaction, staff)
            return

        await interaction.response.defer()
        try:
            destination = await save_transcript(channel, opener_id, interaction.user)
        except TranscriptError as error:
            await interaction.followup.send(
                f"Couldn't save the transcript ({error}), so the ticket was left open.", ephemeral=True)
            return
        if destination is None or destination.id != LOG_CHANNEL_ID:
            await log(interaction.guild, f"Ticket `#{channel.name}` from <@{opener_id}> closed by {interaction.user.mention}.")
        close_requests.pop(channel.id, None)
        await channel.delete(reason=f"Ticket closed by {interaction.user}")

    async def request_close(self, interaction, staff):
        """The opener can't close their own ticket; pressing the button asks staff to."""
        now = discord.utils.utcnow()
        last = close_requests.get(interaction.channel.id)
        if last is not None and now - last < CLOSE_REQUEST_COOLDOWN:
            await interaction.response.send_message(
                "Staff have already been asked to close this ticket. Only staff can close it.", ephemeral=True)
            return
        close_requests[interaction.channel.id] = now
        staff_mention = staff.mention if staff is not None else "Staff"
        await interaction.response.send_message(
            f"{staff_mention}: {interaction.user.mention} asked for this ticket to be closed. Only staff can close it.",
            allowed_mentions=discord.AllowedMentions(users=False, roles=[staff] if staff is not None else False),
        )


class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.views_added = False

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.views_added:
            self.bot.add_view(TicketPanel())
            self.bot.add_view(TicketView())
            self.views_added = True

    @discord.slash_command(
        name="ticket-panel", description="Staff: post the Open a ticket button in this channel",
        guild_ids=[GUILD_ID], default_member_permissions=discord.Permissions(manage_guild=True))
    async def ticket_panel(self, ctx):
        await post_panel(
            ctx, "**Need help from staff?** Open a ticket to get a private channel with the staff team.", TicketPanel())
