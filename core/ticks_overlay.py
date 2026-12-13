import hashlib
import os
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .image_utils import get_format_from_config, get_output_ext, _FORMAT_MAP


class TickOverlay:
    # -------------------- 颜色 --------------------
    FONT_COLOR: tuple[int, int, int] = (200, 0, 0)
    LINE_COLOR: tuple[int, int, int] = (0, 0, 0)
    DOT_COLOR: tuple[int, int, int] = (0, 0, 0)

    # -------------------- 刻度长度 --------------------
    MAJOR_TICK_LENGTH_X: int = 20
    MINOR_TICK_LENGTH_X: int = 10
    MAJOR_TICK_LENGTH_Y: int = 30
    MINOR_TICK_LENGTH_Y: int = 15

    # -------------------- 交点半径 --------------------
    DOT_RADIUS: int = 1

    def __init__(self, data_dir: Path, resource_dir: Path, config: dict = None):
        self.cache_dir = data_dir / "overlay_cache"
        self.font_path = resource_dir / "kaiti_GB2312.ttf"
        # 刻度底图放数据目录缓存（与 action_overlay 同一 overlay_cache），
        # 不再写进插件包体 resource 目录：只读部署下原路径会直接
        # PermissionError；放数据目录后损坏/丢失也随时可重建
        self.scale_path = self.cache_dir / "ticks_overlay.png"
        self.config = config or {}

        # 图片输出格式
        self.image_format = get_format_from_config(self.config)

        # 基础参数
        self.width = 4000
        self.height = 13000
        self.tick_interval = 100
        self.font_size = 20

        # 确保缓存目录存在
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # 生成刻度覆盖图
    # ------------------------------------------------------------------
    def create_overlay(self) -> None:
        img = Image.new("RGBA", (self.width, self.height), (255, 255, 255, 0))
        draw = ImageDraw.Draw(img)

        # X 轴主/次刻度
        for x in range(0, self.width + 1, self.tick_interval):
            draw.line([(x, self.MAJOR_TICK_LENGTH_X), (x, 0)], fill=self.LINE_COLOR)
            for j in range(1, 10):
                minor_x = x - (j * self.tick_interval // 10)
                if minor_x > 0:
                    draw.line(
                        [(minor_x, self.MINOR_TICK_LENGTH_X), (minor_x, 0)],
                        fill=self.LINE_COLOR,
                    )

        # Y 轴主/次刻度
        for y in range(0, self.height + 1, self.tick_interval):
            draw.line([(0, y), (self.MAJOR_TICK_LENGTH_Y, y)], fill=self.LINE_COLOR)
            for j in range(1, 10):
                minor_y = y + (j * self.tick_interval // 10)
                if minor_y < self.height:
                    draw.line(
                        [(self.MINOR_TICK_LENGTH_Y, minor_y), (0, minor_y)],
                        fill=self.LINE_COLOR,
                    )

        # 主刻度交点
        for x in range(0, self.width + 1, self.tick_interval):
            for y in range(0, self.height + 1, self.tick_interval):
                draw.ellipse(
                    [
                        (x - self.DOT_RADIUS, y - self.DOT_RADIUS),
                        (x + self.DOT_RADIUS, y + self.DOT_RADIUS),
                    ],
                    fill=self.DOT_COLOR,
                )

        # 文字标签
        font = ImageFont.truetype(str(self.font_path), self.font_size)
        for x in range(0, self.width + 1, self.tick_interval):
            draw.text(
                (x, self.MAJOR_TICK_LENGTH_X), str(x), font=font, fill=self.FONT_COLOR
            )
        for y in range(0, self.height + 1, self.tick_interval):
            draw.text(
                (self.MAJOR_TICK_LENGTH_Y + 5, y),
                str(y),
                font=font,
                fill=self.FONT_COLOR,
            )

        # 保存：先写唯一临时文件再 os.replace 原子落盘，避免中断/并发
        # 留下半截底图（损坏文件 exists=True 会被误认为可用且永不自愈）
        self.scale_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.scale_path.with_name(
            f"{self.scale_path.name}.{uuid.uuid4().hex[:8]}.tmp"
        )
        img.save(str(tmp_path), format="PNG")
        os.replace(str(tmp_path), str(self.scale_path))

    # ------------------------------------------------------------------
    # 叠加刻度并返回缓存文件路径
    # ------------------------------------------------------------------
    def overlay_on_background(self, background_path: Path | str) -> str:
        """
        将刻度覆盖层叠加到背景图上。
        返回合成后图片的本地缓存文件绝对路径。
        """
        # 1. 确保 overlay 存在
        if not self.scale_path.exists():
            self.create_overlay()

        # 2. 计算背景图摘要，生成缓存文件名
        background_path = Path(background_path)
        md5 = hashlib.md5(background_path.read_bytes()).hexdigest()
        ext = get_output_ext(self.image_format)
        cached_file = self.cache_dir / f"{md5}{ext}"

        # 3. 若缓存已存在，直接返回路径
        if cached_file.exists():
            return str(cached_file.resolve())

        # 4. 合成（底图打开失败时删除并重建一次再报错：
        #    损坏的旧底图不能永久卡死本功能）
        background = Image.open(background_path).convert("RGBA")
        try:
            overlay = Image.open(self.scale_path).convert("RGBA")
        except Exception:
            try:
                os.remove(str(self.scale_path))
            except OSError:
                pass
            self.create_overlay()
            overlay = Image.open(self.scale_path).convert("RGBA")

        combined = Image.new("RGBA", background.size)
        combined.paste(background, (0, 0))
        combined.paste(overlay, (0, 0), overlay)

        # 5. 保存到缓存（根据目标格式转换）。
        # 先写唯一临时文件再 os.replace 原子替换：并发合成同一背景图时，
        # 直接写 cached_file 会互相踩踏/读到半张图（TOCTOU）
        pw_fmt = _FORMAT_MAP.get(self.image_format, "PNG")
        tmp_file = cached_file.with_name(
            f"{cached_file.name}.{uuid.uuid4().hex[:8]}.tmp"
        )
        if pw_fmt == "JPEG":
            # JPEG 不支持透明，转 RGB
            bg = Image.new("RGB", combined.size, (255, 255, 255))
            bg.paste(combined, mask=combined.split()[3])
            bg.save(str(tmp_file), format=pw_fmt, quality=80)
        else:
            combined.save(str(tmp_file), format=pw_fmt)
        os.replace(str(tmp_file), str(cached_file))

        # 6. 返回绝对路径
        return str(cached_file.resolve())

    def clear_cache(self):
        """
        只清理本组件生成的缓存文件，不删目录、不碰其他组件的文件。

        overlay_cache 是与 action_overlay 共享的目录，原来 rmtree 整个目录
        会连带删光对方的缓存。这里只删：
        - 本组件的合成图（32 位 md5 文件名 + 图片扩展名）
        - 本组件的刻度底图及其临时文件（ticks_overlay.png / *.tmp）
        """
        if not self.cache_dir.exists():
            return
        hexdigits = set("0123456789abcdef")
        for p in self.cache_dir.iterdir():
            try:
                if not p.is_file():
                    continue
                stem = p.stem
                is_composite = (
                    p.suffix in (".png", ".jpg", ".webp")
                    and len(stem) == 32
                    and all(c in hexdigits for c in stem)
                )
                is_base = p.name == "ticks_overlay.png" or (
                    p.name.startswith("ticks_overlay.png.")
                    and p.name.endswith(".tmp")
                )
                if is_composite or is_base:
                    p.unlink()
            except OSError:
                pass
