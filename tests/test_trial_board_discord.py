"""Discord adapter regression tests, with a mocked backend."""
from datetime import datetime, timezone
import json
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from trial_board_bot.bot import Config, Skip, build_bot, private_channel
from trial_board_bot.client import BackendUnavailable, RuleError
from trial_board_bot.transcript import render_html

REMOTE = dict(guild_id=1, queue_channel_id=100, staff_channel_id=200, staff_role_ids=[300],
              volunteer_role_ids=[400], quiet_days=3)
# What the backend hands over at the start of every poll.
BOOT = {'config': REMOTE, 'paused': False, 'channels': []}


def trial(**changes):
    base = dict(id=3, status='open', applicant=1, channel=151, created=1, deadline=2_000_000_000, revision=4,
                card=None, outcome=None, last_activity=None, nudged=None, volunteers=[10], vouches=[],
                reason=None, closed_at=None, membership=None, archive_at=None)
    base.update(changes)
    return base


def job(kind, **data):
    return dict(id=9, trial=3, kind=kind, data=json.dumps(data), claim_token='token')


class History:
    """channel.history(): an async iterator over messages, in the order given."""

    def __init__(self, messages):
        self.messages = messages

    def __call__(self, limit=None, oldest_first=False):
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
                                       set_permissions=AsyncMock(), history=History([]),
                                       permissions_for=lambda who: discord.Permissions.all())
        self.guild.me = SimpleNamespace(id=2)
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
                         {'join', 'leave', 'vouch', 'list', 'status', 'start', 'extend', 'close', 'undo'})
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
        allowed = self.channel.set_permissions.call_args.kwargs['overwrite']
        self.assertTrue(allowed.view_channel and allowed.send_messages and allowed.read_message_history
                        and allowed.send_messages_in_threads)

    # ---- the whole board reads every trial channel; only those on the trial write

    def real_channel(self, overwrites, permissions=None):
        """A trial channel holding real overwrites, with board role 400 and an unrelated role 500."""
        def role(ident):
            made = MagicMock(spec=discord.Role)
            made.id = ident
            return made
        self.roles = {i: role(i) for i in (300, 400, 401, 500)}
        channel = MagicMock(spec=discord.TextChannel)
        channel.id, channel.guild.id = 151, 1
        channel.guild.get_role = self.roles.get
        channel.permissions_for.return_value = permissions or discord.Permissions.all()
        channel.overwrites = {self.roles.get(k, k): v for k, v in overwrites.items()}
        channel.overwrites_for.side_effect = lambda who: channel.overwrites.get(who, discord.PermissionOverwrite())

        async def store(who, overwrite):
            channel.overwrites.pop(who, None)
            if overwrite is not None:
                channel.overwrites[who] = overwrite
        channel.set_permissions = AsyncMock(side_effect=store)
        self.runtime.bot = SimpleNamespace(get_channel=lambda ident: channel if ident == 151 else None)
        self.addCleanup(setattr, self.runtime, 'bot', self.bot)
        self.runtime.board_channels = {151, 100, 999}
        return channel

    async def test_board_can_read_but_not_write_in_every_trial_channel(self):
        staff = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        channel = self.real_channel({300: staff})
        await self.runtime.open_to_board()
        given = channel.overwrites[self.roles[400]]
        self.assertTrue(given.view_channel and given.read_message_history)
        for name in ('send_messages', 'send_messages_in_threads', 'create_public_threads', 'create_private_threads'):
            self.assertIs(getattr(given, name), False, name)
        self.assertEqual(channel.overwrites[self.roles[300]], staff)
        channel.set_permissions.reset_mock()
        await self.runtime.open_to_board()                       # already right: no Discord calls
        channel.set_permissions.assert_not_awaited()

    async def test_changed_board_role_swaps_access_and_leaves_other_roles_alone(self):
        other = discord.PermissionOverwrite(view_channel=True, send_messages=False)
        channel = self.real_channel({500: other})
        await self.runtime.open_to_board()
        self.cfg.volunteer_role_ids = [401]
        await self.runtime.open_to_board()
        self.assertEqual(set(channel.overwrites), {self.roles[401], self.roles[500]})

    async def test_member_already_on_a_trial_keeps_writing_in_threads(self):
        on_it, trialist = MagicMock(spec=discord.Member), MagicMock(spec=discord.Member)
        on_it.roles, trialist.roles = [SimpleNamespace(id=400)], []
        before = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        channel = self.real_channel({on_it: before, trialist: before})
        await self.runtime.open_to_board()
        self.assertTrue(channel.overwrites[on_it].send_messages_in_threads)
        self.assertEqual(channel.overwrites[trialist], before)

    async def test_bot_only_sets_permissions_it_has_and_a_refusal_stops_nothing(self):
        limited = discord.Permissions(view_channel=True, send_messages=True, read_message_history=True)
        channel = self.real_channel({}, limited)
        await self.runtime.open_to_board()
        self.assertIsNone(channel.overwrites[self.roles[400]].send_messages_in_threads)
        channel.overwrites.clear()
        channel.set_permissions = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), 'no'))
        await self.runtime.open_to_board()                       # logged, not raised

    async def test_trialist_is_never_shown_vouches(self):
        for author, shown in ((1, False), (10, True)):
            self.client.call.return_value = trial(applicant=1, vouches=[10, 11])
            group = next(c for c in self.bot.pending_application_commands if c.name == 'trial')
            command = next(c for c in group.subcommands if c.name == 'status')
            self.runtime.guard = AsyncMock()
            ctx = SimpleNamespace(author=self.member(author, []), interaction=None, defer=AsyncMock(), respond=AsyncMock())
            await command.callback(ctx, None)
            names = [f.name for f in ctx.respond.call_args.kwargs['embed'].fields]
            self.assertEqual('Vouches' in names, shown)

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

    async def test_no_vouch_reminder_goes_to_the_board_and_never_the_trialist(self):
        await self.deliver('nudge', event='week', dest='queue')
        content, text, pinged = self.said(self.queue)
        self.assertIn('no vouches yet', text)
        self.assertEqual(pinged, [10])
        with self.assertRaises(Skip):                            # one queued by an older backend
            await self.deliver('nudge', event='week', dest='trial')
        self.channel.send.assert_not_awaited()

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
        self.assertTrue(embed.title.startswith('Private vouch'))
        await self.deliver('vouch', feedback=feedback, feedback_id=1, edited=True)
        self.assertTrue(self.staff.send.call_args.kwargs['embed'].title.startswith('Updated vouch'))

    async def test_card_is_posted_once_then_edited(self):
        self.assertEqual(await self.deliver('card'), (555, 100))
        existing = SimpleNamespace(id=900, edit=AsyncMock())
        self.queue.fetch_message.return_value = existing
        self.queue.send.reset_mock()
        self.assertEqual(await self.deliver('card', t=trial(card=900, vouches=[10])), (900, 100))
        self.queue.send.assert_not_awaited()
        self.assertEqual(existing.edit.call_args.kwargs['embed'].fields[4].value, '1')

    # ---- the verdict

    def closed(self, outcome, **changes):
        return trial(status='closed', outcome=outcome, closed_at=1_800_000_000, **changes)

    async def test_failed_trial_tells_the_trialist_why_and_when_the_channel_closes(self):
        t = self.closed('declined', reason='Never turned up.\n@everyone **rude**', archive_at=1_800_086_400)
        self.assertEqual(await self.deliver('verdict', t=t), (555, 151))
        content, text, pinged = self.said(self.channel)
        self.assertEqual((content, pinged), ('<@1>', [1]))            # a verdict is worth a real ping
        self.assertIn('your trial was not successful, for this reason:', text)
        self.assertIn('> Never turned up.', text)
        self.assertNotIn('@everyone', text.replace('@\u200beveryone', ''))   # staff's words cannot ping or format
        self.assertIn('\\*\\*rude', text)
        self.assertIn('This channel stays open for any closing words.', text)
        self.assertIn('**This application will be deleted <t:1800086400:R> (<t:1800086400:f>).**', text)

    async def test_approved_trial_welcomes_them_and_says_when_they_become_a_quester(self):
        await self.deliver('verdict', t=self.closed('accepted', membership='promote'))
        content, text, pinged = self.said(self.channel)
        self.assertEqual(pinged, [1])
        self.assertIn('Your trial has been approved. Welcome to Stability, <@1>!', text)
        self.assertIn('You will become a Quester when your trial period ends, <t:2000000000:F>', text)
        await self.deliver('verdict', t=self.closed('accepted', deadline=5))     # approved after the trial period
        self.assertIn('You will become a Quester shortly', self.said(self.channel)[1])

    async def test_verdict_without_a_channel_goes_by_direct_message(self):
        t = self.closed('declined', channel=None, reason='Never turned up.')
        self.assertEqual(await self.deliver('verdict', t=t), (555, None))
        text = self.dm.send.call_args.kwargs['embed'].description
        self.assertIn('Your trial has ended.', text)
        self.assertNotIn('deleted', text)                               # no channel, nothing to delete
        self.assertNotIn('This channel', text)

    async def test_promotion_is_announced_and_staff_are_pinged_for_the_in_game_rank(self):
        t = self.closed('accepted', archive_at=1_900_000_000)
        await self.deliver('promoted', t=t)
        content, text, pinged = self.said(self.channel)
        self.assertEqual(pinged, [1])
        self.assertIn('you are now a Quester', text)
        self.assertIn('1171169057685393500', text)
        self.assertIn('https://stabilityosrs.com', text)
        self.assertIn('**This application will be deleted <t:1900000000:R> (<t:1900000000:f>).**', text)

        self.assertEqual(await self.deliver('staff', t=t, event='promoted'), (555, 200))
        content, text, pinged = self.said(self.staff)
        self.assertEqual(content, '<@&300>')                          # pings the staff role
        self.assertEqual([r.id for r in self.staff.send.call_args.kwargs['allowed_mentions'].roles], [300])
        self.assertIn('still need the Quester rank in game', text)

    async def test_staff_are_told_what_each_verdict_did(self):
        await self.deliver('staff', t=self.closed('declined', reason='Never turned up.'), event='closed')
        content, text, pinged = self.said(self.staff)
        self.assertIsNone(content)
        self.assertIn('remove them from the clan in game', text)
        self.assertIn('> Never turned up.', text)
        await self.deliver('staff', t=self.closed('accepted'), event='closed')
        self.assertIn('becomes a Quester when the trial period ends', self.said(self.staff)[1])
        await self.deliver('staff', t=self.closed('accepted'), event='not_promoted')
        self.assertIn('no longer a Trialist', self.said(self.staff)[1])
        await self.deliver('staff', t=self.closed('withdrawn'), event='closed')
        self.assertIn('Nothing else was changed', self.said(self.staff)[1])

    def message(self, author, text, bot=False, **extra):
        who = SimpleNamespace(id=author, display_name=f'Player {author}', bot=bot,
                              display_avatar=SimpleNamespace(url=f'https://cdn.example/{author}.png'))
        return SimpleNamespace(author=who, clean_content=text, embeds=extra.get('embeds', []),
                               attachments=extra.get('attachments', []),
                               created_at=datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc))

    def archiving(self, messages=()):
        """A trial channel ready to close, and the transcripts channel (777)."""
        order = []
        self.channel.name = 'zezima-application'
        self.channel.history = History(list(messages))
        self.channel.delete = AsyncMock(side_effect=lambda **kwargs: order.append('deleted'))
        saved = SimpleNamespace(id=777, send=AsyncMock(side_effect=lambda *a, **k: order.append('saved') or self.sent))
        self.runtime.bot = SimpleNamespace(get_guild=lambda ident: SimpleNamespace(
            get_channel=lambda ident: saved if ident == 777 else None))
        self.addCleanup(setattr, self.runtime, 'bot', self.bot)
        self.runtime.closing_channel = AsyncMock(return_value=self.channel)
        return saved, order

    async def test_closed_channel_is_saved_as_a_transcript_then_deleted(self):
        saved, order = self.archiving([
            self.message(1, 'Can someone raid tonight? <script>alert(1)</script>'),
            self.message(10, 'Sure', attachments=[SimpleNamespace(filename='loot.png', url='https://cdn.example/loot.png')]),
            self.message(99, '', bot=True, embeds=[discord.Embed(title='Verdict', description='Your trial was not successful')])])
        self.runtime.channels = {151}
        t = self.closed('declined', reason='Never turned up.')
        with patch.dict(os.environ, {'TICKET_TRANSCRIPT_CHANNEL_ID': '777'}):
            self.assertEqual(await self.deliver('archive', t=t), (555, 777))
        self.assertEqual(order, ['saved', 'deleted'])                  # never deleted before it is saved
        self.assertEqual(list(self.runtime.closing_channel.call_args.args[1]), [100, 200, 777])
        sent = saved.send.call_args.kwargs
        self.assertEqual(sent['file'].filename, 'zezima-application.html')
        self.assertFalse(getattr(sent['embed'].footer, 'text', None))
        self.assertIn('3 messages', sent['embed'].description)
        page = sent['file'].fp.read().decode('utf-8')
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertNotIn('<script>', page)
        for expected in ('Player 1', 'Player 10', 'loot.png', 'Your trial was not successful', 'Never turned up.', 'Failed'):
            self.assertIn(expected, page)
        self.assertEqual(self.runtime.channels, set())
        self.channel.send.assert_not_awaited()

    async def test_channel_is_kept_when_there_is_nowhere_to_save_it(self):
        saved, order = self.archiving()
        with patch.dict(os.environ, {'TICKET_TRANSCRIPT_CHANNEL_ID': '', 'VERIFY_LOG_CHANNEL_ID': ''}):
            with self.assertRaises(RuleError):
                await self.deliver('archive', t=self.closed('declined'))
        with patch.dict(os.environ, {'TICKET_TRANSCRIPT_CHANNEL_ID': '777'}):
            saved.send.side_effect = discord.Forbidden(MagicMock(status=403), 'no')
            with self.assertRaises(discord.Forbidden):
                await self.deliver('archive', t=self.closed('declined'))
        self.channel.delete.assert_not_awaited()

    async def test_only_a_real_trial_channel_can_be_closed(self):
        gone = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), 'gone'))
        self.runtime.bot = SimpleNamespace(get_channel=lambda ident: None, fetch_channel=gone)
        self.addCleanup(setattr, self.runtime, 'bot', self.bot)
        with self.assertRaises(Skip):                                   # deleted by hand already: nothing to do
            await self.runtime.closing_channel(trial(), (100, 200, 777))
        channel = MagicMock(spec=discord.TextChannel)
        channel.id, channel.guild.id = 100, 1
        self.runtime.bot = SimpleNamespace(get_channel=lambda ident: channel)
        with self.assertRaisesRegex(RuleError, 'may close'):            # never the board's own channels
            await self.runtime.closing_channel(trial(channel=100), (100, 200, 777))
        channel.id = 151
        channel.permissions_for.return_value = SimpleNamespace(manage_channels=False)
        with self.assertRaisesRegex(RuleError, 'Manage Channels'):
            await self.runtime.closing_channel(trial(), (100, 200, 777))
        channel.permissions_for.return_value = SimpleNamespace(manage_channels=True)
        self.assertIs(await self.runtime.closing_channel(trial(), (100, 200, 777)), channel)

    async def test_close_command_passes_the_reason_and_says_what_happens_next(self):
        self.client.call.return_value = self.closed('declined', archive_at=1_800_086_400)
        ctx, author = await self.run_command('close', SimpleNamespace(id=1), 'declined', 'Never turned up.')
        self.runtime.guard.assert_awaited_once_with(ctx.interaction, True, False)   # staff only
        self.client.call.assert_awaited_once_with('close', author, applicant=1, outcome='declined', reason='Never turned up.')
        self.assertIn('deleted <t:1800086400:R> (<t:1800086400:f>)', ctx.respond.call_args.args[0])

    async def test_extend_command_is_staff_only_and_says_the_new_end(self):
        self.client.call.return_value = trial()
        ctx, author = await self.run_command('extend', SimpleNamespace(id=1), 7)
        self.runtime.guard.assert_awaited_once_with(ctx.interaction, True, False)
        self.client.call.assert_awaited_once_with('extend', author, applicant=1, days=7)
        self.assertIn('<t:2000000000:F>', ctx.respond.call_args.args[0])

    async def test_trialist_is_told_the_new_end_and_nothing_about_vouches(self):
        self.assertEqual(await self.deliver('extended', t=trial(vouches=[10])), (555, 151))
        content, text, pinged = self.said(self.channel)
        self.assertEqual(pinged, [1])
        self.assertIn('now runs until <t:2000000000:D>', text)
        self.assertNotIn('vouch', text.lower())
        self.assertNotIn('<@10>', text)

    async def test_undo_command_is_staff_only(self):
        self.client.call.return_value = trial()
        ctx, author = await self.run_command('undo', SimpleNamespace(id=1))
        self.runtime.guard.assert_awaited_once_with(ctx.interaction, True, False)
        self.client.call.assert_awaited_once_with('undo', author, applicant=1)
        self.assertIn('Verdict undone', ctx.respond.call_args.args[0])

    async def test_undone_verdict_is_corrected_for_the_trialist_and_staff(self):
        await self.deliver('undone', t=trial())
        content, text, pinged = self.said(self.channel)
        self.assertEqual(pinged, [1])
        self.assertIn('given by mistake', text)
        self.assertIn('runs until <t:2000000000:D>', text)
        await self.deliver('staff', t=trial(), event='undone')
        self.assertIn('undid the verdict', self.said(self.staff)[1])

    def test_empty_transcript_still_renders(self):
        page = render_html('Trial #3', [('Verdict', 'Failed'), ('Reason', None)], [])
        self.assertIn('No messages.', page)
        self.assertNotIn('Reason', page)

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
        self.assertEqual(self.runtime.board_channels, {151, 152})     # an older backend sends no separate list
        self.client.call.return_value['board_channels'] = [151, 152, 153]
        await self.runtime.restore()
        self.assertEqual(self.runtime.board_channels, {151, 152, 153})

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
