"""Ask the backend to sync the clan roster with Wise Old Man every hour.

The backend mirrors the in-game clan from Wise Old Man, works out what changed
(joins, leaves, name changes) and posts that to staff through the bot's API.
Staff manage the roster on the website; there are no commands here.
"""
import logging
import os
from datetime import time

import aiohttp
from discord.ext import commands, tasks

from backend import BACKEND_HEADERS

log = logging.getLogger(__name__)


class ClanRoster(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.hourly.is_running():
            self.hourly.start()

    def cog_unload(self):
        self.hourly.cancel()

    # Half past, so it doesn't land on the application digest at the top of the hour.
    @tasks.loop(time=[time(hour=hour, minute=30) for hour in range(24)])
    async def hourly(self):
        await self.request_sync()

    async def request_sync(self) -> dict:
        """The backend's answer, e.g. {"result": "synced", "events": 2}."""
        url = f"{os.getenv('BACKEND_URL')}/clan/roster/sync"
        try:
            # Generous: the backend calls Wise Old Man, then back into this bot to post, before it answers.
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90)) as session:
                async with session.post(url, headers=BACKEND_HEADERS) as response:
                    if response.status != 200:
                        log.error("Clan roster sync failed (%s)", response.status)
                        return {"result": "failed"}
                    result = await response.json()
        except Exception as error:
            log.error("Clan roster sync failed (%s)", type(error).__name__)
            return {"result": "failed"}
        if result.get("result") == "failed":
            log.error("Clan roster sync failed: %s", result.get("reason"))
        return result
