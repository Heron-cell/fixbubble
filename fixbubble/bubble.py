"""鼠标旁的极简半透明悬浮气泡（tkinter + Canvas 圆角绘制）。"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from typing import Callable

from .winutil import get_monitor_work_area_at, get_system_dpi

_BG = "#111319"
_BORDER = "#2a3040"
_TITLE = "#f3f5fa"
_SUMMARY = "#b6bfd0"
_MUTED = "#7f889b"
_DIVIDER = "#232938"
_CMD_BG = "#1a1f2c"
_CMD_BORDER = "#313a50"
_CMD_TEXT = "#9ff3cf"
_BRAND = "#5b6374"

_BADGE_COLORS = {
    "rule": "#6ee7b7",
    "ai": "#c4b5fd",
    "pending": "#93c5fd",
    "warn": "#fbbf24",
    "error": "#f87171",
    "info": "#93c5fd",
}

_TRANSPARENT_KEY = "#010203"
_BASE_WIDTH = 620
_PAD = 18
_BLOCK_PAD = 12


@dataclass
class BubbleView:
    """一次气泡渲染所需的全部内容。"""

    title: str = ""
    summary: str = ""
    command: str | None = None
    badge: str = ""
    badge_kind: str = "rule"  # rule / ai / pending / warn / error / info
    hint: str = "Enter 执行 · Esc 关闭 · 点击复制"
    hint_kind: str = "normal"  # normal / warn / error
    extra: str = ""
    loading: bool = False


def _pick_font(root: tk.Misc, candidates: tuple[str, ...], fallback: str) -> str:
    try:
        available = set(tkfont.families(root))
    except tk.TclError:
        available = set()
    for name in candidates:
        if name in available:
            return name
    return fallback


def _round_rect(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float, radius: float, **kwargs):
    r = max(0.0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=28, **kwargs)


class BubbleWindow:
    """无边框置顶气泡。默认不抢焦点，Enter/Esc 由全局键盘钩子处理。"""

    def __init__(
        self,
        root: tk.Tk,
        on_enter: Callable[[], None] | None = None,
        on_escape: Callable[[], None] | None = None,
        on_copy: Callable[[], None] | None = None,
    ) -> None:
        self.root = root
        self._on_enter = on_enter
        self._on_escape = on_escape
        self._on_copy = on_copy

        # 本进程是 DPI aware 的，tkinter 使用物理像素；这里按系统 DPI 等比放大字号与间距
        self.scale = max(1.0, min(3.0, get_system_dpi() / 96.0))

        def px(value: float) -> int:
            return max(1, int(round(value * self.scale)))

        self.ui_font = _pick_font(root, ("Microsoft YaHei UI", "Microsoft YaHei", "SimHei"), "TkDefaultFont")
        self.mono_font = _pick_font(root, ("Cascadia Mono", "Consolas", "Courier New"), "Courier")
        self.title_font = tkfont.Font(root=root, family=self.ui_font, size=-px(15), weight="bold")
        self.body_font = tkfont.Font(root=root, family=self.ui_font, size=-px(13))
        self.small_font = tkfont.Font(root=root, family=self.ui_font, size=-px(11))
        self.cmd_font = tkfont.Font(root=root, family=self.mono_font, size=-px(14))

        self.top = tk.Toplevel(root)
        self.top.withdraw()
        self.top.title("FixBubbleBubble")
        self.top.overrideredirect(True)
        try:
            self.top.attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            self.top.attributes("-alpha", 0.95)
        except tk.TclError:
            pass

        self._rounded = False
        try:
            self.top.configure(bg=_TRANSPARENT_KEY)
            self.top.attributes("-transparentcolor", _TRANSPARENT_KEY)
            self._rounded = True
        except tk.TclError:
            self.top.configure(bg=_BG)

        canvas_bg = _TRANSPARENT_KEY if self._rounded else _BG
        self.canvas = tk.Canvas(self.top, highlightthickness=0, bd=0, bg=canvas_bg, width=px(_BASE_WIDTH), height=px(120))
        self.canvas.pack(fill="both", expand=True)

        # 兜底：若低级键盘钩子不可用（气泡被 focus_force 抢到焦点），由窗口自己处理按键
        self.top.bind("<Return>", self._handle_return)
        self.top.bind("<KP_Enter>", self._handle_return)
        self.top.bind("<Escape>", self._handle_escape)
        self.canvas.bind("<Button-1>", self._handle_click)

        self._visible = False
        self._view = BubbleView()
        self._anchor = (0, 0)
        self._title_item: int | None = None
        self._dots_job: str | None = None
        self._dot_count = 0
        self._width = px(_BASE_WIDTH)
        self._height = px(120)

    # ------------------------------------------------------------------ 显示控制
    @property
    def visible(self) -> bool:
        return self._visible

    def show(self, view: BubbleView, anchor_xy: tuple[int, int]) -> None:
        self._anchor = anchor_xy
        self._view = view
        self._render(view)
        self.top.deiconify()
        self.top.attributes("-topmost", True)
        self.top.lift()
        self._visible = True
        self._sync_loading_animation()

    def update(self, view: BubbleView) -> None:
        self._view = view
        if not self._visible:
            self.show(view, self._anchor)
            return
        self._render(view)
        self._sync_loading_animation()

    def hide(self) -> None:
        self._stop_loading_animation()
        if self._visible:
            self.top.withdraw()
        self._visible = False

    def focus_force(self) -> None:
        """仅在键盘钩子不可用时作为降级方案调用。"""
        try:
            self.top.focus_force()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        self._stop_loading_animation()
        try:
            self.top.destroy()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ 按键
    def _handle_return(self, _event=None) -> str:
        if self._on_enter:
            self._on_enter()
        return "break"

    def _handle_escape(self, _event=None) -> str:
        if self._on_escape:
            self._on_escape()
        return "break"

    def _handle_click(self, _event=None):
        if self._on_copy:
            self._on_copy()

    # ------------------------------------------------------------------ loading 动画
    def _sync_loading_animation(self) -> None:
        if self._visible and self._view.loading:
            if self._dots_job is None:
                self._dot_count = 0
                self._dots_job = self.root.after(360, self._tick_loading)
        else:
            self._stop_loading_animation()

    def _stop_loading_animation(self) -> None:
        if self._dots_job is not None:
            try:
                self.root.after_cancel(self._dots_job)
            except (tk.TclError, ValueError):
                pass
            self._dots_job = None

    def _tick_loading(self) -> None:
        self._dots_job = None
        if not (self._visible and self._view.loading):
            return
        self._dot_count = (self._dot_count + 1) % 4
        if self._title_item is not None:
            try:
                self.canvas.itemconfigure(
                    self._title_item,
                    text=self._view.title + "." * self._dot_count,
                )
            except tk.TclError:
                pass
        self._dots_job = self.root.after(360, self._tick_loading)

    # ------------------------------------------------------------------ 渲染
    def _wrap_command(self, text: str, max_width: int) -> list[str]:
        lines: list[str] = []
        for paragraph in text.split("\n"):
            current = ""
            for ch in paragraph:
                if current and self.cmd_font.measure(current + ch) > max_width:
                    lines.append(current)
                    current = ch
                else:
                    current += ch
            lines.append(current)
        return lines or [""]

    def _render(self, view: BubbleView) -> None:
        c = self.canvas
        c.delete("all")
        self._title_item = None

        scale = self.scale

        def px(value: float) -> int:
            return max(1, int(round(value * scale)))

        width = px(_BASE_WIDTH)
        pad = px(_PAD)
        block_pad = px(_BLOCK_PAD)
        radius = px(16)
        inner_w = width - 2 * pad
        body_ls = self.body_font.metrics("linespace")
        small_ls = self.small_font.metrics("linespace")
        title_ls = self.title_font.metrics("linespace")

        y = pad - px(2)

        # 顶部：状态点 + 标题 + 右侧徽标
        badge_color = _BADGE_COLORS.get(view.badge_kind, _BADGE_COLORS["info"])
        dot_r = px(4)
        c.create_oval(
            pad,
            y + title_ls / 2 - dot_r + px(1),
            pad + dot_r * 2,
            y + title_ls / 2 + dot_r + px(1),
            fill=badge_color,
            outline="",
        )

        title_text = view.title or "FixBubble"
        if len(title_text) > 34:
            title_text = title_text[:33] + "…"
        badge_w = self.small_font.measure(view.badge) if view.badge else 0
        title_max_w = inner_w - px(14) - badge_w - px(16)
        self._title_item = c.create_text(
            pad + px(14),
            y,
            text=title_text,
            anchor="nw",
            font=self.title_font,
            fill=_TITLE,
            width=max(px(120), title_max_w),
        )
        title_box = c.bbox(self._title_item)
        y = (title_box[3] if title_box else y + title_ls) + px(8)

        if view.badge:
            c.create_text(width - pad, pad - px(1), text=view.badge, anchor="ne", font=self.small_font, fill=badge_color)

        # 说明文字
        if view.summary:
            item = c.create_text(
                pad,
                y,
                text=view.summary,
                anchor="nw",
                font=self.body_font,
                fill=_SUMMARY,
                width=inner_w,
            )
            box = c.bbox(item)
            y = (box[3] if box else y + body_ls) + px(12)

        # 命令块
        if view.command:
            cmd_lines = self._wrap_command(view.command, inner_w - 2 * block_pad - px(4))
            cmd_ls = self.cmd_font.metrics("linespace")
            block_h = len(cmd_lines) * cmd_ls + 2 * block_pad - px(2)
            _round_rect(c, pad, y, width - pad, y + block_h, px(10), fill=_CMD_BG, outline=_CMD_BORDER, width=1)
            c.create_text(
                pad + block_pad,
                y + block_pad - px(1),
                text="\n".join(cmd_lines),
                anchor="nw",
                font=self.cmd_font,
                fill=_CMD_TEXT,
            )
            y += block_h + px(12)

        # 额外小字
        if view.extra:
            item = c.create_text(
                pad,
                y,
                text=view.extra,
                anchor="nw",
                font=self.small_font,
                fill=_MUTED,
                width=inner_w,
            )
            box = c.bbox(item)
            y = (box[3] if box else y + small_ls) + px(8)

        # 分割线
        c.create_line(pad, y + px(2), width - pad, y + px(2), fill=_DIVIDER)
        y += px(10)

        # 底部提示 + 品牌
        hint_color = _MUTED
        if view.hint_kind == "warn":
            hint_color = "#fbbf24"
        elif view.hint_kind == "error":
            hint_color = "#f87171"
        c.create_text(pad, y, text=view.hint, anchor="nw", font=self.small_font, fill=hint_color)
        c.create_text(width - pad, y, text="FixBubble", anchor="ne", font=self.small_font, fill=_BRAND)
        y += small_ls + pad - px(4)

        height = int(round(y))
        min_h = px(72)
        if height < min_h:
            height = min_h
        self._width, self._height = width, height
        c.configure(width=width, height=height)
        # 最后再画背景卡片并压到最底层，高度按实际内容计算
        card = _round_rect(c, 0, 0, width, height, radius, fill=_BG, outline=_BORDER, width=1)
        c.tag_lower(card)

        # 根据锚点计算位置，保证气泡始终在工作区内
        mx, my = self._anchor
        left, top, right, bottom = get_monitor_work_area_at(mx, my)
        x = mx + px(18)
        y_pos = my + px(22)
        if x + width > right - px(8):
            x = mx - width - px(18)
        if y_pos + height > bottom - px(8):
            y_pos = my - height - px(22)
        x = max(left + px(8), min(x, right - width - px(8)))
        y_pos = max(top + px(8), min(y_pos, bottom - height - px(8)))
        self.top.geometry(f"{width}x{height}+{int(x)}+{int(y_pos)}")
