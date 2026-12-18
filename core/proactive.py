"""Own one optional proactive chat service, never a second AstrBot Star."""
import asyncio
import json
import logging
import re
import time
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .greeting import Greeting, _is_private_event
from . import greeting_migration as migration

log = logging.getLogger(__name__)
PLUGIN_NAME = 'astrbot_plugin_proactive_chat'
SCHEMA = json.loads(Path(__file__).with_name('greeting_schema.json').read_text('utf8'))
DEFAULTS = {key: spec['default'] for key, spec in SCHEMA.items()}
MASK = '********'
STANDALONE = frozenset({PLUGIN_NAME, 'astrbot_plugin_proactive_greeting'})
CONFLICT = '检测到独立版「主动消息」或「主动陪伴」，内置版已锁定。移除独立版后可手动开启。'
UNKNOWN = '暂时无法确认独立插件的安装状态，内置版已暂停。请检查插件目录后刷新。'
COMMAND = re.compile(r'[/／]?(?:proactive|主动消息|主动陪伴|主动)(?:\s+(\S+))?', re.I)
TOOLS = tuple('heartflow_' + k for k in ('schedule', 'list', 'adjust', 'note', 'toggle', 'frequency'))
ROUTES = {'overview':'用户总览', 'user_toggle':'用户开关', 'user_freq':'问候频率',
          'user_clear':'清除用户记录', 'user_test':'测试问候', 'plan_delete':'删除计划',
          'plan_update':'更新计划', 'search_test':'搜索测试', 'chat_history':'私聊历史'}


def matches(metadata):
    for name in ('name', 'root_dir_name', 'plugin_id'):
        value = metadata.get(name) if isinstance(metadata, dict) else getattr(metadata, name, '')
        if str(value).strip().casefold().rsplit('/', 1)[-1] in STANDALONE:
            return True
    return False


class Installation:
    """Only inspect this AstrBot instance's plugin root. Never import sibling code."""

    def __init__(self, context, root):
        self.context = context
        self.root = Path(root)
        self.cache = {}

    def _on_disk(self):
        # The directory can be renamed, or the plugin disabled / not yet imported.
        for folder in self.root.iterdir():
            if not folder.is_dir():
                continue
            canonical = folder.name.casefold() in STANDALONE
            if canonical and (folder / 'main.py').is_file():
                return True
            for filename in ('metadata.yaml', 'metadata.yml'):
                path = folder / filename
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                if canonical:
                    return True
                stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                if self.cache.get(path, (None,))[0] != stamp:
                    try:
                        doc = yaml.safe_load(path.read_text('utf-8-sig'))
                        hit = isinstance(doc, dict) and matches(doc)
                    except (yaml.YAMLError, UnicodeError):
                        # A broken unrelated manifest must not disable the whole host.
                        continue
                    self.cache[path] = stamp, hit
                if self.cache[path][1]:
                    return True
        return False

    async def reason(self):
        try:
            registered = getattr(self.context, 'get_registered_star', None)
            if registered and any(matches(registered(name)) for name in STANDALONE):
                return CONFLICT
            getter = getattr(self.context, 'get_all_stars', None)
            if getter and any(matches(m) for m in getter()):
                return CONFLICT
            if await asyncio.to_thread(self._on_disk):
                return CONFLICT
            if getter and any(matches(m) for m in getter()):
                return CONFLICT
        except Exception:
            log.exception('主动消息插件安装状态检查失败')
            return UNKNOWN
        return ''


def validate(current, update):
    if not isinstance(update, dict) or update.keys() - SCHEMA.keys():
        raise ValueError('主动消息配置包含未知字段或格式错误')
    result = {**current, **update}
    for key, spec in SCHEMA.items():
        val = result[key]
        label = spec['description']
        if type(val) is not type(spec['default']):
            raise ValueError(f'{label}格式错误')
        if spec['type'] == 'int':
            lower = 10 if key == 'heartflow_window_minutes' else 1
            upper = {'heartflow_window_minutes': 1440, 'same_msg_hours': 720,
                     'search_count': 50, 'max_message_length': 4096,
                     'extract_buffer_limit': 100, 'max_summaries': 1000}.get(key, 100000)
            if not lower <= val <= upper:
                raise ValueError(f'{label}应在 {lower} 到 {upper} 之间')
        if 'options' in spec and val not in spec['options']:
            raise ValueError(f'{label}选项无效')
    end = 0
    for slot in ('slot_morning', 'slot_noon', 'slot_evening'):
        text = result[slot].strip()
        match = re.fullmatch(r'([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)', text)
        if not match:
            raise ValueError('请按 HH:MM-HH:MM 填写发送时段')
        a,b,c,d = map(int, match.groups())
        start, finish = a*60+b, c*60+d
        if start < end or finish <= start:
            raise ValueError('发送时段需按早、中、晚排列且不能重叠，结束须晚于开始')
        end = finish
        result[slot] = text
    url = result['search_api_url'].strip()
    result['search_api_url'] = url
    target = urlsplit(url)
    if url and (target.scheme not in ('http', 'https') or not target.hostname or target.username is not None):
        raise ValueError('搜索接口地址需要包含 http:// 或 https:// 和主机名')
    if update.get('search_api_key', MASK) == MASK:
        result['search_api_key'] = current['search_api_key'] if url == current['search_api_url'] else ''
    if result['search_api_key'] and not url:
        raise ValueError('请先设置搜索接口地址')
    return result


class ProactiveModule:
    def __init__(self, context, data_dir, plugins_dir, owner):
        self.context = context
        self.owner = owner
        self.install = Installation(context, plugins_dir)
        self.folder = Path(data_dir) / 'proactive_greeting'
        self.file = self.folder / 'settings.json'
        self.config = dict(DEFAULTS)
        self.service = None
        self.reason = ''
        self._lock = asyncio.Lock()
        self._closed = True

    def _write(self, config):
        self.folder.mkdir(parents=True, exist_ok=True)
        temp = self.file.with_suffix('.tmp')
        temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), 'utf8')
        temp.replace(self.file)

    async def start(self):
        async with self._lock:
            self._closed = False
            if self.file.is_file():
                try:
                    stored = json.loads(self.file.read_text('utf8'))
                    self.config = validate({**DEFAULTS, **stored}, stored)
                except Exception:
                    log.exception('主动消息设置读取失败，内置版保持关闭')
                    self.config = dict(DEFAULTS)
            await self._refresh()

    async def _stop(self):
        old, self.service = self.service, None
        if old is not None:
            await old.terminate()

    async def close(self):
        async with self._lock:
            self._closed = True
            await self._stop()

    async def _refresh(self, installed=False):
        # Caller owns _lock. Always revoke before persisting or awaiting other work.
        self.reason = CONFLICT if installed else await self.install.reason()
        if self.reason or self._closed:
            await self._stop()
            if self.reason and self.config['enabled']:
                self.config = {**self.config, 'enabled': False}
                try:
                    self._write(self.config)
                except OSError:
                    log.exception('主动消息已暂停，关闭状态持久化失败')
            return
        if not self.config['enabled']:
            await self._stop()
        elif self.service is None:
            engine = Greeting(self.context, self.config, self.folder, self.allowed)
            await engine.initialize()
            self.service = engine

    async def plugin_loaded(self, metadata):
        if matches(metadata):
            async with self._lock:
                await self._refresh(installed=True)

    async def allowed(self, engine):
        if engine is None or self.service is not engine or self._closed:
            return False
        async with self._lock:
            if self.service is not engine or self._closed:
                return False
            await self._refresh()
            return self.service is engine

    def _onebot_status(self):
        """Read adapter state only. Do not log in, ping or send probes."""
        try:
            adapters = [p for p in self.context.platform_manager.get_insts()
                        if p.meta().name == 'aiocqhttp']
            sockets = [getattr(p.get_client(), '_wsr_api_clients', None) for p in adapters]
            known = all(isinstance(s, dict) for s in sockets)
            return {'instances': len(adapters), 'connections': sum(map(len, sockets)) if known else None}
        except Exception:
            return {'instances': None, 'connections': None}

    def _enrollment_owner(self):
        if self._closed:
            return '', None
        if not self.reason:
            owner = self.service
            if owner and owner._task and not owner._task.done():
                return 'builtin', owner
        elif self.reason == CONFLICT:
            # The installed companion owns its users and its scheduler. Only support
            # the version whose state schema and save protocol we have verified.
            lookup = getattr(self.context, 'get_registered_star', None)
            meta = lookup('astrbot_plugin_proactive_greeting') if lookup else None
            owner = getattr(meta, 'star_cls', None)
            if (getattr(meta, 'activated', False) and owner
                    and str(getattr(meta, 'version', '')).lstrip('vV') == '2.5.8'
                    and type(owner).__name__ == 'ProactiveGreetingPlugin'
                    and owner.config.get('master_switch', True) and owner._task
                    and not owner._task.done() and isinstance(owner.state.get('users'), dict)):
                return 'standalone', owner
        return '', None

    def _enrollment_bots(self, target):
        clients = {}
        if not target:
            return clients
        manager = getattr(self.context, 'platform_manager', None)
        for adapter in manager.get_insts() if manager else ():
            meta = adapter.meta()
            if meta.name != 'aiocqhttp' or not meta.id or ':' in meta.id:
                continue
            client = adapter.get_client()
            accounts = getattr(client, '_wsr_api_clients', None)
            if not isinstance(accounts, dict) or (target == 'standalone' and len(accounts) != 1):
                continue
            for account in accounts:
                if re.fullmatch(r'[1-9][0-9]{4,11}', str(account)):
                    clients[meta.id, str(account)] = client
        return clients

    def _enrollment_status(self):
        try:
            target, _ = self._enrollment_owner()
            bots = [dict(platform=p, account=a) for p,a in self._enrollment_bots(target or ('builtin' if not self.reason else ''))]
            return dict(target=target, bots=bots, reason='' if bots else '暂无可用的在线 OneBot 账号')
        except Exception:
            return dict(target='', bots=[], reason='无法读取主动陪伴或机器人连接状态')

    async def migrate(self, data=None, *, preview=False):
        async with self._lock:
            await self._refresh()
            if self.reason or self._closed:
                return dict(success=False, error=self.reason or '插件已停止')
            try:
                raw = migration.read_source(self.folder)
                target = self.folder/'state.json'
                if self.service:
                    current = self.service.state
                elif target.is_file():
                    current = migration._state(target.read_bytes())
                elif target.with_suffix('.bak').exists():
                    raise ValueError('发现未恢复的内置版备份，请先恢复')
                else:
                    current = {'users': {}}
                if preview:
                    return migration.preview(raw, current)
                if not isinstance(data, dict) or not isinstance(data.get('accounts'), dict):
                    raise ValueError('请重新预览并选择机器人')
                accounts = data['accounts']
                bots = self._enrollment_bots('builtin')
                if any((p, a) not in bots for p,a in accounts.items()):
                    raise ValueError('请选择来源平台当前在线的机器人')
                merged = migration.merge(raw, current, data.get('stamp'), accounts, self.config)
                added = len(merged['users']) - len(current['users'])
                migration.commit(self.folder, current, merged, raw)
                if self.service:
                    self.service.state = merged
                return dict(success=True, message=f'已备份并导入 {added} 位用户，原有记录和开关保持不变')
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                reason = str(exc) if type(exc) is ValueError else '数据读取或校验失败，请检查文件及权限'
                if preview:
                    return dict(success=True, available=False, reason=reason)
                return dict(success=False, error=reason)

    async def friends(self, data):
        if not isinstance(data, dict) or not all(isinstance(data.get(k),str) for k in ('platform','account','target')):
            return dict(success=False, error='请选择机器人')
        key = data['platform'], data['account']
        async with self._lock:
            await self._refresh()
            target, owner = self._enrollment_owner()
            client = self._enrollment_bots(target).get(key)
            if not client or target != data['target']:
                return dict(success=False, error='机器人未连接或插件状态已改变')
        try:
            rows = await asyncio.wait_for(client.call_action('get_friend_list', self_id=int(key[1])), 10)
            if isinstance(rows, dict) and rows.get('status') == 'ok' and rows.get('retcode') == 0:
                rows = rows.get('data')
            if not isinstance(rows, list):
                raise ValueError()
            async with self._lock:
                await self._refresh()
                if self._enrollment_owner()[1] is not owner or self._enrollment_bots(target).get(key) is not client:
                    raise ValueError()
                options = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    peer = str(row.get('user_id'))
                    if peer != key[1] and re.fullmatch(r'[1-9][0-9]{4,11}',peer) and f'{key[0]}:FriendMessage:{peer}' not in owner.state['users']:
                        options.append(dict(peer=peer, name=str(row.get('nickname') or peer)[:64]))
                return dict(success=True, friends=options)
        except Exception:
            return dict(success=False, error='无法获取好友列表，请刷新后重试')

    async def enroll(self, data):
        def fail(message):
            return dict(success=False, error=message)

        if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ('target','platform','account','peer')):
            return fail('请选择在线机器人并填写好友 QQ 号')
        platform, account, peer = data['platform'], data['account'], data['peer'].strip()
        if not re.fullmatch(r'[1-9][0-9]{4,11}', peer) or peer == account:
            return fail('请填写 5 至 12 位好友 QQ 号，不能是机器人自己')
        if 'daily_max' in data:
            return fail('问候频率已改为子 AI 自动判断，请刷新页面后重试')
        umo = f'{platform}:FriendMessage:{peer}'
        async with self._lock:
            await self._refresh()
            target, owner = self._enrollment_owner()
            if not owner or target != data['target']:
                return fail('主动陪伴未开启或已切换，请刷新页面')
            client = self._enrollment_bots(target).get((platform, account))
            if not client:
                return fail('该机器人当前不可用，请刷新后重试')
            if umo in owner.state['users']:
                return fail('该好友已有记录，请在对应插件的用户管理中调整开关')
        try:
            friends = await asyncio.wait_for(client.call_action('get_friend_list', self_id=int(account)), 10)
            if isinstance(friends, dict) and friends.get('status') == 'ok' and friends.get('retcode') == 0:
                friends = friends.get('data')
            if not isinstance(friends, list):
                return fail('未取得好友列表，请检查 OneBot 连接')
            friend = next((f for f in friends if isinstance(f, dict) and str(f.get('user_id')) == peer), None)
            if not friend:
                return fail('该 QQ 不在所选机器人的好友列表中')
            name = str(friend.get('nickname') or peer)[:64]
            del friends, friend
        except Exception:
            return fail('好友校验失败，请检查 OneBot 连接后重试')
        async with self._lock:
            await self._refresh()
            active, current = self._enrollment_owner()
            if current is not owner or active != target or self._enrollment_bots(target).get((platform,account)) is not client:
                return fail('机器人连接或主动陪伴发生变化，请刷新后重试')
            users = owner.state['users']
            if umo in users:
                return fail('该好友已存在，未覆盖原设置')
            user = Greeting.new_user(umo, name)
            user.update(onebot_id=account, last_activity_ts=time.time())
            if target == 'builtin':
                user['frequency_pending'] = True
            users[umo] = user
            try:
                # Use the active plugin's synchronous writer, never edit its JSON externally.
                owner._save()
                saved = json.loads(owner.state_path.read_text('utf8'))['users'].get(umo)
                if saved != user:
                    raise OSError('missing enrollment')
            except Exception:
                users.pop(umo, None)
                return fail('未确认保存成功，请刷新并检查数据目录')
            label = '独立主动陪伴' if target == 'standalone' else '内置主动消息'
            return dict(success=True, message=f'已在{label}添加并启用 {peer}，频率由子 AI 判断')

    def _status(self):
        public = dict(self.config)
        if public['search_api_key']:
            public['search_api_key'] = MASK
        service = self.service
        return dict(success=True, blocked=bool(self.reason), reason=self.reason,
                    enabled=public['enabled'], config=public, schema=SCHEMA, onebot=self._onebot_status(),
                    enrollment=self._enrollment_status(),
                    running=bool(service and service._task and not service._task.done()),
                    users=len(service.state['users']) if service else 0)

    async def status(self):
        async with self._lock:
            await self._refresh()
            return self._status()

    async def save(self, update):
        async with self._lock:
            await self._refresh()
            if self._closed or self.reason:
                return dict(success=False, blocked=True, error=self.reason or '主插件已停止')
            try:
                config = validate(self.config, update)
                self._write(config)
            except ValueError as exc:
                return dict(success=False, error=str(exc))
            except OSError:
                return dict(success=False, error='保存主动消息设置失败，请检查数据目录权限')
            await self._stop()
            self.config = config
            await self._refresh()
            if self.reason:
                return dict(success=False, blocked=True, error=self.reason)
            return self._status()

    def register_routes(self, prefix):
        for key, label in ROUTES.items():
            async def handler(action=key):
                from quart import jsonify
                engine = self.service
                if not await self.allowed(engine):
                    return jsonify(success=False, blocked=bool(self.reason), error=self.reason or '请先启用主动陪伴')
                return await getattr(engine, 'api_' + action)()
            handler.__name__ = 'proactive_' + key
            self.context.register_web_api(f'/{prefix}/proactive_{key}', handler,
                                          ['GET' if key == 'overview' else 'POST'], label)

    async def private(self, event):
        engine = self.service
        if engine is None or not _is_private_event(event) or not await self.allowed(engine):
            return
        # Don't register the independent plugin's global commands or tools.
        match = COMMAND.fullmatch((event.message_str or '').strip())
        if match:
            action = (match[1] or '状态').lower()
            action = {'开':'开启', '关':'关闭', 'status':'状态', 'test':'测试'}.get(action, action)
            async for result in engine.zhudong(event, action):
                if not await self.allowed(engine):
                    return
                event.stop_event()
                yield result
        else:
            await engine.on_any_message(event)

    async def reply(self, event, response):
        engine = self.service
        if engine and engine.user_enabled(event) and await self.allowed(engine):
            await engine.on_llm_resp(event, response)

    async def request(self, event, req):
        engine = self.service
        if not engine or not engine.user_enabled(event) or not await self.allowed(engine):
            return
        await engine.on_llm_request_inject(event, req)
        if not self.config['heartflow_tools_enabled'] or self.service is not engine:
            return
        from astrbot.api import FunctionTool, ToolSet
        # Clone only the request's list. Never register globally or mutate persona defaults.
        previous = getattr(req, 'func_tool', None)
        tools = ToolSet(tools=list(previous.tools) if previous else [])
        for name in TOOLS:
            if any(t.name == name for t in tools.tools):
                continue
            doc = getattr(engine, name).__doc__ or name
            desc, _, params = doc.partition('Args:')
            properties = {key: {'type': 'string', 'description': label.strip()}
                          for key, label in re.findall(r'(\w+)\(string\): ([^\n]+)', params)}
            tools.add_tool(FunctionTool(name=name, description=desc.strip(),
                parameters={'type': 'object', 'properties': properties},
                handler=partial(self._invoke, engine, name), handler_module_path=self.owner))
        req.func_tool = tools

    async def _invoke(self, engine, name, event, **args):
        if not await self.allowed(engine) or not engine.user_enabled(event):
            return '内置主动消息未启用'
        replies = []
        async for result in getattr(engine, name)(event, **args):
            replies.append(result.get_plain_text() if hasattr(result, 'get_plain_text') else str(result))
        return '\n'.join(replies)
