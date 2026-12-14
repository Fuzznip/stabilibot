"""Discord UI and transport regression tests, with a mocked backend."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,MagicMock
import discord
from trial_board_bot.bot import Config,TrialView,AvailabilityModal,FeedbackModal,build_bot,private_channel
from trial_board_bot.client import BackendUnavailable,RuleError

class DiscordAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cfg=Config(False,1,100,200,[300],[400])
        self.client=SimpleNamespace(call=AsyncMock())
        self.bot,self.runtime=build_bot(self.cfg,self.client)
    async def asyncTearDown(self):
        if self.bot.get_cog('TrialBoard'):self.bot.remove_cog('TrialBoard')
        await self.bot.close()
    async def test_commands_and_persistent_buttons_without_database(self):
        commands={c.name:c for c in self.bot.pending_application_commands}
        self.assertEqual(set(commands),{'trial','board'})
        self.assertEqual({c.name for c in commands['trial'].subcommands},{'start','status','list','reassign','close','log'})
        self.assertTrue(TrialView(self.runtime,1,2).is_persistent())
        self.assertTrue(TrialView(self.runtime,1,2,'application').is_persistent())
        self.assertFalse(self.runtime.dispatch.is_running())
        self.assertFalse(hasattr(self.runtime,'store'))
    async def test_example_config_fails_until_ids_set(self):
        with self.assertRaises(RuleError):Config.read('trial_board_bot/config.example.toml')
    async def test_backend_records_rehydrate_buttons(self):
        self.client.call.return_value={'config':dict(guild_id=1,queue_channel_id=100,staff_channel_id=200,staff_role_ids=[300],volunteer_role_ids=[400],shared_pool=True),
            'views':[{'trial':7,'revision':2,'kind':'card'},{'trial':7,'revision':3,'kind':'application'}]}
        await self.runtime.restore()
        self.assertTrue(self.runtime.ready);self.assertEqual(len(self.runtime.controls),2)
        self.assertTrue(all(v.is_persistent() for v in self.runtime.controls))
        self.assertEqual(self.runtime.controls[0].children[0].custom_id,'trial:7:2:pick')
    async def test_configuration_mismatch_stops_transport(self):
        self.client.call.return_value={'config':dict(guild_id=999),'views':[]}
        with self.assertRaises(RuleError):await self.runtime.restore()
        self.assertFalse(self.runtime.ready)
    async def test_feedback_goes_only_to_staff(self):
        queue=SimpleNamespace(id=100,send=AsyncMock());staff=SimpleNamespace(id=200,send=AsyncMock(return_value=SimpleNamespace(id=999)))
        self.runtime.validate_channels=AsyncMock(return_value=(queue,staff));self.runtime.app_channel=AsyncMock()
        t=dict(id=1,revision=3,applicant=1,channel=150,board='normal',status='review',owner=10,duration=3600,deadline=1800000000,start=1799900000,end=1799903600,windows='[]',card=None)
        context={'trial':t,'job':dict(id=9,trial=1,kind='feedback',data=json.dumps({'feedback':1})),
            'feedback':dict(author=10,notes='Private staff-only observation @everyone',recommendation='concern')}
        self.assertEqual(await self.runtime.deliver(context),(999,200))
        queue.send.assert_not_awaited();self.runtime.app_channel.assert_not_awaited()
        kwargs=staff.send.call_args.kwargs
        self.assertFalse(kwargs['allowed_mentions'].everyone);self.assertNotIn('@everyone',kwargs['embed'].description)
    async def test_lost_ack_never_resends_or_overwrites_sent_with_uncertain(self):
        self.runtime.ready=True;self.runtime.validate_channels=AsyncMock();self.runtime.deliver=AsyncMock(return_value=(999,100))
        async def backend(action,member=None,**data):
            if action=='dispatch':return {'job':{'id':1,'claim_token':'claim'}}
            if action=='ack':raise BackendUnavailable('Receipt response lost')
        self.client.call.side_effect=backend
        await self.runtime.dispatch.coro(self.runtime)
        self.runtime.deliver.assert_awaited_once()
        self.assertEqual([c.kwargs['status'] for c in self.client.call.call_args_list if c.args[0]=='ack'],['sent'])
    async def test_modal_opens_without_remote_call(self):
        self.runtime.guard=AsyncMock()
        interaction=SimpleNamespace(user=SimpleNamespace(id=1,roles=[]),response=SimpleNamespace(send_modal=AsyncMock()))
        await TrialView(self.runtime,7,2,'application').handle(interaction,'availability')
        interaction.response.send_modal.assert_awaited_once();self.client.call.assert_not_awaited()
        modal=interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal,AvailabilityModal);self.assertEqual(modal.revision,2)
    async def test_feedback_button_opens_modal_and_submits_to_backend(self):
        self.runtime.guard=AsyncMock()
        user=SimpleNamespace(id=10,roles=[SimpleNamespace(id=400)])
        interaction=SimpleNamespace(user=user,response=SimpleNamespace(send_modal=AsyncMock()))
        await TrialView(self.runtime,7,2,'board').handle(interaction,'feedback')
        modal=interaction.response.send_modal.call_args.args[0]
        self.assertIsInstance(modal,FeedbackModal);self.client.call.assert_not_awaited()
        modal.decision.value=' Recommend ';modal.notes.value='Listened and participated well.'
        submit=SimpleNamespace(user=user,followup=SimpleNamespace(send=AsyncMock()),
            response=SimpleNamespace(defer=AsyncMock(),is_done=lambda:True))
        await modal.callback(submit)
        self.client.call.assert_awaited_once_with('feedback',user,number=7,recommendation='recommend',notes='Listened and participated well.')
        submit.followup.send.assert_awaited_once()
    def member(self,ident,roles,bot=False):
        return SimpleNamespace(id=ident,bot=bot,guild=SimpleNamespace(id=1),roles=[SimpleNamespace(id=r) for r in roles])
    async def test_role_change_signals_backend_only_for_the_volunteer_role(self):
        await self.runtime.on_member_update(self.member(10,[]),self.member(10,[400]))
        self.client.call.assert_awaited_once_with('role',user=10,present=True)
        self.client.call.reset_mock()
        await self.runtime.on_member_update(self.member(10,[400,5]),self.member(10,[5]))
        self.client.call.assert_awaited_once_with('role',user=10,present=False)
        self.client.call.reset_mock()
        await self.runtime.on_member_update(self.member(10,[400]),self.member(10,[400,5]))   # unrelated role
        await self.runtime.on_member_update(self.member(11,[],bot=True),self.member(11,[400],bot=True))
        other=self.member(12,[400]);other.guild=SimpleNamespace(id=2)
        await self.runtime.on_member_update(self.member(12,[]),other)
        self.client.call.assert_not_awaited()
    async def test_leaving_the_server_removes_a_volunteer(self):
        await self.runtime.on_member_remove(self.member(10,[400]))
        self.client.call.assert_awaited_once_with('role',user=10,present=False)
        self.client.call.reset_mock()
        await self.runtime.on_member_remove(self.member(11,[5]))
        self.client.call.assert_not_awaited()
    async def test_lost_role_signal_forces_a_full_sync(self):
        self.runtime.roles_synced=True
        self.client.call.side_effect=BackendUnavailable('down')
        await self.runtime.on_member_update(self.member(10,[]),self.member(10,[400]))
        self.assertFalse(self.runtime.roles_synced)
    async def test_full_sync_sends_role_holders_and_needs_a_complete_member_list(self):
        human,robot=SimpleNamespace(id=10,bot=False),SimpleNamespace(id=11,bot=True)
        guild=SimpleNamespace(chunked=False,get_role=lambda ident:SimpleNamespace(members=[human,robot]))
        self.runtime.bot=SimpleNamespace(get_guild=lambda ident:guild,intents=SimpleNamespace(members=True))
        await self.runtime.sync_roles()
        self.client.call.assert_not_awaited();self.assertFalse(self.runtime.roles_synced)
        guild.chunked=True
        await self.runtime.sync_roles()
        self.client.call.assert_awaited_once_with('roles',users=[10])
        self.assertTrue(self.runtime.roles_synced)
        self.runtime.bot=self.bot
    async def test_applicant_without_a_channel_is_messaged_directly(self):
        member=SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=555)))
        queue=SimpleNamespace(id=100,send=AsyncMock(),guild=SimpleNamespace(get_member=lambda ident:member))
        self.runtime.validate_channels=AsyncMock(return_value=(queue,SimpleNamespace(id=200,send=AsyncMock())))
        self.runtime.app_channel=AsyncMock()
        t=dict(id=3,status='availability',applicant=1,channel=None,board='normal',owner=None,duration=3600,deadline=2,start=None,end=None,windows='[]',outcome=None,card=None)
        context={'trial':t,'job':dict(id=9,trial=3,kind='application',data=json.dumps({'event':'availability'}))}
        self.assertEqual(await self.runtime.deliver(context),(555,None))
        self.runtime.app_channel.assert_not_awaited();queue.send.assert_not_awaited()
        embed=member.send.call_args.kwargs['embed']
        self.assertIn('/trial status number:3',embed.description)
        self.assertNotIn('view',member.send.call_args.kwargs)
    async def test_board_membership_commands_follow_the_role(self):
        board=next(c for c in self.bot.pending_application_commands if c.name=='board')
        names={c.name for c in board.subcommands}
        self.assertIn('capacity',names);self.assertFalse(names&{'approve','remove'})
    async def test_trial_log_records_a_spontaneous_session(self):
        trial=next(c for c in self.bot.pending_application_commands if c.name=='trial')
        command=next(c for c in trial.subcommands if c.name=='log')
        self.runtime.guard=AsyncMock()
        self.client.call.return_value={'id':7}
        author=SimpleNamespace(id=10,roles=[SimpleNamespace(id=400)])
        ctx=SimpleNamespace(author=author,interaction=SimpleNamespace(),defer=AsyncMock(),respond=AsyncMock())
        await command.callback(ctx,SimpleNamespace(id=1),'recommend','Ran a few raids, good comms.')
        self.runtime.guard.assert_awaited_once_with(ctx.interaction,False,True)   # board members only
        self.client.call.assert_awaited_once_with('log',author,applicant=1,recommendation='recommend',notes='Ran a few raids, good comms.')
        self.assertIn('#7',ctx.respond.call_args.args[0])
    async def test_private_channel_validation_fails_closed(self):
        channel=MagicMock(spec=discord.TextChannel)
        everyone=SimpleNamespace(id=1,permissions=SimpleNamespace(administrator=False),is_default=lambda:True,is_bot_managed=lambda:False)
        volunteer=SimpleNamespace(id=400,permissions=SimpleNamespace(administrator=False),is_default=lambda:False,is_bot_managed=lambda:False)
        staff=SimpleNamespace(id=300,permissions=SimpleNamespace(administrator=False),is_default=lambda:False,is_bot_managed=lambda:False)
        me=SimpleNamespace(roles=[],id=50);channel.guild=SimpleNamespace(default_role=everyone,roles=[everyone,volunteer,staff],me=me);channel.overwrites={}
        channel.permissions_for.side_effect=lambda who:SimpleNamespace(view_channel=who is not everyone,send_messages=True,embed_links=True,read_message_history=True)
        private_channel(channel,{300,400})
        with self.assertRaises(RuleError):private_channel(channel,{300})
        channel.permissions_for.side_effect=lambda who:SimpleNamespace(view_channel=True)
        with self.assertRaises(RuleError):private_channel(channel,{300,400})

if __name__=='__main__':unittest.main()
