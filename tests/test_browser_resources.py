"""Run from the plugin root with python -m unittest discover -s tests."""
import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(sys.modules, {'astrbot.api': SimpleNamespace(logger=Mock())}):
    from core import browser, supervisor


class Resources(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = {'max_pages': 1, 'browser_type': 'chromium', 'verify_browser': False}
        self.core = browser.BrowserCore(self.cfg, Path(folder.name))
        self.sup = supervisor.BrowserSupervisor(self.cfg, folder.name)

    def page(self):
        p = Mock()
        p.is_closed.return_value = False
        p.close = AsyncMock(side_effect=lambda: self.core._on_page_closed(p))
        return p

    async def test_new_tab_limit_one(self):
        old, new = self.page(), self.page()
        self.core._register_page(old)
        self.core.page = old
        self.core.context = AsyncMock()
        self.core.context.new_page.return_value = new
        self.core.save_cookies = AsyncMock()
        new.goto = AsyncMock()
        await asyncio.wait_for(self.core.new_tab('about:blank'), 1)
        self.assertEqual(self.core.all_pages, [new])
        self.assertEqual(self.core.current_index, 0)
        self.core.context.new_page.assert_awaited_once()

    async def test_popup_and_duplicate_event(self):
        self.core.save_cookies = AsyncMock()
        self.cfg['max_pages'] = 0
        old, new = self.page(), self.page()
        for p in [old, new, new]:
            await self.core._on_new_page(p)
        self.assertEqual(self.core.all_pages, [new])
        old.close.assert_awaited_once()
        new.on.assert_called_once()

    async def test_external_tabs_not_evicted(self):
        self.core._is_cdp_mode = True
        self.core.save_cookies = AsyncMock()
        for _ in range(3):
            await self.core._on_new_page(self.page())
        self.assertEqual(len(self.core.all_pages), 3)

    async def test_failed_and_cancelled_start(self):
        for failure in (RuntimeError, asyncio.CancelledError):
            fake = AsyncMock()
            fake.initialize.side_effect = failure
            with (patch.dict(sys.modules, {'core.browser': browser}),
                  patch.object(browser, 'BrowserCore', return_value=fake),
                  patch.object(supervisor, 'logger') as reporter):
                with self.assertRaises(failure):
                    await self.sup.call('search')
                reporter.error.assert_called_once()
            fake.terminate.assert_awaited_once()
            self.assertIsNone(self.sup.browser)

    async def test_status_poll_does_not_restart_or_extend_idle(self):
        before = self.sup._last_active
        self.assertEqual(await self.sup.tabs_if_running(), [])
        self.sup.browser = AsyncMock()
        self.sup.browser.tabs_detail.return_value = ['tab']
        self.assertEqual(await self.sup.tabs_if_running(), ['tab'])
        self.assertEqual(self.sup._last_active, before)

    async def test_idle_snapshot(self):
        with patch.object(supervisor.psutil, 'process_iter') as scan:
            snap = self.sup.memory_snapshot()
            self.assertEqual(snap['browser'], 0)
            self.assertFalse(snap['browser_running'])
            scan.assert_not_called()

    async def test_monotonic_idle_after_call(self):
        async def op():
            self.assertEqual(self.sup._inflight, 1)
            self.sup._last_active -= 1000
        self.sup.browser = SimpleNamespace(op=op)
        await self.sup.call('op')
        self.assertLess(time.monotonic() - self.sup._last_active, 1)
        self.assertEqual(self.sup._inflight, 0)

    async def test_last_viewer_stops_cast(self):
        self.core._cast_loop = asyncio.Event().wait
        a, b = Mock(), Mock()
        await self.core.subscribe_cast(a)
        task = self.core._cast_task
        await self.core.subscribe_cast(b)
        await self.core.unsubscribe_cast(a)
        self.assertIs(self.core._cast_task, task)
        await self.core.unsubscribe_cast(b)
        self.assertIsNone(self.core._cast_task)
        self.assertTrue(task.done())
