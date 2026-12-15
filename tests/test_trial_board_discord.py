"""Discord adapter regression tests, with a mocked backend."""
from datetime import datetime, timezone
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from trial_board_bot.bot import Config, build_bot, private_channel
from trial_board_bot.client import BackendUnavailable, RuleError

REMOTE = dict(guild_id=1, queue_channel_id=100, staff_channel_id=200, staff_role_ids=[300],
              volunteer_role_ids=[400], quiet_days=3)
# What the backend hands over at the start of every poll.
BOOT = {'config': REMOTE, 'paused': False, 'channels': []}


def trial(**changes):
    base = dict(id=3, status='open', applicant=1, channel=151, created=1, deadline=2_000_000_000, revision=4,
                card=None, outcome=None, last_activity=None, nudged=None, volunteers=[10], vouches=[])
    base.update(changes)
    return base


def job(kind, **data):
    return dict(id=9, trial=3, kind=kind, data=json.dumps(data), claim_token='token')


class History:
    """channel.history(): an async iterator over messages, newest first."""

    def __init__(self, messages):
        self.messages = messages

    def __call__(self, limit=None):
        async def walk():
            for message in self.messages:
                yield message
        return walk()


class DiscordAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg = Config(1, 100, 200, [300], [400])
        self.client = SimpleNamespace(call=AsyncMock())
        self.bot, self.runtime = build_bot(self.cfg, self.client)
        self.sent = SimpleNamespace(id=555)
        self.queue = SimpleNamespace(id=100, send=AsyncMock(return_value=self.sent), fetch_message=AsyncMock())
        self.staff = SimpleNamespace(id=200, send=AsyncMock(return_value=self.sent))
        self.dm = SimpleNamespace(send=AsyncMock(return_value=self.sent))
        self.guild = SimpleNamespace(get_member=lambda ident: SimpleNamespace(id=ident, send=self.dm.send))
        self.queue.guild = self.guild
        self.channel = SimpleNamespace(id=151, guild=self.guild, send=AsyncMock(return_value=self.sent),
                                       set_permissions=AsyncMock(), history=History([]))
        self.runtime.validate_channels = AsyncMock(return_value=(self.queue, self.staff))
        self.runtime.trial_channel = AsyncMock(return_value=self.channel)

    async def asyncTearDown(self):
        if self.bot.get_cog('TrialBoard'):
            self.bot.remove_cog('TrialBoard')
        await self.bot.close()

    def member(self, ident, roles, bot=False):
        return SimpleNamespace(id=ident, bot=bot, guild=SimpleNamespace(id=1), roles=[SimpleNamespace(id=r) for r in roles])

    async def deliver(self, kind, t=None, feedback=None, **data):
        context = {'job': job(kind, **data), 'trial': t or trial()}
        if feedback:
            context['feedback'] = feedback
        return await self.runtime.deliver(context)

    def said(self, target):
        """(text content, embed description, users pinged) of the one message sent."""
        call = target.send.call_args
        content = call.args[0] if call.args else None
        allowed = call.kwargs.get('allowed_mentions')
        return content, call.kwargs['embed'].description, [u.id for u in allowed.users] if allowed else []

    # ---- commands

    async def test_commands_are_the_light_helper_set(self):
        commands = {c.name: c for c in self.bot.pending_application_commands}
        self.assertEqual({c.name for c in commands['trial'].subcommands},
                         {'join', 'leave', 'vouch', 'list', 'status', 'start', 'close'})
        # Pausing, resuming and failed messages are staff's business on the website.
        self.assertNotIn('board', commands)

    async def test_settings_come_from_the_backend_and_changes_apply_on_the_next_poll(self):
        bot, runtime = build_bot(Config(1), self.client)     # all the bot knows at startup is its server
        self.addAsyncCleanup(bot.close)
        runtime.validate_channels = AsyncMock(return_value=(self.queue, self.staff))
        runtime.roles_synced = True
        self.client.call.side_effect = [BOOT, None, None]
        await runtime.dispatch.coro(runtime)
        self.assertEqual((runtime.cfg.queue_channel_id, runtime.cfg.staff_role_ids, runtime.cfg.volunteer_role_ids),
                         (100, [300], [400]))
        self.assertFalse(runtime.roles_synced)               # the board role was not known before
        runtime.roles_synced = True

        # Staff pick a different channel and board role on the website.
        changed = dict(BOOT, config=dict(REMOTE, queue_channel_id=110, volunteer_role_ids=[401], quiet_days=5))
        self.client.call.side_effect = [changed, None]
        await runtime.dispatch.coro(runtime)
        self.assertEqual((runtime.cfg.queue_channel_id, runtime.cfg.volunteer_role_ids, runtime.quiet_days), (110, [401], 5))
        self.assertFalse(runtime.roles_synced)               # holders of the new role get sent

    async def test_commands_wait_until_settings_have_arrived(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=self.member(10, [400]))
        with self.assertRaisesRegex(RuleError, 'not ready'):
            await self.runtime.guard(interaction)
        self.runtime.ready = True
        await self.runtime.guard(interaction)

    async def run_command(self, name, *args):
        group = next(c for c in self.bot.pending_application_commands if c.name == 'trial')
        command = next(c for c in group.subcommands if c.name == name)
        self.runtime.guard = AsyncMock()
        author = self.member(10, [400])
        ctx = SimpleNamespace(author=author, interaction=SimpleNamespace(id=77), defer=AsyncMock(), respond=AsyncMock())
        await command.callback(ctx, *args)
        return ctx, author

    async def test_join_leave_and_vouch_name_the_trialist_not_a_number(self):
        self.client.call.return_value = {'id': 7, 'channel': 151}
        ctx, author = await self.run_command('join', SimpleNamespace(id=1))
        self.runtime.guard.assert_awaited_once_with(ctx.interaction, False, True)   # board members only
        self.client.call.assert_awaited_once_with('join', author, applicant=1)
        self.assertIn('<#151>', ctx.respond.call_args.args[0])
        self.client.call.reset_mock()
        ctx, author = await self.run_command('leave', SimpleNamespace(id=1))
        self.client.call.assert_awaited_once_with('leave', author, applicant=1)
        self.client.call.reset_mock()
        ctx, author = await self.run_command('vouch', SimpleNamespace(id=1), 'recommend', 'Ran a few raids, good comms.')
        self.client.call.assert_awaited_once_with('vouch', author, applicant=1, recommendation='recommend',
                                                  notes='Ran a few raids, good comms.')

    async def test_status_defaults_to_your_own_trial(self):
        self.client.call.return_value = trial(applicant=10)
        ctx, author = await self.run_command('status', None)
        self.client.call.assert_awaited_once_with('get', author, applicant=10)
        self.assertEqual(ctx.respond.call_args.kwargs['embed'].title, 'Trial #3 · open')

    # ---- what the trialist sees in their channel

    async def test_welcome_goes_to_the_trial_channel(self):
        self.assertEqual(await self.deliver('welcome'), (555, 151))
        content, text, pinged = self.said(self.channel)
        self.assertEqual((content, pinged), (None, []))            # named in the embed, no ping line above it
        self.assertIn('Welcome to your trial, <@1>', text)
        self.assertIn(151, self.runtime.channels)   # now watched for conversation

    async def test_volunteer_is_announced_and_let_into_the_channel(self):
        await self.deliver('assigned', user=10)
        content, text, pinged = self.said(self.channel)
        self.assertEqual(text, '<@10> from the Trial Board will be helping with your trial. Say hello and work out a time that suits you both.')
        self.assertEqual((content, pinged), (None, []))
        granted, = self.channel.set_permissions.call_args.args
        self.assertEqual(granted.id, 10)
        self.assertEqual(self.channel.set_permissions.call_args.kwargs,
                         dict(view_channel=True, send_messages=True, read_message_history=True))

    async def test_leaving_volunteer_loses_channel_access(self):
        await self.deliver('left', t=trial(volunteers=[]), user=10)
        self.runtime.trial_channel.assert_awaited_once()
        self.assertEqual(list(self.runtime.trial_channel.call_args.kwargs['also']), [10])
        self.assertEqual(self.channel.set_permissions.call_args.kwargs, dict(overwrite=None))
        self.assertIn('no longer', self.said(self.channel)[1])

    async def test_trialist_without_a_channel_is_messaged_directly(self):
        self.assertEqual(await self.deliver('assigned', t=trial(channel=None), user=10), (555, None))
        self.runtime.trial_channel.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.assertIn('<@10> from the Trial Board will be helping', self.dm.send.call_args.kwargs['embed'].description)

    # ---- reminders

    async def test_quiet_reminder_names_trialist_and_volunteers(self):
        await self.deliver('nudge', t=trial(volunteers=[10, 11]), event='quiet', dest='trial')
        content, text, pinged = self.said(self.channel)
        self.assertEqual((content, pinged), (None, []))
        self.assertTrue(text.startswith('<@1> <@10> <@11> It has been quiet here'))

    async def test_quiet_reminder_is_dropped_if_people_talked_while_the_bot_was_away(self):
        recent = SimpleNamespace(author=SimpleNamespace(bot=False), created_at=datetime.fromtimestamp(time.time() - 3600, timezone.utc))
        self.channel.history = History([SimpleNamespace(author=SimpleNamespace(bot=True), created_at=datetime.now(timezone.utc)), recent])
        self.runtime.problem = None
        self.client.call.side_effect = [BOOT, {'job': job('nudge', event='quiet', dest='trial'), 'trial': trial()}, {'tracked': True}, None, None]
        await self.runtime.dispatch.coro(self.runtime)
        self.channel.send.assert_not_awaited()
        calls = [(c.args[0], c.kwargs.get('status')) for c in self.client.call.call_args_list]
        self.assertEqual(calls[:4], [('bootstrap', None), ('dispatch', None), ('activity', None), ('ack', 'cancelled')])

    async def test_old_chatter_does_not_stop_a_quiet_reminder(self):
        old = SimpleNamespace(author=SimpleNamespace(bot=False), created_at=datetime.fromtimestamp(time.time() - 4 * 86400, timezone.utc))
        self.channel.history = History([old])
        await self.deliver('nudge', event='quiet', dest='trial')
        self.channel.send.assert_awaited_once()

    async def test_board_reminders_go_to_the_queue(self):
        self.assertEqual(await self.deliver('nudge', t=trial(volunteers=[]), event='unclaimed', dest='queue'), (555, 100))
        content, text, pinged = self.said(self.queue)
        self.assertIn('Nobody has picked up', text)
        self.assertEqual(content, '<@&400>')                       # pings the trial board role
        self.assertEqual([r.id for r in self.queue.send.call_args.kwargs['allowed_mentions'].roles], [400])
        self.channel.send.assert_not_awaited()   # the trialist never sees this

    async def test_no_vouch_reminder_goes_to_the_trial_channel(self):
        self.assertEqual((await self.deliver('nudge', event='week', dest='trial'))[0], 555)
        content, text, pinged = self.said(self.channel)
        self.assertIn('No vouches on this trial yet', text)
        self.assertEqual((content, pinged), (None, []))
        self.assertTrue(text.startswith('<@1> <@10> '))
        self.assertFalse(self.channel.send.call_args.kwargs['allowed_mentions'].roles)
        self.queue.send.assert_not_awaited()

    async def test_closing_reminder_reaches_the_trial_channel(self):
        await self.deliver('nudge', event='closing', dest='trial')
        self.assertIn('This trial ends', self.said(self.channel)[1])

    # ---- staff and the queue

    async def test_vouch_goes_only_to_staff(self):
        feedback = dict(author=10, notes='Private staff-only observation @everyone', recommendation='concern')
        self.assertEqual(await self.deliver('vouch', feedback=feedback, feedback_id=1), (555, 200))
        self.queue.send.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        embed = self.staff.send.call_args.kwargs['embed']
        self.assertNotIn('@everyone', embed.description.replace('@​everyone', ''))
        self.assertEqual(embed.fields[2].value, 'Concern')

    async def test_card_is_posted_once_then_edited(self):
        self.assertEqual(await self.deliver('card'), (555, 100))
        existing = SimpleNamespace(id=900, edit=AsyncMock())
        self.queue.fetch_message.return_value = existing
        self.queue.send.reset_mock()
        self.assertEqual(await self.deliver('card', t=trial(card=900, vouches=[10])), (900, 100))
        self.queue.send.assert_not_awaited()
        self.assertEqual(existing.edit.call_args.kwargs['embed'].fields[4].value, '1')

    # ---- conversation tracking

    async def test_messages_in_trial_channels_are_reported_but_throttled(self):
        self.runtime.channels = {151}
        self.client.call.return_value = {'tracked': True}
        message = SimpleNamespace(author=SimpleNamespace(bot=False), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=151))
        await self.runtime.on_message(message)
        await self.runtime.on_message(message)
        self.client.call.assert_awaited_once_with('activity', channel=151)
        self.client.call.reset_mock()
        await self.runtime.on_message(SimpleNamespace(author=SimpleNamespace(bot=True), guild=message.guild, channel=message.channel))
        await self.runtime.on_message(SimpleNamespace(author=message.author, guild=message.guild, channel=SimpleNamespace(id=999)))
        self.client.call.assert_not_awaited()

    async def test_closed_trial_channel_stops_being_watched(self):
        self.runtime.channels = {151}
        self.client.call.return_value = {'tracked': False}
        await self.runtime.on_message(SimpleNamespace(author=SimpleNamespace(bot=False), guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=151)))
        self.assertEqual(self.runtime.channels, set())

    # ---- role sync

    async def test_role_change_signals_backend_only_for_the_board_role(self):
        await self.runtime.on_member_update(self.member(10, []), self.member(10, [400]))
        self.client.call.assert_awaited_once_with('role', user=10, present=True)
        self.client.call.reset_mock()
        await self.runtime.on_member_update(self.member(10, [400, 5]), self.member(10, [5]))
        self.client.call.assert_awaited_once_with('role', user=10, present=False)
        self.client.call.reset_mock()
        await self.runtime.on_member_update(self.member(10, [400]), self.member(10, [400, 5]))   # unrelated role
        await self.runtime.on_member_update(self.member(11, [], bot=True), self.member(11, [400], bot=True))
        other = self.member(12, [400])
        other.guild = SimpleNamespace(id=2)
        await self.runtime.on_member_update(self.member(12, []), other)
        self.client.call.assert_not_awaited()

    async def test_leaving_the_server_removes_a_board_member(self):
        await self.runtime.on_member_remove(self.member(10, [400]))
        self.client.call.assert_awaited_once_with('role', user=10, present=False)

    async def test_lost_role_signal_forces_a_full_sync(self):
        self.runtime.roles_synced = True
        self.client.call.side_effect = BackendUnavailable('down')
        await self.runtime.on_member_update(self.member(10, []), self.member(10, [400]))
        self.assertFalse(self.runtime.roles_synced)

    async def test_full_sync_sends_role_holders_and_needs_a_complete_member_list(self):
        human, robot = SimpleNamespace(id=10, bot=False), SimpleNamespace(id=11, bot=True)
        guild = SimpleNamespace(chunked=False, get_role=lambda ident: SimpleNamespace(members=[human, robot]))
        self.runtime.bot = SimpleNamespace(get_guild=lambda ident: guild, intents=SimpleNamespace(members=True))
        await self.runtime.sync_roles()
        self.client.call.assert_not_awaited()
        guild.chunked = True
        await self.runtime.sync_roles()
        self.client.call.assert_awaited_once_with('roles', users=[10])
        self.assertTrue(self.runtime.roles_synced)
        self.runtime.bot = self.bot

    # ---- startup and delivery safety

    async def test_startup_takes_config_and_watched_channels_from_backend(self):
        self.client.call.return_value = {'config': REMOTE, 'paused': False, 'channels': [151, 152]}
        await self.runtime.restore()
        self.assertTrue(self.runtime.ready)
        self.assertEqual(self.runtime.channels, {151, 152})

    async def test_configuration_mismatch_stops_transport(self):
        self.client.call.return_value = {'config': dict(REMOTE, guild_id=999), 'channels': []}
        with self.assertRaises(RuleError):
            await self.runtime.restore()
        self.assertFalse(self.runtime.ready)

    async def test_channel_problem_holds_deliveries_and_clears_itself_once_fixed(self):
        self.runtime.validate_channels = AsyncMock(side_effect=RuleError('Trial staff channel: visible to @everyone.'))
        self.client.call.side_effect = [BOOT, None, BOOT]
        await self.runtime.dispatch.coro(self.runtime)
        await self.runtime.dispatch.coro(self.runtime)
        # Said once, nothing dispatched, and no pause for staff to undo.
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['bootstrap', 'problem', 'bootstrap'])
        self.assertEqual(self.client.call.call_args_list[1].kwargs, {'message': 'Trial staff channel: visible to @everyone.'})

        self.client.call.reset_mock()
        self.runtime.validate_channels = AsyncMock(return_value=(self.queue, self.staff))
        self.client.call.side_effect = [BOOT, None, None]
        await self.runtime.dispatch.coro(self.runtime)
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['bootstrap', 'problem', 'dispatch'])
        self.assertEqual(self.client.call.call_args_list[1].kwargs, {'message': None})
        self.assertTrue(self.runtime.ready)

    async def test_backend_set_up_for_another_server_is_reported_not_paused(self):
        self.client.call.side_effect = [{'config': dict(REMOTE, guild_id=999), 'channels': []}, None]
        await self.runtime.dispatch.coro(self.runtime)
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['bootstrap', 'problem'])
        self.assertFalse(self.runtime.ready)

    async def test_backend_outage_is_not_reported_as_a_channel_problem(self):
        self.client.call.side_effect = BackendUnavailable('down')
        await self.runtime.dispatch.coro(self.runtime)
        self.assertEqual([c.args[0] for c in self.client.call.call_args_list], ['bootstrap'])
        self.assertIs(self.runtime.problem, False)

    async def test_lost_ack_never_resends_or_overwrites_sent_with_uncertain(self):
        self.runtime.problem = None
        self.runtime.deliver = AsyncMock(return_value=(555, 100))
        self.client.call.side_effect = [BOOT, {'job': job('card'), 'trial': trial()}, BackendUnavailable('lost ack')]
        await self.runtime.dispatch.coro(self.runtime)
        self.runtime.deliver.assert_awaited_once()
        self.assertEqual([c.kwargs['status'] for c in self.client.call.call_args_list if c.args[0] == 'ack'], ['sent'])

    async def test_private_channel_validation_fails_closed(self):
        channel = MagicMock(spec=discord.TextChannel)
        channel.permissions_for.return_value = SimpleNamespace(view_channel=True)
        with self.assertRaises(RuleError):
            private_channel(channel, {300})
