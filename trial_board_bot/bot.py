"""Discord adapter for the trial workflow; import does not log in or send messages.

The trialist's side lives entirely in their private Discord channel: the bot
announces Trial Board members there, lets those members into the channel, and
posts a few reminders. Board members and staff use the website or the helper
commands below. The backend owns every rule; this module only translates.

Staff's verdict ends there too: the bot posts it, and a day after it has played
out saves the channel to the transcripts channel and deletes it.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import logging
import os
import time
import uuid

import discord
from discord.ext import commands, tasks

from .client import BackendClient, BackendUnavailable, RuleError
from .transcript import render_html

log = logging.getLogger(__name__)

COLOR = 0xa32935
# Report conversation in a trial channel to the backend at most this often.
ACTIVITY_INTERVAL = 600
RECOMMENDATIONS = {'recommend': 'Vouch', 'more_time': 'Needs more time', 'concern': 'Concern'}
# Saving a long channel and uploading it takes longer than posting a message.
ARCHIVE_TIMEOUT = 200
# Where a new Quester is pointed for further ranks: the requirements channel and the site's rank-up form.
RANK_REQUIREMENTS = 'https://discord.com/channels/519627285503148032/1171169057685393500'
SITE_URL = 'https://stabilityosrs.com'


def transcript_channel_id():
    """Where closed trial channels are saved: the same channel as ticket transcripts."""
    return int(os.getenv('TICKET_TRANSCRIPT_CHANNEL_ID') or os.getenv('VERIFY_LOG_CHANNEL_ID') or 0)


# Discord lets anyone who can read a channel talk in its threads unless told otherwise.
THREADS = ('send_messages_in_threads', 'create_public_threads', 'create_private_threads')


def access(channel, speak):
    """Channel permissions for the Trial Board: everyone reads, those on the trial also write.
    The bot can only set permissions it has itself, so thread ones it lacks are left alone."""
    mine = channel.permissions_for(channel.guild.me)
    return discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=speak,
                                       **{name: speak for name in THREADS if getattr(mine, name)})


class Skip(Exception):
    """A queued message that turned out not to be needed."""


@dataclass
class Config:
    """The server this bot runs in, and the channels and roles staff chose on the website.

    Only the server is known at startup (GUILD_ID). Everything else is handed
    over by the backend on each poll, so a change saved on the website applies
    within a poll and there is no file here to keep in step.
    """
    guild_id: int
    queue_channel_id: int = 0
    staff_channel_id: int = 0
    staff_role_ids: list[int] = field(default_factory=list)
    volunteer_role_ids: list[int] = field(default_factory=list)


def stamp(value, style='f'):
    return f'<t:{value}:{style}>'


def safe(text):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))


def mention(users):
    return ' '.join(f'<@{u}>' for u in users)


def quote(text):
    """Staff's own words, shown as a quote with nothing in them able to ping or format."""
    return '\n'.join(f'> {line}' for line in safe(text or '').splitlines()) or '> (no reason given)'


def deleted_at(t):
    """When the trial channel will be saved and deleted, for a sentence like '... will be deleted <this>.'
    Relative (counts down) with the exact time after it."""
    when = t.get('archive_at')
    return f"{stamp(when,'R')} ({stamp(when)})" if when else 'in about a day'


def deletion_notice(t):
    """The line a trialist sees once their channel is slated for deletion; nothing without a channel."""
    return f"\n\n**This application will be deleted {deleted_at(t)}.**" if t.get('channel') else ''


def private_channel(channel, roles, users=()):
    """Fail closed on accidental access. Administrators always have Discord access."""
    if not isinstance(channel, discord.TextChannel):
        raise RuleError('Use private server text channels, not DMs or threads.')
    if channel.permissions_for(channel.guild.default_role).view_channel:
        raise RuleError('This channel is visible to @everyone. Fix permissions before continuing.')
    for role in channel.guild.roles:
        if role.is_default() or role.permissions.administrator:
            continue
        if channel.permissions_for(role).view_channel and role.id not in roles:
            # The bot's managed role is permitted, but no unrelated bot/app roles.
            me = channel.guild.me
            if not me or not role.is_bot_managed() or getattr(role.tags,'bot_id',None) != me.id:
                raise RuleError('An unapproved role can view this channel. Review channel permissions.')
    for target, overwrite in channel.overwrites.items():
        if isinstance(target, discord.Member) and overwrite.view_channel is True:
            if target.id not in users and target != channel.guild.me and not target.guild_permissions.administrator:
                if not {r.id for r in target.roles} & set(roles):
                    raise RuleError('An unapproved member override can view this channel.')
    me = channel.guild.me
    if me is None:
        raise RuleError('Bot member is unavailable.')
    permissions = channel.permissions_for(me)
    if not all((permissions.view_channel, permissions.send_messages,
                permissions.embed_links, permissions.read_message_history)):
        raise RuleError('Bot needs View Channel, Send Messages, Embed Links and Read Message History.')


async def reply(interaction, text):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class Runtime(commands.Cog, name='TrialBoard'):
    def __init__(self, bot, cfg, client, standalone=False):
        self.bot,self.cfg,self.client = bot,cfg,client
        self.worker = str(uuid.uuid4())
        self.ready = False
        # False until the backend holds the current trial board role holders.
        self.roles_synced = False
        self.standalone = standalone
        self.loaded = True
        self.command_groups = []
        # Trial channels being watched for conversation, and when each was last reported.
        self.channels = set()
        self.reported = {}
        # Trial channels the whole board can read, including closed ones not yet archived.
        self.board_channels = set()
        self.quiet_days = 3
        # The channel/configuration problem last reported to the backend: text,
        # None for "all clear", or False while nothing has been reported yet.
        self.problem = False

    def cog_unload(self):
        self.loaded = False
        if self.dispatch.is_running():
            self.dispatch.cancel()
        for group in self.command_groups:
            self.bot.remove_application_command(group)

    # ---- who is who

    def is_staff(self, member):
        return isinstance(member,discord.Member) and bool({r.id for r in member.roles} & set(self.cfg.staff_role_ids))

    def holds_volunteer_role(self, member):
        return bool({r.id for r in member.roles} & set(self.cfg.volunteer_role_ids))

    async def is_volunteer(self, member):
        if not isinstance(member,discord.Member) or not self.holds_volunteer_role(member):
            return False
        v = await self.client.call('volunteer', member)
        return bool(v and v['approved'])

    async def sync_roles(self):
        """Send the backend everyone who holds the trial board role right now.

        Covers changes made while the bot was offline or a signal was lost.
        Skipped unless the member list is complete, because a partial list
        would remove real board members.
        """
        guild = self.bot.get_guild(self.cfg.guild_id)
        if guild is None or not self.bot.intents.members or not guild.chunked:
            return
        users = sorted({m.id for ident in self.cfg.volunteer_role_ids
                        for m in getattr(guild.get_role(ident), 'members', []) if not m.bot})
        await self.client.call('roles', users=users)
        self.roles_synced = True

    async def signal_role(self, member, present):
        try:
            await self.client.call('role', user=member.id, present=present)
        except RuleError:
            # Lost signal: the dispatcher sends the full list on its next cycle.
            self.roles_synced = False
            log.error('Trial role change was not recorded; a full sync will follow.')

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if after.guild.id != self.cfg.guild_id or after.bot:
            return
        had, has = self.holds_volunteer_role(before), self.holds_volunteer_role(after)
        if had != has:
            await self.signal_role(after, has)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if member.guild.id == self.cfg.guild_id and self.holds_volunteer_role(member):
            await self.signal_role(member, False)

    @commands.Cog.listener()
    async def on_message(self, message):
        """People talking in a trial channel is what keeps the quiet reminder away."""
        if message.author.bot or message.guild is None or message.channel.id not in self.channels:
            return
        now = time.time()
        if now - self.reported.get(message.channel.id, 0) < ACTIVITY_INTERVAL:
            return
        self.reported[message.channel.id] = now
        try:
            result = await self.client.call('activity', channel=message.channel.id)
            if not result['tracked']:
                self.channels.discard(message.channel.id)   # that trial has closed
        except RuleError:
            self.reported.pop(message.channel.id, None)

    # ---- channels

    async def validate_channels(self):
        guild = self.bot.get_guild(self.cfg.guild_id)
        if guild is None:
            raise RuleError('The configured server is unavailable.')
        for ident in self.cfg.staff_role_ids + self.cfg.volunteer_role_ids:
            if guild.get_role(ident) is None:
                raise RuleError('A configured staff or trial board role is missing.')
        queue = guild.get_channel(self.cfg.queue_channel_id)
        staff = guild.get_channel(self.cfg.staff_channel_id)
        # Say which channel, so staff reading this on the website know where to look.
        for label,channel,roles in (('Trial board channel',queue,self.cfg.staff_role_ids+self.cfg.volunteer_role_ids),
                                    ('Trial staff channel',staff,self.cfg.staff_role_ids)):
            try:
                private_channel(channel,set(roles))
            except RuleError as error:
                raise RuleError(f'{label}: {error}') from None
        return queue,staff

    async def report(self, problem):
        """Tell the backend what is stopping deliveries (None: nothing), for staff to see on the website."""
        if problem == self.problem:
            return
        try:
            await self.client.call('problem',message=problem)
            self.problem = problem
        except RuleError:
            pass   # said again on the next cycle

    async def guard(self, interaction, staff=False, volunteer=False):
        if not self.loaded:
            raise RuleError('Trial coordination is unloaded. Ask staff to review its configuration.')
        if not interaction.guild or interaction.guild.id != self.cfg.guild_id:
            raise RuleError('Use this command in the configured server.')
        if not self.ready:
            raise RuleError('The trial board is not ready yet. If this lasts, staff can check its settings on the website.')
        await self.validate_channels()
        if staff and not self.is_staff(interaction.user):
            raise RuleError('This action is for configured staff roles only.')
        if volunteer and not await self.is_volunteer(interaction.user):
            raise RuleError('You need the Trial Board role first.')

    async def trial_channel(self,t,also=()):
        """The trialist's private channel: them, staff, and the Trial Board."""
        channel = self.bot.get_channel(t['channel']) or await self.bot.fetch_channel(t['channel'])
        if not isinstance(channel,discord.TextChannel) or channel.guild.id != self.cfg.guild_id:
            raise RuleError('The trial channel must be a text channel in the configured server.')
        private_channel(channel,set(self.cfg.staff_role_ids+self.cfg.volunteer_role_ids),{t['applicant'],*t.get('volunteers',[]),*also})
        return channel

    async def open_to_board(self):
        """Let every Trial Board role read every trial channel, and only read it.

        Members on a trial write there through their own permission, which
        outranks their role's. Changes nothing where it is already right, so it
        runs on every poll and picks up new trials and changed settings.
        """
        board=set(self.cfg.volunteer_role_ids)
        for ident in self.board_channels-{self.cfg.queue_channel_id,self.cfg.staff_channel_id}:
            channel=self.bot.get_channel(ident)
            if not isinstance(channel,discord.TextChannel) or channel.guild.id != self.cfg.guild_id:
                continue
            try:
                read,write=access(channel,False),access(channel,True)
                for target,current in list(channel.overwrites.items()):
                    if isinstance(target,discord.Role):
                        # A role that used to be the Trial Board's, before the settings changed.
                        if current==read and target.id not in board and target.id not in self.cfg.staff_role_ids:
                            await channel.set_permissions(target,overwrite=None)
                    elif (isinstance(target,discord.Member) and self.holds_volunteer_role(target)
                          and current.send_messages and current != write):
                        # On the trial since before threads were closed to the rest of the board.
                        await channel.set_permissions(target,overwrite=write)
                for role in filter(None,map(channel.guild.get_role,board)):
                    if channel.overwrites_for(role) != read:
                        await channel.set_permissions(role,overwrite=read)
            except discord.HTTPException as error:
                log.error('Could not open trial channel %s to the Trial Board (%s); check Manage Permissions there.',
                          ident,type(error).__name__)

    async def member(self,guild,user):
        return guild.get_member(user) or await guild.fetch_member(user)

    async def quiet_since(self,channel):
        """When a person last wrote in the channel, or None if nobody has."""
        async for message in channel.history(limit=50):
            if not message.author.bot:
                return message.created_at.timestamp()
        return None

    def card(self,t,vouches=True):
        """`vouches=False` for the trialist, who is never told whether anyone has vouched."""
        closed = t['status'] in ('closed','cancelled')
        title = f"Trial #{t['id']} · " + (f"closed · {t['outcome']}" if closed and t['outcome'] else t['status'])
        embed = discord.Embed(title=title,color=COLOR)
        embed.add_field(name='Trialist',value=f"<@{t['applicant']}>")
        embed.add_field(name='Channel',value=f"<#{t['channel']}>" if t['channel'] else 'Direct message')
        embed.add_field(name='Ends',value=stamp(t['deadline'],'R'))
        embed.add_field(name='Trial Board',value=mention(t['volunteers']) or 'Nobody yet',inline=False)
        if vouches:
            embed.add_field(name='Vouches',value=str(len(t['vouches'])))
        return embed

    def staff_text(self,t,event):
        who=f"<@{t['applicant']}>"
        if event=='deadline':
            return 'This trial has reached its end date. Staff review needed; nothing was decided automatically.'
        if event=='promoted':
            return (f"{who} passed their trial and is now a Quester on the website and in Discord. "
                    '**They still need the Quester rank in game.**')
        if event=='undone':
            return f"Staff undid the verdict on this trial. {who}'s trial is open again and ends {stamp(t['deadline'],'R')}."
        if event=='not_promoted':
            return f"The trial for {who} was approved, but they are no longer a Trialist in the clan, so their rank was left alone."
        if t['outcome']=='accepted':
            when=f"when the trial period ends, {stamp(t['deadline'],'R')}" if t['deadline']>time.time() else 'now'
            return f"Staff approved this trial. {who} becomes a Quester {when}; staff are pinged here then to set the in-game rank."
        if t['outcome']=='declined':
            return (f"Staff failed this trial. {who} is out of the clan on the website and in Discord; "
                    '**remove them from the clan in game.** Their channel is saved to transcripts and deleted '
                    f"{deleted_at(t)}.\n\n**Reason given**\n{quote(t.get('reason'))}")
        return f"Staff recorded the outcome: {t['outcome']}. Nothing else was changed."

    async def closing_channel(self,t,keep):
        """The trial channel about to be saved and deleted. `keep`: channels that must never be."""
        try:
            channel=self.bot.get_channel(t['channel']) or await self.bot.fetch_channel(t['channel'])
        except discord.NotFound:
            raise Skip() from None   # already deleted by hand; nothing left to save
        if not isinstance(channel,discord.TextChannel) or channel.guild.id != self.cfg.guild_id or channel.id in keep:
            raise RuleError('The trial channel is not a channel this bot may close.')
        if not channel.permissions_for(channel.guild.me).manage_channels:
            raise RuleError('Bot needs Manage Channels in the trial channel to close it.')
        return channel

    async def archive(self,t,keep):
        """Save the trial channel to the transcripts channel, then delete it."""
        guild=self.bot.get_guild(self.cfg.guild_id)
        target=transcript_channel_id()
        destination=guild.get_channel(target) if guild and target else None
        if destination is None:
            raise RuleError('Set TICKET_TRANSCRIPT_CHANNEL_ID to the channel that keeps transcripts.')
        channel=await self.closing_channel(t,(*keep,destination.id))
        messages=[m async for m in channel.history(limit=None,oldest_first=True)]
        verdict={'accepted':'Approved','declined':'Failed'}.get(t['outcome'],t['outcome'] or 'Closed')
        page=render_html(f"Trial #{t['id']} · #{channel.name}",[
            ('Trialist',next((m.author.display_name for m in messages if m.author.id==t['applicant']),None) or t['applicant']),
            ('Verdict',verdict),('Reason',t.get('reason')),('Messages',len(messages)),
            ('Saved',datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC'))],messages)
        embed=discord.Embed(title=f"Trial #{t['id']} transcript",color=COLOR,
                            description=f"`#{channel.name}` · <@{t['applicant']}> · {len(messages)} messages")
        embed.add_field(name='Verdict',value=verdict)
        if t.get('reason'):
            embed.add_field(name='Reason',value=safe(t['reason'])[:1024],inline=False)
        # Saved first: if the upload fails the channel is left alone.
        msg=await destination.send(embed=embed,file=discord.File(io.BytesIO(page.encode('utf-8')),filename=f'{channel.name}.html'),
                                   allowed_mentions=discord.AllowedMentions.none())
        await channel.delete(reason=f"Trial {t['id']} closed; transcript saved")
        self.channels.discard(channel.id)
        return msg.id,destination.id

    # ---- startup and delivery loop

    async def restore(self):
        """Take the settings staff saved on the website, and the trial channels to watch."""
        data = await self.client.call('bootstrap')
        remote = data['config']
        if remote['guild_id'] != self.cfg.guild_id:
            self.ready=False
            raise RuleError('The backend is set up for a different Discord server than this bot.')
        if set(remote['volunteer_role_ids']) != set(self.cfg.volunteer_role_ids):
            # A different role now makes someone a board member: send its holders.
            self.roles_synced = False
        self.cfg.queue_channel_id,self.cfg.staff_channel_id = remote['queue_channel_id'],remote['staff_channel_id']
        self.cfg.staff_role_ids,self.cfg.volunteer_role_ids = list(remote['staff_role_ids']),list(remote['volunteer_role_ids'])
        self.quiet_days = remote.get('quiet_days',3)
        self.channels = set(data.get('channels',[]))
        self.board_channels = set(data.get('board_channels',self.channels))
        self.ready=True

    @commands.Cog.listener()
    async def on_ready(self):
        # The loop validates and connects on its first pass and keeps retrying,
        # so a restart needs nothing from staff. No host event is replaced.
        if not self.dispatch.is_running():
            self.dispatch.start()

    @tasks.loop(seconds=30)
    async def dispatch(self):
        try:
            try:
                # Every pass, so settings saved on the website apply within one poll.
                await self.restore()
                await self.validate_channels()
            except BackendUnavailable:
                raise
            except RuleError as error:
                # Hold every message while a board channel or the settings are
                # wrong. Staff see why on the website; sending picks up by itself
                # on the first pass after it is fixed.
                if error.args[0] != self.problem:
                    log.error('Trial deliveries are on hold: channel or configuration check failed.')
                await self.report(error.args[0])
                return
            await self.report(None)
            await self.open_to_board()
            if not self.roles_synced:
                await self.sync_roles()
            for _ in range(12):
                context=await self.client.call('dispatch',worker=self.worker)
                if context is None:
                    break
                job=context['job']
                ack=dict(worker=self.worker,delivery=job['id'],claim_token=job['claim_token'])
                try:
                    message,channel=await asyncio.wait_for(
                        self.deliver(context),timeout=ARCHIVE_TIMEOUT if job['kind']=='archive' else 60)
                except Skip:
                    await self.client.call('ack',status='cancelled',**ack)
                except (RuleError,discord.Forbidden,discord.NotFound) as error:
                    status='uncertain' if isinstance(error,BackendUnavailable) else 'failed'
                    await self.client.call('ack',status=status,**ack)
                except Exception as error:
                    await self.client.call('ack',status='uncertain',**ack)
                    log.error('Delivery %s needs reconciliation (%s)',job['id'],type(error).__name__)
                else:
                    # Keep acknowledgement outside the send try/except. A lost
                    # ack must never turn a successful send into a second send.
                    await self.client.call('ack',status='sent',message=message,channel=channel,**ack)
        except BackendUnavailable:
            log.error('Trial backend unavailable; no deliveries will be retried blindly.')
        except RuleError:
            log.error('Trial dispatcher was refused by the backend; will recheck next cycle')
        except Exception as error:
            log.error('Trial dispatcher failed (%s); will recheck next cycle',type(error).__name__)

    async def deliver(self,context):
        """Render and send one queued message. Returns (message ID, channel ID or None for a DM)."""
        job,t=context['job'],context['trial']
        queue,staff=await self.validate_channels()
        data=json.loads(job['data'])
        kind=job['kind']
        dest=data.get('dest') or {'card':'queue','vouch':'staff','staff':'staff'}.get(kind,'trial')
        trialist,volunteers=t['applicant'],t['volunteers']
        mentions,roles,embed=[],[],self.card(t)

        if kind=='archive':
            return await self.archive(t,(queue.id,staff.id))
        if kind=='card':
            embed.description='Pick this up with `/trial join` or on the website, then say hello in their channel.'
            if t['status'] in ('closed','cancelled'):
                embed.description=None
            if t['card']:
                msg=await queue.fetch_message(t['card'])
                await msg.edit(embed=embed,allowed_mentions=discord.AllowedMentions.none())
                return msg.id,queue.id
            channel=queue
        elif kind=='vouch':
            channel=staff
            feedback=context['feedback']
            label='Updated vouch' if data.get('edited') else 'Private vouch'
            embed=discord.Embed(title=f"{label} · trial #{t['id']}",color=COLOR,description=safe(feedback['notes']))
            embed.add_field(name='Trialist',value=f"<@{trialist}>")
            embed.add_field(name='From',value=f"<@{feedback['author']}>")
            embed.add_field(name='Recommendation',value=RECOMMENDATIONS[feedback['recommendation']])
        elif kind=='staff':
            channel=staff
            if data['event']=='promoted':
                # Someone has to set the rank in game; nothing can do that for them.
                roles=self.cfg.staff_role_ids
            embed.description=self.staff_text(t,data['event'])
        elif dest=='queue':
            # Reminders for the board. `nudge` is the only kind routed here.
            channel=queue
            mentions=volunteers
            who=f"<@{trialist}> (trial #{t['id']})"
            if data['event']=='unclaimed':
                # The one message that pings the whole board.
                roles=self.cfg.volunteer_role_ids
            embed.description={
                'unclaimed':f"Nobody has picked up {who} yet. Can someone take it? `/trial join` or the website.",
                'quiet':f"It has been quiet with {who} for a few days. Have you been in touch?",
                'week':f"A week in and {who} has no vouches yet. If you have played together, leave one with `/trial vouch` or on the website.",
                'closing':f"The trial for {who} ends {stamp(t['deadline'],'R')}."
            }[data['event']]
        else:
            # Everything the trialist sees. Without a channel it goes by direct message.
            text,grant,revoke=None,None,None
            # People are named inside the embed only; a second line of pings above it is noise.
            if kind=='welcome':
                text=(f"Welcome to your trial, <@{trialist}>! It runs until {stamp(t['deadline'],'D')}. "
                      'Trial Board members will introduce themselves here, and you can sort out a good time to play together in this channel.')
            elif kind=='assigned':
                grant=data['user']
                text=f"<@{grant}> from the Trial Board will be helping with your trial. Say hello and work out a time that suits you both."
            elif kind=='left':
                revoke=data['user']
                text=f"<@{revoke}> from the Trial Board is no longer helping with your trial."
            elif kind=='extended':
                # Says nothing of why: that may come from a vouch, which they are never told about.
                mentions=[trialist]
                text=(f"<@{trialist}>, your trial has been extended. It now runs until {stamp(t['deadline'],'D')}, "
                      'so there is more time to play together.')
            elif kind=='verdict':
                # Worth a real ping, unlike the everyday messages above.
                mentions=[trialist]
                if t['outcome']=='declined':
                    text=(f"<@{trialist}>, your trial was not successful, for this reason:\n\n{quote(t.get('reason'))}\n\n"
                          "Your trial has ended." + (" This channel stays open for any closing words." if t['channel'] else '')
                          + deletion_notice(t))
                else:
                    when=f"when your trial period ends, {stamp(t['deadline'],'F')}" if t['deadline']>time.time() else 'shortly'
                    text=f"Your trial has been approved. Welcome to Stability, <@{trialist}>! You will become a Quester {when}."
            elif kind=='undone':
                # Corrects a verdict that pinged them, so it pings them too.
                mentions=[trialist]
                text=(f"<@{trialist}>, sorry, that verdict was given by mistake and has been taken back. "
                      f"Your trial is still going and runs until {stamp(t['deadline'],'D')}.")
            elif kind=='promoted':
                mentions=[trialist]
                text=(f"<@{trialist}>, your trial period is over and you are now a Quester. Congratulations! "
                      f"Staff have been asked to set your rank in game. For further ranks, see the requirements in {RANK_REQUIREMENTS} "
                      f"and apply for a rank up at {SITE_URL}." + deletion_notice(t))
            elif data['event']=='week':
                # Queued by an older backend. Missing vouches are not the trialist's to know about.
                raise Skip()
            else:
                text=mention([trialist,*volunteers])+' '+{
                    'quiet':'It has been quiet here for a few days. Have you found a time to play together?',
                    'closing':f"This trial ends {stamp(t['deadline'],'R')}. If there is still something to do, now is the time."
                }[data['event']]
            embed=discord.Embed(description=text,color=COLOR)
            if t['channel'] is None:
                target=await self.member(queue.guild,trialist)
                msg=await target.send(embed=embed)
                return msg.id,None
            # A volunteer who is leaving still has access until it is removed below.
            channel=await self.trial_channel(t,also=[revoke] if revoke else ())
            if kind=='nudge' and data['event']=='quiet':
                # The bot may have missed messages while offline; look before nagging.
                last=await self.quiet_since(channel)
                if last and time.time()-last < self.quiet_days*86400:
                    await self.client.call('activity',channel=channel.id)
                    raise Skip()
            if grant:
                await channel.set_permissions(await self.member(channel.guild,grant),overwrite=access(channel,True))
            if revoke:
                try:
                    await channel.set_permissions(await self.member(channel.guild,revoke),overwrite=None)
                except discord.NotFound:
                    pass   # they left the server; nothing to take away
            self.channels.add(channel.id)
        content=' '.join([*(f'<@&{r}>' for r in roles),mention(mentions)]).strip() or None
        msg=await channel.send(content,embed=embed,
                               allowed_mentions=discord.AllowedMentions(everyone=False,
                                   roles=[discord.Object(id=r) for r in roles],
                                   users=[discord.Object(id=u) for u in mentions],replied_user=False))
        return msg.id,channel.id


def attach_to_bot(bot, cfg, client, standalone=False):
    """Install on an existing bot without replacing events, intents or command sync.

    Commands are owned by the returned cog and removed by cog_unload. Local
    error handlers let Stabilibot retain its existing global error handler.
    """
    names={c.name for c in [*bot.pending_application_commands,*bot.application_commands]}
    if 'trial' in names or bot.get_cog('TrialBoard') is not None:
        raise RuleError('Trial commands or the TrialBoard cog are already installed.')
    runtime=Runtime(bot,cfg,client,standalone=standalone)
    trial=discord.SlashCommandGroup('trial','Help with and review clan trials',guild_ids=[cfg.guild_id])
    recommendation=discord.Option(str,choices=['recommend','more_time','concern'])

    async def command_guard(ctx,staff=False,volunteer=False):
        await ctx.defer(ephemeral=True)
        await runtime.guard(ctx.interaction,staff,volunteer)

    @trial.command(name='join',description='Trial Board: pick up a trial; they are told in their channel')
    async def join(ctx, trialist:discord.Member):
        await command_guard(ctx,volunteer=True)
        t=await client.call('join',ctx.author,applicant=trialist.id)
        where=f"<#{t['channel']}>" if t['channel'] else 'a direct message'
        await ctx.respond(f"You are on trial #{t['id']}. They will be told in {where}; say hello there.",ephemeral=True)

    @trial.command(name='leave',description='Trial Board: step back from a trial you picked up')
    async def leave(ctx, trialist:discord.Member):
        await command_guard(ctx,volunteer=True)
        t=await client.call('leave',ctx.author,applicant=trialist.id)
        await ctx.respond(f"You are no longer on trial #{t['id']}.",ephemeral=True)

    @trial.command(name='vouch',description='Trial Board: tell staff how a trial went (staff and the board can read it)')
    async def vouch(ctx, trialist:discord.Member, recommendation:recommendation,
                    notes:discord.Option(str,'Communication, effort, participation and fit',min_length=5,max_length=1800)):
        await command_guard(ctx,volunteer=True)
        t=await client.call('vouch',ctx.author,applicant=trialist.id,recommendation=recommendation,notes=notes)
        await ctx.respond(f"Sent to staff for trial #{t['id']}. This does not admit or promote anyone.",ephemeral=True)

    @trial.command(name='list',description='Trial Board/staff: open trials')
    async def listing(ctx):
        await command_guard(ctx)
        if not runtime.is_staff(ctx.author) and not await runtime.is_volunteer(ctx.author):
            raise RuleError('This list is for the Trial Board and staff.')
        rows=(await client.call('list',ctx.author))[:30]
        text='\n'.join(
            f"<@{t['applicant']}> · ends {stamp(t['deadline'],'R')} · {len(t['volunteers'])} from the Trial Board"
            + ('' if t['applicant']==ctx.author.id else f" · {len(t['vouches'])} vouches")
            for t in rows) or 'No open trials.'
        await ctx.respond(text[:1900],ephemeral=True)

    @trial.command(name='status',description='See a trial: your own, or a member\'s if you are Trial Board or staff')
    async def status(ctx, trialist:discord.Option(discord.Member,required=False)=None):
        await command_guard(ctx)
        t=await client.call('get',ctx.author,applicant=(trialist or ctx.author).id)
        await ctx.respond(embed=runtime.card(t,vouches=t['applicant'] != ctx.author.id),ephemeral=True)

    @trial.command(name='start',description='Staff: start a trial by hand in an existing private channel')
    async def start(ctx, trialist:discord.Member, channel:discord.TextChannel):
        await command_guard(ctx,staff=True)
        if trialist.bot or channel.id in (cfg.queue_channel_id,cfg.staff_channel_id):
            raise RuleError('Choose a human trialist and their own private channel.')
        await runtime.trial_channel({'channel':channel.id,'applicant':trialist.id})
        t=await client.call('create',ctx.author,applicant=trialist.id,channel=channel.id,request_id=f'discord:{ctx.interaction.id}')
        await ctx.respond(f"Trial #{t['id']} started.",ephemeral=True)

    @trial.command(name='extend',description='Staff: give a trial more time, before or after it ends; they are told the new date')
    async def extend(ctx,trialist:discord.Member,
                     days:discord.Option(int,'Added to the end date, or to today if that has passed',min_value=1,max_value=60)):
        await command_guard(ctx,staff=True)
        t=await client.call('extend',ctx.author,applicant=trialist.id,days=days)
        await ctx.respond(f"Trial #{t['id']} now ends {stamp(t['deadline'],'F')}. They will be told.",ephemeral=True)

    @trial.command(name='close',description='Staff: give the verdict. Approving promotes them; declining removes them from the clan')
    async def close(ctx,trialist:discord.Member,outcome:discord.Option(str,choices=['accepted','declined','withdrawn']),
                    reason:discord.Option(str,'Needed when declining; the trialist is shown this',required=False,max_length=1000)=None):
        await command_guard(ctx,staff=True)
        t=await client.call('close',ctx.author,applicant=trialist.id,outcome=outcome,reason=reason)
        await ctx.respond({
            'accepted':('Trial approved. They are told now, become a Quester when the trial period ends, '
                        'and staff are pinged then to set the in-game rank. Their channel closes a day after that.'),
            'declined':("Trial failed. They are told why and are out of the clan. Their channel is saved to transcripts "
                        f"and deleted {deleted_at(t)}."),
        }.get(outcome,'Outcome recorded. Nothing else was changed.'),ephemeral=True)

    @trial.command(name='undo',description='Staff: take back an approval (before the promotion) or a withdrawal given by mistake')
    async def undo(ctx,trialist:discord.Member):
        await command_guard(ctx,staff=True)
        t=await client.call('undo',ctx.author,applicant=trialist.id)
        await ctx.respond(f"Verdict undone. Trial #{t['id']} is open again; if they were told the verdict, they are told it was a mistake.",
                          ephemeral=True)

    async def trial_command_error(ctx,error):
        original=getattr(error,'original',error)
        if isinstance(original,RuleError):
            await reply(ctx.interaction,str(original))
        else:
            log.error('Command failed (%s)',type(original).__name__)
            await reply(ctx.interaction,'The action could not be completed. Check current status before retrying.')

    runtime.command_groups=[trial]
    for group in runtime.command_groups:
        for command in group.subcommands:
            command.error(trial_command_error)
        bot.add_application_command(group)
    try:
        bot.add_cog(runtime)
    except Exception:
        runtime.cog_unload()
        raise
    return runtime


def build_bot(cfg, client):
    # Standalone mode uses the same cog; no second implementation to maintain.
    intents=discord.Intents.none()
    intents.guilds=True
    bot=discord.Bot(intents=intents,auto_sync_commands=False,
                    allowed_mentions=discord.AllowedMentions.none())
    return bot,attach_to_bot(bot,cfg,client,standalone=True)
