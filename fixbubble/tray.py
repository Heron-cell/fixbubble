"""系统托盘图标（pystray + Pillow）。依赖缺失时由调用方自动降级。"""

from __future__ import annotations

from typing import Callable


def _make_icon_image():
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=16, fill=(17, 19, 25, 255), outline=(110, 231, 183, 255), width=3)
    # 闪电符号
    draw.polygon([(36, 12), (20, 36), (31, 36), (27, 52), (45, 27), (34, 27)], fill=(159, 243, 207, 255))
    return img


def create_tray(on_trigger: Callable[[], None], on_quit: Callable[[], None], tooltip: str = "FixBubble"):
    import pystray

    image = _make_icon_image()

    def _trigger(icon, item):
        on_trigger()

    def _quit(icon, item):
        on_quit()

    menu = pystray.Menu(
        pystray.MenuItem(tooltip, None, enabled=False),
        pystray.MenuItem("立即诊断", _trigger, default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出 FixBubble", _quit),
    )
    return pystray.Icon("FixBubble", image, tooltip, menu)
