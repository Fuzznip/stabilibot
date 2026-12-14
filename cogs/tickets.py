"""Staff tickets: an "Open a ticket" button that creates a private channel with staff.

Like the join gate, everything is derived from Discord state (the channel topic
names the opener), so nothing is lost on restart and no database is involved.
"""
import os
import re

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

GUILD_ID = int(os.getenv("GUILD_ID", "0"))
STAFF_ROLE = os.getenv("STAFF_ROLE_NAME", "Staff")  # same role cogs/staff_sync.py uses
LOG_CHANNEL_ID = int(os.getenv("VERIFY_LOG_CHANNEL_ID") or 0)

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
            "Press the button below when this is resolved.",
            view=TicketView(),
            allowed_mentions=discord.AllowedMentions(users=[opener], roles=[staff] if staff is not None else False),
        )
        await interaction.followup.send(f"Your ticket is open in {channel.mention}.", ephemeral=True)
        await log(guild, f"{opener.mention} opened a ticket: {channel.mention}")
        if staff is None:
            await log(guild, f"Role `{STAFF_ROLE}` is missing, so only admins can see {channel.mention}.")


class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close ticket", style=discord.ButtonStyle.red, custom_id="ticket:close")
    async def close(self, button, interaction: discord.Interaction):
        opener_id = parse_ticket_topic(interaction.channel.topic)
        if opener_id is None:
            await interaction.response.send_message("This isn't a ticket channel.", ephemeral=True)
            return
        staff = discord.utils.get(interaction.guild.roles, name=STAFF_ROLE)
        if interaction.user.id != opener_id and not is_staff(interaction.user, staff):
            await interaction.response.send_message(
                "Only staff or the person who opened this ticket can close it.", ephemeral=True)
            return
        await interaction.response.defer()
        await log(interaction.guild, f"Ticket `#{interaction.channel.name}` from <@{opener_id}> closed by {interaction.user.mention}.")
        await interaction.channel.delete(reason=f"Ticket closed by {interaction.user}")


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
        await ctx.channel.send(
            "**Need help from staff?** Open a ticket to get a private channel with the staff team.",
            view=TicketPanel())
        await ctx.respond("Posted.", ephemeral=True)
