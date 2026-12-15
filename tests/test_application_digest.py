"""The hourly loop asks the backend to send the staff application digest."""
import datetime
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.cron_application_digest import ApplicationDigest


def session_returning(status, body=None):
    response = MagicMock(status=status, json=AsyncMock(return_value=body))
    session = MagicMock()
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


class ApplicationDigestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {'BACKEND_URL': 'https://example.com'})
        self.env.start()
        self.cog = ApplicationDigest(SimpleNamespace())

    async def asyncTearDown(self):
        self.env.stop()

    def test_runs_at_the_top_of_every_hour(self):
        times = [(t.hour, t.minute, t.second) for t in ApplicationDigest.hourly.time]
        self.assertEqual(times, [(hour, 0, 0) for hour in range(24)])

    async def test_posts_to_the_backend_and_returns_its_answer(self):
        session = session_returning(200, {'result': 'sent'})
        with patch('cogs.cron_application_digest.aiohttp.ClientSession', return_value=session):
            self.assertEqual(await self.cog.request_digest(), 'sent')
        self.assertEqual(session.post.call_args.args[0], 'https://example.com/applications/staff-digest')

    async def test_backend_errors_do_not_raise(self):
        with patch('cogs.cron_application_digest.aiohttp.ClientSession', return_value=session_returning(500)):
            self.assertEqual(await self.cog.request_digest(), 'failed')
        with patch('cogs.cron_application_digest.aiohttp.ClientSession', side_effect=OSError('down')):
            self.assertEqual(await self.cog.request_digest(), 'failed')
