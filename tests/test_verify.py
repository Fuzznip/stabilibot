"""Join gate tests. Discord is faked; nothing here touches the network."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("GUILD_ID", "1")

import discord
from cogs import tickets, verify

NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
ROLE_CREATED = NOW - timedelta(days=30)


class Role(SimpleNamespace):
    __hash__ = object.__hash__  # roles are used as permission-overwrite keys


def role(name, created_at=ROLE_CREATED):
    return Role(name=name, created_at=created_at)


EVERYONE, UNVERIFIED, GUEST, APPLICANT = role("@everyone"), role("Unverified"), role("Guest"), role("Applicant")
STAFF = role("Staff")
STAFF.mention = "<@&staff>"


def member(id, roles=(), joined_hours_ago=1, bot=False):
    m = MagicMock(spec=discord.Member)
    m.id, m.bot, m.roles = id, bot, [EVERYONE, *roles]
    m.joined_at = NOW - timedelta(hours=joined_hours_ago)
    m.mention = f"<@{id}>"
    return m


def guild(members=(), channels=()):
    g = MagicMock()
    g.roles = [EVERYONE, UNVERIFIED, GUEST, APPLICANT, STAFF]
    g.default_role = EVERYONE
    g.members, g.text_channels = list(members), list(channels)
    g.get_member.side_effect = lambda id: next((m for m in g.members if m.id == id), None)
    g.get_channel.return_value = None
    for m in g.members:
        m.guild = g
    return g


def vouch_channel(newcomer_id, friend_id, age_hours=1):
    return SimpleNamespace(topic=verify.vouch_topic(newcomer_id, friend_id),
                           created_at=NOW - timedelta(hours=age_hours), delete=AsyncMock())


class HelperTests(unittest.TestCase):
    def test_rsn_validation(self):
        for good in ("Zezima", "Iron Man 99", "a-b_c"):
            self.assertTrue(verify.valid_rsn(good), good)
        for bad in ("", "   ", "thirteen chars", "bad!name", "http://x.co"):
            self.assertFalse(verify.valid_rsn(bad), bad)

    def test_topic_round_trip(self):
        self.assertEqual(verify.parse_vouch_topic(verify.vouch_topic(11, 22)), (11, 22))
        for other in (None, "", "general chat", "verify-vouch newcomer=1 friend=x"):
            self.assertIsNone(verify.parse_vouch_topic(other))

    def test_total_level_parsing(self):
        self.assertEqual(verify.parse_total_level("123456,1812,98765432\n1,99,13034431\n"), 1812)
        self.assertEqual(verify.parse_total_level("-1,-1,-1\n"), 0)  # unranked overall
        for junk in ("", "<html>busy</html>", "1"):
            self.assertIsNone(verify.parse_total_level(junk))

    def test_who_can_vouch(self):
        newcomer = member(1, [UNVERIFIED])
        self.assertIsNone(verify.vouch_problem(newcomer, member(2, [GUEST]), UNVERIFIED))
        self.assertIsNotNone(verify.vouch_problem(newcomer, newcomer, UNVERIFIED))
        self.assertIsNotNone(verify.vouch_problem(newcomer, member(3, bot=True), UNVERIFIED))
        self.assertIsNotNone(verify.vouch_problem(newcomer, member(4, [UNVERIFIED]), UNVERIFIED))
        self.assertIsNotNone(verify.vouch_problem(newcomer, SimpleNamespace(id=5), UNVERIFIED))  # not a Member
        self.assertIsNotNone(verify.vouch_problem(newcomer, None, UNVERIFIED))


class UiTests(unittest.IsolatedAsyncioTestCase):
    async def test_views_are_persistent_and_modals_serialise(self):
        self.assertTrue(verify.VerifyPanel().is_persistent())
        self.assertTrue(verify.VouchView().is_persistent())
        payload = verify.FriendModal().to_dict()
        label = payload["components"][0]
        self.assertEqual(label["type"], discord.ComponentType.label.value)
        self.assertEqual(label["component"]["type"], discord.ComponentType.user_select.value)
        self.assertEqual(verify.RsnModal().to_dict()["components"][0]["components"][0]["max_length"], 12)

    async def test_panel_refuses_verified_members(self):
        clicker = member(1, [GUEST])
        g = guild([clicker])
        interaction = SimpleNamespace(guild=g, user=clicker, response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock()))
        await verify.VerifyPanel().clan.callback(interaction)
        interaction.response.send_modal.assert_not_awaited()
        clicker.roles.append(UNVERIFIED)
        await verify.VerifyPanel().friend.callback(interaction)
        self.assertIsInstance(interaction.response.send_modal.call_args.args[0], verify.FriendModal)

    def rsn_submit(self, newcomer, rsn=" Zezima ", channel_hidden=False):
        modal = verify.RsnModal()
        modal.rsn.value = rsn
        channel = MagicMock()
        channel.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=False if channel_hidden else None)
        interaction = SimpleNamespace(guild=guild([newcomer]), user=newcomer, channel=channel,
                                      followup=SimpleNamespace(send=AsyncMock()),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
        return modal, interaction

    async def test_result_is_also_sent_by_dm_when_the_verify_channel_is_hidden(self):
        for hidden in (False, True):
            newcomer = member(1, [UNVERIFIED])
            modal, interaction = self.rsn_submit(newcomer, channel_hidden=hidden)
            with patch.object(verify, "hiscores_total", AsyncMock(return_value=1000)):
                await modal.callback(interaction)
            self.assertEqual(newcomer.send.await_count, 1 if hidden else 0)
        self.assertEqual(newcomer.send.call_args.args[0], interaction.followup.send.call_args.args[0])

        newcomer = member(1, [UNVERIFIED])  # DMs closed: still verifies
        newcomer.send.side_effect = discord.Forbidden(MagicMock(status=403), "cannot send messages to this user")
        modal, interaction = self.rsn_submit(newcomer, channel_hidden=True)
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)):
            await modal.callback(interaction)
        newcomer.add_roles.assert_awaited_once()

    async def test_rsn_submit_swaps_roles_and_sets_nickname(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)) as lookup:
            await modal.callback(interaction)
        lookup.assert_awaited_once_with("Zezima")
        newcomer.add_roles.assert_awaited_once()
        self.assertIs(newcomer.add_roles.call_args.args[0], APPLICANT)
        self.assertIs(newcomer.remove_roles.call_args.args[0], UNVERIFIED)
        self.assertEqual(newcomer.edit.call_args.kwargs["nick"], "Zezima")
        self.assertNotIn("minimum requirements", interaction.followup.send.call_args.args[0])

    async def test_missing_or_unreachable_hiscores_offers_a_ticket(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        for answer in (False, None):  # not on hiscores, hiscores unreachable
            with patch.object(verify, "hiscores_total", AsyncMock(return_value=answer)):
                await modal.callback(interaction)
            self.assertIsInstance(interaction.followup.send.call_args.kwargs["view"], tickets.TicketPanel)
        self.assertEqual(interaction.followup.send.await_count, 2)
        newcomer.add_roles.assert_not_awaited()
        newcomer.edit.assert_not_awaited()

    async def test_below_total_requirement_still_verifies_with_a_notice(self):
        for total in (0, verify.MIN_TOTAL_LEVEL - 1):
            newcomer = member(1, [UNVERIFIED])
            modal, interaction = self.rsn_submit(newcomer)
            with patch.object(verify, "hiscores_total", AsyncMock(return_value=total)):
                await modal.callback(interaction)
            self.assertIs(newcomer.add_roles.call_args.args[0], APPLICANT)
            self.assertEqual(newcomer.edit.call_args.kwargs["nick"], "Zezima")
            message = interaction.followup.send.call_args.args[0]
            self.assertIn("You're verified", message)
            self.assertIn("minimum requirements", message)

    async def test_nickname_refusal_does_not_block_verifying(self):
        newcomer = member(1, [UNVERIFIED])
        newcomer.edit.side_effect = discord.Forbidden(MagicMock(status=403), "missing permissions")
        modal, interaction = self.rsn_submit(newcomer)
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)):
            await modal.callback(interaction)
        newcomer.add_roles.assert_awaited_once()
        self.assertNotIn("nickname", interaction.followup.send.call_args.args[0])

    async def test_bad_rsn_changes_nothing(self):
        newcomer = member(1, [UNVERIFIED])
        modal = verify.RsnModal()
        modal.rsn.value = "discord.gg/scam"
        interaction = SimpleNamespace(guild=guild([newcomer]), user=newcomer, response=SimpleNamespace(send_message=AsyncMock()))
        await modal.callback(interaction)
        newcomer.add_roles.assert_not_awaited()

    def welcome_channel(self, g, send=None):
        channel = SimpleNamespace(send=send or AsyncMock())
        g.get_channel.side_effect = lambda id: channel if id == 777 else None
        patcher = patch.object(verify, "WELCOME_CHANNEL_ID", 777)
        patcher.start()
        self.addCleanup(patcher.stop)
        return channel

    def assert_welcomed(self, channel, member):
        channel.send.assert_awaited_once()
        text = channel.send.call_args.args[0]
        self.assertIn(text, [line.format(user=member.mention) for line in verify.WELCOME_MESSAGES])
        self.assertFalse(channel.send.call_args.kwargs["allowed_mentions"].users)  # shown, not pinged

    def test_welcome_lines_all_mention_the_user(self):
        self.assertEqual(len(verify.WELCOME_MESSAGES), 13)
        for line in verify.WELCOME_MESSAGES:
            self.assertEqual(line.count("{user}"), 1, line)

    async def test_rsn_verify_posts_a_welcome(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        channel = self.welcome_channel(interaction.guild)
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=1000)):  # below the bar still verifies
            await modal.callback(interaction)
        self.assert_welcomed(channel, newcomer)

    async def test_failed_rsn_verify_posts_no_welcome(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        channel = self.welcome_channel(interaction.guild)
        for answer in (False, None):
            with patch.object(verify, "hiscores_total", AsyncMock(return_value=answer)):
                await modal.callback(interaction)
        interaction.guild.roles = [EVERYONE, UNVERIFIED]  # Applicant role missing
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)):
            await modal.callback(interaction)
        channel.send.assert_not_awaited()

    async def test_welcome_failure_does_not_block_verifying(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        self.welcome_channel(interaction.guild, send=AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "missing access")))
        with patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)):
            await modal.callback(interaction)
        self.assertIn("You're verified", interaction.followup.send.call_args.args[0])

    async def test_no_welcome_channel_configured_posts_nothing(self):
        newcomer = member(1, [UNVERIFIED])
        modal, interaction = self.rsn_submit(newcomer)
        with patch.object(verify, "WELCOME_CHANNEL_ID", 0), \
                patch.object(verify, "hiscores_total", AsyncMock(return_value=2000)):
            await modal.callback(interaction)
        interaction.guild.get_channel.assert_not_called()
        newcomer.add_roles.assert_awaited_once()

    async def test_friend_yes_posts_a_welcome_and_no_does_not(self):
        newcomer, friend = member(1, [UNVERIFIED]), member(2, [GUEST])
        g = guild([newcomer, friend])
        channel = self.welcome_channel(g)
        await verify.VouchView().no.callback(self.vouch_click(friend, g, vouch_channel(1, 2)))
        channel.send.assert_not_awaited()
        await verify.VouchView().yes.callback(self.vouch_click(friend, g, vouch_channel(1, 2)))
        self.assert_welcomed(channel, newcomer)

    def vouch_click(self, clicker, g, channel, kick_members=False):
        clicker.guild_permissions = SimpleNamespace(kick_members=kick_members)
        return SimpleNamespace(guild=g, user=clicker, channel=channel, followup=SimpleNamespace(send=AsyncMock()),
                               response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))

    async def test_only_the_named_friend_or_staff_can_answer(self):
        newcomer, friend, stranger, staff = member(1, [UNVERIFIED]), member(2, [GUEST]), member(3, [GUEST]), member(4)
        channel = vouch_channel(1, 2)
        g = guild([newcomer, friend, stranger, staff], [channel])
        await verify.VouchView().yes.callback(self.vouch_click(stranger, g, channel))
        newcomer.add_roles.assert_not_awaited()
        channel.delete.assert_not_awaited()
        await verify.VouchView().yes.callback(self.vouch_click(staff, g, channel, kick_members=True))
        self.assertIs(newcomer.add_roles.call_args.args[0], GUEST)
        channel.delete.assert_awaited_once()

    async def test_friend_yes_admits_and_no_kicks(self):
        newcomer, friend = member(1, [UNVERIFIED]), member(2, [GUEST])
        channel = vouch_channel(1, 2)
        g = guild([newcomer, friend], [channel])
        await verify.VouchView().yes.callback(self.vouch_click(friend, g, channel))
        self.assertIs(newcomer.add_roles.call_args.args[0], GUEST)
        self.assertIs(newcomer.remove_roles.call_args.args[0], UNVERIFIED)
        newcomer.kick.assert_not_awaited()
        channel.delete.assert_awaited_once()

        channel = vouch_channel(1, 2)
        await verify.VouchView().no.callback(self.vouch_click(friend, g, channel))
        newcomer.kick.assert_awaited_once()
        channel.delete.assert_awaited_once()


class SweepTests(unittest.IsolatedAsyncioTestCase):
    async def sweep(self, g):
        with patch.object(discord.utils, "utcnow", return_value=NOW):
            await verify.Verify(MagicMock()).run_sweep(g)

    async def test_tags_missed_joiners_and_kicks_overdue_only(self):
        missed = member(1)                                             # joined while bot was down
        fresh = member(2, [UNVERIFIED], joined_hours_ago=2)
        overdue = member(3, [UNVERIFIED], joined_hours_ago=49)
        verified = member(4, [GUEST], joined_hours_ago=500)
        old_roleless = member(5, joined_hours_ago=24 * 400)            # predates the gate
        old_tagged = member(6, [UNVERIFIED], joined_hours_ago=24 * 400)  # tagged by hand
        a_bot = member(7, bot=True)
        await self.sweep(guild([missed, fresh, overdue, verified, old_roleless, old_tagged, a_bot]))
        self.assertIs(missed.add_roles.call_args.args[0], UNVERIFIED)
        overdue.kick.assert_awaited_once()
        for untouched in (fresh, verified, old_roleless, old_tagged, a_bot):
            untouched.kick.assert_not_awaited()
            untouched.add_roles.assert_not_awaited()
        missed.kick.assert_not_awaited()

    async def test_open_ticket_holds_off_the_kick(self):
        overdue = member(3, [UNVERIFIED], joined_hours_ago=49)
        ticket = SimpleNamespace(topic=tickets.ticket_topic(3), created_at=NOW, delete=AsyncMock())
        await self.sweep(guild([overdue], [ticket]))
        overdue.kick.assert_not_awaited()
        ticket.delete.assert_not_awaited()

    async def test_kick_can_be_disabled(self):
        overdue = member(3, [UNVERIFIED], joined_hours_ago=49)
        with patch.object(verify, "KICK_AFTER_HOURS", 0):
            await self.sweep(guild([overdue]))
        overdue.kick.assert_not_awaited()

    async def test_closes_stale_and_orphaned_vouch_channels(self):
        waiting, stale, orphan = vouch_channel(1, 9, age_hours=2), vouch_channel(2, 9, age_hours=25), vouch_channel(404, 9)
        other = SimpleNamespace(topic="general chat", created_at=NOW - timedelta(days=900), delete=AsyncMock())
        g = guild([member(1, [UNVERIFIED]), member(2, [UNVERIFIED])], [waiting, stale, orphan, other])
        await self.sweep(g)
        stale.delete.assert_awaited_once()
        orphan.delete.assert_awaited_once()
        waiting.delete.assert_not_awaited()
        other.delete.assert_not_awaited()

    async def test_inert_without_the_role(self):
        g = guild([member(1)])
        g.roles = [EVERYONE]
        await self.sweep(g)
        g.members[0].add_roles.assert_not_awaited()


class TicketTests(unittest.IsolatedAsyncioTestCase):
    def click(self, clicker, g, channel, manage_channels=False):
        clicker.guild_permissions = SimpleNamespace(manage_channels=manage_channels)
        return SimpleNamespace(guild=g, user=clicker, channel=channel, followup=SimpleNamespace(send=AsyncMock()),
                               response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))

    def test_topic_round_trip(self):
        self.assertEqual(tickets.parse_ticket_topic(tickets.ticket_topic(11)), 11)
        for other in (None, "", "general chat", verify.vouch_topic(1, 2)):
            self.assertIsNone(tickets.parse_ticket_topic(other))
        self.assertIsNone(verify.parse_vouch_topic(tickets.ticket_topic(11)))

    async def test_views_are_persistent(self):
        self.assertTrue(tickets.TicketPanel().is_persistent())
        self.assertTrue(tickets.TicketView().is_persistent())

    async def test_open_creates_a_private_channel_with_staff(self):
        opener = member(1, [UNVERIFIED])
        opener.name = "newbie"
        g = guild([opener])
        created = MagicMock(send=AsyncMock(), mention="#ticket-newbie")
        g.create_text_channel = AsyncMock(return_value=created)
        panel_channel = SimpleNamespace(category="Welcome")
        await tickets.TicketPanel().open.callback(self.click(opener, g, panel_channel))
        kwargs = g.create_text_channel.call_args.kwargs
        self.assertEqual(g.create_text_channel.call_args.args[0], "ticket-newbie")
        self.assertEqual(kwargs["category"], "Welcome")
        self.assertEqual(tickets.parse_ticket_topic(kwargs["topic"]), 1)
        overwrites = kwargs["overwrites"]
        self.assertFalse(overwrites[EVERYONE].view_channel)
        self.assertTrue(overwrites[opener].view_channel)
        self.assertTrue(overwrites[STAFF].view_channel)
        self.assertIsInstance(created.send.call_args.kwargs["view"], tickets.TicketView)

    async def test_one_open_ticket_per_person(self):
        opener = member(1)
        existing = SimpleNamespace(topic=tickets.ticket_topic(1), mention="#ticket-newbie")
        g = guild([opener], [existing])
        g.create_text_channel = AsyncMock()
        interaction = self.click(opener, g, SimpleNamespace(category=None))
        await tickets.TicketPanel().open.callback(interaction)
        g.create_text_channel.assert_not_awaited()
        self.assertIn("#ticket-newbie", interaction.response.send_message.call_args.args[0])

    def setUp(self):
        tickets.close_requests.clear()
        for name, value in (("TRANSCRIPT_CHANNEL_ID", 0), ("LOG_CHANNEL_ID", 0)):  # ignore any local .env
            patcher = patch.object(tickets, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ticket_channel(self, g, messages=(), id=50):
        async def history(limit=None, oldest_first=None):
            for message in messages:
                yield message
        return SimpleNamespace(id=id, topic=tickets.ticket_topic(1), name="ticket-newbie", guild=g,
                               delete=AsyncMock(), history=history)

    def message(self, author_id, name, text, attachments=(), embeds=()):
        return SimpleNamespace(created_at=NOW, author=SimpleNamespace(id=author_id, display_name=name),
                               clean_content=text, attachments=list(attachments), embeds=list(embeds))

    async def test_panel_commands_turn_off_reactions_in_their_channel(self):
        for cog, command, view in ((tickets.Tickets(MagicMock()), "ticket_panel", tickets.TicketPanel),
                                   (verify.Verify(MagicMock()), "verify_panel", verify.VerifyPanel)):
            channel = MagicMock(send=AsyncMock(), set_permissions=AsyncMock())
            channel.overwrites_for.side_effect = lambda target: discord.PermissionOverwrite(send_messages=False)
            ctx = SimpleNamespace(channel=channel, guild=guild(), respond=AsyncMock())
            await getattr(cog, command).callback(cog, ctx)
            self.assertIsInstance(channel.send.call_args.kwargs["view"], view)
            self.assertIs(channel.set_permissions.call_args.args[0], EVERYONE)
            overwrite = channel.set_permissions.call_args.kwargs["overwrite"]
            self.assertIs(overwrite.add_reactions, False)
            self.assertIs(overwrite.send_messages, False)  # existing settings survive

    async def panel_permissions(self, cog, command, g):
        channel = MagicMock(send=AsyncMock(), set_permissions=AsyncMock())
        channel.overwrites_for.side_effect = lambda target: discord.PermissionOverwrite()
        await getattr(cog, command).callback(cog, SimpleNamespace(channel=channel, guild=g, respond=AsyncMock()))
        return [(call.args[0], call.kwargs["overwrite"].view_channel) for call in channel.set_permissions.call_args_list]

    async def test_verify_channel_is_hidden_from_verified_members(self):
        g = guild()
        # The bot and the roles that keep access are granted before @everyone loses it.
        self.assertEqual(await self.panel_permissions(verify.Verify(MagicMock()), "verify_panel", g),
                         [(g.me, True), (UNVERIFIED, True), (STAFF, True), (EVERYONE, False)])
        # The ticket panel channel stays visible to everyone.
        self.assertEqual(await self.panel_permissions(tickets.Tickets(MagicMock()), "ticket_panel", g),
                         [(EVERYONE, None)])
        # Without the Unverified role the gate is inert, so nothing is hidden.
        g.roles = [EVERYONE, STAFF]
        self.assertEqual(await self.panel_permissions(verify.Verify(MagicMock()), "verify_panel", g),
                         [(EVERYONE, None)])

    async def test_panel_is_still_posted_when_reactions_cannot_be_turned_off(self):
        channel = MagicMock(send=AsyncMock(), set_permissions=AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "missing permissions")))
        channel.overwrites_for.return_value = discord.PermissionOverwrite()
        ctx = SimpleNamespace(channel=channel, guild=guild(), respond=AsyncMock())
        await tickets.post_panel(ctx, "text", tickets.TicketPanel())
        channel.send.assert_awaited_once()
        self.assertIn("couldn't change this channel's permissions", ctx.respond.call_args.args[0])

    async def test_double_click_opens_one_ticket(self):
        opener = member(1)
        opener.name = "newbie"
        g = guild([opener])
        second = self.click(opener, g, SimpleNamespace(category=None))

        async def create(*args, **kwargs):  # the second click lands while the channel is being created
            await tickets.TicketPanel().open.callback(second)
            return MagicMock(send=AsyncMock(), mention="#ticket-newbie")
        g.create_text_channel = AsyncMock(side_effect=create)
        await tickets.TicketPanel().open.callback(self.click(opener, g, SimpleNamespace(category=None)))
        self.assertEqual(g.create_text_channel.await_count, 1)
        self.assertTrue(second.response.send_message.call_args.kwargs["ephemeral"])
        self.assertEqual(tickets.opening, set())

    async def test_only_staff_can_close(self):
        opener, stranger, staff, admin = member(1), member(2, [GUEST]), member(3, [STAFF]), member(4)
        g = guild([opener, stranger, staff, admin])
        for clicker, manage, allowed in ((stranger, False, False), (opener, False, False), (staff, False, True), (admin, True, True)):
            channel = self.ticket_channel(g)
            await tickets.TicketView().close.callback(self.click(clicker, g, channel, manage_channels=manage))
            self.assertEqual(channel.delete.await_count, 1 if allowed else 0, clicker.id)

    async def test_opener_pressing_close_pings_staff_once_per_cooldown(self):
        opener, stranger = member(1), member(2, [GUEST])
        g = guild([opener, stranger])
        channel = self.ticket_channel(g)
        with patch.object(discord.utils, "utcnow", return_value=NOW):
            first = self.click(opener, g, channel)
            await tickets.TicketView().close.callback(first)
            again = self.click(opener, g, channel)
            await tickets.TicketView().close.callback(again)
            other = self.click(stranger, g, channel)
            await tickets.TicketView().close.callback(other)
        ping = first.response.send_message.call_args
        self.assertIn(STAFF.mention, ping.args[0])
        self.assertEqual(ping.kwargs["allowed_mentions"].roles, [STAFF])
        self.assertFalse(ping.kwargs.get("ephemeral", False))
        for quiet in (again, other):  # repeat presses and non-openers never ping
            self.assertTrue(quiet.response.send_message.call_args.kwargs["ephemeral"])
            self.assertNotIn(STAFF.mention, quiet.response.send_message.call_args.args[0])
        with patch.object(discord.utils, "utcnow", return_value=NOW + tickets.CLOSE_REQUEST_COOLDOWN):
            later = self.click(opener, g, channel)
            await tickets.TicketView().close.callback(later)
        self.assertIn(STAFF.mention, later.response.send_message.call_args.args[0])
        channel.delete.assert_not_awaited()

    async def test_close_saves_a_transcript_before_deleting(self):
        staff = member(3, [STAFF])
        staff.display_name = "Mod"
        g = guild([staff])
        transcripts = SimpleNamespace(id=900, send=AsyncMock())
        g.get_channel.side_effect = lambda id: transcripts if id == 900 else None
        channel = self.ticket_channel(g, [
            self.message(1, "newbie", "I can't verify", attachments=[SimpleNamespace(filename="stats.png")]),
            self.message(3, "Mod", "Sorted, you're in"),
        ])
        order = MagicMock()
        order.attach_mock(transcripts.send, "send")
        order.attach_mock(channel.delete, "delete")
        with patch.object(tickets, "TRANSCRIPT_CHANNEL_ID", 900):
            await tickets.TicketView().close.callback(self.click(staff, g, channel))
        self.assertEqual([call[0] for call in order.mock_calls], ["send", "delete"])
        sent = transcripts.send.call_args
        self.assertIn("<@1>", sent.args[0])
        self.assertIn("2 messages", sent.args[0])
        self.assertEqual(sent.kwargs["file"].filename, "ticket-newbie.txt")
        text = sent.kwargs["file"].fp.read().decode("utf-8")
        self.assertIn("[2026-06-01 00:00:00 UTC] newbie (1): I can't verify", text)
        self.assertIn("[attachment: stats.png]", text)
        self.assertLess(text.index("I can't verify"), text.index("Sorted, you're in"))
        self.assertIn("Closed by Mod (3)", text)

    async def test_ticket_stays_open_when_the_transcript_cannot_be_saved(self):
        staff = member(3, [STAFF])
        g = guild([staff])
        transcripts = SimpleNamespace(id=900, send=AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "missing permissions")))
        for found in (transcripts, None):  # send refused, channel missing
            g.get_channel.side_effect = lambda id: found
            channel = self.ticket_channel(g)
            interaction = self.click(staff, g, channel)
            with patch.object(tickets, "TRANSCRIPT_CHANNEL_ID", 900):
                await tickets.TicketView().close.callback(interaction)
            channel.delete.assert_not_awaited()
            self.assertIn("left open", interaction.followup.send.call_args.args[0])

    async def test_close_ignores_non_ticket_channels(self):
        channel = SimpleNamespace(topic="general chat", name="general", delete=AsyncMock())
        admin = member(4)
        await tickets.TicketView().close.callback(self.click(admin, guild([admin]), channel, manage_channels=True))
        channel.delete.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
