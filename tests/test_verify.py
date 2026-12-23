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


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_decline_kicks_only_the_original_unverified_newcomer(self):
        m = member(1, [UNVERIFIED], joined_hours_ago=2)
        g = guild([m])
        g.fetch_member = AsyncMock(return_value=m)
        g.get_channel.return_value = vouch_channel(1, 2)
        self.assertEqual(await verify.verify_member(g, 1, None, "decline", 2, 21), "kicked")
        m.kick.assert_awaited_once()
        m.add_roles.assert_not_called()
        m.send.assert_not_called()
        m.kick.reset_mock()
        self.assertEqual(await verify.verify_member(g, 1, None, "decline", 3, 21), "misconfigured")
        for roles in ([EVERYONE, GUEST], [EVERYONE, UNVERIFIED, APPLICANT]):
            m.roles = roles
            self.assertEqual(await verify.verify_member(g, 1, None, "decline", 2, 21), "ineligible")
        m.roles = [EVERYONE, UNVERIFIED]
        m.joined_at = NOW
        self.assertEqual(await verify.verify_member(g, 1, None, "decline", 2, 21), "ineligible")
        m.kick.assert_not_called()

    async def test_status_reads_current_gate_without_changing_roles(self):
        m = member(1, [GUEST])
        g = guild([m])
        g.fetch_member = AsyncMock(return_value=m)
        self.assertEqual(await verify.verify_member(g, 1, None, "status"), "verified")
        m.roles = [EVERYONE, UNVERIFIED]
        self.assertEqual(await verify.verify_member(g, 1, None, "status"),
                         {"status": "unverified", "join": "unknown"})
        m.add_roles.assert_not_called()
        m.remove_roles.assert_not_called()
        m.edit.assert_not_called()

    async def test_join_gets_unverified_even_if_invites_fail(self):
        m = member(30)
        g = guild([m])
        g.id = verify.GUILD_ID
        g.features = ["VANITY_URL"]
        g.invites = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "missing permissions"))
        await verify.Verify(MagicMock()).on_member_join(m)
        m.add_roles.assert_awaited_once_with(UNVERIFIED, reason="New member")
        self.assertEqual(verify.join_sources[30], "unknown")

    async def test_join_source_from_invite_use_counts(self):
        def invites(g, counts, vanity):
            g.invites = AsyncMock(return_value=[SimpleNamespace(code=c, uses=n) for c, n in counts.items()])
            g.vanity_invite = AsyncMock(return_value=SimpleNamespace(uses=vanity))

        # The fake guild accepts any attribute, so check the real py-cord Guild has what we use.
        for name in ("features", "invites", "vanity_invite"):
            self.assertTrue(hasattr(discord.Guild, name), name)
        g = guild()
        g.features = []
        g.invites = AsyncMock(return_value=[])
        await verify.snapshot_invites(g)  # no vanity link: never asks for it
        g.vanity_invite.assert_not_called()
        g.features = ["VANITY_URL"]
        g.invites = AsyncMock(side_effect=AttributeError("boom"))
        await verify.snapshot_invites(g)  # unexpected errors don't escape
        invites(g, {"abc": 3}, 10)
        await verify.snapshot_invites(g)
        steps = [({"abc": 3}, 11, "vanity"),                 # vanity link used
                 ({"abc": 4}, 11, "invite"),                 # a member's invite used
                 ({"abc": 4, "new": 1}, 11, "invite"),       # invite made since the last join
                 ({"abc": 5}, 12, "unknown"),                # two people joined at once
                 ({"abc": 5}, 12, "unknown")]                # invite deleted on its last use
        for i, (counts, vanity, expected) in enumerate(steps, start=10):
            invites(g, counts, vanity)
            await verify.record_join(SimpleNamespace(id=i, guild=g))
            self.assertEqual(verify.join_sources[i], expected)
        g.invites = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "missing permissions"))
        await verify.record_join(SimpleNamespace(id=20, guild=g))
        invites(g, {"abc": 5}, 13)
        await verify.record_join(SimpleNamespace(id=21, guild=g))  # no baseline after the failure
        self.assertEqual((verify.join_sources[20], verify.join_sources[21]), ("unknown", "unknown"))
        m = member(10, [UNVERIFIED])
        g.fetch_member = AsyncMock(return_value=m)
        self.assertEqual((await verify.verify_member(g, 10, None, "status"))["join"], "vanity")

    def test_search_inviters(self):
        newcomer = member(1, [UNVERIFIED])
        others = [member(i, [GUEST]) for i in range(2, 13)]
        g = guild([newcomer, member(13, bot=True), member(14, [UNVERIFIED]), *others])
        for m in g.members:
            m.name, m.display_name = f"alice{m.id}", "Raid friend"
        others[-1].name = "alice"
        found = verify.search_inviters(g, 1, "@Alice")
        self.assertEqual(len(found), 8)
        self.assertEqual(found[0], {"id": "12", "name": "alice", "display": "Raid friend"})
        self.assertFalse({"1", "13", "14"} & {m["id"] for m in found})
        self.assertTrue(verify.search_inviters(g, 1, "FRIEND"))
        self.assertEqual(verify.search_inviters(g, 1, "a"), [])
        self.assertEqual(verify.search_inviters(g, 2, "alice"), [])

    async def test_referral_pings_only_friend_and_waits_for_guest_admission(self):
        newcomer, friend = member(1, [UNVERIFIED]), member(2, [GUEST])
        g = guild([newcomer, friend])
        g.fetch_member = AsyncMock(side_effect=g.get_member)
        channel = AsyncMock()
        channel.id = 42
        channel.created_at = NOW
        g.create_text_channel = AsyncMock(return_value=channel)
        result = await verify.verify_member(g, 1, None, "request", 2)
        self.assertEqual(result["channel"], "42")
        self.assertEqual(result["status"], "waiting")
        newcomer.add_roles.assert_not_called()
        newcomer.remove_roles.assert_not_called()
        friend.send.assert_not_called()
        self.assertIn("<@2>", channel.send.call_args.args[0])
        self.assertEqual(channel.send.call_args.kwargs["allowed_mentions"].users, [friend])
        self.assertTrue(channel.send.call_args.kwargs["view"].is_persistent())
        self.assertNotIn("RSN", channel.send.call_args.args[0])
        self.assertEqual(await verify.verify_member(g, 1, None, "guest"), "verified")
        newcomer.edit.assert_not_called()
        newcomer.add_roles.assert_awaited_once_with(GUEST, reason="Website verification")

    async def test_only_named_referrer_can_answer_even_if_staff(self):
        channel = vouch_channel(1, 2)
        g = guild()
        g.id = verify.GUILD_ID
        click = SimpleNamespace(channel=channel, user=member(3, [STAFF]), guild=g, response=AsyncMock())
        await verify.VouchView().resolve(click, True)
        click.response.send_message.assert_awaited_once()
        click.response.defer.assert_not_awaited()
        channel.delete.assert_not_awaited()

    async def test_website_verification(self):
        m = member(123, [UNVERIFIED])
        g = guild([m])
        g.fetch_member = AsyncMock(return_value=m)
        channel = AsyncMock()
        g.get_channel.return_value = channel
        with patch.object(verify, "WELCOME_CHANNEL_ID", 1):
            self.assertEqual(await verify.verify_member(g, 123, "Zezima"), "verified")
        m.add_roles.assert_awaited_once_with(APPLICANT, reason="Website verification")
        m.remove_roles.assert_awaited_once_with(UNVERIFIED, reason="Website verification")
        m.edit.assert_awaited_once_with(nick="Zezima", reason="Verified RSN")
        m.send.assert_not_called()
        message = channel.send.call_args
        self.assertIn("<@123>", message.args[0])
        self.assertEqual(message.kwargs["allowed_mentions"].users, [m])
        self.assertEqual(message.kwargs["allowed_mentions"].to_dict()["parse"], [])
        m.roles = [EVERYONE, APPLICANT]
        self.assertEqual(await verify.verify_member(g, 123, "Other"), "ineligible")
        channel.send.assert_awaited_once()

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

    @patch.dict(os.environ, VERIFY_URL="https://example.org/verify")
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

    @patch.dict(os.environ, VERIFY_URL="https://example.org/verify")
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
