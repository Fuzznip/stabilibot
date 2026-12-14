"""Clan check-in tests. Discord is faked; nothing here touches the network."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("GUILD_ID", "1")

import discord
from cogs import checkin

START = datetime(2026, 6, 1, tzinfo=timezone.utc)
DEADLINE = START + timedelta(days=28)


def make_guild(members):
    """members: (id, name, is_member, checked_in, joined_days_before_start, bot)"""
    member_role, checked_role = SimpleNamespace(name="Member", members=[]), SimpleNamespace(name="Checked In", members=[])
    people = {}
    for id, name, is_member, checked, joined_days, bot in members:
        m = MagicMock()
        m.id, m.display_name, m.bot, m.mention = id, name, bot, f"<@{id}>"
        m.joined_at = START - timedelta(days=joined_days)
        m.add_roles = AsyncMock()
        m.roles = [r for r, has in ((member_role, is_member), (checked_role, checked)) if has]
        for r in m.roles:
            r.members.append(m)
        people[id] = m
    guild = MagicMock()
    guild.roles = [member_role, checked_role]
    channels = {10: MagicMock(send=AsyncMock()), 20: MagicMock(send=AsyncMock())}
    guild.get_channel.side_effect = channels.get
    return guild, people, channels


ROSTER = [
    (1, "zed", True, False, 400, False),      # owes a check-in
    (2, "Amy", True, False, 100, False),      # owes a check-in
    (3, "done", True, True, 400, False),      # already checked in
    (4, "newbie", True, False, 5, False),     # joined too recently
    (5, "guest", False, False, 400, False),   # not a clan member
    (6, "robot", True, False, 400, True),     # bot
]


def announcement(sent=0, closed=False):
    button = SimpleNamespace(custom_id=checkin.BUTTON_ID, disabled=closed)
    message = MagicMock()
    message.created_at, message.jump_url = START, "https://discord.test/msg"
    message.embeds = [checkin.build_embed(DEADLINE, sent)]
    message.components = [SimpleNamespace(children=[button])]
    message.edit, message.channel.send = AsyncMock(), AsyncMock()
    return message


class PureTests(unittest.TestCase):
    def test_reminder_schedule(self):
        at = lambda days: checkin.reminders_due(START, DEADLINE, START + timedelta(days=days))
        self.assertEqual([at(d) for d in (0, 13.9, 14, 24.9, 25, 28)], [0, 0, 1, 1, 2, 2])

    def test_short_round_gets_one_reminder(self):
        deadline = START + timedelta(days=4)  # 3 days before the end is earlier than halfway
        self.assertEqual(checkin.reminders_due(START, deadline, START + timedelta(days=1.5)), 0)
        self.assertEqual(checkin.reminders_due(START, deadline, deadline), 1)

    def test_footer_round_trips_reminder_count(self):
        self.assertEqual(checkin.reminders_sent(checkin.build_embed(DEADLINE)), 0)
        self.assertEqual(checkin.reminders_sent(checkin.build_embed(DEADLINE, 2)), 2)
        self.assertEqual(checkin.reminders_sent(discord.Embed()), 0)

    def test_pending_is_only_established_unchecked_clan_members(self):
        guild, people, _ = make_guild(ROSTER)
        self.assertEqual(checkin.pending_members(guild, START), [people[2], people[1]])  # sorted by name

    def test_pending_is_empty_when_roles_are_missing(self):
        guild, _, _ = make_guild(ROSTER)
        guild.roles = guild.roles[:1]
        self.assertEqual(checkin.pending_members(guild, START), [])

    def test_chunks_respect_the_limit_and_lose_nothing(self):
        lines = [f"<@{n:018d}>" for n in range(300)]
        chunks = checkin.chunk_lines(lines, separator=" ", limit=200)
        self.assertTrue(all(len(c) <= 200 for c in chunks))
        self.assertEqual(" ".join(chunks).split(" "), lines)
        self.assertEqual(checkin.chunk_lines([]), [])

    def test_open_detection(self):
        self.assertTrue(checkin.is_open(announcement()))
        self.assertFalse(checkin.is_open(announcement(closed=True)))
        self.assertFalse(checkin.is_open(SimpleNamespace(components=[])))


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.multiple(checkin, CHANNEL_ID=10, REPORT_CHANNEL_ID=20)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def advance(self, guild, message, days):
        with patch.object(discord.utils, "utcnow", return_value=START + timedelta(days=days)):
            await checkin.Checkin(MagicMock()).advance(guild, message)

    async def test_view_is_persistent_and_closed_view_is_disabled(self):
        self.assertTrue(checkin.CheckinView().is_persistent())
        self.assertTrue(checkin.CheckinView(closed=True).done.disabled)
        self.assertFalse(checkin.CheckinView().done.disabled)

    async def click(self, guild, member):
        interaction = SimpleNamespace(guild=guild, user=member, response=SimpleNamespace(send_message=AsyncMock()))
        await checkin.CheckinView().done.callback(interaction)

    async def test_button_grants_role_to_clan_members_only(self):
        guild, people, _ = make_guild(ROSTER)
        await self.click(guild, people[1])
        self.assertIs(people[1].add_roles.call_args.args[0], guild.roles[1])
        for id in (3, 5):  # already checked in, not a member
            await self.click(guild, people[id])
            people[id].add_roles.assert_not_called()

    async def test_nothing_happens_before_halfway(self):
        guild, _, channels = make_guild(ROSTER)
        message = announcement()
        await self.advance(guild, message, 5)
        message.channel.send.assert_not_awaited()
        message.edit.assert_not_awaited()
        channels[20].send.assert_not_awaited()

    async def test_reminder_pings_pending_members_once(self):
        guild, _, _ = make_guild(ROSTER)
        message = announcement()
        await self.advance(guild, message, 14)
        text = message.channel.send.call_args.args[0]
        self.assertIn("<@1>", text)
        self.assertIn("<@2>", text)
        for id in (3, 4, 5, 6):
            self.assertNotIn(f"<@{id}>", text)
        self.assertEqual(checkin.reminders_sent(message.edit.call_args.kwargs["embed"]), 1)

        already = announcement(sent=1)
        await self.advance(guild, already, 15)
        already.channel.send.assert_not_awaited()

    async def test_downtime_sends_one_reminder_not_two(self):
        guild, _, _ = make_guild(ROSTER)
        message = announcement()
        await self.advance(guild, message, 26)
        message.channel.send.assert_awaited_once()
        self.assertEqual(checkin.reminders_sent(message.edit.call_args.kwargs["embed"]), 2)

    async def test_close_reports_to_staff_and_removes_nobody(self):
        guild, people, channels = make_guild(ROSTER)
        message = announcement(sent=2)
        await self.advance(guild, message, 28)
        report = "\n".join(call.args[0] for call in channels[20].send.call_args_list)
        self.assertIn("2 members did not check in", report)
        self.assertIn("<@1>", report)
        self.assertIn("<@2>", report)
        self.assertNotIn("<@3>", report)
        self.assertTrue(all(not c.kwargs["allowed_mentions"].users for c in channels[20].send.call_args_list))
        self.assertTrue(message.edit.call_args.kwargs["view"].done.disabled)
        message.channel.send.assert_not_awaited()
        for m in people.values():
            m.kick.assert_not_called()
            m.remove_roles.assert_not_called()

    async def test_setup_problem_names_what_is_missing(self):
        guild, _, _ = make_guild(ROSTER)
        cog = checkin.Checkin(MagicMock())
        self.assertIsNone(cog.setup_problem(guild))
        with patch.object(checkin, "REPORT_CHANNEL_ID", 0):
            self.assertIn("CHECKIN_REPORT_CHANNEL_ID", cog.setup_problem(guild))
        guild.roles = guild.roles[:1]
        self.assertIn("Checked In", cog.setup_problem(guild))


if __name__ == "__main__":
    unittest.main()
