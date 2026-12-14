"""Discord adapter for the trial workflow; import does not log in or send messages.

The trialist's side lives entirely in their private Discord channel: the bot
announces their volunteers there, lets those volunteers into the channel, and
posts a few reminders. Board members and staff use the website or the helper
commands below. The backend owns every rule; this module only translates.
"""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import time
import tomllib
import uuid

import discord
from discord.ext import commands, tasks

from .client import BackendClient, BackendUnavailable, RuleError

log = logging.getLogger(__name__)

COLOR = 0xa32935
# Report conversation in a trial channel to the backend at most this often.
ACTIVITY_INTERVAL = 600
RECOMMENDATIONS = {'recommend': 'Vouch', 'more_time': 'Needs more time', 'concern': 'Concern'}


class Skip(Exception):
    """A queued message that turned out not to be needed."""


@dataclass
class Config:
    enabled: bool
    guild_id: int
    queue_channel_id: int
    staff_channel_id: int
    staff_role_ids: list[int]
    volunteer_role_ids: list[int]

    @classmethod
    def read(cls, path):
        with open(path, 'rb') as f:
            cfg = cls(**tomllib.load(f))
        ids = [cfg.guild_id,cfg.queue_channel_id,cfg.staff_channel_id,*cfg.staff_role_ids,*cfg.volunteer_role_ids]
        if not cfg.staff_role_ids or not cfg.volunteer_role_ids or any(type(i) is not int or i <= 0 for i in ids):
            raise RuleError('Set real guild, channel and role IDs in your private config.')
        if cfg.queue_channel_id == cfg.staff_channel_id or set(cfg.staff_role_ids) & set(cfg.volunteer_role_ids):
            raise RuleError('Staff feedback must have a separate channel and staff roles.')
        return cfg


def stamp(value, style='f'):
    return f'<t:{value}:{style}>'


def safe(text):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))


def mention(users):
    return ' '.join(f'<@{u}>' for u in users)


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
        self.quiet_days = 3
        self.cycles = 0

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
        private_channel(queue,set(self.cfg.staff_role_ids+self.cfg.volunteer_role_ids))
        private_channel(staff,set(self.cfg.staff_role_ids))
        return queue,staff

    async def guard(self, interaction, staff=False, volunteer=False):
        if not self.loaded:
            raise RuleError('Trial coordination is unloaded. Ask staff to review its configuration.')
        if not interaction.guild or interaction.guild.id != self.cfg.guild_id:
            raise RuleError('Use this command in the configured server.')
        await self.validate_channels()
        if staff and not self.is_staff(interaction.user):
            raise RuleError('This action is for configured staff roles only.')
        if volunteer and not await self.is_volunteer(interaction.user):
            raise RuleError('You need the trial board role first.')

    async def trial_channel(self,t,also=()):
        """The trialist's private channel: them, staff, and their volunteers."""
        channel = self.bot.get_channel(t['channel']) or await self.bot.fetch_channel(t['channel'])
        if not isinstance(channel,discord.TextChannel) or channel.guild.id != self.cfg.guild_id:
            raise RuleError('The trial channel must be a text channel in the configured server.')
        private_channel(channel,set(self.cfg.staff_role_ids),{t['applicant'],*t.get('volunteers',[]),*also})
        return channel

    async def member(self,guild,user):
        return guild.get_member(user) or await guild.fetch_member(user)

    async def quiet_since(self,channel):
        """When a person last wrote in the channel, or None if nobody has."""
        async for message in channel.history(limit=50):
            if not message.author.bot:
                return message.created_at.timestamp()
        return None

    def card(self,t):
        closed = t['status'] in ('closed','cancelled')
        title = f"Trial #{t['id']} · " + (f"closed · {t['outcome']}" if closed and t['outcome'] else t['status'])
        embed = discord.Embed(title=title,color=COLOR)
        embed.add_field(name='Trialist',value=f"<@{t['applicant']}>")
        embed.add_field(name='Channel',value=f"<#{t['channel']}>" if t['channel'] else 'Direct message')
        embed.add_field(name='Ends',value=stamp(t['deadline'],'R'))
        embed.add_field(name='Volunteers',value=mention(t['volunteers']) or 'Nobody yet',inline=False)
        embed.add_field(name='Vouches',value=str(len(t['vouches'])))
        return embed

    # ---- startup and delivery loop

    async def restore(self):
        data = await self.client.call('bootstrap')
        remote = data['config']
        for name in ('guild_id','queue_channel_id','staff_channel_id'):
            if remote[name] != getattr(self.cfg,name):
                raise RuleError('Bot and backend trial configuration do not match.')
        for name in ('staff_role_ids','volunteer_role_ids'):
            if set(remote[name]) != set(getattr(self.cfg,name)):
                raise RuleError('Bot and backend trial roles do not match.')
        self.quiet_days = remote.get('quiet_days',3)
        self.channels = set(data.get('channels',[]))
        await self.sync_roles()
        self.ready=True

    @commands.Cog.listener()
    async def on_ready(self):
        if self.dispatch.is_running():
            return
        try:
            await self.validate_channels()
            await self.restore()
        except RuleError as error:
            log.error('Trial startup validation failed (%s). Worker will recheck.',type(error).__name__)
            if not isinstance(error,BackendUnavailable):
                try:
                    await self.client.call('suspend')
                except RuleError:
                    pass
        # Also retries startup after an unavailable backend; no host event is replaced.
        self.dispatch.start()

    @tasks.loop(seconds=30)
    async def dispatch(self):
        try:
            await self.validate_channels()
            if not self.ready:
                await self.restore()
            if not self.roles_synced:
                await self.sync_roles()
            self.cycles += 1
            if self.cycles % 10 == 0:
                # Trials started on the website appear here within a few minutes.
                self.channels = set(await self.client.call('channels'))
            for _ in range(12):
                context=await self.client.call('dispatch',worker=self.worker)
                if context is None:
                    break
                job=context['job']
                ack=dict(worker=self.worker,delivery=job['id'],claim_token=job['claim_token'])
                try:
                    message,channel=await asyncio.wait_for(self.deliver(context),timeout=60)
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
            self.ready=False
            try:
                await self.client.call('suspend')
            except RuleError:
                pass
            log.error('Trial permission/configuration validation failed; workflow paused.')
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
        footer=f"Trial {t['id']} · delivery {job['id']}"

        if kind=='card':
            embed.description='Pick this up with `/trial join` or on the website, then say hello in their channel.'
            embed.set_footer(text=footer)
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
            embed=discord.Embed(title=f"Private vouch · trial #{t['id']}",color=COLOR,description=safe(feedback['notes']))
            embed.add_field(name='Trialist',value=f"<@{trialist}>")
            embed.add_field(name='From',value=f"<@{feedback['author']}>")
            embed.add_field(name='Recommendation',value=RECOMMENDATIONS[feedback['recommendation']])
        elif kind=='staff':
            channel=staff
            embed.description={
                'deadline':'This trial has reached its end date. Staff review needed; nothing was decided automatically.',
                'closed':f"Staff recorded the outcome: {t['outcome']}. No Discord roles were changed."
            }[data['event']]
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
                      'Trial board volunteers will introduce themselves here, and you can sort out a good time to play together in this channel.')
            elif kind=='assigned':
                grant=data['user']
                text=f"<@{grant}> will be one of your trial board volunteers. Say hello and work out a time that suits you both."
            elif kind=='left':
                revoke=data['user']
                text=f"<@{revoke}> is no longer one of your trial board volunteers."
            else:
                text=mention([trialist,*volunteers])+' '+{
                    'quiet':'It has been quiet here for a few days. Have you found a time to play together?',
                    'week':('No vouches on this trial yet. If you have not played together, now is a good time to arrange it. '
                            'Volunteers: once you have, leave a vouch with `/trial vouch` or on the website.'),
                    'closing':f"This trial ends {stamp(t['deadline'],'R')}. If there is still something to do, now is the time."
                }[data['event']]
            embed=discord.Embed(description=text,color=COLOR)
            embed.set_footer(text=footer)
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
                await channel.set_permissions(await self.member(channel.guild,grant),view_channel=True,
                                              send_messages=True,read_message_history=True)
            if revoke:
                try:
                    await channel.set_permissions(await self.member(channel.guild,revoke),overwrite=None)
                except discord.NotFound:
                    pass   # they left the server; nothing to take away
            self.channels.add(channel.id)
        embed.set_footer(text=footer)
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
    if names & {'trial','board'} or bot.get_cog('TrialBoard') is not None:
        raise RuleError('Trial commands or the TrialBoard cog are already installed.')
    runtime=Runtime(bot,cfg,client,standalone=standalone)
    trial=discord.SlashCommandGroup('trial','Help with and review clan trials',guild_ids=[cfg.guild_id])
    board=discord.SlashCommandGroup('board','Run the trial board',guild_ids=[cfg.guild_id])
    recommendation=discord.Option(str,choices=['recommend','more_time','concern'])

    async def command_guard(ctx,staff=False,volunteer=False):
        await ctx.defer(ephemeral=True)
        await runtime.guard(ctx.interaction,staff,volunteer)

    @trial.command(name='join',description='Board: volunteer for a trial; they are told in their channel')
    async def join(ctx, trialist:discord.Member):
        await command_guard(ctx,volunteer=True)
        t=await client.call('join',ctx.author,applicant=trialist.id)
        where=f"<#{t['channel']}>" if t['channel'] else 'a direct message'
        await ctx.respond(f"You are on trial #{t['id']}. They will be told in {where}; say hello there.",ephemeral=True)

    @trial.command(name='leave',description='Board: step back from a trial you volunteered for')
    async def leave(ctx, trialist:discord.Member):
        await command_guard(ctx,volunteer=True)
        t=await client.call('leave',ctx.author,applicant=trialist.id)
        await ctx.respond(f"You are no longer on trial #{t['id']}.",ephemeral=True)

    @trial.command(name='vouch',description='Board: tell staff how a trial went (private)')
    async def vouch(ctx, trialist:discord.Member, recommendation:recommendation,
                    notes:discord.Option(str,'Communication, effort, participation and fit',min_length=5,max_length=1800)):
        await command_guard(ctx,volunteer=True)
        t=await client.call('vouch',ctx.author,applicant=trialist.id,recommendation=recommendation,notes=notes)
        await ctx.respond(f"Sent to staff for trial #{t['id']}. This does not admit or promote anyone.",ephemeral=True)

    @trial.command(name='list',description='Board/staff: open trials')
    async def listing(ctx):
        await command_guard(ctx)
        if not runtime.is_staff(ctx.author) and not await runtime.is_volunteer(ctx.author):
            raise RuleError('This list is for the trial board and staff.')
        rows=(await client.call('list',ctx.author))[:30]
        text='\n'.join(
            f"<@{t['applicant']}> · ends {stamp(t['deadline'],'R')} · {len(t['volunteers'])} volunteers · {len(t['vouches'])} vouches"
            for t in rows) or 'No open trials.'
        await ctx.respond(text[:1900],ephemeral=True)

    @trial.command(name='status',description='See a trial: your own, or a member\'s if you are board or staff')
    async def status(ctx, trialist:discord.Option(discord.Member,required=False)=None):
        await command_guard(ctx)
        t=await client.call('get',ctx.author,applicant=(trialist or ctx.author).id)
        await ctx.respond(embed=runtime.card(t),ephemeral=True)

    @trial.command(name='start',description='Staff: start a trial by hand in an existing private channel')
    async def start(ctx, trialist:discord.Member, channel:discord.TextChannel):
        await command_guard(ctx,staff=True)
        if trialist.bot or channel.id in (cfg.queue_channel_id,cfg.staff_channel_id):
            raise RuleError('Choose a human trialist and their own private channel.')
        await runtime.trial_channel({'channel':channel.id,'applicant':trialist.id})
        t=await client.call('create',ctx.author,applicant=trialist.id,channel=channel.id,request_id=f'discord:{ctx.interaction.id}')
        await ctx.respond(f"Trial #{t['id']} started.",ephemeral=True)

    @trial.command(name='close',description='Staff: record an outcome; does not change Discord roles')
    async def close(ctx,trialist:discord.Member,outcome:discord.Option(str,choices=['accepted','declined','withdrawn'])):
        await command_guard(ctx,staff=True)
        await client.call('close',ctx.author,applicant=trialist.id,outcome=outcome)
        await ctx.respond('Outcome recorded. No membership/rank roles changed.',ephemeral=True)

    @board.command(name='pause',description='Staff: pause trial actions and outgoing messages')
    async def pause(ctx):
        await command_guard(ctx,staff=True)
        await client.call('pause',ctx.author)
        await ctx.respond('Trial board paused.',ephemeral=True)

    @board.command(name='resume',description='Staff: resume the trial board')
    async def resume(ctx):
        await command_guard(ctx,staff=True)
        await client.call('resume',ctx.author)
        await ctx.respond('Trial board resumed.',ephemeral=True)

    @board.command(name='status',description='Staff: view pause state and unresolved deliveries')
    async def health(ctx):
        await command_guard(ctx,staff=True)
        health=await client.call('health',ctx.author)
        issues=health['issues']
        text=f"Paused: {health['paused']} · Unresolved deliveries: {len(issues)}\n"
        text+='\n'.join(f"Delivery {j['id']} · trial {j['trial']} · {j['kind']} · {j['status']}" for j in issues[:25])
        await ctx.respond(text[:1900],ephemeral=True)

    @board.command(name='recover',description='Staff: reconcile a failed/uncertain delivery after inspecting Discord')
    async def recover(ctx,delivery:int,action:discord.Option(str,choices=['found','retry']),message_id:str=''):
        await command_guard(ctx,staff=True)
        job=await client.call('job',ctx.author,delivery=delivery)
        if job['status'] not in ('failed','uncertain'):
            raise RuleError('Only unresolved deliveries can be reconciled.')
        if action=='retry':
            await client.call('recover',ctx.author,delivery=delivery,status='pending')
            await ctx.respond('Queued again. This action assumes staff verified no message was delivered.',ephemeral=True)
            return
        t=await client.call('get',ctx.author,number=job['trial'])
        where=json.loads(job['data']).get('dest') or {'card':'queue','vouch':'staff','staff':'staff'}.get(job['kind'],'trial')
        dest={'queue':cfg.queue_channel_id,'staff':cfg.staff_channel_id}.get(where,t['channel'])
        if dest is None:
            raise RuleError('That delivery was a direct message, which cannot be inspected. Use retry.')
        channel=bot.get_channel(dest) or await bot.fetch_channel(dest)
        try:
            msg=await channel.fetch_message(int(message_id))
        except ValueError:
            raise RuleError('Provide the Discord message ID.')
        marker=f"Trial {t['id']} · delivery {delivery}"
        if msg.author.id != bot.user.id or not any(e.footer.text==marker for e in msg.embeds):
            raise RuleError('That message is not the expected bot delivery.')
        await client.call('recover',ctx.author,delivery=delivery,status='sent',message=msg.id,channel=channel.id)
        await ctx.respond('Receipt reconciled; no message resent.',ephemeral=True)

    async def trial_command_error(ctx,error):
        original=getattr(error,'original',error)
        if isinstance(original,RuleError):
            await reply(ctx.interaction,str(original))
        else:
            log.error('Command failed (%s)',type(original).__name__)
            await reply(ctx.interaction,'The action could not be completed. Check current status before retrying.')

    runtime.command_groups=[trial,board]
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
