"""Lifecycle, session isolation and offline OneBot regression tests."""
import asyncio
import json
import sys
import tempfile
import unittest
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(sys.modules, {
    'astrbot.api': NS(logger=Mock()),
    'astrbot.api.event': NS(AstrMessageEvent=object, MessageChain=None),
    'astrbot.api.provider': NS(LLMResponse=object, ProviderRequest=object),
    'astrbot.api.star': NS(Context=object),
    'astrbot.core.agent.message': NS(TextPart=None),
}):
    from core import proactive
    from core.proactive import DEFAULTS, MASK, PLUGIN_NAME, ProactiveModule, TOOLS



def event(text='hello', peer='123', account='10001', kind='FriendMessage'):
    return NS(message_str=text, unified_msg_origin=f'qq-east:{kind}:{peer}',
              get_group_id=lambda: '', is_private_chat=lambda: kind == 'FriendMessage',
              get_platform_name=lambda: 'aiocqhttp', get_self_id=lambda: account,
              get_sender_id=lambda: peer, get_sender_name=lambda: 'test',
              plain_result=lambda s: s, stop_event=Mock())


class Tools:
    def __init__(self, tools):
        self.tools = tools

    def add_tool(self, tool):
        self.tools.append(tool)


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plugins = self.root / 'plugins'
        self.plugins.mkdir()
        self.registry = []
        self.client = NS(call_action=AsyncMock(return_value={'message_id': 42}))
        adapter = NS(meta=lambda: NS(id='qq-east', name='aiocqhttp'), get_client=lambda: self.client)
        self.ctx = NS(get_all_stars=lambda: self.registry,
                      get_platform_inst=Mock(return_value=adapter), send_message=AsyncMock())
        self.mod = ProactiveModule(self.ctx, self.root/'data', self.plugins, 'test')
        await self.mod.start()
        self.addAsyncCleanup(self.mod.close)

    async def send(self, e):
        return [s async for s in self.mod.private(e)]

    async def enable(self):
        status = await self.mod.save(dict(enabled=True, gate_enabled=False))
        self.assertTrue(status['running'])
        await asyncio.sleep(.02)
        return self.mod.service

    async def test_defaults_and_private_opt_out(self):
        self.assertFalse(DEFAULTS["enabled"])
        self.assertFalse((await self.mod.status())['enabled'])
        self.assertEqual(await self.send(event('proactive on')), [])
        engine = await self.enable()
        await self.send(event(kind='GroupMessage'))
        await self.send(event(peer='10001'))
        for kind in ('request', 'notice', 'message_sent'):
            e = event()
            e.message_obj = NS(raw_message={'post_type': kind})
            await self.send(e)
        self.assertFalse(engine.state['users'])
        e = event('主动消息 关')
        self.assertEqual(len(await self.send(e)), 1)
        await self.send(event())
        await self.mod.reply(event(), NS(completion_text='reply'))
        self.assertFalse(engine.state['users'][e.unified_msg_origin]['buffer'])
        self.assertEqual(len(await self.send(event('/proactive on'))), 1)
        await self.send(event())
        await self.send(event(account='10002'))
        self.assertEqual(len(engine.state['users'][e.unified_msg_origin]['buffer']), 1)

    async def test_disabled_registered_plugin_has_priority(self):
        self.registry.append(NS(name=PLUGIN_NAME, activated=False, star_cls=None))
        self.assertTrue((await self.mod.status())['blocked'])
        self.assertFalse((await self.mod.save({'enabled': True}))['success'])
        self.assertIsNone(self.mod.service)
        self.assertFalse(self.mod.file.exists())

    async def test_author_qualified_plugin_id(self):
        self.ctx.get_registered_star = lambda name: NS(plugin_id='rongsu/' + name)
        self.assertTrue((await self.mod.status())['blocked'])

    async def test_production_greeting_conflict(self):
        other = 'astrbot_plugin_proactive_greeting'
        engine = await self.enable()
        self.registry.append(NS(name=other, activated=False))
        await self.mod.plugin_loaded(self.registry[-1])
        self.assertTrue(engine._stopped)
        self.assertFalse((await self.mod.save({'enabled': True}))['success'])
        self.registry.clear()
        folder = self.plugins / 'renamed-greeting'
        folder.mkdir()
        (folder / 'metadata.yaml').write_text('name: ' + other, 'utf8')
        self.assertTrue((await self.mod.status())['blocked'])
        self.assertFalse((await self.mod.save({'enabled': True}))['success'])
        self.assertIsNone(self.mod.service)

    async def test_distinct_plugin_not_a_conflict(self):
        self.registry.append(NS(name='astrbot_plugin_proactive_greeting_helper'))
        self.assertFalse((await self.mod.status())['blocked'])

    async def test_scheduler_can_stop_itself_without_deadlock(self):
        engine = await self.enable()
        engine._task.cancel()
        await asyncio.gather(engine._task, return_exceptions=True)
        self.registry.append(NS(name=PLUGIN_NAME))
        task = engine._task = asyncio.create_task(engine._loop())
        await asyncio.wait_for(task, timeout=2)
        self.assertIsNone(self.mod.service)
        self.assertFalse(self.mod.config['enabled'])

    async def test_renamed_plugin_stops_running_copy_and_persists_off(self):
        engine = await self.enable()
        task = engine._task
        alt = self.plugins / 'renamed'
        alt.mkdir()
        manifest = alt / 'metadata.yml'
        manifest.write_text(f'name: "{PLUGIN_NAME}"\n', 'utf8')
        self.assertEqual(await self.send(event('/proactive on')), [])
        self.assertTrue(task.done())
        self.assertFalse(json.loads(self.mod.file.read_text('utf8'))['enabled'])
        manifest.write_text('name: unrelated\n', 'utf8')
        self.assertFalse((await self.mod.status())['blocked'])
        self.assertIsNone(self.mod.service)
        await self.enable()

    async def test_load_hook_and_stale_tool(self):
        engine = await self.enable()
        e = event()
        await self.send(e)
        original = Tools([NS(name='other')])
        req = NS(func_tool=original)
        with patch.dict(sys.modules, {'astrbot.api': NS(FunctionTool=NS, ToolSet=Tools)}):
            await self.mod.request(e, req)
        self.assertEqual(len(original.tools), 1)
        self.assertEqual(tuple(t.name for t in req.func_tool.tools[1:]), TOOLS)
        tool = req.func_tool.tools[1]
        self.assertIn('note', tool.parameters['properties'])
        await tool.handler(e, note='hello', minutes_later='3000')
        self.assertEqual(len(engine.state['users'][e.unified_msg_origin]['future_msgs']), 1)
        await self.mod.plugin_loaded(NS(name=PLUGIN_NAME))
        self.assertTrue(engine._stopped)
        self.assertIn('未启用', await tool.handler(e, topic='again'))
        self.assertIsNone(self.mod.service)

    async def test_canonical_disk_before_load_and_after_restart(self):
        await self.enable()
        await self.mod.close()
        folder = self.plugins / PLUGIN_NAME
        folder.mkdir()
        (folder/'main.py').write_text('raise RuntimeError()', 'utf8')
        await self.mod.start()
        self.assertTrue((await self.mod.status())['blocked'])
        self.assertIsNone(self.mod.service)

    async def test_unreadable_install_state_fails_closed(self):
        await self.enable()
        with (patch.object(self.mod.install, '_on_disk', side_effect=PermissionError),
              patch.object(proactive, 'logger') as reporter):
            self.assertFalse((await self.mod.save({'enabled':True}))['success'])
            self.assertIsNone(self.mod.service)
            reporter.exception.assert_called()

    async def test_validation_and_key_mask(self):
        for bad in ({'enabled': 'false'}, {'admin': True}, {'default_daily_max': 2},
                    {'slot_morning':'12:10-14:00'}, {'heartflow_window_minutes': -5}):
            self.assertFalse((await self.mod.save(bad))['success'])
        status = await self.mod.save({'search_api_url':'https://example.org', 'search_api_key':'dummy'})
        self.assertEqual(status['config']['search_api_key'], MASK)
        await self.mod.save(status['config'])
        self.assertEqual(self.mod.config['search_api_key'], 'dummy')
        await self.mod.save({'search_api_url':'https://example.net'})
        self.assertEqual(self.mod.config['search_api_key'], '')

    async def ready(self):
        engine = await self.enable()
        e = event()
        await self.send(e)
        user = engine.state['users'][e.unified_msg_origin]
        user['last_activity_ts'] = time.time() - 3600
        engine._provider_id = AsyncMock(return_value='test')
        engine._get_persona = AsyncMock(return_value=('test', 'test'))
        engine._recent_context = AsyncMock(return_value=[])
        engine._llm_json = AsyncMock(return_value={'send':True,'content':'offline'})
        engine._inject_to_history = AsyncMock()
        return engine, user

    async def test_onebot_receipt_and_exact_route(self):
        engine, user = await self.ready()
        await engine._send_job(user['umo'])
        self.client.call_action.assert_awaited_once_with('send_private_msg', self_id=10001,
            user_id=123, message=[{'type':'text','data':{'text':'offline'}}])
        self.assertEqual(user['unanswered_asks'], 1)
        engine._inject_to_history.assert_awaited_once()

    async def test_failed_receipt_never_consumes_quota(self):
        engine, user = await self.ready()
        for response in (None, {}, {'status':'failed','retcode':200}, {'retcode':100,'message_id':1}):
            self.client.call_action.return_value = response
            await engine._send_job(user['umo'])
            self.assertEqual(user.get('unanswered_asks', 0), 0)
        self.client.call_action.side_effect = asyncio.TimeoutError()
        await engine._send_job(user['umo'])
        self.assertEqual(self.client.call_action.await_count, 5)
        engine._inject_to_history.assert_not_awaited()
        self.ctx.send_message.assert_not_awaited()

    async def test_onebot_missing_adapter(self):
        engine, user = await self.ready()
        self.ctx.get_platform_inst.return_value = None
        self.assertFalse(await engine._deliver(user['umo'], user, 'offline'))
        self.client.call_action.assert_not_called()
        self.ctx.send_message.assert_not_called()

    async def test_wrong_bot_online_is_not_a_fallback(self):
        engine, user = await self.ready()
        self.client._wsr_api_clients = {'10002': object()}
        self.assertFalse(await engine._deliver(user['umo'], user, 'offline'))
        self.client.call_action.assert_not_called()

    async def test_install_during_generation(self):
        engine, user = await self.ready()
        async def generate(*args, **kwargs):
            self.registry.append({'name': 'astrbot_plugin_proactive_greeting'})
            return {'send': True, 'content': 'test'}
        engine._llm_json = generate
        await engine._send_job(user['umo'])
        self.assertIsNone(self.mod.service)
        self.client.call_action.assert_not_called()

    async def test_auto_enroll_off_and_explicit_opt_in(self):
        await self.mod.save({'enabled':True, 'auto_enroll':False})
        engine = self.mod.service
        await self.send(event())
        self.assertFalse(engine.state['users'])
        self.assertTrue(await self.send(event('/主动 开启')))
        self.assertTrue(engine.user_enabled(event()))
        await self.send(event('/主动 关闭'))
        self.assertFalse(engine.user_enabled(event()))
        await self.send(event('/主动 测试'))
        self.assertFalse(engine.user_enabled(event()))
        self.client.call_action.assert_not_called()

    async def test_inflight_opt_out(self):
        engine, user = await self.ready()
        async def generate(*args, **kwargs):
            await self.send(event('/主动 关闭'))
            return {'send':True, 'content':'test'}
        engine._llm_json = generate
        await engine._send_job(user['umo'])
        self.client.call_action.assert_not_called()

    async def test_daily_backoff(self):
        engine, user = await self.ready()
        user['daily_max'] = 3
        for streak, quota in enumerate([3, 1, 1, 0, 0]):
            user['streak'] = streak
            self.assertEqual(engine._allowed_asks(user), quota)

    async def test_active_chat_blocks_generation(self):
        engine, user = await self.ready()
        user['last_activity_ts'] = time.time()
        await engine._send_job(user['umo'])
        engine._llm_json.assert_not_called()
        self.client.call_action.assert_not_called()

    async def test_manual_frequency(self):
        engine, user = await self.ready()
        await self.send(event('/主动 三次'))
        self.assertIsNone(user['daily_max'])
        engine._llm_json.return_value = {'daily_max': 1}
        await engine._decide_frequency(user['umo'])
        self.assertEqual(user['daily_max'], 1)
        self.assertEqual(user['frequency_source'], 'ai')
        self.assertFalse(engine._apply_frequency(user, True))
        self.assertFalse(engine._apply_frequency(user, 9))
        self.client.call_action.assert_not_called()

    async def test_changed_windows_preserve_today_quota(self):
        engine, user = await self.ready()
        now = time.mktime((2026, 12, 17, 7, 0, 0, 0, 0, -1))
        engine._ensure_plan(user, now)
        user['plan']['asks_sent'] = 1
        user['plan']['slots']['morning']['done'] = True
        engine.config['slot_noon'] = '12:15-13:00'
        engine._ensure_plan(user, now)
        self.assertEqual(user['plan']['asks_sent'], 1)
        self.assertTrue(user['plan']['slots']['morning']['done'])
        self.assertTrue(user['plan']['slots']['noon']['skip'])
        user['daily_max'] = 3
        engine._ensure_plan(user, now)
        self.assertFalse(user['plan']['slots']['noon']['skip'])
        self.assertEqual(time.localtime(user['plan']['slots']['noon']['ws']).tm_min, 15)

    async def test_model_diagnostics_not_stored(self):
        engine = await self.enable()
        await self.send(event())
        user = engine.state['users'][event().unified_msg_origin]
        self.ctx.llm_generate = AsyncMock(return_value=NS(completion_text='{"send":false}', reasoning_content='private-test-data'))
        self.assertEqual(await engine._llm_json('offline','internal','internal-test-prompt',u=user), {'send':False})
        self.assertIn('token_stats', user)
        engine._save()
        for value in ('private-test-data', 'internal-test-prompt'):
            self.assertNotIn(value, engine.state_path.read_text('utf8'))
        self.assertNotIn('ai_logs', engine._user_view(user))

    async def test_cleared_during_generation(self):
        engine, user = await self.ready()
        async def generate(*args, **kwargs):
            await self.send(event('/主动 清除'))
            return {'send':True, 'content':'offline'}
        engine._llm_json = generate
        await engine._send_job(user['umo'])
        self.client.call_action.assert_not_called()
        self.assertFalse(engine.state['users'][user['umo']]['buffer'])

    async def test_daily_quota_is_shared(self):
        engine, user = await self.ready()
        engine._ensure_plan(user, time.time())
        user['plan']['asks_sent'] = 1
        await engine._send_job(user['umo'])
        self.client.call_action.assert_not_called()

    async def test_api_routes_lock_together(self):
        routes = {}
        self.ctx.register_web_api = lambda key, func, methods, label: routes.update({key:func})
        self.mod.register_routes('local')
        self.assertEqual(len(routes), 9)
        await self.enable()
        self.registry.append(NS(name='astrbot_plugin_proactive_greeting'))
        with patch.dict(sys.modules, {'quart':NS(jsonify=lambda **kw:kw)}):
            for handler in routes.values():
                self.assertTrue((await handler())['blocked'])
        self.client.call_action.assert_not_called()

    async def test_past_absolute_time_and_negative_delay_are_invalid(self):
        engine = await self.enable()
        now = time.time()
        for text, delay in [('2020-01-01 08:00', ''), ('', '-1'), ('', '1e100')]:
            self.assertIsNone(engine._parse_trigger(text, delay, now))
        self.assertGreater(engine._parse_trigger('00:00', '', now), now)

    async def setup_enroll(self):
        await self.mod.save(dict(enabled=True, auto_enroll=False))
        self.ctx.platform_manager = NS(get_insts=lambda:[self.ctx.get_platform_inst('qq-east')])
        self.client._wsr_api_clients = {'10001':object()}
        self.client.call_action.return_value = [{'user_id':12345678,'nickname':'test'}]
        return dict(platform='qq-east', account='10001', peer='12345678', target='builtin')

    async def test_manual_enroll_only_once(self):
        payload = await self.setup_enroll()
        self.assertEqual((await self.mod.status())['enrollment']['target'], 'builtin')
        self.assertTrue((await self.mod.enroll(payload))['success'])
        user = self.mod.service.state['users']['qq-east:FriendMessage:12345678']
        self.assertTrue(user['enabled'])
        self.assertIsNone(user['daily_max'])
        self.assertTrue(user['frequency_pending'])
        self.assertEqual(user['onebot_id'], '10001')
        user['enabled'] = False
        self.assertFalse((await self.mod.enroll(payload))['success'])
        self.assertFalse(user['enabled'])
        self.client.call_action.assert_awaited_once_with('get_friend_list', self_id=10001)

    async def test_manual_enroll_rejects_invalid_and_nonfriend(self):
        payload = await self.setup_enroll()
        for change in ({'account':'10002'}, {'target':'standalone'}, {'daily_max':True}, {'peer':'10001'}, {'peer':'99999'}, {'peer':'1:GroupMessage:2'}):
            self.assertFalse((await self.mod.enroll({**payload, **change}))['success'])
        self.assertFalse(self.mod.service.state['users'])

    async def test_friend_selection_and_model_frequency(self):
        payload = await self.setup_enroll()
        self.assertEqual((await self.mod.friends(payload))['friends'], [{'peer':'12345678','name':'test'}])
        self.assertTrue((await self.mod.enroll(payload))['success'])
        self.assertEqual((await self.mod.friends(payload))['friends'], [])
        engine = self.mod.service
        engine._recent_context = AsyncMock(return_value=['用户: 多联系我'])
        engine._provider_id = AsyncMock(return_value='local')
        engine._llm_json = AsyncMock(return_value={'daily_max':3})
        await engine._tick()
        await asyncio.gather(*list(engine._children))
        user = engine.state['users']['qq-east:FriendMessage:12345678']
        self.assertEqual(user['daily_max'], 3)
        self.assertEqual(user['frequency_source'], 'ai')
        self.assertTrue(all(c.args[0] == 'get_friend_list' for c in self.client.call_action.await_args_list))

    async def test_preview_and_migrate_preserves_disabled_and_existing(self):
        await self.setup_enroll()
        from core.greeting_migration import paths
        engine = self.mod.service
        key = 'qq-east:FriendMessage:12345678'
        web = 'webchat:FriendMessage:local'
        engine.state['users'][web] = engine.new_user(web, 'existing')
        u = engine.new_user(key, 'old')
        u.update(enabled=False, off_by='user_cmd', ai_logs=['private'], daily_max=3)
        source, target = paths(self.mod.folder)
        source.parent.mkdir(exist_ok=True)
        original = json.dumps({'users':{key:u,web:engine.new_user(web,'legacy')}})
        source.write_text(original,'utf8')
        info = await self.mod.migrate(preview=True)
        self.assertEqual((info['existing'],info['add']), (1,1))
        self.assertNotIn('private', str(info))
        payload = dict(stamp=info['stamp'],accounts={'qq-east':'10001'})
        self.assertFalse((await self.mod.migrate(dict(payload,stamp='other')))['success'])
        self.assertFalse((await self.mod.migrate(dict(payload,accounts={'qq-east':'10002'})))['success'])
        self.assertTrue((await self.mod.migrate(payload))['success'])
        users = json.loads(target.read_text('utf8'))['users']
        self.assertEqual(users[web]['name'], 'existing')
        self.assertFalse(users[key]['enabled'])
        self.assertNotIn('ai_logs',users[key])
        self.assertEqual(users[key]['onebot_id'],'10001')
        self.assertFalse((await self.mod.migrate(payload))['success'])
        self.assertEqual(source.read_text('utf8'), original)
        self.assertEqual(len(list(target.parent.glob('pre-migration-*/previous.json'))),1)

    async def test_manual_enroll_race_with_install(self):
        payload = await self.setup_enroll()
        async def lookup(*args, **kwargs):
            self.registry.append(NS(name=PLUGIN_NAME))
            return [{'user_id':12345678}]
        self.client.call_action.side_effect = lookup
        self.assertFalse((await self.mod.enroll(payload))['success'])
        self.assertIsNone(self.mod.service)

    async def test_edit_rechecks_duplicate_notes_and_pending_limit(self):
        engine, u = await self.ready()
        ts = time.mktime((2035, 1, 2, 1, 0, 0, 0, 0, -1))
        first, second, third, fourth = [engine._make_plan(u, ts+i*3600, str(i), check=False)[0] for i in range(4)]
        fourth['skip'] = True
        async def adjust(fm, **changes):
            return [s async for s in engine.heartflow_adjust(event(), message_id=fm['id'], **changes)]
        await adjust(second, note=first['note'])
        self.assertEqual(second['note'], '1')
        await adjust(fourth, trigger_time='2035-01-03 01:00')
        self.assertTrue(fourth['skip'])
        await adjust(third, trigger_time='invalid', note='do not change')
        self.assertEqual(third['note'], '2')

    async def test_queued_plan_rescheduled_before_worker_starts(self):
        engine, u = await self.ready()
        fm, _ = engine._make_plan(u, time.time()+3600, 'later', check=False)
        await engine._wrap_heartflow(u['umo'], fm)
        engine._llm_json.assert_not_called()
        self.assertFalse(fm['skip'] or fm['done'])

    async def test_invalid_summary_preserves_buffer_and_topics(self):
        engine, u = await self.ready()
        await self.send(event('second'))
        await self.send(event('third'))
        u['topics'] = [{'id':'valid','desc':'topic','expire_ts':time.time()+3600}]
        engine._llm_json.return_value = {'clear_all_topics':'false'}
        await engine._summarize(u['umo'])
        self.assertEqual(len(u['buffer']), 3)
        self.assertEqual(len(u['topics']), 1)

    async def test_reschedule_after_failure_keeps_attempted_slot_skipped(self):
        engine, u = await self.ready()
        now = time.time()
        engine._ensure_plan(u, now)
        slot = u['plan']['slots']['morning']
        slot.update(t=now-10, ws=now-15, we=now+1800, end=now+1800, skip=False)
        self.client.call_action.return_value = None
        await engine._send_job(u['umo'], slot)
        self.assertTrue(slot['skip'] and slot['attempted'])
        u['daily_max'] = 3
        engine._ensure_plan(u, now)
        self.assertTrue(u['plan']['slots']['morning']['skip'])
