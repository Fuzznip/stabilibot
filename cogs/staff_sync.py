"""Keep website admin rights in step with the Discord staff role.

Giving someone the staff role makes them an admin on the site; taking it away
(or them leaving the server) removes it. On startup every current role holder
is granted admin, which also covers people who made a site account after they
got the role. Startup never revokes: a site admin without the role (a developer
account, say) is left alone, and only an actual role removal takes admin away.
"""
import logging
import os

import aiohttp
import discord
from discord.ext import commands

from backend import BACKEND_HEADERS

log = logging.getLogger(__name__)


class StaffSync(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.role_name = os.getenv("STAFF_ROLE_NAME", "Staff")
        self.synced = False

    def is_staff(self, member: discord.Member) -> bool:
        return any(role.name == self.role_name for role in member.roles)

    def in_guild(self, member: discord.Member) -> bool:
        return str(member.guild.id) == os.getenv("GUILD_ID")

    async def set_admin(self, user_id: int, is_admin: bool) -> bool:
        """True when the backend recorded it. A member with no site account is skipped."""
        url = f"{os.getenv('BACKEND_URL')}/users/{user_id}"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.put(url, headers=BACKEND_HEADERS, json={"is_admin": is_admin}) as response:
                    if response.status == 404:
                        return False
                    if response.status != 200:
                        log.error("Staff sync for %s failed (%s)", user_id, response.status)
                        return False
                    return True
        except Exception as error:
            log.error("Staff sync for %s failed (%s)", user_id, type(error).__name__)
            return False

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot or not self.in_guild(after):
            return
        had, has = self.is_staff(before), self.is_staff(after)
        if had != has:
            await self.set_admin(after.id, has)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not member.bot and self.in_guild(member) and self.is_staff(member):
            await self.set_admin(member.id, False)

    @commands.Cog.listener()
    async def on_ready(self):
        if self.synced:
            return
        guild = self.bot.get_guild(int(os.getenv("GUILD_ID", "0")))
        role = discord.utils.get(guild.roles, name=self.role_name) if guild else None
        if role is None:
            log.error("Staff sync skipped: role %r not found", self.role_name)
            return
        self.synced = True
        for member in role.members:
            if not member.bot:
                await self.set_admin(member.id, True)
