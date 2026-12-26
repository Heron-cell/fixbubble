"""Win32 控制线程：全局热键、单实例隐藏窗口、气泡会话期间的 Enter/Esc 键盘钩子。

线程模型：
- UI 线程（主线程）：tkinter 气泡 + 队列轮询；
- 控制线程（本模块）：GetMessage 消息循环，处理 WM_HOTKEY / 隐藏窗口 IPC / WH_KEYBOARD_LL 回调；
  回调里只做 queue.put，不做任何耗时操作，避免触发系统 LowLevelHooksTimeout。
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from typing import Callable

from .winutil import (
    MOD_NOREPEAT,
    VK_CONTROL,
    VK_ESCAPE,
    VK_MENU,
    VK_RETURN,
    VK_SHIFT,
    VK_LWIN,
    VK_RWIN,
    WM_APP_QUIT,
    WM_APP_TRIGGER,
    WM_HOTKEY,
    WM_QUIT,
    get_async_key_state,
    parse_hotkey,
)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CONTROL_CLASS_NAME = "FixBubbleControlWnd"
CONTROL_WINDOW_TITLE = "FixBubbleControl"

_HOTKEY_ID_TRIGGER = 1
_HOTKEY_ID_QUIT = 2

_WH_KEYBOARD_LL = 13
_HC_ACTION = 0
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_SYSKEYDOWN = 0x0104
_WM_SYSKEYUP = 0x0105
_WS_OVERLAPPED = 0x00000000

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
ENUMWINDOWS_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [ENUMWINDOWS_PROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_VK_R = 0x52
_ERROR_ALREADY_EXISTS = 183
INSTANCE_MUTEX_NAME = "Local\\FixBubble.SingleInstance"


class SingleInstance:
    """基于命名互斥量的单实例保护（同一登录会话内生效，进程退出时由系统自动释放）。"""

    def __init__(self, name: str = INSTANCE_MUTEX_NAME) -> None:
        self.name = name
        self.last_error = 0
        self._handle: int | None = None

    @property
    def held(self) -> bool:
        return bool(self._handle)

    def acquire(self) -> bool:
        """尝试成为唯一实例。已有实例在运行时返回 False；互斥量本身创建失败时不阻止启动。"""
        if self._handle:
            return True
        handle = kernel32.CreateMutexW(None, False, self.name)
        err = ctypes.get_last_error()
        if not handle:
            # 极端情况下（权限/资源）互斥量建不起来：退化为无单实例保护，不阻止用户使用
            self.last_error = err
            return True
        if err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None


def list_control_windows() -> list[int]:
    """枚举当前会话里所有 FixBubble 隐藏控制窗口（按 Z 序，可能包含旧版本留下的多实例）。"""
    hwnds: list[int] = []
    buf = ctypes.create_unicode_buffer(256)

    def _callback(hwnd, _lparam):
        try:
            if user32.GetClassNameW(hwnd, buf, 256) and buf.value == CONTROL_CLASS_NAME:
                hwnds.append(int(hwnd))
        except Exception:
            pass
        return True

    cb = ENUMWINDOWS_PROC(_callback)
    user32.EnumWindows(cb, 0)
    return hwnds


def control_instance_pids() -> list[int]:
    """返回所有 FixBubble 控制窗口所属进程 PID。"""
    pids: list[int] = []
    for hwnd in list_control_windows():
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            pids.append(int(pid.value))
    return pids


def find_control_window() -> int:
    """查找一个已运行的 FixBubble 实例的隐藏控制窗口。"""
    hwnds = list_control_windows()
    return hwnds[0] if hwnds else 0


def post_control(message: int) -> int:
    """向已运行的实例投递控制消息，返回成功投递的窗口数。

    - WM_APP_TRIGGER：只发给第一个实例（正常情况下也只会有一个）；
    - WM_APP_QUIT：发给所有实例（兼容旧版本残留的多实例）。
    """
    hwnds = list_control_windows()
    if not hwnds:
        return 0
    targets = hwnds if message == WM_APP_QUIT else hwnds[:1]
    count = 0
    for hwnd in targets:
        if user32.PostMessageW(hwnd, message, 0, 0):
            count += 1
    return count


def _modifiers_down() -> bool:
    for vk in (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN):
        if get_async_key_state(vk) & 0x8000:
            return True
    return False


class ControlThread:
    """管理热键、隐藏窗口与键盘钩子的后台线程。"""

    def __init__(
        self,
        hotkey: str,
        quit_hotkey: str,
        on_trigger: Callable[[], None],
        on_key: Callable[[str], None],
        on_quit: Callable[[], None],
        logger: Callable[[str], None] | None = None,
    ) -> None:
        self.hotkey = hotkey
        self.quit_hotkey = quit_hotkey
        self._on_trigger = on_trigger
        self._on_key = on_key
        self._on_quit = on_quit
        self._log = logger or (lambda _msg: None)

        self.start_error = ""
        self.hook_installed = False
        self.hotkey_registered = False
        self.quit_hotkey_registered = False

        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._hwnd = 0
        self._hook = None
        self._key_active = False
        self._retry_active = False
        self._ready = threading.Event()
        self._stopped = threading.Event()

        # ctypes 回调必须保持引用，否则可能被 GC 回收
        self._wndproc_ref = WNDPROC(self._wndproc)
        self._hookproc_ref = HOOKPROC(self._hookproc)

    # ------------------------------------------------------------------ 生命周期
    def start(self, timeout: float = 4.0) -> None:
        self._thread = threading.Thread(target=self._run, name="fixbubble-control", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)

    def stop(self) -> None:
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_APP_QUIT, 0, 0)
        elif self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        self._stopped.wait(2.0)

    def set_key_active(self, active: bool, retry: bool = False) -> None:
        """气泡显示时激活 Enter/Esc 拦截，隐藏时关闭；retry=True 时额外拦截 R（旧报错气泡的重试键）。"""
        self._key_active = bool(active)
        self._retry_active = bool(active and retry)

    @property
    def hwnd(self) -> int:
        return self._hwnd

    # ------------------------------------------------------------------ 线程主体
    def _run(self) -> None:
        # 先创建线程消息队列，确保 PostThreadMessage 可用
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = int(kernel32.GetCurrentThreadId())

        try:
            self._create_window()
            self._register_hotkeys()
            self._install_hook()
        except Exception as exc:  # 防御：初始化异常不应让进程崩溃
            self.start_error = self.start_error or f"控制线程初始化失败：{exc}"
            self._log(self.start_error)
        finally:
            self._ready.set()

        if self._hwnd:
            try:
                while True:
                    ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                    if ret <= 0:
                        break
                    if msg.message == WM_HOTKEY:
                        if msg.wParam == _HOTKEY_ID_TRIGGER:
                            self._on_trigger()
                        elif msg.wParam == _HOTKEY_ID_QUIT:
                            self._on_quit()
                    elif msg.message == WM_APP_TRIGGER:
                        self._on_trigger()
                    elif msg.message == WM_APP_QUIT:
                        # 必须通知 UI 线程退出；只 break 会留下没有热键/窗口的僵尸进程
                        self._on_quit()
                        break
                    elif msg.message == WM_QUIT:
                        break
                    else:
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
            except Exception as exc:
                self._log(f"控制线程消息循环异常：{exc}")
            finally:
                self._cleanup()
        self._stopped.set()

    def _create_window(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = None
        wc.hCursor = None
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = CONTROL_CLASS_NAME
        wc.hIconSm = None
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = ctypes.get_last_error()
            if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(f"RegisterClassExW 失败（错误码 {err}）")

        hwnd = user32.CreateWindowExW(
            0,
            CONTROL_CLASS_NAME,
            CONTROL_WINDOW_TITLE,
            _WS_OVERLAPPED,
            0, 0, 0, 0,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW 失败（错误码 {ctypes.get_last_error()}）")
        self._hwnd = int(hwnd)

    def _register_hotkeys(self) -> None:
        try:
            mods, vk = parse_hotkey(self.hotkey)
        except ValueError as exc:
            self.start_error = f"主热键配置无效（{self.hotkey!r}）：{exc}"
            self._log(self.start_error)
        else:
            if user32.RegisterHotKey(self._hwnd, _HOTKEY_ID_TRIGGER, mods | MOD_NOREPEAT, vk):
                self.hotkey_registered = True
            else:
                err = ctypes.get_last_error()
                self.start_error = (
                    f"全局热键 {self.hotkey} 注册失败（错误码 {err}，可能已被其它程序占用或被系统保留），"
                    "请修改配置文件里的 hotkey 后重启 FixBubble。"
                )
                self._log(self.start_error)

        try:
            qmods, qvk = parse_hotkey(self.quit_hotkey)
        except ValueError:
            qmods = qvk = None
        if qmods is not None and user32.RegisterHotKey(self._hwnd, _HOTKEY_ID_QUIT, qmods | MOD_NOREPEAT, qvk):
            self.quit_hotkey_registered = True
        else:
            self._log(f"退出热键 {self.quit_hotkey!r} 注册失败（不影响主功能）")

    def _install_hook(self) -> None:
        hmod = kernel32.GetModuleHandleW(None)
        hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, self._hookproc_ref, hmod, 0)
        if hook:
            self._hook = hook
            self.hook_installed = True
        else:
            self.hook_installed = False
            self._log(f"低级键盘钩子安装失败（错误码 {ctypes.get_last_error()}），将回退为气泡窗口抢焦点监听按键")

    def _cleanup(self) -> None:
        try:
            if self._hook:
                user32.UnhookWindowsHookEx(self._hook)
                self._hook = None
        except Exception:
            pass
        try:
            if self._hwnd and (self.hotkey_registered or self.quit_hotkey_registered):
                user32.UnregisterHotKey(self._hwnd, _HOTKEY_ID_TRIGGER)
                user32.UnregisterHotKey(self._hwnd, _HOTKEY_ID_QUIT)
        except Exception:
            pass
        try:
            if self._hwnd:
                user32.DestroyWindow(self._hwnd)
        except Exception:
            pass

    # ------------------------------------------------------------------ 回调
    def _wndproc(self, hwnd, msg, wparam, lparam):
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _hookproc(self, n_code, wparam, lparam):
        try:
            if n_code == _HC_ACTION and self._key_active:
                kb = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(kb.vkCode)
                hit_key = vk in (VK_RETURN, VK_ESCAPE) or (vk == _VK_R and self._retry_active)
                if hit_key and not _modifiers_down():
                    if wparam in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                        if vk == VK_RETURN:
                            self._on_key("enter")
                        elif vk == VK_ESCAPE:
                            self._on_key("escape")
                        else:
                            self._on_key("retry")
                    # 按下和抬起都吞掉，避免按键漏进终端
                    return 1
        except Exception:
            pass
        return user32.CallNextHookEx(self._hook, n_code, wparam, lparam)
