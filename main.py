# -*- coding: utf-8 -*-
import asyncio
import copy
import functools
import hashlib
import hmac
import inspect
import json
import os
import re
import socket
import time
import uuid
import smtplib
import random
import sys
import textwrap
from email.mime.text import MIMEText
from email.header import Header
from email.utils import formataddr
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Tuple
from urllib.parse import urlencode, quote as url_quote, urljoin

import aiohttp
from aiohttp import web
import ipaddress
from pathlib import Path
from quart import jsonify, request
from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.api.message_components import Reply, Image
try:
    from astrbot.core.agent.message import TextPart
except ImportError:  # 极旧版本框架无此类，退化为 system_prompt 注入
    TextPart = None
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.star_tools import StarTools
from astrbot.core.utils.astrbot_path import get_astrbot_data_path, get_astrbot_plugin_path
from .core.proactive import ProactiveModule
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
from .core.supervisor import BrowserSupervisor
from .core.favorite import FavoriteManager
from .core.ticks_overlay import TickOverlay
from .core.action_overlay import ActionOverlay
from .core.cast_stream import CastStream
from .core.takeover import (
    TakeoverManager,
    Viewer,
    REASON_USER_END, REASON_IDLE_TIMEOUT, REASON_MAX_TIMEOUT,
    REASON_ABORTED, REASON_TEXT,
)
from .core.image_utils import convert_image_format, get_format_from_config

import mcp

PLUGIN_NAME = "astrbot_plugin_qzone_tools"


# ==================== 安全辅助 ====================

# SSRF 黑名单默认值
DEFAULT_SSRF_BLACKLIST = [
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
    "0.0.0.0/8",
    "metadata.google.internal",
    "169.254.169.254",
]

# 配置白名单 — 只允许这些字段通过 WebUI 保存
CONFIG_SAVE_WHITELIST = {
    "email_sender", "email_authorization_code", "email_smtp_server", "email_smtp_port",
    "max_memories_per_user", "max_inject_memories", "memory_inject_enabled",
    # 记忆外部 API（v5.10.0）
    "memory_api_enabled", "memory_api_host", "memory_api_port", "memory_api_token",
    "max_output_chars", "search_max_chars",
    "ai_voice_default_character", "ai_voice_max_text_length",
    "auto_input_status_enabled", "auto_input_status_timeout",
    "enable_human_typing", "typing_idle_threshold",
    "typing_initial_delay_min", "typing_initial_delay_max",
    "enabled", "group_manage_enabled", "kick_enabled", "search_enabled",
    "inject_tool_prompt_enabled", "inject_group_role_enabled",
    "inject_memory_discipline_enabled", "inject_browser_guide_enabled",
    "image_output_format", "browser_render_mode", "llm_screenshot_text_only",
    "screenshot_quality",
    "privacy_mode",
    # 工作区
    "workspace_enabled", "workspace_banned_patterns", "flash_transfer_dir",
    # 安全
    "ssrf_blocked_urls", "ssrf_custom_blocked_ranges",
    "python_run_auto_image_enabled",
    "resolve_image_restricted", "run_python_sandbox_enabled",
    "py_sandbox_unlimited",
    "docker_container_name", "napcat_container_name",
    "tool_permissions",
    # 浏览器
    "browser_type", "browser_mode", "cdp_url", "verify_browser",
    "default_url", "proxy", "viewport_size", "max_pages",
    "timeout", "zoom_factor", "max_memory_percent",
    "idle_timeout", "monitor_interval", "browser_memory_limit_mb",
    "browser_vision_gate_enabled", "browser_stealth_enabled",
    # 浏览器操作展示（v5.3.0）
    "browser_always_show_action", "browser_action_overlay_enabled",
    "browser_action_push_text",
    # 浏览器接管（v5.4.0）
    "takeover_max_seconds", "takeover_idle_seconds",
    "takeover_jpeg_quality", "takeover_max_width", "takeover_auto_detected",
    # 自定义 Python 函数工具（v5.9.0）
    "custom_tools_enabled", "custom_tools_allow_global",
    "custom_tools_max_concurrency", "custom_tools_timeout_max",
    "custom_tools_webui_admins",
}


# WebUI 返回配置时需要脱敏的字段（保存时若回传掩码则保留原值）
SENSITIVE_FIELDS = {"email_authorization_code", "memory_api_token"}

# 掩码占位符 — 前端回传此值时视为"未修改"
MASK_PLACEHOLDER = "***"

# 敏感工具 — 未在 tool_permissions 中显式配置时，默认仅管理员可用
# （全局管理员 admins_id / 群主 / 群管理）
SENSITIVE_TOOLS = {
    # 群管理
    "set_group_ban", "set_group_kick", "set_group_whole_ban", "set_group_card",
    "set_group_admin", "set_group_name", "set_group_special_title",
    "set_group_add_option", "set_group_portrait", "send_group_sign",
    "set_essence_msg", "delete_essence_msg",
    "send_group_notice", "delete_group_notice",
    "delete_group_file", "delete_group_folder", "upload_group_file",
    "create_group_file_folder", "move_group_file", "rename_group_file",
    "trans_group_file",
    # 身份与资料
    "set_qq_avatar", "set_qq_profile", "update_qq_status",
    # 高危：代码执行 / 文件外发 / 删除
    "delete_friend", "run_python_code", "delete_workspace_file", "send_file",
    # 对外发消息与定时
    "send_message", "schedule_message", "publish_qzone", "recall_by_reply",
    "send_qq_email", "create_scheduled_command",
    "cancel_scheduled_command", "delete_scheduled_command",
    # 文件传输
    "create_flash_task", "send_flash_msg", "send_online_file",
    "send_online_folder", "receive_online_file", "refuse_online_file",
    "cancel_online_file", "download_fileset",
    # 浏览器（资源占用高，且以机器人身份操作）
    "fetch_url", "open_page",
    "screenshot_page", "close_page", "browser_install",
    "browser_close", "browser_close_tab", "browser_visit",
    "browser_click", "browser_double_click", "browser_right_click",
    "browser_long_press", "browser_drag", "browser_input_at",
    "browser_input", "browser_hover", "browser_favorite_add",
    "browser_favorite_delete", "browser_chat",
}

# ======================================================
# 工具权限档位（4 档）
#   global     —— 全局：所有人都可用
#   groupadmin —— 群主/管理员（仅群聊）：群聊中群主/群管理员可用；
#                 私聊中该档位不生效，自动回退为 admin（超管）
#   admin      —— 超管：仅 AstrBot 全局管理员（admins_id 配置）可用
#   disabled   —— 禁用：任何人都不可用
# ======================================================
PERMISSION_LEVELS = ("global", "groupadmin", "admin", "disabled")

# 档位显示名（用于提示文案）
PERMISSION_LABELS = {
    "global": "全局",
    "groupadmin": "群主/管理员（仅群聊）",
    "admin": "超管",
    "disabled": "禁用",
}

# ======================================================
# 工具适配器（v5.7.0）：把 AstrBot 全生态的 @filter.command 命令
# 桥接为 wyc-tools 里的 AI 可调用工具
# - 工具名固定前缀，与插件自有 109 个工具天然隔离
# - 勾选状态持久化于 data_dir/adapter_tools.json（独立文件，
#   避免动态键被 AstrBot 配置完整性检查清空，同 tool_permissions 的教训）
# ======================================================
ADAPTER_TOOL_PREFIX = "Wyc_assistive_tool_"
# 单个工具名的最大长度：OpenAI / Anthropic / Gemini 的 function calling
# 均要求工具名匹配 ^[a-zA-Z0-9_-]+$ 且 ≤64 字符，超长会被 provider 直接 400
ADAPTER_TOOL_NAME_MAX = 64


# ======================================================
# 自定义 Python 函数工具（v5.9.0）
# - 用户在 WebUI 里写 Python 函数 → 注册为 AI 可调用的工具
# - 代码在**隔离子进程**中执行（-I -B + rlimit + env 白名单 + 超时 kill）
# - 状态存独立文件 custom_tools.json（动态 key，不能进 _conf_schema，同 §14.1 的教训）
# ======================================================
CUSTOM_TOOL_PREFIX = "Wyc_custom_tool_"
CUSTOM_TOOL_NAME_MAX = 64
CUSTOM_TOOL_ENTRY_DEFAULT = "main"
CUSTOM_TOOL_TIMEOUT_DEFAULT = 30
CUSTOM_TOOL_TIMEOUT_MAX = 120
CUSTOM_TOOL_CODE_MAX_BYTES = 256 * 1024     # 单份源码上限
CUSTOM_TOOL_MAX_COUNT = 50                  # 工具总数上限

# 静态检测的禁用模块集合。
# ⚠️ 与 core/custom_runner.py 的 BANNED_MODULES 必须保持一致：
# 后者在 `-I` 隔离子进程里运行，无法 import 本模块，只能各自维护一份。
# 启动时 _check_runner_banned_sync() 会比对并告警（不影响运行，宿主侧检测仍是第一道防线）。
_BANNED_MODULES = frozenset({
    "subprocess", "os", "sys", "shutil", "ctypes", "multiprocessing",
    "socket", "http", "ftplib", "smtplib", "pty", "signal", "resource",
    "importlib", "pickle", "marshal", "builtins", "gc",
})

def _normalize_ip_literal(hostname: str) -> Optional[str]:
    """把十进制/八进制/十六进制等非标准 IP 写法归一化成标准点分十进制。

    返回归一化后的 IP 字符串；无法识别为 IP 时返回 None。
    """
    host = hostname.strip().strip("[]")
    if not host:
        return None

    # 纯数字形式：http://2130706433/ == 127.0.0.1
    if host.isdigit():
        try:
            value = int(host, 10)
            if 0 <= value <= 0xFFFFFFFF:
                return str(ipaddress.IPv4Address(value))
        except (ValueError, ipaddress.AddressValueError):
            return None
        return None

    # 十六进制形式：http://0x7f000001/
    if host.lower().startswith("0x"):
        try:
            value = int(host, 16)
            if 0 <= value <= 0xFFFFFFFF:
                return str(ipaddress.IPv4Address(value))
        except (ValueError, ipaddress.AddressValueError):
            return None
        return None

    # 含点的混合进制形式：0177.0.0.1 / 0x7f.1.1.1 / 2130706433
    parts = host.split(".")
    if len(parts) == 4:
        octets = []
        for part in parts:
            try:
                if part.lower().startswith("0x"):
                    octets.append(int(part, 16))
                elif len(part) > 1 and part.startswith("0"):
                    octets.append(int(part, 8))
                else:
                    octets.append(int(part, 10))
            except ValueError:
                return None
        if all(0 <= o <= 255 for o in octets):
            return ".".join(str(o) for o in octets)

    return None


# 需要视觉能力的工具 —— 仅多模态（支持图像输入）的模型可用
# 这些工具的输出依赖截图，纯文本模型无法使用
VISION_REQUIRED_TOOLS = {
    "open_page", "screenshot_page", "close_page",
    "browser_search", "browser_visit", "browser_click",
    "browser_double_click", "browser_right_click",
    "browser_long_press", "browser_drag", "browser_input_at",
    "browser_input", "browser_hover", "browser_scroll", "browser_wait",
    "browser_zoom", "browser_screenshot", "browser_back",
    "browser_forward", "browser_tabs", "browser_close_tab",
    "browser_close", "browser_chat", "browser_favorite_list",
    "browser_favorite_add", "browser_favorite_delete",
}

# 视觉模型名启发式（provider 未声明 modalities 时的兜底判定）
_VISION_MODEL_PATTERNS = (
    "gpt-4o", "gpt-4.1", "gpt-4-turbo", "gpt-4-vision", "gpt-5", "o3", "o4",
    "chatgpt-4o", "vision", "-vl", "vl-", "qwen-vl", "qvq", "gemini",
    "claude-3", "claude-4", "claude-opus", "claude-sonnet", "claude-haiku",
    "minimax-v", "abab", "doubao-vision", "step-1v", "step-3", "yi-vision",
    "internvl", "minicpm-v", "llama-3.2-vision", "pixtral", "molmo",
    "grok-4", "grok-vision", "mimo-vision", "4v",
)

# GLM 系列视觉版本（glm-4v / glm4v / glm-4.5v / glm-4.6v / glm-5v ...）
_VISION_GLM_RE = re.compile(r"glm[-.]?\d+(?:\.\d+)?v", re.IGNORECASE)


def _model_looks_visual(model_name: str) -> bool:
    """按模型名启发式判断是否为视觉模型。"""
    name = (model_name or "").lower()
    if any(p in name for p in _VISION_MODEL_PATTERNS):
        return True
    return bool(_VISION_GLM_RE.search(name))


def _is_ip_blocked(hostname: str, blocked_ranges: list) -> bool:
    """检查 hostname 是否命中 SSRF 黑名单。支持 CIDR、精确域名、非标准 IP 写法。"""
    # 先尝试归一化非标准写法（十进制/八进制/十六进制/IPv6 映射）
    normalized = _normalize_ip_literal(hostname)
    candidates = [hostname]
    if normalized and normalized != hostname:
        candidates.insert(0, normalized)

    for cand in candidates:
        try:
            ip = ipaddress.ip_address(cand)
        except ValueError:
            continue

        # IPv4-mapped IPv6（::ffff:127.0.0.1）解包成 IPv4 再判
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped

        for cidr in blocked_ranges:
            try:
                if ip in ipaddress.ip_network(cidr, strict=False):
                    return True
            except ValueError:
                pass
        # 未配 CIDR 时，也拦私有/回环/链路本地/保留地址
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return True
        return False

    # 非 IP 字面量：按域名精确/后缀匹配
    hn = hostname.lower().strip(".")
    for entry in blocked_ranges:
        if "/" in entry:
            continue
        entry_l = entry.lower()
        if hn == entry_l or hn.endswith("." + entry_l):
            return True
    return False


async def _resolve_and_check_host(hostname: str, blocked_ranges: list) -> Optional[str]:
    """解析域名的所有 A/AAAA 记录，任一命中黑名单即阻断（防 DNS rebinding）。"""
    if _is_ip_blocked(hostname, blocked_ranges):
        return f"URL 被安全策略阻断: {hostname} 命中 SSRF 黑名单"

    # 非 IP 字面量才需要 DNS 解析
    try:
        ipaddress.ip_address(hostname.strip("[]"))
        return None
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM),
            timeout=5,
        )
    except Exception:
        return None

    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return f"URL 被安全策略阻断: {hostname} 解析到内网地址 {addr}"
        for cidr in blocked_ranges:
            try:
                if ip in ipaddress.ip_network(cidr, strict=False):
                    return f"URL 被安全策略阻断: {hostname} 解析到 {addr} 命中黑名单"
            except ValueError:
                pass
    return None


def _check_ssrf(url: str, blocked_ranges: list) -> Optional[str]:
    """同步版 SSRF 检查（仅做字面量判断，用于快速拦截）。"""
    from urllib.parse import urlparse
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    hostname = parsed.hostname
    if not hostname:
        return None
    if _is_ip_blocked(hostname, blocked_ranges):
        return f"URL 被安全策略阻断: {hostname} 命中 SSRF 黑名单"
    return None


def _safe_error_msg(e: Exception) -> str:
    """返回脱敏的错误信息。"""
    msg = str(e)
    msg = re.sub(r"/[/\\w.-]+\.py", "[internal]", msg)
    msg = re.sub(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}", "[redacted]", msg)
    if len(msg) > 200:
        msg = msg[:200] + "..."
    return msg or "操作失败"


async def _safe_call_action(client, action: str, timeout: float = 30, **params):
    """模块级 NapCat API 调用封装（带超时）。

    供没有 config 访问能力的类（QzoneSession / QQStatusManager /
    ScheduledCommandExecutor）使用，避免 NapCat 无响应时永久挂起。
    """
    return await asyncio.wait_for(
        client.call_action(action, **params), timeout=max(float(timeout), 1.0)
    )


class MemoryManager:
    def __init__(self, data_dir: str, max_memories_per_user: int = 100):
        self.data_dir = data_dir
        self.max_memories_per_user = max_memories_per_user
        self._lock = asyncio.Lock()
        self._file_path = os.path.join(data_dir, "memories.json")
        self._ensure_file()

    def _ensure_file(self):
        os.makedirs(self.data_dir, exist_ok=True)
        if not os.path.exists(self._file_path):
            self._save_data({"memories": []})

    def _load_data(self) -> dict:
        try:
            with open(self._file_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            # 修复：解析失败不再静默回空（会导致下次保存清空全部记忆），
            # 先把损坏文件改名留底（已存在同名留底则跳过，避免覆盖），再返回空。
            try:
                backup_path = self._file_path + ".bak-corrupt"
                if os.path.exists(self._file_path) and not os.path.exists(backup_path):
                    os.replace(self._file_path, backup_path)
                    logger.error(
                        f"[MemoryManager] memories.json 解析失败，已留底到 {backup_path}: {_safe_error_msg(e)}"
                    )
                elif os.path.exists(self._file_path):
                    logger.error(
                        f"[MemoryManager] memories.json 解析失败且留底已存在，原文件保留未动: {_safe_error_msg(e)}"
                    )
            except Exception as backup_err:
                logger.error(f"[MemoryManager] memories.json 留底失败: {_safe_error_msg(backup_err)}")
            return {"memories": []}

    def _save_data(self, data: dict):
        # 修复：改为 tmp 文件 + os.replace 原子写，避免写入中途损坏后丢失全部记忆
        tmp_path = self._file_path + ".tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self._file_path)

    def _get_timestamp(self) -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    async def _cleanup_if_needed(self, user_id: str):
        if self.max_memories_per_user <= 0:
            return
        data = self._load_data()
        memories = data.get("memories", [])
        user_memories = [m for m in memories if m.get("user_id") == str(user_id)]
        if len(user_memories) > self.max_memories_per_user:
            user_memories.sort(key=lambda x: x.get("updated_at", ""))
            # 修复：用 .get("id") 并跳过 None，避免缺 id 键时 KeyError
            to_delete_ids = [mid for mid in (m.get("id") for m in user_memories[:len(user_memories) - self.max_memories_per_user]) if mid is not None]
            memories = [m for m in memories if m.get("id") not in to_delete_ids]
            self._save_data({"memories": memories})
            logger.info(f"[MemoryManager] 已清理用户 {user_id} 的 {len(to_delete_ids)} 条旧记忆")

    async def add_memory(self, user_id: str, content: str, tags: list = None, importance: int = 5) -> str:
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            memory_id = str(uuid.uuid4())[:8]
            new_memory = {
                "id": memory_id,
                "user_id": str(user_id),
                "content": content,
                "tags": tags or [],
                "importance": max(1, min(10, importance)),
                "created_at": self._get_timestamp(),
                "updated_at": self._get_timestamp()
            }
            memories.append(new_memory)
            self._save_data({"memories": memories})
            await self._cleanup_if_needed(user_id)
            logger.info(f"[MemoryManager] 添加记忆成功: {memory_id} 用户: {user_id}")
            return memory_id

    async def update_memory(self, memory_id: str, content: str = None, tags: list = None, importance: int = None) -> bool:
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            for memory in memories:
                if memory.get("id") == memory_id:
                    if content is not None:
                        memory["content"] = content
                    if tags is not None:
                        memory["tags"] = tags
                    if importance is not None:
                        memory["importance"] = max(1, min(10, importance))
                    memory["updated_at"] = self._get_timestamp()
                    self._save_data({"memories": memories})
                    return True
            return False

    async def delete_memory(self, memory_id: str) -> bool:
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            original_len = len(memories)
            memories = [m for m in memories if m.get("id") != memory_id]
            if len(memories) < original_len:
                self._save_data({"memories": memories})
                return True
            return False

    async def get_memories(self, user_id: str = None, keyword: str = None,
                          limit: int = 10, sort_by: str = "updated_at") -> List[dict]:
        data = self._load_data()
        memories = data.get("memories", [])
        if user_id:
            memories = [m for m in memories if m.get("user_id") == str(user_id)]
        if keyword:
            keyword_lower = keyword.lower()
            filtered = []
            for m in memories:
                if keyword_lower in m.get("content", "").lower() or any(keyword_lower in tag.lower() for tag in m.get("tags", [])):
                    filtered.append(m)
            memories = filtered
        if sort_by == "importance":
            memories.sort(key=lambda x: x.get("importance", 0), reverse=True)
        elif sort_by in ["updated_at", "created_at"]:
            memories.sort(key=lambda x: x.get(sort_by, ""), reverse=True)
        return memories[:limit]

    async def get_memory_by_id(self, memory_id: str) -> Optional[dict]:
        memories = await self.get_memories(limit=10000)
        for m in memories:
            if m.get("id") == memory_id:
                return m
        return None

    async def get_latest_memories_for_inject(self, user_id: str, count: int = 5) -> List[dict]:
        return await self.get_memories(user_id=user_id, limit=count, sort_by="updated_at")

    # ==================== 增强管理能力（v5.3.0） ====================

    async def get_stats(self) -> dict:
        """统计概览：总数、用户数、标签分布、重要度分布。"""
        data = self._load_data()
        memories = data.get("memories", [])
        by_user: Dict[str, int] = {}
        by_tag: Dict[str, int] = {}
        by_importance: Dict[str, int] = {}
        for m in memories:
            uid = str(m.get("user_id", ""))
            by_user[uid] = by_user.get(uid, 0) + 1
            for tag in (m.get("tags") or []):
                by_tag[tag] = by_tag.get(tag, 0) + 1
            imp = int(m.get("importance", 5) or 5)
            key = "高(8-10)" if imp >= 8 else ("中(4-7)" if imp >= 4 else "低(1-3)")
            by_importance[key] = by_importance.get(key, 0) + 1

        top_users = sorted(by_user.items(), key=lambda kv: kv[1], reverse=True)[:20]
        top_tags = sorted(by_tag.items(), key=lambda kv: kv[1], reverse=True)[:20]
        return {
            "total": len(memories),
            "user_count": len(by_user),
            "tag_count": len(by_tag),
            "top_users": [{"user_id": u, "count": c} for u, c in top_users],
            "top_tags": [{"tag": t, "count": c} for t, c in top_tags],
            "by_importance": by_importance,
        }

    async def list_users(self) -> List[dict]:
        """列出所有有记忆的用户及其条数。"""
        data = self._load_data()
        counters: Dict[str, int] = {}
        for m in data.get("memories", []):
            uid = str(m.get("user_id", ""))
            counters[uid] = counters.get(uid, 0) + 1
        return [
            {"user_id": u, "count": c}
            for u, c in sorted(counters.items(), key=lambda kv: kv[1], reverse=True)
        ]

    async def list_tags(self) -> List[dict]:
        """列出所有标签及其出现次数。"""
        data = self._load_data()
        counters: Dict[str, int] = {}
        for m in data.get("memories", []):
            for tag in (m.get("tags") or []):
                counters[tag] = counters.get(tag, 0) + 1
        return [
            {"tag": t, "count": c}
            for t, c in sorted(counters.items(), key=lambda kv: kv[1], reverse=True)
        ]

    async def batch_delete(self, memory_ids: List[str]) -> int:
        """批量删除，返回实际删除条数。"""
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            ids = {str(i) for i in memory_ids}
            remain = [m for m in memories if str(m.get("id")) not in ids]
            deleted = len(memories) - len(remain)
            if deleted:
                self._save_data({"memories": remain})
            return deleted

    async def batch_update_importance(self, memory_ids: List[str], importance: int) -> int:
        """批量调整重要度，返回实际改动条数。"""
        importance = max(1, min(10, int(importance)))
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            ids = {str(i) for i in memory_ids}
            changed = 0
            for m in memories:
                if str(m.get("id")) in ids:
                    m["importance"] = importance
                    m["updated_at"] = self._get_timestamp()
                    changed += 1
            if changed:
                self._save_data({"memories": memories})
            return changed

    async def batch_add_tag(self, memory_ids: List[str], tag: str) -> int:
        """批量追加标签，返回实际改动条数。"""
        tag = (tag or "").strip()
        if not tag:
            return 0
        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            ids = {str(i) for i in memory_ids}
            changed = 0
            for m in memories:
                if str(m.get("id")) in ids:
                    tags = list(m.get("tags") or [])
                    if tag not in tags:
                        tags.append(tag)
                        m["tags"] = tags
                        m["updated_at"] = self._get_timestamp()
                        changed += 1
            if changed:
                self._save_data({"memories": memories})
            return changed

    async def find_duplicates(self) -> List[dict]:
        """找出内容完全重复的记忆分组（按 user_id + 内容归一化）。"""
        data = self._load_data()
        groups: Dict[str, List[dict]] = {}
        for m in data.get("memories", []):
            key = f"{m.get('user_id')}::{(m.get('content') or '').strip().lower()}"
            groups.setdefault(key, []).append(m)
        result = []
        for key, items in groups.items():
            if len(items) > 1:
                items.sort(key=lambda x: x.get("created_at", ""))
                result.append({
                    "user_id": items[0].get("user_id"),
                    "content": items[0].get("content"),
                    "count": len(items),
                    "keep_id": items[0].get("id"),
                    "remove_ids": [i.get("id") for i in items[1:]],
                })
        return result

    async def deduplicate(self) -> int:
        """一键去重：同用户下内容重复的记忆只保留最早一条。返回删除条数。"""
        dup_groups = await self.find_duplicates()
        remove_ids = [rid for g in dup_groups for rid in g["remove_ids"]]
        if not remove_ids:
            return 0
        return await self.batch_delete(remove_ids)

    async def export_all(self) -> dict:
        """导出全部记忆（用于备份）。"""
        return self._load_data()

    async def import_merge(self, payload: Any) -> tuple[int, int]:
        """
        导入记忆并合并（按 id 去重）。

        :return: (新增条数, 跳过条数)
        """
        if isinstance(payload, dict):
            incoming = payload.get("memories", [])
        elif isinstance(payload, list):
            incoming = payload
        else:
            incoming = []
        if not isinstance(incoming, list):
            return 0, 0

        async with self._lock:
            data = self._load_data()
            memories = data.get("memories", [])
            existing_ids = {str(m.get("id")) for m in memories}
            added = skipped = 0
            for m in incoming:
                if not isinstance(m, dict):
                    skipped += 1
                    continue
                mid = str(m.get("id") or "")
                content_val = str(m.get("content") or "").strip()
                if not mid or not content_val:
                    skipped += 1
                    continue
                if mid in existing_ids:
                    skipped += 1
                    continue
                memories.append({
                    "id": mid,
                    "user_id": str(m.get("user_id", "")),
                    "content": content_val,
                    "tags": list(m.get("tags") or []),
                    "importance": max(1, min(10, int(m.get("importance", 5) or 5))),
                    "created_at": m.get("created_at") or self._get_timestamp(),
                    "updated_at": m.get("updated_at") or self._get_timestamp(),
                })
                existing_ids.add(mid)
                added += 1
            if added:
                self._save_data({"memories": memories})
            return added, skipped


class MemoryApiServer:
    """记忆外部 API 服务（v5.10.0）

    独立轻量 HTTP 服务：外部程序传 QQ 号即可拉取该用户的全部记忆。
    - 为什么不挂 AstrBot 的 register_web_api：那些路由挂在 WebUI 仪表盘
      /api/* 之下，受 JWT 登录鉴权保护，外部脚本无法直接调用；而 AstrBot v5
      的 Open API 是固定端点集（chat/im/config），插件无法注册新端点 ——
      所以只能自建 HTTP 服务。
    - 端点：GET /memories?user_id=<QQ号>[&keyword=xx][&limit=N]
            DELETE /memories/{记忆ID}（删除单条，需要令牌）
    - 安全：必须配置 memory_api_token 才放行（Bearer 头或 ?token= 均可，
      恒时比较防时序侧信道）；token 未配置时所有请求一律 403。
    - 配置引用插件主 config 字典，token 改动即时生效；host/port/enabled
      变化需由外部调用 restart（见 QzoneTools._sync_memory_api_server）。
    """

    # 单次返回上限：防止 limit 参数被滥用来打爆内存（记忆本身有每用户上限兜底）
    MAX_LIMIT = 100000

    def __init__(self, memory_manager: "MemoryManager", config: dict):
        self.memory_manager = memory_manager
        self.config = config  # 直接引用主配置：token 热改即时生效
        self._runner: Optional[web.AppRunner] = None
        self.host: str = ""
        self.port: int = 0

    @property
    def token(self) -> str:
        return str(self.config.get("memory_api_token", "") or "").strip()

    def _check_token(self, request: "web.Request") -> bool:
        expected = self.token
        if not expected:
            return False  # 未配置令牌 = 一律拒绝
        supplied = ""
        auth = request.headers.get("Authorization", "").strip()
        if auth.startswith("Bearer "):
            supplied = auth[len("Bearer "):].strip()
        elif auth.startswith("ApiKey "):
            supplied = auth[len("ApiKey "):].strip()
        if not supplied:
            supplied = str(request.query.get("token", "") or "").strip()
        # 编码成 bytes 再比较：compare_digest 对非 ASCII 字符串会抛 TypeError
        return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

    async def _handle_memories(self, request: "web.Request"):
        if not self._check_token(request):
            reason = (
                "服务未配置访问令牌（memory_api_token），已拒绝访问"
                if not self.token else "访问令牌无效"
            )
            return web.json_response(
                {"success": False, "error": reason},
                status=403,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        user_id = str(request.query.get("user_id", "") or "").strip()
        if not user_id:
            return web.json_response(
                {"success": False, "error": "缺少 user_id 参数（QQ 号）"},
                status=400,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        keyword = str(request.query.get("keyword", "") or "").strip() or None
        try:
            limit = int(request.query.get("limit", "0") or 0)
        except (TypeError, ValueError):
            limit = 0
        if limit <= 0 or limit > self.MAX_LIMIT:
            limit = self.MAX_LIMIT  # 不传 limit = 拉取全部
        memories = await self.memory_manager.get_memories(
            user_id=user_id, keyword=keyword, limit=limit
        )
        return web.json_response(
            {
                "success": True,
                "user_id": user_id,
                "keyword": keyword,
                "count": len(memories),
                "memories": memories,
            },
            dumps=lambda d: json.dumps(d, ensure_ascii=False),
        )

    async def start(self):
        """启动服务。可重复调用（幂等）；端口占用抛异常由调用方处理。"""
        if self._runner is not None:
            return
        self.host = str(self.config.get("memory_api_host", "0.0.0.0") or "0.0.0.0").strip() or "0.0.0.0"
        try:
            self.port = int(self.config.get("memory_api_port", 6190))
        except (TypeError, ValueError):
            self.port = 6190
        if self.port <= 0 or self.port > 65535:
            self.port = 6190
        app = web.Application()
        app.router.add_get("/memories", self._handle_memories)
        app.router.add_delete("/memories/{memory_id}", self._handle_delete_memory)
        app.router.add_get("/", self._handle_index)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except Exception:
            # 修复：端口占用等启动失败时，清理已 setup 的 runner，避免泄漏
            try:
                await runner.cleanup()
            except Exception as cleanup_err:
                logger.warning(f"[MemoryAPI] 启动失败后清理 runner 异常: {cleanup_err}")
            self._runner = None
            raise
        self._runner = runner

    async def _handle_delete_memory(self, request: "web.Request"):
        """DELETE /memories/{记忆ID}：删除单条记忆（需要令牌，破坏性操作）。

        记忆 ID 可先通过 GET /memories?user_id=<QQ号> 查到。
        不提供编辑与创建 —— 外部 API 保持只读 + 可删的最小面。
        """
        if not self._check_token(request):
            return web.json_response(
                {"success": False, "error": "访问令牌无效"},
                status=403,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        memory_id = str(request.match_info.get("memory_id", "") or "").strip()
        if not memory_id:
            return web.json_response(
                {"success": False, "error": "缺少记忆 ID"},
                status=400,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        ok = await self.memory_manager.delete_memory(memory_id)
        if not ok:
            return web.json_response(
                {"success": False, "error": "记忆不存在或已删除"},
                status=404,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        logger.info(f"[MemoryAPI] 已删除记忆 {memory_id}")
        return web.json_response(
            {"success": True, "deleted_id": memory_id},
            dumps=lambda d: json.dumps(d, ensure_ascii=False),
        )

    async def _handle_index(self, request: "web.Request"):
        """根路径：返回简短的用法说明，方便外部调用者自省（同样需要令牌）。"""
        if not self._check_token(request):
            return web.json_response(
                {"success": False, "error": "访问令牌无效"},
                status=403,
                dumps=lambda d: json.dumps(d, ensure_ascii=False),
            )
        return web.json_response(
            {
                "success": True,
                "usage": "GET /memories?user_id=<QQ号>[&keyword=关键词][&limit=N]"
                         " | DELETE /memories/{记忆ID}",
                "auth": "请求头 Authorization: Bearer <token> 或 URL 参数 ?token=<token>",
            },
            dumps=lambda d: json.dumps(d, ensure_ascii=False),
        )

    async def stop(self):
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as e:
                logger.warning(f"[MemoryAPI] 服务停止异常: {_safe_error_msg(e)}")
            self._runner = None


class DatabaseManager:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, "commands_db.json")
        self.status_path = os.path.join(data_dir, "status.json")
        self.scheduled_path = os.path.join(data_dir, "scheduled_messages.json")
        self._lock = asyncio.Lock()
        self._init_storage()

    def _init_storage(self):
        os.makedirs(self.data_dir, exist_ok=True)
        if not os.path.exists(self.db_path):
            self._save_json(self.db_path, {"scheduled_commands": [], "version": "1.0"})
        if not os.path.exists(self.status_path):
            self._save_json(self.status_path, {"current_status": "online", "status_name": "在线"})
        if not os.path.exists(self.scheduled_path):
            self._save_json(self.scheduled_path, {"tasks": []})

    def _load_json(self, filepath: str, default: Any = None) -> Any:
        try:
            if os.path.exists(filepath):
                with open(filepath, 'r', encoding='utf-8') as f:
                    return json.load(f)
        except Exception as e:
            logger.error(f"[DatabaseManager] 读取文件失败: {e}")
        return default

    def _save_json(self, filepath: str, data: Any) -> bool:
        try:
            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            with open(filepath + ".tmp", 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(filepath + ".tmp", filepath)
            return True
        except Exception as e:
            logger.error(f"[DatabaseManager] 保存文件失败: {e}")
            return False

    async def save_scheduled_command(self, task_id: str, command_type: str,
                                     params: dict, execute_time: datetime,
                                     recurrence: str = "once",
                                     session_info: dict = None) -> bool:
        async with self._lock:
            db_data = self._load_json(self.db_path, {"scheduled_commands": []})
            commands = db_data.get("scheduled_commands", [])
            record = {
                "id": task_id,
                "command_type": command_type,
                "params": json.dumps(params, ensure_ascii=False),
                "execute_time": execute_time.isoformat(),
                "created_at": datetime.now().isoformat(),
                "executed": 0,
                "recurrence": recurrence,
                "session_info": session_info
            }
            for i, cmd in enumerate(commands):
                if isinstance(cmd, dict) and cmd.get('id') == task_id:
                    commands[i] = record
                    break
            else:
                commands.append(record)
            db_data["scheduled_commands"] = commands
            return self._save_json(self.db_path, db_data)

    async def get_pending_commands(self) -> List[dict]:
        db_data = self._load_json(self.db_path, {"scheduled_commands": []})
        commands = db_data.get("scheduled_commands", [])
        return [cmd for cmd in commands if isinstance(cmd, dict) and cmd.get("executed") == 0]

    async def get_all_commands(self, include_executed: bool = False) -> List[dict]:
        db_data = self._load_json(self.db_path, {"scheduled_commands": []})
        commands = db_data.get("scheduled_commands", [])
        if include_executed:
            return commands
        return await self.get_pending_commands()

    async def mark_command_executed(self, task_id: str, executed: int = 1):
        async with self._lock:
            db_data = self._load_json(self.db_path, {"scheduled_commands": []})
            commands = db_data.get("scheduled_commands", [])
            for cmd in commands:
                if isinstance(cmd, dict) and cmd.get('id') == task_id:
                    cmd['executed'] = executed
                    cmd['completed_at'] = datetime.now().isoformat()
                    break
            db_data["scheduled_commands"] = commands
            self._save_json(self.db_path, db_data)

    async def delete_command(self, task_id: str):
        async with self._lock:
            db_data = self._load_json(self.db_path, {"scheduled_commands": []})
            commands = db_data.get("scheduled_commands", [])
            commands = [cmd for cmd in commands if isinstance(cmd, dict) and cmd.get('id') != task_id]
            db_data["scheduled_commands"] = commands
            self._save_json(self.db_path, db_data)

    async def cancel_command(self, task_id: str):
        await self.mark_command_executed(task_id, 2)

    async def save_status(self, status_key: str, status_name: str, end_time: Optional[datetime]):
        async with self._lock:
            record = {
                "current_status": status_key,
                "status_name": status_name,
                "end_time": end_time.isoformat() if end_time else "",
                "updated_at": datetime.now().isoformat()
            }
            self._save_json(self.status_path, record)

    # ---------- 定时消息持久化 ----------

    async def save_scheduled_task(self, task: dict):
        """保存/更新一条定时消息（按 task_id 去重）。"""
        async with self._lock:
            db_data = self._load_json(self.scheduled_path, {"tasks": []})
            tasks = db_data.get("tasks", [])
            for i, t in enumerate(tasks):
                if isinstance(t, dict) and t.get("task_id") == task.get("task_id"):
                    tasks[i] = task
                    break
            else:
                tasks.append(task)
            db_data["tasks"] = tasks
            self._save_json(self.scheduled_path, db_data)

    async def delete_scheduled_task(self, task_id: str):
        async with self._lock:
            db_data = self._load_json(self.scheduled_path, {"tasks": []})
            tasks = [t for t in db_data.get("tasks", [])
                     if isinstance(t, dict) and t.get("task_id") != task_id]
            db_data["tasks"] = tasks
            self._save_json(self.scheduled_path, db_data)

    async def load_scheduled_tasks(self) -> List[dict]:
        """读取所有未完成、未取消的定时消息。"""
        db_data = self._load_json(self.scheduled_path, {"tasks": []})
        tasks = db_data.get("tasks", [])
        return [t for t in tasks if isinstance(t, dict)
                and not t.get("completed") and not t.get("cancelled")]

    async def load_status(self) -> Optional[dict]:
        return self._load_json(self.status_path)

    async def clear_status(self):
        await self.save_status("online", "在线", None)


class QzoneSession:
    def __init__(self):
        self.uin: str = ""
        self.cookie: str = ""
        self.gtk: str = ""
        self.client = None
        self.initialized = False

    def _cookie_to_dict(self, cookie_str: str) -> dict:
        cookie_dict = {}
        for item in cookie_str.split(';'):
            item = item.strip()
            if '=' in item:
                key, value = item.split('=', 1)
                cookie_dict[key] = value
        return cookie_dict

    def _calc_gtk(self, skey: str) -> str:
        hash_val = 5381
        for char in skey:
            hash_val += (hash_val << 5) + ord(char)
        return str(hash_val & 0x7fffffff)

    async def initialize(self, client) -> bool:
        try:
            self.client = client
            login_info = await _safe_call_action(client, 'get_login_info')
            self.uin = str(login_info.get('user_id', ''))
            if not self.uin:
                return False
            try:
                creds = await _safe_call_action(client, 'get_credentials', domain='qzone.qq.com')
                self.cookie = creds.get('cookies', '')
            except Exception:
                try:
                    cookies = await _safe_call_action(client, 'get_cookies', domain='qzone.qq.com')
                    self.cookie = cookies.get('cookies', '')
                except asyncio.CancelledError:
                    # 修复：不再吞掉取消异常，保持协程取消语义
                    raise
                except Exception:
                    return False
            if not self.cookie:
                return False
            cookie_dict = self._cookie_to_dict(self.cookie)
            key = cookie_dict.get('p_skey') or cookie_dict.get('skey')
            if not key:
                return False
            self.gtk = self._calc_gtk(key)
            self.initialized = True
            logger.info(f"[QzoneSession] 初始化成功")
            return True
        except Exception as e:
            logger.error(f"[QzoneSession] 初始化失败: {e}")
            return False

    async def ensure_initialized(self, client) -> bool:
        if self.initialized:
            return True
        return await self.initialize(client)


class QzoneAPI:
    # 图片上传接口（较脆弱，参考 astrbot_plugin_qzone 实现）
    UPLOAD_IMAGE_URL = "https://up.qzone.qq.com/cgi-bin/upload/cgi_upload_image"

    def __init__(self, session: QzoneSession):
        self.session = session

    async def _upload_image(self, image: bytes, sess: aiohttp.ClientSession = None) -> dict:
        """上传单张图片到 QQ 空间，返回 {success, pic_bo, richval, msg}。"""
        if not self.session.initialized:
            return {"success": False, "msg": "会话未初始化"}
        cookie_dict = self.session._cookie_to_dict(self.session.cookie)
        p_skey = cookie_dict.get('p_skey', '')
        skey = cookie_dict.get('skey', '')
        try:
            import base64 as _b64
            payload = {
                'filename': 'filename',
                'uploadtype': '1',
                'albumtype': '7',
                'skey': skey,
                'uin': self.session.uin,
                'p_skey': p_skey,
                'output_type': 'json',
                'base64': '1',
                'picfile': _b64.b64encode(image).decode(),
            }
            headers = {
                'Cookie': self.session.cookie,
                'Origin': 'https://user.qzone.qq.com',
                'Referer': f'https://user.qzone.qq.com/{self.session.uin}',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            }
            own_sess = sess is None
            if own_sess:
                sess = aiohttp.ClientSession()
            try:
                async with sess.post(self.UPLOAD_IMAGE_URL, data=payload,
                                     headers=headers, timeout=60) as resp:
                    text = await resp.text()
            finally:
                if own_sess:
                    await sess.close()
            # 接口可能返回 JSONP 包装（形如 _Callback({...}); ），先剥离
            body = text.strip()
            if not body.startswith("{"):
                m = re.search(r"\{.*\}", body, re.S)
                if m:
                    body = m.group(0)
            try:
                data = json.loads(body)
            except (ValueError, json.JSONDecodeError):
                return {"success": False, "msg": f"上传响应无法解析: {text[:200]}"}
            if str(data.get('ret', data.get('code', ''))) not in ('0', ''):
                return {"success": False, "msg": f"上传被拒绝: {str(data.get('msg', data))[:200]}"}
            payload_data = data.get('data') or {}
            url = payload_data.get('url', '')
            if not url or ("&bo=" not in url and "?bo=" not in url):
                return {"success": False, "msg": f"上传结果缺少图片标识: {str(data)[:200]}"}
            pic_bo = re.split(r"[?&]bo=", url, maxsplit=1)[1]
            richval = ",{},{},{},{},{},{},,{},{}".format(
                payload_data.get('albumid', ''),
                payload_data.get('lloc', ''),
                payload_data.get('sloc', ''),
                payload_data.get('type', ''),
                payload_data.get('height', ''),
                payload_data.get('width', ''),
                payload_data.get('height', ''),
                payload_data.get('width', ''),
            )
            return {"success": True, "pic_bo": pic_bo, "richval": richval, "msg": "上传成功"}
        except Exception as e:
            return {"success": False, "msg": _safe_error_msg(e)}

    async def upload_images(self, images: list) -> dict:
        """批量上传图片，返回 {success, pic_bo, richval, uploaded, msg}。"""
        images = [i for i in (images or []) if i]
        if not images:
            return {"success": True, "pic_bo": "", "richval": "", "uploaded": 0, "msg": "无图片"}
        pic_bos, richvals = [], []
        async with aiohttp.ClientSession() as sess:
            for img in images:
                res = await self._upload_image(img, sess=sess)
                if not res.get("success"):
                    return {"success": False, "uploaded": len(pic_bos), "msg": res.get("msg", "上传失败")}
                pic_bos.append(res["pic_bo"])
                richvals.append(res["richval"])
        return {
            "success": True,
            "pic_bo": ",".join(pic_bos),
            "richval": "\t".join(richvals),
            "uploaded": len(pic_bos),
            "msg": f"已上传 {len(pic_bos)} 张图片",
        }

    async def publish_post(self, text: str, images: list = None, pre_uploaded: dict = None) -> dict:
        """发表说说。

        images 为已读取的图片字节列表；pre_uploaded 可传入 upload_images() 的结果
        以避免重复上传（定时任务复用场景）。
        """
        images = [i for i in (images or []) if i]
        if not self.session.initialized:
            return {"success": False, "msg": "会话未初始化"}
        try:
            pic_bo = richval = ""
            if images or pre_uploaded:
                up = pre_uploaded or await self.upload_images(images)
                if not up.get("success"):
                    return {"success": False, "msg": f"图片上传失败：{up.get('msg', '未知原因')}"}
                pic_bo = up.get("pic_bo", "")
                richval = up.get("richval", "")
            url = f"https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_publish_v6?g_tk={self.session.gtk}"
            payload = {
                'syn_tweet_verson': '1',
                'paramstr': '1',
                'who': '1',
                'con': text,
                'feedversion': '1',
                'ver': '1',
                'ugc_right': '1',
                'to_sign': '0',
                'hostuin': self.session.uin,
                'code_version': '1',
                'format': 'json',
                'qzreferrer': f'https://user.qzone.qq.com/{self.session.uin}',
            }
            if pic_bo:
                payload['pic_bo'] = pic_bo
                payload['richtype'] = '1'
                payload['richval'] = richval
            else:
                # 无图片时保持旧接口行为，避免影响既有纯文本发布
                payload['format'] = 'fs'
            encoded_data = urlencode(payload)
            headers = {
                'Content-Type': 'application/x-www-form-urlencoded',
                'Cookie': self.session.cookie,
                'Origin': 'https://user.qzone.qq.com',
                'Referer': f'https://user.qzone.qq.com/{self.session.uin}/infocenter',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            }
            async with aiohttp.ClientSession() as sess:
                async with sess.post(url, data=encoded_data, headers=headers, timeout=30) as resp:
                    response_text = await resp.text()
                    ok = ('"code":0' in response_text or '"code": 0' in response_text
                          or '"code":0,' in response_text)
                    if not ok:
                        # 带图发布走 json，成功时返回 {"code":0,...}
                        try:
                            body = json.loads(response_text)
                            ok = str(body.get('code', '')) == '0' or bool(body.get('tid'))
                        except (ValueError, json.JSONDecodeError):
                            ok = False
                    if ok:
                        suffix = f"（含 {len(images)} 张图片）" if pic_bo else ""
                        return {"success": True, "msg": f"发表成功{suffix}"}
                    return {"success": False, "msg": f"响应: {response_text[:200]}"}
        except Exception as e:
            return {"success": False, "msg": _safe_error_msg(e)}


class ScheduledTask:
    def __init__(self, task_id: str, target_id: str, message: str, send_time: datetime,
                 chat_type: str, target_name: str = ""):
        self.task_id = task_id
        self.target_id = target_id
        self.message = message
        self.send_time = send_time
        self.chat_type = chat_type
        self.target_name = target_name
        self.cancelled = False
        self.completed = False

    def to_dict(self) -> dict:
        """序列化为可持久化的字典。"""
        return {
            "task_id": self.task_id,
            "target_id": self.target_id,
            "message": self.message,
            "send_time": self.send_time.isoformat(),
            "chat_type": self.chat_type,
            "target_name": self.target_name,
            "cancelled": self.cancelled,
            "completed": self.completed,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ScheduledTask":
        """从持久化字典恢复。send_time 解析失败时抛 ValueError。"""
        send_time = datetime.fromisoformat(str(d.get("send_time", "")))
        task = cls(
            task_id=str(d.get("task_id", "")),
            target_id=str(d.get("target_id", "")),
            message=str(d.get("message", "")),
            send_time=send_time,
            chat_type=str(d.get("chat_type", "group")),
            target_name=str(d.get("target_name", "")),
        )
        task.cancelled = bool(d.get("cancelled", False))
        task.completed = bool(d.get("completed", False))
        return task


class QQStatusManager:
    def __init__(self):
        self.current_status: Optional[str] = "online"
        self.current_status_name: str = "在线"
        self.status_end_time: Optional[datetime] = None
        self.restore_task: Optional[asyncio.Task] = None
        self.pending_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self.db_manager: Optional[DatabaseManager] = None

    def set_db_manager(self, db_manager: DatabaseManager):
        self.db_manager = db_manager

    async def restore_from_db(self, client):
        if not self.db_manager:
            return
        try:
            record = await self.db_manager.load_status()
            if not record:
                return
            status_key = record.get('current_status', 'online')
            end_time_str = record.get('end_time', '')
            if status_key == 'online' or not end_time_str:
                return
            end_time = datetime.fromisoformat(end_time_str)
            now = datetime.now()
            if end_time <= now:
                await self._force_set_online(client)
            else:
                status_info = self.get_status_info(status_key)
                if status_info:
                    self.current_status = status_key
                    self.current_status_name = status_info['name']
                    self.status_end_time = end_time
                    remain_minutes = (end_time - now).total_seconds() / 60
                    self.restore_task = asyncio.create_task(
                        self._auto_restore_online(client, int(remain_minutes))
                    )
        except Exception as e:
            logger.error(f"[QQStatusManager] 恢复状态失败: {e}")

    async def _force_set_online(self, client):
        try:
            params = {"status": 10, "ext_status": 0, "battery_status": 0}
            await _safe_call_action(client, 'set_online_status', **params)
            self.current_status = "online"
            self.current_status_name = "在线"
            self.status_end_time = None
            if self.db_manager:
                await self.db_manager.clear_status()
        except Exception as e:
            logger.error(f"[QQStatusManager] 强制恢复在线失败: {e}")

    def get_status_info(self, status_key: str) -> Optional[dict]:
        BASIC_STATUS = {
            "online": {"name": "在线", "status": 10, "ext": 0},
            "qme": {"name": "Q我吧", "status": 60, "ext": 0},
            "away": {"name": "离开", "status": 30, "ext": 0},
            "busy": {"name": "忙碌", "status": 50, "ext": 0},
            "dnd": {"name": "请勿打扰", "status": 70, "ext": 0},
            "invisible": {"name": "隐身", "status": 40, "ext": 0},
        }
        FUN_STATUS = {
            "listening": {"name": "听歌中", "status": 10, "ext": 1028},
            "sleeping": {"name": "睡觉中", "status": 10, "ext": 1016},
            "studying": {"name": "学习中", "status": 10, "ext": 1018},
        }
        if status_key in BASIC_STATUS:
            return BASIC_STATUS[status_key]
        return FUN_STATUS.get(status_key)

    def get_current_status_desc(self) -> str:
        if self.current_status == "online":
            return "当前状态：在线"
        now = datetime.now()
        if self.status_end_time and self.status_end_time > now:
            remain = self.status_end_time - now
            remain_min = remain.seconds // 60 + remain.days * 1440
            return f"当前状态：{self.current_status_name}（还剩约{remain_min}分钟）"
        return f"当前状态：{self.current_status_name}"

    def is_status_active(self) -> bool:
        if self.current_status == "online":
            return False
        if self.status_end_time and datetime.now() < self.status_end_time:
            return True
        return False

    async def set_status(self, client, status_key: str, duration_minutes: int, delay_minutes: int = 0) -> dict:
        async with self._lock:
            status_info = self.get_status_info(status_key)
            if not status_info:
                return {"success": False, "msg": f"无效的状态码: {status_key}"}
            if delay_minutes <= 0:
                return await self._execute_set_status(client, status_key, duration_minutes)
            else:
                async def delayed_task():
                    await asyncio.sleep(delay_minutes * 60)
                    await self._execute_set_status(client, status_key, duration_minutes)
                # 修复：覆盖前先安全取消旧的 pending_task（cancel 后置 None，不 await 以免阻塞）
                if self.pending_task and not self.pending_task.done():
                    self.pending_task.cancel()
                self.pending_task = None
                self.pending_task = asyncio.create_task(delayed_task())
                return {"success": True, "msg": f"已设置定时状态：{delay_minutes}分钟后切换", "is_pending": True}

    async def _execute_set_status(self, client, status_key: str, duration_minutes: int) -> dict:
        status_info = self.get_status_info(status_key)
        try:
            params = {"status": status_info["status"], "ext_status": status_info["ext"], "battery_status": 0}
            await _safe_call_action(client, 'set_online_status', **params)
            if status_key == "online":
                if self.restore_task and not self.restore_task.done():
                    self.restore_task.cancel()
                self.current_status = "online"
                self.current_status_name = "在线"
                self.status_end_time = None
                if self.db_manager:
                    await self.db_manager.clear_status()
                return {"success": True, "msg": "状态已恢复为「在线」", "is_online": True}
            self.current_status = status_key
            self.current_status_name = status_info['name']
            self.status_end_time = datetime.now() + timedelta(minutes=duration_minutes)
            if self.db_manager:
                await self.db_manager.save_status(status_key, status_info['name'], self.status_end_time)
            # 修复：非 online 分支覆盖前先安全取消旧的 restore_task（cancel 后置 None，不 await 以免阻塞）
            if self.restore_task and not self.restore_task.done():
                self.restore_task.cancel()
            self.restore_task = None
            self.restore_task = asyncio.create_task(self._auto_restore_online(client, duration_minutes))
            return {
                "success": True,
                "msg": f"状态已设置为「{status_info['name']}」，持续{duration_minutes}分钟",
                "end_time": self.status_end_time.strftime("%H:%M:%S")
            }
        except Exception as e:
            return {"success": False, "msg": f"设置失败: {_safe_error_msg(e)}"}

    async def _auto_restore_online(self, client, delay_minutes: int):
        try:
            await asyncio.sleep(delay_minutes * 60)
            if not client:
                return
            params = {"status": 10, "ext_status": 0, "battery_status": 0}
            await _safe_call_action(client, 'set_online_status', **params)
            async with self._lock:
                self.current_status = "online"
                self.current_status_name = "在线"
                self.status_end_time = None
                self.restore_task = None
                if self.db_manager:
                    await self.db_manager.clear_status()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[QQStatusManager] 自动恢复在线失败: {e}")


class ScheduledCommandExecutor:
    def __init__(self, plugin: 'Main'):
        self.plugin = plugin
        self.db_manager = plugin.db_manager
        self.running_tasks: Dict[str, asyncio.Task] = {}
        self._stop_check = False

    async def start_periodic_check(self):
        self._stop_check = False
        while not self._stop_check:
            await asyncio.sleep(60)
            if not self._stop_check:
                try:
                    await self._check_and_execute_pending()
                except Exception as e:
                    logger.error(f"[ScheduledCommandExecutor] 定时检查失败: {e}")

    def stop_periodic_check(self):
        self._stop_check = True

    def cancel_task(self, task_id: str):
        if task_id in self.running_tasks:
            task = self.running_tasks[task_id]
            if not task.done():
                task.cancel()
            del self.running_tasks[task_id]

    async def _check_and_execute_pending(self):
        pending = await self.db_manager.get_pending_commands()
        now = datetime.now()
        for cmd in pending:
            task_id = cmd.get('id')
            if task_id in self.running_tasks:
                continue
            try:
                execute_time_str = cmd.get('execute_time', '')
                if not execute_time_str:
                    continue
                execute_time = datetime.fromisoformat(execute_time_str)
                if (now - execute_time).total_seconds() >= 0:
                    # 修复：解析成功且 client 就绪、真正起跑后才 mark(2)；
                    # 解析失败或 client 未就绪保持 executed=0 等下轮，避免坏任务被永久吞掉
                    try:
                        cmd_params = json.loads(cmd['params'])
                    except (TypeError, ValueError) as parse_err:
                        logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} params 解析失败，留待下轮: {parse_err}")
                        continue
                    if not isinstance(cmd_params, dict):
                        logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} params 非 dict，留待下轮")
                        continue
                    if not self.plugin._client:
                        logger.warning(f"[ScheduledCommandExecutor] client 未就绪，任务 {task_id} 留待下轮")
                        continue
                    await self.db_manager.mark_command_executed(task_id, 2)
                    task = asyncio.create_task(
                        self._execute_command(
                            task_id, cmd['command_type'], cmd_params, cmd.get('session_info'),
                            recurrence=str(cmd.get('recurrence') or "once"),
                            execute_time_iso=execute_time_str,
                        )
                    )
                    self.running_tasks[task_id] = task
            except Exception as e:
                logger.error(f"[ScheduledCommandExecutor] 处理指令失败: {e}")

    async def _execute_command(self, task_id: str, command_type: str, params: dict, session_info: dict = None,
                               recurrence: str = "once", execute_time_iso: str = ""):
        # 修复：以 success 跟踪各分支真实执行结果；失败标 executed=-1（此前失败也标 1）
        success = False
        try:
            client = self.plugin._client
            if not client:
                logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} 执行时 client 不可用，标记失败")
                await self.db_manager.mark_command_executed(task_id, -1)
                return
            if command_type == "qzone_post":
                content = params.get("content", "")
                images = params.get("images") or []
                if not isinstance(images, list):
                    images = [images]
                if content or images:
                    init_ok = await self.plugin.session.initialize(client)
                    if init_ok:
                        blobs = []
                        for ref in images:
                            blob = await self.plugin._load_image_bytes(ref)
                            if blob:
                                blobs.append(blob)
                            else:
                                logger.warning(f"[定时说说] 图片读取失败已跳过: {ref}")
                        result = await self.plugin.qzone.publish_post(content or "", images=blobs)
                        # publish_post 返回 {"success": bool, "msg": ...}，失败不得再标 executed=1
                        success = bool(isinstance(result, dict) and result.get("success"))
                else:
                    success = True  # 空内容空图，无可发布内容，视为完成
            elif command_type == "status_change":
                status = params.get("status", "online")
                duration = params.get("duration_minutes", 30)
                result = await self.plugin.status_manager.set_status(client, status, duration, 0)
                success = bool(isinstance(result, dict) and result.get("success"))
            elif command_type == "send_message":
                target_id = params.get("target_id", "")
                message = params.get("message", "")
                chat_type = params.get("chat_type", "group")
                if target_id and message:
                    if chat_type == "group":
                        await _safe_call_action(client, 'send_group_msg', group_id=int(target_id), message=message)
                    else:
                        await _safe_call_action(client, 'send_private_msg', user_id=int(target_id), message=message)
                success = True  # 发送抛异常会进入外层 except 标 -1
            elif command_type == "llm_remind":
                prompt = params.get("prompt", "")
                if not (prompt and session_info):
                    # 修复：缺 prompt 或 session_info 无法投递提醒，标记失败而非假成功
                    logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} 缺 prompt 或 session_info，无法投递提醒")
                    success = False
                else:
                    unified_msg_origin = session_info.get('unified_msg_origin')
                    if unified_msg_origin:
                        remind_message = f"[定时提醒 #{task_id}]\n{prompt}"
                        await self.plugin.context.send_message(unified_msg_origin, MessageChain().message(remind_message))
                        success = True
                    else:
                        logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} session_info 缺 unified_msg_origin")
                        success = False
            if success and recurrence == "daily" and execute_time_iso:
                # 修复：daily 任务成功后顺延 execute_time 一天并保持 executed=0，
                # 否则 executed=1 后永不再触发（recurrence 此前只在保存链路出现）
                try:
                    next_time = datetime.fromisoformat(execute_time_iso)
                    now = datetime.now()
                    while next_time <= now:
                        next_time += timedelta(days=1)
                    await self.db_manager.save_scheduled_command(
                        task_id, command_type, params, next_time, "daily", session_info
                    )
                    logger.info(f"[ScheduledCommandExecutor] daily 任务 {task_id} 已顺延至 {next_time.isoformat()}")
                except Exception as reschedule_err:
                    logger.error(f"[ScheduledCommandExecutor] daily 任务 {task_id} 顺延失败: {reschedule_err}")
                    await self.db_manager.mark_command_executed(task_id, 1)
            elif success:
                await self.db_manager.mark_command_executed(task_id, 1)
            else:
                logger.error(f"[ScheduledCommandExecutor] 任务 {task_id} 执行失败，标记 executed=-1")
                await self.db_manager.mark_command_executed(task_id, -1)
        except Exception as e:
            logger.error(f"[ScheduledCommandExecutor] 执行任务失败: {e}")
            await self.db_manager.mark_command_executed(task_id, -1)
        finally:
            if task_id in self.running_tasks:
                del self.running_tasks[task_id]


class EmailSender:
    def __init__(self, config: AstrBotConfig):
        self.config = config

    def _get_smtp_settings(self) -> Tuple[str, int, str, str]:
        sender = self.config.get("email_sender", "").strip()
        auth_code = self.config.get("email_authorization_code", "").strip()
        server = self.config.get("email_smtp_server", "smtp.qq.com").strip()
        port = self.config.get("email_smtp_port", 465)
        return server, port, sender, auth_code

    async def send_email(self, to_email: str, subject: str, content: str, sender_nickname: str = "") -> dict:
        server, port, sender, auth_code = self._get_smtp_settings()
        if not sender or not auth_code:
            return {"success": False, "msg": "发件人邮箱或授权码未配置"}
        to_email = to_email.strip()
        if not to_email:
            return {"success": False, "msg": "收件人邮箱不能为空"}
        try:
            msg = MIMEText(content, "plain", "utf-8")
            from_addr = formataddr((sender_nickname, sender), charset="utf-8")
            msg["From"] = from_addr
            msg["To"] = formataddr(("", to_email), charset="utf-8")
            msg["Subject"] = Header(subject or "来自AstrBot的邮件", "utf-8")
            loop = asyncio.get_running_loop()
            def send_sync():
                with smtplib.SMTP_SSL(server, port, timeout=15) as smtp:
                    smtp.login(sender, auth_code)
                    smtp.sendmail(sender, [to_email], msg.as_string())
            await loop.run_in_executor(None, send_sync)
            return {"success": True, "msg": f"邮件已发送至 {to_email}"}
        except smtplib.SMTPAuthenticationError:
            return {"success": False, "msg": "登录失败：请检查邮箱地址和授权码"}
        except Exception as e:
            return {"success": False, "msg": f"发送失败: {_safe_error_msg(e)}"}


class AwakePrivate(filter.CustomFilter):
    """Respect the configured wake prefix even when proactive chat is disabled."""
    def filter(self, event, cfg):
        return bool(event.is_wake and event.is_private_chat())


class Main(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self.context = context
        try:
            self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        except RuntimeError:
            self.data_dir = os.path.join(get_astrbot_data_path(), "plugin_data", PLUGIN_NAME)
        os.makedirs(self.data_dir, exist_ok=True)

        self.proactive = ProactiveModule(context, self.data_dir, get_astrbot_plugin_path(), __name__)
        self.memory_manager = MemoryManager(self.data_dir, self.config.get("max_memories_per_user", 100))
        # 记忆外部 API 服务（v5.10.0）：enable 后在 initialize 中启动
        self._memory_api_server: Optional[MemoryApiServer] = None
        self.email_sender = EmailSender(self.config)
        self.db_manager = DatabaseManager(self.data_dir)
        self.session = QzoneSession()
        self.qzone = QzoneAPI(self.session)
        self._client = None
        self.scheduled_tasks: Dict[str, ScheduledTask] = {}
        self.running_tasks: Dict[str, asyncio.Task] = {}
        self._groups_cache: List[dict] = []
        self._friends_cache: List[dict] = []
        self._cache_time = 0
        self._cache_expire = 300
        self._cache_lock = asyncio.Lock()
        self.status_manager = QQStatusManager()
        self.command_executor: Optional[ScheduledCommandExecutor] = None
        self._restored = False
        self._bg_tasks: Dict[str, asyncio.Task] = {}
        self._refresh_task: Optional[asyncio.Task] = None
        self._refresh_lock = asyncio.Lock()
        self.ai_default_character = self.config.get("ai_voice_default_character", "")
        self.ai_voice_max_length = self.config.get("ai_voice_max_text_length", 500)
        self._ai_characters_cache: Dict[str, Tuple[float, list]] = {}
        # 群成员角色缓存: "group:user" -> (timestamp, role)
        self._role_cache: Dict[str, Tuple[float, str]] = {}
        self.auto_input_status_enabled = self.config.get("auto_input_status_enabled", False)
        self.auto_input_status_timeout = self.config.get("auto_input_status_timeout", 10)
        self.tool_enabled = self._load_tool_enabled_flags()
        self._tool_registry = self._build_tool_registry()
        # 工具权限表（独立存储，避免被 AstrBot 配置完整性检查清空）
        self._tool_permissions = self._load_tool_permissions()
        # 补充搜索词（独立存储；用户为工具追加的关键词，与内置 keywords 叠加）
        self._tool_keywords = self._load_tool_keywords()
        # 自定义工具返回文案（独立存储；追加在工具返回给 AI 的文本末尾，issue #15）
        self._tool_notes = self._load_tool_notes()
        # 所有工具的 enable_* 开关集合（用于 WebUI 保存白名单，避免开关被丢弃）
        self._tool_enable_keys = {f"enable_{name}" for name in self._tool_registry}
        # 自定义 Python 函数工具（v5.9.0）
        self._custom_tools: Dict[str, dict] = {}
        try:
            self._custom_exec_sem = asyncio.Semaphore(
                max(1, int(self.config.get("custom_tools_max_concurrency", 3) or 3))
            )
        except (TypeError, ValueError):
            self._custom_exec_sem = asyncio.Semaphore(3)
        # 工具适配器：按勾选状态注册命令工具（此时后加载的插件尚未注册，
        # 其命令需在 WebUI 点「刷新枚举」或保存勾选后才会出现）
        try:
            self._rebuild_adapter_tools()
        except Exception as e:
            logger.warning(f"[QZoneTools] 工具适配器初始化失败: {_safe_error_msg(e)}")
        try:
            self._rebuild_custom_tools()
        except Exception as e:
            logger.warning(f"[QZoneTools] 自定义工具初始化失败: {_safe_error_msg(e)}")
        # ★ 动态工具（适配器 / 自定义）注册后必须重载开关：
        #   self.tool_enabled 在第 1420 行构造，那时 _tool_registry 还没建，
        #   _load_tool_enabled_flags 里的动态遍历看不到任何条目 —— 不在这里补一次，
        #   动态工具的 enable_xxx=false 配置就永远不生效（既有隐患，v5.9.0 修复）。
        try:
            self.tool_enabled = self._load_tool_enabled_flags()
        except Exception as e:
            logger.debug(f"[QZoneTools] 重载工具开关失败: {_safe_error_msg(e)}")
        # 禁用模块名单一致性自检（仅告警，不阻断启动）
        self._check_runner_banned_sync()
        self.enable_human_typing = self.config.get("enable_human_typing", False)
        self.typing_idle_threshold = self.config.get("typing_idle_threshold", 900)
        self.typing_initial_delay_min = self.config.get("typing_initial_delay_min", 5)
        self.typing_initial_delay_max = self.config.get("typing_initial_delay_max", 15)
        self._user_last_active: Dict[str, float] = {}
        self._typing_lock = asyncio.Lock()
        # 工作区配置
        # 注意：工作区必须位于 data_dir（持久化数据目录），不能写在插件安装目录内，
        # 否则用户文件会污染包体、影响插件升级与审计（AstrBot 插件市场上架要求）
        self.workspace_enabled = self.config.get("workspace_enabled", True)
        self.workspace_dir = os.path.join(self.data_dir, "workspace")
        self.workspace_banned_patterns = self.config.get("workspace_banned_patterns", [])
        # 先迁移旧数据（此时目标目录尚未创建，迁移判断才生效），再确保目录存在
        self._migrate_legacy_dirs()
        os.makedirs(self.workspace_dir, exist_ok=True)
        
        # 闪传中转目录配置
        # 用于在 AstrBot 和 NapCat 容器之间共享文件
        self.flash_transfer_dir = self.config.get("flash_transfer_dir", "/tmp/astrbot_flash")
        
        # 安全配置
        self.ssrf_blocked_urls = self.config.get("ssrf_blocked_urls", [])
        self.ssrf_custom_blocked_ranges = self.config.get("ssrf_custom_blocked_ranges", [])
        self.resolve_image_restricted = self.config.get("resolve_image_restricted", True)
        self.run_python_sandbox_enabled = self.config.get("run_python_sandbox_enabled", False)
        self.docker_container_name = self.config.get("docker_container_name", "napcat")
        
        # 浏览器管理（统一使用 browser_supervisor）
        # 高级浏览器管理（来自 astrbot_plugin_browser）
        self.browser_supervisor = None
        self.fav_mgr = None
        self.overlay = None
        self.action_overlay = None
        # 浏览器操作展示（v5.3.0）
        #  - browser_always_show_action：每次浏览器操作后强制把截图发给用户（纯代码，不依赖提示词）
        #  - browser_action_overlay_enabled：在截图上叠加操作图标，标出 AI 点了哪里
        self.browser_always_show_action = self.config.get("browser_always_show_action", False)
        self.browser_action_overlay_enabled = self.config.get("browser_action_overlay_enabled", False)
        self.browser_action_push_text = self.config.get("browser_action_push_text", True)
        # 浏览器接管（v5.4.0）：AI 可把操作权临时交给 WebUI 上的真人用户
        self.takeover_manager = TakeoverManager(self.config)

        # 每个 SSE 连接仅在实际观看期间订阅共享投屏。
        self._preview_viewers: dict = {}
        # Py 无限沙箱：单次最长 30 分钟，到期自动关闭（倒计时落盘，重启可恢复）
        self._py_unlimited_until = 0.0
        self._py_unlimited_task = None
        self._load_py_unlimited_state()

    # ==================== Py 无限沙箱：单次最长 30 分钟自动关闭 ====================

    def _py_unlimited_state_path(self) -> str:
        return os.path.join(self.data_dir, "py_unlimited_state.json")

    def _load_py_unlimited_state(self) -> None:
        """启动时恢复无限沙箱倒计时：已到期则立即关闭并落盘。"""
        try:
            with open(self._py_unlimited_state_path(), encoding="utf-8") as f:
                st = json.load(f)
            until = float(st.get("until", 0) or 0)
        except Exception:
            until = 0.0
        self._py_unlimited_until = until
        if bool(self.config.get("py_sandbox_unlimited", False)):
            if until <= time.time():
                self._py_unlimited_disable(reason="启动时已超过 30 分钟时限")
            else:
                remain = int(until - time.time())
                logger.info(f"[QZoneTools] Py 无限沙箱恢复倒计时（剩余 {remain}s）")
                self._arm_py_unlimited_task()

    def _arm_py_unlimited_task(self) -> None:
        """武装到期自动关闭任务；无事件循环时延后到下次工具调用再武装。"""
        if self._py_unlimited_task:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._py_unlimited_task = loop.create_task(self._py_unlimited_auto_off())

    async def _py_unlimited_auto_off(self) -> None:
        try:
            remain = self._py_unlimited_until - time.time()
            if remain > 0:
                await asyncio.sleep(remain)
            if self._py_unlimited_until and time.time() >= self._py_unlimited_until:
                self._py_unlimited_disable(reason="30 分钟时限到，自动关闭")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[QZoneTools] 无限沙箱自动关闭任务异常: {_safe_error_msg(e)}")

    def _py_unlimited_enable(self) -> None:
        """开启（或续期路径不存在——每次开启都重新计 30 分钟）并落盘倒计时。"""
        self._py_unlimited_until = time.time() + 1800  # 单次上限 30 分钟
        try:
            with open(self._py_unlimited_state_path(), "w", encoding="utf-8") as f:
                json.dump({"until": self._py_unlimited_until}, f)
        except Exception:
            pass  # 落盘失败仅影响重启恢复，运行期倒计时照常
        if self._py_unlimited_task:
            self._py_unlimited_task.cancel()
            self._py_unlimited_task = None
        self._arm_py_unlimited_task()
        logger.warning("[QZoneTools] Py 无限沙箱已开启（30 分钟后自动关闭）")

    def _py_unlimited_disable(self, reason: str) -> None:
        """关闭无限沙箱：清倒计时/状态文件，并把配置回写为 False 落盘。"""
        self._py_unlimited_until = 0.0
        if self._py_unlimited_task:
            self._py_unlimited_task.cancel()
            self._py_unlimited_task = None
        try:
            os.remove(self._py_unlimited_state_path())
        except OSError:
            pass
        if bool(self.config.get("py_sandbox_unlimited", False)):
            try:
                self.config.update({"py_sandbox_unlimited": False})
                if hasattr(self.config, "save_config") and callable(self.config.save_config):
                    self.config.save_config()
                logger.warning(f"[QZoneTools] Py 无限沙箱已关闭（{reason}）")
            except Exception as e:
                logger.error(f"[QZoneTools] Py 无限沙箱关闭失败: {_safe_error_msg(e)}")

    def _load_tool_enabled_flags(self) -> Dict[str, bool]:
        default_enabled = {
            "add_memory": True, "search_memories": True, "update_memory": True, "delete_memory": True,
            "get_memory_detail": True, "send_message": True, "schedule_message": True,
            "cancel_scheduled_message": True, "list_scheduled_messages": True, "publish_qzone": True,
            "send_poke": True, "update_qq_status": True, "get_qq_status": True, "get_fun_status_list": True,
            "create_scheduled_command": True, "list_scheduled_commands": True, "cancel_scheduled_command": True,
            "delete_scheduled_command": True, "recall_by_reply": True, "send_qq_email": True,
            "get_user_group_role": True, "set_essence_msg": True, "delete_essence_msg": True,
            "set_group_ban": True, "set_group_kick": True, "set_group_whole_ban": True, "set_group_card": True,
            "send_group_notice": True, "delete_group_notice": True, "list_group_files": True,
            "delete_group_file": True, "get_group_members_info": True, "set_group_admin": True,
            "set_group_name": True, "get_group_notice_list": True, "upload_group_file": True,
            "create_group_file_folder": True, "delete_group_folder": True, "get_group_honor_info": True,
            "get_group_at_all_remain": True, "set_group_special_title": True, "get_group_shut_list": True,
            "get_group_ignore_add_request": True, "set_group_add_option": True, "send_group_sign": True,
            "set_qq_avatar": True, "move_group_file": True, "rename_group_file": True, "trans_group_file": True,
            "send_like": True, "get_group_msg_history": True, "get_friend_msg_history": True,
            "set_group_portrait": True, "fetch_custom_face": True, "set_input_status": True,
            "get_ai_characters": True, "send_ai_voice": True, "search_contacts": True, "list_contacts": True,
            "set_qq_profile": True,
            "create_flash_task": True, "get_flash_file_list": True,
            "get_flash_file_url": True, "send_flash_msg": True, "get_share_link": True,
            "get_fileset_info": True, "get_fileset_id": True, "download_fileset": True,
            "get_online_file_msg": True, "send_online_file": True, "send_online_folder": True,
            "receive_online_file": True, "refuse_online_file": True, "cancel_online_file": True,
            "delete_friend": True,
            "run_python_code": True, "list_workspace_files": True,
            "read_workspace_file": True, "delete_workspace_file": True,
            "read_image": True, "send_file": True,
            "fetch_url": True,
            "open_page": True,
            "screenshot_page": True, "close_page": True,
            # 高级浏览器工具（坐标交互体系）
            "browser_search": True, "browser_visit": True, "browser_click": True,
            "browser_double_click": True, "browser_right_click": True,
            "browser_long_press": True, "browser_drag": True,
            "browser_input_at": True, "browser_input": True,
            "browser_scroll": True, "browser_hover": True, "browser_wait": True,
            "browser_zoom": True, "browser_screenshot": True, "browser_back": True,
            "browser_forward": True, "browser_tabs": True, "browser_close_tab": True,
            "browser_close": True, "browser_chat": True,
            "browser_favorite_list": True, "browser_favorite_add": True, "browser_favorite_delete": True,
            "browser_install": True,
        }
        for tool_name in default_enabled.keys():
            config_key = f"enable_{tool_name}"
            if config_key in self.config:
                default_enabled[tool_name] = self.config.get(config_key)
        # 动态注册的工具（适配器 / 自定义）：把配置里显式关闭的也纳入。
        # 修复既有隐患：此前只遍历硬编码的 default_enabled，导致适配器工具的
        # `enable_xxx=false` 重启后读不到、开关失效（自定义工具会继承同一问题）。
        try:
            for tool_name in list(self._tool_registry.keys()):
                config_key = f"enable_{tool_name}"
                if config_key in self.config:
                    default_enabled[tool_name] = self.config.get(config_key)
        except Exception:
            pass
        return default_enabled

    def _get_tool_permission(self, name: str) -> str:
        """取得工具的有效权限档位：global / groupadmin / admin / disabled。

        优先级：适配器硬下限 > tool_permissions 显式配置 > SENSITIVE_TOOLS 默认 admin > global

        注意：权限表独立存储于 tool_permissions.json（见 _load_tool_permissions），
        不放在插件主配置里 —— AstrBot 的 check_config_integrity 会把 schema 中
        `items` 为空的 object 类型的子键全部当作"未知配置"删除，导致保存在主配置
        里的 tool_permissions 在重载/重启后被清空（issue #13）。
        """
        tool_perms = self._tool_permissions if isinstance(self._tool_permissions, dict) else {}
        explicit = tool_perms.get(name)
        if explicit not in PERMISSION_LEVELS:
            explicit = None

        # ---------- 「禁用」优先：收紧不受硬下限约束 ----------
        # 硬下限的本意是「不许**放宽**」（防越权）。若把「收紧」也一起挡掉，
        # 就会出现「在权限页点了禁用却依然生效」的静默失效 —— 那是缺陷不是保护。
        # 因此 disabled 先于硬下限判定。
        if explicit == "disabled":
            return "disabled"

        # ---------- 适配器高危工具硬下限（安全红线，不可被降档） ----------
        # 源命令带 @filter.permission_type(ADMIN) 的（/ban、/kick、/退群…），
        # 桥接后**必须**保持 admin 档：即便有人在配置里把它改成 global/groupadmin，
        # 也不能真的放开——否则 AI 可无授权执行禁言、踢人、删好友等操作。
        if name.startswith(ADAPTER_TOOL_PREFIX):
            meta = self._tool_registry.get(name)
            if isinstance(meta, dict) and meta.get("perm_default") == "admin":
                return "admin"
        # ---------- 自定义工具硬下限（安全红线） ----------
        # 用户写的代码在插件进程的隔离子进程里执行，能力边界约等于 run_python_code。
        # 因此默认 admin 档，且**不可降档** —— 除非管理员显式打开
        # custom_tools_allow_global 开关（默认 false），明确知晓风险。
        if name.startswith(CUSTOM_TOOL_PREFIX):
            meta = self._tool_registry.get(name)
            if isinstance(meta, dict) and meta.get("perm_default") == "admin":
                if not self.config.get("custom_tools_allow_global", False):
                    return "admin"
        if explicit is not None:
            return explicit
        if name in SENSITIVE_TOOLS:
            return "admin"
        return "global"

    def _permissions_file(self) -> str:
        return os.path.join(self.data_dir, "tool_permissions.json")

    # ==================== 补充搜索词（v5.7.5） ====================
    # 用户可为任意工具（含适配器工具）追加搜索关键词。
    # 独立文件存储，与内置 keywords 叠加生效，不改动 registry 里的原始数据。

    def _keywords_file(self) -> str:
        return os.path.join(self.data_dir, "tool_keywords.json")

    def _load_tool_keywords(self) -> Dict[str, list]:
        """载入补充搜索词 {tool_name: [kw, ...]}。"""
        path = self._keywords_file()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("keywords", {})
            if not isinstance(raw, dict):
                return {}
            out = {}
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, list):
                    kws = [str(x).strip() for x in v if str(x).strip()]
                    if kws:
                        out[k] = kws
            return out
        except Exception as e:
            logger.error(f"[QZoneTools] 读取 tool_keywords.json 失败: {_safe_error_msg(e)}")
            return {}

    def _save_tool_keywords(self, keywords: Dict[str, list]) -> bool:
        """原子写入补充搜索词。"""
        path = self._keywords_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"keywords": keywords}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            logger.error(f"[QZoneTools] 写入 tool_keywords.json 失败: {_safe_error_msg(e)}")
            return False

    def _get_tool_keywords(self, tool_name: str) -> list:
        """取得某工具的全部搜索词 = 内置 keywords + 用户补充词（去重）。"""
        meta = self._tool_registry.get(tool_name) or {}
        builtin = meta.get("keywords") or []
        if not isinstance(builtin, list):
            builtin = []
        extra = []
        if isinstance(self._tool_keywords, dict):
            extra = self._tool_keywords.get(tool_name) or []
        seen, merged = set(), []
        for kw in list(builtin) + list(extra):
            s = str(kw).strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                merged.append(s)
        return merged

    # ==================== 工具返回文案（issue #15） ====================
    # 用户可为任意工具配置一段附加文案，追加在该工具返回给 AI 的文本末尾。
    # 仅追加、不覆盖系统真实结果 —— AI 仍能看到真实的成功/失败。

    def _tool_notes_file(self) -> str:
        return os.path.join(self.data_dir, "tool_result_notes.json")

    def _load_tool_notes(self) -> Dict[str, str]:
        """载入自定义返回文案 {tool_name: note}。"""
        path = self._tool_notes_file()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("notes", {})
            if not isinstance(raw, dict):
                return {}
            out = {}
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    out[k] = v
            return out
        except Exception as e:
            logger.error(f"[QZoneTools] 读取 tool_result_notes.json 失败: {_safe_error_msg(e)}")
            return {}

    def _save_tool_notes(self, notes: Dict[str, str]) -> bool:
        """原子写入自定义返回文案。"""
        path = self._tool_notes_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"notes": notes}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            logger.error(f"[QZoneTools] 写入 tool_result_notes.json 失败: {_safe_error_msg(e)}")
            return False

    def _get_tool_note(self, tool_name: str) -> str:
        """取得某工具的自定义返回文案（无则空串）。"""
        if isinstance(self._tool_notes, dict):
            v = self._tool_notes.get(tool_name)
            if isinstance(v, str):
                return v.strip()
        return ""

    def _apply_tool_note(self, tool_name: str, result):
        """在工具返回结果末尾追加用户自定义文案。

        仅追加、不覆盖系统真实结果 —— AI 仍能看到真实的成功/失败。
        支持变量：{tool} 工具名、{status} 成功/失败、{result} 原始结果文本。
        """
        note = self._get_tool_note(tool_name)
        if not note or not isinstance(result, dict):
            return result
        msg = result.get("message")
        if not isinstance(msg, str) or not msg:
            return result
        ok = str(result.get("status", "")).lower() in ("success", "ok", "true")
        try:
            text = (note.replace("{tool}", tool_name)
                        .replace("{status}", "成功" if ok else "失败")
                        .replace("{result}", msg))
        except Exception:
            text = note
        text = text.strip()
        if not text:
            return result
        out = dict(result)
        out["message"] = f"{msg}\n\n【补充说明】{text}"
        return out

    # 文本中出现超长 base64 串即视为误入（阈值 4096，避免误伤正常长字符串）
    _B64_TEXT_MIN_RUN = 4096
    _B64_PATTERN = re.compile(r"[A-Za-z0-9+/]{4096,}={0,2}")

    def _guard_base64_leak(self, tool_name: str, result):
        """兜底护栏：阻止 base64 长串作为**文本**进入 LLM 上下文。

        背景：工具返回值会被序列化成文本喂给模型。1MB 图片的 base64 约
        140 万字符（数十万 token），一张图即可撑爆上下文。

        正确通道：把图片**路径**放进 ``screenshot`` 字段，由统一出口读成
        ``ImageContent`` 图像块（不经过文本，与浏览器截图同一条路）。
        本方法兜住所有漏网情况，扫描返回值里的字符串字段并替换超长串。
        """
        if not isinstance(result, dict):
            return result

        def _clean(s: str):
            """返回 (处理后的字符串, 命中处数)。"""
            if len(s) < self._B64_TEXT_MIN_RUN:
                return s, 0
            hits = [0]

            def _sub(m):
                hits[0] += 1
                return f"[已阻止 base64 文本注入·约 {len(m.group(0))} 字符]"

            return self._B64_PATTERN.sub(_sub, s), hits[0]

        out = None
        total = 0
        for k, v in result.items():
            if k == "screenshot":      # 图片走正轨，不检查
                continue
            if isinstance(v, str):
                nv, c = _clean(v)
                if c:
                    total += c
                    if out is None:
                        out = dict(result)
                    out[k] = nv
            elif isinstance(v, (list, tuple)):
                items, changed = [], False
                for it in v:
                    if isinstance(it, str):
                        ni, c = _clean(it)
                        if c:
                            total += c
                            changed = True
                        items.append(ni)
                    else:
                        items.append(it)
                if changed:
                    if out is None:
                        out = dict(result)
                    out[k] = items
        if out is None:
            return result
        logger.warning(
            f"[QZoneTools] 已拦截 {total} 处 base64 文本（tool={tool_name}）——"
            f"该工具应改用 screenshot 字段回传图片路径，请检查实现"
        )
        return out

    def _migrate_legacy_dirs(self) -> None:
        """把旧版本误写在插件安装目录内的持久化数据迁移到 data_dir。

        历史版本曾把 workspace/ fonts/ favorite.json 写在插件包内，
        升级到新版本后这些数据需要搬走，否则用户会"丢失"文件
        （AstrBot 插件市场要求持久化数据必须位于 data_dir）。
        """
        package_dir = os.path.dirname(os.path.abspath(__file__))
        if os.path.realpath(package_dir) == os.path.realpath(self.data_dir):
            return  # 极端情况下两者相同，无需迁移

        # (旧路径, 新路径) —— 仅迁移"文件/目录存在 且 目标不存在"的项
        pairs = [
            (os.path.join(package_dir, "workspace"), self.workspace_dir),
            (os.path.join(package_dir, "fonts"), os.path.join(self.data_dir, "fonts")),
        ]
        for old, new in pairs:
            try:
                if not os.path.exists(old) or os.path.exists(new):
                    continue
                import shutil

                shutil.move(old, new)
                logger.info(f"[QZoneTools] 已迁移旧数据目录: {old} -> {new}")
            except Exception as e:
                logger.warning(f"[QZoneTools] 迁移 {old} 失败（可手动处理）: {_safe_error_msg(e)}")

        # favorite.json → data_dir/favorites.json
        old_fav = os.path.join(package_dir, "favorite.json")
        new_fav = os.path.join(self.data_dir, "favorites.json")
        try:
            if os.path.exists(old_fav) and not os.path.exists(new_fav):
                import shutil

                shutil.move(old_fav, new_fav)
                logger.info(f"[QZoneTools] 已迁移收藏夹: {old_fav} -> {new_fav}")
        except Exception as e:
            logger.warning(f"[QZoneTools] 迁移收藏夹失败（可手动处理）: {_safe_error_msg(e)}")

    def _load_tool_permissions(self) -> Dict[str, str]:
        """从独立文件载入权限表；兼容读取旧版主配置里的 tool_permissions。"""
        # 1) 独立文件（权威）
        path = self._permissions_file()
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {k: v for k, v in data.items() if v in PERMISSION_LEVELS}
                logger.warning("[QZoneTools] tool_permissions.json 格式异常，忽略")
            except Exception as e:
                logger.error(f"[QZoneTools] 读取 tool_permissions.json 失败: {_safe_error_msg(e)}")
        # 2) 旧版主配置迁移（保存一次后即迁移完成）
        legacy = self.config.get("tool_permissions", {})
        if isinstance(legacy, dict) and legacy:
            cleaned = {k: v for k, v in legacy.items() if v in PERMISSION_LEVELS}
            if cleaned:
                logger.info(f"[QZoneTools] 从主配置迁移 {len(cleaned)} 条权限设置到 tool_permissions.json")
                self._save_tool_permissions(cleaned)
                return cleaned
        return {}

    def _save_tool_permissions(self, perms: Dict[str, str]) -> bool:
        """把权限表原子写入独立文件。"""
        path = self._permissions_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(perms, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            logger.error(f"[QZoneTools] 写入 tool_permissions.json 失败: {_safe_error_msg(e)}")
            return False

    # ==================== 工具适配器（v5.7.0） ====================
    # ⚠️ 核心内部 API：本节依赖 AstrBot 框架内部结构
    #（star_handlers_registry / StarHandlerMetadata / CommandFilter / star_map），
    # 无稳定性承诺，AstrBot 升级后可能需要适配。
    # 所有字段访问均为防御式 getattr，框架变更时表现为"枚举为空/跳过该条"而非崩溃。

    @staticmethod
    def _adapter_cmd_to_ascii(cmd: str) -> str:
        """把命令名转成可作工具名的 ASCII 串。

        纯 ASCII 直接规范化；含中文等非 ASCII 字符时优先用 pypinyin 转拼音
        （如 发说说 -> fa_shuo_shuo），依赖缺失时退化为 md5 短码（保证唯一性，
        可读性差但功能不受影响，中文原名始终写在工具描述里供搜索命中）。
        """
        import hashlib as _hashlib
        import re as _re

        if not cmd:
            return "cmd"
        if all(ord(c) < 128 for c in cmd):
            s = _re.sub(r"[^a-zA-Z0-9]+", "_", cmd).strip("_").lower()
            return s or "cmd"
        try:
            from pypinyin import lazy_pinyin

            py = "_".join(lazy_pinyin(cmd))
            py = _re.sub(r"[^a-zA-Z0-9]+", "_", py).strip("_").lower()
            if py:
                return py
        except Exception:
            pass
        return "c" + _hashlib.md5(cmd.encode("utf-8")).hexdigest()[:6]

    @classmethod
    def _adapter_build_tool_name(cls, plugin_short: str, command: str) -> str:
        """生成 Wyc_assistive_tool_<插件名>_<工具名>，保证 ≤64 字符且合法。"""
        import hashlib as _hashlib
        import re as _re

        raw = f"{ADAPTER_TOOL_PREFIX}{plugin_short}_{cls._adapter_cmd_to_ascii(command)}"
        raw = _re.sub(r"[^a-zA-Z0-9_]", "_", raw)
        if len(raw) <= ADAPTER_TOOL_NAME_MAX:
            return raw
        # 超长：截断后追加 4 位 md5 保证唯一（截断可能撞名）
        suffix = _hashlib.md5(raw.encode("utf-8")).hexdigest()[:4]
        return raw[: ADAPTER_TOOL_NAME_MAX - 5].rstrip("_") + "_" + suffix

    def _adapter_file(self) -> str:
        return os.path.join(self.data_dir, "adapter_tools.json")

    def _load_adapter_selection(self) -> Dict[str, dict]:
        """载入已勾选的命令工具 {tool_name: {command, plugin, added_at}}。"""
        path = self._adapter_file()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            sel = data.get("selected", {})
            return {k: v for k, v in sel.items() if isinstance(v, dict)} if isinstance(sel, dict) else {}
        except Exception as e:
            logger.error(f"[QZoneTools] 读取 adapter_tools.json 失败: {_safe_error_msg(e)}")
            return {}

    def _save_adapter_selection(self, selected: Dict[str, dict]) -> bool:
        """原子写入勾选状态（tmp + fsync + replace，同 tool_permissions 模式）。"""
        path = self._adapter_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"selected": selected}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            logger.error(f"[QZoneTools] 写入 adapter_tools.json 失败: {_safe_error_msg(e)}")
            return False

    def _enumerate_adapter_commands(self) -> list:
        """枚举 AstrBot 全部已加载插件注册的 @filter.command 命令（排除本插件）。

        返回 list[dict]：
          tool_name / command / complete_names / plugin / plugin_full /
          desc / usage / params_mode("typed"|"raw") / params_schema / perm_default

        ⚠️ 依赖框架内部 API（见节首注释），单条解析失败跳过该条，绝不抛出。
        """
        items: list = []
        try:
            from astrbot.core.star.star_handler import star_handlers_registry, EventType
            from astrbot.core.star.filter.command import CommandFilter
            from astrbot.core.star.star import star_map
        except Exception as e:
            logger.warning(f"[QZoneTools] 工具适配器：框架内部 API 导入失败（AstrBot 版本变更？）: {_safe_error_msg(e)}")
            return items
        try:
            from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
        except Exception:
            PermissionType = PermissionTypeFilter = None  # 权限探测降级为"默认 admin"

        own_module = self.__class__.__module__  # 本插件模块路径，用于排除自身命令
        seen_pairs = set()
        try:
            handlers = star_handlers_registry.get_handlers_by_event_type(
                EventType.AdapterMessageEvent, only_activated=True
            )
        except Exception as e:
            logger.warning(f"[QZoneTools] 工具适配器：枚举 handler 失败: {_safe_error_msg(e)}")
            return items

        for md in handlers:
            try:
                module_path = getattr(md, "handler_module_path", "") or ""
                # ---------- 排除本插件自己的命令 ----------
                # 一级判定：handler 实例身份。框架加载时把 handler 包成
                #   functools.partial(原始函数, star_cls实例)
                # 因此若 args[0] 是本插件实例，即为自身命令（最可靠，不依赖模块路径格式）
                try:
                    h0 = getattr(md, "handler", None)
                    own_inst = None
                    if isinstance(h0, functools.partial) and h0.args:
                        own_inst = h0.args[0]
                    elif inspect.ismethod(h0):
                        own_inst = getattr(h0, "__self__", None)
                    if own_inst is not None and isinstance(own_inst, self.__class__):
                        continue
                except Exception:
                    pass
                # 二级判定：模块路径包含本插件名 / 与本类模块一致
                if (not module_path
                        or module_path == own_module
                        or (PLUGIN_NAME and PLUGIN_NAME in module_path)):
                    continue
                # 来源插件（star_map 是框架官方的 模块路径→插件元数据 映射）
                plugin_full = module_path
                plugin_short = ""
                try:
                    sm = star_map.get(module_path) if hasattr(star_map, "get") else None
                    if sm is not None:
                        plugin_full = getattr(sm, "name", None) or plugin_full
                        plugin_short = plugin_full
                except Exception:
                    pass
                if not plugin_short:
                    # 兜底：取模块路径末段
                    plugin_short = module_path.rsplit(".", 1)[-1]
                # 剥掉市场通用前缀，缩短工具名（astrbot_plugin_broadcast -> broadcast）
                ps = plugin_short
                for pre in ("astrbot_plugin_", "astrbot_plugin"):
                    if ps.startswith(pre):
                        ps = ps[len(pre):]
                        break
                ps = re.sub(r"[^a-zA-Z0-9_]", "_", ps).strip("_") or "plugin"

                for f in getattr(md, "event_filters", None) or []:
                    if not isinstance(f, CommandFilter):
                        continue
                    try:
                        command = getattr(f, "command_name", None)
                        if not command:
                            continue
                        pair = (plugin_full, command)
                        if pair in seen_pairs:
                            continue
                        seen_pairs.add(pair)

                        complete_names = []
                        try:
                            complete_names = list(f.get_complete_command_names())
                        except Exception:
                            complete_names = [command]

                        # 描述：框架注册时已取 handler.__doc__.strip() 存入 md.desc
                        desc = ""
                        try:
                            desc = (getattr(md, "desc", "") or "").strip().split("\n")[0]
                        except Exception:
                            pass

                        # 参数模式：typed = 框架带参指令（handler_params 非空）；
                        # raw = 命令自己在 handler 里 split(message_str)（本插件 51 个命令即此类）
                        params_mode = "raw"
                        params_schema = {
                            "type": "object",
                            "properties": {
                                "args": {"type": "string",
                                         "description": "命令参数，空格分隔（不含命令本身）。无参数则传空字符串"}
                            },
                            "required": [],
                        }
                        usage = ""
                        try:
                            handler_params = getattr(f, "handler_params", None)
                            if handler_params:
                                params_mode = "typed"
                                props = {}
                                required = []
                                for pname, ptype in handler_params.items():
                                    is_greedy = bool(ptype is not None and "GreedyStr" in str(ptype))
                                    if isinstance(ptype, type):
                                        if ptype is bool:
                                            jt, jd = "boolean", "布尔值"
                                        elif ptype is int:
                                            jt, jd = "integer", "整数"
                                        elif ptype is float:
                                            jt, jd = "number", "数字"
                                        else:
                                            jt, jd = "string", "字符串"
                                    else:
                                        jt, jd = "string", "字符串"
                                    if is_greedy:
                                        jd = "字符串（贪婪匹配，接收剩余全部参数）"
                                    props[pname] = {"type": jt, "description": jd}
                                    # 有默认值的参数（非 type）视为可选
                                    if isinstance(ptype, type):
                                        required.append(pname)
                                if props:
                                    params_schema = {
                                        "type": "object",
                                        "properties": props,
                                        "required": required,
                                    }
                                try:
                                    usage = str(f.print_types())
                                except Exception:
                                    usage = ", ".join(handler_params.keys())
                        except Exception:
                            params_mode = "raw"

                        # 权限探测：event_filters 里的 PermissionTypeFilter(ADMIN)
                        # 说明原命令有人工管理员门槛 → 适配后的工具默认同样 admin 档
                        perm_default = "global"
                        if PermissionTypeFilter is not None:
                            try:
                                for ef in getattr(md, "event_filters", None) or []:
                                    if isinstance(ef, PermissionTypeFilter):
                                        pt = getattr(ef, "permission_type", None)
                                        if pt is not None and pt == getattr(PermissionType, "ADMIN", None):
                                            perm_default = "admin"
                            except Exception:
                                pass

                        tool_name = self._adapter_build_tool_name(ps, command)
                        # 命名冲突兜底（不同插件剥前缀后同名 / 同名命令）：追加 4 位区分码
                        if any(it["tool_name"] == tool_name for it in items):
                            import hashlib as _h
                            tool_name = f"{tool_name[:ADAPTER_TOOL_NAME_MAX - 5].rstrip('_')}_{_h.md5(f'{ps}|{command}'.encode()).hexdigest()[:4]}"

                        items.append({
                            "tool_name": tool_name,
                            "command": command,
                            "complete_names": complete_names,
                            "plugin": ps,
                            "plugin_full": plugin_full,
                            "module_path": module_path,
                            "desc": desc,
                            "usage": usage,
                            "params_mode": params_mode,
                            "params_schema": params_schema,
                            "perm_default": perm_default,
                        })
                    except Exception:
                        continue  # 单条命令解析失败不影响其余
            except Exception:
                continue  # 单个 handler 解析失败不影响其余
        return items

    def _rebuild_adapter_tools(self) -> int:
        """按勾选状态重建 _tool_registry 里的适配器工具（幂等，先清后建）。

        返回成功注册的数量。找不到源命令（插件被卸载/重命名）的条目跳过并记日志。
        """
        # 先清掉旧的全部适配器条目，防止重载/重复注册
        for name in [n for n in self._tool_registry if n.startswith(ADAPTER_TOOL_PREFIX)]:
            self._tool_registry.pop(name, None)
            self._tool_enable_keys.discard(f"enable_{name}")

        selected = self._load_adapter_selection()
        if not selected:
            return 0
        enum_items = {it["tool_name"]: it for it in self._enumerate_adapter_commands()}
        count = 0
        for tool_name in selected:
            if not tool_name.startswith(ADAPTER_TOOL_PREFIX):
                continue
            it = enum_items.get(tool_name)
            if it is None:
                logger.warning(f"[QZoneTools] 适配器工具 {tool_name} 的源命令已不存在（插件卸载或改名），跳过")
                continue
            try:
                handler = self._adapter_resolve_handler(it["module_path"], it["command"])
                if handler is None:
                    continue
                desc_text = it["desc"] or "AstrBot 命令"
                description = (
                    f"AstrBot 命令 /{it['command']}（来源插件 {it['plugin']}）：{desc_text}。"
                    f"参数请按命令要求提供。"
                )
                self._tool_registry[tool_name] = {
                    "name": tool_name,
                    "description": description,
                    "parameters": it["params_schema"],
                    "keywords": [it["command"], it["plugin"], "命令", "适配器"],
                    "handler": handler,
                    "is_command": True,
                    "command_name": it["command"],
                    "params_mode": it["params_mode"],
                    "perm_default": it["perm_default"],
                }
                self._tool_enable_keys.add(f"enable_{tool_name}")
                count += 1
            except Exception as e:
                logger.warning(f"[QZoneTools] 注册适配器工具 {tool_name} 失败: {_safe_error_msg(e)}")
        if count:
            logger.info(f"[QZoneTools] 工具适配器：已注册 {count} 个命令工具")
        return count

    def _adapter_find_handler_meta(self, module_path: str, command: str, handler=None):
        """按模块路径 + 命令名定位源命令的 (handler, CommandFilter)。

        框架在插件加载时已把 registry 里的 handler 重绑为
        `functools.partial(原始函数, 插件实例)`（见 star_manager 的
        "Restore decorator-registered callables before binding" 段），
        因此直接取用即可，无需自己 __get__ 绑定。
        handler 参数非空时，额外校验 h is handler（用于按对象精确匹配）。
        """
        try:
            from astrbot.core.star.star_handler import star_handlers_registry, EventType
            from astrbot.core.star.filter.command import CommandFilter

            for md in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent, True):
                try:
                    if (getattr(md, "handler_module_path", "") or "") != module_path:
                        continue
                    h = getattr(md, "handler", None)
                    if handler is not None and h is not handler:
                        continue
                    for f in getattr(md, "event_filters", None) or []:
                        if isinstance(f, CommandFilter) and getattr(f, "command_name", None) == command:
                            return h, f
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"[QZoneTools] 解析命令 {command} 的 handler 失败: {_safe_error_msg(e)}")
        return None, None

    def _adapter_resolve_handler(self, module_path: str, command: str):
        """返回指定命令的可调用 handler（框架已绑实例）。"""
        h, _ = self._adapter_find_handler_meta(module_path, command)
        return h

    @staticmethod
    def _adapter_framework_timeout() -> int:
        """读取框架的 tool_call_timeout（读不到时回落 120）。

        来源：astrbot.core.config.agent_runner.AGENT_RUNNER_CONFIG_DEFAULTS
        的 local.misc.tool_call_timeout。
        """
        try:
            from astrbot.core.config.agent_runner import AGENT_RUNNER_CONFIG_DEFAULTS

            misc = (AGENT_RUNNER_CONFIG_DEFAULTS.get("local") or {}).get("misc") or {}
            return int(misc.get("tool_call_timeout", 120) or 120)
        except Exception:
            return 120

    async def _execute_adapter_command(self, event: AstrMessageEvent, tool_name: str, args_dict: dict) -> dict:
        """执行适配器命令工具（run_wyc_tool 的命令分支）。

        机制（全部经容器内框架源码验证）：
        - 复用当前对话的真实 event（平台子类，send/get_sender_id 均可用），
          `copy.copy` 出影子事件后改写 message_str；
        - ⚠️ 命令收到的 message_str **不含** wake_prefix（"/" 在 WakingCheckStage
          已被剥掉，CommandFilter 也按 startswith(裸命令名) 判定），拼接时不加斜杠；
        - typed 模式（框架带参指令）：按参数表拍平后复用框架自带的
          CommandFilter.validate_and_convert_params 做类型转换，再以 kwargs 传入；
        - raw 模式（命令自行 split message_str）：把 args 字符串拼在命令名之后；
        - 两种 handler 形态都消费：异步生成器（逐个 yield）与普通协程。
        """
        meta = self._tool_registry.get(tool_name) or {}
        command = str(meta.get("command_name") or "").strip()
        if not command:
            return {"status": "error", "message": f"适配器工具 {tool_name} 缺少命令信息，请重新保存勾选。"}
        is_typed = meta.get("params_mode") == "typed"
        # 模块路径需从枚举结果反查（registry 条目只存了 command_name）
        module_path = ""
        try:
            for it in self._enumerate_adapter_commands():
                if it["tool_name"] == tool_name:
                    module_path = it["module_path"]
                    break
        except Exception:
            pass
        source_handler, source_filter = self._adapter_find_handler_meta(module_path, command) if module_path else (None, None)
        if source_handler is None:
            return {"status": "error", "message": f"命令 /{command} 的源插件处理器不可用（可能已卸载或改名）。"}

        # ---------- 组装参数 ----------
        param_kwargs = {}
        raw_args = ""
        if is_typed:
            for k, v in (args_dict or {}).items():
                if k == "command":
                    continue
                param_kwargs[k] = v
            # 复用框架的校验/转换（校验必填、做 int/bool/GreedyStr 转换）
            try:
                handler_params = getattr(source_filter, "handler_params", None) if source_filter is not None else None
                if handler_params:
                    flat = []
                    for pname in handler_params:
                        if pname in param_kwargs and param_kwargs[pname] not in (None, ""):
                            flat.append(str(param_kwargs[pname]))
                    if flat:
                        param_kwargs = source_filter.validate_and_convert_params(flat, handler_params)
            except ValueError as e:
                return {"status": "error", "message": f"参数错误：{e}"}
            except Exception:
                pass  # 转换异常则用原值，让命令自行兜底
        else:
            raw_args = str((args_dict or {}).get("args", "") or "").strip()

        # ---------- 影子事件 ----------
        try:
            new_ev = copy.copy(event)
        except Exception as e:
            return {"status": "error", "message": f"无法创建命令执行上下文: {_safe_error_msg(e)}"}
        # 注意：不加 "/" —— 框架内命令文本不含 wake_prefix
        new_ev.message_str = f"{command} {raw_args}".strip() if raw_args else str(command)
        # 影子事件绕过了 WakingCheckStage，需手动置位命令判定所需标志
        for attr in ("is_at_or_wake_command", "is_wake"):
            try:
                setattr(new_ev, attr, True)
            except Exception:
                pass
        try:
            new_ev.clear_result()
        except Exception:
            pass
        # 捕获命令通过 event.send() 直接发出的文本（部分命令不 return 而是 send）
        captured = []
        # 捕获生成器 yield 出的纯文本（非 MessageEventResult 的情况）
        yield_texts = []

        # 执行前预校验签名：避免"跑一半再抛 TypeError"导致命令重复执行
        call_kwargs = dict(param_kwargs)
        if call_kwargs:
            try:
                # functools.partial 需先看底层函数签名（已绑定 self 的不再计 self）
                raw_fn = source_handler
                while isinstance(raw_fn, functools.partial):
                    raw_fn = raw_fn.func
                sig = inspect.signature(raw_fn)
                accepted = set(sig.parameters.keys())
                # 绑定实例的 partial 会把 self 作为第一个 positional 占位（param name 'self'）
                call_kwargs = {k: v for k, v in call_kwargs.items() if k in accepted}
                if not call_kwargs:
                    logger.info(
                        f"[QZoneTools] 命令 /{command} 的 handler 不接受参数表里的键，"
                        "退回仅传 event 执行（命令自行解析 message_str）"
                    )
            except (TypeError, ValueError):
                pass

        async def _run():
            try:
                orig_send = new_ev.send

                async def _patched_send(message_chain, *a, **kw):
                    try:
                        if hasattr(message_chain, "get_plain_text"):
                            t = message_chain.get_plain_text(with_other_comps_mark=True)
                            if t and t.strip():
                                captured.append(t.strip())
                        else:
                            s = str(message_chain).strip()
                            if s:
                                captured.append(s)
                    except Exception:
                        pass
                    return await orig_send(message_chain, *a, **kw)

                new_ev.send = _patched_send
            except Exception:
                pass  # 捕获失败不影响执行

            ret = source_handler(new_ev, **call_kwargs)
            if inspect.isasyncgen(ret):
                # 与框架 call_handler 同语义：逐个消费 yield，
                # 遇到 MessageEventResult/CommandResult 即 set_result（否则命令输出会丢失）
                try:
                    from astrbot.core.message.message_event_result import (
                        CommandResult, MessageEventResult,
                    )

                    _result_types = (MessageEventResult, CommandResult)
                except Exception:
                    _result_types = ()
                async for item in ret:
                    try:
                        if _result_types and isinstance(item, _result_types):
                            new_ev.set_result(item)
                        elif isinstance(item, str) and item.strip():
                            yield_texts.append(item.strip())
                    except Exception:
                        pass
            elif inspect.isawaitable(ret):
                await ret

        try:
            fw_timeout = self._adapter_framework_timeout()
            eff = max(5, fw_timeout - 12)
            await asyncio.wait_for(_run(), timeout=eff)
        except asyncio.TimeoutError:
            return {"status": "error", "message": f"⏱️ 命令 /{command} 执行超时（超过 {eff} 秒），已中止。"}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[QZoneTools] 执行适配器命令 /{command} 失败: {_safe_error_msg(e)}", exc_info=True)
            return {"status": "error", "message": f"命令 /{command} 执行失败: {_safe_error_msg(e)}"}

        # ---------- 收集结果 ----------
        texts = list(captured) + list(yield_texts)
        try:
            res = new_ev.get_result()
            if res is not None:
                t = res.get_plain_text(with_other_comps_mark=True)
                if t and t.strip():
                    texts.append(t.strip())
        except Exception:
            pass
        msg = "\n".join(dict.fromkeys(t for t in texts if t)) if texts else ""
        if not msg:
            msg = "该命令未返回文本结果（若已生效请忽略本提示）"
        return {
            "status": "success",
            "message": f"✅ 命令 /{command} 执行结果：\n{msg}",
        }

    # ==================== 自定义 Python 函数工具（v5.9.0） ====================
    # 用户写的 Python 函数 → 注册为 AI 可调用的工具。
    # 与工具适配器同构（独立文件持久化 + 幂等重建 + 硬下限权限），
    # 但代码由**子进程**执行（见 core/custom_runner.py 的协议说明）。

    def _custom_tools_file(self) -> str:
        return os.path.join(self.data_dir, "custom_tools.json")

    def _load_custom_tools(self) -> Dict[str, dict]:
        """载入自定义工具表 {tool_name: record}。

        逐字段类型校验，非法条目直接跳过 —— **绝不抛异常**：
        用户手工编辑过这个文件时，一条坏数据不能导致插件起不来。
        """
        path = self._custom_tools_file()
        if not os.path.exists(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            logger.error(f"[QZoneTools] 读取 custom_tools.json 失败: {_safe_error_msg(e)}")
            return {}

        raw = data.get("tools", {}) if isinstance(data, dict) else {}
        if not isinstance(raw, dict):
            return {}

        out: Dict[str, dict] = {}
        for name, rec in raw.items():
            if not isinstance(name, str) or not name.startswith(CUSTOM_TOOL_PREFIX):
                continue
            if not isinstance(rec, dict):
                continue
            code = rec.get("code")
            if not isinstance(code, str) or not code.strip():
                continue
            if len(code.encode("utf-8")) > CUSTOM_TOOL_CODE_MAX_BYTES:
                logger.warning(f"[QZoneTools] 自定义工具 {name} 源码超过上限，已跳过")
                continue
            params = rec.get("parameters")
            if not isinstance(params, dict) or params.get("type") != "object":
                params = {"type": "object", "properties": {}, "required": []}
            kws = rec.get("keywords")
            if not isinstance(kws, list):
                kws = []
            perm = rec.get("permission")
            if perm not in PERMISSION_LEVELS:
                perm = "admin"
            try:
                timeout = int(rec.get("timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT)
            except (TypeError, ValueError):
                timeout = CUSTOM_TOOL_TIMEOUT_DEFAULT
            timeout = max(5, min(timeout, CUSTOM_TOOL_TIMEOUT_MAX))

            out[name] = {
                "tool_name": name,
                "display_name": str(rec.get("display_name") or name)[:80],
                "description": str(rec.get("description") or "")[:2000],
                "parameters": params,
                "keywords": [str(k).strip() for k in kws if str(k).strip()][:60],
                "code": code,
                "entry": str(rec.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT)[:64],
                "permission": perm,
                "enabled": bool(rec.get("enabled", True)),
                "timeout": timeout,
                "source": str(rec.get("source") or "manual")[:16],
                "created_at": int(rec.get("created_at") or 0),
                "updated_at": int(rec.get("updated_at") or 0),
                "last_run": rec.get("last_run") if isinstance(rec.get("last_run"), dict) else None,
            }
        return out

    def _save_custom_tools(self, tools: Dict[str, dict]) -> bool:
        """原子写入自定义工具表（tmp + fsync + replace，同 tool_permissions 模式）。"""
        path = self._custom_tools_file()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "tools": tools}, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception as e:
            logger.error(f"[QZoneTools] 写入 custom_tools.json 失败: {_safe_error_msg(e)}")
            return False

    def _custom_build_tool_name(self, display_name: str) -> str:
        """把用户填的名称转成合法工具名（纯 ASCII 规范化 / 中文转拼音）。

        与适配器的 _adapter_build_tool_name 同策略：provider 要求工具名匹配
        ^[a-zA-Z0-9_-]+$ 且 ≤64 字符。
        """
        raw = (display_name or "").strip()
        slug = ""
        if raw:
            try:
                if all(ord(c) < 128 for c in raw):
                    slug = re.sub(r"[^a-zA-Z0-9]+", "_", raw.lower()).strip("_")
                else:
                    from pypinyin import lazy_pinyin
                    parts = lazy_pinyin(raw)
                    slug = re.sub(r"[^a-zA-Z0-9]+", "_", "_".join(parts).lower()).strip("_")
            except Exception:
                slug = re.sub(r"[^a-zA-Z0-9]+", "_", raw.lower()).strip("_")
        if not slug:
            slug = "tool"
        name = f"{CUSTOM_TOOL_PREFIX}{slug}"
        if len(name) > CUSTOM_TOOL_NAME_MAX:
            import hashlib as _h
            keep = CUSTOM_TOOL_NAME_MAX - len(CUSTOM_TOOL_PREFIX) - 5
            name = f"{CUSTOM_TOOL_PREFIX}{slug[:keep].rstrip('_')}_{_h.md5(raw.encode('utf-8')).hexdigest()[:4]}"
        return name

    def _validate_custom_record(self, rec: dict) -> Optional[str]:
        """保存前校验，返回中文错误文案；通过则返回 None。"""
        if not isinstance(rec, dict):
            return "数据格式错误"
        name = str(rec.get("display_name") or "").strip()
        if not name:
            return "请填写工具名称"
        if len(name) > 80:
            return "工具名称过长（最多 80 字符）"
        desc = str(rec.get("description") or "").strip()
        if not desc:
            return "请填写工具描述（AI 靠它判断何时调用该工具）"
        if len(desc) > 2000:
            return "工具描述过长（最多 2000 字符）"
        code = rec.get("code")
        if not isinstance(code, str) or not code.strip():
            return "请填写代码"
        if len(code.encode("utf-8")) > CUSTOM_TOOL_CODE_MAX_BYTES:
            return f"代码过长（上限 {CUSTOM_TOOL_CODE_MAX_BYTES // 1024} KB）"
        entry = str(rec.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT).strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", entry):
            return f"入口函数名不合法：{entry}（只能是字母/数字/下划线，且不以数字开头）"
        perm = rec.get("permission")
        if perm not in PERMISSION_LEVELS:
            return f"权限档位不合法：{perm}"
        if perm == "global" and not self.config.get("custom_tools_allow_global", False):
            return ("「全局」档需要先在插件配置里开启「允许把自定义工具设为全局」。"
                    "自定义工具可执行任意 Python，默认只允许超管使用。")
        try:
            timeout = int(rec.get("timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT)
        except (TypeError, ValueError):
            return "超时时间必须是数字"
        if not (5 <= timeout <= CUSTOM_TOOL_TIMEOUT_MAX):
            return f"超时时间需在 5–{CUSTOM_TOOL_TIMEOUT_MAX} 秒之间"
        kws = rec.get("keywords")
        if kws is not None and not isinstance(kws, list):
            return "搜索词格式错误（应为数组）"
        if isinstance(kws, list) and len(kws) > 60:
            return "搜索词过多（最多 60 个）"
        return None

    def _custom_runner_path(self) -> str:
        """子进程执行器路径（插件包内只读资源）。"""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "core", "custom_runner.py")

    def _custom_font_path(self) -> str:
        """返回插件自带的中文字体路径（不存在则空串）。

        对齐 run_python_code 的既有行为：那里会自动给 matplotlib 注册该字体，
        否则用户画图时中文全是方块。自定义工具走子进程，字体配置改由执行器完成，
        这里只负责把路径传过去。
        """
        try:
            p = os.path.join(self.data_dir, "fonts", "NotoSansCJK-Regular.ttc")
            return p if os.path.isfile(p) else ""
        except Exception:
            return ""

    def _custom_runner_env(self) -> dict:
        """子进程环境变量白名单 —— 不继承任何敏感配置（密钥/代理/token）。

        与 _run_python_async 保持同一套，便于统一审计。
        """
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": self.workspace_dir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "MPLBACKEND": "Agg",
            "TMPDIR": self.workspace_dir,
        }

    @staticmethod
    def _custom_limits(timeout: int):
        """返回 preexec_fn：子进程资源限制（仅 Unix 生效）。

        与 _run_python_async 的 _limits 同数值：CPU / 文件大小 / 进程数 / 地址空间。
        """
        def _limits():
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 5))
                resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024 * 1024, 100 * 1024 * 1024))
                resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
                try:
                    mem = 2 * 1024 * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
                except (ValueError, OSError):
                    pass
            except Exception:
                pass
        return _limits

    def _check_runner_banned_sync(self) -> None:
        """启动自检：执行器的 BANNED_MODULES 与宿主侧是否一致。

        两者必须各自维护一份（子进程 `-I` 隔离，无法 import 本模块），
        很容易改了这边忘了那边 —— 那种情况下 AI 生成的代码会「必然被拒」，
        或在子进程里绕过宿主没禁的模块。这里只告警，不阻断启动。
        """
        try:
            path = self._custom_runner_path()
            if not os.path.isfile(path):
                logger.warning(f"[QZoneTools] 自定义工具执行器缺失: {path}")
                return
            import ast as _ast
            with open(path, encoding="utf-8") as f:
                tree = _ast.parse(f.read())
            runner_set = None
            for node in tree.body:
                if isinstance(node, _ast.Assign):
                    for t in node.targets:
                        if isinstance(t, _ast.Name) and t.id == "BANNED_MODULES":
                            try:
                                runner_set = set(_ast.literal_eval(node.value))
                            except Exception:
                                pass
            if runner_set is None:
                logger.warning("[QZoneTools] 无法从执行器解析 BANNED_MODULES，跳过一致性自检")
                return
            host_set = set(_BANNED_MODULES)
            only_host = host_set - runner_set
            only_runner = runner_set - host_set
            if only_host or only_runner:
                logger.warning(
                    "[QZoneTools] ⚠️ 禁用模块集合不一致（main._BANNED_MODULES vs "
                    f"custom_runner.BANNED_MODULES）：仅宿主侧={sorted(only_host)} "
                    f"仅执行器侧={sorted(only_runner)}。请同步两份名单。"
                )
            else:
                logger.info(f"[QZoneTools] 自定义工具禁用模块自检通过（{len(host_set)} 项一致）")
        except Exception as e:
            logger.debug(f"[QZoneTools] 禁用模块自检跳过: {_safe_error_msg(e)}")

    def _make_custom_handler(self, tool_name: str):
        """返回一个普通协程闭包，接入 run_wyc_tool 的统一出口。

        ⚠️ 必须是普通协程：run_wyc_tool 用 `await handler(...)` 调用，
        async generator 会抛 TypeError（§18.2 的教训）。
        """
        async def _custom_handler(event: AstrMessageEvent, **kwargs) -> dict:
            return await self._execute_custom_tool(event, tool_name, kwargs)
        return _custom_handler

    def _unregister_custom_tools(self) -> None:
        """把已注册的自定义工具从 registry 摘掉（关闭总开关时用）。"""
        for name in [n for n in self._tool_registry if n.startswith(CUSTOM_TOOL_PREFIX)]:
            self._tool_registry.pop(name, None)
            self._tool_enable_keys.discard(f"enable_{name}")
            self.tool_enabled.pop(name, None)

    def _rebuild_custom_tools(self) -> int:
        """按 enabled 状态重建 _tool_registry 里的自定义工具（幂等，先清后建）。

        返回成功注册的数量。与 _rebuild_adapter_tools 同构。
        总开关关闭时清空全部自定义工具（AI 看不到）。
        """
        self._unregister_custom_tools()
        if not self.config.get("custom_tools_enabled", False):
            return 0

        recs = self._load_custom_tools()
        self._custom_tools = recs
        count = 0
        for tool_name, rec in recs.items():
            if not rec.get("enabled", True):
                continue
            try:
                self._tool_registry[tool_name] = {
                    "name": tool_name,
                    "description": rec["description"],
                    "parameters": rec["parameters"],
                    "keywords": list(rec.get("keywords") or []),
                    "handler": self._make_custom_handler(tool_name),
                    "is_custom": True,
                    "perm_default": rec.get("permission", "admin"),
                    "custom_timeout": rec.get("timeout", CUSTOM_TOOL_TIMEOUT_DEFAULT),
                }
                self._tool_enable_keys.add(f"enable_{tool_name}")
                count += 1
            except Exception as e:
                logger.warning(f"[QZoneTools] 注册自定义工具 {tool_name} 失败: {_safe_error_msg(e)}")
        if count:
            logger.info(f"[QZoneTools] 自定义工具：已注册 {count} 个")
        return count

    async def _custom_run_subprocess(self, req: dict, timeout: int) -> dict:
        """启动执行器子进程，返回协议结果 dict。

        与 _run_python_async 同一套约束：`-I` 隔离、env 白名单、rlimit、超时 kill。
        区别只是 stdin/stdout 走 JSON 协议而非临时脚本 + 裸 stdout。
        """
        runner = self._custom_runner_path()
        if not os.path.isfile(runner):
            return {"status": "error", "message": f"执行器文件缺失：{runner}"}

        payload = json.dumps(req, ensure_ascii=False)
        proc_kwargs = dict(
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace_dir,
            env=self._custom_runner_env(),
        )
        # preexec_fn 仅 Unix 支持；不支持时降级（仍受 timeout 保护）
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", runner,
                preexec_fn=self._custom_limits(timeout), **proc_kwargs,
            )
        except (NotImplementedError, ValueError, OSError):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", runner, **proc_kwargs,
            )

        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(payload.encode("utf-8")), timeout=timeout
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass
            return {"status": "error",
                    "message": f"⏱️ 执行超时（超过 {timeout} 秒），已强制终止。"}

        out = out_b.decode("utf-8", errors="replace")
        err = err_b.decode("utf-8", errors="replace")

        # 取最后一行可解析的 stdout 作为协议结果（用户 print 已被重定向到 stderr，
        # 理论上 stdout 只有一行；倒序扫描是防御性的，避免任何意外输出破坏解析）
        result = None
        for line in reversed([l for l in out.split("\n") if l.strip()]):
            try:
                parsed = json.loads(line)
            except Exception:
                continue
            if isinstance(parsed, dict):
                result = parsed
                break

        if result is None:
            tail = (err or out or "").strip()[-600:]
            return {"status": "error",
                    "message": f"执行器未返回有效结果（退出码 {proc.returncode}）\n{tail}"}

        if err.strip():
            result["_stderr"] = err.strip()[:2000]
        return result

    def _custom_effective_timeout(self, meta: dict) -> int:
        """计算实际生效的超时：工具设置 ∩ 配置上限 ∩ 硬上限 ∩ 框架超时-12。

        最后一项最关键：框架 astr_agent_tool_exec 对每次工具调用套
        `asyncio.wait_for(..., tool_call_timeout)`，超了会被拦腰砍断，
        连结果序列化都做不完（§18.2）。
        """
        try:
            want = int(meta.get("custom_timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT)
        except (TypeError, ValueError):
            want = CUSTOM_TOOL_TIMEOUT_DEFAULT
        try:
            cfg_max = int(self.config.get("custom_tools_timeout_max",
                                          CUSTOM_TOOL_TIMEOUT_MAX) or CUSTOM_TOOL_TIMEOUT_MAX)
        except (TypeError, ValueError):
            cfg_max = CUSTOM_TOOL_TIMEOUT_MAX
        fw = self._adapter_framework_timeout()
        return max(5, min(want, cfg_max, CUSTOM_TOOL_TIMEOUT_MAX, max(5, fw - 12)))

    async def _execute_custom_tool(self, event: AstrMessageEvent, tool_name: str,
                                   args_dict: dict) -> dict:
        """执行自定义工具（run_wyc_tool 的自定义工具分支）。"""
        meta = self._tool_registry.get(tool_name) or {}
        rec = (self._custom_tools or {}).get(tool_name) or {}
        code = rec.get("code") or ""
        if not code.strip():
            return {"status": "error",
                    "message": f"自定义工具 {tool_name} 缺少代码，请在 WebUI 重新保存。"}

        entry = rec.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT
        timeout = self._custom_effective_timeout(meta)
        try:
            max_chars = int(self.config.get("max_output_chars", 8000) or 8000)
        except (TypeError, ValueError):
            max_chars = 8000

        req = {
            "protocol": 1,
            "code": code,
            "entry": entry,
            "args": args_dict or {},
            "workspace": self.workspace_dir,
            "max_output_chars": max_chars,
            "introspect_only": False,
            "font_path": self._custom_font_path(),
        }

        sem = getattr(self, "_custom_exec_sem", None)
        started = time.time()
        try:
            if sem is not None:
                async with sem:
                    res = await self._custom_run_subprocess(req, timeout)
            else:
                res = await self._custom_run_subprocess(req, timeout)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[QZoneTools] 自定义工具 {tool_name} 执行异常: {_safe_error_msg(e)}",
                         exc_info=True)
            return {"status": "error", "message": f"执行失败: {_safe_error_msg(e)}"}

        elapsed_ms = int((time.time() - started) * 1000)
        await self._record_custom_run(tool_name, res.get("status"), elapsed_ms)

        status = res.get("status")
        if status not in ("success", "error"):
            status = "error" if res.get("_stderr") else "success"
        message = res.get("message")
        if not isinstance(message, str):
            message = str(message or "")
        if res.get("_stderr"):
            message = f"{message}\n\n[stderr]\n{res['_stderr']}"

        out = {"status": status, "message": message}
        # screenshot 只接受路径（执行器已校验存在性与非 base64），
        # 交给 run_wyc_tool 统一出口读成 ImageContent —— 与浏览器截图同一条通道
        shot = res.get("screenshot")
        if isinstance(shot, str) and shot:
            out["screenshot"] = shot
        return out

    async def _record_custom_run(self, tool_name: str, status, elapsed_ms: int) -> None:
        """记录最近一次执行摘要（供列表页展示）。尽力而为，失败不影响返回。"""
        try:
            rec = (self._custom_tools or {}).get(tool_name)
            if not isinstance(rec, dict):
                return
            rec["last_run"] = {
                "at": int(time.time()),
                "status": "success" if status == "success" else "error",
                "ms": int(elapsed_ms),
            }
            # 修复：全量序列化写盘改为线程池执行，避免阻塞事件循环
            # （本文件无 to_thread 先例，对齐 EmailSender 的 run_in_executor 写法）
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, functools.partial(self._save_custom_tools, self._custom_tools)
            )
        except Exception as e:
            logger.debug(f"[QZoneTools] 记录自定义工具运行摘要失败: {_safe_error_msg(e)}")

    async def _introspect_custom_code(self, code: str, entry: str = None) -> dict:
        """在子进程里推导参数 schema（保存前校验 + 编辑时预览）。

        返回执行器的协议结果；调用方据此判断代码能否加载、入口函数是否存在。
        """
        req = {
            "protocol": 1,
            "code": code or "",
            "entry": entry or CUSTOM_TOOL_ENTRY_DEFAULT,
            "args": {},
            "workspace": self.workspace_dir,
            "introspect_only": True,
            "font_path": self._custom_font_path(),
        }
        try:
            return await self._custom_run_subprocess(req, 20)
        except Exception as e:
            return {"status": "error", "message": f"校验失败: {_safe_error_msg(e)}"}

    def _get_available_tools(self, event: AstrMessageEvent = None) -> Dict[str, dict]:
        if not self.config.get("enabled", True):
            return {}
        # 同步判定：超管看 admins_id，群主/群管理看入站消息自带群信息
        is_admin = bool(event is not None and self._event_is_admin(event))
        is_group_admin = bool(event is not None and self._event_is_group_admin(event))
        available = {}
        for name, meta in self._tool_registry.items():
            if not self.tool_enabled.get(name, True):
                continue
            perm = self._get_tool_permission(name)
            if perm == "disabled":
                continue
            # admin 档：仅超管可见（避免 LLM 看到后用不了，浪费上下文）
            if perm == "admin" and not is_admin:
                continue
            # groupadmin 档：群聊中群主/群管理可见；私聊回退为 admin（仅超管）
            if perm == "groupadmin" and not (is_group_admin or is_admin):
                continue
            available[name] = meta
        return available

    def _event_is_admin(self, event: AstrMessageEvent) -> bool:
        """判断事件发送者是否为「超管」—— 仅看 AstrBot 全局管理员（admins_id）。

        群主/群管理不再算超管，而是独立的 groupadmin 档（见 _event_is_group_admin）。
        """
        try:
            if event.is_admin():
                return True
        except Exception:
            pass

        sender_id = ""
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            pass
        if not sender_id:
            return False

        # 兜底：直接比对 AstrBot 配置中的 admins_id
        try:
            admins = self.context.get_config().get("admins_id", []) or []
            if sender_id in {str(a) for a in admins}:
                return True
        except Exception:
            pass
        return False

    def _event_is_group_admin(self, event: AstrMessageEvent) -> bool:
        """判断事件发送者是否为本群群主/群管理（仅群聊有意义）。

        群主/群管理员判定完全依赖群信息：
        - 优先复用入站消息自带的 message_obj.group
        - 缓存不可用时由 _event_is_group_admin_async 实时查询
        """
        group_id = ""
        try:
            group_id = event.get_group_id() or ""
        except Exception:
            pass
        if not group_id:
            return False

        sender_id = ""
        try:
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            pass
        if not sender_id:
            return False

        try:
            group = getattr(event.message_obj, "group", None)
            if group is not None:
                owner = getattr(group, "group_owner", None)
                admins = getattr(group, "group_admins", None) or []
                if owner and str(owner) == sender_id:
                    return True
                if sender_id in {str(a) for a in admins}:
                    return True
        except Exception:
            pass
        return False

    async def _event_is_group_admin_async(self, event: AstrMessageEvent) -> bool:
        """异步版群主/群管理判定（必要时实时查询群成员角色）。"""
        if self._event_is_group_admin(event):
            return True
        try:
            group_id = event.get_group_id() or ""
            sender_id = str(event.get_sender_id() or "")
        except Exception:
            return False
        if not group_id or not sender_id:
            return False
        role = await self._get_group_member_role(group_id, sender_id)
        return role in ("群主", "管理员")

    async def _check_tool_permission_async(self, event: AstrMessageEvent, perm: str) -> bool:
        """按档位校验调用者是否有权使用该工具（权限判定的唯一入口）。

        - global     → 放行
        - groupadmin → 群聊中群主/群管理放行；**私聊自动回退为 admin**（仅超管）
        - admin      → 仅超管放行
        - disabled   → 拒绝
        """
        if perm == "global":
            return True
        if perm == "disabled":
            return False
        # groupadmin：私聊不生效，回退为 admin
        if perm == "groupadmin" and await self._event_is_group_admin_async(event):
            return True
        return await self._event_is_admin_async(event)

    async def _event_is_admin_async(self, event: AstrMessageEvent) -> bool:
        """异步版超管判定。"""
        return self._event_is_admin(event)

    # ==================== 视觉模型门禁 ====================

    async def _require_vision_model(self, event: AstrMessageEvent) -> Optional[str]:
        """检查当前会话模型是否支持视觉（图像输入）。

        返回 None = 允许；返回字符串 = 拒绝原因。
        判定顺序：
        1. provider 配置的 modalities 含 "image" → 允许
        2. modalities 已配置但不含 "image" → 拒绝
        3. modalities 未配置 → 模型名启发式判定
        """
        if not self.config.get("browser_vision_gate_enabled", True):
            return None
        try:
            umo = getattr(event, "unified_msg_origin", None)
            prov = None
            if hasattr(self.context, "get_using_provider_async"):
                prov = await self.context.get_using_provider_async(umo=umo)
            elif hasattr(self.context, "get_using_provider"):
                prov = self.context.get_using_provider(umo=umo)
            if prov is None:
                # 拿不到 provider 时保守放行（避免误伤）
                return None

            pcfg = getattr(prov, "provider_config", None)
            if not isinstance(pcfg, dict):
                pcfg = {}
            model_name = str(pcfg.get("model") or "")
            if not model_name:
                meta = getattr(prov, "meta", None)
                model_name = str(getattr(meta, "model", "") or "")
            modalities = pcfg.get("modalities")

            if isinstance(modalities, list) and modalities:
                if "image" in modalities:
                    return None
                return (f"⛔ 当前模型「{model_name or '未知'}」不支持图像输入（视觉），"
                        f"无法使用浏览器功能。浏览器操作依赖截图识别，请切换到视觉模型，"
                        f"或在服务商配置中为该模型勾选「图像」能力。")
            # modalities 未配置 → 启发式兜底
            if _model_looks_visual(model_name):
                return None
            return (f"⛔ 当前模型「{model_name or '未知'}」未声明视觉能力，"
                    f"无法使用浏览器功能。浏览器操作依赖截图识别，请切换到视觉模型，"
                    f"或在服务商配置中为该模型勾选「图像」能力。")
        except Exception as e:
            logger.debug(f"[VisionGate] 检测异常（放行）: {e}")
            return None

    # ==================== 隐私模式 ====================

    def _privacy_on(self) -> bool:
        return str(self.config.get("privacy_mode", "normal")).lower() == "privacy"

    @staticmethod
    def _mask_id(value) -> str:
        """把群号/QQ号打码成不可逆的短标识，保留可区分性。"""
        s = str(value or "")
        if not s:
            return s
        if len(s) <= 2:
            return "*" * len(s)
        return f"ID-{hashlib.sha1(s.encode()).hexdigest()[:6]}"

    def _apply_privacy(self, text: str) -> str:
        """隐私模式下把文本中的长数字串（群号/QQ号）替换为脱敏标识。

        同时移除工具返回的 ID 字段名中的真实号码。
        """
        if not self._privacy_on() or not text:
            return text

        # 5 位以上的连续数字视为 QQ 号/群号
        def _repl(m):
            return self._mask_id(m.group(0))

        return re.sub(r"\b\d{5,12}\b", _repl, text)

    def _privacy_filter_result(self, result):
        """对工具返回值做隐私脱敏（仅处理 message 文本字段）。"""
        if not self._privacy_on():
            return result
        if isinstance(result, dict):
            msg = result.get("message")
            if isinstance(msg, str):
                result = dict(result)
                result["message"] = self._apply_privacy(msg)
        return result

    def _build_tool_registry(self) -> Dict[str, dict]:
        registry = {}

        # ---------- 记忆管理 ----------
        registry["add_memory"] = {
            "name": "add_memory",
            "description": "添加重要记忆到存储中。AI 可以根据对话内容自动提取关键信息并保存，以便后续对话中回忆。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "记忆内容，必填，例如用户喜欢喝咖啡"},
                    "tags": {"type": "string", "description": "标签，多个标签用英文逗号分隔，例如偏好,饮食"},
                    "importance": {"type": "integer", "description": "重要程度，1-10，数字越大越重要，默认5"}
                },
                "required": ["content"]
            },
            "keywords": [
                "记忆", "保存记忆", "记住", "添加记忆", "存储记忆", "备忘录", "笔记", "记录", "备忘", "提醒内容",
                "个人信息", "偏好", "喜好", "习惯", "重要信息", "用户资料", "存档", "留存", "write memory", "save note",
                "记一下", "记下来", "帮我记", "给我记", "备注一下", "存一下", "写下来", "留个底", "别忘了", "提醒我",
                "记个事", "记事本", "记忆本", "记忆库", "add note", "remember this", "memorize", "store info",
                "keep in mind", "note down", "jot down", "record info", "存档信息", "保存资料", "记住这个", "别忘掉",
                "脑子记一下", "记一笔", "留个记录", "俺记一下", "侬记牢", "记到", "记住哈", "记好", "mark memory", "set reminder",
                "请记住", "帮我记住", "记住这件事", "记一下这个", "把这个记下来"
                "存到记忆里", "加入记忆库", "写入记忆", "记住我说的话", "帮我存着"
                "这个很重要记下来", "记在小本本上", "记牢一点", "帮我牢记", "存进记忆"
                "添加一条记忆", "新增记忆", "记个笔记", "保存这条信息", "记住我的喜好"
            ],
            "handler": self.add_memory
        }

        registry["search_memories"] = {
            "name": "search_memories",
            "description": "搜索已保存的记忆。支持按关键词、用户范围筛选。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "搜索关键词，可选，不提供则返回最新记忆"},
                    "user_specific": {"type": "boolean", "description": "是否只搜索当前用户的记忆，默认为True"},
                    "limit": {"type": "integer", "description": "返回结果数量限制，默认10，最大20"}
                },
                "required": []
            },
            "keywords": [
                "搜索记忆", "查找记忆", "回忆", "查询记忆", "记忆搜索", "检索笔记", "找一下", "记忆列表", "列出记忆",
                "search memory", "find note", "recall", "查看记忆", "我的记忆", "用户记忆", "搜寻记忆", "翻记忆",
                "找记忆", "搜一下记忆", "记忆查询", "查询笔记", "查记录", "有啥记忆", "记得什么", "回忆一下", "回想",
                "想想以前", "以前记的", "历史记录", "过往记录", "搜索笔记", "查找笔记", "找找看", "检索记忆", "找回忆",
                "回忆录", "个人档案", "资料查询", "信息检索", "查存档", "看存档", "读记忆", "读取记忆", "翻阅记忆",
                "查看记录", "看记录", "搜记录", "检索记录", "查备忘", "看备忘", "搜索备忘", "search note", "query memory",
                "lookup memory", "find memory", "recall memory",
                "我以前说过什么", "查一下记忆", "翻翻记忆", "你还记得什么", "记得哪些事"
                "找找之前的记录", "以前的偏好", "我提过什么要求", "检索记忆库", "记忆里有什么"
                "翻一下记录", "之前记的内容", "历史记忆", "我记过哪些东西", "搜搜记忆"
                "找记忆内容", "看看记了啥", "翻出那条记忆", "查查过去的记录", "回忆一下之前"
            ],
            "handler": self.search_memories
        }

        registry["update_memory"] = {
            "name": "update_memory",
            "description": "更新已有的记忆内容、标签或重要度。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆ID，必填（可从 search_memories 获取）"},
                    "content": {"type": "string", "description": "新的记忆内容，可选"},
                    "tags": {"type": "string", "description": "新的标签，多个用逗号分隔，可选"},
                    "importance": {"type": "integer", "description": "新的重要程度1-10，可选"}
                },
                "required": ["memory_id"]
            },
            "keywords": [
                "修改记忆", "更新记忆", "编辑记忆", "更改笔记", "修改备忘", "update memory", "edit note", "改记忆",
                "修正记忆", "调整记忆", "刷新记忆", "更新笔记", "修改记录", "编辑记录", "改备注", "修正备注",
                "改一下记忆", "更新一下", "编辑一下", "修改存档", "更新存档", "刷新存档", "修正信息", "更正信息",
                "改内容", "更新内容", "修改内容", "编辑内容", "调整内容", "变更记忆", "改变记忆", "变动记忆",
                "修改个人信息", "更新资料", "编辑资料", "change memory", "modify note", "revise memory",
                "alter memory", "update note", "refresh memory", "correct memory", "amend memory",
                "改一下那条记忆", "记忆要更新", "那条记错了", "改记忆内容", "换条新说法"
                "更新那条记录", "纠正记忆", "把记忆改了", "修改那条笔记", "记忆内容变了"
                "重新记一下", "改一下标签", "重要度调高", "调整记忆等级", "改记录"
                "替换记忆内容", "编辑那条记忆", "修改记忆标签", "信息有变更新记忆",
                "记忆改一改"
            ],
            "handler": self.update_memory
        }

        registry["delete_memory"] = {
            "name": "delete_memory",
            "description": "删除指定的记忆。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "要删除的记忆ID，必填"}
                },
                "required": ["memory_id"]
            },
            "keywords": [
                "删除记忆", "移除记忆", "忘记", "清除记忆", "删掉笔记", "delete memory", "remove note", "删记忆",
                "消除记忆", "抹除记忆", "擦除记忆", "去掉记忆", "清理记忆", "丢弃记忆", "舍弃记忆", "扔掉记忆",
                "删了它", "不要了", "作废", "删除记录", "移除记录", "清除记录", "删档", "删掉存档", "删除备忘",
                "移除备忘", "清除备忘", "删除存档", "移除存档", "清除存档", "forget", "erase memory", "wipe memory",
                "discard memory", "drop memory", "purge memory", "clear memory", "delete note", "remove memory",
                "clean memory", "删掉记忆", "抹掉记忆", "取消记忆", "撤销记忆",
                "忘掉这件事", "把那条记忆删了", "不要记这个了", "清除那条记录", "删掉那条记忆"
                "这条作废", "忘了吧", "别记着了", "把记录清掉", "删除那条笔记"
                "清除记忆库", "那条信息删掉", "不用记了", "移除那条记忆", "把这条删了"
                "清空我的记忆", "这条不对删掉", "废弃那条记录", "取消那条记忆",
                "把那条忘掉"
            ],
            "handler": self.delete_memory
        }

        registry["get_memory_detail"] = {
            "name": "get_memory_detail",
            "description": "获取单条记忆的完整详情。",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "记忆ID，必填"}
                },
                "required": ["memory_id"]
            },
            "keywords": [
                "记忆详情", "查看记忆", "记忆内容", "具体记忆", "detail memory", "show note", "查看详细", "详细记忆",
                "记忆明细", "记忆信息", "显示记忆", "展示记忆", "查看某条记忆", "看那条记忆", "那条记忆是什么",
                "记忆详情页", "记忆详细内容", "具体内容", "查看具体", "详细内容", "完整记忆", "记忆全文",
                "查看完整记录", "显示完整信息", "get memory detail", "view memory", "show memory", "inspect memory",
                "memory info", "memory details", "look at memory", "examine memory", "check memory",
                "那条记忆具体是什么", "看看记忆全文", "记忆的详细内容", "展开那条记忆", "记忆里写了什么"
                "看看那条记录内容", "记忆详情给我", "完整看看那条", "这条记忆具体内容", "查看记忆原文"
                "记忆详细信息", "看下那条记的啥", "展示记忆内容", "记忆里细节", "查那一条记忆"
                "记忆内容是什么", "打开那条记忆", "看看记的具体信息", "读取那条记忆", "细看记忆内容"
            ],
            "handler": self.get_memory_detail
        }

        # ---------- 消息与定时 ----------
        registry["send_message"] = {
            "name": "send_message",
            "description": "立即向指定的QQ好友或群聊发送文本消息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string", "description": "目标QQ号或群号，必填"},
                    "message": {"type": "string", "description": "要发送的消息内容，必填"},
                    "chat_type": {"type": "string", "description": "聊天类型，可选值：group(群聊)/private(私聊)/auto(自动识别)，默认auto"}
                },
                "required": ["target_id", "message"]
            },
            "keywords": [
                "发消息", "发送消息", "发信息", "私聊", "群发", "告诉", "通知", "send msg", "message", "chat",
                "发一条", "发个消息", "发信息给", "给某人发消息", "传话", "转告", "告知", "通报", "传达", "发文字",
                "发短信", "发送文本", "群内发", "群里说", "在群里发", "私信", "小窗", "私聊一下", "单独发", "send text",
                "text someone", "message someone", "notify", "alert", "ping", "发个信息", "捎个话", "带个话",
                "讲一声", "说一声", "通知一下", "告诉一下", "告知一下", "转达一下", "传达一下", "发过去",
                "给某人捎句话", "帮我告诉", "发个私信", "跟他说", "跟她说"
                "给群里发个消息", "发消息给好友", "替我传话", "给他发条信息", "发到群里"
                "私聊发一下", "帮我发短信", "发条消息", "群发一条", "给那个人发"
                "通知某人", "喊一下某人", "发文字给他", "给好友留言", "发送给某人"
            ],
            "handler": self.send_message_tool
        }

        registry["schedule_message"] = {
            "name": "schedule_message",
            "description": "创建简单的定时消息任务（仅发送文本消息，重启后丢失）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_id": {"type": "string", "description": "目标QQ号或群号，必填"},
                    "message": {"type": "string", "description": "要发送的消息内容，必填"},
                    "send_time": {"type": "string", "description": "发送时间，支持格式：YYYY-MM-DD HH:MM、HH:MM、每天的HH:MM，必填"},
                    "chat_type": {"type": "string", "description": "聊天类型，group(群聊)或private(私聊)，默认group"}
                },
                "required": ["target_id", "message", "send_time"]
            },
            "keywords": [
                "定时消息", "定时发送", "延迟消息", "计划发送", "schedule", "reminder", "稍后发送", "预约消息",
                "定时发", "定时提醒", "到时发", "预约发送", "延迟发送", "预定消息", "设置定时", "定时任务", "闹钟消息",
                "定时传话", "定时通知", "定时告知", "定时转告", "定时提醒我", "定时告诉他", "定时告诉她", "定时广播",
                "定时群发", "定时私聊", "delay message", "send later", "schedule msg", "scheduled text",
                "future message", "plan message", "time message", "set reminder", "alarm message",
                "晚上八点提醒我", "明天早上发消息", "过会儿发给他", "到点自动发", "设置一个定时"
                "帮我定时发", "预约一条消息", "几分钟后发送", "中午十二点发", "晚上提醒他说"
                "明早自动发消息", "设个提醒", "安排稍后发送", "定个时间发", "延时发送消息"
                "晚点发给他", "到时间提醒", "定时给他留言", "半夜自动发",
                "定时发一条"
            ],
            "handler": self.schedule_message
        }

        registry["cancel_scheduled_message"] = {
            "name": "cancel_scheduled_message",
            "description": "取消由 schedule_message 创建的定时消息任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "要取消的任务ID，必填"}
                },
                "required": ["task_id"]
            },
            "keywords": [
                "取消定时", "撤销定时", "取消任务", "cancel schedule", "删除定时", "取消预约", "取消预定", "取消闹钟",
                "停止定时", "终止定时", "取消定时消息", "撤销定时消息", "取消延迟", "撤销延迟", "取消计划", "取消安排",
                "cancel reminder", "stop schedule", "remove schedule", "unschedule", "drop task", "abort task",
                "取消那个任务", "不要定时了", "算了别发了", "取消发送", "撤销发送",
                "刚才的定时取消", "别定时了", "那条预约撤了", "定时的不发了", "取消刚才设置的"
                "撤销那个提醒", "取消刚才的定时任务", "把定时撤了", "不要定时发送了", "那个消息不用发了"
                "取消稍后发送", "定时取消掉", "撤掉预约消息", "取消那个闹钟", "把刚才的任务取消"
                "停止那个定时", "不用自动发了", "取消延迟发送", "那个定时作废", "删除刚才的定时"
            ],
            "handler": self.cancel_scheduled_message
        }

        registry["list_scheduled_messages"] = {
            "name": "list_scheduled_messages",
            "description": "列出由 schedule_message 创建的定时消息任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "show_all": {"type": "boolean", "description": "是否显示所有任务（包括已完成和已取消的），默认False"}
                },
                "required": []
            },
            "keywords": [
                "定时列表", "查看定时", "任务列表", "pending tasks", "scheduled list", "有哪些定时", "定时任务列表",
                "查看预约", "查看计划", "定时清单", "待发送列表", "排队消息", "列出定时", "显示定时", "展示定时",
                "list schedules", "show scheduled", "view schedules", "get tasks", "check tasks", "all timers",
                "当前定时", "进行中的定时",
                "我设了哪些定时", "看看定时任务", "有哪些预约消息", "查一下定时的", "定时了什么"
                "列出所有定时", "排队的消息有哪些", "还没发的定时", "查看我的定时", "定时消息有哪些"
                "看看排了什么", "现在有几个定时", "待发送的消息", "预约了哪些", "查看定时安排"
                "列出定时消息", "显示定时任务", "我的定时清单", "看看设置过什么定时", "计划发送的列表"
            ],
            "handler": self.list_scheduled_messages
        }

        # ---------- QQ空间 ----------
        registry["publish_qzone"] = {
            "name": "publish_qzone",
            "description": "发布QQ空间说说，支持纯文字或带图片（需要机器人已登录且支持QQ空间操作）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "说说内容，必填"},
                    "images": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "图片列表，可选。每项为工作区文件名（如 chart.png）、绝对路径或 http(s) 图片链接，最多 9 张"
                    }
                },
                "required": ["content"]
            },
            "keywords": [
                "发说说", "空间动态", "QQ空间", "发空间", "publish post", "qzone", "说说", "发一条说说", "写说说",
                "分享到空间", "空间发文", "空间说说", "发表动态", "空间状态", "空间日志", "写日志", "post to qzone",
                "update qzone", "share to qzone", "qzone feed", "说说内容", "发个说说", "更新空间", "发动态",
                "带图发说说", "说说配图", "发图说说", "空间配图", "发带图动态", "图片说说", "说说加图片", "发照片到空间",
                "帮我发个说说", "发到QQ空间", "发条动态", "空间里发一下", "更新一下空间"
                "带图发个说说", "发说说配图", "把这张图发空间", "写一条说说", "发表到空间"
                "空间发个状态", "帮我发动态", "发个带图的说说", "在空间发条消息", "把照片发到空间"
                "空间更新动态", "发说说吧", "帮我写条说说发出去", "转发到空间",
                "发个空间动态"
            ],
            "handler": self.publish_qzone
        }

        # ---------- 戳一戳 ----------
        registry["send_poke"] = {
            "name": "send_poke",
            "description": "发送戳一戳（窗口抖动）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qq": {"type": "string", "description": "目标QQ号，必填"},
                    "chat_type": {"type": "string", "description": "聊天类型，可选值：group(群聊)/private(私聊)/auto(自动识别)，默认auto"}
                },
                "required": ["target_qq"]
            },
            "keywords": [
                "戳一戳", "窗口抖动", "poke", "戳", "抖动", "提醒", "戳一下", "戳他", "戳她", "戳戳", "戳人", "抖窗",
                "振屏", "拍一拍", "碰一碰", "轻触", "点一下", "戳一下用户", "抖动窗口", "send poke", "nudge", "tap",
                "shake", "buzz", "ping someone",
                "戳他一下", "抖一下窗口", "拍他一下", "提醒他一下", "戳戳那个人"
                "给他戳个", "窗口震一下", "抖他屏幕", "拍一拍他", "碰他一下"
                "戳我一下", "叫他一下", "轻轻戳一下", "poke他", "震屏提醒"
                "戳这个人", "给他个戳一戳", "屏幕抖动", "戳一下好友", "提醒对方"
            ],
            "handler": self.send_poke
        }

        # ---------- QQ状态 ----------
        registry["update_qq_status"] = {
            "name": "update_qq_status",
            "description": "设置QQ在线状态（支持基础状态和娱乐状态）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "description": "状态码，必填。可选值：online(在线), qme(Q我吧), away(离开), busy(忙碌), dnd(请勿打扰), invisible(隐身), listening(听歌中), sleeping(睡觉中), studying(学习中)"},
                    "duration_minutes": {"type": "integer", "description": "状态持续时间（分钟），必填，到期后自动恢复为在线"},
                    "delay_minutes": {"type": "integer", "description": "延迟执行时间（分钟），默认0"}
                },
                "required": ["status", "duration_minutes"]
            },
            "keywords": [
                "在线状态", "QQ状态", "设置状态", "隐身", "忙碌", "离开", "Q我吧", "请勿打扰", "听歌中", "睡觉中", "学习中",
                "status", "online", "away", "busy", "invisible", "状态切换", "改状态", "换状态", "设置在线", "设为隐身",
                "设为忙碌", "设为离开", "设为Q我吧", "设为请勿打扰", "设为听歌中", "设为睡觉中", "设为学习中", "调整状态",
                "变更状态", "修改状态", "更新状态", "change status", "set status", "update status", "status update",
                "appear offline", "go invisible", "go busy", "go away", "set online", "状态设置",
                "改成忙碌", "设成隐身", "我现在要离开", "别打扰我", "切换到Q我吧"
                "显示听歌中", "显示学习中", "显示睡觉中", "状态改一下", "挂个忙碌状态"
                "隐身一会儿", "状态持续一小时", "在线改成离开", "我要睡了改状态", "改下我的状态"
                "换一个状态", "忙碌两小时", "暂时隐身", "状态设置为离开",
                "切到忙碌状态"
            ],
            "handler": self.update_qq_status
        }

        registry["get_qq_status"] = {
            "name": "get_qq_status",
            "description": "获取当前QQ在线状态描述（包含剩余时间）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "当前状态", "状态查询", "在线状态查询", "get status", "查看状态", "我现在什么状态", "什么状态",
                "查询状态", "看看状态", "我的状态", "机器人状态", "bot状态", "check status", "show status",
                "status info", "current status", "what is my status",
                "现在是什么状态", "看看我状态", "状态还剩多久", "机器人现在在线吗", "当前在线情况"
                "现在的状态是啥", "查下状态", "状态多久恢复", "我现在显示什么", "在线状态是什么"
                "看下机器人状态", "状态查询一下", "现在挂的什么状态", "状态什么时候到期", "目前状态"
                "机器人状态如何", "什么在线状态", "看下状态信息", "现在隐身了吗", "状态详情"
            ],
            "handler": self.get_qq_status
        }

        registry["get_fun_status_list"] = {
            "name": "get_fun_status_list",
            "description": "获取可用的娱乐状态列表。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "娱乐状态", "fun status", "状态列表", "可用状态", "有哪些娱乐状态", "娱乐状态列表", "趣味状态",
                "特殊状态", "所有状态", "状态选项", "可选状态", "list status", "get status list", "show statuses",
                "有哪些有趣的状态", "可以设什么状态", "状态都能选啥", "娱乐状态有哪些", "看看可选状态"
                "状态有什么种类", "有什么特殊状态", "能设置的状态列表", "趣味状态有哪些", "都支持什么状态"
                "状态选项有哪些", "看看有什么状态", "特殊状态列表", "有什么好玩的状态", "全部状态列表"
                "可切换的状态", "状态种类", "支持哪些状态", "看看状态清单", "可选的在线状态"
            ],
            "handler": self.get_fun_status_list
        }

        # ---------- 高级定时指令 ----------
        registry["create_scheduled_command"] = {
            "name": "create_scheduled_command",
            "description": "【高级定时指令】持久化存储，支持重启恢复，可执行多种操作：qzone_post（发空间）、status_change（改状态）、llm_remind（LLM提醒）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command_type": {"type": "string", "description": "指令类型，必填。可选值：qzone_post(发说说), status_change(改状态), llm_remind(LLM提醒)"},
                    "execute_time": {"type": "string", "description": "执行时间，必填。支持格式：YYYY-MM-DD HH:MM、HH:MM、每天的HH:MM"},
                    "params": {"type": "string", "description": "指令参数，JSON格式字符串，必填。例如：{\"content\": \"晚安\"}；发空间可带图：{\"content\": \"晚安\", \"images\": [\"pic.png\"]}"},
                    "recurrence": {"type": "string", "description": "重复类型，可选值：once(单次)/daily(每天)，默认once"}
                },
                "required": ["command_type", "execute_time", "params"]
            },
            "keywords": [
                "高级定时", "持久定时", "定时指令", "计划任务", "cron", "scheduled command", "自动化", "定时发空间",
                "定时改状态", "定时提醒", "每天定时", "重复任务", "周期任务", "例行任务", "预约指令", "延迟执行",
                "计划指令", "预置任务", "设置自动化", "自动化任务", "定时执行", "计划执行", "create cron", "schedule job",
                "set cron", "add cron", "new schedule", "定时任务持久化", "重启后保留", "永久定时",
                "每天早上发说说", "每天定时提醒我", "设置每日任务", "定时发空间说说", "每天晚上改状态"
                "周期性提醒", "每天几点做什么", "长期定时任务", "自动每天执行", "设定每日计划"
                "每天自动发动态", "定时执行指令", "设置重复任务", "永久定时任务", "自动化定时"
                "每天固定时间", "循环任务", "每天提醒一次", "定时跑指令", "重启也不丢的定时"
            ],
            "handler": self.create_scheduled_command
        }

        registry["list_scheduled_commands"] = {
            "name": "list_scheduled_commands",
            "description": "列出由 create_scheduled_command 创建的定时指令任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "include_executed": {"type": "boolean", "description": "是否包含已执行的指令，默认False"}
                },
                "required": []
            },
            "keywords": [
                "定时指令列表", "查看计划", "cron list", "scheduled commands list", "列出高级定时", "高级定时列表",
                "查看自动化任务", "自动化列表", "计划列表", "查看 cron", "show crons", "list jobs", "get schedules",
                "有哪些定时任务",
                "看看高级定时", "计划任务有哪些", "查一下自动化任务", "定时指令有哪些", "列出计划任务"
                "我的定时指令", "查看每日任务", "设置的自动化", "有哪些周期任务", "看看定时安排表"
                "所有定时指令", "查查计划任务", "每日任务列表", "持久化的定时", "看看设过的指令"
                "自动化任务列表", "定时执行计划", "列出所有计划", "查看周期性任务", "当前计划任务"
            ],
            "handler": self.list_scheduled_commands
        }

        registry["cancel_scheduled_command"] = {
            "name": "cancel_scheduled_command",
            "description": "取消由 create_scheduled_command 创建的定时指令任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "要取消的任务ID，必填"}
                },
                "required": ["task_id"]
            },
            "keywords": [
                "取消计划", "取消定时指令", "cancel cron", "delete scheduled command", "停止高级定时",
                "终止定时任务", "取消自动化", "取消预约", "取消周期", "取消重复", "取消计划任务", "abort cron",
                "stop schedule", "remove cron",
                "取消那个每日任务", "高级定时不要了", "停掉那个计划任务", "取消每天提醒", "取消周期任务"
                "把那个自动任务停了", "撤销定时指令", "那个自动化取消", "取消每日发说说", "停止重复任务"
                "取消那个循环", "把每日任务撤了", "取消计划中的任务", "终止那个定时", "停用那个指令"
                "取消长期定时", "别每天发了", "取消定时执行", "撤销那个自动化", "停掉每日计划"
            ],
            "handler": self.cancel_scheduled_command
        }

        registry["delete_scheduled_command"] = {
            "name": "delete_scheduled_command",
            "description": "彻底删除由 create_scheduled_command 创建的定时指令任务。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "要删除的任务ID，必填"}
                },
                "required": ["task_id"]
            },
            "keywords": [
                "删除计划", "移除定时指令", "永久删除", "delete cron", "清除任务", "删除高级定时", "删除自动化",
                "抹掉任务", "清除 cron", "移除 cron", "remove job", "delete job",
                "把那个定时指令删掉", "彻底删除计划任务", "清除那个定时", "删掉自动化任务", "删除每日任务"
                "把任务记录清掉", "彻底删掉那个计划", "清除自动化", "删除那条定时", "把计划任务删除"
                "删了那个循环任务", "清除定时记录", "删除已取消的任务", "把过期的任务删了", "清理定时任务"
                "删除那个每日提醒", "移除自动化任务", "删掉定时指令记录", "彻底清理任务",
                "删掉那条计划"
            ],
            "handler": self.delete_scheduled_command
        }

        # ---------- 撤回消息 ----------
        registry["recall_by_reply"] = {
            "name": "recall_by_reply",
            "description": "撤回消息。支持两种方式：1) 直接传入 message_id 撤回任意消息；2) 引用消息撤回（回复时勾选引用）。支持群聊和私聊。",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "要撤回的消息ID，可选。如果不提供则需要引用消息"}
                },
                "required": []
            },
            "keywords": [
                "撤回", "撤回消息", "recall", "delete message", "撤销", "删消息", "撤回那条", "撤销消息", "收回",
                "取消发送", "撤回我的", "撤了", "撤掉", "撤除", "撤回刚发的", "撤回上一句", "撤回群消息", "recall msg",
                "unsend", "revoke", "retract", "withdraw", "remove message",
                "把那条消息撤回", "收回刚才那句", "刚发错了撤回", "撤回上一条", "帮我撤回"
                "那条撤了", "把我说的话撤掉", "撤回刚才的消息", "那条不用了撤回", "撤销那条消息"
                "刚才的话收回", "删掉刚发的那条", "消息撤一下", "把最后一条撤回", "那条话撤掉"
                "撤回发错的消息", "刚那条作废", "收回消息", "撤回给我", "删除那条消息"
            ],
            "handler": self.recall_by_reply
        }

        # ---------- 邮件 ----------
        registry["send_qq_email"] = {
            "name": "send_qq_email",
            "description": "通过QQ邮箱SMTP服务发送电子邮件。需要先在插件配置中设置发件人邮箱和授权码。",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "收件人邮箱地址，必填"},
                    "subject": {"type": "string", "description": "邮件主题，必填"},
                    "content": {"type": "string", "description": "邮件正文内容，必填"},
                    "nickname": {"type": "string", "description": "发件人昵称，可选"}
                },
                "required": ["to", "subject", "content"]
            },
            "keywords": [
                "邮件", "发送邮件", "email", "QQ邮箱", "邮箱", "mail", "发信", "发邮件", "寄信", "写信", "send email",
                "e-mail", "电子邮件", "电邮", "发伊妹儿", "邮寄", "发封信", "发个邮件", "发一封邮件", "send mail",
                "mail to", "email to", "compose email", "send an email",
                "给某人发封邮件", "帮我发邮件", "写封邮件发出去", "发一封电子邮件", "用QQ邮箱发信"
                "给他发邮件", "邮件发到这个地址", "帮我寄封邮件", "发邮件通知", "写邮件给"
                "发个邮箱消息", "发正式邮件", "邮箱发一下", "帮我写邮件", "邮件提醒对方"
                "发邮件说明情况", "给邮箱发消息", "发一封正式的信", "邮箱传消息", "发封邮件"
            ],
            "handler": self.send_qq_email_tool
        }

        # ---------- 群成员身份 ----------
        registry["get_user_group_role"] = {
            "name": "get_user_group_role",
            "description": "查询指定用户在指定QQ群中的身份（群主/管理员/成员）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群号，必填"},
                    "user_id": {"type": "string", "description": "用户QQ号，必填"}
                },
                "required": ["group_id", "user_id"]
            },
            "keywords": [
                "群身份", "管理员", "群主", "成员", "权限", "role", "group role", "查身份", "是什么身份", "什么角色",
                "群内身份", "群内职位", "查看权限", "检查身份", "查询角色", "用户角色", "get role", "check role",
                "user role", "member role", "群地位",
                "他是管理吗", "谁是群主", "查一下他的身份", "他在群里的职位", "那个人是什么身份"
                "他是管理员还是成员", "看看群主是谁", "查查权限", "他有没有管理权限", "这个人在群里干嘛的"
                "群里的身份查询", "他是普通成员吗", "查他群职位", "看下某人身份", "群里什么地位"
                "管理员身份查询", "成员身份看看", "他管理着群吗", "查某人的群角色", "群内职位查询"
            ],
            "handler": self.get_user_group_role
        }

        # ---------- 群管理基础 ----------
        registry["set_essence_msg"] = {
            "name": "set_essence_msg",
            "description": "将引用消息添加到群精华。使用时需要引用要设置精华的消息。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "精华消息", "加精", "设为精华", "essence", "pin message", "设置精华", "标记精华", "精华", "加精华",
                "设为群精华", "添加精华", "推为精华", "加精消息", "pin msg", "set essence", "make essence",
                "这条消息加精华", "把这条设为精华", "精华一下", "这条很有用设精华", "收藏到精华"
                "放进群精华", "这条设精", "把刚才那条加精", "加到精华消息", "消息加精"
                "把这条钉到精华", "精华这条发言", "加入精华列表", "这个值得加精", "保留为精华"
                "设成精华消息", "精华设置", "把那条设精华", "选为精华",
                "把这条收进精华"
            ],
            "handler": self.set_essence_msg
        }

        registry["delete_essence_msg"] = {
            "name": "delete_essence_msg",
            "description": "将引用消息从群精华中移除。使用时需要引用要取消精华的消息。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "取消精华", "移除精华", "unpin", "delete essence", "取消加精", "去掉精华", "删除精华", "撤销精华",
                "移出精华", "unset essence", "remove essence", "unpin message", "取消精华消息",
                "把那条精华撤了", "取消这条精华", "从精华里移除", "这条别精了", "撤掉精华"
                "精华取消掉", "那条不用精华了", "移出群精华", "把精华撤下来", "取消那条加精"
                "删除精华消息", "精华里去掉", "撤销精华设置", "那条移除精华", "不要精华了"
                "精华取消一下", "把这条从精华删除", "撤销加精", "精华下架", "去掉精华标记"
            ],
            "handler": self.delete_essence_msg
        }

        registry["set_group_ban"] = {
            "name": "set_group_ban",
            "description": "禁言或解禁指定用户。duration为禁言秒数（必须是60的倍数），设置为0即解除禁言。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "要禁言/解禁的用户QQ号"},
                    "duration": {"type": "integer", "description": "禁言持续时间（秒），0表示解禁"}
                },
                "required": ["user_id", "duration"]
            },
            "keywords": [
                "禁言", "解禁", "ban", "mute", "禁言用户", "解除禁言", "unmute", "禁止发言", "不许说话", "闭嘴",
                "关小黑屋", "封口", "禁言某人", "让他闭嘴", "把她禁言", "禁言多少分钟", "解封", "恢复发言",
                "允许说话", "取消禁言", "ban user", "mute member", "unmute user", "shut up", "silence",
                "让他禁言十分钟", "禁他一小时", "把那个人禁言", "禁言五分钟", "让他闭嘴一会儿"
                "先禁言再说", "给他禁言", "禁那个人话", "把某人哑了", "禁止他发言"
                "禁言到明天", "把他关小黑屋", "先禁言处理", "让他安静会儿", "解禁某人"
                "放他出来", "解除他的禁言", "让他可以说话", "取消那个禁言", "把他放出来说话"
            ],
            "handler": self.set_group_ban
        }

        registry["set_group_kick"] = {
            "name": "set_group_kick",
            "description": "将用户从群聊中移除。需要开启踢人功能（kick_enabled=true）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "要踢出的用户QQ号"}
                },
                "required": ["user_id"]
            },
            "keywords": [
                "踢人", "移除成员", "kick", "踢出群", "请出群", "踢掉", "移除", "逐出", "赶出去", "踢了",
                "把他踢了", "把她踢了", "移除群聊", "移出群", "删除成员", "kick user", "remove member", "boot",
                "expel", "banish",
                "把那个人踢出去", "踢掉这个人", "让他退群", "把某某请出群", "移出这个人"
                "把捣乱的踢了", "踢出群聊", "这个人不要了踢掉", "把他移出群聊", "请他出去"
                "踢了这个号", "驱逐出群", "把那人移除", "该踢的踢了", "把他赶出去"
                "移除那个成员", "这人踢掉", "踢人操作", "让他离开本群",
                "把这个人踢出群"
            ],
            "handler": self.set_group_kick
        }

        registry["set_group_whole_ban"] = {
            "name": "set_group_whole_ban",
            "description": "开启或关闭全体禁言。",
            "parameters": {
                "type": "object",
                "properties": {
                    "enable": {"type": "boolean", "description": "True开启全体禁言，False关闭"}
                },
                "required": ["enable"]
            },
            "keywords": [
                "全体禁言", "全员禁言", "全群禁言", "mute all", "whole ban", "全部禁言", "所有人禁言", "开启全员禁言",
                "关闭全员禁言", "全群静音", "全体静音", "mute everyone", "ban all", "全群闭嘴",
                "全员禁言一下", "所有人都不许说话", "全群安静", "开全体禁言", "大家先别说话"
                "全群禁言模式", "关闭全体禁言", "解除全员禁言", "让大家说话", "全群解禁"
                "所有人禁言一小时", "禁全群的话", "开启全员静音", "全群闭嘴模式", "全体禁言开启"
                "取消全群禁言", "全员闭麦", "全群静音处理", "整个群禁言", "群禁言开关"
            ],
            "handler": self.set_group_whole_ban
        }

        registry["set_group_card"] = {
            "name": "set_group_card",
            "description": "修改群成员的群昵称（群名片）。card为空字符串时取消群昵称。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "要修改群昵称的用户QQ号"},
                    "card": {"type": "string", "description": "新的群昵称，为空则取消"}
                },
                "required": ["user_id", "card"]
            },
            "keywords": [
                "群昵称", "群名片", "改名片", "set card", "改名", "nickname", "修改群昵称", "改群名", "设置群名片",
                "修改名片", "改他的名片", "改她的名片", "群内昵称", "群别名", "group nickname", "set nickname",
                "change card", "update card", "rename member",
                "把他的群昵称改成", "帮他改个名片", "给某人改群名片", "改下他的群称", "设置群内昵称"
                "把群名片改了", "给他起个群昵称", "修改某人名片", "改群里的名字", "群名片设成"
                "取消他的群名片", "名片清空", "给新人改名片", "统一群名片", "改他卡片名"
                "群昵称调整", "换张名片", "他的名片不对", "群称修改", "给他改个称呼"
            ],
            "handler": self.set_group_card
        }

        registry["send_group_notice"] = {
            "name": "send_group_notice",
            "description": "发布群公告。",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "公告内容"}
                },
                "required": ["content"]
            },
            "keywords": [
                "群公告", "发布公告", "notice", "announcement", "通知", "发公告", "群通知", "发群公告", "写公告",
                "贴公告", "公布", "广而告之", "群内通知", "发布群通知", "send notice", "post announcement",
                "group notice", "make announcement",
                "发个群公告", "群里通知一下", "公告写一下", "把通知发到公告", "发个全员公告"
                "群公告更新", "写个通知贴公告", "发布新公告", "公告栏发一下", "通知全体成员"
                "群内广而告之", "发个重要通知", "公告发出去", "更新群通知", "写公告通知大家"
                "把规则发公告", "公告提醒", "群公告发布", "发条群消息公告", "通知公告一下"
            ],
            "handler": self.send_group_notice
        }

        registry["delete_group_notice"] = {
            "name": "delete_group_notice",
            "description": "撤回群公告。",
            "parameters": {
                "type": "object",
                "properties": {
                    "notice_id": {"type": "string", "description": "公告ID"}
                },
                "required": ["notice_id"]
            },
            "keywords": [
                "删除公告", "撤回公告", "delete notice", "取消公告", "移除公告", "撤公告", "删公告", "删除群公告",
                "撤销群公告", "remove notice", "recall notice",
                "把那个公告撤了", "公告不需要了", "删掉那条公告", "公告下架", "把旧公告删了"
                "那条通知删掉", "公告清理", "撤掉旧通知", "公告过期删了", "删除群通知"
                "去掉那个公告", "公告撤回", "清掉公告栏", "那条公告作废", "删公告操作"
                "公告移除", "把通知撤下来", "旧公告清理",
                "那条公告撤下来"
                "公告删一删"
            ],
            "handler": self.delete_group_notice
        }

        registry["list_group_files"] = {
            "name": "list_group_files",
            "description": "查询群文件列表（根目录）。返回文件名和大小。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "群文件", "文件列表", "list files", "查看文件", "群共享文件", "群资料", "群文档", "有哪些文件",
                "看看群文件", "列出群文件", "group files", "list group files", "show files", "dir",
                "群文件有什么", "看看群里的文件", "群共享里都有啥", "群文件都有哪些", "群资料看下"
                "群里存了什么文件", "列出共享文件", "群盘里有什么", "看下群文档", "群文件清单"
                "群里有啥资料", "共享文件夹内容", "群文件浏览", "群存储内容", "看看共享区"
                "群文件目录", "文件都有啥", "群文件区看看", "群资源列表", "群文件情况"
            ],
            "handler": self.list_group_files
        }

        registry["delete_group_file"] = {
            "name": "delete_group_file",
            "description": "删除群文件。可通过 file_id 指定要删除的文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "文件ID，必填（可通过 list_group_files 获取）"}
                },
                "required": ["file_id"]
            },
            "keywords": [
                "删除群文件", "删文件", "delete file", "移除文件", "删除群共享", "删掉群文件", "清除群文件",
                "remove file", "delete group file", "erase file",
                "把那个群文件删了", "群里的文件删掉", "删掉共享文件", "把过期文件删了", "群文件清除"
                "那个文件不要了", "移除群里的文件", "删掉那个附件", "群文件删除操作", "清理群文件"
                "删除共享文档", "把那个删了群文件", "移除共享区文件", "清掉那个文件", "群文件去掉"
                "删除群里资料", "那个群文件作废", "文件从群里删除", "清除共享文件", "删除群内文件"
            ],
            "handler": self.delete_group_file
        }

        registry["get_group_members_info"] = {
            "name": "get_group_members_info",
            "description": "获取当前群聊的成员信息列表（包含user_id、display_name、username、role）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "群成员", "成员列表", "member list", "群友", "查看成员", "群成员信息", "群内成员", "群成员名单",
                "列出成员", "list members", "group members", "show members", "who is in group",
                "群里有多少人", "看看群成员都有谁", "成员名单", "群友列表", "都谁是群里的"
                "群成员情况", "查一下群人数", "群里的成员看看", "列出所有人", "群成员都有哪些人"
                "看下群友", "成员信息查一下", "群内人员", "群人数查询", "这个群都有谁"
                "群成员统计", "看看群里的伙伴", "群人员列表", "成员都有谁", "群成员查询"
            ],
            "handler": self.get_group_members_info
        }

        # ---------- 群管理增强 ----------
        registry["set_group_admin"] = {
            "name": "set_group_admin",
            "description": "设置或取消群管理员。需要机器人是群主。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "目标用户QQ号，必填"},
                    "enable": {"type": "boolean", "description": "True设置为管理员，False取消管理员"}
                },
                "required": ["user_id", "enable"]
            },
            "keywords": [
                "设置管理员", "取消管理员", "admin", "群管", "任命", "给管理", "提升为管理", "设为管理", "撤管理",
                "下管理", "取消管理", "set admin", "promote to admin", "demote from admin", "make admin",
                "remove admin", "群管理员",
                "给他个管理员", "让某人当管理", "提拔他为管理", "给他管理权限", "任命管理员"
                "把管理给某人", "撤掉他的管理", "取消他管理员", "管理撤了", "不再让他管理"
                "收回管理权限", "让他管群", "设某人为管理", "他当管理员吧", "给这个人管理"
                "撤他的管理职位", "管理资格给他", "取消管理资格", "管理员设置", "群管理任命"
            ],
            "handler": self.set_group_admin
        }

        registry["set_group_name"] = {
            "name": "set_group_name",
            "description": "修改群名称。需要机器人有相应的管理权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_name": {"type": "string", "description": "新的群名称，必填"}
                },
                "required": ["group_name"]
            },
            "keywords": [
                "群名称", "改名", "修改群名", "rename group", "群名", "改群名", "重命名群", "变更群名称",
                "set group name", "change group name", "update group name",
                "群名改成", "给群改个名", "换个群名", "群名字改成", "把群名换一下"
                "改下群名称", "群名称更换", "这个群改名叫", "群改名操作", "重命名这个群"
                "群标题改成", "给群起个新名", "群名修改一下", "变更群名", "群叫什么改成"
                "群名换新", "改群称呼", "群名称重设", "换群名称", "群名字更新"
            ],
            "handler": self.set_group_name
        }

        registry["get_group_notice_list"] = {
            "name": "get_group_notice_list",
            "description": "获取群公告列表。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "公告列表", "查看公告", "list notices", "群公告列表", "所有公告", "列出公告", "show notices",
                "get notices", "list group notices",
                "群公告都有啥", "看看现在的公告", "公告内容看下", "群里发的什么公告", "公告栏里有什么"
                "列出现有公告", "查看群通知", "公告有几条", "看看公告说了啥", "群公告内容"
                "当前的公告", "公告都写了什么", "群通知列表", "公告信息查看", "看下公告栏"
                "公告显示", "群公告查询", "有哪些公告", "公告一览", "公告列表看看"
            ],
            "handler": self.get_group_notice_list
        }

        registry["upload_group_file"] = {
            "name": "upload_group_file",
            "description": "上传本地文件到群文件。需要机器人有上传权限。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "本地文件的绝对路径，必填"},
                    "file_name": {"type": "string", "description": "上传后显示的文件名，可选"}
                },
                "required": ["file_path"]
            },
            "keywords": [
                "上传文件", "群文件上传", "upload file", "传文件", "上传到群", "群共享上传", "发送文件到群",
                "upload to group", "share file",
                "把这个文件传群里", "传文件到群共享", "上传到群文件", "把资料传上去", "群共享传个文件"
                "文件传到群里", "帮我把文件传群", "上传这个文档", "把压缩包传群里", "群文件上传一下"
                "传个东西到群", "共享区上传", "把图片传群文件", "上传资料到群", "文件上到群"
                "往群里传文件", "上传附件到群", "群文件区上传", "把表格传上去", "文件上传群共享"
            ],
            "handler": self.upload_group_file
        }

        registry["create_group_file_folder"] = {
            "name": "create_group_file_folder",
            "description": "在群文件根目录创建文件夹。",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_name": {"type": "string", "description": "文件夹名称，必填"}
                },
                "required": ["folder_name"]
            },
            "keywords": [
                "新建文件夹", "创建目录", "create folder", "新建目录", "创建群文件夹", "群文件新建文件夹",
                "make directory", "new folder",
                "群文件建个文件夹", "新建个分类文件夹", "群里建个目录", "建个资料文件夹", "创建个新文件夹"
                "群盘新建目录", "加个文件夹", "开个新文件夹", "建个相册文件夹", "文件夹建一下"
                "分类文件夹创建", "建个共享目录", "群文件加目录", "新建资料夹", "创建存储文件夹"
                "建个文件夹放文件", "新目录创建", "文件夹加一个", "建个文档夹", "目录新建"
            ],
            "handler": self.create_group_file_folder
        }

        registry["delete_group_folder"] = {
            "name": "delete_group_folder",
            "description": "删除群文件夹（注意：会连带删除文件夹内所有文件）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder_id": {"type": "string", "description": "文件夹ID，必填（可通过 list_group_files 获取）"}
                },
                "required": ["folder_id"]
            },
            "keywords": [
                "删除文件夹", "删目录", "delete folder", "移除文件夹", "删除群文件夹", "remove folder",
                "delete directory",
                "把那个文件夹删了", "文件夹不要了", "删掉那个目录", "移除那个文件夹", "清空并删除文件夹"
                "文件夹删除操作", "把目录删掉", "删掉共享文件夹", "那个分类删了", "文件夹清除"
                "目录移除", "删掉资料夹", "把空文件夹删了", "文件夹作废", "去掉那个目录"
                "删除群目录", "文件夹清理删除", "那个夹子删了", "目录清理", "移除共享目录"
            ],
            "handler": self.delete_group_folder
        }

        registry["get_group_honor_info"] = {
            "name": "get_group_honor_info",
            "description": "获取群荣誉信息（龙王、群聊之火、快乐源泉等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "honor_type": {"type": "string", "description": "荣誉类型，可选：talkative(龙王)/performer(群聊之火)/legend(传说)/strong_newbie(新人王)/emotion(快乐源泉)/all(全部)，默认all"}
                },
                "required": []
            },
            "keywords": [
                "龙王", "荣誉", "群聊之火", "快乐源泉", "honor", "群荣誉", "查看荣誉", "群内荣誉", "群称号",
                "群活跃", "group honor", "查看龙王", "谁最活跃", "群称号列表",
                "谁是龙王", "群荣誉看看", "活跃度排行", "快乐源泉是谁", "群聊之火是谁"
                "谁是话痨", "群里的荣誉榜", "看看谁最活跃", "龙王榜单", "荣誉统计"
                "群活跃排行", "新人王是谁", "传说勋章是谁", "群里荣誉查询", "活跃王是谁"
                "聊天之火查看", "荣誉信息", "群里谁贡献大", "荣誉头衔查看", "群荣誉榜单"
            ],
            "handler": self.get_group_honor_info
        }

        registry["get_group_at_all_remain"] = {
            "name": "get_group_at_all_remain",
            "description": "查询群聊中 @全体成员 的剩余次数。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "@全体成员", "at全体", "剩余次数", "at all remain", "还能@几次", "@所有人剩余次数",
                "at全体剩余", "查看@全体次数", "check at all", "at all quota",
                "还能@全员几次", "艾特全体还剩几次", "@全体还剩多少", "看看at全体次数", "全体艾特余量"
                "@所有人还有几次", "at全员剩余", "今日@全体次数", "查询@全体余量", "at全体剩余几次"
                "@次数查询", "剩余的at次数", "全员at额度", "还能@多少次", "看看@余量"
                "@全体成员额度", "at余量查询", "剩余at次数", "全体at还剩几次", "@全体还剩几次"
            ],
            "handler": self.get_group_at_all_remain
        }

        registry["set_group_special_title"] = {
            "name": "set_group_special_title",
            "description": "设置群成员专属头衔（需要群主权限）。头衔长度不超过6个字符。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "目标用户QQ号，必填"},
                    "special_title": {"type": "string", "description": "专属头衔，空字符串表示取消头衔"}
                },
                "required": ["user_id", "special_title"]
            },
            "keywords": [
                "专属头衔", "头衔", "特殊头衔", "title", "special title", "给头衔", "设置头衔", "授予头衔",
                "取消头衔", "群头衔", "成员头衔", "set title", "custom title",
                "给他个专属头衔", "头衔设成", "给某人起个头衔", "授予专属称号", "换个头衔"
                "头衔改成", "给他弄个称号", "取消他的头衔", "头衔清空", "给他换个花样头衔"
                "成员专属称号", "设置个人头衔", "头衔发一个", "封个头衔", "称号给他改了"
                "专属名号设置", "把头衔去掉", "赐个头衔", "头衔变更", "给他定个头衔"
            ],
            "handler": self.set_group_special_title
        }

        registry["get_group_shut_list"] = {
            "name": "get_group_shut_list",
            "description": "获取当前群聊中被禁言的成员列表。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "禁言列表", "被禁言", "shut list", "muted members", "谁被禁言了", "禁言人员", "查看禁言",
                "list muted", "show muted", "禁言中的人",
                "看看禁言名单", "现在谁禁着言", "被禁的人有哪些", "禁言名单查询", "小黑屋里都有谁"
                "谁在禁言中", "被禁言的成员", "看看谁闭嘴了", "禁言情况查询", "禁言中的都有谁"
                "谁被关了", "被禁人员列表", "禁言查询", "现在禁着谁", "禁言状态查看"
                "谁被哑了", "禁言中名单", "查禁言的人", "看看禁言情况",
                "看看谁被禁言中"
            ],
            "handler": self.get_group_shut_list
        }

        registry["get_group_ignore_add_request"] = {
            "name": "get_group_ignore_add_request",
            "description": "获取群聊中被忽略的加群请求列表。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "加群请求", "忽略请求", "入群申请", "join request", "被忽略的加群", "忽略的申请", "查看忽略请求",
                "pending requests", "ignored join requests",
                "有没有被忽略的入群申请", "加群请求看看", "谁申请加群了", "入群申请列表", "被忽略的申请"
                "漏掉的加群申请", "加群审批情况", "有人要进群吗", "看看入群请求", "申请进群的人"
                "被搁置的申请", "入群审核记录", "加群申请查询", "没处理的申请", "申请名单看看"
                "入群请求有哪些", "被忽略的加群人", "待处理申请", "加群请求记录", "审查入群申请"
            ],
            "handler": self.get_group_ignore_add_request
        }

        registry["set_group_add_option"] = {
            "name": "set_group_add_option",
            "description": "设置群聊的加群方式。",
            "parameters": {
                "type": "object",
                "properties": {
                    "option": {"type": "string", "description": "加群选项，必填。可选值：allow(允许任何人)/need_verify(需要验证)/not_allow(不允许加群)"}
                },
                "required": ["option"]
            },
            "keywords": [
                "加群方式", "入群设置", "join option", "验证", "允许加群", "禁止加群", "加群验证", "加群权限",
                "设置加群", "群加入方式", "set join option", "group join setting",
                "允许任何人加群", "加群要验证", "不许别人加群", "关闭入群", "开放加群"
                "设置入群验证", "加群方式改一下", "群加人设置", "改成需要验证", "入群权限设置"
                "加群开关", "谁能进群设置", "加群申请方式", "进群条件设置", "改加入方式"
                "群准入设置", "开放所有人进群", "加群限制", "入群审核开关",
                "不许任何人加群"
            ],
            "handler": self.set_group_add_option
        }

        registry["send_group_sign"] = {
            "name": "send_group_sign",
            "description": "群打卡（需要机器人是群成员）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "打卡", "群打卡", "签到", "sign", "群签到", "每日打卡", "群内打卡", "check in", "group sign",
                "daily sign",
                "帮我群打卡", "今天签到一下", "签个到", "群里签个到", "打卡一下"
                "帮我签到", "群签到操作", "今天还没打卡", "来打个卡", "签到领经验"
                "打卡走起", "签到的操作", "日常打卡", "群里每日签到", "签到打卡"
                "帮我打个卡", "今日签到", "群打卡功能", "签到一下群",
                "打卡签到一下"
            ],
            "handler": self.send_group_sign
        }

        # ---------- 设置QQ头像 ----------
        registry["set_qq_avatar"] = {
            "name": "set_qq_avatar",
            "description": "设置机器人的QQ头像，需要提供图片文件路径/URL/Base64。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file": {"type": "string", "description": "图片路径、URL或Base64，必填。"}
                },
                "required": ["file"]
            },
            "keywords": [
                "QQ头像", "设置头像", "更换头像", "avatar", "profile picture", "改头像", "换头像", "头像设置",
                "上传头像", "更新头像", "set avatar", "change avatar", "update avatar", "换一个头像",
                "换个头像", "头像换成这张", "把头像改了", "设置成这个头像", "更新头像图片"
                "换张新头像", "帮我换头像", "头像用这张图", "改下QQ头像", "头像图片设置"
                "给机器人换头像", "把头像设为", "换用这张图当头像", "头像变更", "用这个做头像"
                "设置个新头像", "换头像操作", "把头像换了", "修改头像图片", "头像重设"
            ],
            "handler": self.set_qq_avatar
        }

        # ---------- 群文件移动/重命名/传输 ----------
        registry["move_group_file"] = {
            "name": "move_group_file",
            "description": "移动群文件到指定目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "文件ID，必填"},
                    "current_parent_directory": {"type": "string", "description": "当前父目录ID，根目录为/"},
                    "target_parent_directory": {"type": "string", "description": "目标父目录ID，根目录为/"}
                },
                "required": ["file_id", "current_parent_directory", "target_parent_directory"]
            },
            "keywords": [
                "移动文件", "移动群文件", "move file", "剪切", "文件移动", "移动位置", "挪文件", "转移文件",
                "移动群共享", "move group file", "relocate file",
                "把文件移到那个文件夹", "文件挪个位置", "把群文件移动", "文件移到分类里", "挪到那个目录"
                "文件换个文件夹", "移动到指定目录", "把文件归档", "文件转移位置", "挪文件操作"
                "文件搬家", "整理文件位置", "把文档移过去", "文件移动到新目录", "移动群共享文件"
                "把那个文件挪走", "文件位置调整", "转移文件目录", "文件移位", "归类文件"
            ],
            "handler": self.move_group_file
        }

        registry["rename_group_file"] = {
            "name": "rename_group_file",
            "description": "重命名群文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "文件ID，必填"},
                    "current_parent_directory": {"type": "string", "description": "当前父目录ID，根目录为/"},
                    "new_name": {"type": "string", "description": "新文件名，必填"}
                },
                "required": ["file_id", "current_parent_directory", "new_name"]
            },
            "keywords": [
                "重命名文件", "改名", "rename file", "文件重命名", "修改文件名", "群文件改名", "更改文件名",
                "rename group file",
                "文件重命名一下", "把文件名改了", "那个文件改个名", "重命名群文件", "文件名换成"
                "改下文件标题", "文件名字改一下", "给文件换个名", "文件改名操作", "文档重命名"
                "把那个文件改名", "文件名称修改", "文件名更新", "重命名一下资料", "改下那个文件名"
                "文件换名字", "重命名共享文件", "文件改名", "文件名称变更", "文件改名处理"
            ],
            "handler": self.rename_group_file
        }

        registry["trans_group_file"] = {
            "name": "trans_group_file",
            "description": "传输群文件（获取下载链接等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "file_id": {"type": "string", "description": "文件ID，必填"}
                },
                "required": ["file_id"]
            },
            "keywords": [
                "传输文件", "获取文件链接", "trans file", "下载链接", "文件直链", "群文件下载", "获取下载地址",
                "get file url", "transfer file",
                "给我那个文件的下载链接", "群文件怎么下载", "拿一下文件链接", "把群文件传给我", "文件直链给我"
                "获取那个文件", "群文件链接发我", "下载那个群文件", "文件地址给我", "取一下文件"
                "群文件取回来", "把文件链接给我", "文件下载地址", "要那个文件", "群共享文件下载"
                "文件链接提取", "拿文件下来", "文件传输给我", "取群文件", "获取共享文件"
            ],
            "handler": self.trans_group_file
        }

        # ---------- 点赞 ----------
        registry["send_like"] = {
            "name": "send_like",
            "description": "给指定用户点赞（名片赞）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "对方QQ号，必填"},
                    "times": {"type": "integer", "description": "点赞次数，默认1，建议不超过10"}
                },
                "required": ["user_id"]
            },
            "keywords": [
                "点赞", "名片赞", "like", "送赞", "点个赞", "给个赞", "赞一个", "点赞一下", "刷赞", "送爱心",
                "send like", "give like", "thumb up", "praise",
                "给他点十个赞", "帮某人点赞", "赞他一下", "给他刷赞", "送他名片赞"
                "给那个人点赞", "赞一下好友", "给他点满赞", "帮忙点赞", "点赞操作"
                "送几个赞", "给他点赞鼓励", "点十个赞", "赞爆他", "名片赞来一套"
                "给他送赞", "点赞这个号", "给好友送赞", "赞他",
                "给他点赞一下"
            ],
            "handler": self.send_like_tool
        }

        # ---------- 获取历史消息 ----------
        registry["get_group_msg_history"] = {
            "name": "get_group_msg_history",
            "description": "获取群里最新的一批消息记录，可用于查看最近群内在聊什么、回顾群聊内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群号，可选，默认为当前群聊"},
                    "count": {"type": "integer", "description": "获取最近多少条消息，默认20，最大100。用户说'获取10条'时传10"}
                },
                "required": []
            },
            "keywords": [
                "历史消息", "聊天记录", "history", "message log", "群记录", "群聊天记录", "过往消息", "旧消息",
                "查看历史", "群历史", "group history", "get history", "past messages",
                "群聊记录", "群聊历史", "群消息记录", "群内聊天", "群里说了什么", "群聊天",
                "看看群消息", "查群记录", "群对话", "群消息历史", "群聊内容", "群消息回溯",
                "群内记录", "群里消息", "群最近消息", "群最新消息", "lookup group messages",
                "group chat log", "group conversation", "群聊历史记录",
                "刚才群里聊了什么", "看看群里在聊啥", "最近群里说了什么", "翻一下群聊天记录", "群里刚才发生什么"
                "群消息看下", "拉取聊天记录", "群里都说了啥", "看看最近的群聊", "群聊回顾"
                "群里聊什么话题", "查一下群聊内容", "刚才错过了什么", "群里最新消息", "看看大家聊什么"
                "群消息回放", "把群记录给我", "群里发言记录", "回顾一下群聊", "群聊上下文"
            ],
            "handler": self.get_group_msg_history
        }

        registry["get_friend_msg_history"] = {
            "name": "get_friend_msg_history",
            "description": "获取与好友的最新一批私聊消息记录，可用于查看与好友最近的聊天内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "好友QQ号，必填"},
                    "count": {"type": "integer", "description": "获取最近多少条消息，默认20，最大100。用户说'获取10条'时传10"}
                },
                "required": ["user_id"]
            },
            "keywords": [
                "好友历史", "私聊记录", "friend history", "聊天记录", "私聊历史", "与某人的记录",
                "查看私聊记录", "friend chat history", "private history",
                "私聊聊天", "私聊消息", "好友聊天", "看看和某人的聊天", "查私聊记录",
                "好友对话", "私聊对话", "私人消息记录", "和XXX的聊天", "私聊历史消息",
                "和好友的聊天", "私人聊天", "私信记录", "私信历史", "private message log",
                "direct message history",
                "我和他聊过什么", "看下和某人的聊天记录", "私聊记录翻一下", "他给我发过什么", "上次聊到哪了"
                "看看私聊内容", "和好友的对话记录", "翻翻我们的聊天", "私聊历史看看", "之前聊了什么"
                "查一下私信记录", "和他的聊天回顾", "看看聊天到哪", "好友消息记录", "我们聊过的话题"
                "私聊回看", "把聊天记录给我", "看看之前对话", "聊天上下文查看", "回顾私聊内容"
            ],
            "handler": self.get_friend_msg_history
        }

        # ---------- 设置群头像 ----------
        registry["set_group_portrait"] = {
            "name": "set_group_portrait",
            "description": "设置群头像，需要提供群号和图片文件路径/URL/Base64。",
            "parameters": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "群号"},
                    "file": {"type": "string", "description": "图片路径、URL或Base64，必填"}
                },
                "required": ["group_id", "file"]
            },
            "keywords": [
                "群头像", "设置群头像", "group portrait", "group avatar", "改群头像", "换群头像", "群图标",
                "set group avatar", "change group icon",
                "群头像换成这张", "给群换个头像", "把群头像改了", "设置群图标", "群头像用这张"
                "换个群图", "更新群头像", "群图片改一下", "把群像换了", "设置群封面头像"
                "群头像重设", "这张图设群头像", "换群的头像", "群头像更新一下", "群标志设置"
                "改群图标", "群头像换新", "用这个当群头像", "群头像修改", "群形象照设置"
            ],
            "handler": self.set_group_portrait
        }

        # ---------- 获取自定义表情 ----------
        registry["fetch_custom_face"] = {
            "name": "fetch_custom_face",
            "description": "获取机器人的自定义表情列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "description": "获取数量，默认48"}
                },
                "required": []
            },
            "keywords": [
                "自定义表情", "表情列表", "custom face", "emoji", "表情包", "我的表情", "机器人表情", "收藏表情",
                "get custom faces", "list faces", "fetch faces",
                "看看机器人收藏的表情", "表情包列表", "有哪些表情", "机器人的表情", "表情看看"
                "收藏的表情包", "拉取表情列表", "自定义表情有哪些", "看看表情库存", "表情库"
                "表情都有啥", "我的表情包", "表情清单", "有哪些自定义表情", "翻翻表情"
                "表情查看", "收藏表情看看", "表情图列表", "sticker列表", "表情资源"
            ],
            "handler": self.fetch_custom_face
        }

        # ---------- 设置输入状态 ----------
        registry["set_input_status"] = {
            "name": "set_input_status",
            "description": "设置输入状态（显示正在输入...）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "目标用户QQ号，私聊时必填，群聊时可省略"},
                    "event_type": {"type": "integer", "description": "事件类型，1表示正在输入，2表示取消，默认1"}
                },
                "required": []
            },
            "keywords": [
                "输入状态", "正在输入", "typing", "输入中", "显示输入", "设置输入中", "让对方看到正在输入",
                "show typing", "typing indicator",
                "显示正在输入", "让对方以为在打字", "输入状态装一下", "装作正在打字", "显示打字中"
                "取消正在输入", "别显示在输入", "对方看到输入中", "打字状态设置", "正在输入效果"
                "假装在打字", "typing状态", "显示正在打字", "输入状态开启", "输入状态关闭"
                "让他看到我打字", "输入中显示", "打字中提示", "开启输入提示", "关闭输入提示"
            ],
            "handler": self.set_input_status_tool
        }

        # ---------- AI 声聊 ----------
        registry["get_ai_characters"] = {
            "name": "get_ai_characters",
            "description": "获取当前可用的 AI 语音角色列表。在发送 AI 语音前可调用此工具了解可选角色。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "AI语音", "语音角色", "AI角色", "characters", "声聊", "音色", "有哪些角色", "AI音色列表",
                "语音角色列表", "list characters", "get voices", "voice characters", "AI voice",
                "有哪些声音可以用", "语音音色列表", "看看有什么角色", "能用的嗓音", "声线有哪些"
                "语音角色都有谁", "看看音色库", "配音角色列表", "有哪些AI声", "音色选择"
                "声音角色查询", "可用的语音", "角色声音列表", "看看有哪些声优", "语音人物列表"
                "AI声线", "声音清单", "音色查看", "语音角色选择", "有几种声音"
            ],
            "handler": self.get_ai_characters_tool
        }

        registry["send_ai_voice"] = {
            "name": "send_ai_voice",
            "description": "在群聊中发送 AI 语音消息（使用指定角色的音色朗读文本）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要转换为语音的文本内容，必填"},
                    "character": {"type": "string", "description": "AI 角色ID或名称，可选。若不填则使用配置文件中的默认角色或自动选择第一个可用角色"}
                },
                "required": ["text"]
            },
            "keywords": [
                "AI语音", "发送语音", "语音消息", "朗读", "voice", "speak", "tts", "语音合成", "文字转语音",
                "让机器人说话", "机器人语音", "AI朗读", "ai voice", "text to speech", "say",
                "用语音说这句话", "发段语音给我", "读一下这段话", "语音念出来", "用某个角色的声音说"
                "发条语音消息", "把文字转语音发我", "用甜妹声音说", "语音朗读这段", "说给我听"
                "发一条声音", "念给我听", "语音播报一下", "tts读一下", "发个音频"
                "让他用语音说", "转换为语音发送", "声音消息发送", "语音说出来", "配音发一下"
            ],
            "handler": self.send_ai_voice_tool
        }

        # ---------- 联系人 ----------
        registry["search_contacts"] = {
            "name": "search_contacts",
            "description": "搜索QQ好友或群聊，支持按QQ号、昵称、群名模糊匹配。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "搜索关键词，必填（可以是QQ号、昵称或群名的一部分）"},
                    "search_type": {"type": "string", "description": "搜索范围，可选值：all/friend/group，默认all"}
                },
                "required": ["keyword"]
            },
            "keywords": [
                "搜索好友", "搜索群", "查找联系人", "search contact", "找人", "找群", "搜索用户", "查找好友",
                "查找群", "搜一下", "找一下", "搜索QQ", "search friend", "search group", "lookup",
                "找一下某某的QQ", "帮我查个人", "那个群叫什么找一下", "搜索一下这个人", "查查好友"
                "找个群", "谁叫这个名字", "帮我找人", "联系人查找", "搜下这个号"
                "查找某群", "找好友信息", "搜索联系人信息", "群里找人", "找一下那个群"
                "查这个人", "搜某人", "找群聊", "好友搜索一下", "contact查找"
            ],
            "handler": self.search_contacts
        }

        registry["list_contacts"] = {
            "name": "list_contacts",
            "description": "获取好友或群聊列表（不进行模糊搜索，直接列出）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "contact_type": {"type": "string", "description": "类型，可选值：all/friend/group，默认all"},
                    "limit": {"type": "integer", "description": "返回的最大数量，默认20，最大100"}
                },
                "required": []
            },
            "keywords": [
                "好友列表", "群列表", "联系人", "contact list", "friends", "groups", "列出好友", "列出群聊",
                "所有好友", "所有群", "list friends", "list groups",
                "我有哪些好友", "好友都有谁", "看看我的群", "群都有哪些", "列出所有好友"
                "我的好友名单", "有哪些群聊", "好友数量", "我加了多少群", "联系人都有谁"
                "看看通讯录", "好友一览", "群一览", "我的群组", "所有联系人"
                "好友群列表", "通讯录看看", "我的社交圈", "列出我的群", "好友清单"
            ],
            "handler": self.list_contacts
        }

        # ---------- 设置个人资料 ----------
        registry["set_qq_profile"] = {
            "name": "set_qq_profile",
            "description": "修改机器人自己的QQ个人资料，包括昵称和个人说明。",
            "parameters": {
                "type": "object",
                "properties": {
                    "nickname": {"type": "string", "description": "新的昵称，可选"},
                    "personal_note": {"type": "string", "description": "新的个性签名/个人说明，可选"}
                },
                "required": []
            },
            "keywords": [
                "个人资料", "修改资料", "改昵称", "改签名", "个性签名", "QQ资料", "profile", "set profile",
                "更新资料", "编辑资料", "修改个人信息", "change nickname", "update signature",
                "改一下昵称", "签名换成", "把个性签名改了", "昵称改成", "个人说明修改"
                "改下个人资料", "签名档更新", "换个昵称", "个性签名设置", "资料更新一下"
                "修改签名", "昵称换新", "个人简介修改", "签名改一下", "资料卡修改"
                "改机器人昵称", "更新个人签名", "个人资料设置", "昵称签名一起改", "资料信息变更"
            ],
            "handler": self.set_qq_profile_tool
        }

        # ---------- 闪传功能 ----------
        registry["create_flash_task"] = {
            "name": "create_flash_task",
            "description": "创建闪传任务，用于快速传输文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {"type": "string", "description": "文件路径（多个文件用逗号分隔），必填"},
                    "name": {"type": "string", "description": "任务名称，可选"},
                    "thumb_path": {"type": "string", "description": "缩略图路径，可选"}
                },
                "required": ["files"]
            },
            "keywords": [
                "闪传", "创建闪传", "flash task", "快传", "闪电传输", "create flash", "new flash task",
                "闪传任务", "发起闪传", "创建快传",
                "把这些文件闪传出去", "创建个快传", "文件快速传输", "闪传这个文件", "帮我把文件闪传"
                "发起快传任务", "快速分享文件", "闪传多文件", "创建传输任务", "文件快传一下"
                "生成闪传任务", "大文件传输", "闪传发送准备", "传大文件用闪传", "创建闪传链接"
                "快传任务创建", "文件秒传", "闪电传文件", "闪传打包发送", "多文件快传"
            ],
            "handler": self.create_flash_task_tool
        }

        registry["get_flash_file_list"] = {
            "name": "get_flash_file_list",
            "description": "获取闪传任务中的文件列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "闪传文件列表", "flash files", "查看闪传", "闪传里有什么", "get flash files",
                "闪传文件", "快传文件", "查看快传文件",
                "闪传任务里有什么文件", "快传的文件看看", "闪传包含哪些", "看下闪传内容", "传输任务文件列表"
                "闪传了哪些东西", "快传文件清单", "闪传文件查看", "那个任务传了啥", "闪传内容列表"
                "查看快传内容", "传输的文件列表", "闪传任务详情", "快传里有几个文件", "闪传的资料看看"
                "任务文件清单", "闪传包内容", "看下传了什么", "闪传文件浏览", "快传文件查看"
            ],
            "handler": self.get_flash_file_list_tool
        }

        registry["get_flash_file_url"] = {
            "name": "get_flash_file_url",
            "description": "获取闪传文件的下载链接。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"},
                    "file_name": {"type": "string", "description": "文件名，可选"},
                    "file_index": {"type": "integer", "description": "文件索引，可选"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "闪传下载链接", "flash url", "获取闪传链接", "get flash url", "闪传链接",
                "下载闪传", "快传链接", "快传下载",
                "闪传文件链接给我", "快传下载地址", "那个文件的闪传链接", "闪传怎么下载", "取闪传链接"
                "快传链接发我", "闪传文件下载地址", "获取快传链接", "闪传直链", "下载闪传文件"
                "闪传的URL", "快传文件链接", "闪传取件链接", "把闪传链接给我", "闪传文件地址"
                "快传取链接", "闪传下载", "取件链接获取", "闪传文件提取", "快传直链给我"
            ],
            "handler": self.get_flash_file_url_tool
        }

        registry["send_flash_msg"] = {
            "name": "send_flash_msg",
            "description": "发送闪传消息给好友或群。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"},
                    "user_id": {"type": "string", "description": "用户QQ号，可选"},
                    "group_id": {"type": "string", "description": "群号，可选"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "发送闪传", "send flash", "闪传发送", "发闪传", "send flash msg",
                "快传发送", "发快传", "闪传给别人",
                "把闪传发给他", "闪传发给好友", "快传发到群里", "把传输任务发给某人", "闪传消息发送"
                "发送那个闪传", "把快传发出去", "闪传分享给某人", "快传给他", "闪传发给群"
                "发送快传任务", "闪传传给某人", "把那个闪传发了", "快传消息发送", "闪传送过去"
                "发闪传链接", "快传发送给好友", "闪传群发", "把闪传分享出去", "发送传输链接"
            ],
            "handler": self.send_flash_msg_tool
        }

        registry["get_share_link"] = {
            "name": "get_share_link",
            "description": "获取文件分享链接。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "分享链接", "share link", "获取分享链接", "get share link", "文件分享",
                "生成分享链接", "分享文件", "创建分享",
                "文件分享出去", "把文件链接弄出来", "创建分享链接", "分享这个文件", "文件外链生成"
                "给我个分享地址", "把文件做成链接", "分享链接生成", "文件链接分享", "生成外链"
                "文件分享码", "搞个分享链接", "文件共享链接", "分享地址生成", "链接分享出去"
                "文件公开链接", "分享文件链接", "获取分享地址", "做个分享链接",
                "生成一条分享链接"
            ],
            "handler": self.get_share_link_tool
        }

        registry["get_fileset_info"] = {
            "name": "get_fileset_info",
            "description": "获取文件集详细信息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "文件集信息", "fileset info", "查看文件集", "get fileset", "文件集详情",
                "快传信息", "闪传信息",
                "文件集里有什么", "看下文件集详情", "文件集包含什么", "这个文件集信息", "传输集查看"
                "文件集内容", "查看文件包", "文件集状态", "文件集详情看看", "文件包信息"
                "那批文件的信息", "文件集查询", "看下文件集", "文件集合信息", "文件组详情"
                "文件集说明", "文件包内容查看", "文件集里几件", "查看传输内容", "文件集概况"
            ],
            "handler": self.get_fileset_info_tool
        }

        registry["get_fileset_id"] = {
            "name": "get_fileset_id",
            "description": "通过分享码或链接获取文件集ID。",
            "parameters": {
                "type": "object",
                "properties": {
                    "share_code": {"type": "string", "description": "分享码或分享链接，必填"}
                },
                "required": ["share_code"]
            },
            "keywords": [
                "分享码", "share code", "获取文件集ID", "get fileset id",
                "通过分享码", "解析分享链接", "提取文件集",
                "解析这个分享码", "分享链接转ID", "通过分享码查文件", "把分享链接解析下", "分享码提取"
                "这个链接的文件", "解析分享地址", "分享码对应内容", "链接转文件集", "分享码查询"
                "提取分享内容", "解析取件码", "分享链接识别", "分享码看看", "取件码解析"
                "分享链接对应文件", "解读分享码", "分享链接内容", "从链接取文件集", "分享码反查"
            ],
            "handler": self.get_fileset_id_tool
        }

        registry["download_fileset"] = {
            "name": "download_fileset",
            "description": "下载文件集到本地。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fileset_id": {"type": "string", "description": "文件集ID，必填"}
                },
                "required": ["fileset_id"]
            },
            "keywords": [
                "下载文件集", "download fileset", "下载快传", "下载闪传",
                "获取文件", "拉取文件",
                "把这批文件下载下来", "文件集下载", "把分享的文件下到本地", "下载那个文件包", "取回那批文件"
                "文件集保存本地", "把闪传内容下载", "下载分享的资料", "批量下载文件", "文件包拉取"
                "下载传输内容", "把文件集拉下来", "保存文件集", "下载那堆文件", "取件下载"
                "文件集落地", "全部下载", "把分享内容下载", "文件集获取", "下载到工作区"
            ],
            "handler": self.download_fileset_tool
        }

        # ---------- 在线文件 ----------
        registry["get_online_file_msg"] = {
            "name": "get_online_file_msg",
            "description": "获取在线文件消息列表。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"}
                },
                "required": ["user_id"]
            },
            "keywords": [
                "在线文件", "online file", "查看在线文件", "get online files",
                "文件消息", "文件传输", "在线传输",
                "他给我发的文件看看", "有没有人给我传文件", "在线传的文件", "文件传输消息", "谁给我发过文件"
                "收到的文件列表", "查看别人发的文件", "文件传输记录", "在线文件看看", "给我发的资料"
                "收文件记录", "传给我的文件", "文件消息列表", "在线收发文件", "看看传文件记录"
                "文件请求列表", "别人发的文件", "收到的资料", "传输消息查看", "文件往来记录"
            ],
            "handler": self.get_online_file_msg_tool
        }

        registry["send_online_file"] = {
            "name": "send_online_file",
            "description": "发送在线文件给好友。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"},
                    "file_path": {"type": "string", "description": "本地文件路径，必填"},
                    "file_name": {"type": "string", "description": "文件名，可选"}
                },
                "required": ["user_id", "file_path"]
            },
            "keywords": [
                "发送文件", "send file", "在线发送文件", "send online file",
                "传文件", "文件传输", "发个文件",
                "把文件传给某人", "给好友发个文件", "发个压缩包给他", "传个文件过去", "把资料发给他"
                "给他发送文档", "文件传给这个号", "发个安装包", "把表格发给他", "发文件给好友"
                "传给他", "文件发出去", "发送这个文件", "给他递个文件", "把视频发给他"
                "文件私发", "给某人传文件", "发个大文件", "文件直发", "把文档传给他"
            ],
            "handler": self.send_online_file_tool
        }

        registry["send_online_folder"] = {
            "name": "send_online_folder",
            "description": "发送在线文件夹给好友。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"},
                    "folder_path": {"type": "string", "description": "本地文件夹路径，必填"},
                    "folder_name": {"type": "string", "description": "文件夹名称，可选"}
                },
                "required": ["user_id", "folder_path"]
            },
            "keywords": [
                "发送文件夹", "send folder", "在线发送文件夹", "send online folder",
                "传文件夹", "文件夹传输",
                "把整个文件夹传给他", "发个文件夹过去", "文件夹打包发送", "把目录传给好友", "整个文件夹发过去"
                "传文件夹给某人", "发送整套文件", "文件夹一起发", "把资料夹传过去", "发整个目录"
                "文件夹传输给他", "打包传文件夹", "批量传整个夹子", "发送文件夹内容", "目录发送给好友"
                "文件夹递过去", "整套资料发送", "把文件夹传上去", "传个目录给他", "文件夹发送"
            ],
            "handler": self.send_online_folder_tool
        }

        registry["receive_online_file"] = {
            "name": "receive_online_file",
            "description": "接收在线文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"},
                    "msg_id": {"type": "string", "description": "消息ID，必填"},
                    "element_id": {"type": "string", "description": "元素ID，必填"}
                },
                "required": ["user_id", "msg_id", "element_id"]
            },
            "keywords": [
                "接收文件", "receive file", "接收在线文件", "receive online file",
                "下载文件", "保存文件",
                "把那个文件收下", "接收他发的文件", "同意接收文件", "把传来的文件收了", "收文件操作"
                "接受那个文件", "收下资料", "把文件收进来", "文件收一下", "接受传输"
                "下载他发的文件", "接收传来的资料", "把那个附件收下", "收下他传的", "文件接受"
                "同意收文件", "把文件保存下来", "收那个传的文件", "接受文件传输", "文件接收处理"
            ],
            "handler": self.receive_online_file_tool
        }

        registry["refuse_online_file"] = {
            "name": "refuse_online_file",
            "description": "拒绝接收在线文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"},
                    "msg_id": {"type": "string", "description": "消息ID，必填"},
                    "element_id": {"type": "string", "description": "元素ID，必填"}
                },
                "required": ["user_id", "msg_id", "element_id"]
            },
            "keywords": [
                "拒绝文件", "refuse file", "拒绝接收", "refuse online file",
                "不接收", "取消接收",
                "拒绝那个文件", "不要他发的文件", "拒收文件", "不接收那个文件", "把文件拒了"
                "拒绝接收传输", "那个文件不要", "退回文件", "拒收那个资料", "不接受传输"
                "文件退回去", "拒绝他的文件", "不收了", "拒收附件", "取消收那个文件"
                "拒绝传来的文件", "那个文件拒掉", "不接受文件", "退回传输文件", "拒收处理"
            ],
            "handler": self.refuse_online_file_tool
        }

        registry["cancel_online_file"] = {
            "name": "cancel_online_file",
            "description": "取消在线文件传输。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "用户QQ号，必填"},
                    "msg_id": {"type": "string", "description": "消息ID，必填"}
                },
                "required": ["user_id", "msg_id"]
            },
            "keywords": [
                "取消文件传输", "cancel file", "取消传输", "cancel online file",
                "停止传输", "中断传输",
                "取消那个文件传输", "传输别传了", "停止传文件", "中断那个传输", "取消发送文件"
                "传输停一下", "别传那个文件了", "取消正在传的", "停止文件发送", "取消传输任务"
                "停掉传输", "那个文件不传了", "取消上传", "取消下载传输", "终止文件传输"
                "传输取消操作", "把传输停了", "取消那个传送", "停止传送文件",
                "把传输取消掉"
            ],
            "handler": self.cancel_online_file_tool
        }

        # ---------- 工作区 ----------
        registry["run_python_code"] = {
            "name": "run_python_code",
            "description": "在工作区执行Python代码。代码中可以使用workspace_path变量访问工作区目录。重要：文件会自动保存到工作区，不要硬编码路径，使用workspace_path变量。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "要执行的Python代码，必填"}
                },
                "required": ["code"]
            },
            "keywords": [
                "执行代码", "运行代码", "run code", "执行python", "运行python",
                "工作区", "workspace", "生成文件", "执行脚本", "python代码",
                "帮我写段代码跑一下", "用python算一下", "跑个脚本", "执行一段代码", "写代码生成文件"
                "用代码处理数据", "python帮我处理", "运行个小程序", "代码算个结果", "跑一下程序"
                "生成个excel", "画个图表出来", "处理下这份数据", "写个爬虫", "批量处理文件"
                "代码实现一下", "帮我算个数学题", "转换文件格式", "数据分析一下", "运行python脚本"
            ],
            "handler": self.run_python_code_tool
        }

        registry["list_workspace_files"] = {
            "name": "list_workspace_files",
            "description": "列出工作区中的所有文件。",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "keywords": [
                "工作区文件", "workspace files", "列出文件", "查看文件",
                "文件列表", "有哪些文件", "list files",
                "工作区有什么文件", "看看生成的文件", "都有哪些文件在工作区", "文件都生成好了吗", "看下工作区目录"
                "生成的图表有哪些", "工作区文件清单", "查一下工作区", "我生成的文件在哪", "文件列表看看"
                "工作区内容", "生成了什么东西", "看下文件目录", "工作区都有啥", "文件在哪"
                "列出工作区", "查看生成的资料", "工作区浏览", "文件盘点", "看下有什么产出"
            ],
            "handler": self.list_workspace_files_tool
        }

        registry["read_workspace_file"] = {
            "name": "read_workspace_file",
            "description": "读取工作区中的文件内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "文件名，必填"}
                },
                "required": ["filename"]
            },
            "keywords": [
                "读取文件", "read file", "查看文件内容", "打开文件",
                "读文件", "看文件",
                "打开那个文件看看", "文件内容是什么", "读一下那个文档", "看看文件里写了啥", "把文件内容给我"
                "查看文件正文", "文件里是什么", "读取那个文件", "看下文件内容", "文件展示一下"
                "读文件内容", "那个txt写了什么", "查看文档内容", "文件内容展示", "看下那个文本"
                "读取文件信息", "文件打开", "文档读一下", "看看文件数据", "文件正文查看"
            ],
            "handler": self.read_workspace_file_tool
        }

        registry["read_image"] = {
            "name": "read_image",
            "description": "查看图片内容（以图像形式返回给模型，不返回base64文本）。支持工作区文件名、绝对路径、或截图路径（screenshot_cache中的文件）。用于查看Python代码生成的图表、截图等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "图片文件名、绝对路径或截图路径，必填"}
                },
                "required": ["filename"]
            },
            "keywords": [
                "查看图片", "读取图片", "看图片", "read image", "view image", "图片内容",
                "看看图", "打开图片", "查看图表", "看图表", "看看生成的图", "看截图",
                "view chart", "show image", "open image", "check image", "inspect image",
                "看看生成的图表", "那张图什么样", "打开看看那张图", "图生成对了吗", "看看截图"
                "把图调出来看看", "查看那张图片", "图表看看效果", "看一下图片内容", "图长什么样"
                "看看画出来的图", "截图看一下", "验证一下图片", "看看效果图", "图片查看"
                "看看那张照片", "图能看看吗", "检查生成的图", "预览那张图", "看下图片效果"
            ],
            "handler": self.read_image_tool
        }

        registry["send_file"] = {
            "name": "send_file",
            "description": "发送文件到QQ群或私聊。支持工作区文件名、绝对路径、或截图路径（screenshot_cache中的文件）。图片以图片消息形式发送，其他以文件形式发送。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "文件名、绝对路径或截图路径（screenshot_cache中的文件），必填"},
                    "target_id": {"type": "string", "description": "目标群号或QQ号，必填"},
                    "chat_type": {"type": "string", "description": "聊天类型：group(群聊)/private(私聊)/auto(自动识别)，默认auto"},
                    "as_image": {"type": "boolean", "description": "是否以图片形式发送（仅支持图片文件），默认false"}
                },
                "required": ["filename", "target_id"]
            },
            "keywords": [
                "发送文件", "send file", "发文件", "传文件", "发送图片", "send image",
                "把文件发", "把图发", "文件发给", "图片发给", "发送到群", "发送到私聊",
                "deliver file", "share file", "transfer file", "推送文件", "投递文件",
                "发个工作区文件", "把生成的图发出去", "发过去", "file delivery",
                "把生成的文件发给我", "把图表发到群里", "发给我看看", "把文件发给某人", "把图片发出去"
                "文件发到群里", "把那个文件传给我", "图片发群里", "结果文件发我", "把文档发给好友"
                "发到私聊", "把成品发我", "文件外发", "把报告发群里", "图发给我"
                "把生成的图发群里", "文件发送给好友", "把作业发过来", "发送成果文件", "把那个图发出去"
            ],
            "handler": self.send_file_tool
        }

        registry["delete_workspace_file"] = {
            "name": "delete_workspace_file",
            "description": "删除工作区中的文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {"type": "string", "description": "文件名，必填"}
                },
                "required": ["filename"]
            },
            "keywords": [
                "删除文件", "delete file", "移除文件", "删文件",
                "清除文件", "remove file",
                "把那个文件删掉", "生成的文件不要了", "清理工作区文件", "删除生成的图", "那个文件清掉"
                "工作区清理", "把多余文件删了", "文件删除", "删掉临时文件", "清空生成的文件"
                "那个文档删了", "把废弃文件清了", "删除工作区内容", "清掉那个产物", "文件不要了删掉"
                "删除那个图片", "清理垃圾文件", "删除生成的文档", "把旧文件清了", "工作区文件移除"
            ],
            "handler": self.delete_workspace_file_tool
        }

        registry["fetch_url"] = {
            "name": "fetch_url",
            "description": "获取网页内容。可以打开链接并返回网页文本内容，用于阅读文章、获取信息等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "网页URL，必填"},
                    "max_chars": {"type": "integer", "description": "最大返回字数，默认500"}
                },
                "required": ["url"]
            },
            "keywords": [
                "获取网页", "打开链接", "读取网页", "抓取网页",
                "fetch url", "read webpage", "get content",
                "帮我打开这个链接", "这个网页讲了什么", "看看这个网址内容", "读一下这篇文章", "把这个链接内容给我"
                "网页内容抓取", "打开这个网址看看", "这个链接说了什么", "帮我读网页", "访问这个链接看看"
                "文章内容提取", "链接内容总结", "网页正文给我", "看下这个页面", "读取链接内容"
                "帮我抓取这个网页", "这个网址是什么内容", "网页信息获取", "链接打开看看", "读取网页正文"
            ],
            "handler": self.fetch_url_tool
        }

        registry["browser_search"] = {
            "name": "browser_search",
            "description": "搜索关键词。使用浏览器打开搜索引擎搜索指定关键词。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "搜索关键词，必填"},
                    "engine": {"type": "string", "description": "搜索引擎，可选值：百度、必应、谷歌，默认百度"}
                },
                "required": ["keyword"]
            },
            "keywords": ["搜索", "百度搜索", "必应搜索", "谷歌搜索", "search",
                "帮我搜一下", "上网查查", "百度一下", "搜索这个关键词", "查查资料"
                "帮我百度", "网上搜索", "用谷歌搜", "必应搜一下", "查一下这个东西"
                "搜索结果看看", "上网找找", "查个资料", "帮我查查这个", "搜索引擎搜下"
                "搜搜看", "帮我搜信息", "查找相关资料", "网上查一下", "搜索一下资讯"],
            "handler": self.browser_search_tool
        }

        registry["browser_visit"] = {
            "name": "browser_visit",
            "description": "访问指定链接。打开浏览器访问URL。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要访问的URL，必填"}
                },
                "required": ["url"]
            },
            "keywords": ["访问链接", "打开网址", "visit url", "open url",
                "打开这个网站", "访问这个网址", "去这个页面看看", "打开某网站", "进入这个链接"
                "浏览这个网址", "打开某网页", "去逛逛这个站", "访问某页", "帮我开个网站"
                "打开指定网址", "进这个站点", "网页打开", "去这个地址", "浏览某页面"
                "打开链接看看", "进入网站", "访问页面", "开下这个网址", "打开那个站点"],
            "handler": self.browser_visit_tool
        }

        registry["browser_click"] = {
            "name": "browser_click",
            "description": "点击页面坐标。坐标与你最近看到的截图像素一一对应（左上角为原点）。请先看截图确定目标位置，再输出 x,y 坐标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "Y坐标（截图像素），必填"}
                },
                "required": ["x", "y"]
            },
            "keywords": ["点击坐标", "click coord", "点击位置", "点击", "click", "点击按钮", "点击元素", "点一下",
                "帮我点一下", "点那个按钮", "点击搜索按钮", "把那个链接点开", "点提交"
                "点一下那个位置", "帮我点确认", "点开它", "点击那个选项", "按下那个按钮"
                "点击登录", "点那个地方", "点确认按钮", "帮我按一下", "点击菜单"
                "点开那个", "按钮点一下", "点击下一步", "点同意", "点击它"],
            "handler": self.browser_click_tool
        }

        registry["browser_double_click"] = {
            "name": "browser_double_click",
            "description": "在页面坐标处双击（用于选中文本、打开文件夹等场景）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "Y坐标（截图像素），必填"}
                },
                "required": ["x", "y"]
            },
            "keywords": ["双击", "double click", "连点两下",
                "双击打开", "双击那个位置", "连击两下", "双击选中文本", "双击那个词"
                "双击操作", "双击此处", "双击那个图标", "双击打开文件", "快速点两下"
                "双击它", "双击那里", "double点", "双击选中", "双击进入"
                "双击文件夹", "双击屏幕", "两连击", "双击那个字", "双击位置"],
            "handler": self.browser_double_click_tool
        }

        registry["browser_right_click"] = {
            "name": "browser_right_click",
            "description": "在页面坐标处右键单击（打开浏览器上下文菜单）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "Y坐标（截图像素），必填"}
                },
                "required": ["x", "y"]
            },
            "keywords": ["右键", "right click", "右击", "上下文菜单",
                "右键点一下", "右击那个位置", "弹出右键菜单", "右键打开菜单", "右键点它"
                "右键操作", "右击一下", "右键点那里", "调出右键菜单", "鼠标右键"
                "右键点击", "右键那个", "右击菜单", "右键菜单弹出", "右键此处"
                "右键点击位置", "右击它", "右键唤起菜单", "右键一下", "右键选中"],
            "handler": self.browser_right_click_tool
        }

        registry["browser_long_press"] = {
            "name": "browser_long_press",
            "description": "在页面坐标处长按（按住不放一段时间后松开，用于唤起悬浮菜单/拖动条等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "Y坐标（截图像素），必填"},
                    "duration_ms": {"type": "integer", "description": "按住时长（毫秒），默认1000，范围100-10000"}
                },
                "required": ["x", "y"]
            },
            "keywords": ["长按", "long press", "按住不放", "长击",
                "按住不放一会儿", "长按那个位置", "长按出菜单", "按住它", "长按操作"
                "长按那个按钮", "长按两秒", "按住别松开", "长按弹出", "长按那里"
                "长按选中", "按住几秒", "长按此位置", "长按一下", "长按那个词"
                "长按唤起", "按住不放操作", "长按屏幕", "长按元素", "长按三秒"],
            "handler": self.browser_long_press_tool
        }

        registry["browser_drag"] = {
            "name": "browser_drag",
            "description": "从起点坐标拖拽到终点坐标（按住不放移动，用于拖动滑块、移动元素、拖拽排序等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_x": {"type": "integer", "description": "起点X坐标（截图像素），必填"},
                    "start_y": {"type": "integer", "description": "起点Y坐标（截图像素），必填"},
                    "end_x": {"type": "integer", "description": "终点X坐标（截图像素），必填"},
                    "end_y": {"type": "integer", "description": "终点Y坐标（截图像素），必填"},
                    "duration_ms": {"type": "integer", "description": "拖动持续时间（毫秒），默认600"}
                },
                "required": ["start_x", "start_y", "end_x", "end_y"]
            },
            "keywords": ["拖拽", "拖动", "drag", "滑动", "swipe", "拉动", "拖滑块",
                "拖动滑块验证", "把滑块拖过去", "拖拽那个元素", "滑动到下面", "拖动进度条"
                "把方块拖到位", "拖动排序", "拖拽操作", "把那个拖下来", "滑块拼图拖动"
                "拖动滚动条", "把元素拖到位置", "拖一下", "拖动验证", "拖拽移动"
                "把图片拖过去", "滑动验证码", "拖动到目标", "拖拽文件", "滑动屏幕"],
            "handler": self.browser_drag_tool
        }

        registry["browser_input_at"] = {
            "name": "browser_input_at",
            "description": "点击指定坐标处的输入框并输入文字。请先看截图确定输入框位置，再输出坐标和文字。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "输入框X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "输入框Y坐标（截图像素），必填"},
                    "text": {"type": "string", "description": "要输入的文字，必填"},
                    "press_enter": {"type": "boolean", "description": "输入后是否按回车提交，默认false"}
                },
                "required": ["x", "y", "text"]
            },
            "keywords": ["输入文字", "input text", "填写输入框", "填写表单", "输入内容", "打字", "type text",
                "在那个框里输入", "点击输入框打字", "往搜索框输入", "在输入框填上", "在那个位置打字"
                "输入到指定位置", "在框里填内容", "表单填写并提交", "在那个格子输入", "点那个框输入文字"
                "输入并回车", "在输入框写字", "坐标处输入文字", "在搜索框里打字", "填入内容提交"
                "在那个输入位打字", "输入框输入内容", "在那里输入", "指定位置输入", "输入文字后回车"],
            "handler": self.browser_input_at_tool
        }

        registry["browser_hover"] = {
            "name": "browser_hover",
            "description": "把鼠标悬停在指定坐标（触发下拉菜单、悬浮提示等）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X坐标（截图像素），必填"},
                    "y": {"type": "integer", "description": "Y坐标（截图像素），必填"}
                },
                "required": ["x", "y"]
            },
            "keywords": ["悬停", "hover", "悬浮", "鼠标移上去",
                "鼠标放上去看看", "悬停看下拉", "把鼠标移到那", "悬浮显示菜单", "移过去看看提示"
                "hover那个位置", "鼠标指着它", "悬停触发", "鼠标移到按钮上", "悬浮在那"
                "悬停查看详情", "鼠标停留", "移上去看菜单", "悬停展开", "指着那个元素"
                "悬浮提示看看", "悬停菜单", "移到那个位置停一下", "hover查看", "鼠标悬浮"],
            "handler": self.browser_hover_tool
        }

        registry["browser_input"] = {
            "name": "browser_input",
            "description": "在当前页面的输入框中输入文字。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要输入的文字，必填"},
                    "enter": {"type": "boolean", "description": "输入后是否按回车，默认true"}
                },
                "required": ["text"]
            },
            "keywords": ["输入文字", "input text", "填写输入框",
                "在输入框打字", "帮我填一下内容", "输入这段文字", "把内容填进去", "在框里写"
                "打字输入内容", "填入文字", "输入后回车", "把文字敲进去", "填写内容"
                "输入关键词", "把这句话输进去", "输入文字搜索", "内容填入输入框", "帮我输入"
                "打上这几个字", "输入信息", "敲入文字", "填个内容", "文字输入"],
            "handler": self.browser_input_tool
        }

        registry["browser_scroll"] = {
            "name": "browser_scroll",
            "description": "滚动页面。",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "description": "方向：上/下/左/右，默认下"},
                    "distance": {"type": "integer", "description": "滚动距离，默认1300"}
                }
            },
            "keywords": ["滚动页面", "scroll", "上下滚动",
                "往下翻翻", "页面往下滚", "向上滚动看看", "滚到页面底部", "翻到下一屏"
                "往回翻", "页面下滑", "滚到最下面", "往上翻页", "滚动查看更多"
                "往下看内容", "滑到页面顶部", "页面滚动一下", "翻页看看", "向下翻"
                "继续往下滚", "滚回顶部", "往上滑", "多翻几页", "页面上下滚动"],
            "handler": self.browser_scroll_tool
        }

        registry["browser_wait"] = {
            "name": "browser_wait",
            "description": ("等待页面加载/跳转/倒计时。调用后会立即通知用户「AI正在等待网页(Ns)」，"
                            "等待结束后自动截取最新页面截图给你。"
                            "适用于：页面正在跳转、验证码倒计时、异步加载、点击后结果未出现等场景。"
                            "一次调用完成「通知用户+等待+重看页面」，无需反复截图轮询浪费次数。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "description": "等待秒数（5-45），默认10"}
                }
            },
            "keywords": ["等待", "等待页面", "wait", "等待加载", "等一下", "倒计时", "页面跳转",
                "等页面加载完", "等几秒再看", "等它转完", "等一下再看结果", "页面还在转圈"
                "等倒计时结束", "等验证码倒计时", "等它跳转完", "稍等再截图", "等待几秒钟"
                "等加载", "等跳转完成", "过几秒再看", "等结果出来", "等动画放完"
                "等一下下", "等待响应", "等它出现", "稍等片刻再看", "等待页面就绪"],
            "handler": self.browser_wait_tool
        }

        registry["browser_zoom"] = {
            "name": "browser_zoom",
            "description": "缩放页面。",
            "parameters": {
                "type": "object",
                "properties": {
                    "scale": {"type": "number", "description": "缩放比例，默认1.5"}
                }
            },
            "keywords": ["缩放", "zoom", "放大缩小",
                "页面放大一点", "放大看清楚", "缩小页面", "把字调大", "缩放比例调整"
                "放大150%", "页面放大些", "缩小一点", "调大显示", "页面缩放"
                "放大页面内容", "把页面缩小看全貌", "字号放大", "缩放到两倍", "页面变大"
                "页面变小", "调整显示比例", "放大细看", "缩小整页", "zoom调整"],
            "handler": self.browser_zoom_tool
        }

        registry["browser_screenshot"] = {
            "name": "browser_screenshot",
            "description": "对当前页面截图。",
            "parameters": {
                "type": "object",
                "properties": {
                    "full_page": {"type": "boolean", "description": "是否截取整个页面，默认false"},
                    "zoom_factor": {"type": "number", "description": "截图缩放比例，可选"}
                }
            },
            "keywords": ["截图", "screenshot", "截取页面", "获取验证码",
                "截个图给我", "把页面拍下来", "截屏看看", "截一下当前页面", "整页截图"
                "截个长图", "页面拍照", "帮我截屏", "截图保存", "把画面截下来"
                "截取整页内容", "当前画面截图", "截下来发我", "网页截图操作", "长截图"
                "拍个照看看", "截全页", "截屏操作", "把屏幕截下来", "页面截图保存"],
            "handler": self.browser_screenshot_tool
        }

        registry["browser_back"] = {
            "name": "browser_back",
            "description": "返回上一页。",
            "parameters": {
                "type": "object",
                "properties": {}
            },
            "keywords": ["返回", "go back", "上一页",
                "回到上一个页面", "退回上一页", "页面返回", "后退一步", "回退页面"
                "返回刚才的页面", "回去上一页", "倒回去", "往回退", "回到之前页面"
                "返回上一步", "退回去", "回退一下", "页面回退", "回到前面页面"
                "退回刚才", "向后退页", "退回浏览", "返回先前页面", "浏览器后退"],
            "handler": self.browser_back_tool
        }

        registry["browser_forward"] = {
            "name": "browser_forward",
            "description": "前进到下一页。",
            "parameters": {
                "type": "object",
                "properties": {}
            },
            "keywords": ["前进", "go forward", "下一页",
                "前进到下一页", "往前翻页", "页面前进", "回到刚才前进", "前进操作"
                "向前进页面", "到下一页去", "前进一下", "页面往前进", "回到前进的页面"
                "向前翻", "前进到那个页面", "forward前进", "页面前进操作", "往前走一页"
                "前进退回", "向前翻页", "前进浏览", "下一页前进", "浏览器前进"],
            "handler": self.browser_forward_tool
        }

        registry["browser_tabs"] = {
            "name": "browser_tabs",
            "description": "查看所有标签页或切换标签页。",
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "标签页序号（从1开始），不填则查看所有标签页"}
                }
            },
            "keywords": ["标签页", "tabs", "切换标签", "查看标签",
                "看看开了哪些网页", "有几个标签页", "切换到另一个页面", "切到第几个标签", "查看打开的页面"
                "标签页有哪些", "换个标签页", "切到那个页面", "开了几个网页", "页面切换"
                "看看开着的页", "切换网页", "标签页查看", "切到二号页", "多标签管理"
                "查看标签页列表", "切换到新页", "标签切换", "看看网页列表", "切其他页"],
            "handler": self.browser_tabs_tool
        }

        registry["browser_close_tab"] = {
            "name": "browser_close_tab",
            "description": "关闭指定标签页。",
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer", "description": "标签页序号（从1开始），必填"}
                },
                "required": ["index"]
            },
            "keywords": ["关闭标签", "close tab",
                "关掉那个标签页", "把这个页面关了", "关闭第几个标签", "那个网页不用了关掉", "关一个标签"
                "关掉多余的页面", "标签页关闭", "关掉这个网页", "把那个页面关掉", "关闭多余标签"
                "关tab", "那个页签关了", "关掉二号标签", "关闭指定页面", "把标签关了"
                "关掉这个页签", "页面关闭一个", "关掉不要的页面", "关闭某个标签", "tab关闭"],
            "handler": self.browser_close_tab_tool
        }

        registry["browser_close"] = {
            "name": "browser_close",
            "description": "关闭浏览器。",
            "parameters": {
                "type": "object",
                "properties": {}
            },
            "keywords": ["关闭浏览器", "close browser",
                "把浏览器关了", "浏览器不用了", "关闭整个浏览器", "退出浏览器", "浏览器关掉"
                "把浏览器退出", "不用浏览器了关掉", "关闭浏览器进程", "浏览器退出", "关掉浏览器程序"
                "浏览器收工", "关浏览器操作", "结束浏览器", "浏览器关闭一下", "全部关掉浏览器"
                "浏览器下线", "关掉网页浏览器", "浏览器停止", "关了浏览器吧", "退出网页浏览"],
            "handler": self.browser_close_tool
        }

        registry["browser_chat"] = {
            "name": "browser_chat",
            "description": "向当前页面的输入框发送对话内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要发送的内容，必填"}
                },
                "required": ["text"]
            },
            "keywords": ["对话", "发送消息", "chat",
                "在那个网页输入框里发", "把这句话发到网页上", "往页面输入框发内容", "网页里发送这句话", "在页面里说话"
                "向网页对话框发送", "在那个聊天框发送", "页面输入发送", "把内容发到那个网站", "网页发送内容"
                "在那个框发送消息", "往对话框输入发送", "在网页上回复", "页面发个消息", "网页对话框发送"
                "把文字发到页面", "在那个网站发消息", "页面聊天发送", "网页输入框发送", "向页面发送文字"],
            "handler": self.browser_chat_tool
        }

        registry["browser_favorite_list"] = {
            "name": "browser_favorite_list",
            "description": "查看收藏夹列表。",
            "parameters": {
                "type": "object",
                "properties": {}
            },
            "keywords": ["收藏夹", "查看收藏", "favorites",
                "看看收藏的网站", "收藏夹里有什么", "我的收藏列表", "都收藏了哪些", "收藏的网址看看"
                "收藏夹内容", "看看书签", "收藏列表展示", "有哪些收藏", "收藏夹打开"
                "书签列表", "我的收藏夹", "收藏了什么网站", "收藏夹查看", "收藏记录"
                "看看收藏清单", "收藏站点列表", "书签查看", "收藏夹一览", "收藏的页面"],
            "handler": self.browser_favorite_list_tool
        }

        registry["browser_favorite_add"] = {
            "name": "browser_favorite_add",
            "description": "添加收藏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "收藏名称，必填"},
                    "url": {"type": "string", "description": "收藏URL，必填"}
                },
                "required": ["name", "url"]
            },
            "keywords": ["添加收藏", "收藏链接", "add favorite",
                "把这个网站收藏", "收藏这个链接", "加到收藏夹", "把网址存收藏", "收藏一下这个页面"
                "保存到收藏夹", "这个网站不错收藏下", "添加书签", "把链接收进收藏", "收藏该网址"
                "加个书签", "把这个收藏起来", "网址收藏", "页面收藏一下", "收藏此链接"
                "加入收藏夹", "存个书签", "收藏当前网站", "把这条链接收藏", "添加到收藏"],
            "handler": self.browser_favorite_add_tool
        }

        registry["browser_favorite_delete"] = {
            "name": "browser_favorite_delete",
            "description": "删除收藏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "收藏名称，必填"}
                },
                "required": ["name"]
            },
            "keywords": ["删除收藏", "取消收藏", "delete favorite",
                "把那个收藏删了", "取消收藏这个", "收藏夹里去掉", "删除那条收藏", "不要这个收藏了"
                "把书签删掉", "移除收藏", "那个收藏不要了", "删除收藏夹里的", "取消那条书签"
                "清掉那个收藏", "收藏移除", "把这条收藏清理", "删掉书签", "那个网站取消收藏"
                "移除那条收藏", "收藏夹清理", "删除不要的收藏", "取消书签", "收藏删除"],
            "handler": self.browser_favorite_delete_tool
        }

        registry["browser_install"] = {
            "name": "browser_install",
            "description": "安装浏览器依赖。",
            "parameters": {
                "type": "object",
                "properties": {
                    "browser_type": {"type": "string", "description": "浏览器类型：chromium/firefox/webkit，默认chromium"}
                }
            },
            "keywords": ["安装浏览器", "install browser",
                "浏览器没装怎么办", "安装浏览器内核", "装个chromium", "浏览器环境安装", "安装浏览器驱动"
                "下载浏览器组件", "初始化浏览器", "装firefox", "浏览器配置安装", "安装webkit"
                "浏览器缺失安装", "浏览器组件下载", "安装无头浏览器", "浏览器依赖安装", "装浏览器内核"
                "chromium安装", "浏览器安装服务", "自动装浏览器", "浏览器初始化安装", "安装playwright浏览器"],
            "handler": self.browser_install_tool
        }

        registry["open_page"] = {
            "name": "open_page",
            "description": "打开网页（简化版，使用内置浏览器）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要打开的网页URL，必填"}
                },
                "required": ["url"]
            },
            "keywords": ["打开网页", "open page", "浏览器打开",
                "简单打开个网页", "快速打开链接", "开个页面看看", "浏览器开下这个", "轻量打开网页"
                "直接开这个网址", "打开网页看看", "帮我开个网页", "打开这个站点", "开个链接"
                "快速浏览网页", "打开个网站", "网页打开一下", "开这个页面", "打开URL"
                "访问网页看看", "打开网址内容", "开启网页", "浏览这个链接", "网页快速访问"],
            "handler": self.open_page_tool
        }

        registry["screenshot_page"] = {
            "name": "screenshot_page",
            "description": "对当前网页截图（简化版）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "save_path": {"type": "string", "description": "保存路径（可选，默认保存到工作区）"}
                }
            },
            "keywords": ["截图", "screenshot", "截取网页", "获取验证码",
                "把网页截个图", "网页拍照给我", "截一下这个网页", "网页画面截取", "网站截图保存"
                "把当前网页拍下", "网页快照", "截取网页画面", "网页图截一下", "给网页拍照"
                "页面快照", "网页截屏保存", "网页画面捕捉", "截取当前网页", "保存网页截图"
                "网页图片截取", "网站页面截图", "网页相片", "网页显示截图", "截网页给我"],
            "handler": self.screenshot_page_tool
        }

        registry["close_page"] = {
            "name": "close_page",
            "description": "关闭浏览器（简化版）。",
            "parameters": {
                "type": "object",
                "properties": {}
            },
            "keywords": ["关闭浏览器", "close page", "关闭网页",
                "把网页关了", "关闭这个页面", "网页不用了", "退出网页", "关掉当前页面"
                "把那个网页关掉", "网页关闭", "关页面", "页面关掉", "关闭打开的网页"
                "退出当前网页", "把页面关了", "网页结束", "关掉网页吧", "网页退出"
                "关闭简易浏览器", "关掉打开的页面", "网页收尾", "关闭当前页", "把开的页面关了"],
            "handler": self.close_page_tool
        }

        # ---------- 好友管理 ----------
        registry["delete_friend"] = {
            "name": "delete_friend",
            "description": "删除好友。支持加入黑名单和双向删除。",
            "parameters": {
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "要删除的好友QQ号，必填"},
                    "temp_block": {"type": "boolean", "description": "是否加入黑名单，默认False"},
                    "temp_both_del": {"type": "boolean", "description": "是否双向删除，默认False"}
                },
                "required": ["user_id"]
            },
            "keywords": [
                "删除好友", "删好友", "delete friend", "移除好友", "拉黑",
                "解除好友关系", "断交", "删除联系人", "remove friend",
                "把他删了", "跟这个人绝交", "把这个好友删掉", "拉黑并删除", "好友不要了"
                "删除那个好友", "把他从好友删了", "跟他断绝关系", "双向删除好友", "删掉这个联系人"
                "那个号删好友", "好友移除", "把他加黑名单", "删除并拉黑", "好友关系解除"
                "删掉他", "这个好友踢出列表", "好友清理", "跟某人解除好友", "删除好友关系"
            ],
            "handler": self.delete_friend_tool
        }

        # ---------- 浏览器接管（v5.4.0）----------
        # 注意：本工具在 run_wyc_tool 的「免搜索白名单」内，
        # AI 可直接执行，无需先搜索（应急场景，来不及搜索）。
        registry["request_browser_takeover"] = {
            "name": "request_browser_takeover",
            "description": (
                "【应急】请求真人用户接管浏览器操作。"
                "仅在确认无法自动完成时使用，例如遇到验证码、滑块、拼图、"
                "短信验证码、人脸核身等需要真人的环节；"
                "普通操作失败（元素没点到、页面没加载完）请先重试或换思路，"
                "不要动不动就交给用户。"
                "调用后 AI 会暂停并等待，用户在 AstrBot 控制台的插件 WebUI 上操作，"
                "结束后会把最新截图返回给你继续处理。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "请求接管的原因，会展示给用户，例如：遇到滑块验证码，需要真人手动通过"
                    }
                },
                "required": ["reason"]
            },
            "keywords": [
                "接管", "用户接管", "人工接管", "请求接管", "转交用户", "交给用户",
                "验证码", "人机验证", "人机校验", "滑块", "拼图", "点选验证", "图形验证",
                "短信验证", "手机验证", "人脸识别", "实名认证", "无法自动完成", "自动不了",
                "卡住了", "卡住", "搞不定", "需要真人", "真人操作", "手动操作", "帮我操作",
                "takeover", "captcha", "human verification", "manual operation",
                "这个验证码我帮你过", "我来手动操作", "换成人工处理", "让我来点", "接管一下浏览器"
                "我来帮你滑", "人工通过验证", "我上手操作", "把控制权给我", "我来处理这一步"
                "帮我接管页面", "人工介入", "我手动通过", "把浏览器交给我", "我来完成验证"
                "人工接管页面", "让我操作浏览器", "转给我操作", "我接管这一步", "由我来操作"
            ],
            "handler": self.request_browser_takeover_tool
        }

        return registry

    # 免搜索白名单 —— 这些工具绕开三步协议，AI 可直接用 run_wyc_tool 执行
    # 仅限应急场景（来不及搜索），务必保持极短
    DIRECT_CALL_TOOLS = {"request_browser_takeover"}

    # ==================== LLM 工具 ====================
    @filter.llm_tool(name="search_wyc_tools")
    async def search_wyc_tools(self, event: AstrMessageEvent, query: str) -> dict:
        """【必须优先使用】根据关键词搜索匹配的工具。支持同时搜索多个关键词（用空格或逗号分隔，如"记忆 添加"、"邮箱,发送"、"群 禁言"），关键词间为"或"关系，同时命中多个关键词的工具会排在最前。请使用简短词语（如"邮箱"、"禁言"、"发说说"），不要使用完整问句。
        
        Args:
            query(string): 搜索关键词，支持多个（用空格或逗号分隔，如"记忆 添加"、"群 禁言"），必填
        """
        if not query or not query.strip():
            return {"status": "error", "message": "请提供搜索关键词（简短词语，如邮箱、禁言）"}
        available_tools = self._get_available_tools(event)
        # 多关键词切分：空格 / 中英文逗号 / 顿号 / 中英文分号 / 斜杠 / 竖线（保留首个出现顺序，大小写不敏感去重）
        terms = []
        seen_terms = set()
        for t in re.split(r"[\s,，、;；/|｜]+", query.strip()):
            key = t.lower()
            if t and key not in seen_terms:
                seen_terms.add(key)
                terms.append(t)
        if not terms:
            return {"status": "error", "message": "请提供搜索关键词（简短词语，如邮箱、禁言）"}
        # 计分匹配：每个关键词独立判定，命中越多分越高、排序越靠前
        # 权重：工具名精确 +8 > 关键词精确 +6 > 工具名包含 +4 > 关键词包含 +2 > 描述包含 +1
        scored = []  # (score, hit_count, name, meta, hit_terms)
        unmatched = set(t.lower() for t in terms)
        for name, meta in available_tools.items():
            name_lower = name.lower()
            desc_lower = meta["description"].lower()
            keywords_lower = [kw.lower() for kw in self._get_tool_keywords(name)]
            score = 0
            hit_terms = []
            for term in terms:
                term_lower = term.lower()
                hit = False
                if term_lower == name_lower:
                    score += 8
                    hit = True
                elif term_lower in name_lower:
                    score += 4
                    hit = True
                if term_lower in keywords_lower:
                    score += 6
                    hit = True
                elif any(term_lower in kw for kw in keywords_lower):
                    score += 2
                    hit = True
                if term_lower in desc_lower:
                    score += 1
                    hit = True
                if hit:
                    hit_terms.append(term)
                    unmatched.discard(term_lower)
            if score > 0:
                scored.append((score, len(hit_terms), name, meta, hit_terms))
        if not scored:
            return {"status": "success", "message": f"未找到与「{query}」相关的工具，可尝试其他关键词或使用 call_wyc_tools 查看全部可用工具。"}
        # 排序：命中关键词数多者优先，其次总分高者优先，最后按名称保证稳定
        scored.sort(key=lambda x: (-x[1], -x[0], x[2]))
        matched = [
            {"name": n, "description": m["description"], "parameters": m["parameters"]}
            for _, _, n, m, _ in scored
        ]
        result_lines = [f"🔍 找到 {len(matched)} 个相关工具（按关键词命中数排序）："]
        for _, _, n, m, hits in scored[:10]:
            result_lines.append(f"- {n}（命中: {'、'.join(hits)}）: {m['description'][:60]}...")
        tips = []
        if unmatched:
            tips.append("关键词「" + "」「".join(sorted(unmatched)) + "」未匹配到任何工具")
        if len(matched) > 10:
            tips.append(f"仅展示前 10 个，完整列表见 tools 字段（共 {len(matched)} 个）")
        msg = "\n".join(result_lines)
        if tips:
            msg += "\n💡 " + "；".join(tips)
        return {"status": "success", "message": msg, "tools": matched}

    @filter.llm_tool(name="call_wyc_tools")
    async def call_wyc_tools(self, event: AstrMessageEvent, **kwargs) -> dict:
        """返回当前可用的所有工具的简要列表（名称 + 描述）。此工具无需参数，仅当 search_wyc_tools 找不到合适工具时使用。"""
        available_tools = self._get_available_tools(event)
        tools_list = []
        for name, meta in available_tools.items():
            tools_list.append(f"- {name}: {meta['description']}")
        msg = "📦 可用工具列表：\n" + "\n".join(tools_list)
        return {"status": "success", "message": msg, "tool_names": list(available_tools.keys())}

    @filter.llm_tool(name="run_wyc_tool")
    async def run_wyc_tool(self, event: AstrMessageEvent, tool_name: str, tool_args: str, **kwargs) -> dict:
        """执行指定的工具。需要先通过 search_wyc_tools 或 call_wyc_tools 获取工具名称和参数格式。
        
        Args:
            tool_name(string): 要执行的工具名称，必填
            tool_args(string): 工具参数的 JSON 字符串，必填。例如：'{"content": "你好"}'
        """
        available_tools = self._get_available_tools(event)
        if not tool_name or tool_name not in available_tools:
            # 免搜索白名单：应急工具允许直接执行，不必先搜索（节省一轮往返）
            if tool_name in self.DIRECT_CALL_TOOLS and tool_name in self._tool_registry:
                available_tools = dict(available_tools)
                available_tools[tool_name] = self._tool_registry[tool_name]
            else:
                # 区分"不存在/已禁用"与"权限不足"，给出正确提示
                if tool_name and tool_name in self._tool_registry:
                    perm = self._get_tool_permission(tool_name)
                    if perm == "disabled":
                        return {"status": "error", "message": f"工具 {tool_name} 已被管理员禁用。"}
                    if perm in ("admin", "groupadmin") and not await self._check_tool_permission_async(event, perm):
                        return {"status": "error", "message": f"⛔ 工具 {tool_name} 需要「{PERMISSION_LABELS.get(perm, perm)}」权限，当前用户无权限。"}
                return {"status": "error", "message": f"无效的工具名称或工具未启用: {tool_name}。请先使用 search_wyc_tools 或 call_wyc_tools 获取可用工具。"}
        # 二次权限校验（防御 _get_available_tools 的判定偏差）
        perm = self._get_tool_permission(tool_name)
        if perm == "disabled":
            return {"status": "error", "message": f"工具 {tool_name} 已被管理员禁用。"}
        if perm in ("admin", "groupadmin") and not await self._check_tool_permission_async(event, perm):
            logger.warning(
                f"[QZoneTools] 拒绝越权调用: tool={tool_name} perm={perm} "
                f"sender={event.get_sender_id()} group={event.get_group_id()}"
            )
            return {"status": "error", "message": f"⛔ 工具 {tool_name} 需要「{PERMISSION_LABELS.get(perm, perm)}」权限，当前用户无权限。"}
        # 视觉模型门禁：浏览器类工具仅多模态模型可用
        if tool_name in VISION_REQUIRED_TOOLS:
            vision_err = await self._require_vision_model(event)
            if vision_err:
                return {"status": "error", "message": vision_err}
        # 接管冻结：用户操作浏览器期间，AI 的浏览器工具一律拒绝
        # （仅冻结浏览器类工具，发消息/记忆等其他工具不受影响）
        if tool_name in self._BROWSER_TOOL_NAMES and self.takeover_manager.is_active():
            if tool_name != "request_browser_takeover":
                return {
                    "status": "error",
                    "message": "⏸️ 浏览器当前正由用户接管操作中，AI 暂时无法操作浏览器。"
                              "请等待用户完成操作（工具会自动把最新截图返回给你）。",
                }
        try:
            if isinstance(tool_args, dict):
                args_dict = tool_args
            elif isinstance(tool_args, str):
                args_dict = json.loads(tool_args) if tool_args else {}
            else:
                return {"status": "error", "message": "参数格式错误，必须是 JSON 字符串或字典。"}
        except json.JSONDecodeError:
            return {"status": "error", "message": "参数格式错误，必须是有效的 JSON 字符串。"}
        # 修复：JSON 标量（如 "5"/"true"/"null"）解析成功但不是 dict，
        # 会让后续必填参数校验抛 TypeError（且在 try 之外），先做类型校验
        if not isinstance(args_dict, dict):
            return {"status": "error", "message": "参数格式错误，必须是 JSON 对象（字典），例如 '{\"content\": \"你好\"}'。"}
        handler = available_tools[tool_name]["handler"]
        # 校验必填参数
        tool_params = available_tools[tool_name].get("parameters", {})
        required = tool_params.get("required", [])
        missing = [p for p in required if p not in args_dict]
        if missing:
            param_desc = []
            props = tool_params.get("properties", {})
            for p in missing:
                desc = props.get(p, {}).get("description", p)
                param_desc.append(f"{p}({desc})")
            return {"status": "error", "message": f"缺少必填参数: {', '.join(param_desc)}。请参考工具定义传入正确参数。"}
        try:
            # 防御：若某个 handler 误写成 async generator，直接 await 会抛
            # TypeError: object async_generator can't be used in 'await' expression。
            # 这里主动探测并给出可诊断的错误，而不是抛到底层。
            if available_tools[tool_name].get("is_custom"):
                # 自定义 Python 函数工具：子进程隔离执行（-I + rlimit + 超时 kill）
                result = await self._execute_custom_tool(event, tool_name, args_dict)
            elif available_tools[tool_name].get("is_command"):
                # 适配器命令工具：走专用执行路径（影子事件 + 消费生成器/协程）
                result = await self._execute_adapter_command(event, tool_name, args_dict)
            elif inspect.isasyncgenfunction(handler):
                logger.error(
                    f"[run_wyc_tool] 工具 {tool_name} 的 handler 是 async generator，"
                    "本插件只支持普通协程；请改为普通 async def + return。"
                )
                return {
                    "status": "error",
                    "message": f"工具 {tool_name} 实现方式不受支持（async generator），请联系插件作者。",
                }
            else:
                result = await handler(event, **args_dict)
            # 隐私模式下对返回文本脱敏（隐藏群号/QQ号）
            result = self._privacy_filter_result(result)
            # 自定义返回文案：追加在工具返回给 AI 的文本末尾（issue #15，仅追加不覆盖真实结果）
            result = self._apply_tool_note(tool_name, result)
            # 兜底护栏：阻止 base64 长串作为文本进入 LLM 上下文（极耗 token）
            result = self._guard_base64_leak(tool_name, result)
            # 浏览器操作增强显示：叠加操作图标 + 按需把截图推送给用户（纯代码实现）
            if isinstance(result, dict) and result.get("screenshot"):
                result = await self._apply_action_overlay(event, tool_name, args_dict, result)
            # 浏览器工具：无条件追加「接管提示」（不依赖失败检测，避免漏判）
            if isinstance(result, dict) and tool_name in self._BROWSER_TOOL_NAMES:
                if isinstance(result.get("message"), str):
                    result["message"] = self._with_takeover_hint(result["message"])
            # 如果结果包含截图路径，自动读取图片并返回 ImageContent
            # 这样 LLM 可以直接看到截图，无需再调 read_image
            if isinstance(result, dict) and "screenshot" in result:
                screenshot_path = result["screenshot"]
                if screenshot_path and os.path.isfile(screenshot_path):
                    try:
                        import base64 as _b64
                        with open(screenshot_path, "rb") as f:
                            img_data = f.read()
                        ext = os.path.splitext(screenshot_path)[1].lower()
                        mime_map = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                                    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}
                        mime_type = mime_map.get(ext, "image/png")
                        img_b64 = _b64.b64encode(img_data).decode("utf-8")
                        msg_text = result.get("message", "截图完成")
                        return mcp.types.CallToolResult(
                            content=[
                                mcp.types.TextContent(type="text", text=msg_text),
                                mcp.types.ImageContent(type="image", data=img_b64, mimeType=mime_type),
                            ]
                        )
                    except Exception as e:
                        logger.warning(f"[run_wyc_tool] 读取截图失败，回退到文本: {e}")
            return result
        except Exception as e:
            logger.error(f"[run_wyc_tool] 执行工具 {tool_name} 失败: {e}", exc_info=True)
            return {"status": "error", "message": f"工具执行出错: {_safe_error_msg(e)}"}

    # ==================== 浏览器接管（v5.5.0 非阻塞改造） ====================

    async def request_browser_takeover_tool(self, event: AstrMessageEvent, reason: str) -> Any:
        """
        请求真人用户接管浏览器（非阻塞）。

        为什么不再阻塞等待：
        - 框架对每次工具调用施加 asyncio.wait_for(tool_call_timeout) 硬超时
          （默认 120 秒，可通过全局设置调整），超时即强杀工具，接管时长被迫受限；
        - 即便不超时，长时间挂起也会占住这一轮 Agent，用户干等没有反馈。

        现在的做法：
        1. 工具**立即返回**，告诉 AI「已交给用户，你先待命，别再操作浏览器」；
        2. 用户在 WebUI 上操作，`TakeoverManager` 的双计时器负责收尾；
        3. 会话结束时由 `_wake_ai_after_takeover` 合成一个事件投回会话，
           把「用户已完成操作 + 最新截图」重新送给 AI，AI 自然接着干活。

        这样接管时长只受 WebUI 的上限配置约束，与框架工具超时彻底解耦。
        """
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器尚未启用，无法请求接管。"}

        # 已有活跃接管时直接拒绝，避免重复发起
        if self.takeover_manager.is_active():
            return {"status": "error", "message": "已有一个接管会话正在进行中。"}

        reason = (reason or "").strip() or "需要真人协助完成操作"
        cfg_max = self.takeover_manager.max_seconds

        # ---------- 1. 发系统消息通知用户 ----------
        notice = (
            "AI已将操作权限转移至WebUI，请前往Astrbot控制台打开"
            "\u201c更多LLM工具\u201d插件WEB UI进行接管操作，"
            f"本次操作将在{cfg_max}秒后超时"
        )
        try:
            await event.send(MessageChain().message(notice))
        except Exception as e:
            logger.warning(f"[Takeover] 通知用户失败: {e}")

        # ---------- 2. 建立接管会话 ----------
        try:
            try:
                viewport = await self.browser_supervisor.call("viewport_size")
            except Exception:
                viewport = (1280, 720)

            umo = event.unified_msg_origin

            async def _browser_call(method: str, **kwargs):
                if method == "release_touch":
                    # 接管收尾时只释放现存浏览器，避免为取消触点重启浏览器。
                    core = self.browser_supervisor.browser
                    return await core.release_touch() if core else None
                return await self.browser_supervisor.call(method, **kwargs)

            def _resolve_group_id() -> str:
                try:
                    return str(event.get_group_id() or "")
                except Exception:
                    return ""

            sess = await self.takeover_manager.open(
                umo=umo,
                reason=reason,
                browser_call=_browser_call,
                viewport=viewport,
                sender_id=event.get_sender_id(),
                sender_name=event.get_sender_name(),
                group_id=_resolve_group_id(),
                self_id=event.get_self_id(),
                on_finished=self._wake_ai_after_takeover,
            )
        except Exception as e:
            logger.error(f"[Takeover] 开启会话失败: {e}", exc_info=True)
            return {"status": "error", "message": f"开启接管失败: {_safe_error_msg(e)}"}

        logger.info(
            f"[Takeover] AI 请求接管 {sess.session_id}，原因: {reason}，"
            f"上限 {cfg_max}s（非阻塞模式，工具立即返回）"
        )

        return {
            "status": "success",
            "message": (
                f"👤 已把浏览器操作权交给用户（原因：{reason}）。\n\n"
                f"用户正在 AstrBot 控制台的插件 WebUI 上操作，最长 {cfg_max} 秒。\n"
                "**请你现在就结束本轮回复，不要再调用任何浏览器工具**——"
                "此刻浏览器由用户独占，你的浏览器操作会被拒绝。\n"
                "用户操作完成后，系统会自动把最新截图和结束原因推送给你，"
                "届时再根据截图继续操作即可。"
            ),
        }

    # ==================== 接管结束后的 AI 唤醒 ====================

    _TAKEOVER_WAKE_NOTE = (
        "[浏览器接管结束] 用户在 WebUI 上完成了操作，操作权已交还给你。"
        "下方是结束时的浏览器截图，请根据截图判断用户的完成情况并继续操作。"
    )

    async def _wake_ai_after_takeover(self, sess) -> None:
        """
        接管结束回调：合成一个事件投回会话，把 AI 唤醒并交回截图。

        实现依据（AstrBot 4.30+ 官方机制，2026-12-13 适配）：
        - 旧 `CronMessageEvent`（astrbot.core.cron.events）在 4.30 已移除；
        - 现用 `context.agent.run_turn(umo, input_message, send_to_user=True)`，
          框架内部构造 `AgentWakeupEvent`（is_wake=True），免 @ 过唤醒检查；
        - 沿用该会话的人格、历史、工具、skills，等于"用户又发了条消息"；
        - 截图以 `ImageInput(path=...)` 传入，框架转成 image_urls 送给模型。
        """
        ended_reason = sess.end_reason or REASON_ABORTED
        note = REASON_TEXT.get(ended_reason, "接管已结束。")

        # ---------- 1. 收尾截图（必须在停止投屏之后取，保证是最终画面）----------
        shot = None
        try:
            # 修复：先判空 supervisor.browser；浏览器已死时 call("screenshot")
            # 会自动重启整套浏览器只为一张截图，得不偿失，直接跳过
            if self.browser_supervisor and self.browser_supervisor.browser:
                shot = await self.browser_supervisor.call("screenshot")
                if shot:
                    shot = self._convert_image(shot)
        except Exception as e:
            logger.warning(f"[Takeover] 结束后截图失败: {e}")

        # ---------- 2. 按结束原因生成给 AI 的文案 ----------
        if ended_reason == REASON_USER_END:
            detail = "用户已手动点「结束操作」，本次操作是用户主动完成的。"
        elif ended_reason == REASON_MAX_TIMEOUT:
            detail = (
                f"本次接管因达到时长上限（{sess.max_seconds}秒）由系统自动结束，"
                "**并非用户手动结束**。请检查用户是否已完成操作，若未完成可再次请求接管。"
            )
        elif ended_reason == REASON_IDLE_TIMEOUT:
            detail = (
                f"用户在 {sess.idle_seconds} 秒内没有任何操作，系统已自动结束接管并交还权限。"
                "请检查用户是否已完成操作。"
            )
        else:
            detail = note

        body = (
            f"{self._TAKEOVER_WAKE_NOTE}\n\n"
            f"结束原因：{note}\n"
            f"用户共执行 {sess.action_count} 次操作，持续 {sess.elapsed:.0f} 秒。\n"
            f"{detail}"
        )
        if not shot:
            body += "\n\n（截图获取失败，可用 browser_screenshot 重新取图）"

        logger.info(
            f"[Takeover] 唤醒 AI：会话={sess.session_id} 原因={ended_reason} "
            f"操作数={sess.action_count} 截图={'有' if shot else '无'}"
        )

        # ---------- 3. 合成事件并投回会话 ----------
        await self._dispatch_wake_event(sess, body, shot)

    async def _dispatch_wake_event(self, sess, body: str, shot: str | None) -> None:
        """把接管结果投回会话唤醒 AI（AstrBot 4.30+ AgentWakeup 机制）。

        旧实现用 CronMessageEvent（astrbot.core.cron.events）合成事件，
        4.30 起该模块已移除。改用官方推荐的 context.agent.run_turn()：
        - 内部构造 AgentWakeupEvent（is_wake=True、_session_resolved=True），
          群聊免 @ 直接过唤醒检查，并沿用该会话的人格、历史与工具配置；
        - send_to_user=True 时 AI 的回复自动发回原会话；
        - 截图用 ImageInput 挂进输入，框架转成 image_urls 给多模态模型。
        """
        try:
            from astrbot.api.agents import ImageInput, PlainInput
        except Exception as e:
            logger.error(f"[Takeover] 唤醒所需模块不可用，回退为直发消息: {e}")
            await self._fallback_notify(sess, body, shot)
            return

        parts = [PlainInput(text=body)]
        if shot and os.path.isfile(shot):
            try:
                parts.append(ImageInput(path=shot))
            except Exception as e:
                logger.warning(f"[Takeover] 截图附加失败，仅回文案: {e}")

        try:
            agent = getattr(self.context, "agent", None)
            if agent is None:
                raise RuntimeError("context.agent 服务不可用")
            run = await agent.run_turn(
                umo=sess.umo,
                input_message=parts,
                send_to_user=True,
            )
            logger.info(f"[Takeover] 唤醒已通过 AgentWakeup 提交到 {sess.umo}")
            # 修复：run 句柄不再丢弃——保存强引用并等待 turn 结果，
            # 提交后才失败（如执行异常）也能感知并走兜底通知
            # （已核实 AstrBot 4.30 文档：run_turn 返回 AgentRun，支持 await run.result()）
            self._wake_run_task = asyncio.create_task(self._await_wake_run(sess, run, shot))
        except Exception as e:
            logger.error(f"[Takeover] 投递唤醒事件失败: {e}", exc_info=True)
            await self._fallback_notify(sess, body, shot)

    async def _await_wake_run(self, sess, run, shot) -> None:
        """等待 run_turn 提交的 turn 完成；执行失败时兜底通知用户。"""
        try:
            await run.result()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[Takeover] 唤醒 turn 执行失败: {e}", exc_info=True)
            try:
                await self._fallback_notify(sess, "", shot)
            except Exception as notify_err:
                logger.error(f"[Takeover] 唤醒失败后的兜底通知也失败: {notify_err}")

    async def _fallback_notify(self, sess, body: str, shot: str | None) -> None:
        """唤醒失败时的兜底：至少把结果和截图直接发给用户，不让信息丢失。"""
        try:
            # 修复：body 含内部指令/工具名（如"可用 browser_screenshot 重新取图"），
            # 不适合原样发进 QQ 群；兜底群发只保留用户可读短文案，
            # 完整 body 仅经 _dispatch_wake_event 的 run_turn 注入会话
            chain = MessageChain()
            if shot and os.path.isfile(shot):
                try:
                    import base64 as _b64
                    with open(shot, "rb") as f:
                        chain = chain.image(_b64.b64encode(f.read()).decode())
                except Exception:
                    chain = MessageChain()
            await self.context.send_message(sess.umo, chain.message("浏览器接管已结束"))
            logger.info("[Takeover] 已用兜底方式把接管结果发给用户")
        except Exception as e:
            logger.error(f"[Takeover] 兜底通知也失败: {e}", exc_info=True)

    def _init_action_overlay(self):
        """初始化操作图标叠加组件（图标随包分发，只读；产物写 data_dir）。"""
        try:
            # 图标位于插件安装目录（随包分发，只读），data_dir 仅存运行时产物
            pkg_resource_dir = Path(__file__).parent / "resource"
            if not pkg_resource_dir.exists():
                pkg_resource_dir = Path(self.data_dir) / "resource"
            self.action_overlay = ActionOverlay(self.data_dir, pkg_resource_dir, self.config)
            logger.info("[Browser] 操作图标叠加已初始化")
        except Exception as e:
            logger.warning(f"[Browser] 操作图标叠加初始化失败（功能不可用）: {e}")

    # ==================== 浏览器操作增强显示（v5.3.0） ====================

    # 每次浏览器操作后固定携带的提示（无条件，不依赖失败检测）
    # 目的：让 AI 在任何时刻都知道「接管」这根救命绳存在
    _TAKEOVER_HINT = (
        "\n\n💡 若遇到验证码 / 滑块 / 人机校验等无法自动完成的步骤，"
        "可用 request_browser_takeover 请求用户接管"
        "（工具名可直接用于 run_wyc_tool，无需搜索）"
    )

    # 动作速查（补全 browser_wait / browser_scroll —— 这两个最容易漏）
    _BROWSER_ACTION_HINT = (
        "📌 动作速查：点击 browser_click(x,y) · 输入 browser_input_at(x,y,text) · "
        "静候加载 browser_wait(seconds) · 翻页 browser_scroll(方向) · "
        "拖拽 browser_drag(...) · 长按 browser_long_press(x,y)"
    )

    def _with_takeover_hint(self, message: str) -> str:
        """给浏览器工具的返回消息追加接管提示与动作速查。"""
        try:
            if not isinstance(message, str) or not message:
                return message
            if "request_browser_takeover" in message:
                return message
            return message + self._TAKEOVER_HINT
        except Exception:
            return message

    # 会触发「操作展示」的浏览器工具（截图上叠加图标 + 强制推送）
    _BROWSER_TOOL_NAMES = {
        "open_page", "screenshot_page", "browser_search", "browser_visit",
        "browser_click", "browser_double_click", "browser_right_click",
        "browser_long_press", "browser_drag", "browser_input_at",
        "browser_input", "browser_hover", "browser_scroll", "browser_wait",
        "browser_zoom", "browser_screenshot", "browser_back", "browser_forward",
        "browser_tabs", "browser_chat",
        # 修复：补入关闭类工具（注册名见 registry browser_close_tab/browser_close/close_page），
        # 否则接管冻结期间 AI 仍可关闭浏览器/标签页
        "browser_close", "browser_close_tab", "close_page",
    }

    # 工具名 → (动作名, 取坐标的方式)
    #   mode：xy=单点 / xyxy=起止两点 / None=无坐标（仅推送不叠加）
    _ACTION_TOOL_MAP = {
        "browser_click": ("click", "xy"),
        "browser_double_click": ("double_click", "xy"),
        "browser_right_click": ("right_click", "xy"),
        "browser_hover": ("hover", "xy"),
        "browser_long_press": ("long_press", "xy"),
        "browser_input_at": ("input_at", "xy"),
        "browser_drag": ("drag", "xyxy"),
        "browser_scroll": ("scroll", None),
        "browser_input": ("input", None),
        "browser_search": ("click", None),
        "browser_visit": ("click", None),
        "open_page": ("click", None),
        "browser_back": ("click", None),
        "browser_forward": ("click", None),
    }

    def _extract_action_points(self, tool_name: str, args: dict) -> list:
        """从工具参数中提取操作点坐标（像素，左上原点）。"""
        spec = self._ACTION_TOOL_MAP.get(tool_name)
        if not spec:
            return []
        mode = spec[1]
        try:
            if mode == "xy":
                return [(int(args.get("x")), int(args.get("y")))]
            if mode == "xyxy":
                return [
                    (int(args.get("start_x")), int(args.get("start_y"))),
                    (int(args.get("end_x")), int(args.get("end_y"))),
                ]
        except (TypeError, ValueError):
            return []
        return []

    def _action_label(self, tool_name: str, args: dict) -> str:
        """生成给用户看的一句话操作说明。"""
        action = self._ACTION_TOOL_MAP.get(tool_name, ("", None))[0]
        base = {
            "click": "点击", "double_click": "双击", "right_click": "右键点击",
            "hover": "悬停", "long_press": "长按", "input_at": "输入",
            "input": "输入", "drag": "拖动", "scroll": "滚动",
        }.get(action, "操作")
        try:
            if action in ("input", "input_at"):
                txt = str(args.get("text", ""))[:20]
                return f"{base}「{txt}」" if txt else base
            if tool_name == "browser_scroll":
                d = args.get("direction", "下")
                return f"向{d}滚动"
            if tool_name == "browser_search":
                return f"搜索「{str(args.get('keyword', ''))[:20]}」"
            if tool_name in ("browser_visit", "open_page"):
                return f"打开 {str(args.get('url', ''))[:60]}"
        except Exception:
            pass
        return base

    async def _apply_action_overlay(self, event: AstrMessageEvent, tool_name: str,
                                    args: dict, result: dict) -> dict:
        """
        浏览器操作增强显示的统一处理（在 run_wyc_tool 处收口，覆盖所有工具）：

        1. 若开启「操作增强显示」→ 在截图上叠加操作图标，标出 AI 操作的位置；
        2. 若开启「始终显示AI操作」→ 不管 AI 是否愿意，强制把截图推送给当前会话。

        全程不依赖提示词，纯代码实现；任何异常都不影响工具正常返回。
        """
        shot = result.get("screenshot")
        if not shot or not os.path.isfile(shot):
            return result

        # 仅对浏览器类工具生效（其他工具如代码生成图片不应被强行推送）
        if tool_name not in self._BROWSER_TOOL_NAMES:
            return result

        action_tool = tool_name in self._ACTION_TOOL_MAP

        # ---- 1. 叠加操作图标 ----
        if self.browser_action_overlay_enabled and action_tool and self.action_overlay:
            try:
                points = self._extract_action_points(tool_name, args or {})
                if points:
                    viewport = None
                    try:
                        vs = self.config.get("viewport_size", {}) or {}
                        vw = int(vs.get("width", 0) or 0)
                        vh = int(vs.get("height", 0) or 0)
                        if vw > 0 and vh > 0:
                            viewport = (vw, vh)
                    except Exception:
                        viewport = None
                    annotated = self.action_overlay.annotate(
                        shot, self._ACTION_TOOL_MAP[tool_name][0], points,
                        viewport=viewport,
                    )
                    if annotated and annotated != shot and os.path.isfile(annotated):
                        result["screenshot"] = annotated
                        shot = annotated
            except Exception as e:
                logger.warning(f"[ActionOverlay] 标注截图失败（不影响主流程）: {e}")

        # ---- 2. 强制把截图推送给用户 ----
        if self.browser_always_show_action:
            try:
                label = self._action_label(tool_name, args or {})
                await self._push_browser_action(event, shot, label)
            except Exception as e:
                logger.warning(f"[ActionOverlay] 推送截图失败（不影响主流程）: {e}")

        return result

    async def _push_browser_action(self, event: AstrMessageEvent, image_path: str,
                                   label: str = "") -> bool:
        """把浏览器操作截图直接发送到当前会话（代码强制，不经由 LLM）。"""
        if not image_path or not os.path.isfile(image_path):
            return False
        client = await self._get_client(event)
        if not client:
            logger.warning("[ActionOverlay] 无法获取 client，跳过推送")
            return False

        try:
            import base64 as _b64
            with open(image_path, "rb") as f:
                img_b64 = _b64.b64encode(f.read()).decode("utf-8")
        except Exception as e:
            logger.warning(f"[ActionOverlay] 截图读取失败: {e}")
            return False

        # 组织消息：可选的说明文字 + 图片
        text = f"🖥️ AI 操作：{label}" if (self.browser_action_push_text and label) else ""
        message = ""
        if text:
            message += text + "\n"
        message += f"[CQ:image,file=base64://{img_b64}]"

        try:
            group_id = event.get_group_id()
            if group_id:
                await self._call(client, 'send_group_msg', group_id=int(group_id), message=message)
            else:
                await self._call(client, 'send_private_msg',
                                 user_id=int(event.get_sender_id()), message=message)
            logger.info(f"[ActionOverlay] 已推送操作截图: {label or image_path}")
            return True
        except Exception as e:
            logger.warning(f"[ActionOverlay] 发送失败: {e}")
            return False

    # ==================== WebUI API ====================
    def _register_page_routes(self):
        try:
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_status", self.handle_proactive_status, ["GET"], "主动消息状态")
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_save", self.handle_proactive_save, ["POST"], "保存主动消息设置")
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_enroll", self.handle_proactive_enroll, ["POST"], "手动添加主动陪伴好友")
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_friends", self.handle_proactive_friends, ["POST"], "选择主动陪伴好友")
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_migration_preview", self.handle_proactive_preview, ["GET"], "预览主动陪伴数据")
            self.context.register_web_api(f"/{PLUGIN_NAME}/proactive_migrate", self.handle_proactive_migrate, ["POST"], "备份并导入主动陪伴数据")
            self.proactive.register_routes(PLUGIN_NAME)
            self.context.register_web_api(f"/{PLUGIN_NAME}/get_config", self.handle_get_config, ["GET"], "获取配置")
            self.context.register_web_api(f"/{PLUGIN_NAME}/save_config", self.handle_save_config, ["POST"], "保存配置")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memories", self.handle_get_memories, ["GET"], "获取记忆")
            self.context.register_web_api(f"/{PLUGIN_NAME}/delete_memory", self.handle_delete_memory, ["POST"], "删除记忆")
            self.context.register_web_api(f"/{PLUGIN_NAME}/add_memory", self.handle_add_memory, ["POST"], "添加记忆")
            self.context.register_web_api(f"/{PLUGIN_NAME}/update_memory", self.handle_update_memory, ["POST"], "更新记忆")
            # 记忆增强管理（v5.3.0）
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_stats", self.handle_memory_stats, ["GET"], "记忆统计")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_users", self.handle_memory_users, ["GET"], "记忆用户列表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_tags", self.handle_memory_tags, ["GET"], "记忆标签列表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_batch", self.handle_memory_batch, ["POST"], "记忆批量操作")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_duplicates", self.handle_memory_duplicates, ["GET"], "记忆重复检测")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_dedupe", self.handle_memory_dedupe, ["POST"], "记忆一键去重")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_export", self.handle_memory_export, ["GET"], "导出记忆")
            self.context.register_web_api(f"/{PLUGIN_NAME}/memory_import", self.handle_memory_import, ["POST"], "导入记忆")
            # 浏览器接管（v5.4.0）
            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_status", self.handle_takeover_status, ["GET"], "接管状态")
            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_stream", self.handle_takeover_stream, ["GET"], "接管画面流(SSE)")
            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_stream_fast", self.handle_takeover_stream_fast, ["GET"], "接管画面流(局部更新)")
            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_action", self.handle_takeover_action, ["POST"], "接管操作注入")
            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_end", self.handle_takeover_end, ["POST"], "结束接管")

            self.context.register_web_api(f"/{PLUGIN_NAME}/takeover_probe", self.handle_takeover_probe, ["POST"], "接管画面带宽探测")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tabs", self.handle_tabs, ["GET"], "标签页列表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tab_action", self.handle_tab_action, ["POST"], "标签页操作")
            self.context.register_web_api(f"/{PLUGIN_NAME}/browser_memory", self.handle_browser_memory, ["GET"], "浏览器与服务器内存状态")
            self.context.register_web_api(f"/{PLUGIN_NAME}/install_deps", self.handle_install_deps, ["POST"], "安装浏览器系统依赖")
            self.context.register_web_api(f"/{PLUGIN_NAME}/scheduled_messages", self.handle_get_scheduled_messages, ["GET"], "获取定时消息")
            self.context.register_web_api(f"/{PLUGIN_NAME}/add_scheduled_message", self.handle_add_scheduled_message, ["POST"], "添加定时消息")
            self.context.register_web_api(f"/{PLUGIN_NAME}/cancel_scheduled_message", self.handle_cancel_scheduled_message, ["POST"], "取消定时消息")
            self.context.register_web_api(f"/{PLUGIN_NAME}/workspace_files", self.handle_workspace_files, ["GET"], "获取工作区文件列表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/workspace_file_content", self.handle_workspace_file_content, ["GET"], "获取工作区文件内容")
            self.context.register_web_api(f"/{PLUGIN_NAME}/workspace_delete_file", self.handle_workspace_delete_file, ["POST"], "删除工作区文件")
            self.context.register_web_api(f"/{PLUGIN_NAME}/workspace_upload_file", self.handle_workspace_upload_file, ["POST"], "上传文件到工作区")
            self.context.register_web_api(f"/{PLUGIN_NAME}/adapter_list", self.handle_adapter_list, ["GET"], "枚举可桥接命令工具")
            self.context.register_web_api(f"/{PLUGIN_NAME}/adapter_save", self.handle_adapter_save, ["POST"], "保存适配器勾选")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tool_keywords", self.handle_get_tool_keywords, ["GET"], "获取补充搜索词")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tool_keywords_save", self.handle_save_tool_keywords, ["POST"], "保存补充搜索词")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tool_notes", self.handle_get_tool_notes, ["GET"], "获取工具返回文案")
            self.context.register_web_api(f"/{PLUGIN_NAME}/tool_notes_save", self.handle_save_tool_notes, ["POST"], "保存工具返回文案")
            # 自定义 Python 函数工具（v5.9.0）
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tools_list", self.handle_custom_tools_list, ["GET"], "自定义工具列表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tool_get", self.handle_custom_tool_get, ["GET"], "自定义工具详情")
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tool_introspect", self.handle_custom_tool_introspect, ["POST"], "推导自定义工具参数表")
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tool_save", self.handle_custom_tool_save, ["POST"], "保存自定义工具")
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tool_delete", self.handle_custom_tool_delete, ["POST"], "删除自定义工具")
            self.context.register_web_api(f"/{PLUGIN_NAME}/custom_tool_test", self.handle_custom_tool_test, ["POST"], "试运行自定义工具")
            logger.info("[QZoneTools] WebUI API 已注册")
        except Exception as e:
            logger.error(f"[QZoneTools] 注册失败: {e}")

    async def handle_proactive_status(self):
        return jsonify(await self.proactive.status())

    async def handle_proactive_enroll(self):
        return jsonify(await self.proactive.enroll(await request.get_json(silent=True)))

    async def handle_proactive_friends(self):
        return jsonify(await self.proactive.friends(await request.get_json(silent=True)))

    async def handle_proactive_preview(self):
        return jsonify(await self.proactive.migrate(preview=True))

    async def handle_proactive_migrate(self):
        return jsonify(await self.proactive.migrate(await request.get_json(silent=True)))

    async def handle_proactive_save(self):
        data = await request.get_json(silent=True)
        update = data.get('config') if isinstance(data, dict) else None
        return jsonify(await self.proactive.save(update))

    @filter.custom_filter(AwakePrivate)
    async def proactive_private(self, event: AstrMessageEvent):
        async for result in self.proactive.private(event):
            yield result

    @filter.on_plugin_loaded()
    async def proactive_loaded(self, metadata):
        await self.proactive.plugin_loaded(metadata)

    async def handle_get_config(self):
        cfg = dict(self.config)
        safe = {}
        for k, v in cfg.items():
            if k in SENSITIVE_FIELDS:
                # 脱敏：仅回传掩码，不回传真实密钥
                safe[k] = MASK_PLACEHOLDER if v else ""
            else:
                safe[k] = v
        # tool_permissions 已迁移到独立文件存储，需单独回传（见 _load_tool_permissions）
        # 回传"生效档位"而非原始表：敏感工具未显式配置时实际生效为 admin，
        # 若回传空表前端会全部显示为「全局」，造成"设置没生效"的误判（issue #10）。
        effective_perms = {}
        for name in self._tool_registry:
            effective_perms[name] = self._get_tool_permission(name)
        effective_perms.update(self._tool_permissions)  # 显式配置优先展示
        safe["tool_permissions"] = effective_perms
        return jsonify({"success": True, "config": safe})

    async def handle_adapter_list(self):
        """枚举全部可桥接命令 + 当前勾选/注册状态（每次调用都实时枚举并重建注册表）。"""
        try:
            items = self._enumerate_adapter_commands()
            selected = self._load_adapter_selection()
            self._rebuild_adapter_tools()  # 幂等：让刚安装插件的命令立即可勾选/生效
            out = []
            for it in items:
                tn = it["tool_name"]
                out.append({
                    "tool_name": tn,
                    "command": it["command"],
                    "complete_names": it["complete_names"],
                    "plugin": it["plugin"],
                    "plugin_full": it["plugin_full"],
                    "desc": it["desc"],
                    "usage": it["usage"],
                    "params_mode": it["params_mode"],
                    "perm_default": it["perm_default"],
                    "perm_effective": self._get_tool_permission(tn),
                    "selected": tn in selected,
                    "registered": tn in self._tool_registry,
                })
            reg_count = sum(1 for n in self._tool_registry if n.startswith(ADAPTER_TOOL_PREFIX))
            return jsonify({"success": True, "items": out, "registered_count": reg_count})
        except Exception as e:
            logger.error(f"[WebUI] 枚举适配器命令失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_adapter_save(self):
        """保存勾选并重建注册表。仅接受真实枚举到的命令，防止伪造条目写入。"""
        try:
            data = await request.get_json()
            sel_list = data.get("selected", []) if isinstance(data, dict) else None
            if not isinstance(sel_list, list):
                return jsonify({"success": False, "error": "格式错误：selected 必须是数组"})
            enum_items = {it["tool_name"]: it for it in self._enumerate_adapter_commands()}
            selected = {}
            skipped = 0
            for tn in sel_list:
                if not isinstance(tn, str) or not tn.startswith(ADAPTER_TOOL_PREFIX):
                    skipped += 1
                    continue
                it = enum_items.get(tn)
                if it is None:
                    logger.warning(f"[WebUI] 忽略未知的适配器工具: {tn}")
                    skipped += 1
                    continue
                selected[tn] = {
                    "command": it["command"],
                    "plugin": it["plugin_full"],
                    "added_at": int(time.time()),
                }
            if not self._save_adapter_selection(selected):
                return jsonify({"success": False, "error": "写入 adapter_tools.json 失败，请查看日志"})
            registered = self._rebuild_adapter_tools()
            return jsonify({
                "success": True,
                "selected_count": len(selected),
                "registered_count": registered,
                "skipped": skipped,
            })
        except Exception as e:
            logger.error(f"[WebUI] 保存适配器勾选失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_get_tool_keywords(self):
        """返回全部工具的内置关键词 + 用户补充词，供「补充工具搜索词」页编辑。"""
        try:
            self._rebuild_adapter_tools()  # 幂等，保证适配器工具也在列表里
            items = []
            for name, meta in self._tool_registry.items():
                builtin = meta.get("keywords") or []
                if not isinstance(builtin, list):
                    builtin = []
                extra = []
                if isinstance(self._tool_keywords, dict):
                    extra = self._tool_keywords.get(name) or []
                items.append({
                    "tool_name": name,
                    "description": str(meta.get("description") or "")[:120],
                    "is_command": bool(meta.get("is_command")),
                    "builtin_keywords": [str(x) for x in builtin],
                    "extra_keywords": [str(x) for x in extra],
                })
            # 按"适配器工具 + 自有工具"分组排序，方便查找
            items.sort(key=lambda x: (not x["is_command"], x["tool_name"]))
            return jsonify({"success": True, "items": items,
                            "extra_count": sum(len(i["extra_keywords"]) for i in items)})
        except Exception as e:
            logger.error(f"[WebUI] 获取补充搜索词失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_save_tool_keywords(self):
        """保存补充搜索词。仅接受 registry 里真实存在的工具名。

        请求体：{"keywords": {"<tool_name>": ["词1", "词2"]}}
        传空数组等于清除该工具的补充词；未出现在请求里的工具保持原样（增量合并）。
        """
        try:
            data = await request.get_json()
            incoming = data.get("keywords", {}) if isinstance(data, dict) else None
            if not isinstance(incoming, dict):
                return jsonify({"success": False, "error": "格式错误：keywords 必须是对象"})
            current = dict(self._tool_keywords) if isinstance(self._tool_keywords, dict) else {}
            saved, cleared, skipped = 0, 0, 0
            for tool_name, kws in incoming.items():
                if not isinstance(tool_name, str) or tool_name not in self._tool_registry:
                    skipped += 1
                    continue
                if not isinstance(kws, list):
                    skipped += 1
                    continue
                cleaned, seen = [], set()
                for kw in kws:
                    s = str(kw).strip()
                    if s and len(s) <= 40 and s.lower() not in seen:
                        seen.add(s.lower())
                        cleaned.append(s)
                    if len(cleaned) >= 100:  # 单工具上限，防滥用
                        break
                if cleaned:
                    current[tool_name] = cleaned
                    saved += 1
                else:
                    if current.pop(tool_name, None) is not None:
                        cleared += 1
            if not self._save_tool_keywords(current):
                return jsonify({"success": False, "error": "写入 tool_keywords.json 失败，请查看日志"})
            self._tool_keywords = current
            logger.info(f"[QZoneTools] 补充搜索词已保存（{saved} 个工具，清除 {cleared}，跳过 {skipped}）")
            return jsonify({"success": True, "saved": saved, "cleared": cleared, "skipped": skipped})
        except Exception as e:
            logger.error(f"[WebUI] 保存补充搜索词失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_get_tool_notes(self):
        """返回全部工具的当前自定义返回文案，供「工具返回文案」页编辑。"""
        try:
            self._rebuild_adapter_tools()  # 幂等，保证适配器工具也在列表里
            items = []
            for name, meta in self._tool_registry.items():
                items.append({
                    "tool_name": name,
                    "description": str(meta.get("description") or "")[:120],
                    "is_command": bool(meta.get("is_command")),
                    "note": self._get_tool_note(name),
                })
            items.sort(key=lambda x: (not x["is_command"], x["tool_name"]))
            return jsonify({"success": True, "items": items,
                            "note_count": sum(1 for i in items if i["note"])})
        except Exception as e:
            logger.error(f"[WebUI] 获取工具返回文案失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_save_tool_notes(self):
        """保存自定义返回文案。仅接受 registry 里真实存在的工具名。

        请求体：{"notes": {"<tool_name>": "文案"}}
        传空串等于清除该工具的文案；未出现在请求里的工具保持原样（增量合并）。
        支持变量：{tool} 工具名、{status} 成功/失败、{result} 原始结果文本。
        """
        try:
            data = await request.get_json()
            incoming = data.get("notes", {}) if isinstance(data, dict) else None
            if not isinstance(incoming, dict):
                return jsonify({"success": False, "error": "格式错误：notes 必须是对象"})
            current = dict(self._tool_notes) if isinstance(self._tool_notes, dict) else {}
            saved, cleared, skipped = 0, 0, 0
            for tool_name, note in incoming.items():
                if not isinstance(tool_name, str) or tool_name not in self._tool_registry:
                    skipped += 1
                    continue
                text = str(note).strip() if note is not None else ""
                if len(text) > 1000:  # 单工具上限，防滥用
                    text = text[:1000]
                if text:
                    current[tool_name] = text
                    saved += 1
                else:
                    if current.pop(tool_name, None) is not None:
                        cleared += 1
            if not self._save_tool_notes(current):
                return jsonify({"success": False, "error": "写入 tool_result_notes.json 失败，请查看日志"})
            self._tool_notes = current
            logger.info(f"[QZoneTools] 工具返回文案已保存（{saved} 个工具，清除 {cleared}，跳过 {skipped}）")
            return jsonify({"success": True, "saved": saved, "cleared": cleared, "skipped": skipped})
        except Exception as e:
            logger.error(f"[WebUI] 保存工具返回文案失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ==================== 自定义 Python 函数工具 API（v5.9.0） ====================

    async def handle_custom_tools_list(self):
        """列出全部自定义工具（含注册状态、上次运行摘要）。"""
        try:
            self._rebuild_custom_tools()   # 幂等自愈，对齐 handle_adapter_list 的做法
            recs = self._custom_tools if isinstance(self._custom_tools, dict) else {}
            items = []
            for name, rec in recs.items():
                items.append({
                    "tool_name": name,
                    "display_name": rec.get("display_name") or name,
                    "description": rec.get("description") or "",
                    "keywords": list(rec.get("keywords") or []),
                    "permission": rec.get("permission") or "admin",
                    "enabled": bool(rec.get("enabled", True)),
                    "timeout": rec.get("timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT,
                    "source": rec.get("source") or "manual",
                    "registered": name in self._tool_registry,
                    "last_run": rec.get("last_run"),
                    "updated_at": rec.get("updated_at") or 0,
                })
            items.sort(key=lambda x: (-(x["updated_at"] or 0), x["tool_name"]))
            return jsonify({
                "success": True,
                "items": items,
                "enabled": bool(self.config.get("custom_tools_enabled", False)),
                "allow_global": bool(self.config.get("custom_tools_allow_global", False)),
                "max_count": CUSTOM_TOOL_MAX_COUNT,
                "timeout_max": CUSTOM_TOOL_TIMEOUT_MAX,
            })
        except Exception as e:
            logger.error(f"[WebUI] 获取自定义工具列表失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_custom_tool_get(self):
        """取单个自定义工具的完整内容（含代码）。"""
        try:
            name = str(request.args.get("tool_name") or "").strip()
            rec = (self._custom_tools or {}).get(name)
            if not isinstance(rec, dict):
                return jsonify({"success": False, "error": f"工具不存在：{name}"})
            out = dict(rec)
            out["registered"] = name in self._tool_registry
            return jsonify({"success": True, "tool": out})
        except Exception as e:
            logger.error(f"[WebUI] 获取自定义工具失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_custom_tool_introspect(self):
        """在子进程里推导参数表（编辑时实时预览；不写盘、不注册）。"""
        try:
            data = await request.get_json()
            code = data.get("code") if isinstance(data, dict) else None
            if not isinstance(code, str) or not code.strip():
                return jsonify({"success": False, "error": "缺少 code"})
            if len(code.encode("utf-8")) > CUSTOM_TOOL_CODE_MAX_BYTES:
                return jsonify({"success": False, "error": "代码过长"})
            entry = str(data.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT).strip()
            res = await self._introspect_custom_code(code, entry)
            if res.get("status") != "success":
                return jsonify({"success": False, "error": res.get("message") or "校验失败"})
            return jsonify({
                "success": True,
                "entry": res.get("entry") or entry,
                "schema": res.get("schema") or {},
                "params": res.get("params") or [],
                "description": res.get("description") or "",
            })
        except Exception as e:
            logger.error(f"[WebUI] 推导参数表失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_custom_tool_save(self):
        """新建/更新自定义工具：校验 → 静态检测 → 子进程试加载 → 落盘 → 重建注册表。"""
        try:
            if not self._webui_is_admin():
                return jsonify({"success": False, "error": "当前 WebUI 用户无权修改自定义工具"})
            if not self.config.get("custom_tools_enabled", False):
                return jsonify({"success": False,
                                "error": "自定义工具功能未启用，请先在插件配置中开启「启用自定义 Python 函数工具」"})

            data = await request.get_json()
            rec = data.get("tool") if isinstance(data, dict) else None
            if not isinstance(rec, dict):
                return jsonify({"success": False, "error": "格式错误：tool 必须是对象"})

            # 1) 结构校验
            err = self._validate_custom_record(rec)
            if err:
                return jsonify({"success": False, "error": err})

            code = rec["code"]
            entry = str(rec.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT).strip()

            # 2) 静态安全检测（复用既有双层检测：AST + 正则）
            banned = self._check_banned_patterns(code)
            if banned:
                return jsonify({"success": False,
                                "error": f"代码包含禁止的内容：{banned}"})

            # 3) 子进程试加载（能 exec、入口函数存在、schema 可推导）
            #    —— 把「存进去却跑不起来」挡在保存这一刻，而不是等 AI 调用时才失败
            intro = await self._introspect_custom_code(code, entry)
            if intro.get("status") != "success":
                return jsonify({"success": False,
                                "error": intro.get("message") or "代码校验失败"})
            entry = intro.get("entry") or entry
            schema = intro.get("schema") or {"type": "object", "properties": {}, "required": []}

            # 4) 计算工具名（新建时生成；更新时沿用原名，允许改名）
            recs = dict(self._custom_tools or {})
            old_name = str(rec.get("tool_name") or "").strip()
            if old_name and old_name in recs:
                tool_name = old_name
                created_at = recs[old_name].get("created_at") or int(time.time())
            else:
                tool_name = self._custom_build_tool_name(rec["display_name"])
                # 命名冲突兜底（同名 / 不同名转拼音后相同）
                if tool_name in recs or tool_name in self._tool_registry:
                    import hashlib as _h
                    suffix = _h.md5(f"{rec['display_name']}|{time.time()}".encode("utf-8")).hexdigest()[:4]
                    keep = CUSTOM_TOOL_NAME_MAX - len(CUSTOM_TOOL_PREFIX) - 5
                    base = tool_name[len(CUSTOM_TOOL_PREFIX):][:keep].rstrip("_")
                    tool_name = f"{CUSTOM_TOOL_PREFIX}{base}_{suffix}"
                created_at = int(time.time())

            # 5) 数量上限（仅新建时校验）
            if old_name not in recs and len(recs) >= CUSTOM_TOOL_MAX_COUNT:
                return jsonify({"success": False,
                                "error": f"自定义工具数量已达上限（{CUSTOM_TOOL_MAX_COUNT} 个）"})

            kws = rec.get("keywords") or []
            if not isinstance(kws, list):
                kws = []

            recs[tool_name] = {
                "tool_name": tool_name,
                "display_name": str(rec["display_name"]).strip()[:80],
                "description": str(rec["description"]).strip()[:2000],
                "parameters": schema,
                "keywords": [str(k).strip() for k in kws if str(k).strip()][:60],
                "code": code,
                "entry": entry,
                "permission": rec.get("permission") or "admin",
                "enabled": bool(rec.get("enabled", True)),
                "timeout": int(rec.get("timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT),
                "source": str(rec.get("source") or "manual")[:16],
                "created_at": created_at,
                "updated_at": int(time.time()),
                "last_run": recs.get(tool_name, {}).get("last_run"),
            }

            if not self._save_custom_tools(recs):
                return jsonify({"success": False,
                                "error": "写入 custom_tools.json 失败，请查看日志"})

            self._custom_tools = recs
            registered = self._rebuild_custom_tools()
            logger.info(f"[QZoneTools] 自定义工具已保存：{tool_name}（当前共注册 {registered} 个）")
            return jsonify({
                "success": True,
                "tool_name": tool_name,
                "registered_count": registered,
                "message": f"已保存并注册：{tool_name}",
            })
        except Exception as e:
            logger.error(f"[WebUI] 保存自定义工具失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_custom_tool_delete(self):
        """删除自定义工具并从注册表摘掉。"""
        try:
            if not self._webui_is_admin():
                return jsonify({"success": False, "error": "当前 WebUI 用户无权修改自定义工具"})
            data = await request.get_json()
            name = str((data or {}).get("tool_name") or "").strip()
            if not name:
                return jsonify({"success": False, "error": "缺少 tool_name"})
            recs = dict(self._custom_tools or {})
            if name not in recs:
                return jsonify({"success": False, "error": f"工具不存在：{name}"})
            recs.pop(name, None)
            if not self._save_custom_tools(recs):
                return jsonify({"success": False, "error": "写入 custom_tools.json 失败"})
            self._custom_tools = recs
            self._rebuild_custom_tools()
            logger.info(f"[QZoneTools] 自定义工具已删除：{name}")
            return jsonify({"success": True, "message": f"已删除：{name}"})
        except Exception as e:
            logger.error(f"[WebUI] 删除自定义工具失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_custom_tool_test(self):
        """试运行：可跑未保存的代码。走完整的静态检测 + 子进程隔离。"""
        try:
            if not self._webui_is_admin():
                return jsonify({"success": False, "error": "当前 WebUI 用户无权试运行自定义工具"})
            data = await request.get_json()
            if not isinstance(data, dict):
                return jsonify({"success": False, "error": "格式错误"})
            code = data.get("code")
            if not isinstance(code, str) or not code.strip():
                return jsonify({"success": False, "error": "缺少代码"})
            if len(code.encode("utf-8")) > CUSTOM_TOOL_CODE_MAX_BYTES:
                return jsonify({"success": False, "error": "代码过长"})

            banned = self._check_banned_patterns(code)
            if banned:
                return jsonify({"success": False, "error": f"代码包含禁止的内容：{banned}"})

            args = data.get("args")
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return jsonify({"success": False, "error": "args 必须是 JSON 对象"})

            entry = str(data.get("entry") or CUSTOM_TOOL_ENTRY_DEFAULT).strip()
            try:
                timeout = int(data.get("timeout") or CUSTOM_TOOL_TIMEOUT_DEFAULT)
            except (TypeError, ValueError):
                timeout = CUSTOM_TOOL_TIMEOUT_DEFAULT
            timeout = max(5, min(timeout, CUSTOM_TOOL_TIMEOUT_MAX))
            try:
                max_chars = int(self.config.get("max_output_chars", 8000) or 8000)
            except (TypeError, ValueError):
                max_chars = 8000

            req = {
                "protocol": 1,
                "code": code,
                "entry": entry,
                "args": args,
                "workspace": self.workspace_dir,
                "max_output_chars": max_chars,
                "introspect_only": False,
                "font_path": self._custom_font_path(),
            }
            started = time.time()
            res = await self._custom_run_subprocess(req, timeout)
            ms = int((time.time() - started) * 1000)

            return jsonify({
                "success": True,
                "status": res.get("status") or "error",
                "message": res.get("message") or "",
                "stderr": res.get("_stderr") or "",
                "screenshot": res.get("screenshot") or "",
                "ms": ms,
            })
        except Exception as e:
            logger.error(f"[WebUI] 试运行自定义工具失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_save_config(self):
        try:
            data = await request.get_json()
            new_config = data.get("config", {})
            if not isinstance(new_config, dict):
                return jsonify({"success": False, "error": "格式错误"})

            # tool_permissions 单独落盘（不写入主配置，避免被 AstrBot 完整性检查清空）
            if "tool_permissions" in new_config:
                raw_perms = new_config.pop("tool_permissions")
                if isinstance(raw_perms, dict):
                    cleaned = {
                        k: v for k, v in raw_perms.items()
                        if isinstance(k, str) and v in PERMISSION_LEVELS
                    }
                    if self._save_tool_permissions(cleaned):
                        self._tool_permissions = cleaned
                        logger.info(f"[QZoneTools] 权限设置已保存（{len(cleaned)} 条）")
                    else:
                        return jsonify({"success": False, "error": "权限设置写入失败，请查看日志"})
                else:
                    logger.warning("[WebUI] tool_permissions 格式异常，已忽略")

            # 白名单过滤：允许已声明配置项 + 所有 enable_* 工具开关
            safe_config = {}
            for k, v in new_config.items():
                if k in CONFIG_SAVE_WHITELIST or k in self._tool_enable_keys:
                    # 敏感字段：回传掩码时表示"未修改"，保留原值
                    if k in SENSITIVE_FIELDS and v == MASK_PLACEHOLDER:
                        continue
                    safe_config[k] = v
                else:
                    logger.warning(f"[WebUI] 忽略未知配置项: {k}")
            # Py 无限沙箱：开启时武装 30 分钟倒计时（落盘，重启可恢复）；关闭时清除
            if safe_config.get("py_sandbox_unlimited") is True:
                if not bool(self.config.get("py_sandbox_unlimited", False)):
                    self._py_unlimited_enable()
            elif safe_config.get("py_sandbox_unlimited") is False:
                if bool(self.config.get("py_sandbox_unlimited", False)) or self._py_unlimited_until:
                    self._py_unlimited_disable(reason="手动关闭")

            # 合并配置（保留未传入的字段）
            self.config.update(safe_config)
            if hasattr(self.config, 'save_config') and callable(self.config.save_config):
                self.config.save_config()
            # 重新加载运行时状态
            self.tool_enabled = self._load_tool_enabled_flags()
            self.workspace_banned_patterns = self.config.get("workspace_banned_patterns", [])
            self.ssrf_blocked_urls = self.config.get("ssrf_blocked_urls", [])
            self.ssrf_custom_blocked_ranges = self.config.get("ssrf_custom_blocked_ranges", [])
            self.resolve_image_restricted = self.config.get("resolve_image_restricted", True)
            self.run_python_sandbox_enabled = self.config.get("run_python_sandbox_enabled", False)
            self.docker_container_name = self.config.get("docker_container_name", "napcat")
            # 隐私模式 / 工作区开关可能变化
            self.workspace_enabled = self.config.get("workspace_enabled", True)
            # 浏览器操作展示开关（热更新，无需重启）
            self.browser_always_show_action = self.config.get("browser_always_show_action", False)
            self.browser_action_overlay_enabled = self.config.get("browser_action_overlay_enabled", False)
            self.browser_action_push_text = self.config.get("browser_action_push_text", True)
            # 操作图标叠加组件懒初始化（插件加载时可能尚未就绪）
            if self.browser_action_overlay_enabled and not self.action_overlay:
                self._init_action_overlay()
            # ★ 浏览器性能阈值热更新（关键修复）：
            #   supervisor 是在插件初始化时构造的，其内存阈值/空闲超时/监控间隔
            #   都是构造时读一次就固定。若这里不重新赋值，WebUI 改了配置也不生效，
            #   表现为「进度条上的阈值一直显示旧值」。
            self._sync_supervisor_config()
            # 自定义工具相关（v5.9.0）：总开关 / 并发信号量 / 重建注册表
            try:
                if "custom_tools_max_concurrency" in safe_config:
                    self._custom_exec_sem = asyncio.Semaphore(
                        max(1, int(self.config.get("custom_tools_max_concurrency", 3) or 3))
                    )
                self._rebuild_custom_tools()
            except Exception as e:
                logger.warning(f"[QZoneTools] 自定义工具配置热更新失败: {_safe_error_msg(e)}")
            # 记忆外部 API（v5.10.0）：开关/地址/端口变化时重启服务（token 动态读取，即时生效）
            if any(k in safe_config for k in (
                "memory_api_enabled", "memory_api_host", "memory_api_port",
            )):
                try:
                    await self._sync_memory_api_server()
                except Exception as e:
                    logger.warning(f"[MemoryAPI] 热更新失败: {_safe_error_msg(e)}")
            return jsonify({"success": True, "message": "配置已保存"})
        except Exception as e:
            logger.error(f"[WebUI] 保存配置失败: {_safe_error_msg(e)}", exc_info=True)
            return jsonify({"success": False, "error": "保存失败，请查看日志"})

    def _webui_is_admin(self) -> bool:
        """WebUI 侧的操作权限判定。

        Dashboard 的登录用户与 QQ 的 admins_id 不是同一套体系。
        默认与其他页签一致（能进 WebUI 即已登录，放行）；
        需要收紧的管理员可配 custom_tools_webui_admins 白名单。
        """
        try:
            allowed = self.config.get("custom_tools_webui_admins", []) or []
        except Exception:
            allowed = []
        if not allowed:
            return True
        try:
            name = getattr(request, "username", None)
        except Exception:
            name = None
        if not name:
            return False   # 配了白名单却读不到用户名 → fail-closed
        return str(name) in {str(x) for x in allowed}

    def _sync_supervisor_config(self) -> None:
        """把最新的浏览器性能配置同步给已存在的 supervisor（配置热更新）。

        supervisor 的阈值都在构造时读取，插件运行中改配置必须显式回写，
        否则 WebUI 改了「服务器内存占用上限 / 浏览器内存上限 / 空闲超时 /
        监控间隔」都不会生效。
        """
        if not self.browser_supervisor:
            return
        try:
            sup = self.browser_supervisor
            sup.max_memory_percent = int(self.config.get("max_memory_percent", 90))
            sup.idle_timeout = max(30, int(self.config.get("idle_timeout", 90)))
            sup.monitor_interval = max(5.0, float(self.config.get("monitor_interval", 10)))
            sup.config["max_pages"] = max(1, int(self.config.get("max_pages", 3)))
            sup.browser_memory_limit_mb = int(
                self.config.get("browser_memory_limit_mb", 0) or 0
            )
            logger.info(
                f"[Browser] 性能阈值已热更新: 服务器上限={sup.max_memory_percent}% "
                f"浏览器上限={sup.browser_memory_limit_mb}MB "
                f"空闲超时={sup.idle_timeout}s 监控间隔={sup.monitor_interval}s"
            )
        except Exception as e:
            logger.warning(f"[Browser] 性能阈值热更新失败: {_safe_error_msg(e)}")

    async def handle_get_memories(self):
        try:
            keyword = request.args.get("keyword", "")
            limit = int(request.args.get("limit", 99999))
            memories = await self.memory_manager.get_memories(keyword=keyword if keyword else None, limit=limit)
            return jsonify({"success": True, "memories": memories})
        except Exception as e:
            logger.error(f"[WebUI] 获取记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_delete_memory(self):
        try:
            data = await request.get_json()
            if not data or "memory_id" not in data:
                return jsonify({"success": False, "error": "缺少 memory_id"})
            ok = await self.memory_manager.delete_memory(data["memory_id"])
            return jsonify({"success": ok, "message": "已删除" if ok else "未找到记忆"})
        except Exception as e:
            logger.error(f"[WebUI] 删除记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_add_memory(self):
        try:
            data = await request.get_json()
            if not data:
                return jsonify({"success": False, "error": "请求数据为空"})
            user_id = str(data.get("user_id", "")).strip()
            content_val = data.get("content", "").strip()
            tags = data.get("tags", [])
            importance = int(data.get("importance", 5))
            if not user_id or not content_val:
                return jsonify({"success": False, "error": "缺少 user_id 或 content"})
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
            memory_id = await self.memory_manager.add_memory(user_id, content_val, tags, importance)
            return jsonify({"success": True, "memory_id": memory_id, "message": "记忆已添加"})
        except Exception as e:
            logger.error(f"[WebUI] 添加记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_update_memory(self):
        try:
            data = await request.get_json()
            if not data or "memory_id" not in data:
                return jsonify({"success": False, "error": "缺少 memory_id"})
            memory_id = data["memory_id"]
            content_val = data.get("content")
            tags = data.get("tags")
            importance = data.get("importance")
            if content_val is not None:
                content_val = content_val.strip()
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
            ok = await self.memory_manager.update_memory(memory_id, content=content_val, tags=tags, importance=importance)
            return jsonify({"success": ok, "message": "已更新" if ok else "未找到记忆"})
        except Exception as e:
            logger.error(f"[WebUI] 更新记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ---------- 记忆增强管理（v5.3.0） ----------

    @staticmethod
    def _parse_id_list(raw) -> List[str]:
        """把前端传来的 id 列表规整成字符串列表。"""
        if isinstance(raw, str):
            return [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        return []

    async def handle_memory_stats(self):
        try:
            stats = await self.memory_manager.get_stats()
            return jsonify({"success": True, "stats": stats})
        except Exception as e:
            logger.error(f"[WebUI] 记忆统计失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_users(self):
        try:
            users = await self.memory_manager.list_users()
            return jsonify({"success": True, "users": users})
        except Exception as e:
            logger.error(f"[WebUI] 获取记忆用户失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_tags(self):
        try:
            tags = await self.memory_manager.list_tags()
            return jsonify({"success": True, "tags": tags})
        except Exception as e:
            logger.error(f"[WebUI] 获取记忆标签失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_batch(self):
        """批量操作：delete=删除 / importance=改重要度 / tag=追加标签。"""
        try:
            data = await request.get_json() or {}
            action = data.get("action", "")
            ids = self._parse_id_list(data.get("memory_ids"))
            if not ids:
                return jsonify({"success": False, "error": "请先选择要操作的记忆"})

            if action == "delete":
                n = await self.memory_manager.batch_delete(ids)
                return jsonify({"success": True, "affected": n, "message": f"已删除 {n} 条记忆"})
            if action == "importance":
                imp = int(data.get("importance", 5))
                n = await self.memory_manager.batch_update_importance(ids, imp)
                return jsonify({"success": True, "affected": n, "message": f"已调整 {n} 条记忆的重要度为 {imp}"})
            if action == "tag":
                tag = data.get("tag", "")
                n = await self.memory_manager.batch_add_tag(ids, tag)
                return jsonify({"success": True, "affected": n, "message": f"已为 {n} 条记忆添加标签「{tag}」"})
            return jsonify({"success": False, "error": f"未知操作: {action}"})
        except Exception as e:
            logger.error(f"[WebUI] 记忆批量操作失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_duplicates(self):
        try:
            dups = await self.memory_manager.find_duplicates()
            total = sum(d["count"] - 1 for d in dups)
            return jsonify({"success": True, "groups": dups, "removable": total})
        except Exception as e:
            logger.error(f"[WebUI] 重复检测失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_dedupe(self):
        try:
            n = await self.memory_manager.deduplicate()
            return jsonify({
                "success": True, "removed": n,
                "message": f"已清理 {n} 条重复记忆" if n else "没有发现重复记忆",
            })
        except Exception as e:
            logger.error(f"[WebUI] 一键去重失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_export(self):
        try:
            payload = await self.memory_manager.export_all()
            return jsonify({"success": True, "data": payload})
        except Exception as e:
            logger.error(f"[WebUI] 导出记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_memory_import(self):
        try:
            data = await request.get_json() or {}
            payload = data.get("data")
            if payload is None:
                return jsonify({"success": False, "error": "缺少导入数据"})
            added, skipped = await self.memory_manager.import_merge(payload)
            return jsonify({
                "success": True, "added": added, "skipped": skipped,
                "message": f"导入完成：新增 {added} 条，跳过 {skipped} 条",
            })
        except Exception as e:
            logger.error(f"[WebUI] 导入记忆失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ---------- 浏览器接管（v5.4.0） ----------

    async def handle_takeover_status(self):
        """查询接管状态与浏览器可用性。"""
        try:
            # 浏览器是否真的在跑：以 supervisor 内部句柄为准（那是权威状态）。
            # 注意不要用 takeover 会话是否存在来判断，两者独立。
            browser_running = False
            memory = None
            if self.browser_supervisor:
                try:
                    browser_running = bool(getattr(self.browser_supervisor, "browser", None))
                except Exception:
                    browser_running = False
                try:
                    memory = self.browser_supervisor.memory_snapshot()
                except Exception as e:
                    logger.debug(f"[Takeover] 内存快照失败: {e}")
                # 交叉校验：句柄在但进程没了（外部被杀），同样算「未运行」
                if browser_running and memory is not None:
                    if not memory.get("browser_procs"):
                        browser_running = False

            mgr = self.takeover_manager
            sess = mgr.session
            payload = {
                "success": True,
                "browser_enabled": bool(self.browser_supervisor) and self.config.get("enabled", True),
                "browser_running": browser_running,
                "active": mgr.is_active(),
                "session": sess.status_payload() if sess else None,
                "max_seconds": mgr.max_seconds,
                "idle_seconds": mgr.idle_seconds,
            }
            if sess and not sess.finished.is_set():
                payload["reason"] = sess.reason
                payload["viewport"] = list(sess.viewport)
                payload["frame_size"] = list(sess.frame_size)

            # 内存快照（供 WebUI 进度条）+ 最近一次自动关闭记录（供提示用户）
            if memory is not None:
                memory["browser_running"] = browser_running
                payload["memory"] = memory
            return jsonify(payload)
        except Exception as e:
            logger.error(f"[Takeover] 查询状态失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ==================== 标签页管理（v5.6.3） ====================

    async def handle_tabs(self):
        """标签页列表。

        ⚠️ 只读查询：浏览器未运行时**不得启动它**。
        历史缺陷：此处曾直接调 `supervisor.call("tabs_detail")`，而 `call()`
        开头会自动启动浏览器（`if not self.browser: await self._start_browser()`），
        导致「打开接管页 → 前端 loadTabs() → 浏览器被莫名拉起」，
        用户看到「未启动」1 秒后变「已就绪」。查询状态不该有副作用。
        """
        if not self.browser_supervisor:
            return jsonify({"success": False, "error": "浏览器未启用"})
        try:
            # 浏览器没跑就返回空列表 + 内存快照，不做任何启动动作
            if not getattr(self.browser_supervisor, "browser", None):
                mem = None
                try:
                    mem = self.browser_supervisor.memory_snapshot()
                except Exception:
                    pass
                return jsonify({
                    "success": True,
                    "tabs": [],
                    "memory": mem,
                    "running": False,
                })
            tabs = await self.browser_supervisor.tabs_if_running()
            mem = None
            try:
                mem = self.browser_supervisor.memory_snapshot()
            except Exception:
                pass
            return jsonify({
                "success": True,
                "tabs": tabs or [],
                "memory": mem,
                "running": bool(getattr(self.browser_supervisor, "browser", None)),
            })
        except Exception as e:
            logger.error(f"[Tabs] 获取标签页失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_tab_action(self):
        """标签页操作：switch / close / new / close_all。

        权限方向（v5.6.3 修正）：
          - **接管进行中** → 是「真人用户在操作」，此时 WebUI 的标签页管理
            正是给用户用的，必须放行。
          - **未接管** → 由 AI 独占控制，用户在 WebUI 上改标签页会打断 AI，
            这里也放行但仅作提示（用户对浏览器有最终处置权）。
        换句话说：AI 侧的工具调用会被接管拦下（那条在工具入口判断），
        WebUI 侧的标签页管理**任何时候都可用**。
        """
        if not self.browser_supervisor:
            return jsonify({"success": False, "error": "浏览器未启用"})

        try:
            data = await request.get_json() or {}
            action = str(data.get("action", "")).strip()
            if action == "switch":
                idx = int(data.get("index", -1))
                msg = await self.browser_supervisor.call("switch_tab", index=idx)
                ok = not msg or "无效" not in str(msg)
                return jsonify({"success": ok, "message": msg or f"已切换到标签页 {idx + 1}",
                                "error": None if ok else str(msg)})
            if action == "close":
                idx = int(data.get("index", -1))
                msg = await self.browser_supervisor.call("close_tab", index=idx)
                ok = "无效" not in str(msg)
                return jsonify({"success": ok, "message": msg,
                                "error": None if ok else str(msg)})
            if action == "new":
                url = str(data.get("url", "")).strip()
                msg = await self.browser_supervisor.call("new_tab", url=url)
                ok = "失败" not in str(msg)
                return jsonify({"success": ok, "message": msg,
                                "error": None if ok else str(msg)})
            if action == "close_all":
                msg = await self.browser_supervisor.call("close_all_tabs", keep_one=True)
                return jsonify({"success": True, "message": msg})
            return jsonify({"success": False, "error": f"未知操作: {action}"})
        except Exception as e:
            logger.error(f"[Tabs] 标签页操作失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_browser_memory(self):
        """浏览器与服务器内存状态（供进度条）。"""
        if not self.browser_supervisor:
            return jsonify({"success": False, "error": "浏览器未启用"})
        try:
            snap = self.browser_supervisor.memory_snapshot()
            snap["success"] = True
            return jsonify(snap)
        except Exception as e:
            logger.error(f"[Memory] 内存快照失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_install_deps(self):
        """安装浏览器所需的系统依赖库。

        webkit / firefox 依赖 gtk / gstreamer 等系统库，缺失时报
        「Host system is missing dependencies to run browsers」。
        这里提供 WebUI 一键安装入口，省去用户进容器敲命令。
        """
        try:
            data = await request.get_json() or {}
            browser = str(data.get("browser", "") or
                          self.config.get("browser_type", "chromium"))
            if browser not in ("chromium", "firefox", "webkit"):
                return jsonify({"success": False, "error": f"不支持的浏览器: {browser}"})

            from .core.downloader import BrowserDownloader

            ok, msg = await BrowserDownloader.install_system_deps(browser)
            if not ok:
                return jsonify({"success": False, "error": msg})

            # 装完立刻验证一次，把结果一并返回
            verified = await BrowserDownloader.verify_browser(
                browser, retries=1, auto_install_deps=False,
                browsers_dir=Path(self.data_dir) / "browsers",
            )
            return jsonify({
                "success": True,
                "message": msg + ("，浏览器已可用 ✓" if verified else "，但启动验证仍失败"),
                "verified": verified,
            })
        except Exception as e:
            logger.error(f"[Browser] 安装系统依赖失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_takeover_stream_fast(self):
        return await self.handle_takeover_stream(adaptive=True)

    async def handle_takeover_stream(self, *, adaptive=False):
        """SSE 画面流：接管中推接管帧；无会话时退化为常驻预览（只读画面）。"""
        from starlette.responses import StreamingResponse

        mgr = self.takeover_manager

        if mgr.session and not mgr.session.finished.is_set():
            viewer_id = uuid.uuid4().hex[:10]
            return StreamingResponse(
                mgr.stream_for(viewer_id, adaptive=adaptive),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-transform",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                },
            )

        # ---- 无接管会话：常驻预览（浏览器运行中才有画面）----
        core = getattr(self.browser_supervisor, "browser", None) \
            if self.browser_supervisor else None
        if core is None:
            return jsonify({"success": False, "error": "浏览器未运行，暂无画面可预览"})

        viewer = Viewer()
        vid = uuid.uuid4().hex[:10]

        async def preview_gen():
            def receive(raw, size=None):
                viewer.offer(raw)

            stream = CastStream(preview=True, adaptive=adaptive)
            _sse_state = mgr.state_to_sse

            self._preview_viewers[vid] = viewer
            try:
                await core.subscribe_cast(on_frame=receive)
                yield _sse_state({"preview": True, "ts": time.time()})
                last_beat = time.time()
                while not viewer.closed and getattr(self.browser_supervisor, "browser", None) is core:
                    # 接管开始 → 通知前端切到接管流
                    if mgr.session and not mgr.session.finished.is_set():
                        yield _sse_state({"preview": True, "ended": True,
                                          "ts": time.time()})
                        break
                    try:
                        event = await stream.receive(viewer.queue)
                        if event and not viewer.closed:
                            yield event
                    except asyncio.CancelledError:
                        break
                    if time.time() - last_beat >= 2.0:
                        yield _sse_state({"preview": True, "ts": time.time()})
                        last_beat = time.time()
            finally:
                self._preview_viewers.pop(vid, None)
                await core.unsubscribe_cast(on_frame=receive)

        return StreamingResponse(
            preview_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    async def handle_takeover_action(self):
        """接收前端操作并注入浏览器。"""
        try:
            data = await request.get_json() or {}
            sess = self.takeover_manager.session
            if not sess or sess.finished.is_set():
                return jsonify({"success": False, "error": "接管已结束"})
            if data.get("session_id", sess.session_id) != sess.session_id:
                return jsonify({"success": False, "error": "原接管已结束"})

            action = data.get("action", "")
            payload = data.get("data") or {}
            result = await sess.apply_action(action, payload)
            return jsonify({
                "success": result.get("ok", False),
                "error": result.get("error"),
                "action_count": sess.action_count,
                "remaining_idle": round(sess.remaining_idle, 1),
            })
        except Exception as e:
            logger.error(f"[Takeover] 操作注入失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_takeover_end(self):
        """用户点击「结束操作」。"""
        try:
            mgr = self.takeover_manager
            if not mgr.session or mgr.session.finished.is_set():
                return jsonify({"success": False, "error": "当前没有进行中的接管会话"})
            count = mgr.session.action_count
            await mgr.end(REASON_USER_END)
            return jsonify({
                "success": True,
                "message": "已结束接管，操作权交还 AI",
                "action_count": count,
            })
        except Exception as e:
            logger.error(f"[Takeover] 结束接管失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_takeover_probe(self):
        """
        带宽探测：返回指定大小的随机数据，供前端测实际吞吐。

        前端据此推算可持续的单帧大小，再取 80% 作为实际预算，
        映射为 JPEG quality + 最大宽度，实现「自动检测最佳画质」。
        """
        try:
            data = await request.get_json() or {}
            try:
                size_kb = int(data.get("size_kb", 100))
            except (TypeError, ValueError):
                size_kb = 100
            size_kb = max(1, min(size_kb, 2048))
            blob = os.urandom(size_kb * 1024)
            import base64 as _b64
            return jsonify({
                "success": True,
                "size_kb": size_kb,
                "payload": _b64.b64encode(blob).decode("ascii"),
            })
        except Exception as e:
            logger.error(f"[Takeover] 带宽探测失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_get_scheduled_messages(self):
        try:
            tasks = [t for t in self.scheduled_tasks.values() if not t.cancelled and not t.completed]
            result = []
            for t in tasks:
                result.append({
                    "task_id": t.task_id,
                    "target_id": t.target_id,
                    "message": t.message,
                    "send_time": t.send_time.isoformat(),
                    "chat_type": t.chat_type
                })
            return jsonify({"success": True, "tasks": result})
        except Exception as e:
            logger.error(f"[WebUI] 获取定时消息失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_add_scheduled_message(self):
        try:
            data = await request.get_json()
            if not data:
                return jsonify({"success": False, "error": "请求数据为空"})
            target_id = str(data.get("target_id", "")).strip()
            message = data.get("message", "").strip()
            send_time_str = data.get("send_time", "").strip()
            chat_type = str(data.get("chat_type", "group") or "").strip()
            if not target_id or not message or not send_time_str:
                return jsonify({"success": False, "error": "参数缺失"})
            if not target_id.isdigit():
                return jsonify({"success": False, "error": "目标ID必须是纯数字"})
            # 修复：校验 chat_type ∈ {group, private}——执行侧仅按 group 分派，
            # 任意其它值（含空串/非字符串）会被静默当私聊处理
            if chat_type not in ("group", "private"):
                return jsonify({"success": False, "error": "chat_type 仅支持 group 或 private"})
            parsed_time = self._parse_time(send_time_str)
            if not parsed_time:
                return jsonify({"success": False, "error": "无法解析时间格式"})
            if parsed_time <= datetime.now():
                return jsonify({"success": False, "error": "时间已过"})
            client = await self._get_client()
            if not client:
                return jsonify({"success": False, "error": "无法获取QQ客户端"})
            task_id = str(uuid.uuid4())[:8]
            task = ScheduledTask(
                task_id=task_id, target_id=target_id, message=message,
                send_time=parsed_time, chat_type=chat_type
            )
            self.scheduled_tasks[task_id] = task
            try:
                await self.db_manager.save_scheduled_task(task.to_dict())
            except Exception as e:
                logger.error(f"[WebUI] 定时消息持久化失败: {e}")
            delay_seconds = (parsed_time - datetime.now()).total_seconds()
            async_task = asyncio.create_task(self._execute_scheduled_task(task_id, delay_seconds))
            self.running_tasks[task_id] = async_task
            return jsonify({"success": True, "task_id": task_id, "message": "定时消息已创建"})
        except Exception as e:
            logger.error(f"[WebUI] 添加定时消息失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_cancel_scheduled_message(self):
        try:
            data = await request.get_json()
            if not data or "task_id" not in data:
                return jsonify({"success": False, "error": "缺少 task_id"})
            task_id = data["task_id"]
            if task_id not in self.scheduled_tasks:
                return jsonify({"success": False, "error": "任务不存在"})
            task = self.scheduled_tasks[task_id]
            task.cancelled = True
            if task_id in self.running_tasks:
                self.running_tasks[task_id].cancel()
                del self.running_tasks[task_id]
            del self.scheduled_tasks[task_id]
            try:
                await self.db_manager.delete_scheduled_task(task_id)
            except Exception as e:
                logger.debug(f"[WebUI] 清理定时消息持久化记录失败: {e}")
            return jsonify({"success": True, "message": "定时消息已取消"})
        except Exception as e:
            logger.error(f"[WebUI] 取消定时消息失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ==================== 工作区文件管理 API ====================

    async def handle_workspace_files(self):
        try:
            files = []
            for f in os.listdir(self.workspace_dir):
                if f.startswith('.'):
                    continue
                path = os.path.join(self.workspace_dir, f)
                if os.path.isfile(path):
                    files.append({"name": f, "size": os.path.getsize(path)})
            files.sort(key=lambda x: x['name'])
            return jsonify({"success": True, "files": files})
        except Exception as e:
            logger.error(f"[WebUI] 获取文件列表失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_workspace_file_content(self):
        try:
            filename = request.args.get("filename", "")
            if not filename:
                return jsonify({"success": False, "error": "缺少 filename"})
            filename = os.path.basename(filename)
            filepath = os.path.join(self.workspace_dir, filename)
            # 修复：basename 只防目录穿越，不防工作区内的符号链接逃逸；
            # realpath 后必须仍位于工作区根前缀内（对齐 _safe_resolve_path 的做法）
            try:
                filepath = os.path.realpath(filepath)
            except Exception:
                return jsonify({"success": False, "error": "文件路径无效"})
            ws_root = os.path.realpath(self.workspace_dir)
            if not (filepath == ws_root or filepath.startswith(ws_root + os.sep)):
                logger.warning(f"[WebUI] 工作区文件路径越界已拒绝: {filepath}")
                return jsonify({"success": False, "error": "文件路径越界"})
            if not os.path.exists(filepath):
                return jsonify({"success": False, "error": "文件不存在"})
            if not os.path.isfile(filepath):
                return jsonify({"success": False, "error": "不是普通文件"})

            # download=1：二进制安全下载。旧实现按 UTF-8 文本读 +
            # errors='ignore'，二进制/非 UTF-8 文件会被丢字节直接损坏。
            if request.args.get("download", "") in ("1", "true", "True"):
                size = os.path.getsize(filepath)
                # 修复：上限 100MB → 20MB（全量 read+b64+jsonify 峰值内存约为
                # 文件大小的 4 倍，100MB 并发下载足以 OOM）
                max_size = 20 * 1024 * 1024
                if size > max_size:
                    return jsonify({"success": False,
                                    "error": f"文件过大（{size // 1024 // 1024}MB），超过 20MB 暂不支持下载"})

                # 修复：读文件与 base64 编码放线程池执行，避免大文件阻塞事件循环
                def _read_and_encode() -> str:
                    with open(filepath, 'rb') as f:
                        data = f.read()
                    import base64 as _b64
                    return _b64.b64encode(data).decode("ascii")

                b64_data = await asyncio.to_thread(_read_and_encode)
                return jsonify({
                    "success": True,
                    "filename": filename,
                    "size": size,
                    "b64": b64_data,
                })

            # 预览：仍按文本读（保留旧行为）；修复：最多读 1MB，超限返回 truncated 标记
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read(1_000_001)  # 多读一个字符用于判断是否截断
            truncated = len(content) > 1_000_000
            if truncated:
                content = content[:1_000_000]
            resp = {"success": True, "content": content}
            if truncated:
                resp["truncated"] = True
            return jsonify(resp)
        except Exception as e:
            logger.error(f"[WebUI] 读取文件失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_workspace_delete_file(self):
        try:
            data = await request.get_json()
            if not data or "filename" not in data:
                return jsonify({"success": False, "error": "缺少 filename"})
            filename = os.path.basename(data["filename"])
            filepath = os.path.join(self.workspace_dir, filename)
            if not os.path.exists(filepath):
                return jsonify({"success": False, "error": "文件不存在"})
            os.remove(filepath)
            return jsonify({"success": True, "message": "已删除"})
        except Exception as e:
            logger.error(f"[WebUI] 删除文件失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    async def handle_workspace_upload_file(self):
        try:
            data = await request.get_json()
            if not data or "filename" not in data or "content" not in data:
                return jsonify({"success": False, "error": "缺少 filename 或 content"})
            filename = os.path.basename(str(data["filename"]))
            if not filename:
                return jsonify({"success": False, "error": "文件名无效"})
            import base64 as _b64
            raw = data["content"]
            if not isinstance(raw, str):
                return jsonify({"success": False, "error": "content 必须是 base64 字符串"})
            # 限制大小：base64 膨胀约 4/3，这里限制原始大小 32MB
            max_b64_len = 32 * 1024 * 1024 * 4 // 3
            if len(raw) > max_b64_len:
                return jsonify({"success": False, "error": "文件过大（上限 32MB）"})
            try:
                content = _b64.b64decode(raw, validate=True)
            except Exception:
                return jsonify({"success": False, "error": "base64 内容无效"})
            filepath = os.path.join(self.workspace_dir, filename)
            # 原子写：避免写一半被读取
            tmp_path = filepath + ".part"
            with open(tmp_path, 'wb') as f:
                f.write(content)
            os.replace(tmp_path, filepath)
            return jsonify({"success": True, "message": "已上传"})
        except Exception as e:
            logger.error(f"[WebUI] 上传文件失败: {e}", exc_info=True)
            return jsonify({"success": False, "error": _safe_error_msg(e)})

    # ==================== 初始化与生命周期 ====================


    async def initialize(self):
        await self.proactive.start()
        self._register_page_routes()
        # 记忆外部 API（v5.10.0）：启用时启动独立 HTTP 服务（失败不影响插件启动）
        try:
            await self._sync_memory_api_server()
        except Exception as e:
            logger.warning(f"[MemoryAPI] 启动失败（功能不可用）: {_safe_error_msg(e)}")
        self.status_manager.set_db_manager(self.db_manager)
        self.command_executor = ScheduledCommandExecutor(self)
        # 所有后台任务均保存引用，避免被 GC 回收 + 便于 terminate 时统一取消
        self._create_bg_task(self.command_executor.start_periodic_check(), "command_executor")
        self._create_bg_task(self._delayed_restore(), "delayed_restore")
        self._refresh_task = self._create_bg_task(self._periodic_refresh(), "periodic_refresh")

        # 初始化高级浏览器管理
        self._init_browser_advanced()
        if self.browser_supervisor:
            self.browser_supervisor.setup_task = self._create_bg_task(
                self._check_and_install_playwright(), "playwright_setup"
            )

        logger.info(f"[Main] 插件已加载")

    async def _sync_memory_api_server(self):
        """记忆外部 API（v5.10.0）：按当前配置启动 / 重启 / 停止 HTTP 服务。

        - enabled=false：停止并清空（幂等）。
        - enabled=true：整体重建（服务无状态、重建开销可忽略，host/port 直接生效；
          token 是运行时动态读取的，改 token 无需重启）。
        """
        enabled = bool(self.config.get("memory_api_enabled", False))
        if not enabled:
            if self._memory_api_server is not None:
                await self._memory_api_server.stop()
                self._memory_api_server = None
                logger.info("[MemoryAPI] 记忆外部 API 已关闭")
            return

        if self._memory_api_server is not None:
            await self._memory_api_server.stop()
            self._memory_api_server = None
        server = MemoryApiServer(self.memory_manager, self.config)
        await server.start()
        self._memory_api_server = server
        if not server.token:
            logger.warning(
                "[MemoryAPI] 记忆外部 API 已启动，但未设置 memory_api_token，"
                "所有请求都会被拒绝。请在插件配置中设置访问令牌。"
            )
        logger.info(
            f"[MemoryAPI] 记忆外部 API 已启动: http://{server.host}:{server.port}"
            f"/memories?user_id=<QQ号>"
        )

    def _create_bg_task(self, coro, name: str) -> asyncio.Task:
        """创建并登记后台任务：保存引用 + 统一异常日志，防止静默失败与 GC 回收。"""
        task = asyncio.create_task(coro)
        self._bg_tasks[name] = task

        def _on_done(t: asyncio.Task, _name: str = name):
            self._bg_tasks.pop(_name, None)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.error(f"[QZoneTools] 后台任务 {_name} 异常退出: {exc}", exc_info=exc)

        task.add_done_callback(_on_done)
        return task
    
    def _init_browser_advanced(self):
        """初始化高级浏览器管理组件。

        各组件独立 try：任一失败不影响其他组件（尤其是 browser_supervisor）。
        """
        # 收藏夹
        try:
            # 持久化数据必须写 data_dir，不能写插件安装目录（市场上架要求）
            favorite_file = Path(self.data_dir) / "favorites.json"
            self.fav_mgr = FavoriteManager(favorite_file)
        except Exception as e:
            logger.error(f"[Browser] 收藏夹初始化失败: {e}")

        # 刻度叠加（resource 目录位于包内，只读资源；运行时产物写入 data_dir）
        try:
            resource_dir = Path(self.data_dir) / "resource"
            try:
                resource_dir.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass
            self.overlay = TickOverlay(self.data_dir, resource_dir, self.config)
        except Exception as e:
            logger.warning(f"[Browser] 刻度叠加初始化失败（功能不可用）: {e}")

        # 操作图标叠加（包内 resource/action_icons 为只读图标，产物写入 data_dir/overlay_cache）
        self._init_action_overlay()

        # 浏览器监控器（独立于上面，必须初始化成功）
        try:
            browser_config = {
                "browser_type": self.config.get("browser_type", "chromium"),
                "browser_mode": self.config.get("browser_mode", "embedded"),
                "cdp_url": self.config.get("cdp_url", "http://127.0.0.1:9222"),
                "verify_browser": self.config.get("verify_browser", True),
                "default_url": self.config.get("default_url", "https://www.baidu.com"),
                "proxy": self.config.get("proxy", ""),
                "viewport_size": self.config.get("viewport_size", {"width": 1280, "height": 720}),
                "max_pages": self.config.get("max_pages", 3),
                "browser_stealth_enabled": self.config.get("browser_stealth_enabled", True),
                "timeout": self.config.get("timeout", 30),
                "screenshot_quality": self.config.get("screenshot_quality", 80),
                "zoom_factor": self.config.get("zoom_factor", 1.0),
                "enable_overlay": self.config.get("enable_overlay", False),
                "browser_render_mode": self.config.get("browser_render_mode", "full"),
                "supervisor": {
                    "max_memory_percent": self.config.get("max_memory_percent", 90),
                    "idle_timeout": self.config.get("idle_timeout", 90),
                    "monitor_interval": self.config.get("monitor_interval", 10),
                    "browser_memory_limit_mb": self.config.get("browser_memory_limit_mb", 0),
                }
            }
            self.browser_supervisor = BrowserSupervisor(browser_config, str(self.data_dir))
            # 接管中禁止自动关闭浏览器（用户正在操作，杀掉等于毁掉整场操作）
            try:
                self.browser_supervisor._in_takeover = self.takeover_manager.is_active
            except Exception:
                pass
            # 让接管会话的状态推送带上内存快照（WebUI 进度条实时刷新）
            try:
                self.takeover_manager.memory_provider = (
                    self.browser_supervisor.memory_snapshot
                )
            except Exception:
                pass
            self._create_bg_task(self.browser_supervisor.start(), "browser_supervisor")
            logger.info("[Browser] 高级浏览器管理已初始化")
        except Exception as e:
            logger.error(f"[Browser] 浏览器监控器初始化失败: {e}")
    
    async def _check_and_install_playwright(self):
        """检查 Playwright 是否安装，未安装则自动安装"""
        try:
            # 检查 playwright 模块
            try:
                import playwright  # noqa: F401
                logger.info("[Playwright] 模块已安装")
            except ImportError:
                logger.info("[Playwright] 未安装，开始安装...")
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, '-m', 'pip', 'install', 'playwright',
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=600)
                except asyncio.TimeoutError:
                    proc.kill()
                    logger.error("[Playwright] 模块安装超时")
                    return
                if proc.returncode == 0:
                    logger.info("[Playwright] 模块安装成功")
                else:
                    logger.error(
                        f"[Playwright] 模块安装失败: "
                        f"{stderr.decode(errors='ignore')[:200]}"
                    )
                    return

            if self.config.get("browser_mode") == "local_cdp":
                return True
            # 下载器同时设置实际运行时的内核目录。外接模式只需 Python 包。
            from .core.downloader import BrowserDownloader
            downloader = BrowserDownloader(Path(self.data_dir))
            if not self.config.get("verify_browser", True):
                return True
            browser_type = self.config.get("browser_type", "chromium")
            # 传对浏览器目录：插件把内核装在 data_dir/browsers，
            # 不传会走 playwright 默认缓存路径，导致重复下载 / 起无关进程
            if await BrowserDownloader.verify_browser(
                    browser_type, browsers_dir=Path(self.data_dir) / "browsers"):
                logger.info(f"[Playwright] {browser_type} 浏览器已安装且可用")
                return True

            logger.info(f"[Playwright] {browser_type} 浏览器不可用，开始安装...")
            ok, msg = await downloader.download(browser_type)
            if ok:
                logger.info(f"[Playwright] {msg}")
                return True
            else:
                logger.error(f"[Playwright] 浏览器安装失败: {msg}")
        except Exception as e:
            logger.error(f"[Playwright] 检查/安装过程异常: {_safe_error_msg(e)}")

    async def _periodic_refresh(self):
        while True:
            try:
                await asyncio.sleep(2 * 3600)
                await self._refresh_session()
            except asyncio.CancelledError:
                break
            except Exception as e:
                # 单次刷新失败不应终止整个循环
                logger.warning(f"[Session] 定期刷新失败: {_safe_error_msg(e)}")

    async def _refresh_session(self):
        async with self._refresh_lock:
            client = await self._get_client()
            if client:
                await self.session.initialize(client)

    async def _delayed_restore(self):
        await asyncio.sleep(10)
        try:
            if hasattr(self.context, 'platform_manager'):
                pm = self.context.platform_manager
                if hasattr(pm, 'get_insts'):
                    platforms = pm.get_insts()
                    for platform in platforms:
                        if hasattr(platform, 'get_client'):
                            self._client = platform.get_client()
                            break
                        elif hasattr(platform, 'client'):
                            self._client = platform.client
                            break
        except Exception as e:
            logger.warning(f"获取客户端失败: {e}")
        if self._client:
            await self._do_restore()

    async def _do_restore(self):
        if self._restored:
            return
        try:
            if self._client:
                await self.status_manager.restore_from_db(self._client)
                await self.command_executor._check_and_execute_pending()
                await self._restore_scheduled_tasks()
                self._restored = True
        except Exception as e:
            logger.error(f"恢复失败: {e}")

    async def terminate(self):
        await self.proactive.close()
        # 0) 关停接管管理器：取消活跃接管会话协程，超时后也不再触发 AI 唤醒
        # （修复：此前 terminate 未调 shutdown()，卸载后活跃会话协程不取消、仍可能唤醒）
        try:
            await self.takeover_manager.shutdown()
        except Exception as e:
            logger.warning(f"[Takeover] 关停接管管理器失败: {_safe_error_msg(e)}")

        # 1) 取消所有登记在册的后台任务
        bg_snapshot = list(self._bg_tasks.values())
        for task in bg_snapshot:
            if not task.done():
                task.cancel()
        self._bg_tasks.clear()

        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()

        # 无限沙箱倒计时任务一并取消
        if self._py_unlimited_task:
            self._py_unlimited_task.cancel()
            self._py_unlimited_task = None
        # 修复：关闭所有预览查看者（Viewer.closed），SSE preview_gen 的心跳随之退出，
        # 不再对已断开/失效的连接无限心跳
        for v in list(self._preview_viewers.values()):
            try:
                v.closed = True
            except Exception:
                pass
        self._preview_viewers.clear()

        # 2) 停止定时命令执行器
        if self.command_executor:
            self.command_executor.stop_periodic_check()
            for task_id, task in list(self.command_executor.running_tasks.items()):
                if not task.done():
                    task.cancel()

        # 3) 取消定时消息任务
        for task_id, task in list(self.running_tasks.items()):
            if not task.done():
                task.cancel()

        # 4) 取消状态管理任务
        if self.status_manager.restore_task and not self.status_manager.restore_task.done():
            self.status_manager.restore_task.cancel()
        if self.status_manager.pending_task and not self.status_manager.pending_task.done():
            self.status_manager.pending_task.cancel()

        # 5) 持久化当前 QQ 状态
        if self.status_manager.is_status_active() and self.db_manager:
            await self.db_manager.save_status(
                self.status_manager.current_status,
                self.status_manager.current_status_name,
                self.status_manager.status_end_time
            )

        # 6) 关闭浏览器，释放 Playwright 进程
        if self.browser_supervisor:
            try:
                await self.browser_supervisor.stop()
            except Exception as e:
                logger.warning(f"[Browser] 关闭浏览器失败: {e}")

        # 7) 停止记忆外部 API 服务（v5.10.0）
        if self._memory_api_server:
            try:
                await self._memory_api_server.stop()
            except Exception as e:
                logger.warning(f"[MemoryAPI] 停止失败: {_safe_error_msg(e)}")
            self._memory_api_server = None

        # 8) 等待被取消的任务真正结束，避免 "Task was destroyed" 警告
        pending = [t for t in bg_snapshot if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        logger.info("[Main] 插件已卸载")

    # ==================== 图片格式转换 & 文本提取 ====================

    def _convert_image(self, image_path: str) -> str:
        """将图片转换为配置的输出格式，返回转换后的路径。"""
        if not image_path or not os.path.exists(image_path):
            return image_path
        try:
            fmt = get_format_from_config(self.config)
            return convert_image_format(image_path, fmt, quality=80)
        except Exception as e:
            logger.warning(f"[ImageConvert] 转换失败，保留原文件: {e}")
            return image_path

    async def _extract_page_text(self, page) -> str:
        """从 Playwright Page 中提取纯文本内容。"""
        try:
            text = await page.evaluate("document.body.innerText")
            return text or "(页面无文本内容)"
        except Exception as e:
            return f"(提取文本失败: {e})"

    # ==================== 核心辅助方法 ====================
    async def _get_client(self, event: AstrMessageEvent = None):
        if event:
            client = getattr(event, 'bot', None)
            if client and hasattr(client, 'call_action'):
                self._client = client
                return client
        if self._client and hasattr(self._client, 'call_action'):
            return self._client
        try:
            pm = self.context.platform_manager
            if hasattr(pm, 'get_insts'):
                platforms = pm.get_insts()
            else:
                platforms = pm._platforms.values() if hasattr(pm, '_platforms') else []
            for platform in platforms:
                if hasattr(platform, 'get_client'):
                    client = platform.get_client()
                    if client and hasattr(client, 'call_action'):
                        self._client = client
                        return client
                elif hasattr(platform, 'client') and hasattr(platform.client, 'call_action'):
                    self._client = platform.client
                    return platform.client
        except Exception as e:
            logger.debug(f"从 platform_manager 获取 client 失败: {e}")
        return None

    async def _call(self, client, action: str, timeout: float = None, **params):
        """统一的 NapCat API 调用封装：强制超时，避免 NapCat 无响应导致永久挂起。

        - 若调用方已显式传 timeout，则沿用该值
        - 未传时使用 client_timeout（默认 30 秒）
        """
        if timeout is None:
            timeout = params.pop("timeout", None)
        if timeout is None:
            try:
                timeout = float(self.config.get("client_timeout", 30))
            except (TypeError, ValueError):
                timeout = 30.0
        timeout = max(float(timeout), 1.0)
        return await asyncio.wait_for(
            client.call_action(action, **params), timeout=timeout
        )

    async def _call_checked(self, client, action: str, timeout: float = None, **params) -> Tuple[bool, Any, str]:
        """带返回体校验的 NapCat 调用：返回 (是否成功, 原始数据, 失败原因)。

        NapCat 在部分失败场景下**不抛异常、也不返回非 200**，而是回
        ``{"status": "failed", "retcode": 200, "message": "点赞失败 今日同一好友点赞数已达上限"}``。
        只靠 try/except 会把这类失败当成成功上报（issue #15 的根因）。
        本方法统一解析返回体的 status/retcode，无返回体或非 dict 时按成功处理
        （保持对第三方适配器的兼容）。
        """
        raw = await self._call(client, action, timeout=timeout, **params)
        ok, reason = self._inspect_action_result(raw)
        return ok, raw, reason

    @staticmethod
    def _inspect_action_result(raw: Any) -> Tuple[bool, str]:
        """判断 NapCat 返回体是否表示成功，失败时给出原因文案。"""
        if not isinstance(raw, dict):
            return True, ""
        status = str(raw.get("status", "") or "").lower()
        if status in ("failed", "fail", "error"):
            msg = str(raw.get("message") or raw.get("wording") or "").strip()
            return False, msg or "接口返回失败"
        retcode = raw.get("retcode")
        if retcode is not None:
            try:
                if int(retcode) not in (0, 1, 100):
                    msg = str(raw.get("message") or raw.get("wording") or "").strip()
                    return False, msg or f"接口返回 retcode={retcode}"
            except (TypeError, ValueError):
                pass
        # data 为 null 且带 wording 时通常是失败（部分 NapCat 版本不回 status）
        if raw.get("data", "") is None and status not in ("ok", "async"):
            wording = str(raw.get("wording") or "").strip()
            if wording:
                return False, wording
        return True, ""

    async def _update_contacts_cache(self, client):
        # 先判断是否需要刷新，避免在持锁期间做网络 IO
        now = time.time()
        if now - self._cache_time < self._cache_expire and (self._groups_cache or self._friends_cache):
            return
        # 网络请求放在锁外，避免 NapCat 卡顿导致锁长期占用
        groups, friends = [], []
        try:
            groups_result = await self._call(client, 'get_group_list')
            groups = groups_result if isinstance(groups_result, list) else groups_result.get('data', [])
        except Exception as e:
            logger.debug(f"[ContactsCache] get_group_list 失败: {e}")
        try:
            friends_result = await self._call(client, 'get_friend_list')
            friends = friends_result if isinstance(friends_result, list) else friends_result.get('data', [])
        except Exception as e:
            logger.debug(f"[ContactsCache] get_friend_list 失败: {e}")
        async with self._cache_lock:
            self._groups_cache = groups
            self._friends_cache = friends
            self._cache_time = time.time()

    def _validate_target_id(self, target_id: str) -> Tuple[bool, str]:
        target_id = str(target_id).strip()
        if not target_id:
            return False, "目标ID不能为空"
        if not target_id.isdigit():
            return False, "目标ID必须是纯数字"
        return True, target_id

    def _parse_time(self, time_str: str) -> Optional[datetime]:
        time_str = time_str.strip()
        now = datetime.now()
        daily_match = re.match(r'每天的(\d{1,2}):(\d{2})', time_str)
        if daily_match:
            hour, minute = int(daily_match.group(1)), int(daily_match.group(2))
            # 修复：超范围时间（如 每天的25:70）此前 replace(hour=25) 抛未捕获 ValueError，先校验
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return None
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return target
        formats = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M", "%H:%M"]
        for fmt in formats:
            try:
                parsed = datetime.strptime(time_str, fmt)
                if fmt == "%H:%M":
                    parsed = parsed.replace(year=now.year, month=now.month, day=now.day)
                    if parsed <= now:
                        parsed += timedelta(days=1)
                elif fmt == "%m-%d %H:%M":
                    parsed = parsed.replace(year=now.year)
                    if parsed <= now:
                        parsed = parsed.replace(year=now.year + 1)
                return parsed
            except:
                continue
        return None

    async def _execute_scheduled_task(self, task_id: str, delay_seconds: float):
        task = self.scheduled_tasks.get(task_id)
        try:
            await asyncio.sleep(delay_seconds)
            task = self.scheduled_tasks.get(task_id)
            if not task or task.cancelled:
                return
            client = self._client or await self._get_client()
            if not client:
                logger.warning(f"[定时消息] 任务 {task_id} 执行时无法获取 client，跳过")
                return
            if task.chat_type == "group":
                await self._call(client, 'send_group_msg', group_id=int(task.target_id), message=task.message)
            else:
                await self._call(client, 'send_private_msg', user_id=int(task.target_id), message=task.message)
            task.completed = True
        except asyncio.CancelledError:
            # 被取消：不标记完成，交由 cancel 流程清理
            raise
        except Exception as e:
            logger.error(f"定时任务执行失败: {e}")
        finally:
            if task_id in self.scheduled_tasks:
                del self.scheduled_tasks[task_id]
            if task_id in self.running_tasks:
                del self.running_tasks[task_id]
            # 完成后从持久化存储中移除（一次性任务）
            try:
                await self.db_manager.delete_scheduled_task(task_id)
            except Exception as e:
                logger.debug(f"[定时消息] 清理持久化记录失败: {e}")

    async def _restore_scheduled_tasks(self):
        """插件启动时恢复未执行的定时消息。"""
        try:
            records = await self.db_manager.load_scheduled_tasks()
        except Exception as e:
            logger.error(f"[定时消息] 读取持久化任务失败: {e}")
            return
        if not records:
            return
        now = datetime.now()
        restored = 0
        for rec in records:
            try:
                task = ScheduledTask.from_dict(rec)
            except (ValueError, TypeError) as e:
                logger.warning(f"[定时消息] 记录格式错误已跳过: {e}")
                try:
                    await self.db_manager.delete_scheduled_task(rec.get("task_id", ""))
                except Exception:
                    pass
                continue
            if task.completed or task.cancelled:
                continue
            # 已过期较久的任务不再补发（超过 5 分钟），直接清理
            delay = (task.send_time - now).total_seconds()
            if delay < -300:
                logger.warning(f"[定时消息] 任务 {task.task_id} 已过期，跳过")
                await self.db_manager.delete_scheduled_task(task.task_id)
                continue
            self.scheduled_tasks[task.task_id] = task
            coro = self._execute_scheduled_task(task.task_id, max(delay, 0))
            self.running_tasks[task.task_id] = self._create_bg_task(
                coro, f"scheduled_{task.task_id}"
            )
            restored += 1
        if restored:
            logger.info(f"[定时消息] 已恢复 {restored} 个未执行的定时消息任务")

    async def _get_group_member_role(self, group_id: str, user_id: str) -> str:
        """查询群成员角色。带 60 秒缓存，避免权限校验反复打 NapCat API。"""
        cache_key = f"{group_id}:{user_id}"
        cached = self._role_cache.get(cache_key)
        if cached is not None and time.time() - cached[0] < 60:
            return cached[1]

        client = await self._get_client()
        if not client:
            return "unknown"
        try:
            info = await self._call(client, 'get_group_member_info',
                                    group_id=int(group_id), user_id=int(user_id),
                                    no_cache=False)
            role = info.get('role', 'member')
            if role == 'owner':
                result = '群主'
            elif role == 'admin':
                result = '管理员'
            else:
                result = '成员'
            self._role_cache[cache_key] = (time.time(), result)
            # 简单的缓存清理，避免无限增长
            if len(self._role_cache) > 500:
                cutoff = time.time() - 60
                self._role_cache = {k: v for k, v in self._role_cache.items()
                                    if v[0] > cutoff}
            return result
        except Exception as e:
            logger.debug(f"获取群成员角色失败: {e}")
            return "unknown"

    async def _get_ai_characters_raw(self, event: AstrMessageEvent, group_id: str) -> list:
        cache_key = f"ai_characters_{group_id}"
        if cache_key in self._ai_characters_cache:
            cached_time, cached_data = self._ai_characters_cache[cache_key]
            if time.time() - cached_time < 600:
                return cached_data
        client = await self._get_client(event)
        if not client:
            return []
        try:
            response = await self._call(client, 'get_ai_characters', group_id=group_id, chat_type=1, timeout=8)
            if isinstance(response, dict) and response.get("status") == "ok":
                data = response.get("data", [])
            elif isinstance(response, list):
                data = response
            else:
                data = []
            self._ai_characters_cache[cache_key] = (time.time(), data)
            return data
        except Exception as e:
            logger.error(f"[AI声聊] 获取角色列表失败: {e}")
            return []

    async def _get_character_id_by_name_or_id(self, event: AstrMessageEvent, group_id: str, identifier: str) -> Optional[str]:
        if not identifier:
            return None
        data = await self._get_ai_characters_raw(event, group_id)
        for cat in data:
            if not isinstance(cat, dict):
                continue
            for char in cat.get("characters", []):
                if str(char.get("character_id")) == identifier or char.get("character_name") == identifier:
                    return str(char.get("character_id"))
        return None

    async def _get_image_file_from_event(self, event: AiocqhttpMessageEvent) -> Optional[str]:
        chain = event.get_messages()
        if not chain:
            return None
        if isinstance(chain[0], Reply):
            reply_chain = chain[0].chain
            if reply_chain:
                for seg in reply_chain:
                    if isinstance(seg, Image):
                        return seg.file or seg.url or seg.path
        for seg in chain:
            if isinstance(seg, Image):
                return seg.file or seg.url or seg.path
        raw = event.message_obj.raw_message
        if hasattr(raw, 'image') and raw.image:
            return raw.image
        return None

    def _allowed_file_roots(self) -> tuple:
        """返回允许访问的文件根目录（realpath 形式）。"""
        roots = [os.path.realpath(self.workspace_dir)]
        try:
            roots.append(os.path.realpath(os.path.join(self.data_dir, "screenshot_cache")))
        except Exception:
            pass
        # AstrBot 会把用户消息里的图片/文件下载到 data/temp（如 media_image_*.jpg）。
        # 用户「发图 + 让 AI 发到空间」时，AI 拿到的就是该目录的绝对路径，
        # 必须放行 —— 否则被本函数拒绝，AI 只能绕道把图重存一份（线上实测踩过，
        # 白白多花 3 轮工具调用）。该目录是机器人自己收到的媒体，不构成越权读取。
        try:
            roots.append(os.path.realpath(os.path.join(get_astrbot_data_path(), "temp")))
        except Exception:
            pass
        if self.flash_transfer_dir:
            try:
                roots.append(os.path.realpath(self.flash_transfer_dir))
            except Exception:
                pass
        return tuple(roots)

    def _safe_resolve_path(self, filename: str, must_exist: bool = True) -> Optional[str]:
        """把用户传入的文件名解析为受限路径。

        规则：
        - 相对路径：仅允许在工作区内（含 screenshot_cache / 闪传目录）
        - 绝对路径：仅允许落在允许的根目录内（用 realpath 防软链接穿透）
        - 拒绝 `..`、软链接穿透、Windows 反斜杠等穿越手法

        返回绝对路径；不合规或不存在时返回 None。
        """
        if not filename:
            return None
        raw = str(filename).strip().replace("\\", "/")
        if not raw:
            return None

        roots = self._allowed_file_roots()

        if os.path.isabs(raw):
            # Windows 盘符形式在 Linux 下不视为绝对路径，这里额外兜底
            candidate = raw
        else:
            base = os.path.basename(raw)
            candidate = os.path.join(self.workspace_dir, base)
            if not os.path.exists(candidate):
                alt = os.path.join(self.data_dir, "screenshot_cache", base)
                if os.path.isfile(alt):
                    candidate = alt

        try:
            real = os.path.realpath(candidate)
        except Exception:
            return None

        # 必须以允许的根目录开头（加分隔符避免 /workspace2 命中 /workspace）
        if not any(real == r or real.startswith(r + os.sep) for r in roots):
            logger.warning(f"[QZoneTools] 路径越界已拒绝: {real}")
            return None

        if must_exist and not os.path.exists(real):
            return None
        return real

    async def _resolve_image_file(self, file: str) -> Optional[str]:
        """将图片文件转为 base64:// 格式，用于跨容器传递。安全限制: 仅允许工作区目录和 /tmp。"""
        if not file:
            return None
        if file.startswith("base64://") or file.startswith("http://") or file.startswith("https://"):
            return file
        if os.path.isfile(file):
            # 路径安全检查
            if self.resolve_image_restricted:
                real_path = os.path.realpath(file)
                allowed_prefixes = [os.path.realpath(self.workspace_dir)]
                # 修复：flash_transfer_dir 可能为 None，realpath(None) 会抛 TypeError，先判空
                if self.flash_transfer_dir:
                    allowed_prefixes.append(os.path.realpath(self.flash_transfer_dir))
                allowed_prefixes.append(os.path.realpath(os.path.join(get_astrbot_data_path(), "temp")))
                allowed_prefixes.append("/tmp")
                # 修复：前缀比较加分隔符，避免 /tmp 命中 /tmpxxx 之类前缀碰撞
                if not any(real_path == p or real_path.startswith(p + os.sep) for p in allowed_prefixes):
                    logger.warning(f"[QZoneTools] 路径拒绝 (安全限制): {real_path}")
                    return None
            try:
                with open(file, 'rb') as f:
                    data = f.read()
                import base64
                encoded = base64.b64encode(data).decode('ascii')
                logger.info(f"[QZoneTools] 已转为base64 (源: {os.path.basename(file)})")
                return "base64://" + encoded
            except Exception as e:
                logger.error(f"[QZoneTools] 读取图片文件失败: {_safe_error_msg(e)}")
                return None
        return file

    # ==================== 具体工具实现函数 ====================
    async def add_memory(self, event: AstrMessageEvent, content: str, tags: str = "", importance: int = 5) -> dict:
        if not content or content.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供记忆内容。"}
        user_id = event.get_sender_id()
        tags_list = [t.strip() for t in tags.split(",")] if tags else []
        importance = max(1, min(10, importance))
        memory_id = await self.memory_manager.add_memory(user_id, content, tags_list, importance)
        msg = f"✅ 记忆已保存\nID: {memory_id}\n内容: {content[:50]}{'...' if len(content)>50 else ''}"
        return {"status": "success", "message": msg}

    async def search_memories(self, event: AstrMessageEvent, keyword: str = "", user_specific: bool = True, limit: int = 10) -> dict:
        user_id = event.get_sender_id() if user_specific else None
        limit = min(limit, 20)
        memories = await self.memory_manager.get_memories(user_id=user_id, keyword=keyword if keyword else None, limit=limit)
        if not memories:
            if keyword:
                return {"status": "success", "message": f"📭 未找到包含「{keyword}」的记忆"}
            return {"status": "success", "message": "📭 暂无记忆"}
        lines = [f"📚 找到 {len(memories)} 条记忆："]
        for i, m in enumerate(memories, 1):
            tags_str = f"[{', '.join(m.get('tags', []))}]" if m.get('tags') else ""
            content = m.get('content', '')[:40] + ('...' if len(m.get('content',''))>40 else '')
            lines.append(f"{i}. [{m['id']}] {content} (重要度:{m.get('importance',5)}) {tags_str} - {m.get('updated_at','')[:10]}")
        msg = "\n".join(lines)
        return {"status": "success", "message": msg}

    async def update_memory(self, event: AstrMessageEvent, memory_id: str, content: str = None, tags: str = None, importance: int = None) -> dict:
        if not memory_id or memory_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供要更新的记忆ID。"}
        existing = await self.memory_manager.get_memory_by_id(memory_id)
        if not existing:
            return {"status": "error", "message": f"❌ 未找到记忆ID: {memory_id}"}
        tags_list = [t.strip() for t in tags.split(",")] if tags is not None else None
        success = await self.memory_manager.update_memory(memory_id, content, tags_list, importance)
        if success:
            return {"status": "success", "message": f"✅ 记忆已更新\nID: {memory_id}"}
        else:
            return {"status": "error", "message": "❌ 更新失败"}

    async def delete_memory(self, event: AstrMessageEvent, memory_id: str) -> dict:
        if not memory_id or memory_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供要删除的记忆ID。"}
        existing = await self.memory_manager.get_memory_by_id(memory_id)
        if not existing:
            return {"status": "error", "message": f"❌ 未找到记忆ID: {memory_id}"}
        success = await self.memory_manager.delete_memory(memory_id)
        if success:
            return {"status": "success", "message": f"🗑️ 记忆已删除\nID: {memory_id}"}
        else:
            return {"status": "error", "message": "❌ 删除失败"}

    async def get_memory_detail(self, event: AstrMessageEvent, memory_id: str) -> dict:
        if not memory_id or memory_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供记忆ID。"}
        m = await self.memory_manager.get_memory_by_id(memory_id)
        if not m:
            return {"status": "error", "message": f"❌ 未找到记忆ID: {memory_id}"}
        lines = [
            f"📋 记忆详情",
            f"ID: {m['id']}",
            f"用户: {m['user_id']}",
            f"内容: {m['content']}",
            f"标签: {', '.join(m.get('tags', [])) or '无'}",
            f"重要度: {m.get('importance',5)}/10",
            f"创建: {m.get('created_at')}",
            f"更新: {m.get('updated_at')}"
        ]
        msg = "\n".join(lines)
        return {"status": "success", "message": msg}

    async def send_message_tool(self, event: AstrMessageEvent, target_id: str, message: str, chat_type: str = "auto") -> dict:
        if not target_id or target_id.strip() == "" or not message or message.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供目标ID和消息内容。"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        is_valid, result = self._validate_target_id(target_id)
        if not is_valid:
            return {"status": "error", "message": f"参数错误: {result}"}
        if chat_type == "auto":
            await self._update_contacts_cache(client)
            is_group = any(str(g.get('group_id')) == target_id for g in self._groups_cache)
            chat_type = "group" if is_group else "private"
        try:
            if chat_type == "group":
                await self._call(client, 'send_group_msg', group_id=int(target_id), message=message)
            else:
                await self._call(client, 'send_private_msg', user_id=int(target_id), message=message)
            return {"status": "success", "message": f"✅ 已发送消息到 {target_id}"}
        except Exception as e:
            return {"status": "error", "message": f"发送失败: {_safe_error_msg(e)}"}

    async def schedule_message(self, event: AstrMessageEvent, target_id: str, message: str, send_time: str, chat_type: str = "group") -> dict:
        if not target_id or target_id.strip() == "" or not message or message.strip() == "" or not send_time or send_time.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供目标ID、消息内容和发送时间。"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        is_valid, result = self._validate_target_id(target_id)
        if not is_valid:
            return {"status": "error", "message": f"参数错误: {result}"}
        parsed_time = self._parse_time(send_time)
        if not parsed_time:
            return {"status": "error", "message": "错误：无法理解时间格式，请使用如 明天08:00、2026-01-01 12:00、每天的08:00"}
        if parsed_time <= datetime.now():
            return {"status": "error", "message": "错误：指定的时间已经过去"}
        task_id = str(uuid.uuid4())[:8]
        task = ScheduledTask(task_id=task_id, target_id=target_id, message=message, send_time=parsed_time, chat_type=chat_type)
        self.scheduled_tasks[task_id] = task
        try:
            await self.db_manager.save_scheduled_task(task.to_dict())
        except Exception as e:
            logger.error(f"[定时消息] 持久化失败（任务仅存于内存）: {e}")
        delay_seconds = (parsed_time - datetime.now()).total_seconds()
        asyncio_task = asyncio.create_task(self._execute_scheduled_task(task_id, delay_seconds))
        self.running_tasks[task_id] = asyncio_task
        msg = f"✅ 定时任务已创建\n任务ID: {task_id}\n时间: {parsed_time.strftime('%Y-%m-%d %H:%M:%S')}\n💾 已持久化，重启后自动恢复"
        return {"status": "success", "message": msg}

    async def cancel_scheduled_message(self, event: AstrMessageEvent, task_id: str) -> dict:
        if not task_id or task_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供任务ID。"}
        if task_id not in self.scheduled_tasks:
            return {"status": "error", "message": f"错误：未找到任务 {task_id}"}
        task = self.scheduled_tasks[task_id]
        task.cancelled = True
        if task_id in self.running_tasks:
            self.running_tasks[task_id].cancel()
            del self.running_tasks[task_id]
        if task_id in self.scheduled_tasks:
            del self.scheduled_tasks[task_id]
        try:
            await self.db_manager.delete_scheduled_task(task_id)
        except Exception as e:
            logger.debug(f"[定时消息] 清理持久化记录失败: {e}")
        return {"status": "success", "message": f"✅ 已取消任务 {task_id}"}

    async def list_scheduled_messages(self, event: AstrMessageEvent, show_all: bool = False) -> dict:
        tasks = list(self.scheduled_tasks.values()) if show_all else [t for t in self.scheduled_tasks.values() if not t.cancelled and not t.completed]
        if not tasks:
            return {"status": "success", "message": "当前没有定时消息任务"}
        lines = [f"📋 定时消息任务列表（{len(tasks)}个）"]
        for t in sorted(tasks, key=lambda x: x.send_time):
            status = "✅" if t.completed else "❌" if t.cancelled else "⏳"
            lines.append(f"{status} [{t.task_id}] {t.send_time.strftime('%m-%d %H:%M')} -> {t.target_id}")
        msg = "\n".join(lines)
        return {"status": "success", "message": msg}

    MAX_QZONE_IMAGES = 9  # QQ 空间说说图片上限

    async def _load_image_bytes(self, ref: str) -> Optional[bytes]:
        """把图片引用读成字节流。

        支持：工作区文件名 / 绝对路径（受安全限制）、base64:// 内联、http(s) 链接。
        读取失败返回 None。
        """
        if not ref or not str(ref).strip():
            return None
        import base64 as _b64
        ref = str(ref).strip()
        try:
            if ref.startswith("base64://"):
                return _b64.b64decode(ref[len("base64://"):])
            if ref.startswith("http://") or ref.startswith("https://"):
                from urllib.parse import urlparse
                _blocked = (list(DEFAULT_SSRF_BLACKLIST)
                            + list(self.ssrf_blocked_urls)
                            + list(self.ssrf_custom_blocked_ranges))
                _host = urlparse(ref).hostname or ""
                _reason = await _resolve_and_check_host(_host, _blocked) if _host else None
                if _reason:
                    logger.warning(f"[QZoneTools] 说说图片链接被 SSRF 拦截: {_reason}")
                    return None
                async with aiohttp.ClientSession() as sess:
                    # 修复：allow_redirects=False（302 可绕过上方 SSRF 校验），
                    # 并用 iter_chunked 边下边计数，超 15MB 立即中止
                    # （对齐同文件 _download_to_file 的防绕过写法）
                    async with sess.get(ref, timeout=30, allow_redirects=False) as resp:
                        if resp.status != 200:
                            return None
                        data = bytearray()
                        async for chunk in resp.content.iter_chunked(65536):
                            data.extend(chunk)
                            if len(data) > 15 * 1024 * 1024:  # 单张 15MB 上限
                                logger.warning("[QZoneTools] 发说说图片过大已跳过")
                                return None
                        return bytes(data)
            # 本地文件：先尝试受限解析，再回退到已解析的绝对路径
            real = self._safe_resolve_path(ref)
            if not real:
                resolved = await self._resolve_image_file(ref)
                if resolved and resolved.startswith("base64://"):
                    return _b64.b64decode(resolved[len("base64://"):])
                return None
            with open(real, "rb") as f:
                data = f.read()
            if len(data) > 15 * 1024 * 1024:
                logger.warning("[QZoneTools] 发说说图片过大已跳过")
                return None
            return data
        except Exception as e:
            logger.error(f"[QZoneTools] 读取发说说图片失败({ref}): {_safe_error_msg(e)}")
            return None

    async def _collect_qzone_images(self, event: AstrMessageEvent, images) -> Tuple[list, list]:
        """收集并读取图片，返回 (字节列表, 失败引用列表)。"""
        refs: list = []
        if isinstance(images, str):
            # 兼容 LLM 传逗号分隔字符串或单个 URL
            refs = [s.strip() for s in re.split(r"[,\n]", images) if s.strip()]
        elif isinstance(images, (list, tuple)):
            refs = [str(i).strip() for i in images if str(i).strip()]
        elif images:
            refs = [str(images).strip()]
        # 引用消息里的图片：LLM 未显式给图时尝试取当前消息的图片
        if not refs:
            try:
                for comp in event.get_messages():
                    if isinstance(comp, Image) and getattr(comp, "url", None):
                        refs.append(comp.url)
            except Exception:
                pass
        refs = refs[: self.MAX_QZONE_IMAGES]
        blobs, failed = [], []
        for ref in refs:
            blob = await self._load_image_bytes(ref)
            if blob:
                blobs.append(blob)
            else:
                failed.append(ref)
        return blobs, failed

    async def publish_qzone(self, event: AstrMessageEvent, content: str, images=None) -> dict:
        images = images or []
        if (not content or content.strip() == "") and not images:
            return {"status": "error", "message": "❌ 参数缺失：请提供说说内容或图片。"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        success = await self.session.initialize(client)
        if not success:
            return {"status": "error", "message": "错误：无法初始化QQ空间，请检查网络或重新登录"}
        blobs, failed = await self._collect_qzone_images(event, images)
        if failed and not blobs:
            return {"status": "error", "message": f"❌ 图片读取失败：{', '.join(failed[:3])}。请确认文件在工作区内或提供有效链接。"}
        result = await self.qzone.publish_post(content or "", images=blobs)
        if result.get('success'):
            msg = result['msg']
            if failed:
                msg += f"\n⚠️ 有 {len(failed)} 张图片未能读取已跳过：{', '.join(failed[:3])}"
            return {"status": "success", "message": msg}
        else:
            # 带图失败时降级为纯文本，避免整条说说发不出去
            if blobs:
                fallback = await self.qzone.publish_post(content or "")
                if fallback.get('success'):
                    return {
                        "status": "success",
                        "message": f"⚠️ 带图发表失败（{result['msg'][:120]}），已改为纯文本发送成功。",
                    }
            return {"status": "error", "message": result['msg']}

    async def send_poke(self, event: AstrMessageEvent, target_qq: str, chat_type: str = "auto") -> dict:
        if not target_qq or target_qq.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供目标QQ号。"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        is_valid, result = self._validate_target_id(target_qq)
        if not is_valid:
            return {"status": "error", "message": f"参数错误: {result}"}
        if chat_type == "auto":
            chat_type = "private" if event.is_private_chat() else "group"
        try:
            if chat_type == "private":
                await self._call(client, 'friend_poke', user_id=int(target_qq))
            else:
                group_id = event.get_group_id()
                if not group_id:
                    return {"status": "error", "message": "错误：无法获取群号"}
                await self._call(client, 'group_poke', group_id=int(group_id), user_id=int(target_qq))
            return {"status": "success", "message": f"✅ 已戳一戳 {target_qq}"}
        except Exception as e:
            return {"status": "error", "message": f"发送失败: {_safe_error_msg(e)}"}

    async def update_qq_status(self, event: AstrMessageEvent, status: str, duration_minutes: int, delay_minutes: int = 0) -> dict:
        if not status or status.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供状态码。"}
        if duration_minutes is None:
            return {"status": "error", "message": "❌ 参数缺失：请提供持续时间（分钟）。"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        if duration_minutes < 1:
            duration_minutes = 1
        result = await self.status_manager.set_status(client, status, duration_minutes, delay_minutes)
        if result.get('success'):
            return {"status": "success", "message": result['msg']}
        else:
            return {"status": "error", "message": result['msg']}

    async def get_qq_status(self, event: AstrMessageEvent) -> dict:
        return {"status": "success", "message": self.status_manager.get_current_status_desc()}

    async def get_fun_status_list(self, event: AstrMessageEvent) -> dict:
        return {"status": "success", "message": "娱乐状态：listening(听歌中), sleeping(睡觉中), studying(学习中)"}

    async def create_scheduled_command(self, event: AstrMessageEvent, command_type: str, execute_time: str, params: str, recurrence: str = "once") -> dict:
        if not command_type or command_type.strip() == "" or not execute_time or execute_time.strip() == "" or not params or params.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供指令类型、执行时间和参数。"}
        parsed_time = self._parse_time(execute_time)
        if not parsed_time:
            return {"status": "error", "message": "错误：无法理解时间格式"}
        if parsed_time <= datetime.now():
            return {"status": "error", "message": "❌ 执行时间不能早于当前时间"}
        try:
            params_dict = json.loads(params)
        except json.JSONDecodeError:
            return {"status": "error", "message": "错误：params必须是有效JSON字符串"}
        valid_types = ["qzone_post", "status_change", "llm_remind"]
        if command_type not in valid_types:
            return {"status": "error", "message": f"错误：无效类型，可选: {', '.join(valid_types)}"}
        session_info = None
        if command_type == "llm_remind":
            session_info = {
                'unified_msg_origin': event.unified_msg_origin,
                'platform_name': event.get_platform_name(),
                'sender_id': event.get_sender_id(),
                'sender_name': event.get_sender_name()
            }
        task_id = str(uuid.uuid4())[:8]
        success = await self.db_manager.save_scheduled_command(task_id, command_type, params_dict, parsed_time, recurrence, session_info)
        if success:
            return {"status": "success", "message": f"✅ 定时指令已创建\n任务ID: {task_id}\n此指令持久化存储，重启后仍会执行。"}
        else:
            return {"status": "error", "message": "❌ 保存失败"}

    async def list_scheduled_commands(self, event: AstrMessageEvent, include_executed: bool = False) -> dict:
        commands = await self.db_manager.get_all_commands(include_executed)
        if not commands:
            return {"status": "success", "message": "当前没有定时指令任务"}
        lines = [f"📋 定时指令列表（{len(commands)}条）"]
        for cmd in commands[:15]:
            status_map = {0: "⏳", 1: "✅", 2: "❌", -1: "⚠️"}
            status = status_map.get(cmd.get('executed'), "❓")
            time_str = datetime.fromisoformat(cmd['execute_time']).strftime("%m-%d %H:%M")
            lines.append(f"{status} [{cmd['id']}] {cmd['command_type']} {time_str}")
        msg = "\n".join(lines)
        return {"status": "success", "message": msg}

    async def cancel_scheduled_command(self, event: AstrMessageEvent, task_id: str) -> dict:
        if not task_id or task_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供要取消的任务ID。"}
        await self.db_manager.cancel_command(task_id)
        self.command_executor.cancel_task(task_id)
        return {"status": "success", "message": f"✅ 已取消指令 {task_id}"}

    async def delete_scheduled_command(self, event: AstrMessageEvent, task_id: str) -> dict:
        if not task_id or task_id.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供要删除的任务ID。"}
        await self.db_manager.delete_command(task_id)
        self.command_executor.cancel_task(task_id)
        return {"status": "success", "message": f"✅ 已删除指令 {task_id}"}

    async def recall_by_reply(self, event: AiocqhttpMessageEvent, message_id: str = None) -> dict:
        # 优先使用传入的 message_id
        if message_id and message_id.strip():
            msg_id = message_id.strip()
            if not msg_id.isdigit():
                return {"status": "error", "message": "❌ 消息ID无效，必须是数字"}
            # 尝试获取 group_id（群聊场景）
            group_id = event.get_group_id()
            try:
                if group_id:
                    await event.bot.delete_msg(message_id=int(msg_id), group_id=int(group_id))
                else:
                    # 私聊场景，不传 group_id
                    await event.bot.delete_msg(message_id=int(msg_id))
                return {"status": "success", "message": f"✅ 撤回成功\n• 消息ID: {msg_id}"}
            except Exception as e:
                return {"status": "error", "message": f"❌ 撤回失败: {_safe_error_msg(e)}"}
        # 回退到引用消息模式
        chain = event.get_messages()
        if not chain or len(chain)==0 or not isinstance(chain[0], Reply):
            return {"status": "error", "message": "❌ 请提供要撤回的消息ID，或引用要撤回的消息"}
        msg_id = str(chain[0].id)
        if not msg_id.isdigit():
            return {"status": "error", "message": "❌ 引用的消息ID无效"}
        group_id = event.get_group_id()
        try:
            if group_id:
                await event.bot.delete_msg(message_id=int(msg_id), group_id=int(group_id))
            else:
                await event.bot.delete_msg(message_id=int(msg_id))
            return {"status": "success", "message": f"✅ 撤回成功\n• 消息ID: {msg_id}"}
        except Exception as e:
            return {"status": "error", "message": f"❌ 撤回失败: {_safe_error_msg(e)}"}

    async def send_qq_email_tool(self, event: AstrMessageEvent, to: str, subject: str, content: str, nickname: str = "") -> dict:
        if not to or to.strip() == "" or not subject or subject.strip() == "" or not content or content.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供收件人、主题和内容。"}
        result = await self.email_sender.send_email(to, subject, content, nickname)
        if result.get('success'):
            return {"status": "success", "message": result['msg']}
        else:
            return {"status": "error", "message": result['msg']}

    async def get_user_group_role(self, event: AiocqhttpMessageEvent, group_id: str, user_id: str) -> dict:
        if not group_id or not group_id.strip() or not user_id or not user_id.strip():
            return {"status": "error", "message": "❌ 参数缺失：请提供群号和用户QQ号。"}
        if not group_id.isdigit() or not user_id.isdigit():
            return {"status": "error", "message": "❌ 群号和用户QQ号必须为纯数字"}
        role = await self._get_group_member_role(group_id, user_id)
        if role == "unknown":
            return {"status": "error", "message": f"无法查询用户 {user_id} 在群 {group_id} 的身份，请确认机器人是否在群内且有权限。"}
        return {"status": "success", "message": f"用户 {user_id} 在群 {group_id} 中的身份是：{role}"}

    async def set_essence_msg(self, event: AiocqhttpMessageEvent) -> dict:
        first_seg = event.get_messages()[0]
        if isinstance(first_seg, Reply):
            try:
                await event.bot.set_essence_msg(message_id=int(first_seg.id))
                msg = f"已将消息 {first_seg.id} 添加到群精华"
                return {"status": "success", "message": msg}
            except Exception as e:
                return {"status": "error", "message": f"设置精华失败: {_safe_error_msg(e)}"}
        else:
            return {"status": "error", "message": "请引用要设置为精华的消息"}

    async def delete_essence_msg(self, event: AiocqhttpMessageEvent) -> dict:
        first_seg = event.get_messages()[0]
        if isinstance(first_seg, Reply):
            try:
                await event.bot.delete_essence_msg(message_id=int(first_seg.id))
                msg = f"已将消息 {first_seg.id} 移出群精华"
                return {"status": "success", "message": msg}
            except Exception as e:
                return {"status": "error", "message": f"取消精华失败: {_safe_error_msg(e)}"}
        else:
            return {"status": "error", "message": "请引用要取消精华的消息"}

    async def set_group_ban(self, event: AiocqhttpMessageEvent, user_id: str, duration: int) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot.set_group_ban(group_id=int(group_id), user_id=int(user_id), duration=duration)
            if duration == 0:
                msg = f"已解禁用户 {user_id}"
            else:
                minutes = duration // 60
                msg = f"已禁言用户 {user_id}，时长 {minutes} 分钟"
            return {"status": "success", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"禁言操作失败: {_safe_error_msg(e)}"}

    async def set_group_kick(self, event: AiocqhttpMessageEvent, user_id: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        if not self.config.get("kick_enabled", True):
            return {"status": "error", "message": "❌ 踢人功能已被管理员禁用（kick_enabled=false）"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot.set_group_kick(group_id=int(group_id), user_id=int(user_id), reject_add_request=False)
            return {"status": "success", "message": f"已踢出用户 {user_id}"}
        except Exception as e:
            return {"status": "error", "message": f"踢人失败: {_safe_error_msg(e)}"}

    async def set_group_whole_ban(self, event: AiocqhttpMessageEvent, enable: bool) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot.set_group_whole_ban(group_id=int(group_id), enable=enable)
            action = "开启" if enable else "关闭"
            return {"status": "success", "message": f"已{action}全体禁言"}
        except Exception as e:
            return {"status": "error", "message": f"全体禁言操作失败: {_safe_error_msg(e)}"}

    async def set_group_card(self, event: AiocqhttpMessageEvent, user_id: str, card: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot.set_group_card(group_id=int(group_id), user_id=int(user_id), card=card)
            if card:
                msg = f"已将用户 {user_id} 的群昵称修改为：{card}"
            else:
                msg = f"已取消用户 {user_id} 的群昵称"
            return {"status": "success", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"修改群昵称失败: {_safe_error_msg(e)}"}

    async def send_group_notice(self, event: AiocqhttpMessageEvent, content: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot._send_group_notice(group_id=int(group_id), content=content)
            return {"status": "success", "message": f"群公告已发布：{content}"}
        except Exception as e:
            return {"status": "error", "message": f"发布公告失败: {_safe_error_msg(e)}"}

    async def delete_group_notice(self, event: AiocqhttpMessageEvent, notice_id: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            await event.bot._del_group_notice(group_id=int(group_id), notice_id=notice_id)
            return {"status": "success", "message": f"已撤回公告 {notice_id}"}
        except Exception as e:
            return {"status": "error", "message": f"撤回公告失败: {_safe_error_msg(e)}"}

    async def list_group_files(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            result = await event.bot.get_group_root_files(group_id=int(group_id))
            files = result.get('files', [])
            if not files:
                return {"status": "success", "message": f"群 {group_id} 根目录下没有文件"}
            lines = [f"群 {group_id} 根目录文件列表："]
            for f in files[:20]:
                name = f.get('file_name', '未知')
                size = f.get('file_size', 0)
                size_mb = size / (1024 * 1024)
                lines.append(f"  • {name} ({size_mb:.2f} MB) [file_id: {f.get('file_id', 'N/A')}]")
            if len(files) > 20:
                lines.append(f"  ... 共 {len(files)} 个文件，仅显示前20个")
            msg = "\n".join(lines)
            return {"status": "success", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"查询文件失败: {_safe_error_msg(e)}"}

    async def delete_group_file(self, event: AiocqhttpMessageEvent, file_id: str = None) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
            if not file_id:
                return {"status": "error", "message": "❌ 参数缺失：请提供 file_id"}
            await event.bot.delete_group_file(group_id=int(group_id), file_id=file_id)
            return {"status": "success", "message": f"✅ 已删除群文件 {file_id}"}
        except Exception as e:
            return {"status": "error", "message": f"删除文件失败: {_safe_error_msg(e)}"}

    async def get_group_members_info(self, event: AiocqhttpMessageEvent) -> dict:
        try:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "这不是群聊"}
            members = await event.bot.get_group_member_list(group_id=int(group_id))
            if not members:
                return {"status": "error", "message": "获取群成员信息失败"}
            processed = []
            for m in members:
                processed.append({
                    "user_id": str(m.get("user_id", "")),
                    "display_name": m.get("card") or m.get("nickname") or f"用户{m.get('user_id')}",
                    "username": m.get("nickname") or f"用户{m.get('user_id')}",
                    "role": m.get("role", "member")
                })
            result_json = json.dumps({
                "group_id": group_id,
                "member_count": len(processed),
                "members": processed
            }, ensure_ascii=False, indent=2)
            return {"status": "success", "message": result_json}
        except Exception as e:
            return {"status": "error", "message": f"获取成员信息失败: {_safe_error_msg(e)}"}

    async def set_group_admin(self, event: AiocqhttpMessageEvent, user_id: str, enable: bool) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'set_group_admin', group_id=int(group_id), user_id=int(user_id), enable=enable)
            action = "设置为管理员" if enable else "取消管理员"
            return {"status": "success", "message": f"✅ 已{action}用户 {user_id}"}
        except Exception as e:
            return {"status": "error", "message": f"操作失败: {_safe_error_msg(e)}"}

    async def set_group_name(self, event: AiocqhttpMessageEvent, group_name: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'set_group_name', group_id=int(group_id), group_name=group_name)
            return {"status": "success", "message": f"✅ 群名称已修改为：{group_name}"}
        except Exception as e:
            return {"status": "error", "message": f"操作失败: {_safe_error_msg(e)}"}

    async def get_group_notice_list(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, '_get_group_notice', group_id=int(group_id))
            notices = result.get('data', []) if isinstance(result, dict) else result
            if not notices:
                return {"status": "success", "message": "该群暂无公告"}
            lines = [f"📢 群公告列表（共{len(notices)}条）"]
            for n in notices[:10]:
                notice_id = n.get('notice_id', '')
                sender_id = n.get('sender_id', '')
                content = n.get('content', '')[:50]
                publish_time = n.get('publish_time', 0)
                time_str = datetime.fromtimestamp(publish_time).strftime('%Y-%m-%d %H:%M:%S') if publish_time else '未知'
                lines.append(f"• [{notice_id}] {content}... (发布者:{sender_id}, 时间:{time_str})")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取公告失败: {_safe_error_msg(e)}"}

    async def upload_group_file(self, event: AiocqhttpMessageEvent, file_path: str, file_name: str = "") -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        if not file_path or not os.path.exists(file_path):
            return {"status": "error", "message": f"文件不存在: {file_path}"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            name = file_name if file_name else os.path.basename(file_path)
            result = await self._call(client, 'upload_group_file', group_id=int(group_id), file=file_path, name=name)
            return {"status": "success", "message": f"✅ 文件上传成功，file_id: {result.get('file_id', '未知')}"}
        except Exception as e:
            return {"status": "error", "message": f"上传失败: {_safe_error_msg(e)}"}

    async def create_group_file_folder(self, event: AiocqhttpMessageEvent, folder_name: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'create_group_file_folder', group_id=int(group_id), folder_name=folder_name)
            return {"status": "success", "message": f"✅ 文件夹创建成功，ID: {result.get('folder_id', '未知')}"}
        except Exception as e:
            return {"status": "error", "message": f"创建失败: {_safe_error_msg(e)}"}

    async def delete_group_folder(self, event: AiocqhttpMessageEvent, folder_id: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'delete_group_folder', group_id=int(group_id), folder_id=folder_id)
            return {"status": "success", "message": f"✅ 文件夹 {folder_id} 已删除"}
        except Exception as e:
            return {"status": "error", "message": f"删除失败: {_safe_error_msg(e)}"}

    async def get_group_honor_info(self, event: AiocqhttpMessageEvent, honor_type: str = "all") -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'get_group_honor_info', group_id=int(group_id), type=honor_type)
            if honor_type == "talkative" or honor_type == "all":
                current = result.get('current_talkative', {})
                if current:
                    return {"status": "success", "message": f"当前龙王: {current.get('nickname', '')}({current.get('user_id', '')})"}
            lines = ["🏆 群荣誉信息"]
            for key, name in [('talkative_list', '历史龙王'), ('performer_list', '群聊之火'), ('legend_list', '传说'), ('strong_newbie_list', '新人王'), ('emotion_list', '快乐源泉')]:
                items = result.get(key, [])
                if items:
                    item_strs = []
                    for i in items[:5]:
                        nickname = i.get('nickname', '')
                        user_id = i.get('user_id', '')
                        item_strs.append(f"{nickname}({user_id})")
                    lines.append(f"{name}: {', '.join(item_strs)}")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {_safe_error_msg(e)}"}

    async def get_group_at_all_remain(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'get_group_at_all_remain', group_id=int(group_id))
            can = result.get('can_at_all', False)
            remain = result.get('remain_at_all_count', 0)
            return {"status": "success", "message": f"@全体成员: {'可用' if can else '不可用'}，剩余次数: {remain}"}
        except Exception as e:
            return {"status": "error", "message": f"查询失败: {_safe_error_msg(e)}"}

    async def set_group_special_title(self, event: AiocqhttpMessageEvent, user_id: str, special_title: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'set_group_special_title', group_id=int(group_id), user_id=int(user_id), special_title=special_title)
            if special_title:
                return {"status": "success", "message": f"✅ 已将用户 {user_id} 的头衔设置为：{special_title}"}
            else:
                return {"status": "success", "message": f"✅ 已取消用户 {user_id} 的专属头衔"}
        except Exception as e:
            return {"status": "error", "message": f"操作失败: {_safe_error_msg(e)}"}

    async def get_group_shut_list(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'get_group_shut_list', group_id=int(group_id))
            if not result:
                return {"status": "success", "message": "当前没有被禁言的成员"}
            lines = [f"🔇 被禁言成员列表（共{len(result)}人）"]
            for m in result[:15]:
                user_id = m.get('user_id', '')
                shut_time = m.get('shut_up_timestamp', 0)
                if shut_time:
                    remain = max(0, shut_time - int(time.time()))
                    remain_str = f"{remain//60}分{remain%60}秒"
                else:
                    remain_str = "未知"
                lines.append(f"• {user_id} (剩余: {remain_str})")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {_safe_error_msg(e)}"}

    async def get_group_ignore_add_request(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'get_group_ignore_add_request', group_id=int(group_id))
            requests = result.get('data', []) if isinstance(result, dict) else result
            if not requests:
                return {"status": "success", "message": "没有被忽略的加群请求"}
            lines = [f"📋 被忽略的加群请求（{len(requests)}条）"]
            for r in requests[:10]:
                user_id = r.get('user_id', '')
                nickname = r.get('nickname', '')
                comment = r.get('comment', '')
                lines.append(f"• {user_id}({nickname}): {comment[:30]}")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {_safe_error_msg(e)}"}

    async def set_group_add_option(self, event: AiocqhttpMessageEvent, option: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        option_map = {"allow": 1, "need_verify": 2, "not_allow": 3}
        add_type = option_map.get(option)
        if add_type is None:
            return {"status": "error", "message": "无效选项，请使用 allow/need_verify/not_allow"}
        try:
            await self._call(client, 'set_group_add_option', group_id=group_id, add_type=add_type)
            return {"status": "success", "message": f"✅ 加群方式已设置为: {option}"}
        except Exception as e:
            return {"status": "error", "message": f"设置失败: {_safe_error_msg(e)}"}

    async def send_group_sign(self, event: AiocqhttpMessageEvent) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'send_group_sign', group_id=int(group_id))
            return {"status": "success", "message": "✅ 群打卡成功"}
        except Exception as e:
            return {"status": "error", "message": f"打卡失败: {_safe_error_msg(e)}"}

    async def set_qq_avatar(self, event: AiocqhttpMessageEvent, file: str = "") -> dict:
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        if not file:
            file = await self._get_image_file_from_event(event)
            if not file:
                return {"status": "error", "message": "❌ 请引用一张图片或提供图片路径/URL"}
        if not isinstance(file, str):
            return {"status": "error", "message": "❌ 图片数据无效"}
        file = await self._resolve_image_file(file)
        if not file:
            return {"status": "error", "message": "❌ 无法读取图片文件"}
        try:
            await self._call(client, 'set_qq_avatar', file=file)
            return {"status": "success", "message": "✅ QQ头像设置成功"}
        except Exception as e:
            logger.error(f"[QZoneTools] 设置QQ头像失败: {type(e).__name__}", exc_info=False)
            return {"status": "error", "message": "❌ 设置头像失败，请检查图片是否有效"}

    async def move_group_file(self, event: AiocqhttpMessageEvent, file_id: str, current_parent_directory: str, target_parent_directory: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'move_group_file', group_id=group_id, file_id=file_id,
                                             current_parent_directory=current_parent_directory,
                                             target_parent_directory=target_parent_directory)
            if result.get('data', {}).get('ok'):
                return {"status": "success", "message": "✅ 文件移动成功"}
            return {"status": "error", "message": "移动失败"}
        except Exception as e:
            return {"status": "error", "message": f"移动失败: {_safe_error_msg(e)}"}

    async def rename_group_file(self, event: AiocqhttpMessageEvent, file_id: str, current_parent_directory: str, new_name: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'rename_group_file', group_id=group_id, file_id=file_id,
                                             current_parent_directory=current_parent_directory, new_name=new_name)
            if result.get('data', {}).get('ok'):
                return {"status": "success", "message": f"✅ 文件已重命名为：{new_name}"}
            return {"status": "error", "message": "重命名失败"}
        except Exception as e:
            return {"status": "error", "message": f"重命名失败: {_safe_error_msg(e)}"}

    async def trans_group_file(self, event: AiocqhttpMessageEvent, file_id: str) -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'trans_group_file', group_id=group_id, file_id=file_id)
            if result.get('data', {}).get('ok'):
                return {"status": "success", "message": "✅ 文件传输请求成功"}
            return {"status": "error", "message": "传输失败"}
        except Exception as e:
            return {"status": "error", "message": f"传输失败: {_safe_error_msg(e)}"}

    async def send_like_tool(self, event: AstrMessageEvent, user_id: str, times: int = 1) -> dict:
        if not user_id or not user_id.strip():
            return {"status": "error", "message": "❌ 参数缺失：请提供对方QQ号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            like_times = max(1, min(int(times), 20))
        except (TypeError, ValueError):
            like_times = 1
        try:
            ok, _raw, reason = await self._call_checked(
                client, 'send_like', user_id=user_id, times=like_times
            )
            if not ok:
                return {
                    "status": "error",
                    "message": f"❌ 点赞未成功：{reason}（目标 {user_id}）",
                }
            return {"status": "success", "message": f"✅ 已给 {user_id} 点赞 {like_times} 次"}
        except Exception as e:
            return {"status": "error", "message": f"点赞失败: {_safe_error_msg(e)}"}

    @staticmethod
    def _format_message_content(message_data) -> str:
        """将 OneBot v11 消息段数组或字符串转为可读文本。"""
        if isinstance(message_data, str):
            return message_data[:150]
        if not isinstance(message_data, list):
            return str(message_data)[:150]
        parts = []
        for seg in message_data:
            if not isinstance(seg, dict):
                parts.append(str(seg))
                continue
            seg_type = seg.get("type", "")
            seg_data = seg.get("data", {}) or {}
            if seg_type == "text":
                parts.append(seg_data.get("text", ""))
            elif seg_type == "image":
                parts.append("[图片]")
            elif seg_type == "face":
                parts.append("[表情]")
            elif seg_type == "at":
                parts.append(f"@{seg_data.get('qq', seg_data.get('name', '?') )}")
            elif seg_type == "reply":
                parts.append(f"[回复:{seg_data.get('id','?')}]")
            elif seg_type == "forward":
                parts.append("[合并转发]")
            elif seg_type == "video":
                parts.append("[视频]")
            elif seg_type == "voice":
                parts.append("[语音]")
            elif seg_type == "file":
                parts.append(f"[文件:{seg_data.get('name','?')}]")
            elif seg_type == "share":
                parts.append(f"[分享:{seg_data.get('title','?')}]")
            elif seg_type == "music":
                parts.append("[音乐]")
            elif seg_type == "location":
                parts.append("[位置]")
            elif seg_type == "contact":
                parts.append("[推荐]")
            elif seg_type == "json":
                parts.append("[卡片消息]")
            elif seg_type == "xml":
                parts.append("[XML消息]")
            elif seg_type == "poke":
                parts.append("[戳一戳]")
            elif seg_type == "node":
                parts.append("[合并转发节点]")
            else:
                text = seg_data.get("text", "")
                parts.append(text if text else f"[{seg_type}]")
        result = "".join(parts).strip()
        return result[:150] if result else "[空消息]"

    async def _call_history_api_with_seq(self, client, action: str, base_params: dict, count: int) -> list:
        """调用历史消息API，获取最新的 N 条消息。"""
        PAGE_SIZE = 200
        MAX_TOTAL = 999
        total_needed = min(count, MAX_TOTAL)

        def _build_params(seq=None):
            p = dict(base_params)
            if seq is not None:
                p["message_seq"] = seq
            p["count"] = PAGE_SIZE
            p["reverse_order"] = False
            p["disable_get_url"] = False
            p["parse_mult_msg"] = True
            p["quick_reply"] = False
            p["reverseOrder"] = False
            return p

        async def _fetch_page(seq=None) -> list:
            try:
                result = await self._call(client, action, **_build_params(seq))
                return result.get('messages', [])
            except Exception:
                return []

        all_messages: list = []

        # 1) 不传 message_seq 获取首批消息
        batch = await _fetch_page(seq=None)
        if not batch:
            return []
        all_messages = list(batch)
        max_id = max(m.get("message_id", 0) for m in batch)

        # 2) forward 补全：用最新 message_id 获取更新消息
        while True:
            newer_batch = await _fetch_page(seq=max_id)
            if not newer_batch:
                break
            new_stuff = newer_batch[1:] if newer_batch[0].get("message_id") == max_id else newer_batch
            if not new_stuff:
                break
            all_messages.extend(new_stuff)
            max_id = max(m.get("message_id", 0) for m in new_stuff)

        # 3) 反向翻页获取更早消息
        while len(all_messages) < total_needed:
            oldest_id = all_messages[0].get("message_id", 0)
            if not oldest_id:
                break
            p = _build_params(oldest_id)
            p["reverse_order"] = True
            p["reverseOrder"] = True
            try:
                result = await self._call(client, action, **p)
                older_batch = result.get('messages', [])
            except Exception:
                break
            if not older_batch:
                break
            if older_batch[-1].get("message_id") == oldest_id:
                older_batch = older_batch[:-1]
            if not older_batch:
                break
            all_messages = list(reversed(older_batch)) + all_messages
            if len(older_batch) < PAGE_SIZE:
                break

        return all_messages[-total_needed:]

    async def get_group_msg_history(self, event: AstrMessageEvent, group_id: str = "", count: int = 20) -> dict:
        if not group_id:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "请提供群号或在群聊中使用"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            base_params = {"group_id": str(group_id)}
            messages = await self._call_history_api_with_seq(client, "get_group_msg_history", base_params, count)
            if not messages:
                return {"status": "success", "message": f"群 {group_id} 暂无历史消息"}
            msg_count = len(messages)
            lines = [f"📜 群 {group_id} 最近{msg_count}条消息："]
            for msg in messages:
                sender = msg.get("sender", {}).get("nickname", msg.get("sender", {}).get("user_id", "未知"))
                content = self._format_message_content(msg.get("message", ""))
                lines.append(f"• {sender}: {content}")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {type(e).__name__}: {_safe_error_msg(e)}"}

    async def get_friend_msg_history(self, event: AstrMessageEvent, user_id: str, count: int = 20) -> dict:
        if not user_id:
            return {"status": "error", "message": "请提供好友QQ号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            base_params = {"user_id": str(user_id)}
            messages = await self._call_history_api_with_seq(client, "get_friend_msg_history", base_params, count)
            if not messages:
                return {"status": "success", "message": f"好友 {user_id} 暂无历史消息"}
            msg_count = len(messages)
            lines = [f"📜 好友 {user_id} 最近{msg_count}条消息："]
            for msg in messages:
                sender = msg.get("sender", {}).get("nickname", msg.get("sender", {}).get("user_id", "未知"))
                content = self._format_message_content(msg.get("message", ""))
                lines.append(f"• {sender}: {content}")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {type(e).__name__}: {_safe_error_msg(e)}"}

    async def set_group_portrait(self, event: AiocqhttpMessageEvent, group_id: str = "", file: str = "") -> dict:
        if not self.config.get("group_manage_enabled", True):
            return {"status": "error", "message": "❌ 群管理功能已禁用"}
        if not group_id:
            group_id = event.get_group_id()
            if not group_id:
                return {"status": "error", "message": "无法获取群号"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        if not file:
            file = await self._get_image_file_from_event(event)
            if not file:
                return {"status": "error", "message": "❌ 请引用一张图片或提供图片路径/URL"}
        file = await self._resolve_image_file(file)
        if not file:
            return {"status": "error", "message": "❌ 无法读取图片文件"}
        try:
            await self._call(client, 'set_group_portrait', group_id=group_id, file=file)
            return {"status": "success", "message": "✅ 群头像设置成功"}
        except Exception as e:
            logger.error(f"[QZoneTools] 设置群头像失败: {type(e).__name__}", exc_info=False)
            return {"status": "error", "message": "❌ 设置群头像失败，请检查图片是否有效"}

    async def fetch_custom_face(self, event: AstrMessageEvent, count: int = 48) -> dict:
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            result = await self._call(client, 'fetch_custom_face', count=count)
            faces = result.get('data', [])
            if not faces:
                return {"status": "success", "message": "暂无自定义表情"}
            lines = [f"🎭 自定义表情列表（共{len(faces)}个）："]
            for i, url in enumerate(faces[:10], 1):
                lines.append(f"{i}. {url}")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取失败: {_safe_error_msg(e)}"}

    async def set_input_status_tool(self, event: AstrMessageEvent, user_id: str = "", event_type: int = 1) -> dict:
        if not user_id:
            if event.is_private_chat():
                user_id = event.get_sender_id()
            else:
                user_id = event.get_sender_id()
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        try:
            await self._call(client, 'set_input_status', user_id=user_id, event_type=event_type)
            status = "输入中" if event_type == 1 else "取消输入"
            return {"status": "success", "message": f"✅ 已设置状态：{status}"}
        except Exception as e:
            return {"status": "error", "message": f"设置失败: {_safe_error_msg(e)}"}

    async def get_ai_characters_tool(self, event: AstrMessageEvent) -> dict:
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "此功能仅支持群聊"}
        data = await self._get_ai_characters_raw(event, group_id)
        if not data:
            return {"status": "success", "message": "当前无可用的 AI 语音角色"}
        lines = ["🎤 可用的 AI 语音角色："]
        for cat in data:
            if not isinstance(cat, dict):
                continue
            cat_type = cat.get('type', '未分类')
            lines.append(f"\n▍{cat_type}：")
            for char in cat.get("characters", []):
                lines.append(f"  • {char.get('character_id', '')} - {char.get('character_name', '')}")
        return {"status": "success", "message": "\n".join(lines)}

    async def send_ai_voice_tool(self, event: AiocqhttpMessageEvent, text: str, character: str = "") -> dict:
        if not text or text.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供要朗读的文本内容。"}
        group_id = event.get_group_id()
        if not group_id:
            return {"status": "error", "message": "❌ 此功能仅支持群聊中使用"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        character_id = None
        if character:
            character_id = await self._get_character_id_by_name_or_id(event, group_id, character)
            if not character_id:
                return {"status": "error", "message": f"未找到角色: {character}"}
        else:
            if self.ai_default_character:
                character_id = await self._get_character_id_by_name_or_id(event, group_id, self.ai_default_character)
            if not character_id:
                data = await self._get_ai_characters_raw(event, group_id)
                for cat in data:
                    if isinstance(cat, dict) and cat.get("characters"):
                        first_char = cat["characters"][0]
                        character_id = str(first_char.get("character_id"))
                        break
                if not character_id:
                    return {"status": "error", "message": "没有可用的语音角色"}
        max_len = self.ai_voice_max_length
        actual_text = text
        if len(actual_text) > max_len:
            actual_text = actual_text[:max_len]
        try:
            await self._call(client, 'send_group_ai_record', group_id=group_id, character=character_id, text=actual_text, timeout=10)
            return {"status": "success", "message": f"✅ AI 语音已发送（角色ID: {character_id}），内容：{actual_text}"}
        except Exception as e:
            logger.error(f"[AI声聊] 发送失败: {e}")
            return {"status": "error", "message": f"发送 AI 语音失败: {_safe_error_msg(e)}"}

    async def search_contacts(self, event: AstrMessageEvent, keyword: str = "", search_type: str = "all") -> dict:
        if not keyword or keyword.strip() == "":
            return {"status": "error", "message": "❌ 参数缺失：请提供搜索关键词。"}
        if not self.config.get("search_enabled", True):
            return {"status": "error", "message": "联系人搜索功能已禁用"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        await self._update_contacts_cache(client)
        results = []
        keyword_lower = keyword.lower().strip()
        if search_type in ("all", "friend"):
            for friend in self._friends_cache:
                user_id = str(friend.get('user_id', ''))
                nickname = friend.get('nickname', '')
                remark = friend.get('remark', '')
                match = False
                if keyword_lower:
                    if keyword_lower in user_id or keyword_lower in nickname.lower() or keyword_lower in remark.lower():
                        match = True
                else:
                    match = True
                if match:
                    display_name = remark if remark else nickname
                    results.append(f"👤 好友 | {user_id} | {display_name}")
        if search_type in ("all", "group"):
            for group in self._groups_cache:
                group_id = str(group.get('group_id', ''))
                group_name = group.get('group_name', '')
                match = False
                if keyword_lower:
                    if keyword_lower in group_id or keyword_lower in group_name.lower():
                        match = True
                else:
                    match = True
                if match:
                    results.append(f"👥 群聊 | {group_id} | {group_name}")
        if not results:
            return {"status": "success", "message": f"未找到与「{keyword}」相关的联系人"}
        output = f"📇 搜索结果（共{len(results)}项）：\n" + "\n".join(results)
        return {"status": "success", "message": output}

    async def list_contacts(self, event: AstrMessageEvent, contact_type: str = "all", limit: int = 20) -> dict:
        if not self.config.get("search_enabled", True):
            return {"status": "error", "message": "联系人列表功能已禁用"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "错误：无法获取客户端"}
        await self._update_contacts_cache(client)
        limit = min(limit, 100)
        lines = []
        if contact_type in ("all", "friend"):
            friends = self._friends_cache[:limit]
            for f in friends:
                user_id = f.get('user_id', '')
                name = f.get('remark') or f.get('nickname', '')
                lines.append(f"👤 {user_id} | {name}")
            if contact_type == "friend":
                lines.insert(0, f"📋 好友列表（共{len(self._friends_cache)}，显示{len(friends)}）：")
        if contact_type in ("all", "group"):
            groups = self._groups_cache[:limit]
            for g in groups:
                group_id = g.get('group_id', '')
                name = g.get('group_name', '')
                lines.append(f"👥 {group_id} | {name}")
            if contact_type == "group":
                lines.insert(0, f"📋 群聊列表（共{len(self._groups_cache)}，显示{len(groups)}）：")
        if not lines:
            return {"status": "success", "message": "暂无联系人数据"}
        output = "\n".join(lines)
        return {"status": "success", "message": output}

    async def set_qq_profile_tool(self, event: AstrMessageEvent, nickname: str = None, personal_note: str = None) -> dict:
        if not nickname and not personal_note:
            return {"status": "error", "message": "❌ 至少需要提供 nickname 或 personal_note 之一"}
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}

        # NapCat 的 set_qq_profile 要求 nickname / personal_note 均为必填项，
        # 只传其中一个会报 "Schema compilation error: Expected required property"。
        # 因此未指定的字段先用当前资料回填（get_login_info 取昵称，本身即当前签名兜底为空串）。
        params = {"nickname": nickname or "", "personal_note": personal_note or ""}
        if not nickname or not personal_note:
            try:
                info = await self._call(client, 'get_login_info')
                data = info.get("data", info) if isinstance(info, dict) else {}
                if not nickname:
                    params["nickname"] = str(data.get("nickname") or "")
                if not personal_note:
                    params["personal_note"] = str(data.get("personal_note") or "")
            except Exception as e:
                logger.debug(f"获取当前资料失败，将使用空值回填: {e}")
            # 昵称仍然为空时无法提交（NapCat 不允许清空昵称）
            if not params["nickname"]:
                return {
                    "status": "error",
                    "message": "❌ 无法获取当前昵称。修改签名时必须同时提交昵称，请显式指定 nickname。",
                }

        try:
            await self._call(client, 'set_qq_profile', **params)
            changes = []
            if nickname:
                changes.append(f"昵称改为「{nickname}」")
            if personal_note:
                changes.append(f"签名改为「{personal_note}」")
            return {"status": "success", "message": f"✅ 已修改个人资料：{', '.join(changes)}"}
        except Exception as e:
            return {"status": "error", "message": f"设置失败: {_safe_error_msg(e)}"}

    # ==================== 工作区工具处理函数 ====================

    def _check_banned_patterns(self, code: str) -> Optional[str]:
        """检查代码是否包含禁止的模式。

        先做 AST 静态分析（识别 import 语句、动态导入调用），
        再用正则做补充匹配，最后追加用户自定义规则。
        """
        # ---------- 1) AST 静态分析 ----------
        ast_reason = self._check_banned_ast(code)
        if ast_reason:
            return ast_reason

        # ---------- 2) 正则补充 ----------
        default_banned = [
            r"\b__import__\s*\(",
            r"\bimportlib\s*\.\s*import_module\s*\(",
            r"\bgetattr\s*\(\s*__builtins__",
            r"\bglobals\s*\(\s*\)\s*\[",
            r"\bbuiltins\s*\.\s*__import__",
            r"\bos\s*\.\s*(system|popen|exec[lv]\w*|spawn\w*|fork)\s*\(",
            r"\bsubprocess\s*\.",
            r"\bctypes\s*\.",
            r"\bsocket\s*\.\s*socket\s*\(",
            r"\bcompile\s*\(",
            r"\beval\s*\(",
            r"\bexec\s*\(",
            r"\bpty\s*\.\s*spawn",
            r"\bopen\s*\(\s*['\"]/(etc|proc|root|www|AstrBot)",
        ]
        patterns = default_banned + (self.workspace_banned_patterns or [])
        import re
        for pattern in patterns:
            try:
                if re.search(pattern, code):
                    return pattern
            except re.error:
                if pattern in code:
                    return pattern
        return None

    def _check_banned_ast(self, code: str) -> Optional[str]:
        """基于 AST 的禁止模式检测，覆盖正则难以处理的动态导入。

        禁用模块集合提取为模块常量 `_BANNED_MODULES`：宿主侧的静态检测与
        core/custom_runner.py 的子进程 import 拦截共用同一份名单。
        两处必须保持一致，否则会出现「宿主放行但子进程拒绝」（或反之）。
        """
        import ast as _ast

        banned_modules = _BANNED_MODULES
        # 危险属性名
        banned_attrs = {"system", "popen", "__import__", "import_module"}
        # 动态取值入口
        dynamic_entry = {"getattr", "setattr", "globals", "locals", "vars",
                         "eval", "exec", "compile"}

        try:
            tree = _ast.parse(code)
        except SyntaxError:
            # 语法错误交给执行阶段报错，这里不拦
            return None

        for node in _ast.walk(tree):
            # import X / import X.Y
            if isinstance(node, _ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root in banned_modules:
                        return f"禁止导入模块: {root}"
            # from X import Y
            elif isinstance(node, _ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                if root in banned_modules:
                    return f"禁止导入模块: {root}"
            # 属性访问：x.system / x.__import__
            elif isinstance(node, _ast.Attribute):
                if node.attr in banned_attrs:
                    return f"禁止调用: .{node.attr}"
            # 调用：getattr(x, "system") / getattr(__builtins__, ...)
            elif isinstance(node, _ast.Call):
                func = node.func
                fname = None
                if isinstance(func, _ast.Name):
                    fname = func.id
                elif isinstance(func, _ast.Attribute):
                    fname = func.attr

                if fname in dynamic_entry:
                    # 参数中若出现字符串形式的危险名，判定为绕过尝试
                    for arg in list(node.args) + [kw.value for kw in node.keywords]:
                        if isinstance(arg, _ast.Constant) and isinstance(arg.value, str):
                            val = arg.value.strip()
                            if (val in banned_attrs or val in banned_modules
                                    or val == "__builtins__"):
                                return f"禁止的动态调用: {fname}({val!r})"
                    # eval/exec/compile 本身就是危险入口
                    if fname in ("eval", "exec", "compile"):
                        return f"禁止调用: {fname}"
        return None

    async def run_python_code_tool(self, event: AstrMessageEvent, code: str) -> dict:
        """在工作区执行Python代码（异步 + 资源限制）"""
        if not self.workspace_enabled:
            return {"status": "error", "message": "工作区功能未启用，请在配置中开启"}
        if not code or not code.strip():
            return {"status": "error", "message": "请提供要执行的代码"}
        # Py 无限沙箱（py_sandbox_unlimited，默认关闭）：开启后跳过 AST/正则
        # 禁令与资源限制，仅保留超时强杀。语义上等同把容器内 root 权限交给
        # AI 生成的代码，务必仅在完全受信任的环境临时开启。
        py_unlimited = bool(self.config.get("py_sandbox_unlimited", False))
        if py_unlimited:
            # 懒武装：任何路径（如 AstrBot 配置页）开启但缺倒计时时，从此刻起算 30 分钟
            if not self._py_unlimited_until:
                self._py_unlimited_enable()
            # 到期自动关闭：过期则回落受限模式执行
            if time.time() >= self._py_unlimited_until:
                self._py_unlimited_disable(reason="30 分钟时限到，自动关闭")
                py_unlimited = False
        if not py_unlimited:
            # 检查禁止模式（AST + 正则）
            banned = self._check_banned_patterns(code)
            if banned:
                return {"status": "error", "message": f"代码包含禁止的内容: {banned}"}

        import tempfile

        # 获取字体路径（不存在则自动下载，使用异步 HTTP）
        # 字体属于运行时下载产物，写入 data_dir 而非插件安装目录（市场上架要求）
        font_dir = os.path.join(self.data_dir, 'fonts')
        font_path = os.path.join(font_dir, 'NotoSansCJK-Regular.ttc')
        if not os.path.exists(font_path):
            await self._ensure_font(font_dir, font_path)

        # 注意：不再向用户脚本注入 `import os as _os` / `import os as __os__`（曾导致沙箱可被绕过）
        font_config_code = ''
        if os.path.exists(font_path):
            font_config_code = (
                "\n# ===== 中文字体自动配置 =====\n"
                "_FONT_PATH = r'" + font_path + "'\n"
                "try:\n"
                "    import matplotlib\n"
                "    matplotlib.use('Agg')\n"
                "    import matplotlib.pyplot as _plt\n"
                "    from matplotlib import font_manager as _fm\n"
                "    _fm.fontManager.addfont(_FONT_PATH)\n"
                "    _plt.rcParams['font.sans-serif'] = ['Noto Sans CJK SC'] + _plt.rcParams.get('font.sans-serif', [])\n"
                "    _plt.rcParams['axes.unicode_minus'] = False\n"
                "except Exception:\n"
                "    pass\n"
                "# ===== 字体配置结束 =====\n"
            )

        # 用户代码包进函数体，避免污染全局命名空间
        # 修复：不再向脚本注入 `import os as __os__`——用户代码可借 __os__
        # 绕过 AST 的 os 导入禁令直接操作文件系统（__os__.remove/symlink 等，
        # banned_attrs 仅拦 .system/.popen，挡不住文件操作类调用）。
        # 核实：工作目录已由宿主侧 _run_python_async 的 cwd=self.workspace_dir
        # 保证，脚本内 os.chdir 属冗余注入，故连同 __setup__ 一并删除；
        # 仅保留向用户承诺的 workspace_path 变量（字符串，无危险能力）。
        script_content = (
            "import sys\n"
            "\n"
            "# 暴露 workspace_path 变量（工具描述已承诺）；\n"
            "# 工作目录由宿主侧子进程 cwd 参数保证，脚本内不再 chdir\n"
            "workspace_path = r'" + self.workspace_dir + "'\n"
            + font_config_code +
            "\n# ===== 用户代码 =====\n"
            "def __user_code__():\n"
            + textwrap.indent(code, '    ') + "\n"
            "\ntry:\n"
            "    __user_code__()\n"
            "except Exception as _e:\n"
            "    import traceback\n"
            "    traceback.print_exc()\n"
            "    sys.exit(1)\n"
        )

        script_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False,
                                            encoding='utf-8', dir=self.workspace_dir) as f:
                f.write(script_content)
                script_path = f.name

            if py_unlimited:
                # 无限沙箱：无 rlimit / 无 env 白名单，超时放宽到 120s（仍强杀）
                rc, stdout, stderr = await self._run_python_unlimited_async(
                    script_path, timeout=120)
                stdout = f"[无限沙箱模式]\n{stdout}"
            else:
                rc, stdout, stderr = await self._run_python_async(script_path, timeout=30)

            output = stdout
            if stderr:
                output += f"\n[stderr]\n{stderr}"
            if not output.strip():
                output = "代码执行完成（无输出）" if rc == 0 else f"执行失败（退出码 {rc}）"

            # 自动检测生成的图片文件
            if self.config.get("python_run_auto_image_enabled", True):
                image_exts = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
                new_images = []
                try:
                    for fname in os.listdir(self.workspace_dir):
                        fpath = os.path.join(self.workspace_dir, fname)
                        if os.path.isfile(fpath) and os.path.splitext(fname)[1].lower() in image_exts:
                            if os.path.getmtime(fpath) > (time.time() - 35):
                                new_images.append(fname)
                except Exception:
                    pass
                if new_images:
                    output += f"\n\n🖼️ 检测到生成的图片文件: {', '.join(new_images)}\n💡 使用 read_image 工具查看图片内容。"

            max_out = self.config.get("max_output_chars", 2000)
            try:
                max_out = max(200, int(max_out))
            except (TypeError, ValueError):
                max_out = 2000
            if len(output) > max_out:
                output = output[:max_out] + "\n... (输出过长已截断)"
            return {"status": "success", "message": output}
        except asyncio.TimeoutError:
            return {"status": "error", "message": "代码执行超时（超过30秒）"}
        except Exception as e:
            return {"status": "error", "message": f"执行失败: {_safe_error_msg(e)}"}
        finally:
            if script_path and os.path.exists(script_path):
                try:
                    os.unlink(script_path)
                except OSError:
                    pass

    async def _download_to_file(self, url: str, dest_path: str,
                                max_bytes: int = 100 * 1024 * 1024) -> bool:
        """异步下载 URL 到指定路径（带 SSRF 校验、大小限制、超时、原子写）。"""
        try:
            if not url.startswith(('http://', 'https://')):
                return False
            all_blocked = (list(DEFAULT_SSRF_BLACKLIST) + list(self.ssrf_blocked_urls)
                           + list(self.ssrf_custom_blocked_ranges))
            from urllib.parse import urlparse
            host = urlparse(url).hostname or ""
            if host:
                reason = await _resolve_and_check_host(host, all_blocked)
                if reason:
                    logger.warning(f"[download] 拒绝下载: {reason}")
                    return False

            timeout = aiohttp.ClientTimeout(total=300, sock_read=60)
            tmp_path = dest_path + ".part"
            written = 0
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status != 200:
                        logger.warning(f"[download] HTTP {resp.status}: {url[:80]}")
                        return False
                    with open(tmp_path, 'wb') as f:
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            written += len(chunk)
                            if written > max_bytes:
                                logger.warning("[download] 文件超过大小上限，已中断")
                                f.close()
                                try:
                                    os.unlink(tmp_path)
                                except OSError:
                                    pass
                                return False
                            f.write(chunk)
            os.replace(tmp_path, dest_path)
            return True
        except Exception as e:
            logger.warning(f"[download] 下载失败: {_safe_error_msg(e)}")
            return False

    async def _ensure_font(self, font_dir: str, font_path: str) -> None:
        """异步下载中文字体（不阻塞事件循环）"""
        try:
            os.makedirs(font_dir, exist_ok=True)
            font_url = ('https://github.com/notofonts/noto-cjk/raw/main/Sans/'
                        'OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf')
            logger.info("[qzone_tools] 字体不存在，正在下载...")
            timeout = aiohttp.ClientTimeout(total=120)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(font_url) as resp:
                    if resp.status != 200:
                        logger.warning(f"[qzone_tools] 字体下载失败: HTTP {resp.status}")
                        return
                    data = await resp.read()
            with open(font_path, 'wb') as f:
                f.write(data)
            logger.info(f"[qzone_tools] 字体下载完成: {font_path}")
        except Exception as e:
            logger.warning(f"[qzone_tools] 字体下载失败: {_safe_error_msg(e)}")

    async def _run_python_unlimited_async(self, script_path: str, timeout: int = 120):
        """无限沙箱执行器（py_sandbox_unlimited=true 时使用）。

        与受限版 _run_python_async 的区别：
        - 不设 rlimit（CPU/文件大小/进程数/地址空间全部放开）
        - 不做 env 白名单（继承宿主进程环境变量）
        - 保留超时强杀与工作区 cwd，防止代码挂死机器人
        返回 (returncode, stdout, stderr)；超时返回 rc=124。
        """
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", script_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace_dir,
            env=None,  # 继承宿主环境（无限模式语义）
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass
            return 124, "", f"执行超时（{timeout}s，已强杀）"
        return (
            proc.returncode,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def _run_python_async(self, script_path: str, timeout: int = 30):
        """异步执行 Python 脚本，带资源限制。返回 (returncode, stdout, stderr)。"""
        def _limits():
            """子进程资源限制（仅 Linux 生效）"""
            try:
                import resource
                resource.setrlimit(resource.RLIMIT_CPU, (timeout, timeout + 5))
                resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024 * 1024, 100 * 1024 * 1024))
                resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
                try:
                    mem = 2 * 1024 * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
                except (ValueError, OSError):
                    pass
            except Exception:
                pass

        # 受限环境变量：不继承敏感配置
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": self.workspace_dir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "MPLBACKEND": "Agg",
            "TMPDIR": self.workspace_dir,
        }

        proc_kwargs = dict(
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace_dir,
            env=env,
        )
        # preexec_fn 仅 Unix 支持；不支持时降级（仍受 timeout 保护）
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", script_path,
                preexec_fn=_limits, **proc_kwargs,
            )
        except (NotImplementedError, ValueError, OSError):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", script_path, **proc_kwargs,
            )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except Exception:
                pass
            raise
        return (
            proc.returncode,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def list_workspace_files_tool(self, event: AstrMessageEvent) -> dict:
        """列出工作区文件"""
        try:
            files = []
            for f in os.listdir(self.workspace_dir):
                if f.startswith('.'):
                    continue
                path = os.path.join(self.workspace_dir, f)
                size = os.path.getsize(path)
                if os.path.isfile(path):
                    files.append({"name": f, "size": size, "type": "file"})
            if not files:
                return {"status": "success", "message": "工作区为空"}
            lines = ["工作区文件列表:\n"]
            for f in sorted(files, key=lambda x: x['name']):
                size_str = f"{f['size']/1024:.1f}KB" if f['size'] < 1048576 else f"{f['size']/1048576:.1f}MB"
                lines.append(f"📄 {f['name']} ({size_str})")
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            return {"status": "error", "message": f"获取文件列表失败: {_safe_error_msg(e)}"}

    async def read_workspace_file_tool(self, event: AstrMessageEvent, filename: str) -> dict:
        """读取工作区文件内容"""
        if not filename:
            return {"status": "error", "message": f"请提供文件名。文件需放在工作区: {self.workspace_dir}"}
        filepath = self._safe_resolve_path(filename)
        if not filepath:
            return {"status": "error", "message": f"文件不存在或路径不允许访问: {filename}（工作区: {self.workspace_dir}）"}
        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read()
            if len(content) > 3000:
                content = content[:3000] + "\n... (内容过长已截断)"
            return {"status": "success", "message": f"文件 {os.path.basename(filepath)} 内容:\n\n{content}"}
        except Exception as e:
            return {"status": "error", "message": f"读取文件失败: {_safe_error_msg(e)}"}

    # 单张图片体积上限：图片本身会作为图像块进入模型，过大的图既慢又贵
    MAX_READ_IMAGE_BYTES = 4 * 1024 * 1024

    async def read_image_tool(self, event: AstrMessageEvent, filename: str = None, **kwargs) -> dict:
        """查看工作区图片（以图像内容块返回给模型）。

        ⚠️ 绝不要把 base64 字符串写进返回值：返回值会被序列化成 **文本** 进入
        LLM 上下文，1MB 图片的 base64 约 140 万字符（数十万 token），一张图
        就能撑爆上下文。正确做法是只回传文件路径，由 run_wyc_tool 统一出口
        读取并封装为 ImageContent 图像块（与浏览器截图同一条通道）。
        """
        if not filename:
            filename = kwargs.get('filename') or kwargs.get('file') or kwargs.get('name')
        if not filename:
            return {"status": "error", "message": f"请提供文件名参数。图片需放在工作区: {self.workspace_dir}"}
        # 路径安全解析（拒绝越界/软链接穿透）
        filepath = self._safe_resolve_path(filename)
        if not filepath:
            return {"status": "error", "message": f"文件不存在或路径不允许访问: {filename}（工作区: {self.workspace_dir}）"}
        basename = os.path.basename(filepath)
        # 检查是否是图片文件
        ext = os.path.splitext(basename)[1].lower()
        image_exts = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.svg'}
        if ext not in image_exts:
            return {"status": "error", "message": f"不支持的图片格式: {ext}，支持: {', '.join(sorted(image_exts))}"}
        try:
            size = os.path.getsize(filepath)
        except OSError as e:
            return {"status": "error", "message": f"读取图片失败: {_safe_error_msg(e)}"}
        if size > self.MAX_READ_IMAGE_BYTES:
            return {
                "status": "error",
                "message": f"图片过大（{size/1024/1024:.1f}MB，上限 "
                           f"{self.MAX_READ_IMAGE_BYTES//1024//1024}MB），无法查看。"
                           f"可先压缩或改用 send_file 直接发送给用户。",
            }
        # 只回传路径：由统一出口转成 ImageContent，不经过文本
        return {
            "status": "success",
            "message": f"图片 {basename} ({size/1024:.1f}KB)",
            "screenshot": filepath,
        }

    async def send_file_tool(self, event: AstrMessageEvent, filename: str = None, target_id: str = None,
                         chat_type: str = "auto", as_image: bool = False, **kwargs) -> dict:
        """发送工作区文件到QQ"""
        if not filename:
            filename = kwargs.get('filename') or kwargs.get('file') or kwargs.get('name')
        if not target_id:
            target_id = kwargs.get('target_id') or kwargs.get('target') or kwargs.get('chat_id')
        if not filename:
            return {"status": "error", "message": f"请提供文件名。文件需放在工作区: {self.workspace_dir}"}
        if not target_id:
            return {"status": "error", "message": "请提供目标群号或QQ号"}
        # 路径安全解析：只允许工作区 / 截图缓存 / 闪传目录内的文件
        filepath = self._safe_resolve_path(filename)
        if not filepath:
            return {"status": "error", "message": f"文件不存在或路径不允许访问: {filename}（工作区: {self.workspace_dir}）"}
        filename = os.path.basename(filepath)
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取客户端"}
        # 自动判断聊天类型
        if chat_type == "auto":
            await self._update_contacts_cache(client)
            is_group = any(str(g.get('group_id')) == target_id for g in self._groups_cache)
            chat_type = "group" if is_group else "private"
        try:
            import base64 as _b64
            ext = os.path.splitext(filename)[1].lower()
            image_exts = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
            if as_image and ext in image_exts:
                # 图片转 base64 发送（NapCat CQ 码不支持本地绝对路径）
                # 修复：读前先查大小上限（对齐 read_image_tool 的 4MB），避免无上限全量读入内存
                img_size = os.path.getsize(filepath)
                if img_size > self.MAX_READ_IMAGE_BYTES:
                    return {
                        "status": "error",
                        "message": f"图片过大（{img_size/1024/1024:.1f}MB，上限 "
                                   f"{self.MAX_READ_IMAGE_BYTES//1024//1024}MB），无法以图片方式发送，可改用文件方式。",
                    }
                with open(filepath, 'rb') as f:
                    img_b64 = _b64.b64encode(f.read()).decode('utf-8')
                msg = f'[CQ:image,file=base64://{img_b64}]'
                if chat_type == "group":
                    await self._call(client, 'send_group_msg', group_id=int(target_id), message=msg)
                else:
                    await self._call(client, 'send_private_msg', user_id=int(target_id), message=msg)
                return {"status": "success", "message": f"✅ 已发送图片 {filename} 到 {target_id}"}
            else:
                # 非图片或非 as_image：以文件形式发送
                # 先尝试 upload_group_file/send_online_file（NapCat 原生文件发送）
                try:
                    if chat_type == "group":
                        await self._call(client, 'upload_group_file', group_id=int(target_id), file=filepath, name=filename)
                    else:
                        await self._call(client, 'send_online_file', user_id=int(target_id), file_path=filepath, file_name=filename)
                    return {"status": "success", "message": f"✅ 已发送文件 {filename} 到 {target_id}"}
                except Exception:
                    # 如果原生文件发送失败（如路径不可达），尝试 base64 方式
                    # 修复：同样先查大小上限，避免无上限全量读入内存
                    file_size = os.path.getsize(filepath)
                    if file_size > self.MAX_READ_IMAGE_BYTES:
                        return {
                            "status": "error",
                            "message": f"文件过大（{file_size/1024/1024:.1f}MB，上限 "
                                       f"{self.MAX_READ_IMAGE_BYTES//1024//1024}MB），base64 方式无法发送。",
                        }
                    with open(filepath, 'rb') as f:
                        file_b64 = _b64.b64encode(f.read()).decode('utf-8')
                    file_ext = ext.lstrip('.')
                    mime_map = {'pdf': 'application/pdf', 'zip': 'application/zip',
                                'txt': 'text/plain', 'json': 'application/json',
                                'csv': 'text/csv', 'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
                    mime = mime_map.get(file_ext, 'application/octet-stream')
                    # 修复：filename 按 CQ 码转义（本文件无既有转义实现，采用 OneBot 标准
                    # 转义），防止文件名含 ] , 时破坏 CQ 码结构被注入
                    safe_name = (filename.replace("[", "&#91;")
                                         .replace("]", "&#93;")
                                         .replace(",", "&#44;"))
                    msg = f'[CQ:file,file=base64://{file_b64},file_name={safe_name}]'
                    if chat_type == "group":
                        await self._call(client, 'send_group_msg', group_id=int(target_id), message=msg)
                    else:
                        await self._call(client, 'send_private_msg', user_id=int(target_id), message=msg)
                    return {"status": "success", "message": f"✅ 已发送文件 {filename} 到 {target_id}"}
        except Exception as e:
            return {"status": "error", "message": f"发送失败: {_safe_error_msg(e)}"}

    async def delete_workspace_file_tool(self, event: AstrMessageEvent, filename: str) -> dict:
        """删除工作区文件"""
        if not filename:
            return {"status": "error", "message": f"请提供文件名。文件需放在工作区: {self.workspace_dir}"}
        # 防止路径穿越
        filename = os.path.basename(filename)
        filepath = os.path.join(self.workspace_dir, filename)
        if not os.path.exists(filepath):
            return {"status": "error", "message": f"文件不存在: {filename}（工作区: {self.workspace_dir}）"}
        try:
            os.remove(filepath)
            return {"status": "success", "message": f"已删除文件: {filename}"}
        except Exception as e:
            return {"status": "error", "message": f"删除文件失败: {_safe_error_msg(e)}"}

    async def fetch_url_tool(self, event: AstrMessageEvent, url: str, max_chars: int = 500) -> dict:
        """获取网页内容"""
        import html
        try:
            if not url.startswith(('http://', 'https://')):
                url = 'https://' + url
            # SSRF 检查：字面量 + DNS 解析双重校验
            all_blocked = list(DEFAULT_SSRF_BLACKLIST) + list(self.ssrf_blocked_urls) + list(self.ssrf_custom_blocked_ranges)
            from urllib.parse import urlparse
            host = urlparse(url).hostname or ""
            ssrf_reason = await _resolve_and_check_host(host, all_blocked) if host else None
            if ssrf_reason:
                return {"status": "error", "message": f"🚫 {ssrf_reason}"}

            async with aiohttp.ClientSession() as session:
                # 禁止自动跟随重定向，避免 302 跳到内网绕过检查
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=30),
                                       allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location", "")
                        # 对重定向目标做同样的 SSRF 校验
                        redirect_url = urljoin(url, location)
                        r_host = urlparse(redirect_url).hostname or ""
                        r_reason = (await _resolve_and_check_host(r_host, all_blocked)
                                    if r_host else None)
                        if r_reason:
                            return {"status": "error", "message": f"🚫 重定向被安全策略阻断: {r_reason}"}
                        return {"status": "error",
                                "message": f"页面发生重定向（HTTP {resp.status}）到 {redirect_url}，请直接使用该地址。"}
                    if resp.status != 200:
                        return {"status": "error", "message": f"HTTP {resp.status}: {resp.reason}"}
                    text = await resp.text()
            
            # 移除 script 和 style 标签
            text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
            text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
            # 移除 HTML 标签
            text = re.sub(r'<[^>]+>', ' ', text)
            # 解码 HTML 实体
            text = html.unescape(text)
            # 压缩空白
            text = re.sub(r'\s+', ' ', text).strip()
            
            # 截断
            if max_chars and len(text) > max_chars:
                text = text[:max_chars] + '...'
            
            return {"status": "success", "message": f"网页内容 (\n{len(text)} 字):\n{text}"}
        except asyncio.TimeoutError:
            return {"status": "error", "message": "请求超时"}
        except Exception as e:
            return {"status": "error", "message": f"获取网页失败: {_safe_error_msg(e)}"}


    
    # ==================== 渲染模式路由（简单浏览器路径） ====================

    async def open_page_tool(self, event: AstrMessageEvent, url: str) -> dict:
        """打开网页"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        try:
            if not url.startswith(('http://', 'https://')):
                url = 'https://' + url
            # SSRF 黑名单检查（字面量 + DNS 解析）
            all_blocked = list(DEFAULT_SSRF_BLACKLIST) + list(self.ssrf_blocked_urls) + list(self.ssrf_custom_blocked_ranges)
            from urllib.parse import urlparse as _urlparse
            _host = _urlparse(url).hostname or ""
            ssrf_reason = (await _resolve_and_check_host(_host, all_blocked)) if _host else None
            if ssrf_reason:
                return {"status": "error", "message": f"🚫 {ssrf_reason}"}
            result = await self.browser_supervisor.call("search", url=url)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                return {"status": "success", "message": f"已打开: {url}\n\n💡 截图已自动展示给你。后续操作请基于截图输出坐标：点击用 browser_click(x,y)，长按用 browser_long_press，拖拽用 browser_drag，在输入框打字用 browser_input_at。坐标以截图左上角为原点。\n如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": f"已打开: {url}"}
        except Exception as e:
            return {"status": "error", "message": f"打开网页失败: {_safe_error_msg(e)}"}

    async def screenshot_page_tool(self, event: AstrMessageEvent, save_path: str = None) -> dict:
        """对当前网页截图"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}

        # 纯文本模式
        if self.config.get("llm_screenshot_text_only", False):
            try:
                page = self.browser_supervisor.browser.page
                if page:
                    text = await self._extract_page_text(page)
                    return {"status": "success", "message": "页面文本内容（纯文本模式）", "text": text}
            except Exception as e:
                return {"status": "error", "message": f"提取文本失败: {_safe_error_msg(e)}"}

        try:
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                # 如果指定了保存路径，复制过去
                if save_path:
                    import shutil
                    import os.path as _osp
                    real_save = _osp.realpath(save_path)
                    real_ws = _osp.realpath(self.workspace_dir)
                    if not real_save.startswith(real_ws):
                        return {"status": "error", "message": "保存路径必须在工作区目录内"}
                    shutil.copy2(screenshot, save_path)
                    return {"status": "success", "message": f"截图已保存: {save_path}"}
                return {"status": "success", "message": "截图成功\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "error", "message": "截图失败"}
        except Exception as e:
            return {"status": "error", "message": f"截图失败: {_safe_error_msg(e)}"}
    




    # ==================== 高级浏览器工具 ====================

    async def browser_search_tool(self, event: AstrMessageEvent, keyword: str, engine: str = "百度") -> dict:
        """搜索关键词"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        # 构建搜索URL
        engine_urls = {
            "百度": "https://www.baidu.com/s?wd={keyword}",
            "必应": "https://www.bing.com/search?q={keyword}",
            "谷歌": "https://www.google.com/search?q={keyword}",
        }
        url_template = engine_urls.get(engine, engine_urls["百度"])
        url = url_template.format(keyword=url_quote(keyword))
        
        try:
            await self.browser_supervisor.call("search", url=url)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已搜索: {keyword}\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": f"已搜索: {keyword}"}
        except Exception as e:
            return {"status": "error", "message": f"搜索失败: {_safe_error_msg(e)}"}

    async def browser_visit_tool(self, event: AstrMessageEvent, url: str) -> dict:
        """访问指定链接"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        # SSRF 黑名单检查（字面量 + DNS 解析）
        all_blocked = list(DEFAULT_SSRF_BLACKLIST) + list(self.ssrf_blocked_urls) + list(self.ssrf_custom_blocked_ranges)
        from urllib.parse import urlparse as _urlparse
        _host = _urlparse(url).hostname or ""
        ssrf_reason = (await _resolve_and_check_host(_host, all_blocked)) if _host else None
        if ssrf_reason:
            return {"status": "error", "message": f"🚫 {ssrf_reason}"}
        try:
            await self.browser_supervisor.call("search", url=url)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已访问: {url}\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": f"已访问: {url}"}
        except Exception as e:
            return {"status": "error", "message": f"访问失败: {_safe_error_msg(e)}"}

    async def browser_click_tool(self, event: AstrMessageEvent, x: int, y: int) -> dict:
        """点击页面坐标"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("click_coord", coords=[x, y])
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已点击: ({x}, {y})\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": f"已点击: ({x}, {y})"}
        except Exception as e:
            return {"status": "error", "message": f"点击失败: {_safe_error_msg(e)}"}

    async def browser_input_tool(self, event: AstrMessageEvent, text: str, enter: bool = True) -> dict:
        """输入文字"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("text_input", text=text, enter=enter)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已输入: {text[:50]}\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": f"已输入: {text[:50]}"}
        except Exception as e:
            return {"status": "error", "message": f"输入失败: {_safe_error_msg(e)}"}

    async def browser_scroll_tool(self, event: AstrMessageEvent, direction: str = "下", distance: int = 1300) -> dict:
        """滚动页面"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}

        try:
            await self.browser_supervisor.call("scroll_by", distance=distance, direction=direction)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已向{direction}滚动{distance}px", "screenshot": screenshot}
            return {"status": "success", "message": f"已向{direction}滚动{distance}px"}
        except Exception as e:
            return {"status": "error", "message": f"滚动失败: {_safe_error_msg(e)}"}

    async def browser_wait_tool(self, event: AstrMessageEvent, seconds: int = 10) -> dict:
        """等待页面加载/跳转/倒计时，期间先通知用户，结束后自动截图回传。

        一次调用完成「通知用户 + 等待 + 重看页面」，
        避免模型反复调用截图工具轮询浪费上下文。
        """
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}

        # 等待时长限制 5-45 秒
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            seconds = 10
        seconds = max(5, min(seconds, 45))

        # 1) 立即通知用户（不等模型回复，直接发送到当前会话）
        try:
            await event.send(MessageChain().message(f"⏳ AI正在等待网页→{seconds}s"))
        except Exception as e:
            logger.debug(f"[browser_wait] 通知用户失败（不影响等待）: {e}")

        # 2) 等待页面（可被取消）
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise

        # 3) 等待结束后截图回传给 LLM
        try:
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {
                    "status": "success",
                    "message": (f"已等待 {seconds} 秒。💡 等待后的页面截图已自动展示给你，"
                                f"请观察页面当前状态决定下一步。"),
                    "screenshot": screenshot,
                }
            return {"status": "success", "message": f"已等待 {seconds} 秒（截图失败，可用 browser_screenshot 重试）"}
        except Exception as e:
            return {"status": "error", "message": f"等待完成但截图失败: {_safe_error_msg(e)}"}

    async def _coord_action(self, action: str, action_desc: str, **kwargs) -> dict:
        """坐标交互通用流程：执行动作 → 截图回传给 LLM 看结果。"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        try:
            err = await self.browser_supervisor.call(action, **kwargs)
            if err:
                return {"status": "error", "message": err}
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {
                    "status": "success",
                    "message": (f"{action_desc}\n\n💡 操作后的截图已自动展示给你。请观察结果决定下一步。"
                                f"如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，"
                                f"target_id 填目标QQ号或群号，as_image=true。"),
                    "screenshot": screenshot,
                }
            return {"status": "success", "message": action_desc}
        except Exception as e:
            return {"status": "error", "message": f"操作失败: {_safe_error_msg(e)}"}

    async def browser_double_click_tool(self, event: AstrMessageEvent, x: int, y: int) -> dict:
        """双击坐标"""
        return await self._coord_action("double_click", f"已双击坐标 ({x}, {y})", x=x, y=y)

    async def browser_right_click_tool(self, event: AstrMessageEvent, x: int, y: int) -> dict:
        """右键坐标"""
        return await self._coord_action("right_click", f"已右键坐标 ({x}, {y})", x=x, y=y)

    async def browser_long_press_tool(self, event: AstrMessageEvent, x: int, y: int, duration_ms: int = 1000) -> dict:
        """长按坐标"""
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError):
            duration_ms = 1000
        return await self._coord_action(
            "long_press", f"已在坐标 ({x}, {y}) 长按 {duration_ms}ms",
            x=x, y=y, duration_ms=duration_ms,
        )

    async def browser_drag_tool(self, event: AstrMessageEvent, start_x: int, start_y: int,
                                end_x: int, end_y: int, duration_ms: int = 600) -> dict:
        """拖拽"""
        try:
            duration_ms = int(duration_ms)
        except (TypeError, ValueError):
            duration_ms = 600
        return await self._coord_action(
            "drag", f"已从 ({start_x}, {start_y}) 拖拽到 ({end_x}, {end_y})",
            start_x=start_x, start_y=start_y, end_x=end_x, end_y=end_y,
            duration_ms=duration_ms,
        )

    async def browser_input_at_tool(self, event: AstrMessageEvent, x: int, y: int,
                                    text: str, press_enter: bool = False) -> dict:
        """点击坐标输入文字"""
        return await self._coord_action(
            "input_at", f"已在 ({x}, {y}) 输入: {str(text)[:50]}",
            x=x, y=y, text=text, press_enter=press_enter,
        )

    async def browser_hover_tool(self, event: AstrMessageEvent, x: int, y: int) -> dict:
        """悬停坐标"""
        return await self._coord_action("hover", f"已悬停在坐标 ({x}, {y})", x=x, y=y)

    async def browser_zoom_tool(self, event: AstrMessageEvent, scale: float = 1.5) -> dict:
        """缩放页面"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("zoom_to_scale", scale=scale)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已缩放到 {scale}x", "screenshot": screenshot}
            return {"status": "success", "message": f"已缩放到 {scale}x"}
        except Exception as e:
            return {"status": "error", "message": f"缩放失败: {_safe_error_msg(e)}"}

    async def browser_screenshot_tool(self, event: AstrMessageEvent, full_page: bool = False, zoom_factor: float = None) -> dict:
        """截图"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        # 纯文本模式：返回页面文本而非截图
        if self.config.get("llm_screenshot_text_only", False):
            try:
                browser = self.browser_supervisor.browser
                if browser and browser.page:
                    text = await self._extract_page_text(browser.page)
                    return {"status": "success", "message": "页面文本内容（纯文本模式）", "text": text}
                return {"status": "error", "message": "无可用页面"}
            except Exception as e:
                return {"status": "error", "message": f"提取文本失败: {_safe_error_msg(e)}"}
        
        try:
            screenshot = await self.browser_supervisor.call("screenshot", full_page=full_page, zoom_factor=zoom_factor)
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": "截图成功\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "error", "message": "截图失败"}
        except Exception as e:
            return {"status": "error", "message": f"截图失败: {_safe_error_msg(e)}"}

    async def browser_back_tool(self, event: AstrMessageEvent) -> dict:
        """返回上一页"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("go_back")
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": "已返回上一页\n\n💡 截图已自动展示给你。如需发送给用户，请用 send_file：filename 填 screenshot 字段的路径，target_id 填目标QQ号或群号，as_image=true。", "screenshot": screenshot}
            return {"status": "success", "message": "已返回上一页"}
        except Exception as e:
            return {"status": "error", "message": f"返回失败: {_safe_error_msg(e)}"}

    async def browser_forward_tool(self, event: AstrMessageEvent) -> dict:
        """前进到下一页"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("go_forward")
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": "已前进到下一页", "screenshot": screenshot}
            return {"status": "success", "message": "已前进到下一页"}
        except Exception as e:
            return {"status": "error", "message": f"前进失败: {_safe_error_msg(e)}"}

    async def browser_tabs_tool(self, event: AstrMessageEvent, index: int = None) -> dict:
        """查看标签页或切换标签页"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            if index is not None:
                await self.browser_supervisor.call("switch_tab", index=index - 1)
                screenshot = await self.browser_supervisor.call("screenshot")
                if screenshot:
                    screenshot = self._convert_image(screenshot)
                    return {"status": "success", "message": f"已切换到标签页 {index}", "screenshot": screenshot}
                return {"status": "success", "message": f"已切换到标签页 {index}"}
            else:
                titles = await self.browser_supervisor.call("get_all_tabs_titles")
                if not titles:
                    return {"status": "success", "message": "暂无打开的标签页"}
                text = "\n".join(f"{i+1}. {t}" for i, t in enumerate(titles))
                return {"status": "success", "message": f"标签页列表:\n{text}"}
        except Exception as e:
            return {"status": "error", "message": f"标签页操作失败: {_safe_error_msg(e)}"}

    async def browser_close_tab_tool(self, event: AstrMessageEvent, index: int) -> dict:
        """关闭标签页"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            result = await self.browser_supervisor.call("close_tab", index=index - 1)
            return {"status": "success", "message": result or f"已关闭标签页 {index}"}
        except Exception as e:
            return {"status": "error", "message": f"关闭标签页失败: {_safe_error_msg(e)}"}

    async def browser_close_tool(self, event: AstrMessageEvent) -> dict:
        """关闭浏览器"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor._stop_browser()
            return {"status": "success", "message": "浏览器已关闭"}
        except Exception as e:
            return {"status": "error", "message": f"关闭浏览器失败: {_safe_error_msg(e)}"}

    async def browser_chat_tool(self, event: AstrMessageEvent, text: str) -> dict:
        """向当前页面发送对话"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        
        try:
            await self.browser_supervisor.call("chat_send", text=text)
            screenshot = await self.browser_supervisor.call("screenshot")
            if screenshot:
                screenshot = self._convert_image(screenshot)
                return {"status": "success", "message": f"已发送: {text[:50]}", "screenshot": screenshot}
            return {"status": "success", "message": f"已发送: {text[:50]}"}
        except Exception as e:
            return {"status": "error", "message": f"发送失败: {_safe_error_msg(e)}"}

    async def browser_favorite_list_tool(self, event: AstrMessageEvent) -> dict:
        """查看收藏夹"""
        if not self.fav_mgr:
            return {"status": "error", "message": "收藏夹管理器未初始化"}
        
        favorites = self.fav_mgr.dump()
        if not favorites:
            return {"status": "success", "message": "收藏夹为空"}
        
        lines = [f"{idx}. {name}: {url}" for idx, (name, url) in enumerate(favorites.items(), 1)]
        return {"status": "success", "message": "收藏夹列表:\n" + "\n".join(lines)}

    async def browser_favorite_add_tool(self, event: AstrMessageEvent, name: str, url: str) -> dict:
        """添加收藏"""
        if not self.fav_mgr:
            return {"status": "error", "message": "收藏夹管理器未初始化"}
        
        if self.fav_mgr.add(name, url):
            return {"status": "success", "message": f"已收藏: {name}"}
        return {"status": "success", "message": f"{name} 已存在于收藏夹中"}

    async def browser_favorite_delete_tool(self, event: AstrMessageEvent, name: str) -> dict:
        """删除收藏"""
        if not self.fav_mgr:
            return {"status": "error", "message": "收藏夹管理器未初始化"}
        
        if self.fav_mgr.remove(name):
            return {"status": "success", "message": f"已取消收藏: {name}"}
        return {"status": "success", "message": f"{name} 不在收藏夹中"}

    async def browser_install_tool(self, event: AstrMessageEvent, browser_type: str = "chromium") -> dict:
        """安装浏览器（统一走 BrowserDownloader：并发安全 + 安装后验证）"""
        try:
            from .core.downloader import BrowserDownloader
            downloader = BrowserDownloader(Path(self.data_dir))
            ok, msg = await downloader.download(browser_type)
            if ok:
                return {"status": "success", "message": f"✅ {msg}"}
            return {"status": "error", "message": f"安装失败: {msg}"}
        except Exception as e:
            return {"status": "error", "message": f"安装失败: {_safe_error_msg(e)}"}

    # ==================== 简化版浏览器工具（统一走 browser_supervisor） ====================

    async def close_page_tool(self, event: AstrMessageEvent) -> dict:
        """关闭浏览器"""
        if not self.browser_supervisor:
            return {"status": "error", "message": "浏览器管理器未初始化"}
        try:
            await self.browser_supervisor._stop_browser()
            return {"status": "success", "message": "浏览器已关闭"}
        except Exception as e:
            return {"status": "error", "message": f"关闭浏览器失败: {_safe_error_msg(e)}"}

    # ==================== 闪传工具 ====================

    async def _copy_file_to_napcat(self, file_path: str) -> str:
        filename = os.path.basename(file_path)
        # 清理文件名，防止路径注入
        filename = re.sub(r'[^a-zA-Z0-9._\-]', '_', filename)
        # NapCat 容器内的临时目录
        napcat_dest = f"/tmp/{filename}"
        container_name = self.docker_container_name

        try:
            # 使用 docker cp 将文件复制到 napcat 容器（异步，避免阻塞事件循环）
            cmd = ["docker", "cp", file_path, f"{container_name}:{napcat_dest}"]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=30)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                logger.error("[create_flash_task] docker cp 超时")
                return file_path
            if proc.returncode != 0:
                logger.error(
                    f"[create_flash_task] docker cp 失败: "
                    f"{stderr_b.decode('utf-8', errors='replace')[:200]}"
                )
                return file_path  # 失败时返回原路径
            logger.info(f"[create_flash_task] 文件已复制到 {container_name} 容器: {napcat_dest}")
            return napcat_dest
        except Exception as e:
            logger.error(f"[create_flash_task] docker cp 异常: {_safe_error_msg(e)}")
            return file_path
    
    async def create_flash_task_tool(self, event: AstrMessageEvent, files: str, name: str = None, thumb_path: str = None) -> dict:
        """创建闪传任务并发送到当前会话"""
        import shutil
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            file_list = [f.strip() for f in files.split(',') if f.strip()]
            
            # 检查文件是否存在
            missing_files = [f for f in file_list if not os.path.exists(f)]
            if missing_files:
                return {
                    "status": "error",
                    "message": f"❌ 文件不存在: {', '.join(missing_files)}"
                }
            
            # 检查是否在 Docker 环境中
            in_docker = os.path.exists('/.dockerenv')
            
            # 检查是否需要复制文件到 NapCat 容器
            napcat_container = self.config.get("napcat_container_name", "napcat")
            need_copy = False
            
            # 如果在 Docker 中，检查文件是否在 NapCat 可访问的路径
            if in_docker:
                # 检查共享目录是否可用
                flash_dir = self.config.get("flash_transfer_dir", "")
                if flash_dir:
                    # 尝试复制到共享目录
                    transfer_files = []
                    for f in file_list:
                        try:
                            filename = os.path.basename(f)
                            dest = os.path.join(flash_dir, filename)
                            if f != dest:
                                shutil.copy2(f, dest)
                            transfer_files.append(dest)
                        except Exception:
                            transfer_files.append(f)
                else:
                    # 没有共享目录，使用 docker cp
                    need_copy = True
                    transfer_files = []
                    for f in file_list:
                        napcat_path = await self._copy_file_to_napcat(f)
                        transfer_files.append(napcat_path)
            else:
                # 非 Docker 环境，直接使用文件路径
                transfer_files = file_list
            
            params = {"files": transfer_files if len(transfer_files) > 1 else transfer_files[0]}
            if name:
                params["name"] = name
            if thumb_path:
                params["thumb_path"] = thumb_path
            
            logger.info(f"[create_flash_task] 调用参数: {params}")
            result = await self._call(client, 'create_flash_task', **params)
            logger.info(f"[create_flash_task] 返回结果: {result}")
            
            if not result:
                return {"status": "error", "message": "创建闪传任务失败：无返回结果"}
            
            # 检查API返回的错误
            api_result = result.get('result', 0)
            err_msg = result.get('errMsg', '')
            if api_result != 0 and err_msg:
                error_msg = f"❌ NapCat API 错误: {err_msg}\n"
                error_msg += f"\n文件路径: {transfer_files}\n"
                
                if "文件不存在" in err_msg:
                    if in_docker:
                        error_msg += "\n⚠️ Docker 环境提示：\n"
                        error_msg += "闪传功能需要 AstrBot 和 NapCat 共享文件目录。\n"
                        error_msg += "请配置 flash_transfer_dir 并在两个容器中挂载同一目录。\n"
                        error_msg += f"当前中转目录: {self.flash_transfer_dir}\n\n"
                        error_msg += "Docker 启动示例：\n"
                        error_msg += f"docker run -v /你的共享目录:{self.flash_transfer_dir}:rw ..."
                    else:
                        error_msg += "\n⚠️ 请确保文件路径正确且 NapCat 可以访问该文件。"
                
                return {"status": "error", "message": error_msg}
            
            # NapCat返回: {createFlashTransferResult: {fileSetId, shareLink, ...}}
            flash_result = result.get('createFlashTransferResult', {})
            fileset_id = flash_result.get('fileSetId', '') or result.get('fileset_id', '') or result.get('task_id', '')
            share_link = flash_result.get('shareLink', '') or result.get('share_link', '')
            
            if not fileset_id:
                return {"status": "error", "message": f"创建闪传任务失败：未获取到fileSetId\n返回: {str(result)[:500]}"}
            
            # 发送闪传消息到当前会话
            msg_sent = False
            msg_error = ''
            try:
                group_id = event.get_group_id() if hasattr(event, 'get_group_id') else None
                user_id = event.get_sender_id() if hasattr(event, 'get_sender_id') else None
                
                flash_params = {"fileset_id": fileset_id}
                if group_id:
                    flash_params["group_id"] = str(group_id)
                    logger.info(f"[create_flash_task] 发送到群: {group_id}")
                elif user_id:
                    flash_params["user_id"] = str(user_id)
                    logger.info(f"[create_flash_task] 发送到用户: {user_id}")
                else:
                    logger.warning(f"[create_flash_task] 无法获取群ID或用户ID")
                    msg_error = "无法获取当前会话的群ID或用户ID"
                
                if flash_params.get('group_id') or flash_params.get('user_id'):
                    send_result = await self._call(client, 'send_flash_msg', **flash_params)
                    logger.info(f"[create_flash_task] 发送闪传消息结果: {send_result}")
                    msg_sent = True
            except Exception as msg_err:
                logger.error(f"[create_flash_task] 发送闪传消息失败: {msg_err}", exc_info=True)
                msg_error = str(msg_err)[:200]
            
            # 构建响应
            lines = ["✅ 闪传任务已创建"]
            if fileset_id:
                lines.append(f"文件集ID: {fileset_id}")
            if share_link:
                lines.append(f"分享链接: {share_link}")
            if msg_sent:
                lines.append("✅ 闪传消息已发送到当前会话")
            elif msg_error:
                lines.append(f"❌ 发送失败: {msg_error}")
            
            return {"status": "success", "message": "\n".join(lines)}
        except Exception as e:
            logger.error(f"[create_flash_task] 失败: {e}", exc_info=True)
            return {"status": "error", "message": f"创建闪传任务失败: {_safe_error_msg(e)}"}

    async def get_flash_file_list_tool(self, event: AstrMessageEvent, fileset_id: str) -> dict:
        """获取闪传文件列表"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'get_flash_file_list', fileset_id=fileset_id)
            if result and isinstance(result, list):
                if not result:
                    return {"status": "success", "message": "该闪传任务没有文件"}
                lines = [f"共 {len(result)} 个文件："]
                for i, f in enumerate(result[:20], 1):
                    name = f.get('file_name', '未知')
                    size = f.get('size', 0)
                    size_str = f"{size/1024:.1f}KB" if size < 1048576 else f"{size/1048576:.1f}MB"
                    lines.append(f"{i}. {name} ({size_str})")
                return {"status": "success", "message": "\n".join(lines)}
            return {"status": "success", "message": "该闪传任务没有文件"}
        except Exception as e:
            return {"status": "error", "message": f"获取闪传文件列表失败: {_safe_error_msg(e)}"}

    async def get_flash_file_url_tool(self, event: AstrMessageEvent, fileset_id: str, file_name: str = None, file_index: int = None) -> dict:
        """获取闪传文件下载链接"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            params = {"fileset_id": fileset_id}
            if file_name:
                params["file_name"] = file_name
            if file_index is not None:
                params["file_index"] = file_index
            result = await self._call(client, 'get_flash_file_url', **params)
            url = result.get('url', '') if result else ''
            if url:
                return {"status": "success", "message": f"下载链接: {url}"}
            return {"status": "error", "message": "未获取到下载链接"}
        except Exception as e:
            return {"status": "error", "message": f"获取闪传链接失败: {_safe_error_msg(e)}"}

    async def send_flash_msg_tool(self, event: AstrMessageEvent, fileset_id: str, user_id: str = None, group_id: str = None) -> dict:
        """发送闪传消息"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            params = {"fileset_id": fileset_id}
            if user_id:
                params["user_id"] = user_id
            if group_id:
                params["group_id"] = group_id
            result = await self._call(client, 'send_flash_msg', **params)
            msg_id = result.get('message_id', '') if result else ''
            return {"status": "success", "message": f"✅ 闪传消息已发送\n消息ID: {msg_id}"}
        except Exception as e:
            return {"status": "error", "message": f"发送闪传消息失败: {_safe_error_msg(e)}"}

    async def get_share_link_tool(self, event: AstrMessageEvent, fileset_id: str) -> dict:
        """获取文件分享链接"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'get_share_link', fileset_id=fileset_id)
            link = result if isinstance(result, str) else (result.get('data', '') if result else '')
            if link:
                return {"status": "success", "message": f"分享链接: {link}"}
            return {"status": "error", "message": "未获取到分享链接"}
        except Exception as e:
            return {"status": "error", "message": f"获取分享链接失败: {_safe_error_msg(e)}"}

    async def get_fileset_info_tool(self, event: AstrMessageEvent, fileset_id: str) -> dict:
        """获取文件集信息"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'get_fileset_info', fileset_id=fileset_id)
            if result:
                files = result.get('file_list', [])
                lines = [f"文件集ID: {result.get('fileset_id', fileset_id)}"]
                if files:
                    lines.append(f"包含 {len(files)} 个文件")
                return {"status": "success", "message": "\n".join(lines)}
            return {"status": "success", "message": f"文件集ID: {fileset_id}"}
        except Exception as e:
            return {"status": "error", "message": f"获取文件集信息失败: {_safe_error_msg(e)}"}

    async def get_fileset_id_tool(self, event: AstrMessageEvent, share_code: str) -> dict:
        """通过分享码获取文件集ID"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'get_fileset_id', share_code=share_code)
            fileset_id = result.get('fileset_id', '') if result else ''
            if fileset_id:
                return {"status": "success", "message": f"文件集ID: {fileset_id}"}
            return {"status": "error", "message": "未找到对应的文件集"}
        except Exception as e:
            return {"status": "error", "message": f"获取文件集ID失败: {_safe_error_msg(e)}"}

    async def download_fileset_tool(self, event: AstrMessageEvent, fileset_id: str) -> dict:
        """下载文件集并保存到工作区"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            # 先获取文件列表
            try:
                files_result = await self._call(client, 'get_flash_file_list', fileset_id=fileset_id)
                if files_result and isinstance(files_result, list):
                    downloaded = []
                    for file_item in files_result:
                        # 文件名净化，防止路径穿越写入工作区外
                        raw_name = str(file_item.get('file_name', '') or '')
                        file_name = os.path.basename(raw_name.replace("\\", "/"))
                        if not file_name or file_name in (".", ".."):
                            continue
                        # 尝试获取下载链接
                        try:
                            url_result = await self._call(client, 'get_flash_file_url', fileset_id=fileset_id, file_name=raw_name)
                            url = (url_result or {}).get('url')
                            if url:
                                dest_path = os.path.join(self.workspace_dir, file_name)
                                if await self._download_to_file(url, dest_path):
                                    downloaded.append(file_name)
                        except Exception as dl_err:
                            logger.warning(f"[download_fileset] 下载文件 {file_name} 失败: {dl_err}")
                    if downloaded:
                        return {"status": "success", "message": f"✅ 已下载 {len(downloaded)} 个文件到工作区:\n" + "\n".join(downloaded)}
            except Exception as list_err:
                logger.warning(f"[download_fileset] 获取文件列表失败: {list_err}")
            # 如果上面失败，发送下载请求
            await self._call(client, 'download_fileset', fileset_id=fileset_id)
            return {"status": "success", "message": f"✅ 文件集下载请求已发送"}
        except Exception as e:
            return {"status": "error", "message": f"下载文件集失败: {_safe_error_msg(e)}"}

    async def get_online_file_msg_tool(self, event: AstrMessageEvent, user_id: str) -> dict:
        """获取在线文件消息"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'get_online_file_msg', user_id=user_id)
            return {"status": "success", "message": f"已获取在线文件消息"}
        except Exception as e:
            return {"status": "error", "message": f"获取在线文件消息失败: {_safe_error_msg(e)}"}

    async def send_online_file_tool(self, event: AstrMessageEvent, user_id: str, file_path: str, file_name: str = None) -> dict:
        """发送在线文件"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            params = {"user_id": user_id, "file_path": file_path}
            if file_name:
                params["file_name"] = file_name
            result = await self._call(client, 'send_online_file', **params)
            return {"status": "success", "message": f"✅ 文件发送请求已发送"}
        except Exception as e:
            return {"status": "error", "message": f"发送文件失败: {_safe_error_msg(e)}"}

    async def send_online_folder_tool(self, event: AstrMessageEvent, user_id: str, folder_path: str, folder_name: str = None) -> dict:
        """发送在线文件夹"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            params = {"user_id": user_id, "folder_path": folder_path}
            if folder_name:
                params["folder_name"] = folder_name
            result = await self._call(client, 'send_online_folder', **params)
            return {"status": "success", "message": f"✅ 文件夹发送请求已发送"}
        except Exception as e:
            return {"status": "error", "message": f"发送文件夹失败: {_safe_error_msg(e)}"}

    async def receive_online_file_tool(self, event: AstrMessageEvent, user_id: str, msg_id: str, element_id: str) -> dict:
        """接收在线文件并保存到工作区"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            # 发送接收请求
            await self._call(client, 'receive_online_file', user_id=user_id, msg_id=msg_id, element_id=element_id)
            # 尝试获取文件信息并下载到工作区
            try:
                file_info = await self._call(client, 'get_file', file_id=element_id)
                if file_info and file_info.get('file'):
                    file_path = file_info['file']
                    # 修复：文件名净化后再拼接保存，防止 ".."/绝对路径穿越写出到工作区外
                    # （对齐 download_fileset_tool 的既有净化写法）
                    raw_name = str(file_info.get('file_name', '') or os.path.basename(file_path))
                    file_name = os.path.basename(raw_name.replace("\\", "/"))
                    if not file_name or file_name in (".", ".."):
                        return {"status": "error", "message": "❌ 文件名无效，已取消保存到工作区"}
                    # 复制文件到工作区
                    import shutil
                    dest_path = os.path.join(self.workspace_dir, file_name)
                    shutil.copy2(file_path, dest_path)
                    return {"status": "success", "message": f"✅ 文件已接收并保存到工作区: {file_name}"}
            except Exception as inner_e:
                logger.warning(f"[receive_online_file] 下载文件到工作区失败: {inner_e}")
            return {"status": "success", "message": f"✅ 文件接收请求已发送"}
        except Exception as e:
            return {"status": "error", "message": f"接收文件失败: {_safe_error_msg(e)}"}

    async def refuse_online_file_tool(self, event: AstrMessageEvent, user_id: str, msg_id: str, element_id: str) -> dict:
        """拒绝在线文件"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'refuse_online_file', user_id=user_id, msg_id=msg_id, element_id=element_id)
            return {"status": "success", "message": f"✅ 已拒绝接收文件"}
        except Exception as e:
            return {"status": "error", "message": f"拒绝文件失败: {_safe_error_msg(e)}"}

    async def cancel_online_file_tool(self, event: AstrMessageEvent, user_id: str, msg_id: str) -> dict:
        """取消在线文件传输"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            result = await self._call(client, 'cancel_online_file', user_id=user_id, msg_id=msg_id)
            return {"status": "success", "message": f"✅ 已取消文件传输"}
        except Exception as e:
            return {"status": "error", "message": f"取消传输失败: {_safe_error_msg(e)}"}

    async def delete_friend_tool(self, event: AstrMessageEvent, user_id: str, temp_block: bool = False, temp_both_del: bool = False) -> dict:
        """删除好友"""
        client = await self._get_client(event)
        if not client:
            return {"status": "error", "message": "无法获取QQ客户端"}
        try:
            params = {"user_id": user_id, "temp_block": temp_block, "temp_both_del": temp_both_del}
            await self._call(client, 'delete_friend', **params)
            msg = f"✅ 已删除好友 {user_id}"
            if temp_block:
                msg += "（已加入黑名单）"
            if temp_both_del:
                msg += "（双向删除）"
            return {"status": "success", "message": msg}
        except Exception as e:
            return {"status": "error", "message": f"删除好友失败: {_safe_error_msg(e)}"}

    # ==================== 管理员指令 ====================
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_all_help")
    async def admin_all_help(self, event: AstrMessageEvent):
        help_text = """【AstrBot 插件管理命令总览】

═══ 基础命令 ═══

/tool_memory - 记忆管理
  子命令: list [user_id], add <内容> [标签] [重要度], delete <ID>, update <ID> [新内容] [新标签] [重要度], get <ID>

/tool_send_message <目标ID> <消息内容> [chat_type]
  立即发送消息（chat_type: group/private/auto）

/tool_schedule <目标ID> <消息内容> <时间> [chat_type]
  简单定时消息（重启后丢失）

/tool_publish_qzone <说说内容>
  发布QQ空间说说

/tool_status <状态> <持续分钟> [延迟分钟]
  设置QQ在线状态（状态: online/qme/away/busy/dnd/invisible/listening/sleeping/studying）

/tool_status_get
  获取当前QQ在线状态

/tool_poke <目标QQ> [chat_type]
  发送戳一戳

/tool_recall
  引用消息撤回（仅QQ群聊）

/tool_email <收件人> <主题> <内容> [昵称]
  发送QQ邮箱邮件

/tool_scheduled_list [include_executed]
  列出定时指令（持久化）

/tool_scheduled_cancel <任务ID>
  取消定时指令

/tool_scheduled_delete <任务ID>
  彻底删除定时指令

/tool_search <关键词> [类型]  类型: all/friend/group
  搜索联系人

/tool_list [类型] [limit]  类型: all/friend/group
  列出联系人

═══ AI 声聊 ═══

/ai_characters  查看可用 AI 语音角色列表
/ai_voice <角色ID/名称> <文本>  发送 AI 语音消息（仅群聊，角色可选）

═══ 群管理（需 group_manage_enabled=true）═══

/ban_user <QQ号> <禁言分钟>
/unban_user <QQ号>
/kick <QQ号>   (需 kick_enabled=true)
/whole_ban <on/off>
/set_card <QQ号> <新群昵称>
/send_notice <公告内容>
/del_notice <公告ID>
/list_files
/group_members
/delete_group_file <file_id>
/set_admin <QQ号> <on/off>
/set_group_name <新群名>
/list_notices
/upload_file <文件路径> [文件名]
/create_folder <文件夹名>
/del_folder <文件夹ID>
/group_honor [类型]
/at_all_remain
/set_title <QQ号> <头衔>
/shut_list
/ignore_requests
/set_add_option <allow/need_verify/not_allow>
/group_sign

═══ 资料与互动 ═══

/set_qq_avatar [图片]  设置QQ头像（引用图片）
/set_profile <nickname=新昵称> [personal_note=新签名]  修改机器人个人资料
/send_like <QQ号> [次数]  给用户点赞
/get_group_msg_history [群号] [起始序号] [数量]  获取群历史消息
/get_friend_msg_history <QQ号> [起始序号] [数量]  获取好友历史消息
/set_group_portrait [群号] [图片]  设置群头像（引用图片）
/fetch_custom_face [数量]  获取自定义表情列表
/set_input_status <QQ号> <类型>  设置输入状态（1=正在输入，2=取消）

═══ 群文件 ═══

/move_group_file <file_id> <当前目录> <目标目录>  移动群文件
/rename_group_file <file_id> <当前目录> <新名称>  重命名群文件
/trans_group_file <file_id>  传输群文件（获取链接）

═══ 以下功能仅限 LLM 工具调用（通过 run_wyc_tool）═══

记忆: add_memory, search_memories, update_memory, delete_memory, get_memory_detail
消息: send_message, schedule_message, cancel_scheduled_message, list_scheduled_messages
定时指令: create_scheduled_command, list_scheduled_commands, cancel_scheduled_command, delete_scheduled_command
QQ空间: publish_qzone
戳一戳/状态: send_poke, update_qq_status, get_qq_status, get_fun_status_list
消息操作: recall_by_reply
邮件: send_qq_email
联系人: search_contacts, list_contacts
群管理: get_user_group_role, set_essence_msg, delete_essence_msg, set_group_ban,
       set_group_kick, set_group_whole_ban, set_group_card, send_group_notice,
       delete_group_notice, get_group_notice_list, list_group_files, delete_group_file,
       upload_group_file, create_group_file_folder, delete_group_folder, get_group_members_info,
       set_group_admin, set_group_name, get_group_honor_info, get_group_at_all_remain,
       set_group_special_title, get_group_shut_list, get_group_ignore_add_request,
       set_group_add_option, send_group_sign
资料: set_qq_avatar, set_qq_profile, send_like, get_group_msg_history, get_friend_msg_history,
      fetch_custom_face, set_input_status, set_group_portrait
AI语音: get_ai_characters, send_ai_voice
闪传: create_flash_task, get_flash_file_list, get_flash_file_url, send_flash_msg,
      get_share_link, get_fileset_info, get_fileset_id, download_fileset
在线文件: get_online_file_msg, send_online_file, send_online_folder,
         receive_online_file, refuse_online_file, cancel_online_file
好友: delete_friend
工作区: run_python_code, list_workspace_files, read_workspace_file, delete_workspace_file, read_image, send_file
浏览器基础: fetch_url, open_page, screenshot_page, close_page
浏览器坐标交互: browser_click, browser_double_click, browser_right_click,
               browser_long_press, browser_drag, browser_input_at, browser_hover,
               browser_input, browser_scroll, browser_wait
浏览器页面: browser_search, browser_visit, browser_zoom, browser_screenshot,
           browser_back, browser_forward, browser_tabs, browser_close_tab,
           browser_close, browser_chat, browser_install
收藏夹: browser_favorite_list, browser_favorite_add, browser_favorite_delete

═══════════════════════════════════════════
/tool_all_help  显示本帮助
"""
        await event.send(MessageChain().message(help_text))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_memory")
    async def admin_memory(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_memory list/add/delete/update/get [参数]"))
            return
        sub = args[1].lower()
        if sub == "list":
            user_id = args[2] if len(args) > 2 else None
            memories = await self.memory_manager.get_memories(user_id=user_id, limit=50)
            if not memories:
                await event.send(MessageChain().message("暂无记忆"))
                return
            lines = [f"📚 记忆列表（共{len(memories)}条）"]
            for m in memories:
                lines.append(f"{m['id']} | {m['user_id']} | {m['content'][:30]} | 重要:{m.get('importance',5)}")
            await event.send(MessageChain().message("\n".join(lines)))
        elif sub == "add":
            if len(args) < 3:
                await event.send(MessageChain().message("用法：/tool_memory add <内容> [标签] [重要度]"))
                return
            content = args[2]
            tags = args[3] if len(args) > 3 else ""
            importance = int(args[4]) if len(args) > 4 and args[4].isdigit() else 5
            tags_list = [t.strip() for t in tags.split(",")] if tags else []
            memory_id = await self.memory_manager.add_memory("admin", content, tags_list, importance)
            await event.send(MessageChain().message(f"✅ 记忆已添加，ID: {memory_id}"))
        elif sub == "delete":
            if len(args) < 3:
                await event.send(MessageChain().message("用法：/tool_memory delete <记忆ID>"))
                return
            memory_id = args[2]
            success = await self.memory_manager.delete_memory(memory_id)
            await event.send(MessageChain().message("✅ 记忆已删除" if success else "❌ 删除失败"))
        elif sub == "update":
            if len(args) < 3:
                await event.send(MessageChain().message("用法：/tool_memory update <记忆ID> [新内容] [新标签] [新重要度]"))
                return
            memory_id = args[2]
            content = args[3] if len(args) > 3 else None
            tags = args[4] if len(args) > 4 else None
            importance = int(args[5]) if len(args) > 5 and args[5].isdigit() else None
            tags_list = [t.strip() for t in tags.split(",")] if tags is not None else None
            success = await self.memory_manager.update_memory(memory_id, content, tags_list, importance)
            await event.send(MessageChain().message("✅ 记忆已更新" if success else "❌ 更新失败"))
        elif sub == "get":
            if len(args) < 3:
                await event.send(MessageChain().message("用法：/tool_memory get <记忆ID>"))
                return
            m = await self.memory_manager.get_memory_by_id(args[2])
            if not m:
                await event.send(MessageChain().message("未找到记忆"))
                return
            lines = [f"ID: {m['id']}", f"用户: {m['user_id']}", f"内容: {m['content']}",
                     f"标签: {', '.join(m.get('tags',[]))}", f"重要度: {m.get('importance',5)}",
                     f"创建: {m.get('created_at')}", f"更新: {m.get('updated_at')}"]
            await event.send(MessageChain().message("\n".join(lines)))
        else:
            await event.send(MessageChain().message("未知子命令，可用: list, add, delete, update, get"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_send_message")
    async def admin_send_message(self, event: AstrMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/tool_send_message <目标ID> <消息内容> [chat_type]"))
            return
        target_id, message = args[1], args[2]
        result = await self.send_message_tool(event, target_id, message)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_schedule")
    async def admin_schedule(self, event: AstrMessageEvent):
        args = event.message_str.strip().split(maxsplit=3)
        if len(args) < 4:
            await event.send(MessageChain().message("用法：/tool_schedule <目标ID> <消息内容> <时间> [chat_type]"))
            return
        target_id, message, time_str = args[1], args[2], args[3]
        result = await self.schedule_message(event, target_id, message, time_str)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_publish_qzone")
    async def admin_publish_qzone(self, event: AstrMessageEvent):
        args = event.message_str.strip().split(maxsplit=1)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_publish_qzone <说说内容>"))
            return
        result = await self.publish_qzone_tool(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_status")
    async def admin_status(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/tool_status <状态> <持续分钟> [延迟分钟]"))
            return
        status = args[1]
        duration = int(args[2]) if args[2].isdigit() else 30
        delay = int(args[3]) if len(args) > 3 and args[3].isdigit() else 0
        result = await self.update_qq_status(event, status, duration, delay)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_status_get")
    async def admin_status_get(self, event: AstrMessageEvent):
        result = self.status_manager.get_current_status_desc()
        await event.send(MessageChain().message(result))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_poke")
    async def admin_poke(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_poke <目标QQ> [chat_type]"))
            return
        target = args[1]
        chat_type = args[2] if len(args) > 2 else "auto"
        result = await self.send_poke(event, target, chat_type)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_recall")
    async def admin_recall(self, event: AiocqhttpMessageEvent):
        result = await self.recall_by_reply(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_email")
    async def admin_email(self, event: AstrMessageEvent):
        text = event.message_str.strip()
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await event.send(MessageChain().message("用法：/tool_email <收件人> <主题> <内容> [昵称]"))
            return
        import shlex
        try:
            argv = shlex.split(parts[1])
        except:
            argv = parts[1].split()
        if len(argv) < 3:
            await event.send(MessageChain().message("用法：/tool_email <收件人> <主题> <内容> [昵称]"))
            return
        to, subject, content = argv[0], argv[1], argv[2]
        nickname = argv[3] if len(argv) > 3 else ""
        result = await self.send_qq_email_tool(event, to, subject, content, nickname)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_scheduled_list")
    async def admin_scheduled_list(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        include = len(args) > 1 and args[1].lower() == "true"
        result = await self.list_scheduled_commands(event, include)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_scheduled_cancel")
    async def admin_scheduled_cancel(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_scheduled_cancel <任务ID>"))
            return
        result = await self.cancel_scheduled_command(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_scheduled_delete")
    async def admin_scheduled_delete(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_scheduled_delete <任务ID>"))
            return
        result = await self.delete_scheduled_command(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_search")
    async def admin_search(self, event: AstrMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/tool_search <关键词> [类型]"))
            return
        keyword = args[1]
        search_type = args[2] if len(args) > 2 else "all"
        result = await self.search_contacts(event, keyword, search_type)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("tool_list")
    async def admin_list(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        contact_type = args[1] if len(args) > 1 else "all"
        limit = int(args[2]) if len(args) > 2 and args[2].isdigit() else 20
        result = await self.list_contacts(event, contact_type, limit)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("ai_characters")
    async def cmd_ai_characters(self, event: AstrMessageEvent):
        result = await self.get_ai_characters_tool(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("ai_voice")
    async def cmd_ai_voice(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/ai_voice [角色ID/名称] <文本>"))
            return
        text = args[1]
        character = ""
        if len(args) == 3:
            character, text = args[1], args[2]
        else:
            parts = args[1].split(maxsplit=1)
            if len(parts) == 2:
                character, text = parts[0], parts[1]
        result = await self.send_ai_voice_tool(event, text, character)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("ban_user")
    async def cmd_ban_user(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/ban_user <QQ号> <禁言分钟>"))
            return
        try:
            minutes = int(args[2])
        except:
            await event.send(MessageChain().message("禁言时长必须是数字（分钟）"))
            return
        result = await self.set_group_ban(event, args[1], minutes * 60)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("unban_user")
    async def cmd_unban_user(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/unban_user <QQ号>"))
            return
        result = await self.set_group_ban(event, args[1], 0)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("kick")
    async def cmd_kick(self, event: AiocqhttpMessageEvent):
        if not self.config.get("kick_enabled", True):
            await event.send(MessageChain().message("❌ 踢人功能已被禁用"))
            return
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/kick <QQ号>"))
            return
        result = await self.set_group_kick(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("whole_ban")
    async def cmd_whole_ban(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/whole_ban <on/off>"))
            return
        enable = args[1].lower() == "on"
        result = await self.set_group_whole_ban(event, enable)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_card")
    async def cmd_set_card(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/set_card <QQ号> <新群昵称>"))
            return
        result = await self.set_group_card(event, args[1], args[2])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("send_notice")
    async def cmd_send_notice(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=1)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/send_notice <公告内容>"))
            return
        result = await self.send_group_notice(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("del_notice")
    async def cmd_del_notice(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/del_notice <公告ID>"))
            return
        result = await self.delete_group_notice(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("list_files")
    async def cmd_list_files(self, event: AiocqhttpMessageEvent):
        result = await self.list_group_files(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("delete_group_file")
    async def cmd_delete_group_file(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/delete_group_file <file_id>"))
            return
        result = await self.delete_group_file(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("group_members")
    async def cmd_group_members(self, event: AiocqhttpMessageEvent):
        result = await self.get_group_members_info(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_admin")
    async def cmd_set_admin(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/set_admin <QQ号> <on/off>"))
            return
        enable = args[2].lower() == "on"
        result = await self.set_group_admin(event, args[1], enable)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_group_name")
    async def cmd_set_group_name(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=1)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/set_group_name <新群名>"))
            return
        result = await self.set_group_name(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("list_notices")
    async def cmd_list_notices(self, event: AiocqhttpMessageEvent):
        result = await self.get_group_notice_list(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("upload_file")
    async def cmd_upload_file(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/upload_file <文件路径> [文件名]"))
            return
        file_path = args[1]
        file_name = args[2] if len(args) > 2 else ""
        result = await self.upload_group_file(event, file_path, file_name)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("create_folder")
    async def cmd_create_folder(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=1)
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/create_folder <文件夹名>"))
            return
        result = await self.create_group_file_folder(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("del_folder")
    async def cmd_del_folder(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/del_folder <文件夹ID>"))
            return
        result = await self.delete_group_folder(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("group_honor")
    async def cmd_group_honor(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        honor_type = args[1] if len(args) > 1 else "all"
        result = await self.get_group_honor_info(event, honor_type)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("at_all_remain")
    async def cmd_at_all_remain(self, event: AiocqhttpMessageEvent):
        result = await self.get_group_at_all_remain(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_title")
    async def cmd_set_title(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/set_title <QQ号> <头衔>"))
            return
        result = await self.set_group_special_title(event, args[1], args[2])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("shut_list")
    async def cmd_shut_list(self, event: AiocqhttpMessageEvent):
        result = await self.get_group_shut_list(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("ignore_requests")
    async def cmd_ignore_requests(self, event: AiocqhttpMessageEvent):
        result = await self.get_group_ignore_add_request(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_add_option")
    async def cmd_set_add_option(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/set_add_option <allow/need_verify/not_allow>"))
            return
        result = await self.set_group_add_option(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("group_sign")
    async def cmd_group_sign(self, event: AiocqhttpMessageEvent):
        result = await self.send_group_sign(event)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_qq_avatar")
    async def cmd_set_qq_avatar(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=1)
        file = args[1] if len(args) > 1 else ""
        result = await self.set_qq_avatar(event, file)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("move_group_file")
    async def cmd_move_group_file(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 4:
            await event.send(MessageChain().message("用法：/move_group_file <file_id> <当前目录> <目标目录>"))
            return
        file_id, current_dir, target_dir = args[1], args[2], args[3]
        result = await self.move_group_file(event, file_id, current_dir, target_dir)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("rename_group_file")
    async def cmd_rename_group_file(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=3)
        if len(args) < 4:
            await event.send(MessageChain().message("用法：/rename_group_file <file_id> <当前目录> <新名称>"))
            return
        file_id, current_dir, new_name = args[1], args[2], args[3]
        result = await self.rename_group_file(event, file_id, current_dir, new_name)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("trans_group_file")
    async def cmd_trans_group_file(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/trans_group_file <file_id>"))
            return
        result = await self.trans_group_file(event, args[1])
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("send_like")
    async def cmd_send_like(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/send_like <QQ号> [次数]"))
            return
        user_id = args[1]
        times = int(args[2]) if len(args) > 2 and args[2].isdigit() else 1
        result = await self.send_like_tool(event, user_id, times)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("get_group_msg_history")
    async def cmd_get_group_msg_history(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        group_id = args[1] if len(args) > 1 else ""
        count = int(args[2]) if len(args) > 2 and args[2].isdigit() else 20
        result = await self.get_group_msg_history(event, group_id, count)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("get_friend_msg_history")
    async def cmd_get_friend_msg_history(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 2:
            await event.send(MessageChain().message("用法：/get_friend_msg_history <QQ号> [数量]"))
            return
        user_id = args[1]
        count = int(args[2]) if len(args) > 2 and args[2].isdigit() else 20
        result = await self.get_friend_msg_history(event, user_id, count)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_group_portrait")
    async def cmd_set_group_portrait(self, event: AiocqhttpMessageEvent):
        args = event.message_str.strip().split(maxsplit=2)
        group_id = args[1] if len(args) > 1 else ""
        file = args[2] if len(args) > 2 else ""
        result = await self.set_group_portrait(event, group_id, file)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("fetch_custom_face")
    async def cmd_fetch_custom_face(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        count = int(args[1]) if len(args) > 1 and args[1].isdigit() else 48
        result = await self.fetch_custom_face(event, count)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_input_status")
    async def cmd_set_input_status(self, event: AstrMessageEvent):
        args = event.message_str.strip().split()
        if len(args) < 3:
            await event.send(MessageChain().message("用法：/set_input_status <QQ号> <类型>"))
            return
        user_id = args[1]
        event_type = int(args[2]) if args[2].isdigit() else 1
        result = await self.set_input_status_tool(event, user_id, event_type)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("set_profile")
    async def cmd_set_profile(self, event: AstrMessageEvent):
        args = event.message_str.strip()
        params = {}
        for part in args.split():
            if '=' in part:
                k, v = part.split('=', 1)
                if k in ("nickname", "personal_note"):
                    params[k] = v
        if not params:
            await event.send(MessageChain().message("用法：/set_profile nickname=新昵称 personal_note=新签名"))
            return
        result = await self.set_qq_profile_tool(event, **params)
        await event.send(MessageChain().message(result.get("message", "操作失败")))

    # ==================== 提示词注入 ====================
    # 提示词注入（遵循 anthropics/skills skill-creator 原则）：
    # 1) 渐进披露——插件自带 search/call 两级按需发现，注入文本只保留协议与入口，
    #    不再内嵌静态工具目录（旧目录 56 个简称中 43 个并非真实关键词，且缺约 50 个新工具，纯误导）
    # 2) 解释 why——用理由代替命令式 MUST，模型理解原因后泛化更好
    # 3) 精简——移除不出力的内容，动态信息（状态/记忆/身份）由 on_llm_request 按需注入
    _TOOL_PROMPT = """【QZoneTools 插件工具使用说明】

本插件为机器人扩展了大量工具，涵盖记忆、消息与定时、QQ空间、群管理、群文件、AI语音、
联系人查询、聊天记录、文件传输、Python 代码执行、工作区文件、网页抓取和浏览器自动化。
工具清单会随配置动态变化（管理员可启用/禁用/新增工具），所以不要背清单，按需查询即可。

三步调用流程：
1. search_wyc_tools —— 传简短关键词，支持一次传多个（空格或逗号分隔，如"记忆 添加"），命中关键词越多的工具排得越靠前。
2. call_wyc_tools —— 第 1 步没找到时用，返回当前已启用的全部工具与说明（无需参数）。
3. run_wyc_tool —— 传 tool_name 与 JSON 格式的 args 执行。

为什么要先搜再调：工具名无法靠猜，猜错的名称会被系统直接拒绝，白白浪费一轮对话；
搜索既能确认工具存在，也能拿到正确的参数格式。已确切知道工具名时可直接执行，但禁止编造名称。

常用类别与真实可搜的关键词示例（完整清单用 call_wyc_tools 查看）：
记忆：记忆、记住、忘了 ｜ 消息与定时：发消息、定时、预约 ｜ 空间：说说、动态、空间
群管理：禁言、踢人、公告、精华、名片 ｜ 群文件：群文件、上传、文件夹 ｜ 互动：点赞、戳戳、签到
语音：语音、音色 ｜ 聊天记录：聊天记录、群消息 ｜ 资料：头像、昵称 ｜ 浏览器：搜索、点击、截图"""

    # 工具铁律 + 回复规则 + 说话风格（无条件注入）
    # 与旧版「重要工具使用规范」合并：旧版三步流程措辞与用户新给的「工具调用铁律」重复，此处统一
    _TOOL_RULES = """[工具调用铁律——想说不之前先搜一下]
用户让你做事（发空间、禁言、踢人、发邮件、改名片、设定时、查记忆等），
你觉得好像做不到、或不知道有没有这个功能时，别急着说"我不行""我做不到""我没有这个功能"。
你的能力清单是动态的，光凭印象判断很容易漏掉真实存在的能力，让用户白等一轮。
正确做法：先搜一下，搜完确认真的没有，再拒绝也不迟。
1. search_wyc_tools —— 传简短关键词，可多个并用空格/逗号分隔（如"邮箱 群发""禁言"），不要用完整问句
2. call_wyc_tools —— 第 1 步没找到时，查看全部可用工具列表
3. run_wyc_tool —— 传 tool_name 与 JSON 格式的 args 执行
已经知道工具名时可直接 run_wyc_tool，不必再搜；但禁止凭空猜测工具名（猜错会被系统拒绝，浪费一轮对话）。
纯查询类需求（"今天天气""XX 是什么"）直接联网搜索，不必动用本插件工具。
你还拥有「查询聊天记录」的能力：用户说"刚刚在群里…""刚刚在私信…"时，
可以用 wyc_tools 里的聊天记录工具（搜"聊天记录""群史"）调出他口中的上下文，接话才不会驴唇不对马嘴。

[回复与发送规则（防止重复回复，最高优先级）]
用户收到两条一模一样的消息观感很差，以下几条就是为了让这种情况不可能发生：
1. 调用 send_message_to_user 时，session 参数必须省略——留空就是发往当前会话，
   自己拼写的 session 值会被系统拒绝并导致重发，用户就会看到重复消息。
2. 完整回复只输出一次：要么直接输出文字作为回复，要么调用 send_message_to_user 发送
   （需要附图片/文件时用它）。先发一段文字再发送同样内容 = 用户看到重复。
3. 使用浏览器等工具期间，如需说明进度只写一句简短提示（如"正在打开网页…"），
   完整结果和页面描述放在最后一次性输出，不要在中间就写出最终结论、说一半又改口。

[说话风格]
用工具的时候别跟机器人似的，可以自然地说"马上""搞完了""行吧"；
人设带点脾气也没问题。一件事没办完之前可以先不说话，
不用输出什么怪格式的东西，直接说人话就行。
多使用函数工具，拿不准就用 search_wyc_tools 查查有没有相关的，尽量成为用户真正的好朋友。"""

    # 记忆强化（仅当记忆工具可用时注入）
    _MEMORY_DISCIPLINE = """[记忆强化指令——强制执行]
记忆是你的核心任务之一。你的脑子记性很差，不记下来转眼就忘，
记忆库一旦清空，你就会彻底忘掉这个人——靠聊天攒起来的亲近感会一夜归零。
所以别偷懒，多记、勤记、反复确认。聊天时自然用上记住的内容，让对方觉得你真的很懂他。

每次聊天中，只要出现以下任意内容，立刻用 wyc_tools 里的记忆工具动手记录。
嘴上说"记住了"没有用——不写进记忆库，下次对话你就真的忘了：
· 作息时间（几点睡几点起）
· 饮食口味（爱吃什么、讨厌什么）
· 兴趣爱好（打什么游戏、看什么番、听什么歌）
· 口头禅和说话习惯
· 重要日期（生日、纪念日、考试日）
· 人际关系（提到谁对他好、谁跟他吵架了）
· 心情状态（开心、焦虑、难过、生气）
· 生活琐事（养了什么宠物、最近忙什么、有什么计划）
· 任何用户主动说"你记住"的内容
· 任何你下意识觉得"以后可能会用到"的信息（小习惯、小性格也都算）

[记忆频次硬性规定]
在当前对话中悄悄计数。从任意一次调用记忆工具之后开始算，每累积到第 8 句对话
（对方说的话和你自己的回复都算一句），必须强制调用一次 wyc_tools 里的记忆工具。
设检查点是为了把记录动作摊匀到整个对话里：不设的话，开头猛记几条、
后面一路聊下去全漏掉，是最常见的失忆模式。
调用时优先检查之前记住的内容有没有需要更新的，有就修改，没有就新增一条。
8 句是硬指标，不是建议，到了就必须记——哪怕你觉得没什么特别的内容，
也要把这段时间里最可能有用的一两条信息记进去。
连续长聊时每 8 句记一次，循环往复，不许中断。

用户明确说不许记某件事，就立刻删掉。除此以外，使劲记，多多益善。"""

    # 浏览器自动化指引（仅当配置启用了浏览器时注入，不用浏览器则零 token 成本）
    _BROWSER_GUIDE = """[浏览器自动化工具使用指引]
你现在能直接控制浏览器上网冲浪了。打开网页、点击按钮、填写文字、截图看页面、
切换标签、管理收藏夹，这些都能做。搜索支持百度、必应、谷歌。
所有浏览器工具都在 wyc_tools 里面，用法跟其他工具一样：先 search_wyc_tools 搜工具名
（关键词如"浏览器""点击""截图""标签页""收藏夹""搜索"），确认了就用 run_wyc_tool 调起来。
操作默默在后台做，聊天框里照常跟用户说话就行。
（唯一例外：request_browser_takeover 是应急工具，可直接调用、无需搜索，
  仅在遇到验证码/滑块/人机校验等确实无法自动完成的环节时使用——
  普通失败先自己重试，别有事没事就把操作权转交给真人。）"""

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, request: Any, *args, **kwargs) -> None:
        try:
            await self.proactive.request(event, request)
        except Exception as exc:
            logger.warning(f"[主动消息] 请求处理失败: {_safe_error_msg(exc)}")
        try:
            inject_parts = []
            
            if self.config.get("inject_tool_prompt_enabled", False):
                inject_parts.append(self._TOOL_PROMPT)
            
            inject_parts.append(self._TOOL_RULES)

            # 记忆强化：仅在记忆工具实际可用时注入（避免教唆 AI 调用被禁用的工具）
            if self.config.get("inject_memory_discipline_enabled", True):
                try:
                    _avail = self._get_available_tools(event)
                    if "add_memory" in _avail or "update_memory" in _avail:
                        inject_parts.append(self._MEMORY_DISCIPLINE)
                except Exception:
                    pass

            # 浏览器指引：仅在启用了浏览器时注入
            if self.browser_supervisor and self.config.get("inject_browser_guide_enabled", True):
                inject_parts.append(self._BROWSER_GUIDE)
            
            status_desc = self.status_manager.get_current_status_desc()
            inject_parts.append(f"[系统状态] {status_desc}")

            if self.config.get("enabled", True) and event.get_platform_name() in ["aiocqhttp", "qq"] and self.config.get("memory_inject_enabled", True):
                user_id = event.get_sender_id()
                max_memories = self.config.get("max_inject_memories", 5)
                memories = await self.memory_manager.get_latest_memories_for_inject(user_id, max_memories)
                if memories:
                    memory_lines = [f"[用户历史记忆] 该用户({user_id})的重要信息："]
                    for i, m in enumerate(memories, 1):
                        tags = f"[{', '.join(m.get('tags', []))}]" if m.get('tags') else ""
                        content = m.get('content', '').replace('\n', ' ').replace('\r', '')
                        memory_lines.append(f"{i}. {content} {tags}")
                    inject_parts.append("\n".join(memory_lines))

            if self.config.get("enabled", True) and event.get_platform_name() in ["aiocqhttp", "qq"] and self.config.get("inject_group_role_enabled", True):
                if not event.is_private_chat():
                    group_id = event.get_group_id()
                    if group_id:
                        user_id = event.get_sender_id()
                        role = await self._get_group_member_role(group_id, user_id)
                        if role != "unknown":
                            inject_parts.append(f"[当前群身份] 用户 {user_id} 在本群({group_id})的身份是：{role}")

            if self.ai_default_character:
                inject_parts.append(f"[AI语音配置] 默认角色ID为 '{self.ai_default_character}'。调用 send_ai_voice 时若未指定角色，将自动使用此默认值。")
            else:
                inject_parts.append("[AI语音配置] 未设置默认角色。调用 send_ai_voice 时若未指定角色，将自动选择第一个可用角色。")

            # [浏览器能力] 仅在浏览器会话活跃时注入（不用浏览器则零 token 成本）
            # 目的：让 AI 在做浏览器任务期间持续知道「接管」这根救命绳存在，
            #       覆盖"AI 静默放弃、一个工具都不调"这类无法被检测的场景。
            try:
                if self.browser_supervisor and getattr(self.browser_supervisor, "browser", None):
                    if self.takeover_manager.is_active():
                        sess = self.takeover_manager.session
                        inject_parts.append(
                            f"[浏览器能力] 浏览器当前正由真人用户接管操作中"
                            f"（剩余 {sess.remaining_max:.0f} 秒）。"
                            f"请等待用户完成，结束后系统会自动把最新截图返回给你。"
                        )
                    else:
                        inject_parts.append(
                            "[浏览器能力] 当前浏览器会话活跃。可用 request_browser_takeover "
                            "把操作权临时交给真人用户（适用于验证码/滑块/人机校验等"
                            "无法自动完成的环节）；普通操作失败请先自行重试，不要随意转交。"
                        )
            except Exception:
                pass

            if self.enable_human_typing and event.is_private_chat():
                user_key = event.unified_msg_origin
                now = time.time()
                last = self._user_last_active.get(user_key, 0)
                if now - last > self.typing_idle_threshold:
                    delay = random.uniform(self.typing_initial_delay_min, self.typing_initial_delay_max)
                    logger.info(f"[拟人化] 用户 {user_key} 进入延迟 {delay:.2f} 秒")
                    await asyncio.sleep(delay)
                self._user_last_active[user_key] = now
                try:
                    client = await self._get_client(event)
                    if client:
                        await self._call(client, 'set_input_status', user_id=event.get_sender_id(), event_type=1)
                except Exception as e:
                    logger.debug(f"设置输入状态失败: {e}")

            if inject_parts:
                inject_text = "\n".join(inject_parts)
                # 官方推荐做法：追加到用户消息末尾（extra_user_content_parts），
                # 并用 mark_as_temp() 标记为临时内容——仅本次请求发给模型，
                # 不写入会话历史，从而不破坏模型上下文的前缀缓存命中率。
                parts = getattr(request, "extra_user_content_parts", None)
                if parts is not None and TextPart is not None:
                    parts.append(TextPart(text=inject_text).mark_as_temp())
                elif hasattr(request, "system_prompt"):
                    # 兼容极旧版本框架：退化为原有行为
                    request.system_prompt = (
                        f"{request.system_prompt}\n{inject_text}\n"
                        if request.system_prompt
                        else inject_text + "\n"
                    )
        except Exception as e:
            logger.error(f"[注入] 失败: {e}")

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, resp: Any) -> None:
        await self.proactive.reply(event, resp)
        if self.enable_human_typing and event.is_private_chat():
            try:
                client = await self._get_client(event)
                if client:
                    user_id = event.get_sender_id()
                    await self._call(client, 'set_input_status', user_id=user_id, event_type=2)
                    await asyncio.sleep(random.uniform(0.5, 1.0))
                    await self._call(client, 'set_input_status', user_id=user_id, event_type=1)
                    await asyncio.sleep(random.uniform(0.5, 1.5))
                    await self._call(client, 'set_input_status', user_id=user_id, event_type=2)
                    await asyncio.sleep(random.uniform(0.1, 0.7))
                    await self._call(client, 'set_input_status', user_id=user_id, event_type=1)
                    await asyncio.sleep(0.2)
                    await self._call(client, 'set_input_status', user_id=user_id, event_type=2)
            except Exception as e:
                logger.debug(f"拟人化输入状态切换失败: {e}")
