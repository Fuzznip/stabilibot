"""Clan members leaving the server. Discord and the backend are faked; nothing touches the network."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from cogs import departures
from cogs.departures import Departures

PENDING = {
    "id": "abc-123", "discord_id": "10", "runescape_name": "Zezima", "alt_names": ["Zezima Alt"],
    "previous_rank": "Gold", "left_at": "2026-12-14T18:00:00+00:00", "discord_message_id": None,
    "status": "pending", "actioned_by": None, "actioned_at": None,
}
ACTIONED = {**PENDING, "status": "actioned", "actioned_by": "77", "actioned_at": "2026-12-14T19:00:00+00:00"}


def member(ident, roles=(), bot=False, guild=1):
    return SimpleNamespace(id=ident, bot=bot, guild=SimpleNamespace(id=guild),
                           roles=[SimpleNamespace(name=name) for name in roles])


class DepartureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {'GUILD_ID': '1', 'BACKEND_URL': 'https://example.com',
                                           'DEPARTURE_CHANNEL_ID': '50', 'DEPARTURE_SWEEP_LIMIT': '2'})
        self.env.start()
        os.environ.pop('STAFF_ROLE_NAME', None)

        self.channel = MagicMock()
        self.channel.send = AsyncMock(return_value=SimpleNamespace(id=999))
        self.guild = MagicMock()
        self.guild.roles = [SimpleNamespace(name='Staff', mention='<@&5>')]
        self.guild.get_channel.side_effect = {50: self.channel}.get
        self.guild.get_member.return_value = None
        self.channel.guild = self.guild
        bot = SimpleNamespace(get_guild=lambda ident: self.guild if ident == 1 else None)

        self.cog = Departures(bot)
        self.calls = []
        self.answers = {}
        self.cog.request = self.fake_request

    async def asyncTearDown(self):
        self.env.stop()

    async def fake_request(self, method, path, body=None):
        self.calls.append((method, path, body))
        return self.answers.get((method, path), (200, {"departure": None}))

    async def test_member_leaving_is_reported_and_staff_are_notified(self):
        self.answers[("POST", "/clan-departures")] = (201, {"departure": PENDING})

        await self.cog.on_member_remove(member(10, ['Member']))

        self.assertEqual(self.calls[0], ("POST", "/clan-departures", {"discord_id": "10"}))
        sent = self.channel.send.await_args.kwargs
        self.assertEqual(sent["content"], '<@&5>')
        embed = sent["embed"]
        self.assertIn("**Zezima** (<@10>)", embed.description)
        self.assertEqual([(f.name, f.value) for f in embed.fields],
                         [("Rank", "Gold"), ("Alts to remove too", "Zezima Alt")])
        self.assertEqual(departures.departure_id_of(SimpleNamespace(embeds=[embed])), "abc-123")
        self.assertFalse(sent["view"].removed.disabled)
        self.assertEqual(self.calls[1], ("PATCH", "/clan-departures/abc-123", {"discord_message_id": "999"}))

    async def test_non_members_bots_and_other_servers_post_nothing(self):
        await self.cog.on_member_remove(member(10))                 # backend: not a clan member
        await self.cog.on_member_remove(member(11, bot=True))
        await self.cog.on_member_remove(member(12, guild=2))
        self.assertEqual(len(self.calls), 1)
        self.channel.send.assert_not_awaited()

    async def test_nothing_happens_until_the_channel_is_configured(self):
        self.cog.channel_id = 0
        await self.cog.on_member_remove(member(10, ['Member']))
        await self.cog.sweep()
        self.assertEqual(self.calls, [])

    def interaction(self, roles):
        interaction = MagicMock()
        interaction.user = member(77, roles)
        interaction.message = SimpleNamespace(embeds=[departures.build_embed(PENDING)])
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        return interaction

    async def test_staff_confirming_settles_the_departure(self):
        self.answers[("POST", "/clan-departures/abc-123/action")] = (200, ACTIONED)
        interaction = self.interaction(['Staff'])

        await self.cog.confirm(interaction)

        self.assertEqual(self.calls, [("POST", "/clan-departures/abc-123/action", {"actioned_by": "77"})])
        edited = interaction.edit_original_response.await_args.kwargs
        self.assertIn("confirmed by <@77>", edited["embed"].description)
        self.assertEqual(edited["embed"].colour, discord.Colour.green())
        self.assertTrue(edited["view"].removed.disabled)

    async def test_only_staff_can_confirm_and_a_backend_failure_leaves_the_button(self):
        outsider = self.interaction(['Member'])
        await self.cog.confirm(outsider)
        self.assertEqual(self.calls, [])
        outsider.response.send_message.assert_awaited_once()

        self.answers[("POST", "/clan-departures/abc-123/action")] = (None, None)
        staff = self.interaction(['Staff'])
        await self.cog.confirm(staff)
        staff.edit_original_response.assert_not_awaited()
        staff.followup.send.assert_awaited_once()

    async def test_sweep_posts_unposted_departures_and_catches_missed_leaves(self):
        posted = {**PENDING, "id": "already", "discord_message_id": "1"}
        self.answers[("GET", "/clan-departures")] = (200, [PENDING, posted])
        self.answers[("GET", "/users")] = (200, [
            {"discord_id": "20", "is_member": True},     # still here
            {"discord_id": "21", "is_member": True},     # gone
            {"discord_id": "22", "is_member": True},     # missing from the cache only
            {"discord_id": "23", "is_member": False},    # guest
            {"discord_id": "guest-abc", "is_member": True},
        ])
        self.guild.get_member.side_effect = lambda ident: object() if ident == 20 else None

        async def fetch_member(ident):
            if ident == 21:
                raise discord.NotFound(MagicMock(status=404), "gone")
            return object()
        self.guild.fetch_member = fetch_member

        await self.cog.sweep()

        self.assertEqual(self.channel.send.await_count, 1)   # only the unposted departure
        self.assertIn(("PATCH", "/clan-departures/abc-123", {"discord_message_id": "999"}), self.calls)
        reported = [body for method, path, body in self.calls if (method, path) == ("POST", "/clan-departures")]
        self.assertEqual(reported, [{"discord_id": "21"}])

    async def test_sweep_refuses_to_act_when_too_many_members_look_gone(self):
        self.answers[("GET", "/clan-departures")] = (200, [])
        self.answers[("GET", "/users")] = (200, [{"discord_id": str(i), "is_member": True} for i in range(30, 33)])
        self.guild.fetch_member = AsyncMock(side_effect=AssertionError("must not be asked"))

        await self.cog.sweep()
        await self.cog.sweep()

        self.assertNotIn("POST", [method for method, _, _ in self.calls])
        self.assertEqual(self.channel.send.await_count, 1)   # warned once, not every sweep
        self.assertIn("3 clan members", self.channel.send.await_args.args[0])


if __name__ == '__main__':
    unittest.main()
