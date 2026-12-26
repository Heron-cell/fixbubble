"""窗口截图与系统 OCR。

用于 IDE / 普通窗口：终端缓冲区读不到时，截取鼠标附近的报错区域
（以及窗口底部，集成终端通常停在那里），再用 Windows 自带的
Windows.Media.Ocr 识别。不引入 Tesseract。
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import re
import subprocess
import tempfile
import threading
from ctypes import wintypes
from pathlib import Path

from .rules import is_prompt_line, looks_like_error
from .winutil import get_cursor_pos

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020

# 中文 OCR 常在汉字之间插入空格，规则匹配前先收拢
_CJK_SPACE_RE = re.compile(r"([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_CJK_PUNCT_SPACE_RE = re.compile(r"\s*([，。；：、！？（）【】《》])\s*")

# OCR 兜底只接受“像终端输出”的强报错行，避免把聊天/文档里的“报错”二字当成故障
_TERMINAL_SURFACE_RE = re.compile(
    r"\b(?:TERMINAL|PROBLEMS|OUTPUT|DEBUG CONSOLE|PORTS)\b|终端|问题|输出|调试控制台",
    re.IGNORECASE,
)

_STRONG_ERROR_RE = re.compile(
    r"Traceback \(most recent call last\)|"
    r"\b[A-Za-z_][\w.]*(?:Error|Exception)\b|"
    r"不是内部或外部命令|无法将.+识别为|禁止运行脚本|拒绝访问|找不到指定的路径|"
    r"command not found|is not recognized as an internal or external command|"
    r"No such file or directory|Cannot find module|No module named|"
    r"npm ERR!|ENOENT|EADDRINUSE|EACCES|ENOSPC|"
    r"error C\d+|error CS\d+|undefined reference|Segmentation fault|panic:",
    re.IGNORECASE,
)

user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.GetWindowRect.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


_OCR_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding $false
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null
$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics,ContentType=WindowsRuntime]

function Await-WinRT($WinRtTask, [Type]$ResultType) {
  $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
  } | Select-Object -First 1
  $netTask = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  return $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage((New-Object Windows.Globalization.Language 'en-US'))
}
if (-not $engine) {
  [Console]::Out.WriteLine('ERR OCR engine unavailable')
  [Console]::Out.Flush()
  exit 2
}
[Console]::Out.WriteLine('READY')
[Console]::Out.Flush()

while ($true) {
  $path = [Console]::In.ReadLine()
  if ($null -eq $path -or $path -eq 'QUIT') { break }
  try {
    $file = Await-WinRT ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
    $stream = Await-WinRT ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $fmt = $bitmap.BitmapPixelFormat
    if ($fmt -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Gray8 -and $fmt -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8) {
      $bitmap = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert($bitmap, [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8)
    }
    $result = Await-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    $text = [string]$result.Text
    $bytes = [Text.Encoding]::UTF8.GetBytes($text)
    $b64 = [Convert]::ToBase64String($bytes)
    [Console]::Out.WriteLine('OK ' + $b64)
  } catch {
    $msg = $_.Exception.Message -replace '[\r\n]+', ' '
    [Console]::Out.WriteLine('ERR ' + $msg)
  }
  [Console]::Out.Flush()
}
"""


_EXCEPTION_NAMES = (
    "ModuleNotFoundError",
    "FileNotFoundError",
    "PermissionError",
    "ImportError",
    "SyntaxError",
    "IndentationError",
    "NameError",
    "TypeError",
    "ValueError",
    "KeyError",
    "IndexError",
    "AttributeError",
    "RuntimeError",
    "OSError",
    "TimeoutError",
    "ConnectionError",
    "UnicodeDecodeError",
    "NotImplementedError",
)
_ERROR_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]{2,}(?:Error|Exception)\b")
_QUOTE_SPACE_RE = re.compile(r"(['\"])\s*([^'\"\n]+?)\s*\1")
_OCR_PHRASE_FIXES = (
    (re.compile(r"\bN[O0]\s+module\s+named\b", re.IGNORECASE), "No module named"),
    (re.compile(r"\bN[O0]\s+such\s+fi[l1I]e\s+[o0O]\s*r\s+directory\b", re.IGNORECASE), "No such file or directory"),
    (re.compile(r"npm\s*E\s*R\s*R\s*[!！]?", re.IGNORECASE), "npm ERR!"),
    (
        re.compile(
            r"i[sS]\s+not\s+recognized\s+a\s*[sS]\s+an?\s+internal\s+[o0O]\s*r\s+external\s+command",
            re.IGNORECASE,
        ),
        "is not recognized as an internal or external command",
    ),
    (re.compile(r"cannot\s+find\s+modu[l1I]e\b", re.IGNORECASE), "Cannot find module"),
    (
        re.compile(
            r"N\s*[O0]\s+s\s*u\s*c\s*h\s+f\s*i\s*[l1I]\s*e\s+[0oO]\s*r\s+d\s*i\s*r\s*e\s*c\s*t\s*o\s*r\s*y",
            re.IGNORECASE,
        ),
        "No such file or directory",
    ),
    (re.compile(r"\[\s*Errno\s+(\d+)\s*\]", re.IGNORECASE), r"[Errno \1]"),
)
_BASH_NOT_FOUND_RE = re.compile(
    r"b\s*a\s*s\s*h\s*[:：]\s*((?:[A-Za-z0-9_.\-]\s*){1,40})\s*[:：]\s*command\s+not\s+found",
    re.IGNORECASE,
)


def _ocr_confusion_key(token: str) -> str:
    return token.lower().replace("1", "l").replace("0", "o").replace("5", "s")


def repair_ocr_errors(text: str) -> str:
    """纠正系统 OCR 在常见报错词上的 1/l、0/o 误读，不改路径和普通单词。"""
    if not text:
        return ""

    def _fix_exception(match: re.Match[str]) -> str:
        token = match.group(0)
        key = _ocr_confusion_key(token)
        for name in _EXCEPTION_NAMES:
            if _ocr_confusion_key(name) == key:
                return name
        return token

    fixed = _ERROR_TOKEN_RE.sub(_fix_exception, text)
    for pattern, repl in _OCR_PHRASE_FIXES:
        fixed = pattern.sub(repl, fixed)

    def _fix_bash(match: re.Match[str]) -> str:
        cmd = re.sub(r"\s+", "", match.group(1))
        if not cmd:
            return match.group(0)
        return f"bash: {cmd}: command not found"

    fixed = _BASH_NOT_FOUND_RE.sub(_fix_bash, fixed)
    fixed = _QUOTE_SPACE_RE.sub(lambda m: f"{m.group(1)}{m.group(2).strip()}{m.group(1)}", fixed)
    return fixed


def collapse_ocr_text(text: str) -> str:
    """收拢 OCR 在汉字之间插入的空格，并纠正常见报错词误读。"""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _CJK_SPACE_RE.sub(r"\1", cleaned)
    cleaned = _CJK_PUNCT_SPACE_RE.sub(r"\1", cleaned)
    lines = [line.rstrip() for line in cleaned.split("\n")]
    return repair_ocr_errors("\n".join(lines).strip())


def ocr_looks_like_terminal(text: str) -> bool:
    """截图文字是否来自终端表面，而不是编辑器或聊天。"""
    cleaned = collapse_ocr_text(text)
    if not cleaned:
        return False
    if _TERMINAL_SURFACE_RE.search(cleaned):
        return True
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if any(is_prompt_line(line) for line in lines):
        return True
    # 提示符和命令在同一行，例如 PS C:\proj> python app.py
    return any(re.search(r"(?:^|\s)(?:PS\s+)?[A-Za-z]:\\[^>\n]*>\s*\S", line) for line in lines)


def ocr_text_actionable(text: str) -> bool:
    """OCR 文本是否像终端里的真实报错，而不是界面上的说明文字。"""
    cleaned = collapse_ocr_text(text)
    if not cleaned or not looks_like_error(cleaned):
        return False
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped or len(stripped) > 240:
            continue
        if _STRONG_ERROR_RE.search(stripped):
            return True
    return False


def clamp_region(
    win_w: int,
    win_h: int,
    center_x: int,
    center_y: int,
    region_w: int,
    region_h: int,
) -> tuple[int, int, int, int]:
    """把以 (center_x, center_y) 为中心的矩形限制在窗口内，返回 (left, top, right, bottom)。"""
    win_w = max(1, int(win_w))
    win_h = max(1, int(win_h))
    region_w = max(1, min(int(region_w), win_w))
    region_h = max(1, min(int(region_h), win_h))
    left = int(center_x) - region_w // 2
    top = int(center_y) - region_h // 2
    left = max(0, min(left, win_w - region_w))
    top = max(0, min(top, win_h - region_h))
    return left, top, left + region_w, top + region_h


def _bitmap_to_image(hdc, bmp, width: int, height: int):
    from PIL import Image

    header = BITMAPINFOHEADER()
    header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    header.biWidth = width
    header.biHeight = -height
    header.biPlanes = 1
    header.biBitCount = 32
    buf = (ctypes.c_char * (width * height * 4))()
    got = gdi32.GetDIBits(hdc, bmp, 0, height, buf, ctypes.byref(header), 0)
    if not got:
        return None
    return Image.frombuffer("RGB", (width, height), bytes(buf), "raw", "BGRX", 0, 1)


def _image_mostly_blank(image) -> bool:
    gray = image.convert("L")
    low, high = gray.getextrema()
    return high - low < 8


def grab_window_image(hwnd: int):
    """截取窗口图像。优先 PrintWindow，空白时再退回屏幕 BitBlt。失败返回 None。"""
    hwnd = int(hwnd or 0)
    if not hwnd or user32.IsIconic(hwnd):
        return None
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width < 80 or height < 40:
        return None

    def _paint(use_print: bool):
        src = user32.GetWindowDC(hwnd) if use_print else user32.GetDC(0)
        if not src:
            return None
        mem = gdi32.CreateCompatibleDC(src)
        bmp = gdi32.CreateCompatibleBitmap(src, width, height)
        old = gdi32.SelectObject(mem, bmp)
        try:
            if use_print:
                ok = bool(user32.PrintWindow(hwnd, mem, PW_RENDERFULLCONTENT))
            else:
                ok = bool(gdi32.BitBlt(mem, 0, 0, width, height, src, int(rect.left), int(rect.top), SRCCOPY))
            if not ok:
                return None
            return _bitmap_to_image(mem, bmp, width, height)
        finally:
            gdi32.SelectObject(mem, old)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mem)
            user32.ReleaseDC(hwnd if use_print else 0, src)

    image = _paint(True)
    if image is None or _image_mostly_blank(image):
        fallback = _paint(False)
        if fallback is not None:
            image = fallback
    if image is None:
        return None
    return image, (int(rect.left), int(rect.top), width, height)


class _OcrWorker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._script_path: Path | None = None

    def _ensure_script(self) -> Path:
        if self._script_path and self._script_path.exists():
            return self._script_path
        path = Path(tempfile.gettempdir()) / "fixbubble_ocr_worker.ps1"
        path.write_text(_OCR_SCRIPT, encoding="utf-8-sig")
        self._script_path = path
        return path

    def _start(self) -> None:
        self.stop()
        script = self._ensure_script()
        self._proc = subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert self._proc.stdout is not None
        ready = self._proc.stdout.readline().strip()
        if ready != "READY":
            self.stop()
            raise RuntimeError(ready or "OCR 进程没有就绪")

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write("QUIT\n")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass

    def _readline(self, proc: subprocess.Popen[str], timeout: float) -> str:
        assert proc.stdout is not None
        box: list[str] = []

        def _read() -> None:
            try:
                box.append(proc.stdout.readline())
            except Exception:
                box.append("")

        thread = threading.Thread(target=_read, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            self.stop()
            return ""
        return box[0] if box else ""

    def recognize_file(self, path: str, timeout: float = 8.0) -> tuple[str, str]:
        """识别图片，返回 (文本, 错误信息)。"""
        with self._lock:
            try:
                if self._proc is None or self._proc.poll() is not None:
                    self._start()
                assert self._proc is not None and self._proc.stdin and self._proc.stdout
                self._proc.stdin.write(path + "\n")
                self._proc.stdin.flush()
                line = self._readline(self._proc, timeout)
            except Exception as exc:
                self.stop()
                return "", f"OCR 调用失败：{exc}"
        raw = (line or "").strip()
        if raw == "OK" or raw.startswith("OK "):
            payload = raw[3:] if raw.startswith("OK ") else ""
            try:
                text = base64.b64decode(payload.encode("ascii")).decode("utf-8", errors="replace") if payload else ""
            except Exception as exc:
                return "", f"OCR 结果无法解码：{exc}"
            return text, ""
        if raw.startswith("ERR "):
            return "", raw[4:]
        self.stop()
        return "", raw or "OCR 没有返回结果"


_WORKER = _OcrWorker()
atexit.register(_WORKER.stop)


def warmup_ocr() -> None:
    """后台拉起 OCR 进程，避免第一次诊断时再付 PowerShell 启动成本。"""
    try:
        with _WORKER._lock:
            if _WORKER._proc is None or _WORKER._proc.poll() is not None:
                _WORKER._start()
    except Exception:
        pass


def ocr_available() -> bool:
    try:
        warmup_ocr()
        return _WORKER._proc is not None and _WORKER._proc.poll() is None
    except Exception:
        return False


def recognize_image(image) -> tuple[str, str]:
    """对 PIL 图像做 OCR，返回 (收拢后的文本, 错误信息)。"""
    if image is None:
        return "", "没有可识别的图像"
    width, height = image.size
    # 终端常见深色底浅色字，系统 OCR 对浅底深字更稳
    from PIL import ImageOps, ImageStat

    gray = image.convert("L")
    if ImageStat.Stat(gray).mean[0] < 110:
        image = ImageOps.invert(image.convert("RGB"))
        image = ImageOps.autocontrast(image)
    # Windows 10 早期 OCR 上限约 2600，过大时先缩小，识别质量仍够读报错行
    limit = 2400
    width, height = image.size
    if width > limit or height > limit:
        scale = min(limit / width, limit / height)
        image = image.resize((max(1, int(width * scale)), max(1, int(height * scale))))
    handle = tempfile.NamedTemporaryFile(prefix="fixbubble_ocr_", suffix=".png", delete=False)
    path = handle.name
    handle.close()
    try:
        image.save(path, format="PNG")
        text, err = _WORKER.recognize_file(path)
        if err:
            return "", err
        return collapse_ocr_text(text), ""
    except Exception as exc:
        return "", f"OCR 失败：{exc}"
    finally:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass


def _accept_ocr_text(text: str, require_error: bool, require_terminal: bool) -> bool:
    if not text:
        return False
    if require_terminal and not ocr_looks_like_terminal(text):
        return False
    if require_error and not ocr_text_actionable(text):
        return False
    return True


def capture_error_regions(
    hwnd: int,
    require_error: bool = True,
    prefer_terminal: bool = False,
    crop_box: tuple[int, int, int, int] | None = None,
) -> tuple[str, str]:
    """截取终端面板、鼠标附近或窗口底部，返回 OCR 文本。

    require_error=True 时只返回像终端报错的文本；回读命令输出时传 False。
    prefer_terminal=True 时先读窗口底部，并且只接受像终端表面的文字。
    crop_box 是窗口内坐标，用于只识别已经定位到的终端区域。
    """
    grabbed = grab_window_image(hwnd)
    if grabbed is None:
        return "", "无法截取当前窗口"
    image, (origin_x, origin_y, width, height) = grabbed
    cursor_x, cursor_y = get_cursor_pos()
    local_x = cursor_x - origin_x
    local_y = cursor_y - origin_y
    if not (0 <= local_x < width and 0 <= local_y < height):
        local_x, local_y = width // 2, int(height * 0.72)

    if crop_box is not None:
        left, top, right, bottom = crop_box
        left = max(0, min(width - 1, left))
        top = max(0, min(height - 1, top))
        right = max(left + 1, min(width, right))
        bottom = max(top + 1, min(height, bottom))
        regions = [(left, top, right, bottom)]
    elif prefer_terminal:
        regions = [
            (0, int(height * 0.52), width, height),
            clamp_region(width, height, local_x, local_y, min(width, 1280), min(height, 720)),
        ]
    else:
        regions = [
            clamp_region(width, height, local_x, local_y, min(width, 1280), min(height, 720)),
            (0, int(height * 0.55), width, height),
        ]
    notes: list[str] = []
    seen: set[tuple[int, int, int, int]] = set()
    for box in regions:
        if box in seen:
            continue
        seen.add(box)
        crop = image.crop(box)
        text, err = recognize_image(crop)
        if err:
            notes.append(err)
            continue
        need_terminal = prefer_terminal or (crop_box is not None and require_error)
        if _accept_ocr_text(text, require_error, need_terminal):
            return text, ""
        if text:
            notes.append("截图文字里没有识别到终端报错")
    return "", "；".join(notes) if notes else "截图里没有识别到报错"
