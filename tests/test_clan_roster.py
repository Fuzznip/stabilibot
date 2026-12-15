"""The hourly loop asks the backend to sync the clan roster with Wise Old Man."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.clan_roster import ClanRoster


def session_returning(status, body=None):
    response = MagicMock(status=status, json=AsyncMock(return_value=body))
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class ClanRosterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {'BACKEND_URL': 'https://example.com'})
        self.env.start()
        self.cog = ClanRoster(SimpleNamespace())

    async def asyncTearDown(self):
        self.env.stop()

    def test_runs_at_half_past_every_hour(self):
        times = [(t.hour, t.minute) for t in ClanRoster.hourly.time]
        self.assertEqual(times, [(hour, 30) for hour in range(24)])

    def test_adds_no_commands(self):
        self.assertEqual(self.cog.get_commands(), [])

    async def test_posts_to_the_backend_and_returns_its_answer(self):
        session = session_returning(200, {'result': 'synced', 'events': 2})
        with patch('cogs.clan_roster.aiohttp.ClientSession', return_value=session):
            self.assertEqual(await self.cog.request_sync(), {'result': 'synced', 'events': 2})
        self.assertEqual(session.post.call_args.args[0], 'https://example.com/clan/roster/sync')

    async def test_backend_errors_do_not_raise(self):
        with patch('cogs.clan_roster.aiohttp.ClientSession', return_value=session_returning(500)):
            self.assertEqual(await self.cog.request_sync(), {'result': 'failed'})
        with patch('cogs.clan_roster.aiohttp.ClientSession', side_effect=OSError('down')):
            self.assertEqual(await self.cog.request_sync(), {'result': 'failed'})
