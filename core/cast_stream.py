"""接管画面传输。每个订阅者单独对比已发送的帧，允许上游丢弃过时的帧。"""

import asyncio
import base64
import io
import time

from PIL import Image, ImageChops


def frame_event(frame: bytes) -> bytes:
    return b'event: frame\ndata: ' + base64.b64encode(frame) + b'\n\n'


class CastStream:
    """首帧直送，局部变化发无损补丁。持续大幅变化时降采样，停稳后恢复原图。"""

    def __init__(self, *, preview=False, adaptive=True):
        self.adaptive = adaptive
        self.interval = 1 / (5 if preview else 18)
        self.budget = (200 if preview else 700) * 1024  # SSE 字节/秒，软目标
        self.max_interval = 0.35 if preview else 0.125
        self.settle = 0.42 if preview else 0.22
        self.next_at = 0.0
        self.last = None
        self.original_due = None
        self.previous = None
        self.patches = 0
        self.last_change = 0.0

    @staticmethod
    def _decode(raw):
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 4_000_000:
                raise ValueError('oversized frame')
            return image.convert('RGB')

    def _encode(self, raw, now):
        # 仅在工作线程里解码，首图和重连都不等待像素比较。
        try:
            previous = self.previous or self._decode(self.last)
            current = self._decode(raw)
            self.previous = current
            box = None
            if previous.size == current.size:
                box = ImageChops.difference(previous, current).getbbox()
                if box is None:
                    return None
            small = box and (box[2] - box[0]) * (box[3] - box[1]) <= min(
                current.width * current.height // 4, 160_000)
            if small and self.original_due is None and self.patches < 90:
                out = io.BytesIO()
                current.crop(box).save(out, 'PNG', compress_level=1)
                if out.tell() + 48 < len(raw) * 0.85:
                    self.patches += 1
                    header = f'event: patch\ndata: {box[0]},{box[1]},'.encode('ascii')
                    return header + base64.b64encode(out.getvalue()) + b'\n\n'
            self.patches = 0
            self.original_due = None
            if (box and not small and now - self.last_change < self.settle
                    and len(raw) > 48 * 1024 and current.width >= 800):
                # 只缩减连续运动中的大帧。收尾直接用 CDP 原图，避免二次压缩文字。
                width = min(960, current.width * 3 // 4)
                image = current.resize((width, max(1, round(current.height * width / current.width))),
                                       Image.Resampling.BILINEAR)
                out = io.BytesIO()
                image.save(out, 'JPEG', quality=58)
                if out.tell() < len(raw) * 0.8:
                    self.original_due = now + self.settle
                    return frame_event(out.getvalue())
        except (OSError, ValueError, SyntaxError):
            self.previous = self.original_due = None
            self.patches = 0
        return frame_event(raw)

    async def send(self, frame):
        if frame == self.last:
            return None
        now = time.monotonic()
        if self.last is None or not self.adaptive:
            event = frame_event(frame)
        else:
            event = await asyncio.to_thread(self._encode, frame, now)
        self.last = frame
        if event:
            self.last_change = now
            self.next_at = now + min(self.max_interval, max(self.interval, len(event) / self.budget))
        return event

    async def receive(self, queue, timeout=0.5):
        # 先等间隔再取队列；此时队列保留的是最新画面，最后一帧也不会丢。
        delay = self.next_at - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if self.original_due is not None:
            timeout = min(timeout, max(0.001, self.original_due - time.monotonic()))
        try:
            frame = await asyncio.wait_for(queue.get(), timeout)
        except asyncio.TimeoutError:
            frame = None
        if frame is not None:
            event = await self.send(frame)
            if event:
                return event
        if self.original_due is not None and time.monotonic() >= self.original_due:
            self.original_due = None
            return frame_event(self.last)
        return None
