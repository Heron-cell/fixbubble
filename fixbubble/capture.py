"""终端文本捕获：从当前活动窗口读取最后若干行输出。

支持：
- Windows Terminal（窗口类 CASCADIA_HOSTING_WINDOW_CLASS）：用 UI Automation 读取 TermControl 文本；
- 传统控制台窗口（窗口类 ConsoleWindowClass）：附加控制台后读取屏幕缓冲区；
- IDE / 普通窗口：先尝试读集成终端的无障碍文本，读不到再截取鼠标附近的报错区域做系统 OCR。

读取失败时可用剪贴板兜底（仅当剪贴板内容像报错）。
"""

from __future__ import annotations

import ctypes
import re
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

from .ocr import capture_error_regions, ocr_looks_like_terminal, ocr_text_actionable, warmup_ocr
from .rules import last_meaningful_line, looks_like_error, normalize_text
from .winutil import RECT, TERMINAL_CLASSES, get_clipboard_text, get_window_info

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SOURCE_LABELS = {
    "windows-terminal": "Windows Terminal",
    "conhost": "控制台窗口",
    "ide-uia": "IDE 集成终端",
    "screen-ocr": "窗口报错区域",
    "clipboard": "剪贴板",
}

_TERMINAL_FOCUS_RE = re.compile(
    r"xterm|termcontrol|terminal input|terminal\s+\d+|集成终端",
    re.IGNORECASE,
)
_EDITOR_FOCUS_RE = re.compile(r"prosemirror|monaco-editor|inputarea", re.IGNORECASE)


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
kernel32.GetConsoleWindow.argtypes = []
kernel32.GetConsoleWindow.restype = wintypes.HWND
kernel32.GetConsoleCP.argtypes = []
kernel32.GetConsoleCP.restype = wintypes.UINT

# AttachConsole 是进程级操作，捕获线程与回读线程不能交错切换控制台
_CONHOST_LOCK = threading.Lock()
_ATTACH_PARENT_PROCESS = 0xFFFFFFFF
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

    with _CONHOST_LOCK:
        # 即使 GetConsoleWindow 为 0，进程仍可能附着在无窗口控制台上；
        # 不先 FreeConsole 时 AttachConsole 会失败（错误码 5）。
        # 读完后若原来有控制台，再挂回父进程，避免从启动终端上被拆下来。
        had_console = bool(kernel32.GetConsoleWindow()) or int(kernel32.GetConsoleCP() or 0) != 0
        kernel32.FreeConsole()
        attached = False
        handle = None
        try:
            if not kernel32.AttachConsole(pid.value):
                return "", f"AttachConsole 失败（错误码 {ctypes.get_last_error()}）"
            attached = True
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
            if attached:
                kernel32.FreeConsole()
            if had_console:
                kernel32.AttachConsole(_ATTACH_PARENT_PROCESS)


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
    """启动时预热 UIA 与 OCR，把首次加载成本移到后台。"""
    try:
        warmup_ocr()
    except Exception:
        pass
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


def _control_blob(ctrl) -> str:
    parts = []
    for attr in ("Name", "ClassName", "AutomationId"):
        try:
            parts.append(str(getattr(ctrl, attr) or ""))
        except Exception:
            parts.append("")
    return " ".join(parts)


def _looks_like_terminal_control(ctrl) -> bool:
    blob = _control_blob(ctrl)
    if _EDITOR_FOCUS_RE.search(blob) and "xterm" not in blob.lower():
        return False
    return bool(_TERMINAL_FOCUS_RE.search(blob))


def _bounding_box(ctrl) -> tuple[int, int, int, int] | None:
    try:
        rect = ctrl.BoundingRectangle
        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        return None
    if right - left < 40 or bottom - top < 20:
        return None
    return left, top, right, bottom


def find_ide_terminal_control(hwnd: int):
    """返回 IDE 窗口里最像集成终端的无障碍控件；找不到时返回 None。"""
    try:
        import uiautomation as auto
    except Exception:
        return None
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return None
            best = None
            best_area = 0
            walked = 0
            for ctrl, _depth in auto.WalkControl(root, maxDepth=42):
                walked += 1
                if walked > 2500:
                    break
                if not _looks_like_terminal_control(ctrl):
                    continue
                box = _bounding_box(ctrl)
                if box is None:
                    if best is None:
                        best = ctrl
                    continue
                area = (box[2] - box[0]) * (box[3] - box[1])
                if area > best_area:
                    best = ctrl
                    best_area = area
            return best
    except Exception:
        return None


def ide_terminal_screen_box(hwnd: int) -> tuple[int, int, int, int] | None:
    ctrl = find_ide_terminal_control(hwnd)
    if ctrl is None:
        return None
    return _bounding_box(ctrl)


def focus_ide_terminal(hwnd: int) -> bool:
    """尽量把焦点放到集成终端。无障碍树找不到终端时返回 False，不模拟鼠标点击。"""
    ctrl = find_ide_terminal_control(hwnd)
    if ctrl is None:
        return False
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            try:
                ctrl.SetFocus()
            except Exception:
                return False
    except Exception:
        return False
    time.sleep(0.08)
    return ide_terminal_focused()


def ide_terminal_focused() -> bool:
    """当前键盘焦点是否落在 IDE 集成终端里。读不到无障碍树时返回 False。"""
    try:
        import uiautomation as auto
    except Exception:
        return False
    try:
        with auto.UIAutomationInitializerInThread():
            ctrl = auto.GetFocusedControl()
            for _ in range(14):
                if ctrl is None:
                    return False
                if _looks_like_terminal_control(ctrl):
                    return True
                blob = _control_blob(ctrl)
                if _EDITOR_FOCUS_RE.search(blob):
                    return False
                try:
                    ctrl = ctrl.GetParentControl()
                except Exception:
                    return False
    except Exception:
        return False
    return False


def _capture_ide_terminal_uia(hwnd: int) -> tuple[str, str]:
    """从 IDE 无障碍树里读取集成终端文本。聊天内容即使提到“终端”也不收录。"""
    try:
        import uiautomation as auto
    except Exception as exc:
        return "", f"uiautomation 不可用：{exc}"
    try:
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return "", "无法通过句柄创建 UIA 控件"
            best = ""
            walked = 0
            for ctrl, _depth in auto.WalkControl(root, maxDepth=42):
                walked += 1
                if walked > 2500:
                    break
                if not _looks_like_terminal_control(ctrl):
                    continue
                text = _uia_text(ctrl)
                if len(text) < 20:
                    try:
                        text = ctrl.Name or ""
                    except Exception:
                        text = ""
                if len(text) > len(best):
                    best = text
            if best.strip():
                return best, ""
            return "", "IDE 无障碍树里没有读到集成终端文本"
    except Exception as exc:
        return "", f"IDE UIA 读取异常：{exc}"


def _window_box_to_local(hwnd: int, box: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    rect = RECT()
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    left = box[0] - int(rect.left)
    top = box[1] - int(rect.top)
    right = box[2] - int(rect.left)
    bottom = box[3] - int(rect.top)
    if right - left < 40 or bottom - top < 20:
        return None
    return left, top, right, bottom


def _capture_screen_error(
    hwnd: int,
    require_error: bool = True,
    prefer_terminal: bool = False,
    crop_box: tuple[int, int, int, int] | None = None,
) -> tuple[str, str]:
    text, note = capture_error_regions(
        hwnd,
        require_error=require_error,
        prefer_terminal=prefer_terminal,
        crop_box=crop_box,
    )
    if text.strip():
        return text, ""
    return "", note or "截图里没有识别到报错"


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def capture_from_window(hwnd: int, max_lines: int = 20, require_error: bool = False) -> CaptureResult:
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
        text, note = ("", "")
        if info.is_ide:
            text, note = _capture_ide_terminal_uia(info.hwnd)
            # 诊断时终端文本里得真有报错，否则继续截图；回读命令输出时保留终端原文
            if text.strip() and (not require_error or looks_like_error(text)):
                result.source = "ide-uia"
            else:
                text = ""
        if not text.strip():
            crop = None
            if info.is_ide:
                screen_box = ide_terminal_screen_box(info.hwnd)
                if screen_box is not None:
                    crop = _window_box_to_local(info.hwnd, screen_box)
            ocr_text, ocr_note = _capture_screen_error(
                info.hwnd,
                require_error=require_error,
                prefer_terminal=info.is_ide and crop is None,
                crop_box=crop,
            )
            if ocr_text.strip() and (not require_error or ocr_text_actionable(ocr_text)):
                if info.is_ide and require_error and not ocr_looks_like_terminal(ocr_text) and crop is None:
                    note = "截图内容不像集成终端，已忽略聊天或编辑器里的文字"
                else:
                    text, note = ocr_text, ""
                    result.source = "screen-ocr"
                    result.fallback = True
            else:
                note = ocr_note or note or "当前窗口不是受支持的终端，截图里也没有识别到报错"
        result.note = note
        result.text = normalize_text(text, max_lines=max_lines)
        result.chars = len(result.text)

    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


def capture_terminal(hwnd: int, max_lines: int = 20, allow_clipboard: bool = True) -> CaptureResult:
    """读取目标窗口的终端输出；窗口读取失败时尝试用剪贴板文本兜底。"""
    t0 = time.perf_counter()
    result = capture_from_window(hwnd, max_lines=max_lines, require_error=True)
    if result.ok and result.source == "screen-ocr" and not ocr_text_actionable(result.text):
        result.text = ""
        result.chars = 0
        result.note = result.note or "截图文字里没有识别到终端报错"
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
