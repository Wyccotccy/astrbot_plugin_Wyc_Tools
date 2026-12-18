# astrbot/core/supervisor.py

import asyncio
import time
import traceback
from pathlib import Path
from typing import Any, Callable

import psutil

from astrbot.api import logger

def _subtree_mem_detail(root_pids: list[int]) -> dict:
    """仅统计本实例的驱动进程树。无根 PID 时不扫描宿主机。"""
    total = 0
    procs = 0
    zombies = 0
    seen: set[int] = set()
    for pid in list(root_pids):
        try:
            root = psutil.Process(pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            continue
        candidates = [root]
        try:
            candidates.extend(root.children(recursive=True))
        except Exception:
            pass
        for proc in candidates:
            try:
                if proc.pid in seen:
                    continue
                seen.add(proc.pid)
                if proc.status() == psutil.STATUS_ZOMBIE:
                    zombies += 1
                    continue
                mi = proc.memory_info()
                total += mi.rss
                procs += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            except Exception:
                continue
    return {
        "rss_mb": total / 1024 / 1024,
        "procs": procs,
        "zombies": zombies,
    }


class BrowserSupervisor:
    """
    纯 asyncio 版本浏览器管理器
    支持：
    - 检查浏览器安装
    - 启动/停止浏览器
    - 内存监控自动重启
    - 闲置自动关闭
    - 异步调用 BrowserCore 方法
    """

    def __init__(self, config: dict, data_dir: str):
        self.config = config
        sup_cfg: dict[str, Any] = config.get("supervisor", {})
        # 整机内存兜底阈值（%）：仅配置显式 >0 才启用，0/负值视为关闭兜底
        # （原实现配 0 会使 mem.percent > 0 恒真，监控循环会反复误关浏览器）
        try:
            self.max_memory_percent = int(sup_cfg.get("max_memory_percent", 90))
        except (TypeError, ValueError):
            self.max_memory_percent = 90
        # 空闲超时下限 30s、监控间隔下限 5s（对齐默认值）：防止配 0/负值
        # 导致监控空转或浏览器刚启动就被判空闲误杀
        try:
            self.idle_timeout = max(30, int(sup_cfg.get("idle_timeout", 90)))
        except (TypeError, ValueError):
            self.idle_timeout = 90
        try:
            self.monitor_interval = max(5.0, float(sup_cfg.get("monitor_interval", 10.0)))
        except (TypeError, ValueError):
            self.monitor_interval = 10.0
        self.browser_type = config.get("browser_type", "firefox")
        self.browser_mode = config.get("browser_mode", "embedded")
        self.verify_browser = config.get("verify_browser", True)
        self.setup_task: asyncio.Task | None = None
        self._verified = False
        self._stopped = False

        self.data_dir = data_dir

        self.browser = None

        self._call_lock = asyncio.Lock()
        self._browser_lock = asyncio.Lock()

        self._last_active: float = time.monotonic()
        # 正在执行的浏览器操作计数：>0 时监控循环跳过空闲关闭（长操作期间
        # _last_active 不会刷新，不能据此误杀执行中的浏览器）
        self._inflight: int = 0
        # 本插件拉起的浏览器进程子树根 pid（见 _record_browser_pids）：
        # 内存统计只统计该子树，避免把宿主机上无关的 Chrome/Firefox 计入
        self._root_pids: list[int] = []
        self._monitor_task: asyncio.Task | None = None

        # 最近一次「自动关闭浏览器」的记录，供 WebUI 提示用户
        self._last_close: dict[str, Any] | None = None
        # 浏览器自身的关闭阈值（MB），0 表示不限制
        self.browser_memory_limit_mb: int = int(
            sup_cfg.get("browser_memory_limit_mb", 0) or 0
        )
        # 接管状态探测钩子：返回 True 时监控循环跳过一切自动关闭
        self._in_takeover: Callable[[], bool] | None = None

    # ---------------- 生命周期 ----------------
    async def start(self):
        """启动监控协程，浏览器暂时不启动"""
        async with self._call_lock:
            self._stopped = False
            if self._monitor_task is None or self._monitor_task.done():
                self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def stop(self):
        """停止浏览器和监控"""
        async with self._call_lock:
            self._stopped = True
            await self._stop_browser()
            if self._monitor_task and not self._monitor_task.done():
                self._monitor_task.cancel()
                try:
                    await self._monitor_task
                except asyncio.CancelledError:
                    pass
                self._monitor_task = None

    # ---------------- 对外调用 ----------------
    async def tabs_if_running(self):
        """只读轮询不启动浏览器，也不重置空闲计时。"""
        async with self._browser_lock:
            core = self.browser
            if self._stopped or core is None:
                return []
        return await core.tabs_detail()

    async def call(self, method: str, **kwargs):
        # 1) 确保浏览器已启动（_start_browser 内部自带 _browser_lock）
        await self._start_browser(method)

        browser = self.browser
        if not browser:
            return None
        func = getattr(browser, method, None)
        if func is None:
            raise AttributeError(f"BrowserCore 没有方法 {method}")

        # 2) 不在锁内执行真正的浏览器操作：
        #    浏览器操作动辄数十秒，持锁会串行化所有并发调用
        self._last_active = time.monotonic()
        # in-flight 计数：执行期间监控循环不得按空闲关闭浏览器
        self._inflight += 1
        try:
            return await func(**kwargs)
        finally:
            self._inflight -= 1
            self._last_active = time.monotonic()

    # ---------------- 内部浏览器启动/重启 ----------------
    async def _start_browser(self, method=""):
        """启动浏览器"""
        async with self._browser_lock:
            if self._stopped:
                raise RuntimeError("浏览器管理器已停止")
            # 检测浏览器安装
            if not self.browser:
                if self.setup_task is not None:
                    self._verified = bool(await asyncio.shield(self.setup_task))
                    self.setup_task = None
                if self.browser_mode != "local_cdp" and self.verify_browser and not self._verified:
                    from .downloader import BrowserDownloader

                    # 传对浏览器目录：否则会去 playwright 默认缓存路径找，
                    # 找不到就白下载一份，找到了也会起一套无关进程
                    browsers_dir = Path(self.data_dir) / "browsers"
                    if not await BrowserDownloader.verify_browser(
                            self.browser_type, browsers_dir=browsers_dir):
                        logger.error(
                            "浏览器未安装或不可用，请先在聊天窗口发送命令：安装浏览器"
                        )
                        raise RuntimeError("浏览器未安装或不可用")

                from .browser import BrowserCore

                self.config["defer_initial_page"] = method in {"search", "new_tab"}
                core = BrowserCore(self.config, Path(self.data_dir))
                try:
                    await core.initialize()
                except (Exception, asyncio.CancelledError):
                    self._verified = False
                    logger.error("[Supervisor] BrowserCore.initialize 失败")
                    try:
                        await asyncio.wait_for(core.terminate(), 10)
                    except Exception as exc:
                        logger.warning(f"[Supervisor] 启动失败后释放资源异常: {exc}")
                    raise
                self._verified = True
                self.browser = core
                self._last_active = time.monotonic()
                self._record_browser_pids()

    def _record_browser_pids(self) -> None:
        """Playwright 无公开 PID 接口。内部结构变化时跳过本实例 RSS 限制。"""
        try:
            pw = self.browser.playwright
            client = getattr(pw.stop.__self__, "_client", None)
            owner = client or pw._impl_obj._connection
            proc = owner._transport._proc
            self._root_pids = [proc.pid]
        except AttributeError:
            self._root_pids = []
            logger.warning("[Supervisor] 驱动 PID 不可用，暂停浏览器 RSS 统计")

    async def _stop_browser(self, reason: str = "", detail: str = "") -> None:
        """停止浏览器。

        :param reason: 关闭原因标识（idle / memory / manual ...），
                       自动关闭时会记录到 _last_close，供 WebUI 提示用户。
        """
        async with self._browser_lock:
            if self.browser:
                try:
                    # terminate 遇僵死浏览器可能永久挂起；限时 10 秒，
                    # 超时记 warning 后继续清理，避免永久持有 _browser_lock
                    await asyncio.wait_for(self.browser.terminate(), 10)
                except asyncio.TimeoutError:
                    logger.warning(
                        "[Supervisor] BrowserCore.terminate 超时（10s），跳过等待继续"
                    )
                except Exception as e:
                    # 记录但不抛出：否则 self.browser 无法置空，会造成状态不一致
                    logger.error(f"[Supervisor] BrowserCore.terminate 失败: {e}")
                finally:
                    self.browser = None
                    # 浏览器已停，本插件进程子树的统计根随之失效
                    self._root_pids = []
                    self._last_active = time.monotonic()
                    if reason:
                        self._last_close = {
                            "reason": reason,
                            "detail": detail,
                            "at": time.time(),
                        }

    # ---------------- 内存快照 ----------------

    def memory_snapshot(self) -> dict:
        """给 WebUI 的内存占用快照。

        字段说明（单位 MB）：
          total     —— 宿主机总内存
          used      —— 宿主机已用内存（含其他所有服务）
          other     —— 除浏览器外的占用
          browser   —— 浏览器进程组占用（含 playwright 驱动）
          threshold —— 触发自动关闭的阈值（按已用百分比换算成 MB）
          percent   —— 当前已用百分比
          limit_percent —— 配置的百分比阈值（<=0 表示整机内存兜底已关闭）
          browser_running —— 浏览器当前是否真的在跑（以进程为准，不看句柄）
        """
        try:
            vm = psutil.virtual_memory()
            total = vm.total / 1024 / 1024
            used = vm.used / 1024 / 1024
            percent = float(vm.percent)
        except Exception:
            total = used = 0.0
            percent = 0.0

        detail = _subtree_mem_detail(self._root_pids)
        browser = detail["rss_mb"]
        engine = getattr(self.browser, "browser", None)
        running = bool(engine and engine.is_connected())

        other = max(0.0, used - browser)
        # 兜底关闭（max_memory_percent <= 0）时阈值报 0，与监控行为一致
        threshold = (
            total * self.max_memory_percent / 100.0
            if total and self.max_memory_percent > 0
            else 0.0
        )

        return {
            "total": round(total, 1),
            "used": round(used, 1),
            "other": round(other, 1),
            "browser": round(browser, 1),
            "threshold": round(threshold, 1),
            "percent": round(percent, 1),
            "limit_percent": self.max_memory_percent,
            "browser_running": running,
            "browser_handle": bool(self.browser),
            "browser_procs": detail["procs"],
            "browser_zombies": detail["zombies"],
            "browser_limit_mb": self.browser_memory_limit_mb,
            "last_close": self._last_close,
        }

    # ---------------- 监控 ----------------

    async def _monitor_loop(self):
        while True:
            try:
                await asyncio.sleep(self.monitor_interval)

                # ★ 僵尸进程回收：必须在「浏览器是否在跑」判断**之前**执行。
                # 僵尸主要来自 verify_browser 的一过性探测——探测完浏览器就退了，
                # 此时 self.browser 为 None，若放在后面会被 continue 跳过，
                # 僵尸永远清不掉。
                try:
                    from .downloader import BrowserDownloader

                    reaped = await BrowserDownloader.reap_zombies()
                    if reaped:
                        logger.info(f"[Supervisor] 回收了 {reaped} 个僵尸子进程")
                except Exception:
                    pass

                if not self.browser:
                    continue

                # ★ 接管中绝不自动关闭：用户正在操作，杀掉浏览器等于毁掉整场操作
                if self._in_takeover and self._in_takeover():
                    continue

                # 空闲检测（in-flight > 0 时跳过：长操作执行期间 _last_active
                # 不会刷新，不能据此误判空闲、把正在干活的浏览器关掉）
                if (self._inflight <= 0
                        and time.monotonic() - self._last_active > self.idle_timeout):
                    detail = f"浏览器闲置超过 {self.idle_timeout} 秒"
                    await self._stop_browser("idle", detail)
                    logger.warning(f"[Supervisor] {detail}，自动关闭浏览器")
                    continue

                # ★ 浏览器自身内存监控（不看整机百分比，避免被别的服务牵连）
                if self.browser_memory_limit_mb > 0:
                    used_mb = _subtree_mem_detail(self._root_pids)["rss_mb"]
                    if used_mb > self.browser_memory_limit_mb:
                        detail = (
                            f"浏览器内存占用 {used_mb:.0f}MB，"
                            f"超过上限 {self.browser_memory_limit_mb}MB"
                        )
                        await self._stop_browser("memory", detail)
                        logger.warning(f"[Supervisor] {detail}，自动关闭浏览器")
                        continue

                # 整机内存兜底：仅在配置显式 >0 时启用（0/负值视为关闭兜底，
                # 防止宿主机上与插件无关的内存波动误杀浏览器）
                mem = psutil.virtual_memory()
                if self.max_memory_percent > 0 and mem.percent > self.max_memory_percent:
                    detail = (
                        f"服务器内存占用 {mem.percent:.1f}%，"
                        f"超过阈值 {self.max_memory_percent}%"
                    )
                    await self._stop_browser("memory", detail)
                    logger.warning(f"[Supervisor] {detail}，自动关闭浏览器")

            except asyncio.CancelledError:
                break
            except Exception:
                logger.error("Supervisor 监控循环异常:\n" + traceback.format_exc())
