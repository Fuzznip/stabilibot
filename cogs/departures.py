"""Clan members who leave the Discord server.

When someone leaves, the backend is told. If they were a clan member it removes
them from the clan and hands back a departure, which is posted in the staff
channel with a button. Staff remove the player from the clan in-game, then press
the button, which marks the departure actioned in the backend.

A sweep every few hours catches what the live event misses: leaves that happened
while the bot was offline, and departures whose staff message was never posted.

Does nothing until DEPARTURE_CHANNEL_ID is set to a channel in the server.
"""
import asyncio
import logging
import os
from datetime import datetime

import aiohttp
import discord
from discord.ext import commands, tasks

from backend import BACKEND_HEADERS

log = logging.getLogger(__name__)

BUTTON_ID = "departure:removed"
# The message is the link back to the backend record: its footer carries the departure ID.
FOOTER_PREFIX = "Departure "


def timestamp(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def build_embed(departure: dict) -> discord.Embed:
    actioned = departure["status"] == "actioned"
    lines = [f"**{departure['runescape_name']}** (<@{departure['discord_id']}>) left the Discord server "
             f"<t:{timestamp(departure['left_at'])}:R> and has been removed from the clan on the site."]
    if actioned:
        lines.append(f"Removed from the clan in-game: confirmed by <@{departure['actioned_by']}> "
                     f"<t:{timestamp(departure['actioned_at'])}:f>.")
    else:
        lines.append("Remove them from the clan in-game, then press the button below.")
    embed = discord.Embed(
        title="Member left the Discord server",
        description="\n\n".join(lines),
        colour=discord.Colour.green() if actioned else discord.Colour.orange(),
    )
    embed.add_field(name="Rank", value=departure.get("previous_rank") or "Unknown")
    if departure.get("alt_names"):
        embed.add_field(name="Alts to remove too", value=", ".join(departure["alt_names"]))
    embed.set_footer(text=f"{FOOTER_PREFIX}{departure['id']}")
    return embed


def departure_id_of(message) -> str | None:
    """The departure a staff notification is about, read back from its footer."""
    for embed in message.embeds:
        text = (embed.footer.text if embed.footer else None) or ""
        if text.startswith(FOOTER_PREFIX):
            return text[len(FOOTER_PREFIX):]
    return None


class DepartureView(discord.ui.View):
    def __init__(self, cog=None, actioned=False):
        super().__init__(timeout=None)
        self.cog = cog
        if actioned:
            self.removed.disabled = True
            self.removed.style = discord.ButtonStyle.grey

    @discord.ui.button(label="Removed in-game", style=discord.ButtonStyle.green, custom_id=BUTTON_ID)
    async def removed(self, button, interaction: discord.Interaction):
        await self.cog.confirm(interaction)


class Departures(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.guild_id = int(os.getenv("GUILD_ID") or 0)
        self.channel_id = int(os.getenv("DEPARTURE_CHANNEL_ID") or 0)
        self.staff_role = os.getenv("STAFF_ROLE_NAME", "Staff")
        # The sweep refuses to act when more members than this look gone at once:
        # that points at a wrong server or database, not at people leaving.
        self.sweep_limit = int(os.getenv("DEPARTURE_SWEEP_LIMIT") or 5)
        self.view_added = False
        self.warned = False
        # One leave at a time, so the sweep can't post a departure the live event is about to post.
        self.lock = asyncio.Lock()

    async def request(self, method: str, path: str, body: dict | None = None):
        """(status, parsed JSON) from the backend, or (None, None) when it can't be reached."""
        url = f"{os.getenv('BACKEND_URL')}{path}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.request(method, url, headers=BACKEND_HEADERS, json=body) as response:
                    data = await response.json(content_type=None) if response.status < 300 else None
                    return response.status, data
        except Exception as error:
            log.error("Departures: %s %s failed (%s)", method, path, type(error).__name__)
            return None, None

    def channel(self):
        guild = self.bot.get_guild(self.guild_id)
        return guild.get_channel(self.channel_id) if guild and self.channel_id else None

    def is_staff(self, member) -> bool:
        return any(role.name == self.staff_role for role in getattr(member, "roles", []))

    async def notify(self, channel, departure: dict) -> None:
        """Posts the staff notification and tells the backend which message it is."""
        role = discord.utils.get(channel.guild.roles, name=self.staff_role)
        message = await channel.send(
            content=role.mention if role else None,
            embed=build_embed(departure),
            view=DepartureView(self),
            allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
        )
        await self.request("PATCH", f"/clan-departures/{departure['id']}", {"discord_message_id": str(message.id)})

    async def handle_leave(self, user_id: int) -> bool:
        """Reports a leave to the backend and notifies staff if a clan member was removed."""
        channel = self.channel()
        if channel is None:
            return False
        async with self.lock:
            status, data = await self.request("POST", "/clan-departures", {"discord_id": str(user_id)})
            departure = (data or {}).get("departure")
            if status not in (200, 201) or not departure:
                return False
            await self.notify(channel, departure)
            return True

    async def confirm(self, interaction: discord.Interaction) -> None:
        """A press of the "Removed in-game" button."""
        if not self.is_staff(interaction.user):
            await interaction.response.send_message("Only staff can confirm this.", ephemeral=True)
            return
        departure_id = departure_id_of(interaction.message)
        if departure_id is None:
            await interaction.response.send_message("This message isn't linked to a departure.", ephemeral=True)
            return
        await interaction.response.defer()
        status, departure = await self.request(
            "POST", f"/clan-departures/{departure_id}/action", {"actioned_by": str(interaction.user.id)})
        if status != 200:
            await interaction.followup.send("Couldn't record that. Please try again in a moment.", ephemeral=True)
            return
        await interaction.edit_original_response(embed=build_embed(departure), view=DepartureView(actioned=True))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if member.bot or member.guild.id != self.guild_id:
            return
        try:
            await self.handle_leave(member.id)
        except Exception:
            log.exception("Departures: handling the leave of %s failed", member.id)

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.view_added:
            self.bot.add_view(DepartureView(self))
            self.view_added = True
        if not self.sweep_loop.is_running():
            self.sweep_loop.start()

    def cog_unload(self):
        self.sweep_loop.cancel()

    @tasks.loop(hours=6)
    async def sweep_loop(self):
        try:
            await self.sweep()
        except Exception:  # keep the loop alive
            log.exception("Departures: sweep failed")

    async def has_left(self, guild, user_id: int) -> bool:
        """Asks Discord directly, so a gap in the member cache never counts as a leave."""
        try:
            await guild.fetch_member(user_id)
            return False
        except discord.NotFound:
            return True
        except discord.HTTPException:
            return False

    async def sweep(self) -> None:
        channel = self.channel()
        if channel is None:
            return
        guild = channel.guild

        # Departures the backend recorded but staff were never shown.
        async with self.lock:
            status, pending = await self.request("GET", "/clan-departures")
            for departure in pending or []:
                if not departure.get("discord_message_id"):
                    await self.notify(channel, departure)

        # Clan members who are no longer in the server.
        status, users = await self.request("GET", "/users")
        if status != 200:
            return
        absent = [int(user["discord_id"]) for user in users
                  if user.get("is_member") and str(user.get("discord_id", "")).isdigit()
                  and guild.get_member(int(user["discord_id"])) is None]
        if len(absent) > self.sweep_limit:
            log.warning("Departures: %d clan members are not in the server; over the limit of %d, nothing removed",
                        len(absent), self.sweep_limit)
            if not self.warned:
                self.warned = True
                await channel.send(
                    f"{len(absent)} clan members on the site are not in this server. That is too many to remove "
                    f"automatically (the limit is {self.sweep_limit}), so nothing has been changed. "
                    "Please check them by hand.")
            return
        for user_id in absent:
            if await self.has_left(guild, user_id):
                await self.handle_leave(user_id)
