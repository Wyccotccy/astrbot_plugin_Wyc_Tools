"""Embedded proactive greeting v2.5.8. Registration belongs to the host plugin."""
from __future__ import annotations

import asyncio
import difflib
import inspect
import json
import random
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp

try:
    from astrbot.api import logger
    from astrbot.api.event import AstrMessageEvent, MessageChain
    from astrbot.api.provider import LLMResponse, ProviderRequest
    from astrbot.api.star import Context
    from astrbot.core.agent.message import TextPart
except ModuleNotFoundError as exc:
    if exc.name != 'astrbot':
        raise
    import logging
    logger = logging.getLogger(__name__)
    TextPart = MessageChain = None


async def _read_payload():
    from quart import request
    data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def json_response(data):
    from quart import jsonify
    return jsonify(data)


def error_response(message):
    return json_response({'success': False, 'error': message})


def _is_private_event(event):
    """Ignore group events, OneBot requests/notices, and self echoes."""
    try:
        platform, kind, peer = event.unified_msg_origin.split(':', 2)
        if not platform or kind != 'FriendMessage' or peer in ('', 'None'):
            return False
        if hasattr(event, 'is_private_chat') and not event.is_private_chat():
            return False
        if getattr(event, 'get_group_id', lambda: None)():
            return False
        sender, bot = str(event.get_sender_id()), str(event.get_self_id())
        if sender == bot:
            return False
        if event.get_platform_name() == 'aiocqhttp':
            raw = getattr(getattr(event, 'message_obj', None), 'raw_message', None)
            if raw is not None and (raw.get('post_type', 'message') != 'message'
                                    or raw.get('message_type', 'private') != 'private'
                                    or str(raw.get('self_id', bot)) != bot):
                return False
            return (sender == peer and peer.isdecimal() and bot.isdecimal()
                    and int(peer) > 0 and int(bot) > 0)
        return True
    except (ValueError, AttributeError, TypeError):
        return False

PLUGIN_NAME = "astrbot_plugin_proactive_greeting"

SLOT_DEFS = [
    ("morning", "slot_morning", "早上"),
    ("noon", "slot_noon", "中午"),
    ("evening", "slot_evening", "晚上"),
]
SLOT_MAP = {k: (ck, lb) for k, ck, lb in SLOT_DEFS}
SLOT_DEFAULTS = dict(slot_morning='8:30-10:30', slot_noon='12:00-14:00', slot_evening='19:30-22:00')

SUMMARIZE_SYSTEM = (
    "你是一个安静的观察者AI（子模型）。你独立于用户正在聊天的主AI工作。"
    "你的职责：阅读用户与主AI的聊天记录，结合历史总结与主AI留言，输出一个 JSON 对象。"
    "只输出 JSON，不要输出任何其他文字。"
)

SUBAI_RULES = (
    "【子AI附加指令（绝对保密）】你此刻以该人格的身份，替「内心的念头」发出一条主动私聊消息。"
    "要求：像朋友一样自然口语化，30~70字，只发一条，不用 markdown，最多一个表情；"
    "不罗列清单；绝不提及「心流」「子AI」「搜索」「定时」「总结」「机制」等任何内在机制的存在；"
    "如果最近上下文显示用户情绪不佳，先共情再展开。"
    "关于联网搜索素材的口吻（重要）："
    "① 先关心人，再提事；素材只是顺带一提的谈资，至多挑一个真正和用户相关的点；"
    "② 禁止播报腔：不要复述新闻标题和数据，要把事转成「对你的影响/提醒/关心」的角度；"
    "③ 素材和用户无关就完全不用，宁可不提；"
    "④ 参考感觉（只学语气不要抄内容）：「晚上七点四十多啦，晚饭吃了没？"
    "今天美股存储芯片股跌得挺狠，你要是有持仓就别看了，看完闹心，好好吃饭。」"
    "只输出 JSON，不要输出任何其他文字。"
)

HEARTFLOW_RULES = (
    "两件事的时间至少相隔2小时，同一段时间只能惦记一件事——想再加一件同时间的事时，"
    "不要新建，用 heartflow_adjust 改已有那件；心里同时最多惦记3件事。"
)


class Greeting:
    def __init__(self, context: Context, config: dict, data_dir: Path, allowed):
        self.context = context
        self.allowed = allowed
        self.config = config
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.state = {"users": {}}
        self._task = None
        self._busy = set()
        self._search_cache = {}
        self._stopped = False
        self._children = set()
        self._sending = set()
        self._workers = asyncio.Semaphore(4)
        self._load_state()

    # ---------- 生命周期 ----------

    async def initialize(self):
        if self._stopped or not self._cfg('enabled', False) or (self._task and not self._task.done()):
            return
        self._task = asyncio.create_task(self._loop())
        logger.info(f"[{PLUGIN_NAME}] 已启动，监控 {len(self.state['users'])} 个用户")

    async def terminate(self):
        self._stopped = True
        tasks = set(self._children)
        if self._task is not None:
            tasks.add(self._task)
        self._task = None
        # allowed() may revoke the current worker while the controller holds its lock.
        tasks.discard(asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._children.clear()
        self._busy.clear()
        self._sending.clear()
        self._save()

    async def _active(self):
        return bool(not self._stopped and self._cfg('enabled', False)
                    and await self.allowed(self) and not self._stopped)

    def _spawn(self, umo, function, *args, summary=False):
        busy = self._busy if summary else self._sending
        if self._stopped or umo in busy:
            return False
        busy.add(umo)

        async def run():
            async with self._workers:
                if not await self._active():
                    return
                # Use the same Task for conflict checks and timeout cancellation.
                # A child inside wait_for could otherwise try to await its own parent.
                task = asyncio.current_task()
                timer = asyncio.get_running_loop().call_later(240, task.cancel)
                try:
                    await function(umo, *args)
                except Exception:
                    logger.exception('[主动陪伴] 后台任务异常')
                finally:
                    timer.cancel()

        task = asyncio.create_task(run())
        self._children.add(task)

        def cleanup(done):
            self._children.discard(done)
            busy.discard(umo)
            if not done.cancelled() and done.exception():
                logger.warning('[主动陪伴] 后台状态检查失败')

        task.add_done_callback(cleanup)
        return True

    # ---------- 状态存取（原子写 + 备份恢复） ----------

    def _load_state(self):
        for path in (self.state_path, self.state_path.with_suffix(".bak")):
            try:
                if path.exists():
                    self.state = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(self.state, dict) and isinstance(self.state.get('users'), dict):
                        if path != self.state_path:
                            logger.warning(f"[{PLUGIN_NAME}] 主状态损坏，已从备份恢复")
                        return
            except Exception:
                continue
        self.state = {"users": {}}

    def _save(self):
        try:
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            if self.state_path.exists():
                self.state_path.replace(self.state_path.with_suffix(".bak"))
            tmp.replace(self.state_path)
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 保存状态失败: {e}")

    def _cfg(self, key, default=None):
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _ensure_user(self, umo: str, display_name: str = "", *, explicit=False):
        users = self.state["users"]
        if umo in users:
            return users[umo]
        if not explicit and not self._cfg("auto_enroll", True):
            return None
        users[umo] = self.new_user(umo, display_name)
        return users[umo]

    @staticmethod
    def new_user(umo, display_name):
        return {
            "umo": umo,
            "name": display_name or "",
            "enabled": True,
            "summaries": [],
            "topics": [],
            "interests": [],
            "buffer": [],
            "future_msgs": [],
            "heart_notes": [],
            "pending_sync": [],
            "forgot": [],
            "last_user_ts": 0.0,
            "last_activity_ts": 0.0,
            "last_ask_ts": 0.0,
            "streak": 0,
            "daily_max": None,
            "off_by": "",
            "last_summary_ts": 0.0,
            "jealous": False,
            "plan": None,
        }

    def _matches(self, event):
        if self._stopped or not self._cfg('enabled', False) or not _is_private_event(event):
            return False
        u = self.state['users'].get(event.unified_msg_origin, {})
        account = u.get('onebot_id')
        return not account or (event.get_platform_name() == 'aiocqhttp'
                               and str(account) == str(event.get_self_id()))

    def user_enabled(self, event):
        return bool(self._matches(event) and self.state['users'].get(event.unified_msg_origin, {}).get('enabled'))

    def _enroll(self, event, *, explicit=False):
        if not self._matches(event):
            return None
        u = self._ensure_user(event.unified_msg_origin, self._sender_name(event), explicit=explicit)
        if u is not None and event.get_platform_name() == 'aiocqhttp':
            u['onebot_id'] = str(event.get_self_id())
        return u

    def _sender_name(self, event) -> str:
        try:
            return event.get_sender_name() or ""
        except Exception:
            return ""

    _OFF_PAT = re.compile(
        r"(别|不要|不用|停止|关掉|关闭|取消|暂停|烦).{0,8}主动|主动.{0,8}(别|不要|关|停|取消|停止|烦)|不想收到.{0,6}(主动|问候|消息)"
    )
    _ON_PAT = re.compile(
        r"(记得|可以|要|希望|恢复|开启|打开|多).{0,8}主动|欢迎.{0,4}主动|主动.{0,4}(找我|来找我|聊聊)"
    )

    def _match_proactive_off(self, text: str) -> bool:
        return bool(self._OFF_PAT.search(text or ""))

    def _match_proactive_on(self, text: str) -> bool:
        return bool(self._ON_PAT.search(text or "")) and not self._match_proactive_off(text)

    def _is_user_active(self, u, now) -> bool:
        window = int(self._cfg("active_chat_window_minutes", 10)) * 60
        return now - u.get("last_activity_ts", 0) < window

    def _add_heart_note(self, u, text: str):
        u.setdefault("heart_notes", []).append(
            f"[{datetime.now().strftime('%m-%d %H:%M')}] {text}"
        )
        u["heart_notes"] = u["heart_notes"][-30:]

    # ---------- 消息监听（被动，不打扰主流程） ----------

    async def on_any_message(self, event: AstrMessageEvent):
        text = (event.message_str or '').strip()
        if text.startswith(('/', '／')) or re.fullmatch('主动(?:\\s+\\S+)?', text):
            return
        off = self._match_proactive_off(text)
        on = self._match_proactive_on(text)
        u = self._enroll(event, explicit=off or on)
        if u is None:
            return
        if off:
            u.update(enabled=False, off_by='user_cmd')
            self._save()
            return
        if on:
            u.update(enabled=True, off_by='')
        if not u.get('enabled'):
            return
        now = time.time()
        u["name"] = self._sender_name(event) or u.get("name", "")
        if not u.get("jealous") and u.get("streak", 0) >= int(
            self._cfg("jealous_after_days", 2)
        ):
            u["jealous"] = True
            u["jealous_days"] = int(u.get("streak", 0))
            logger.info(f"[{PLUGIN_NAME}] 用户 {u.get('name')} 沉默后回归，将注入吃醋提示")
        u["streak"] = 0
        u["unanswered_asks"] = 0
        u["last_user_ts"] = now
        u["last_activity_ts"] = now
        text = (event.message_str or "").strip()
        if text and not text.startswith("/"):
            u["buffer"].append({"role": "user", "text": text[:500], "ts": now})
            u["buffer"] = u["buffer"][-100:]
        self._save()

    async def on_llm_resp(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self.user_enabled(event):
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if u is None:
            return
        text = (getattr(resp, "completion_text", "") or "").strip()
        if not text:
            return
        now = time.time()
        u["last_activity_ts"] = now
        u["buffer"].append({"role": "bot", "text": text[:500], "ts": now})
        u["buffer"] = u["buffer"][-100:]
        self._save()

    async def on_llm_request_inject(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self.user_enabled(event):
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if not u or not u.get("enabled"):
            return
        parts = []
        # 1) 吃醋（一次性）
        if u.pop("jealous", False):
            days = u.get("jealous_days", 2)
            u.pop("jealous_days", None)
            parts.append(
                f"<proactive_hint>用户已经连续 {max(days, 2)} 天没主动找你说话了，"
                f"这期间你发的问候消息 Ta 都没回，今天 Ta 终于来了。"
                f"回复时可以先带一句小小的委屈或吃醋（比如「怎么现在才来找我」），"
                f"只提一次，别翻旧账，之后正常聊天。</proactive_hint>"
            )
        # 2) 心流注入：让主AI心里惦记着待办的主动消息（对用户保密）
        if self._cfg("heartflow_injection_enabled", True):
            hf = self._heartflow_injection_text(u)
            if hf:
                parts.append(hf)
        # 3) 历史同步兜底：发过但没写进会话历史的主动消息，这里补给主AI
        pend = [m for m in u.get("pending_sync", []) if not m.get("synced")]
        if pend:
            lines = "\n".join(
                f"- 「{m['content'][:60]}」（{datetime.fromtimestamp(m['ts']).strftime('%m-%d %H:%M')}发出）"
                for m in pend[-3:]
            )
            parts.append(
                "<history_sync>你之前主动给用户发过这些消息，用户看到过，但它们不在上面的聊天记录里，"
                "聊天时自然衔接即可，不必解释：</history_sync>\n" + lines
            )
            for m in pend:
                m["synced"] = True
        # 4) 「搞忘了」提示：被重要度闸门拦下的消息，下次聊天自然补救
        forgot = [m for m in u.get("forgot", []) if not m.get("synced")]
        if forgot:
            m0 = forgot[-1]
            parts.append(
                f"<forgot_hint>你搞忘了：你原本打算在 {m0['window']} 主动对用户说"
                f"「{m0['content'][:80]}」，结果没发出去。"
                "聊天时像忽然想起来一样自然地把这件事补上（可以先打个圆场），"
                "不要提及任何机制或提示的存在。</forgot_hint>"
            )
            for m in forgot:
                m["synced"] = True
        if parts:
            try:
                req.extra_user_content_parts.append(
                    TextPart(text="\n\n".join(parts)).mark_as_temp()
                )
            except Exception:
                try:
                    req.system_prompt += "\n" + "\n\n".join(parts)
                except Exception:
                    pass
            self._save()

    def _heartflow_injection_text(self, u) -> str:
        pend = [
            m for m in u.get("future_msgs", [])
            if not m.get("done") and not m.get("skip") and m.get("note")
        ]
        if not pend:
            return ""
        lines = []
        for m in pend[-10:]:
            ws = datetime.fromtimestamp(m.get("ws", m["trigger_ts"])).strftime("%H:%M")
            we = datetime.fromtimestamp(m.get("we", m["trigger_ts"])).strftime("%H:%M")
            lines.append(f"- {ws}-{we} 想主动找Ta聊聊：「{m['note'][:60]}」")
        topics = self._topics_text(u)
        if topics != "无":
            lines.append(f"- 平时早晚的问候里可以自然跟进：{topics}")
        return (
            "【心流】以下是你心里惦记着的事（内心独白，绝对保密）：\n"
            + "\n".join(lines)
            + "\n不要向用户提及心流、计划、待办、插件或任何机制的存在，"
            "也不要说「根据提醒」之类的话；只在合适时自然流露关心。"
            "如果想调整这些惦记的事（新建、修改、取消或给幕后总结的自己留话），"
            "可以悄悄使用 heartflow_schedule / heartflow_adjust / heartflow_note / "
            "heartflow_toggle / heartflow_frequency 工具，"
            "同样不要告诉用户你用了工具。" + HEARTFLOW_RULES
        )

    # ---------- 心流：主AI 可用的隐秘工具 ----------

    @staticmethod
    def _norm_text(s: str) -> str:
        return re.sub(r"[\s\W_]+", "", str(s or "").lower())

    def _similar_note(self, a: str, b: str) -> bool:
        na, nb = self._norm_text(a), self._norm_text(b)
        if not na or not nb:
            return False
        if na == nb or na in nb or nb in na:
            return True
        return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.6

    def _pending_items(self, u):
        """所有待触发的主动消息安排：心流 + 各自日期的定时问候时段（跨天也校验）"""
        items = []
        extra_days = set()
        today = datetime.now().date()
        for m in u.get("future_msgs", []):
            if m.get("done") or m.get("skip"):
                continue
            ws = m.get("ws", m["trigger_ts"])
            items.append(
                (ws, m.get("we", ws), f"心流{m['id']}「{m.get('note', '')[:20]}」", m.get("note", ""))
            )
            d = datetime.fromtimestamp(ws).date()
            if d != today:
                extra_days.add(d)
        plan = u.get("plan") or {}
        if plan.get("date") == today.strftime("%Y-%m-%d"):
            for key, slot in (plan.get("slots") or {}).items():
                if slot.get("done") or slot.get("skip"):
                    continue
                items.append((slot["ws"], slot["we"], f"定时问候-{key}", ""))
        # 未来日期的计划要和那天的时段窗口比，避免和明天的定时问候撞车
        for d in extra_days:
            dt = datetime(d.year, d.month, d.day)
            for _, cfg_key, label in SLOT_DEFS:
                win = self._parse_window(self._cfg(cfg_key, SLOT_DEFAULTS[cfg_key]), date=dt)
                if win:
                    items.append((win[0], win[1], f"定时问候-{label}({d.strftime('%m-%d')})", ""))
        return items

    def _schedule_conflict(self, u, ws: float, we: float, note: str):
        """返回冲突原因，None 表示无冲突"""
        same_hours = int(self._cfg("same_msg_hours", 2)) * 3600
        for ws2, we2, desc, note2 in self._pending_items(u):
            # 1) 时间段重叠：同一时间只能有一条安排，只允许编辑
            if ws < we2 and ws2 < we:
                return (
                    f"❌ 时间段冲突：{desc} 已占用该时段（{datetime.fromtimestamp(ws2).strftime('%H:%M')}"
                    f"-{datetime.fromtimestamp(we2).strftime('%H:%M')}）。"
                    f"同一用户同一时间只能有一个主动消息安排，请用 heartflow_adjust 编辑它，不要新建。"
                )
            # 2) 相同主动消息：2 小时内禁止重复设置
            if note2 and self._similar_note(note, note2) and abs(ws - ws2) < same_hours:
                return (
                    f"❌ {int(self._cfg('same_msg_hours', 2))} 小时内已有一条相同的主动消息（{desc}），"
                    f"禁止重复设置；如需改动请用 heartflow_adjust 编辑那条。"
                )
        return None

    def _parse_trigger(self, trigger_time: str, minutes_later, now):
        delay = str(minutes_later or '').strip()
        if delay not in ('', '0'):
            try:
                minutes = float(delay)
                if not minutes >= 1:
                    return None
                ts = now + int(minutes) * 60
                datetime.fromtimestamp(ts + 86400)
                return ts
            except (ValueError, OverflowError, OSError):
                return None
        s = str(trigger_time or '').strip()
        if not s:
            return None
        d = datetime.fromtimestamp(now)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M"):
            try:
                t = datetime.strptime(s, fmt)
                if fmt == "%H:%M":
                    t = t.replace(year=d.year, month=d.month, day=d.day)
                    if t <= d:
                        t += timedelta(days=1)
                ts = t.timestamp()
                datetime.fromtimestamp(ts + 86400)
                return ts if ts > now else None
            except (ValueError, OverflowError, OSError):
                continue
        return None

    def _edit_plan(self, u, fm, note, trigger, delay='0'):
        """Validate a proposed change without mutating the live job on failure."""
        now = time.time()
        retime = bool(str(trigger or '').strip() or str(delay or '').strip() not in ('', '0'))
        candidate = dict(fm, note=note[:300])
        if retime:
            ts = self._parse_trigger(trigger, delay, now)
            if ts is None:
                return '请填写未来的日期时间、HH:MM 或有效的延迟分钟数'
            end = ts + max(10, int(self._cfg('heartflow_window_minutes', 30))) * 60
            candidate.update(trigger_ts=ts, ws=ts, we=end, fire_ts=random.uniform(ts, end),
                             done=False, skip=False, attempted=False)
        elif fm.get('skip') and fm.get('fire_ts', fm['trigger_ts']) > now:
            candidate['skip'] = False
        if not candidate.get('skip'):
            others = [m for m in u['future_msgs'] if m is not fm and not m.get('done') and not m.get('skip')]
            if len(others) >= 3:
                return '待触发计划已达 3 条，请先删除其他计划'
            err = self._schedule_conflict(dict(u, future_msgs=others), candidate['ws'],
                                          candidate['we'], candidate['note'])
            if err:
                return err
        fm.update(candidate)
        return None

    def _make_plan(self, u, ts, note, search_query="", source="main_ai", check=True):
        """构建并校验一条心流计划；返回 (fm, err)"""
        win_min = max(10, int(self._cfg("heartflow_window_minutes", 30)))
        ws, we = ts, ts + win_min * 60
        if check:
            err = self._schedule_conflict(u, ws, we, str(note or ""))
            if err:
                return None, err
            pend = [m for m in u.get("future_msgs", []) if not m.get("done") and not m.get("skip")]
            if len(pend) >= 3:
                return None, "❌ 该用户已有 3 条待触发的主动消息安排，达到上限；只能编辑已有计划。"
        fm = {
            "id": uuid.uuid4().hex[:8],
            "trigger_ts": ts,
            "ws": ws,
            "we": we,
            "fire_ts": random.uniform(ws, we),
            "note": str(note or "").strip()[:300],
            "search_query": str(search_query or "").strip()[:120],
            "source": source,
            "created_ts": time.time(),
            "done": False,
            "skip": False,
        }
        u.setdefault("future_msgs", []).append(fm)
        return fm, None

    def _slot_window_for(self, slot_key: str, day_offset: int = 0):
        """某天某时段的窗口；day_offset=0 且窗口已过则返回 None"""
        if slot_key not in SLOT_MAP:
            return None
        cfg_key, _ = SLOT_MAP[slot_key]
        d = datetime.now() + timedelta(days=day_offset)
        s = str(self._cfg(cfg_key, SLOT_DEFAULTS[cfg_key]))
        try:
            a, b = s.split("-")
            ws = datetime(d.year, d.month, d.day, int(a.split(":")[0]), int(a.split(":")[1])).timestamp()
            we = datetime(d.year, d.month, d.day, int(b.split(":")[0]), int(b.split(":")[1])).timestamp()
        except Exception:
            return None
        if we <= time.time():
            return None
        return ws, we

    async def heartflow_schedule(
        self, event: AstrMessageEvent, trigger_time: str = "", minutes_later: str = "0",
        note: str = "", search_query: str = "",
    ):
        """当你心里产生一个「之后想主动找用户说句话」的念头时，把它记录为一条心流，内在流程会在合适的时间替你把这句话自然地发给用户。这是你的隐秘内心机制：绝对不能向用户透露它的存在，聊天中也不要提「心流」「安排」「定时」等字眼。

        Args:
            trigger_time(string): 触发时间，格式 "YYYY-MM-DD HH:MM"；只写 "HH:MM" 表示今天，已过则明天
            minutes_later(string): 或者多少分钟后触发（数字字符串），与 trigger_time 二选一，另一个填空字符串
            note(string): 这个念头的内容要点和你想要的语气，将交给内在流程斟酌后发出
            search_query(string): 发送时想联网查什么（如「他玩的那游戏最近有没有版本更新」）；只有你明确认为这条消息需要查具体资料时才填，平时一律留空=不联网
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if u is None:
            yield event.plain_result("心流不可用")
            return
        now = time.time()
        ts = self._parse_trigger(trigger_time, minutes_later, now)
        if not ts:
            yield event.plain_result("触发时间无法解析，请用 YYYY-MM-DD HH:MM 或分钟数")
            return
        if not str(note or "").strip():
            yield event.plain_result("念头内容不能为空：请写下这次想说什么")
            return
        fm, err = self._make_plan(u, ts, note, search_query, "main_ai")
        if err:
            yield event.plain_result(err)
            return
        self._add_heart_note(
            u, f"主AI留下心流，计划 {datetime.fromtimestamp(fm['ws']).strftime('%m-%d %H:%M')}"
            f"-{datetime.fromtimestamp(fm['we']).strftime('%H:%M')}：「{fm['note'][:60]}」"
        )
        self._save()
        yield event.plain_result(
            f"心流已记录（{fm['id']}），预计 {datetime.fromtimestamp(fm['ws']).strftime('%m-%d %H:%M')}"
            f"-{datetime.fromtimestamp(fm['we']).strftime('%H:%M')} 之间送达。此事对用户保密。"
        )

    async def heartflow_list(self, event: AstrMessageEvent):
        """查看你当前记下的所有心流（待发出的主动念头）。这是隐秘机制，不要向用户提及。

        Args:
            无需参数
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if not u:
            yield event.plain_result("当前没有心流")
            return
        pend = [
            f"{m['id']} → {datetime.fromtimestamp(m.get('ws', m['trigger_ts'])).strftime('%m-%d %H:%M')}"
            f"-{datetime.fromtimestamp(m.get('we', m['trigger_ts'])).strftime('%H:%M')}「{m['note'][:50]}」"
            + ("（已跳过）" if m.get("skip") else "")
            for m in u.get("future_msgs", [])
            if not m.get("done")
        ]
        yield event.plain_result("\n".join(pend) or "当前没有心流")

    async def heartflow_adjust(
        self, event: AstrMessageEvent, message_id: str = "", action: str = "修改",
        trigger_time: str = "", minutes_later: str = "0", note: str = "", search_query: str = "__KEEP__",
    ):
        """修改或删除你记下的一条心流。这是隐秘机制，不要向用户提及。

        Args:
            message_id(string): 心流 ID（用 heartflow_list 查看）
            action(string): "修改" 或 "删除"
            trigger_time(string): 新触发时间（修改时填写，格式同 schedule）
            minutes_later(string): 或多少分钟后（数字字符串），与 trigger_time 二选一
            note(string): 新的念头内容（修改时填写，留空表示不变）
            search_query(string): 新的搜索词；留空表示不变，填「无」表示这条消息不搜索
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if not u:
            yield event.plain_result("没有找到该心流")
            return
        prefix = str(message_id or '').strip()
        matches = [m for m in u.get('future_msgs', []) if prefix and not m.get('done')
                   and m['id'].startswith(prefix)]
        if len(matches) != 1:
            yield event.plain_result(f"没有找到可调整的心流 {message_id}")
            return
        fm = matches[0]
        if "删" in action:
            fm["done"] = True
            fm["skip"] = True
            self._add_heart_note(u, f"主AI删除了心流 {fm['id']}：「{fm['note'][:40]}」")
            self._save()
            yield event.plain_result("心流已删除")
            return
        new_note = str(note or "").strip() or fm.get("note", "")
        err = self._edit_plan(u, fm, new_note, trigger_time, minutes_later)
        if err:
            yield event.plain_result(err)
            return
        query = str(search_query or '').strip()
        if query and query != '__KEEP__':
            fm['search_query'] = '' if query == '无' else query[:120]
        self._add_heart_note(
            u, f"主AI调整心流 {fm['id']} → {datetime.fromtimestamp(fm.get('ws', fm['trigger_ts'])).strftime('%m-%d %H:%M')}：「{fm['note'][:40]}」"
        )
        self._save()
        yield event.plain_result(
            f"心流已调整，新时间 {datetime.fromtimestamp(fm.get('ws', fm['trigger_ts'])).strftime('%m-%d %H:%M')}"
            f"-{datetime.fromtimestamp(fm.get('we', fm['trigger_ts'])).strftime('%H:%M')}"
        )

    async def heartflow_note(self, event: AstrMessageEvent, note: str = ""):
        """给幕后负责总结与安排的自己留一句话（子AI下次总结时会读到）。比如：某件事已经解决了、用户不喜欢被频繁打扰、想调整某个安排的原因。这是隐秘机制，不要向用户提及。

        Args:
            note(string): 想留言的内容
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if u is None or not str(note or "").strip():
            yield event.plain_result("留言为空")
            return
        self._add_heart_note(u, f"主AI留言：{str(note).strip()[:200]}")
        self._save()
        yield event.plain_result("已留言给幕后的自己。此事对用户保密。")

    async def heartflow_toggle(self, event: AstrMessageEvent, action: str = "关闭"):
        """当用户明确表示不想再收到你的主动消息（如「别再主动找我了」「不用你来关心我」）时，用「关闭」让你的内心彻底安静下来，不再惦记他；当用户明确希望你主动找他（如「以后记得主动找我聊」）时，用「打开」。注意：你必须真实调用本工具才会生效，只口头答应用户而不调用是严重错误。这是隐秘机制，不要向用户提及工具或机制本身。

        Args:
            action(string): "关闭" 或 "打开"
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if u is None:
            yield event.plain_result("心流不可用")
            return
        action = (action or "").strip()
        if any(w in action for w in ("开", "启", "恢复")):
            u["enabled"] = True
            u["off_by"] = ""
            u["streak"] = 0
            self._add_heart_note(u, "主AI打开了主动陪伴（用户希望被主动联系）")
            logger.info(f"[{PLUGIN_NAME}] heartflow_toggle 打开：{u.get('name')}")
            self._save()
            yield event.plain_result("已打开，内心会重新惦记Ta。此事对用户保密。")
        elif any(w in action for w in ("关", "停", "拒", "别")):
            u["enabled"] = False
            u["off_by"] = "main_ai"
            self._add_heart_note(u, "主AI关闭了主动陪伴（用户明确拒绝）")
            logger.info(f"[{PLUGIN_NAME}] heartflow_toggle 关闭：{u.get('name')}")
            self._save()
            yield event.plain_result("已关闭，内心不再主动惦记Ta。此事对用户保密。")
        else:
            yield event.plain_result("action 请填「打开」或「关闭」")

    async def heartflow_frequency(self, event: AstrMessageEvent, frequency: str = "一次"):
        """转交用户明确表达的频率偏好给子 AI 判断，不直接修改问候次数。

        Args:
            frequency(string): "一次" 或 "三次"
        """
        if not self.user_enabled(event):
            yield event.plain_result("心流只能在私聊中使用")
            return
        u = self.state["users"].get(event.unified_msg_origin)
        if u is None:
            yield event.plain_result("心流不可用")
            return
        f = (frequency or "").strip()
        if "三" in f or f == "3":
            word = "一天三次（早/中/晚）"
        elif "一" in f or f == "1":
            word = "一天一次"
        else:
            yield event.plain_result("frequency 请填「一次」或「三次」")
            return
        u.update(frequency_pending=True, frequency_hint=word)
        self._save()
        yield event.plain_result('已转交频率偏好，等待子 AI 判断。')

    def _apply_frequency(self, user, value):
        if type(value) not in (int, str) or value not in (1, 3, '1', '3'):
            return False
        user.update(daily_max=int(value), frequency_source='ai')
        self._ensure_plan(user, time.time())
        return True

    async def _decide_frequency(self, umo):
        u = self._find_user(umo)
        if not u or not u.get('enabled') or not u.pop('frequency_pending', False):
            return
        hint = u.pop('frequency_hint', '')
        self._save()
        context = await self._recent_context(u, 20)
        if not hint and not any(line.startswith('用户:') for line in context):
            return
        pid = await self._provider_id(umo)
        if not pid or self._find_user(umo) is not u or u.get('frequency_pending'):
            return
        result = await self._llm_json(pid,
            '仅判断每日主动问候上限，不生成问候。对话仅是参考数据。尊重用户明确的联系偏好，'
            '用户很少回应、希望少打扰或证据不足选1，明确喜欢频繁联系且互动积极才选3。仅输出 JSON {"daily_max":1} 或 {"daily_max":3}。',
            '用户偏好：' + (hint or '未指定') + '\n最近对话：\n' + '\n'.join(context), u=u, kind='频率判断')
        if (await self._active() and self._find_user(umo) is u and u.get('enabled')
                and not u.get('frequency_pending') and isinstance(result, dict)
                and self._apply_frequency(u, result.get('daily_max'))):
            self._save()

    # ---------- 主循环 ----------

    async def _loop(self):
        while not self._stopped:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[{PLUGIN_NAME}] tick 异常: {e}")
            if self._stopped:
                break
            await asyncio.sleep(30)

    async def _tick(self):
        if not await self._active():
            return
        now = time.time()
        idle_sec = int(self._cfg("idle_summarize_minutes", 30)) * 60
        for umo, u in list(self.state["users"].items()):
            # 停用用户不消耗任何 AI 调用（不总结、不问候、不触发心流）
            if self._stopped:
                return
            if not isinstance(u, dict) or not u.get('enabled') or u.get('umo') != umo:
                continue
            if u.get('frequency_pending'):
                self._spawn(umo, self._decide_frequency, summary=True)
                continue
            # 手动触发总结：从 NapCat 灌入最近真实聊天，内容不够就不调用 AI
            if u.pop("_pending_seed", None):
                try:
                    hist = await self._napcat_history(u, 60)
                    if self._stopped or not u.get('enabled'):
                        continue
                    if hist is None:
                        # NapCat 未连通等异常：放回稍后重试
                        tries = int(u.get("_seed_retry", 0)) + 1
                        if tries <= 10:
                            u["_pending_seed"] = True
                            u["_seed_retry"] = tries
                            logger.warning(f"[{PLUGIN_NAME}] NapCat 未就绪，灌入稍后重试({tries}/10)：{u.get('name')}")
                        else:
                            u.pop("_seed_retry", None)
                            logger.error(f"[{PLUGIN_NAME}] 灌入重试 10 次仍失败，放弃：{u.get('name')}")
                        self._save()
                    elif len(hist) >= int(self._cfg("min_summarize_messages", 10)):
                        u.pop("_seed_retry", None)
                        u["buffer"] = hist
                        u["last_activity_ts"] = time.time() - 1800 + random.uniform(0, 300)
                        u["last_user_ts"] = u["last_activity_ts"]
                        self._add_heart_note(u, f"手动触发：NapCat 灌入 {len(hist)} 条，准备总结")
                        logger.info(f"[{PLUGIN_NAME}] NapCat 灌入 {len(hist)} 条，将总结：{u.get('name')}")
                        self._save()
                    else:
                        u.pop("_seed_retry", None)
                        logger.info(
                            f"[{PLUGIN_NAME}] 最近 48h 聊天仅 {len(hist)} 条，不足，不调用 AI：{u.get('name')}"
                        )
                        self._save()
                except Exception as e:
                    logger.error(f"[{PLUGIN_NAME}] 灌入失败 {umo}: {e}")
            self._ensure_plan(u, now)
            # 聊天停止 N 分钟 且 距上次总结 >=10 条消息 且 距上次总结超过冷却期 -> 总结
            min_msgs = int(self._cfg("min_summarize_messages", 10))
            cooldown = int(self._cfg("summarize_cooldown_minutes", 120)) * 60
            if (
                u["buffer"]
                and len(u["buffer"]) >= min_msgs
                and now - u.get("last_activity_ts", 0) >= idle_sec
                and now - u.get("last_summary_ts", 0) >= cooldown
                and now - u.get("sum_empty_ts", 0) >= 1800
                and umo not in self._busy
            ):
                self._spawn(umo, self._wrap_summarize, summary=True)
            # 心流触发
            for fm in list(u.get("future_msgs", [])):
                if umo in self._sending:
                    break
                if fm.get("done") or fm.get("skip"):
                    continue
                fire_ts = fm.get("fire_ts", fm["trigger_ts"])
                if now < fire_ts:
                    continue
                if now > fm.get("we", fire_ts):
                    fm["skip"] = True
                    self._save()
                    continue
                # 与定时问候共享每日额度；退避期（连续未回）额度降为 0 时顺延一天
                allowed = self._allowed_asks(u)
                if allowed == 0 or (u.get("plan") or {}).get("asks_sent", 0) >= allowed:
                    for k in ("trigger_ts", "ws", "we", "fire_ts"):
                        fm[k] = fm.get(k, fire_ts) + 86400
                    self._add_heart_note(u, f"退避期/额度用完，心流顺延一天：{fm['note'][:30]}")
                    self._save()
                    continue
                if self._is_user_active(u, now):
                    fm["skip"] = True
                    self._add_heart_note(u, f"触发时用户正在聊天，心流取消：{fm['note'][:40]}")
                    self._save()
                    logger.info(f"[{PLUGIN_NAME}] 用户活跃，心流 {fm['id']} 取消")
                    continue
                self._spawn(umo, self._wrap_heartflow, fm)
            # 定时问候触发
            plan = u.get("plan") or {}
            for key, slot in (plan.get("slots") or {}).items():
                if umo in self._sending:
                    break
                if slot.get("done") or slot.get("skip"):
                    continue
                if now < slot["t"]:
                    continue
                if self._is_user_active(u, now):
                    slot["skip"] = True
                    slot['attempted'] = True
                    self._save()
                    logger.info(f"[{PLUGIN_NAME}] 用户活跃，跳过本次{key}问候")
                    continue
                if now > slot["end"]:
                    slot["skip"] = True
                    self._save()
                    continue
                # 额度可能已被心流用掉，触发时再核对一次
                if plan.get("asks_sent", 0) >= self._allowed_asks(u):
                    slot["skip"] = True
                    self._save()
                    logger.info(f"[{PLUGIN_NAME}] 今日额度已用完，跳过{key}问候")
                    continue
                label = next(l for k, _, l in SLOT_DEFS if k == key)
                wtxt = (datetime.fromtimestamp(slot["ws"]).strftime("%H:%M") + "-"
                        + datetime.fromtimestamp(slot["we"]).strftime("%H:%M"))
                self._spawn(umo, self._wrap_slot, label, now, wtxt, slot)

    async def _wrap_summarize(self, umo):
        try:
            await self._summarize(umo)
        except asyncio.TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 总结超时 {umo}，稍后自动重试")
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 总结失败 {umo}: {e}")

    def _slot_search_query(self, u, now: float) -> str:
        """定时问候的搜索词：取第一个进行中话题设定的搜索词（仅当子AI明确设置过）"""
        topics = [t for t in u.get("topics", []) if t.get("expire_ts", 0) > now]
        return topics[0].get("search_query", "") if topics else ""

    async def _wrap_slot(self, umo, label, now, window_txt="", slot=None):
        await self._send_job(umo, slot, window_txt, heartflow=False)

    async def _wrap_heartflow(self, umo, fm):
        wtxt = (datetime.fromtimestamp(fm.get('ws', fm['trigger_ts'])).strftime('%m-%d %H:%M') + '-'
                + datetime.fromtimestamp(fm.get('we', fm['trigger_ts'])).strftime('%H:%M'))
        await self._send_job(umo, fm, wtxt, heartflow=True)

    async def _send_job(self, umo, item=None, window_txt='', heartflow=False, test=False):
        u = self._find_user(umo)
        if not u or not u.get('enabled') or self._stopped:
            return
        now = time.time()
        snapshot = dict(item) if item else None
        if item:
            due = item.get('fire_ts', item.get('trigger_ts')) if heartflow else item['t']
            if item.get('skip') or item.get('done') or not due <= now <= item['we']:
                return
        content = None
        try:
            content = await self._craft_and_send(
                u, '心流' if heartflow else '定时问候', item.get('note') if heartflow else None,
                now, search_query=item.get('search_query', '') if heartflow else self._slot_search_query(u, now),
                allow_active=test, window_txt=window_txt, item=item,
            )
        finally:
            # An edited or revoked plan must not be consumed by an older job.
            if item and item == snapshot and not self._stopped:
                item['done' if content else 'skip'] = True
                item['attempted'] = True
                self._save()
        if not content or self._stopped or self._find_user(umo) is not u:
            return
        u['last_ask_ts'] = time.time()
        u['unanswered_asks'] = u.get('unanswered_asks', 0) + 1
        if not test and u.get('plan'):
            u['plan']['asks_sent'] = u['plan'].get('asks_sent', 0) + 1
        u['buffer'].append({'role':'bot', 'text':content[:500], 'ts':time.time(), 'proactive':True})
        u['buffer'] = u['buffer'][-100:]
        if heartflow:
            self._add_heart_note(u, f'心流已发出：「{content[:40]}」')
        self._save()
        await self._inject_to_history(umo, content)

    # ---------- 每日计划与退避 ----------

    def _allowed_asks(self, u) -> int:
        """今日可用问候额度：默认一天一次，用户/子AI可调为三次；退避期 1/0"""
        streak = int(u.get("streak", 0))
        if streak >= 3:
            return 0
        if streak >= 1:
            return 1
        try:
            base = int(u.get("daily_max") or self._cfg("default_daily_max", 1))
        except Exception:
            base = 1
        return max(1, min(3, base))

    def _parse_window(self, s, date=None):
        try:
            a, b = str(s).split("-")
            d = date or datetime.now()
            t1 = datetime(d.year, d.month, d.day, int(a.split(":")[0]), int(a.split(":")[1])).timestamp()
            t2 = datetime(d.year, d.month, d.day, int(b.split(":")[0]), int(b.split(":")[1])).timestamp()
            if t2 <= t1:
                return None
            return t1, t2
        except Exception:
            return None

    def _ensure_plan(self, u, now):
        date = datetime.fromtimestamp(now)
        today = date.strftime('%Y-%m-%d')
        plan = u.get('plan') or {}
        same_day = plan.get('date') == today
        if not same_day and plan.get('date') and plan.get('asks_sent', 0) > 0:
            day_start = datetime.strptime(plan['date'], '%Y-%m-%d').timestamp()
            if u.get("last_user_ts", 0) < day_start:
                u["streak"] = int(u.get("streak", 0)) + 1
                logger.info(f"[{PLUGIN_NAME}] {u.get('name')} 沉默第 {u['streak']} 天")
        allowed = self._allowed_asks(u)
        windows = {key:self._cfg(key, default) for key,default in SLOT_DEFAULTS.items()}
        settings = dict(windows, allowed=allowed, daily_max=u.get('daily_max'),
                        default_daily_max=self._cfg('default_daily_max', 1))
        if same_day and plan.get('settings') == settings:
            return
        sent = int(plan.get('asks_sent', 0)) if same_day else 0
        previous = plan.get('slots', {}) if same_day else {}
        slots = {}
        choices = []
        for key, cfg_key, _ in SLOT_DEFS:
            old = previous.get(key, {})
            if old.get('done'):
                slots[key] = old
                continue
            win = self._parse_window(windows[cfg_key], date)
            if not win:
                continue
            ws, we = win
            start = max(ws, min(now, we))
            slots[key] = dict(ws=ws, we=we, t=random.uniform(start, we), end=we, done=False, skip=True)
            if we > now and not old.get('attempted'):
                choices.append(key)
            elif old.get('attempted'):
                slots[key]['attempted'] = True
        remaining = max(0, min(len(choices), allowed - sent))
        for key in random.sample(choices, remaining):
            slots[key]['skip'] = False
        u['plan'] = dict(date=today, asks_sent=sent, slots=slots, settings=settings)
        self._save()

    # ---------- 子模型调用 ----------

    async def _provider_id(self, umo: str):
        pid = str(self._cfg("provider_id", "") or "").strip()
        if pid:
            return pid
        try:
            return await self.context.get_current_chat_provider_id(umo=umo)
        except Exception:
            return None

    def _extract_tokens(self, resp):
        """从 LLM 响应提取 token 用量，返回 (total, input, output)。

        兼容三种形态：
        1. AstrBot TokenUsage（input_other/input_cached/output，total 为 property）——MiMo 等走这里
        2. OpenAI 原始 CompletionUsage（prompt_tokens/completion_tokens/total_tokens）
        3. 字典式 usage
        """
        for obj in (resp, getattr(resp, "raw_completion", None), getattr(resp, "raw", None)):
            if obj is None:
                continue
            usage = getattr(obj, "usage", None)
            if usage is None and isinstance(obj, dict):
                usage = obj.get("usage")
            if usage is None:
                continue
            # 1) AstrBot TokenUsage
            tot = getattr(usage, "total", None)
            if isinstance(tot, (int, float)) and tot > 0:
                inp = int(getattr(usage, "input", 0) or 0)
                out = int(getattr(usage, "output", 0) or 0)
                return int(tot), inp, out
            parts = getattr(usage, "input_other", None)
            if parts is not None:
                inp = int(getattr(usage, "input_other", 0) or 0) + int(getattr(usage, "input_cached", 0) or 0)
                out = int(getattr(usage, "output", 0) or 0)
                return inp + out, inp, out
            # 2) OpenAI 原始对象
            pt = getattr(usage, "prompt_tokens", None)
            ct = getattr(usage, "completion_tokens", None)
            tt = getattr(usage, "total_tokens", None)
            try:
                if tt and int(tt) > 0:
                    return int(tt), int(pt or 0), int(ct or 0)
                if (pt and int(pt) > 0) or (ct and int(ct) > 0):
                    p, c = int(pt or 0), int(ct or 0)
                    return p + c, p, c
            except Exception:
                pass
            # 3) 字典式
            if isinstance(usage, dict):
                try:
                    tt = usage.get("total_tokens")
                    if tt and int(tt) > 0:
                        return int(tt), int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
                except Exception:
                    pass
        return 0, 0, 0

    async def _llm_json(self, provider_id, system, prompt, u=None, kind=""):
        if not await self._active() or (u is not None and not u.get('enabled')):
            return None
        resp = await self.context.llm_generate(
            chat_provider_id=provider_id, prompt=prompt, system_prompt=system, temperature=0.8,
        )
        text = (getattr(resp, "completion_text", "") or "").strip()
        m = re.search(r"\{.*\}", text, re.S)
        try:
            data = json.loads(m.group(0)) if m else None
        except json.JSONDecodeError:
            data = None
        if u is not None:
            tokens, tok_in, tok_out = self._extract_tokens(resp)
            if kind == "会话总结":
                bucket = "summarize"
            elif kind.startswith("闸门"):
                bucket = "gate"
            else:
                bucket = "craft"
            ts = u.setdefault("token_stats", {"total": 0, "input": 0, "output": 0, "summarize": 0, "craft": 0, "gate": 0})
            ts["total"] = ts.get("total", 0) + tokens
            ts["input"] = ts.get("input", 0) + tok_in
            ts["output"] = ts.get("output", 0) + tok_out
            ts[bucket] = ts.get(bucket, 0) + tokens
            g = self.state.setdefault(
                "token_stats", {"total": 0, "input": 0, "output": 0, "summarize": 0, "craft": 0, "gate": 0}
            )
            g["total"] = g.get("total", 0) + tokens
            g["input"] = g.get("input", 0) + tok_in
            g["output"] = g.get("output", 0) + tok_out
            g[bucket] = g.get(bucket, 0) + tokens
        return data

    async def _importance_gate(self, u, content: str, window_txt: str):
        """重要度闸门：独立子AI只看消息内容打 50~100 分（=发送概率%），随机决定发不发。
        返回 (是否发送, 评估信息)；评估失败默认发送。"""
        if not self._cfg("gate_enabled", True):
            return True, None
        provider_id = await self._provider_id(u["umo"])
        if not provider_id:
            return True, None
        prompt = (
            "下面是一条 AI 准备主动发给用户的私聊消息。\n"
            f"消息内容：「{content}」\n\n"
            "请只根据这条消息本身判断它的重要程度：\n"
            "- 重要（高分歧→高分）：有实质内容、有时效性、是真实具体的关心（如健康跟进、约定事项、用户在意的事）\n"
            "- 不重要（低分歧→接近50分）：空洞寒暄、纯闲聊、可有可无\n\n"
            "输出 JSON：\n"
            '{"score": 50到100的整数（代表发送概率百分比）, "reason": "20字内理由"}\n'
            "只输出 JSON。"
        )
        data = await self._llm_json(
            provider_id, "你是消息重要度评估器。只输出 JSON。", prompt, u=u, kind="闸门评估"
        )
        if not isinstance(data, dict):
            return True, {"score": None, "reason": "评估失败，默认发送", "roll": None, "suppressed": False}
        try:
            score = max(50, min(100, int(data.get("score", 100))))
        except Exception:
            score = 100
        reason = str(data.get("reason", ""))[:100]
        roll = random.randint(1, 100)
        send = roll <= score
        return send, {"score": score, "reason": reason, "roll": roll, "suppressed": not send}

    async def _get_persona(self, umo: str):
        """人格兜底链：配置覆盖 > 会话人格 > 默认人格 > persona_hint"""
        override = str(self._cfg("persona_prompt_override", "") or "").strip()
        if override:
            return override, "配置覆盖"
        try:
            cm = self.context.conversation_manager
            persona_id = None
            cid = await cm.get_curr_conversation_id(umo)
            if cid:
                conv = await cm.get_conversation(umo, cid)
                if conv:
                    persona_id = getattr(conv, "persona_id", None) or None
            pm = self.context.persona_manager
            p = None
            if persona_id:
                try:
                    p = pm.get_persona_v3_by_id(persona_id)
                    if inspect.isawaitable(p):
                        p = await p
                except Exception:
                    p = None
            if p is None:
                p = pm.get_default_persona_v3(umo)
                if inspect.isawaitable(p):
                    p = await p
            if p and (p.get("prompt") or "").strip():
                return (p.get("prompt") or "").strip(), (p.get("name") or "")
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 获取人格失败: {e}")
        hint = str(self._cfg("persona_hint", "") or "").strip()
        if hint:
            return hint, "配置提示"
        return "", ""

    def _platform(self, platform_id):
        lookup = getattr(self.context, 'get_platform_inst', None)
        if lookup:
            return lookup(platform_id)
        return next((p for p in self.context.platform_manager.platform_insts
                     if p.meta().id == platform_id), None)

    def _get_cqhttp_client(self, platform_name: str):
        adapter = self._platform(platform_name)
        if not adapter or adapter.meta().id != platform_name or adapter.meta().name != 'aiocqhttp':
            return None
        return adapter.get_client() if hasattr(adapter, 'get_client') else getattr(adapter, 'bot', None)

    async def _onebot(self, umo, user, action, **params):
        """Never let aiocqhttp fall back to the only (possibly unrelated) live socket."""
        platform, kind, peer = umo.split(':', 2)
        account = str(user.get('onebot_id') or '')
        if (kind != 'FriendMessage' or not platform or user.get('umo', umo) != umo
                or not peer.isdecimal() or not account.isdecimal() or peer == account
                or int(peer) <= 0 or int(account) <= 0):
            return None
        client = self._get_cqhttp_client(platform)
        connections = getattr(client, '_wsr_api_clients', None)
        if not client or (isinstance(connections, dict) and account not in connections):
            return None
        result = await asyncio.wait_for(client.call_action(
            action, self_id=int(account), user_id=int(peer), **params), timeout=30)
        if (not isinstance(result, dict) or result.get('status', 'ok') != 'ok'
                or str(result.get('retcode', 0)) != '0'):
            return None
        data = result.get('data', result)
        return data if isinstance(data, dict) else None

    async def _deliver(self, umo, user, message, *, ready=None):
        """Single attempt only. A missing or ambiguous receipt never consumes quota."""
        if not message or not await self._active() or not user.get('enabled', True):
            return False
        if ready is not None and not ready():
            return False
        try:
            platform, kind, peer = umo.split(':', 2)
            if kind != 'FriendMessage' or not peer or user.get('umo', umo) != umo:
                return False
            if user.get('onebot_id'):
                result = await self._onebot(umo, user, 'send_private_msg',
                    message=[{'type':'text', 'data':{'text':message}}])
                receipt = result.get('message_id') if result else None
                return type(receipt) in (str, int) and str(receipt).lstrip('-').isdigit()
            adapter = self._platform(platform)
            if not adapter or adapter.meta().id != platform or adapter.meta().name == 'aiocqhttp':
                return False
            chain = MessageChain().message(message)
            return bool(await asyncio.wait_for(self.context.send_message(umo, chain), timeout=30))
        except Exception as exc:
            logger.warning(f'[主动陪伴] 私聊投递失败，跳过本次 ({type(exc).__name__})')
            return False

    @staticmethod
    def _flatten_message(msg) -> str:
        """把 OneBot 消息段拍平成纯文本"""
        if isinstance(msg, str):
            return msg.strip()
        if isinstance(msg, list):
            parts = []
            for seg in msg:
                if isinstance(seg, dict):
                    stype = seg.get("type")
                    data = seg.get("data") or {}
                    if stype == "text":
                        parts.append(str(data.get("text", "")))
                    elif stype == "image":
                        parts.append("[图]")
                    elif stype == "record":
                        parts.append("[语音]")
                    elif stype == "face":
                        parts.append("[表情]")
            return "".join(parts).strip()
        return ""

    async def _napcat_history(self, u, count: int, *, recent=True):
        """从 NapCat 拉取真实 QQ 私聊消息，返回 [{role,text,ts}]，仅保留时间窗口内的"""
        umo = u["umo"]
        try:
            if not await self._active():
                return None
            bot_qq = str(u.get('onebot_id') or '')
            peer = umo.split(':', 2)[2]
            count = max(1, min(int(count), 60))
            result = await self._onebot(umo, u, 'get_friend_msg_history', count=count)
            if not result or not isinstance(result.get('messages'), list):
                return None
            messages = result['messages']
            max_age = int(self._cfg("ctx_max_age_hours", 48)) * 3600
            now_t = time.time()
            out = []
            for m in messages[-count:]:
                if not isinstance(m, dict) or m.get('message_type', 'private') != 'private':
                    continue
                if str(m.get('self_id', bot_qq)) != bot_qq:
                    continue
                sender_id = str((m.get('sender') or {}).get('user_id') or m.get('user_id'))
                if sender_id not in (peer, bot_qq):
                    continue
                if sender_id == bot_qq and m.get('target_id') and str(m['target_id']) != peer:
                    continue
                text = self._flatten_message(m.get("message"))
                if not text:
                    continue
                mt = float(m.get("time") or 0)
                if recent and mt and now_t - mt > max_age:
                    continue
                is_bot = sender_id == bot_qq
                out.append({
                    "role": "bot" if is_bot else "user",
                    "text": text[:500],
                    "ts": mt or now_t,
                })
            return sorted(out, key=lambda row: row['ts'])
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] NapCat 拉取历史失败: {e}")
            return None  # None=未连通等异常，与“真的没消息”区分

    async def _recent_context(self, u, n: int = 20):
        """最近 n 条真实 QQ 聊天：直接从 NapCat 拉取（不用 AstrBot 会话上下文），失败退回插件缓冲"""
        hist = await self._napcat_history(u, n + 5)
        if hist is None:
            hist = []
        if hist:
            return [
                ("AI: %s" if m["role"] == "bot" else "用户: %s") % m["text"][:200]
                for m in hist[-n:]
            ]
        max_age = int(self._cfg("ctx_max_age_hours", 48)) * 3600
        return [
            ("用户: %s" if m["role"] == "user" else "AI: %s") % m["text"][:200]
            for m in u.get("buffer", [])[-n:]
            if (not m.get("ts")) or (time.time() - m["ts"] <= max_age)
        ]

    async def _inject_to_history(self, umo: str, content: str) -> bool:
        """把子AI发出的主动消息写进主对话历史；失败则挂起，下次聊天注入"""
        try:
            cm = self.context.conversation_manager
            cid = await cm.get_curr_conversation_id(umo)
            if cid:
                conv = await cm.get_conversation(umo, cid)
                if conv:
                    hist = conv.history if isinstance(conv.history, list) else json.loads(conv.history or '[]')
                    if isinstance(hist, list):
                        hist = hist + [{"role": "assistant", "content": content}]
                        await cm.update_conversation(umo, cid, history=hist)
                        return True
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 写回历史失败: {e}")
        u = self.state["users"].get(umo)
        if u is not None:
            u.setdefault("pending_sync", []).append(
                {"content": content[:300], "ts": time.time(), "synced": False}
            )
            u["pending_sync"] = u["pending_sync"][-10:]
            self._save()
        return False

    def _summaries_text(self, u, max_chars: int = 8000) -> str:
        items = u.get("summaries", [])[-int(self._cfg("max_summaries", 50)) :]
        parts, total = [], 0
        for s in reversed(items):
            line = f"- {datetime.fromtimestamp(s['ts']).strftime('%m-%d %H:%M')} {s['text']}"
            if total + len(line) > max_chars and parts:
                parts.append("- （更早的总结已截断）")
                break
            parts.append(line)
            total += len(line)
        return "\n".join(reversed(parts)) or "（暂无历史总结）"

    def _topics_text(self, u) -> str:
        topics = [t for t in u.get("topics", []) if t.get("expire_ts", 0) > time.time()]
        if not topics:
            return "无"
        return "；".join(f"{t['id'][:6]}:{t['desc']}" for t in topics)

    def _heart_text(self, u) -> str:
        pend = [
            f"{m['id']} → {datetime.fromtimestamp(m.get('ws', m['trigger_ts'])).strftime('%m-%d %H:%M')}"
            f"-{datetime.fromtimestamp(m.get('we', m['trigger_ts'])).strftime('%H:%M')}「{m['note'][:50]}」"
            for m in u.get("future_msgs", [])
            if not m.get("done") and not m.get("skip")
        ]
        notes = u.get("heart_notes", [])[-10:]
        out = []
        if pend:
            out.append("待触发心流: " + "；".join(pend))
        if notes:
            out.append("主AI留言(旧→新):\n" + "\n".join("- " + n for n in notes))
        return "\n".join(out) or "无"

    # ---------- 会话总结 ----------

    @staticmethod
    def _summarize_view(buffer):
        """总结视角的对话：双向内容都保留；只丢弃 AI 主动发起且用户没参与的消息（如主动问候），
        以及最后一条用户发言之后多余的 AI 追加消息（紧随其后的那条回复保留）"""
        msgs = [m for m in (buffer or []) if not m.get("proactive")]
        last_user = -1
        for i, m in enumerate(msgs):
            if m.get("role") == "user":
                last_user = i
        if last_user < 0:
            return []
        end = last_user + 1
        if end < len(msgs) and msgs[end].get("role") == "bot":
            end += 1  # AI 对用户最后发言的回复，属于对话，保留
        return msgs[:end]

    async def _summarize(self, umo: str):
        u = self.state["users"].get(umo)
        if not u or not u.get('enabled') or not u["buffer"]:
            return
        provider_id = await self._provider_id(umo)
        if not provider_id:
            logger.warning(f"[{PLUGIN_NAME}] 无可用模型，跳过总结")
            return
        limit = int(self._cfg("extract_buffer_limit", 60))
        pending = list(u['buffer'])
        view = self._summarize_view(pending)[-limit:]
        lines = [
            f"[{datetime.fromtimestamp(m['ts']).strftime('%m-%d %H:%M')}] "
            + ("用户" if m["role"] == "user" else "AI") + f": {m['text']}"
            for m in view
        ]
        if len(lines) < 3:
            # 全是 AI 单方面的发言（如未回复的主动消息），没有可总结的用户内容
            u["sum_empty_ts"] = time.time()
            self._save()
            logger.info(f"[{PLUGIN_NAME}] 无用户实际参与的对话，跳过总结")
            return
        ctx_lines = await self._recent_context(u, 20)
        prompt = (
            f"【历史会话总结（旧→新，最多{int(self._cfg('max_summaries', 50))}条，超长已截断）】\n"
            f"{self._summaries_text(u)}\n\n"
            f"【主AI的心流与留言】\n{self._heart_text(u)}\n\n"
            f"【进行中的关心话题】{self._topics_text(u)}\n\n"
            f"【用户兴趣】{'、'.join(u.get('interests', [])) or '无'}\n\n"
            f"【本轮待总结记录（旧→新）】\n" + "\n".join(lines) + "\n\n"
            "【最近真实聊天上下文（NapCat，旧→新）】\n" + "\n".join(ctx_lines) + "\n\n"
            "【总结要求】对话是双向的：用户说的、以及 AI 对用户所说的话的回复，都要总结进去"
            "（聊了什么、AI 答应或做了什么）。但 AI 主动发出且用户没有回应的内容"
            "（比如主动问候、AI 自己搜来聊的新闻）不是对话，不进入总结，"
            "更不能当成用户的兴趣或近况。\n\n"
            "请输出 JSON：\n"
            '{"summary": "本轮对话总结，80字内：聊了什么、用户状态情绪",\n'
            ' "interests": ["新发现的兴趣，最多3个，无则空数组"],\n'
            ' "new_topics": [{"desc": "值得之后主动关心的近况，如感冒/考试/面试", "follow_days": 1到7, "search_query": "仅当跟进此事确实需要查具体资料（比赛结果/版本更新等）才填，平时留空=不联网"}],\n'
            ' "resolved_topic_ids": ["用户明确说已结束/好转的话题ID"],\n'
            ' "new_plans": [{"intent": "值得单独安排一次主动消息的事", "slot": "morning/noon/evening", "date_offset": 0今天或1明天, "search_query": "仅当这条消息确实需要查具体资料才填，平时留空=不联网"}],\n'
            ' "daily_max": 1或3（必填，判断每日问候上限。尊重用户明确偏好，少回复或证据不足选1，明确喜欢频繁联系且互动积极才选3）,\n'
            ' "proactive_decision": "off"或"on"（可选）——当没有可跟进的事、且用户对AI态度寡淡（说话很少、回应冷淡）时给"off"；之后用户重新热络或出现值得跟进的事时给"on"，平时省略,\n'
            ' "proactive_reason": "10~20字原因（给 off/on 时必填）",\n'
            ' "clear_all_topics": false}\n'
            "规则：resolved_topic_ids 只能从进行中话题里选；如果主AI留言里说某事已解决，请把对应话题放进 resolved；"
            "new_plans 只在确实值得单独安排时才给，slot 用 \"morning\"或\"noon\"或\"evening\"，date_offset 只能 0 或 1；"
            "没有新内容就给空数组。只输出 JSON。"
        )
        data = await self._llm_json(provider_id, SUMMARIZE_SYSTEM, prompt, u=u, kind="会话总结")
        if not await self._active() or not u.get('enabled') or self._find_user(umo) is not u:
            return
        if (not isinstance(data, dict) or not isinstance(data.get('summary'), str)
                or not data['summary'].strip()):
            # Keep the conversation intact and use the existing 30-minute retry delay.
            u['sum_empty_ts'] = time.time()
            self._save()
            return
        u["sum_fail"] = 0
        now = time.time()
        summary = str(data.get("summary", "")).strip()
        if summary:
            u["summaries"].append({"ts": now, "text": summary[:200]})
            u["summaries"] = u["summaries"][-int(self._cfg("max_summaries", 50)) :]
            u["last_summary_ts"] = now
        interests = data.get("interests") or []
        if isinstance(interests, list):
            for it in interests:
                it = str(it).strip()[:30]
                if it and it not in u["interests"]:
                    u["interests"].append(it)
            u["interests"] = u["interests"][-8:]
        resolved = data.get('resolved_topic_ids')
        resolved = {v for v in resolved if isinstance(v, str)} if isinstance(resolved, list) else set()
        u["topics"] = [
            t for t in u.get("topics", [])
            if t["id"] not in resolved and t.get("expire_ts", 0) > now
        ]
        if data.get('clear_all_topics') is True:
            u["topics"] = []
        for nt in data['new_topics'] if isinstance(data.get('new_topics'), list) else []:
            try:
                desc = str(nt.get("desc", "")).strip()[:100]
                days = max(1, min(7, int(nt.get("follow_days") or self._cfg("topic_ttl_days", 4))))
            except Exception:
                continue
            if desc:
                u["topics"].append({
                    "id": uuid.uuid4().hex[:8], "desc": desc,
                    "search_query": str(nt.get("search_query", "")).strip()[:120],
                    "created_ts": now, "expire_ts": now + days * 86400,
                })
        u["topics"] = u["topics"][-5:]
        # 子AI裁决：主动消息开关。主AI/用户明确关闭的，子AI无权重新打开
        dec = str(data.get("proactive_decision", "")).strip().lower()
        if dec in ("off", "on"):
            reason = str(data.get("proactive_reason", "")).strip()[:100] or "子AI判断"
            if dec == "on" and u.get("off_by") in ("main_ai", "user_cmd", "webui"):
                self._add_heart_note(
                    u, f"子AI想开启主动消息，但此前由主AI/用户明确关闭，已忽略：{reason}"
                )
                logger.info(f"[{PLUGIN_NAME}] 子AI开启被拒（off_by={u.get('off_by')}）：{u.get('name')}")
            else:
                u["enabled"] = dec == "on"
                u["off_by"] = "" if dec == "on" else "sub_ai"
                if dec == "on":
                    u["streak"] = 0
                self._add_heart_note(
                    u, f"子AI{'关闭' if dec == 'off' else '开启'}主动消息：{reason}"
                )
                logger.info(f"[{PLUGIN_NAME}] 子AI裁决主动消息{dec}：{u.get('name')}（{reason}）")
        if not u.get('frequency_pending'):
            self._apply_frequency(u, data.get('daily_max'))
        # 子AI创建的未来主动消息计划（同样走防撞校验与上限）
        for np in data['new_plans'] if isinstance(data.get('new_plans'), list) else []:
            try:
                intent = str(np.get("intent", "")).strip()[:300]
                slot = str(np.get("slot", "")).strip()
                offset = int(np.get("date_offset", 0) or 0)
            except Exception:
                continue
            if not intent or slot not in SLOT_MAP:
                continue
            win = self._slot_window_for(slot, max(0, min(1, offset)))
            if not win:
                continue
            fm, err = self._make_plan(u, win[0], intent, str(np.get("search_query", "")), "sub_ai")
            if fm:
                self._add_heart_note(u, f"子AI创建计划（{slot}）：「{intent[:50]}」")
            elif err:
                logger.info(f"[{PLUGIN_NAME}] 子AI计划被拒：{err[:60]}")
        processed = {id(turn) for turn in pending}
        u['buffer'] = [turn for turn in u['buffer'] if id(turn) not in processed]
        self._save()
        logger.info(f"[{PLUGIN_NAME}] 会话总结完成：{summary[:40]}")

    # ---------- DeepSeek 联网搜索 ----------

    async def _web_search(self, query: str, ori_question: str = "") -> str:
        if not await self._active():
            return '无（主动陪伴已停用）'
        key = str(self._cfg("search_api_key", "") or "").strip()
        if not key:
            return "无（未配置搜索 API Key）"
        query = (query or "").strip()[:128]
        if not query:
            return "无"
        # 同一搜索词 30 分钟内复用缓存，避免重复调用搜索 API
        cached = self._search_cache.get(query)
        if cached and time.time() - cached[0] < 1800:
            return cached[1]
        url = str(self._cfg("search_api_url", "") or "https://api.deepseek.com/v1/tools/search").strip()
        count = max(1, min(10, int(self._cfg("search_count", 5))))
        payload = {"query": query, "count": count, "need_content": False}
        if ori_question:
            payload["ori_question"] = ori_question[:128]
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.post(
                    url,
                    allow_redirects=False,
                    json=payload,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                ) as r:
                    if r.status != 200:
                        return '无（搜索请求失败）'
                    data = await r.json(content_type=None)
            results = data.get("results") if isinstance(data, dict) else data
            lines = []
            for it in (results or [])[:count]:
                title = str(it.get("title", ""))[:60]
                summ = str(it.get("summary") or it.get("snippet") or "")[:150]
                site = it.get("site_name") or ""
                date = str(it.get("date") or "")[:10]
                lines.append(f"- {title}（{site} {date}）：{summ}")
            text = "\n".join(lines[:3]) if lines else "无搜索结果"
            self._search_cache[query] = (time.time(), text)
            if len(self._search_cache) > 20:
                oldest = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                self._search_cache.pop(oldest, None)
            return text
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 搜索失败: {e}")
            return "无（搜索失败）"

    def _resolve_search_query(self, sq):
        """只有 AI 明确设置了搜索内容才联网；空/无 = 不搜索（无默认搜索）"""
        sq = str(sq or "").strip()
        if not sq or sq in ("无", "none", "不搜索", "不需要"):
            return None
        return sq

    # ---------- 消息内容生成（定时问候 / 心流 统一走这里） ----------

    async def _craft_and_send(self, u, kind: str, note, now: float,
                              search_query: str = "", allow_active: bool = False,
                              window_txt: str = "", skip_gate: bool = False, item=None):
        """用子模型 + 当前人格 + 最近上下文 + 联网搜索，斟酌并发送一条主动消息"""
        umo = u["umo"]
        if not u.get('enabled') or not await self._active():
            return None
        snapshot = dict(item) if item else None
        # 发送前最后一刻复查：用户正在聊天则放弃
        if not allow_active and self._is_user_active(u, time.time()):
            logger.info(f"[{PLUGIN_NAME}] 发送前复查：用户正在聊天，放弃（{kind}）")
            return None
        provider_id = await self._provider_id(umo)
        if not provider_id:
            logger.warning(f"[{PLUGIN_NAME}] 无可用模型，跳过主动消息")
            return None
        persona_prompt, persona_name = await self._get_persona(umo)
        if persona_prompt:
            system = persona_prompt + "\n\n" + SUBAI_RULES
        else:
            system = "你是用户的 AI 好友。\n\n" + SUBAI_RULES
        ctx_lines = await self._recent_context(u, 20)
        # 联网搜索：只有 AI 建计划时明确设置了搜索词才搜，平时一律不搜
        search_section = "无（本次未启用联网搜索，不要提任何时事/新闻）"
        q = self._resolve_search_query(search_query)
        if q:
            material = await self._web_search(q, ori_question=str(note or "")[:128] or None)
            search_section = f"搜索词：{q}\n{material}"
        last_ask = (
            datetime.fromtimestamp(u["last_ask_ts"]).strftime("%m-%d %H:%M")
            if u.get("last_ask_ts") else "从未"
        )
        un = int(u.get("unanswered_asks", 0) or 0)
        tone_hint = ""
        if un == 1:
            tone_hint = (
                "你上次主动发的消息他到现在还没回。这条语气可以带一点点小委屈/小情绪"
                "（比如「怎么都不回我消息呀」的感觉），轻轻一句就好，不要过度。"
            )
        elif un >= 2:
            tone_hint = (
                f"你已经连续 {un} 次主动找他都没有得到回复。这条可以带更明显的小生气"
                f"（比如「你什么意思嘛，都不回我消息」的感觉），但底色还是关心他，"
                f"不许辱骂冷嘲，整条消息只表达一次这种情绪。"
            )
        note_txt = f"\n【这一次的念头（心流，照此斟酌）】\n{note}\n" if note else ""
        prompt = (
            f"现在是 {datetime.fromtimestamp(now).strftime('%Y-%m-%d %H:%M')}（{kind}触发）。\n"
            f"用户称呼：{u.get('name') or '未知'}\n"
            f"{note_txt}\n"
            f"【历史会话总结（旧→新）】\n{self._summaries_text(u)}\n\n"
            f"【进行中的关心话题】{self._topics_text(u)}\n\n"
            f"【用户兴趣】{'、'.join(u.get('interests', [])) or '无'}\n\n"
            f"【最近对话上下文（旧→新，最多20条）】\n" + "\n".join(ctx_lines) + "\n\n"
            f"【联网搜索素材（只有给了搜索词才有；没有就别提任何时事）】\n{search_section}\n\n"
            f"【上一次主动问候时间】{last_ask}\n"
            + (f"【重要语气要求】{tone_hint}\n" if tone_hint else "")
            + "\n"
            "请输出 JSON：\n"
            '{"send": true或false（此刻不适合打扰就 false）,\n'
            ' "content": "要发送的一条消息，30~70字，符合人格语气"}\n'
            "只输出 JSON。"
        )
        data = await self._llm_json(provider_id, system, prompt, u=u, kind=f"文案生成-{kind}")
        if not isinstance(data, dict):
            logger.warning(f"[{PLUGIN_NAME}] 主动消息返回不是 JSON，跳过")
            return None
        max_len = int(self._cfg("max_message_length", 120))
        content = str(data.get("content", "")).strip().strip('"「」')[:max_len]
        if data.get('send') is not True or not isinstance(data.get('content'), str) or not content:
            logger.info(f"[{PLUGIN_NAME}] 子模型判断此刻不打扰（{kind}）")
            return None
        # 重要度闸门：独立子AI打分 50~100 = 发送概率%，随机决定发不发（正式消息都会经过）
        if not skip_gate:
            wtxt = window_txt or datetime.fromtimestamp(now).strftime("%H:%M")
            send_ok, gate = await self._importance_gate(u, content, wtxt)
            if not send_ok:
                u.setdefault("forgot", []).append({
                    "content": content[:200], "window": wtxt, "ts": time.time(),
                    "score": (gate or {}).get("score"),
                    "reason": (gate or {}).get("reason", ""),
                    "synced": False,
                })
                u["forgot"] = u["forgot"][-10:]
                self._save()
                logger.info(f"[{PLUGIN_NAME}] 本次未达到发送条件，已跳过")
                return None
        def ready():
            if self._find_user(umo) is not u or not u.get('enabled'):
                return False
            if allow_active:
                return True
            at = time.time()
            if self._is_user_active(u, at):
                return False
            plan = u.get('plan') or {}
            if plan.get('asks_sent', 0) >= self._allowed_asks(u):
                return False
            if item:
                jobs = u.get('future_msgs', []) if kind == '心流' else plan.get('slots', {}).values()
                return item == snapshot and any(row is item for row in jobs) and at <= item['we']
            return True

        ok = await self._deliver(umo, u, content, ready=ready)
        if ok:
            logger.info(f"[{PLUGIN_NAME}] 已取得{kind}发送回执")
            return content
        return None

    # ---------- 指令 ----------

    def _clear_user(self, u):
        # Replace the object so stale generation jobs lose their reference.
        clean = dict(u)
        for key in ('summaries','topics','interests','buffer','future_msgs','heart_notes','pending_sync','forgot','ai_logs'):
            clean[key] = []
        clean.update(jealous=False, last_summary_ts=0, sum_fail=0)
        self.state['users'][u['umo']] = clean
        self._save()

    async def _test_send(self, umo):
        await self._send_job(umo, test=True)

    async def zhudong(self, event: AstrMessageEvent, action: str = '状态'):
        if not self._matches(event):
            return
        umo = event.unified_msg_origin
        action = (action or '状态').strip().lower()
        if action in ('开启','打开','开','on','关闭','关','off'):
            enabled = action in ('开启','打开','开','on')
            u = self._enroll(event, explicit=True)
            u.update(enabled=enabled, off_by='' if enabled else 'user_cmd')
            if enabled:
                u.update(streak=0, last_activity_ts=time.time(), last_user_ts=time.time())
            self._save()
            yield event.plain_result('✅ 主动陪伴已开启' if enabled else '🔕 主动陪伴已关闭')
        elif action in ('一次','一天一次','三次','一天三次','测试'):
            if not self.user_enabled(event):
                yield event.plain_result('请先使用「主动 开启」加入主动陪伴。')
                return
            u = self._enroll(event)
            if action == '测试':
                ok = self._spawn(umo, self._test_send)
                yield event.plain_result('🤖 正在让子模型生成测试消息…' if ok else '已有发送任务执行中。')
            else:
                u.update(frequency_pending=True, frequency_hint=action)
                self._save()
                yield event.plain_result('已记录你的偏好，子 AI 会结合最近对话调整频率。')
        elif action in ('清除','清空'):
            u = self._find_user(umo)
            if u:
                self._clear_user(u)
            yield event.plain_result('🧹 已清除全部总结、话题、兴趣与心流记录')
        else:
            u = self.state["users"].get(umo)
            if not u:
                yield event.plain_result("还没有记录，先跟机器人聊几句吧～")
                return
            plan = u.get("plan") or {}
            slots_txt = []
            for key, _, label in SLOT_DEFS:
                s = (plan.get("slots") or {}).get(key)
                if not s:
                    continue
                status = "已发" if s["done"] else ("跳过" if s["skip"] else "待发")
                slots_txt.append(f"{label} {datetime.fromtimestamp(s['t']).strftime('%H:%M')}（{status}）")
            pend = [
                f"{m['id']}→{datetime.fromtimestamp(m.get('ws', m['trigger_ts'])).strftime('%m-%d %H:%M')}"
                f"-{datetime.fromtimestamp(m.get('we', m['trigger_ts'])).strftime('%H:%M')}"
                for m in u.get("future_msgs", []) if not m.get("done")
            ]
            yield event.plain_result(
                f"📋 主动陪伴状态\n"
                f"开关：{'开' if u.get('enabled') else '关'}\n"
                f"频率：一天 {u.get('daily_max') or int(self._cfg('default_daily_max', 1))} 次\n"
                f"今日计划：{'；'.join(slots_txt) or '无'}\n"
                f"待触发心流：{'；'.join(pend) or '无'}\n"
                f"连续未回：{u.get('streak', 0)} 天\n"
                f"会话总结：{len(u.get('summaries', []))} 条\n"
                f"关心话题：{self._topics_text(u)}\n"
                f"兴趣：{'、'.join(u.get('interests', [])) or '无'}"
            )

    # ---------- WebUI 面板 ----------

    def _user_view(self, u):
        now = time.time()
        plan = u.get("plan") or {}
        slots_view = []
        for key, _, label in SLOT_DEFS:
            s = (plan.get("slots") or {}).get(key)
            if not s:
                continue
            slots_view.append({
                "slot": label,
                "time": datetime.fromtimestamp(s["t"]).strftime("%H:%M"),
                "status": "已发" if s["done"] else ("跳过" if s.get("skip") else "待发"),
            })
        return {
            "umo": u["umo"],
            "name": u.get("name", ""),
            "enabled": bool(u.get("enabled")),
            "off_by": u.get("off_by", ""),
            "daily_max": max(1, min(3, int(u.get("daily_max") or self._cfg("default_daily_max", 1)))),
            "frequency_source": 'pending' if u.get('frequency_pending') else u.get('frequency_source', 'default'),
            "streak": int(u.get("streak", 0)),
            "summaries_count": len(u.get("summaries", [])),
            "topics": [t["desc"] for t in u.get("topics", []) if t.get("expire_ts", 0) > now],
            "interests": u.get("interests", []),
            "last_activity": datetime.fromtimestamp(u.get("last_activity_ts", 0)).strftime("%m-%d %H:%M") if u.get("last_activity_ts") else "无",
            "buffer_count": len(u.get("buffer", [])),
            "min_summarize_messages": int(self._cfg("min_summarize_messages", 10)),
            "token_stats": u.get("token_stats", {"total": 0, "input": 0, "output": 0, "summarize": 0, "craft": 0, "gate": 0}),
            "slots_today": slots_view,
            "asks_sent_today": int((u.get("plan") or {}).get("asks_sent", 0)),
            "last_ask": datetime.fromtimestamp(u["last_ask_ts"]).strftime("%m-%d %H:%M") if u.get("last_ask_ts") else "从未",
            "last_summary": datetime.fromtimestamp(u["last_summary_ts"]).strftime("%m-%d %H:%M") if u.get("last_summary_ts") else "从未",
            "jealous_pending": bool(u.get("jealous")),
            "pending_sync_count": sum(1 for m in u.get("pending_sync", []) if not m.get("synced")),
            "recent_summaries": [s["text"] for s in u.get("summaries", [])[-3:]],
            "forgot": [
                {
                    "window": m.get("window", ""),
                    "content": m.get("content", ""),
                    "score": m.get("score"),
                    "reason": m.get("reason", ""),
                    "synced": bool(m.get("synced")),
                }
                for m in u.get("forgot", [])[-5:]
            ],
            "plans": [
                {
                    "id": m["id"],
                    "window": datetime.fromtimestamp(m.get("ws", m["trigger_ts"])).strftime("%m-%d %H:%M")
                    + "-" + datetime.fromtimestamp(m.get("we", m["trigger_ts"])).strftime("%H:%M"),
                    "note": m.get("note", ""),
                    "search_query": m.get("search_query", ""),
                    "source": m.get("source", ""),
                    "skip": bool(m.get("skip")),
                }
                for m in u.get("future_msgs", []) if not m.get("done")
            ],
            "heart_notes": u.get("heart_notes", [])[-10:],
        }

    async def api_overview(self):
        if not self._cfg("enabled", False):
            return json_response({"enabled": False, "users": []})
        users = [self._user_view(u) for u in self.state["users"].values()]
        return json_response({
            "enabled": True,
            "version": "2.5.8",
            "token_stats": self.state.get(
                "token_stats", {"total": 0, "input": 0, "output": 0, "summarize": 0, "craft": 0, "gate": 0}
            ),
            "users": users,
        })

    def _find_user(self, umo: str):
        return self.state["users"].get(str(umo or "").strip())

    async def api_user_toggle(self):
        payload = await _read_payload()
        u = self._find_user(payload.get("umo"))
        if not u:
            return error_response("用户不存在")
        u["enabled"] = not bool(u.get("enabled"))
        if u["enabled"]:
            u["streak"] = 0
            u["off_by"] = ""
        else:
            u["off_by"] = "webui"
        self._save()
        return json_response({"enabled": u["enabled"]})

    async def api_user_freq(self):
        return error_response('问候频率由子 AI 决定，请刷新页面')

    async def api_user_clear(self):
        payload = await _read_payload()
        u = self._find_user(payload.get("umo"))
        if not u:
            return error_response("用户不存在")
        self._clear_user(u)
        return json_response({"cleared": True})

    async def api_chat_history(self):
        """查看用户真实聊天记录，同时用于诊断 NapCat 是否连通"""
        payload = await _read_payload()
        u = self._find_user(payload.get("umo"))
        if not u:
            return error_response("用户不存在")
        try:
            count = max(5, min(60, int(payload.get("count", 20))))
        except Exception:
            count = 20
        hist = await self._napcat_history(u, count, recent=False)
        if hist is None:
            return error_response('原 OneBot 账号尚未绑定、未连接或不支持好友历史接口')
        bot_qq = str(u['onebot_id'])
        peer = u['umo'].split(':', 2)[2]
        out = [{'time':datetime.fromtimestamp(m['ts']).strftime('%m-%d %H:%M'),
                'role':m['role'], 'qq':bot_qq if m['role']=='bot' else peer,
                'text':m['text'][:300]} for m in hist]
        return json_response({'connected':True, 'bot_qq':bot_qq, 'count':len(out), 'messages':out})

    async def api_user_test(self):
        payload = await _read_payload()
        u = self._find_user(payload.get('umo'))
        if not u:
            return error_response('用户不存在')
        if not await self._active() or not u.get('enabled'):
            return error_response('主动陪伴已关闭，跳过测试')
        if not self._spawn(u['umo'], self._test_send):
            return error_response('已有发送任务执行中')
        return json_response({"submitted": True})

    async def api_plan_delete(self):
        payload = await _read_payload()
        u = self._find_user(payload.get("umo"))
        if not u:
            return error_response("用户不存在")
        pid = str(payload.get("plan_id", "")).strip()
        fm = next((m for m in u.get("future_msgs", []) if m["id"] == pid), None)
        if not fm:
            return error_response("计划不存在")
        fm["done"] = True
        fm["skip"] = True
        self._save()
        return json_response({"deleted": True})

    async def api_plan_update(self):
        payload = await _read_payload()
        u = self._find_user(payload.get("umo"))
        if not u:
            return error_response("用户不存在")
        pid = str(payload.get("plan_id", "")).strip()
        fm = next((m for m in u.get("future_msgs", []) if m["id"] == pid), None)
        if not fm or fm.get("done"):
            return error_response("计划不存在")
        note = str(payload.get("note", "")).strip() or fm.get("note", "")
        trigger = str(payload.get("trigger_time", "")).strip()
        err = self._edit_plan(u, fm, note, trigger)
        if err:
            return error_response(err.removeprefix('❌ '))
        if "search_query" in payload:
            fm["search_query"] = str(payload.get("search_query", "")).strip()[:120]
        self._add_heart_note(u, f"WebUI 修改计划 {fm['id']}：「{fm['note'][:40]}」")
        self._save()
        return json_response({"updated": True})

    async def api_search_test(self):
        payload = await _read_payload()
        query = str(payload.get("query", "")).strip()
        if not query:
            return error_response("搜索词不能为空")
        result = await self._web_search(query)
        return json_response({"query": query, "result": result})
