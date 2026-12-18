"""One-way import of the original proactive_greeting state. No network or model access."""
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path


def paths(folder):
    folder = Path(folder)
    return folder.parent.parent / 'astrbot_plugin_proactive_greeting' / 'state.json', folder / 'state.json'


def _state(raw):
    state = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(state, dict) or not isinstance(state.get('users'), dict):
        raise ValueError('状态文件格式异常，已停止迁移')
    return state


def read_source(folder):
    source, _ = paths(folder)
    if source.is_symlink() or source.parent.is_symlink() or not source.is_file():
        raise ValueError('未发现独立主动陪伴的持久化数据')
    return source.read_bytes()


def preview(raw, current):
    users = _state(raw)['users']
    keys = sorted(users.keys() - current['users'].keys())
    platforms = set()
    webchat = summaries = plans = 0
    for key in keys:
        row = users[key]
        parts = key.split(':', 2)
        if (not isinstance(row, dict) or row.get('umo') != key or len(parts) != 3
                or not parts[0] or parts[1] != 'FriendMessage' or not parts[2]
                or not isinstance(row.get('enabled'), bool)):
            raise ValueError('存在格式异常的私聊记录，已停止迁移')
        if parts[0] == 'webchat':
            webchat += 1
        elif re.fullmatch(r'[1-9][0-9]{4,11}', parts[2]):
            platforms.add(parts[0])
        else:
            raise ValueError('发现未识别的平台或 QQ 号，请检查旧数据')
        summaries += len(row.get('summaries', []))
        plans += sum(not m.get('done') and not m.get('skip') for m in row.get('future_msgs', []))
    digest = hashlib.sha256(raw + b'\0' + json.dumps(keys).encode()).hexdigest()
    return dict(success=True, available=bool(keys), users=len(users), existing=len(users)-len(keys),
                add=len(keys), summaries=summaries, plans=plans, platforms=sorted(platforms),
                webchat=webchat, stamp=digest, reason='' if keys else '没有可新增的用户，已有记录会保留')


def merge(raw, current, stamp, accounts, config):
    info = preview(raw, current)
    if not info['available'] or stamp != info['stamp']:
        raise ValueError('来源或用户列表已变化，请重新预览')
    if not isinstance(accounts, dict) or set(accounts) != set(info['platforms']):
        raise ValueError('请为每个来源平台选择对应机器人')
    legacy = _state(raw)
    users = dict(current['users'])
    for key, user in legacy['users'].items():
        if key in users:
            continue
        platform, _, peer = key.split(':', 2)
        if platform != 'webchat':
            account = accounts[platform]
            if (not isinstance(account, str) or not re.fullmatch(r'[1-9][0-9]{4,11}', account)
                    or account == peer or str(user.get('onebot_id') or account) != account):
                raise ValueError('账号绑定冲突，未导入任何用户')
            user['onebot_id'] = account
        for name in ('ai_logs', '_bc_retry', '_pending_seed', '_seed_retry', 'broadcast', '_pending_broadcast'):
            user.pop(name, None)
        if user.get('daily_max') not in (1, 3):
            user['daily_max'] = None
        user['frequency_source'] = 'legacy' if user.get('daily_max') else 'default'
        for item in user.get('future_msgs', []):
            if not item.get('done') and item.get('fire_ts', item.get('trigger_ts', 0)) <= time.time():
                item['skip'] = True
        plan = user.get('plan') or {}
        if plan.get('date') == datetime.now().strftime('%Y-%m-%d'):
            for item in plan.get('slots', {}).values():
                if not item.get('done') and item.get('t', 0) <= time.time():
                    item.update(skip=True, attempted=True)
            # Keep today's chosen times and consumed quota across the first scheduler tick.
            streak = int(user.get('streak', 0))
            base = config['default_daily_max']
            allowed = 0 if streak >= 3 else 1 if streak else (user.get('daily_max') or base)
            plan['settings'] = {k:config[k] for k in ('slot_morning','slot_noon','slot_evening')}
            plan['settings'].update(allowed=allowed, daily_max=user['daily_max'], default_daily_max=base)
        users[key] = user
    merged = dict(current, users=users)
    if not current['users'] and not current.get('token_stats') and isinstance(legacy.get('token_stats'), dict):
        merged['token_stats'] = legacy['token_stats']
    return merged


def commit(folder, current, merged, raw):
    """Back up both states and atomically publish only the destination."""
    folder = Path(folder)
    _, target = paths(folder)
    if target.is_symlink() or folder.is_symlink():
        raise ValueError('迁移目录异常')
    folder.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix='pre-migration-', dir=folder))
    for name, content in [('source.json',raw), ('previous.json',json.dumps(current, ensure_ascii=False).encode())]:
        (backup/name).write_bytes(content)
        if (backup/name).read_bytes() != content:
            raise OSError('备份校验失败')
    stage = backup/'staged.json'
    stage.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding='utf8')
    stage.chmod(0o600)
    if _state(stage.read_bytes()) != merged:
        raise ValueError('数据校验失败')
    os.replace(stage, target)
    return backup.name
