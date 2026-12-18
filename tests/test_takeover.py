"""Offline stream reconstruction and native gesture regression checks."""
import asyncio
import base64
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image, ImageChops

from core.cast_stream import CastStream, frame_event

with patch.dict(sys.modules, {'astrbot.api': SimpleNamespace(logger=Mock())}):
    from core.browser import BrowserCore
    from core.takeover import TakeoverManager, TakeoverSession, Viewer


def jpeg(im):
    out = io.BytesIO()
    im.save(out, 'JPEG', quality=80)
    return out.getvalue()


class Frames(unittest.IsolatedAsyncioTestCase):
    async def test_patch_reconstruction_and_reconnect(self):
        im = Image.new('RGB', (800, 480), '#ffffff')
        raw = jpeg(im)
        state = CastStream()
        self.assertEqual(await state.send(raw), frame_event(raw))
        self.assertIsNone(await state.send(raw))
        canvas = state._decode(raw)
        for x in (44, 265, 520):
            im.paste('red', (x, 80, x + 20, 110))
            raw = jpeg(im)
            event = await state.send(raw)
            self.assertTrue(event.startswith(b'event: patch\n'))
            self.assertLess(len(event), len(frame_event(raw)))
            left, top, data = event.split(b'data: ')[1].split(b',')
            with Image.open(io.BytesIO(base64.b64decode(data))) as tile:
                canvas.paste(tile, (int(left), int(top)))
            self.assertIsNone(ImageChops.difference(canvas, state._decode(raw)).getbbox())
        self.assertEqual(await CastStream().send(raw), frame_event(raw))
        other = jpeg(im.resize((320, 240)))
        self.assertEqual(await state.send(other), frame_event(other))

    async def test_motion_settles_to_exact_frame(self):
        state = CastStream()
        first = Image.effect_noise((1024, 576), 55).convert('RGB')
        await state.send(jpeg(first))
        raw = jpeg(ImageChops.offset(first, 0, 21))
        state.last_change = time.monotonic()
        self.assertLess(len(await state.send(raw)), len(frame_event(raw)))
        self.assertIsNotNone(state.original_due)
        self.assertEqual(await state.receive(asyncio.Queue()), frame_event(raw))
        self.assertIsNone(state.original_due)
        self.assertIsNone(await state.send(raw))

    async def test_stale_frames_dropped_and_legacy_full_only(self):
        v = Viewer()
        state = CastStream(adaptive=False)
        v.offer(b'old')
        v.offer(b'latest')
        self.assertEqual(await state.receive(v.queue), frame_event(b'latest'))
        self.assertIsNone(await state.send(b'latest'))
        self.assertGreater(CastStream(preview=True).interval, state.interval)

    async def test_stream_begins_with_full_frame_and_releases_viewer(self):
        mgr = TakeoverManager()
        sess = mgr.session = TakeoverSession('test', 'local', 'offline', 90, 30)
        im = Image.new('RGB', (1024, 576), 'white')
        sess.offer_frame(jpeg(im))
        stream = mgr.stream_for('one', adaptive=True)
        self.assertEqual(await anext(stream), frame_event(sess.latest_frame))
        self.assertTrue((await anext(stream)).startswith(b'event: state'))
        im.paste('black', (250, 128, 264, 144))
        sess.offer_frame(jpeg(im))
        self.assertTrue((await anext(stream)).startswith(b'event: patch'))
        await stream.aclose()
        self.assertFalse(sess.viewers)
        reconnect = mgr.stream_for('two', adaptive=True)
        self.assertEqual(await anext(reconnect), frame_event(sess.latest_frame))
        await reconnect.aclose()


class NativeTouch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.core = BrowserCore({'browser_type': 'chromium'}, Path(folder.name))
        self.client = AsyncMock()
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.page.context.new_cdp_session = AsyncMock(return_value=self.client)
        self.core.page = self.page
        self.core._ensure_page = AsyncMock(return_value=self.page)

        async def inject(method, **kwargs):
            return await getattr(self.core, method)(**kwargs)

        self.sess = TakeoverSession('test', 'local', 'offline', 90, 30, browser_call=inject)

    async def touch(self, kind, **kwargs):
        result = await self.sess.apply_action('touch', dict(kind=kind, **kwargs))
        self.assertTrue(result['ok'], result)

    async def test_two_contacts_share_one_client(self):
        await self.touch('start', x=.5, y=.5)
        points = [{'x': .5, 'y': .5}, {'x': 1, 'y': 1}]
        await self.touch('add', points=points)
        await self.touch('move', points=points)
        await self.touch('end')
        sent = [c.args[1] for c in self.client.send.await_args_list]
        self.assertEqual([s['type'] for s in sent], ['touchStart', 'touchStart', 'touchMove', 'touchEnd'])
        self.assertEqual(sent[2]['touchPoints'], [dict(id=0, x=640, y=360), dict(id=1, x=1279, y=719)])
        self.assertEqual(sent[-1]['touchPoints'], [])
        self.page.context.new_cdp_session.assert_awaited_once()
        self.client.detach.assert_awaited_once()

    async def test_stale_gesture_and_interruption(self):
        await self.touch('start', x=.2, y=.3, gesture='new')
        self.assertFalse((await self.sess.apply_action('touch', dict(kind='end', gesture='old')))['ok'])
        self.sess.finish('idle')
        await self.sess.cancel_touch()
        self.assertEqual(self.client.send.await_args.args[1]['type'], 'touchCancel')
        self.client.detach.assert_awaited_once()
        self.assertIsNone(self.core._touch_client)

    async def test_bad_coordinates_and_unsupported_engine(self):
        for x in (-.1, 1.1, float('nan')):
            self.assertFalse((await self.sess.apply_action('touch', dict(kind='start', x=x, y=.1)))['ok'])
        self.core.browser_type = 'firefox'
        self.assertFalse((await self.sess.apply_action('touch', dict(kind='start', x=.1, y=.5)))['ok'])
        self.assertEqual(self.sess.action_count, 0)
        self.client.send.assert_not_awaited()

    async def test_changed_tab_cancels(self):
        await self.touch('start', x=.2, y=.3)
        self.core.page = Mock()
        self.assertFalse((await self.sess.apply_action('touch', dict(kind='end')))['ok'])
        self.assertEqual(self.client.send.await_args.args[1]['type'], 'touchCancel')
        self.client.detach.assert_awaited_once()

    async def test_static_page_replays_latest_frame_to_new_subscriber(self):
        self.core._cast_loop = asyncio.Event().wait
        self.core._cast_page = self.page
        self.core._cast_client = self.client
        self.core._make_cast_handler(self.client)({'data': 'YWJj', 'sessionId': 1})
        receive = Mock()
        await self.core.subscribe_cast(receive)
        receive.assert_called_once_with(b'abc', None)
        await self.core.unsubscribe_cast(receive)
        self.assertIsNone(self.core._cast_latest)
