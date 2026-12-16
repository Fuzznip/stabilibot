"""Ask the backend for the hourly staff digest of applications.

Diary, raid tier and rank applications are queued by the backend instead of
pinging staff one by one. At the top of every hour this tells the backend to
send what is queued; the backend decides whether it is time (it holds off while
applications are still coming in) and posts the message through the bot's API.
"""
import logging
import os
from datetime import time

import aiohttp
from discord.ext import commands, tasks

from backend import BACKEND_HEADERS

log = logging.getLogger(__name__)


class ApplicationDigest(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self):
        if not self.hourly.is_running():
            self.hourly.start()

    def cog_unload(self):
        self.hourly.cancel()

    @tasks.loop(time=[time(hour=hour) for hour in range(24)])
    async def hourly(self):
        await self.request_digest()

    async def request_digest(self) -> str:
        """The backend's answer: "empty", "waiting", "sent" or "failed"."""
        url = f"{os.getenv('BACKEND_URL')}/applications/staff-digest"
        try:
            # Generous: the backend calls back into this bot to post the message before it answers.
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                async with session.post(url, headers=BACKEND_HEADERS) as response:
                    if response.status != 200:
                        log.error("Application digest failed (%s)", response.status)
                        return "failed"
                    result = (await response.json()).get("result", "failed")
        except Exception as error:
            log.error("Application digest failed (%s)", type(error).__name__)
            return "failed"
        if result in ("sent", "failed"):
            log.info("Application digest: %s", result)
        return result
