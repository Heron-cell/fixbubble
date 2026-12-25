"""终端文本捕获：从当前活动窗口读取最后若干行输出。

支持两种终端：
- Windows Terminal（窗口类 CASCADIA_HOSTING_WINDOW_CLASS）：用 UI Automation 读取 TermControl 文本；
- 传统控制台窗口（窗口类 ConsoleWindowClass）：附加控制台后读取屏幕缓冲区。

读取失败时可用剪贴板兜底（仅当剪贴板内容像报错）。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from dataclasses import dataclass

from .rules import last_meaningful_line, looks_like_error, normalize_text
from .winutil import TERMINAL_CLASSES, get_clipboard_text, get_window_info

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SOURCE_LABELS = {
    "windows-terminal": "Windows Terminal",
    "conhost": "控制台窗口",
    "clipboard": "剪贴板",
}


@dataclass
class CaptureResult:
    text: str = ""
    source: str = ""
    hwnd: int = 0
    window_class: str = ""
    window_title: str = ""
    exe: str = ""
    chars: int = 0
    elapsed_ms: float = 0.0
    note: str = ""
    fallback: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.text.strip())

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source or "未知")

    @property
    def error_line(self) -> str:
        return last_meaningful_line(self.text)


# ---------------------------------------------------------------------------
# conhost 控制台缓冲区读取
# ---------------------------------------------------------------------------

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class SMALL_RECT(ctypes.Structure):
    _fields_ = [
        ("Left", ctypes.c_short),
        ("Top", ctypes.c_short),
        ("Right", ctypes.c_short),
        ("Bottom", ctypes.c_short),
    ]


class CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", COORD),
        ("dwCursorPosition", COORD),
        ("wAttributes", wintypes.WORD),
        ("srWindow", SMALL_RECT),
        ("dwMaximumWindowSize", COORD),
    ]


user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
kernel32.AttachConsole.argtypes = [wintypes.DWORD]
kernel32.AttachConsole.restype = wintypes.BOOL
kernel32.FreeConsole.argtypes = []
kernel32.FreeConsole.restype = wintypes.BOOL
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.GetConsoleScreenBufferInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(CONSOLE_SCREEN_BUFFER_INFO)]
kernel32.GetConsoleScreenBufferInfo.restype = wintypes.BOOL
kernel32.ReadConsoleOutputCharacterW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPWSTR,
    wintypes.DWORD,
    COORD,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.ReadConsoleOutputCharacterW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL


def _capture_conhost(hwnd: int, last_lines: int = 100) -> tuple[str, str]:
    """读取 conhost 屏幕缓冲区最后 last_lines 行。返回 (文本, 备注)。"""
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return "", "无法获取控制台进程 PID"

    # 如果本进程恰好附着了某个控制台，先脱离，避免 AttachConsole 失败
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(pid.value):
        return "", f"AttachConsole 失败（错误码 {ctypes.get_last_error()}）"

    handle = None
    try:
        handle = kernel32.CreateFileW(
            "CONOUT$",
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not handle or handle == INVALID_HANDLE_VALUE:
            return "", "无法打开 CONOUT$"
        info = CONSOLE_SCREEN_BUFFER_INFO()
        if not kernel32.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            return "", "GetConsoleScreenBufferInfo 失败"

        width = max(1, int(info.dwSize.X))
        cursor_y = int(info.dwCursorPosition.Y)
        top = int(info.srWindow.Top)
        start = max(top, cursor_y - last_lines + 1)
        lines: list[str] = []
        for y in range(start, cursor_y + 1):
            buf = ctypes.create_unicode_buffer(width + 1)
            read = wintypes.DWORD(0)
            if kernel32.ReadConsoleOutputCharacterW(handle, buf, width, COORD(0, y), ctypes.byref(read)):
                # 宽字符在中文控制台里占两列，缓冲区中可能夹杂 NUL 占位，这里清理掉
                lines.append(buf.value.replace("\x00", "").rstrip())
        return "\n".join(lines), ""
    finally:
        if handle and handle != INVALID_HANDLE_VALUE:
            kernel32.CloseHandle(handle)
        kernel32.FreeConsole()


# ---------------------------------------------------------------------------
# Windows Terminal（UI Automation）
# ---------------------------------------------------------------------------


def _uia_text(ctrl) -> str:
    try:
        pattern = ctrl.GetTextPattern()
        if pattern is None:
            return ""
        return pattern.DocumentRange.GetText(-1) or ""
    except Exception:
        return ""


def _capture_windows_terminal_uia(hwnd: int) -> tuple[str, str]:
    """遍历 UIA 树读取 TermControl 文本。返回 (文本, 备注)。"""
    try:
        import uiautomation as auto
    except Exception as exc:  # pragma: no cover - 依赖缺失时的兜底
        return "", f"uiautomation 不可用：{exc}"

    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return "", "无法通过句柄创建 UIA 控件"
            best = ""
            for ctrl, _depth in auto.WalkControl(root, maxDepth=12):
                try:
                    cls = ctrl.ClassName or ""
                except Exception:
                    cls = ""
                if cls != "TermControl":
                    continue
                text = _uia_text(ctrl)
                if len(text) > len(best):
                    best = text
            if not best:
                # 某些版本窗口类名不同：退化为窗口内最长的文本控件（忽略短标题）
                for ctrl, _depth in auto.WalkControl(root, maxDepth=10):
                    text = _uia_text(ctrl)
                    if len(text) > len(best) and len(text) >= 20:
                        best = text
            return best, "" if best else "UIA 没有读到 TermControl 文本"
    except Exception as exc:
        return "", f"UIA 读取异常：{exc}"


def warmup_uia() -> None:
    """启动时预热 UIA，把首次 COM/类型库加载成本移到后台。"""
    try:
        import uiautomation as auto
    except Exception:
        return
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            if root is not None:
                children = root.GetChildren()
                if children:
                    _ = children[0].ControlTypeName
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def capture_from_window(hwnd: int, max_lines: int = 40) -> CaptureResult:
    """只从指定窗口读取内容，不使用剪贴板兜底。"""
    t0 = time.perf_counter()
    info = get_window_info(hwnd)
    result = CaptureResult(
        hwnd=info.hwnd,
        window_class=info.class_name,
        window_title=info.title,
        exe=info.exe,
    )

    if not info.hwnd:
        result.note = "目标窗口已关闭"
    elif info.terminal_kind == "windows-terminal":
        text, note = _capture_windows_terminal_uia(info.hwnd)
        result.source = "windows-terminal"
        result.note = note
        result.text = normalize_text(text, max_lines=max_lines)
        result.chars = len(result.text)
    elif info.terminal_kind == "conhost":
        text, note = _capture_conhost(info.hwnd, last_lines=max(100, max_lines))
        result.source = "conhost"
        result.note = note
        result.text = normalize_text(text, max_lines=max_lines)
        result.chars = len(result.text)
    else:
        result.note = "当前窗口不是受支持的终端（仅支持 Windows Terminal 与 cmd 控制台窗口）"

    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


def capture_terminal(hwnd: int, max_lines: int = 40, allow_clipboard: bool = True) -> CaptureResult:
    """读取目标窗口的终端输出；窗口读取失败时尝试用剪贴板文本兜底。"""
    t0 = time.perf_counter()
    result = capture_from_window(hwnd, max_lines=max_lines)
    if result.ok:
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result

    if allow_clipboard:
        clip = get_clipboard_text()
        if looks_like_error(clip):
            cleaned = normalize_text(clip, max_lines=max_lines)
            if cleaned:
                result.text = cleaned
                result.chars = len(cleaned)
                result.source = "clipboard"
                result.fallback = True
                result.note = "未能从终端窗口读到文本，改用剪贴板里的报错内容"
                result.elapsed_ms = (time.perf_counter() - t0) * 1000
                return result

    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


def supported_terminal_kinds() -> tuple[str, ...]:
    return tuple(TERMINAL_CLASSES.values())
