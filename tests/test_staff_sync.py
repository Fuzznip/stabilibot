"""The Discord staff role drives website admin rights."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from cogs.staff_sync import StaffSync


def member(ident, roles, bot=False, guild=1):
    return SimpleNamespace(id=ident, bot=bot, guild=SimpleNamespace(id=guild),
                           roles=[SimpleNamespace(name=name) for name in roles])


class StaffSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {'GUILD_ID': '1', 'BACKEND_URL': 'https://example.com'})
        self.env.start()
        os.environ.pop('STAFF_ROLE_NAME', None)
        self.cog = StaffSync(SimpleNamespace())
        self.cog.set_admin = AsyncMock(return_value=True)

    async def asyncTearDown(self):
        self.env.stop()

    async def test_gaining_and_losing_the_role_sets_admin(self):
        await self.cog.on_member_update(member(10, ['Member']), member(10, ['Member', 'Staff']))
        self.cog.set_admin.assert_awaited_once_with(10, True)
        self.cog.set_admin.reset_mock()
        await self.cog.on_member_update(member(10, ['Member', 'Staff']), member(10, ['Member']))
        self.cog.set_admin.assert_awaited_once_with(10, False)

    async def test_other_changes_bots_and_other_servers_are_ignored(self):
        await self.cog.on_member_update(member(10, ['Staff']), member(10, ['Staff', 'Gold']))
        await self.cog.on_member_update(member(11, [], bot=True), member(11, ['Staff'], bot=True))
        await self.cog.on_member_update(member(12, [], guild=2), member(12, ['Staff'], guild=2))
        self.cog.set_admin.assert_not_awaited()

    async def test_leaving_the_server_removes_admin(self):
        await self.cog.on_member_remove(member(10, ['Staff']))
        self.cog.set_admin.assert_awaited_once_with(10, False)
        self.cog.set_admin.reset_mock()
        await self.cog.on_member_remove(member(11, ['Member']))
        self.cog.set_admin.assert_not_awaited()

    async def test_startup_grants_role_holders_once_and_never_revokes(self):
        staff = SimpleNamespace(name='Staff', members=[member(10, ['Staff']), member(11, ['Staff'], bot=True)])
        guild = SimpleNamespace(roles=[SimpleNamespace(name='Member', members=[member(12, ['Member'])]), staff])
        self.cog.bot = SimpleNamespace(get_guild=lambda ident: guild)
        await self.cog.on_ready()
        await self.cog.on_ready()   # reconnects fire on_ready again
        self.cog.set_admin.assert_awaited_once_with(10, True)

    async def test_role_name_is_configurable(self):
        with patch.dict(os.environ, {'STAFF_ROLE_NAME': 'Council'}):
            cog = StaffSync(SimpleNamespace())
        cog.set_admin = AsyncMock()
        await cog.on_member_update(member(10, []), member(10, ['Staff']))
        cog.set_admin.assert_not_awaited()
        await cog.on_member_update(member(10, []), member(10, ['Council']))
        cog.set_admin.assert_awaited_once_with(10, True)
