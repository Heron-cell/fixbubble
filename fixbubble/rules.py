"""本地报错规则库：把终端里的常见报错文本映射为一句修复命令。

设计目标：
- 纯本地、毫秒级：所有正则预编译，输入是终端最后若干行文本；
- 数据与逻辑分离：Rule 定义匹配模式，builder 负责动态提取（模块名、端口等）；
- 保守输出：不确定时宁可不给命令，也不把可疑内容拼进命令里。
"""

from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass
from typing import Callable

from .models import RISK_CONFIRM, RISK_SAFE, Diagnosis

# ---------------------------------------------------------------------------
# 文本清洗与特征判断
# ---------------------------------------------------------------------------

_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI 序列（颜色、光标）
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC 序列（标题等）
    r"|\x1b[@-Z\\-_]"  # 其它两字节转义
)

# 判断一段文本是否"像报错"，用于剪贴板兜底与 UI 预览
ERROR_HINT_RE = re.compile(
    r"Traceback \(most recent call last\)|"
    r"\b[A-Za-z_]*(?:Error|Exception)\b|"
    r"\berror\b|\bfatal\b|\bfailed\b|\bcannot\b|\bdenied\b|"
    r"不是内部或外部命令|无法将|禁止运行脚本|拒绝访问|找不到指定的路径|"
    r"command not found|No such file|not recognized|ENOENT|EADDRINUSE|EACCES|ENOSPC|"
    r"Segmentation fault|core dumped|panic:|Cannot find module|No module named|"
    r"Address already in use|already in use|refusing to merge|Updates were rejected",
    re.IGNORECASE,
)

# 提示符：普通 PowerShell、venv/conda 前缀（(.venv) PS C:\...>）、cmd、以及 user@host
_PROMPT_LINE_RE = re.compile(
    r"^\s*(?:"
    r"(?:\([^)\r\n]{0,64}\)\s*)?PS(?:\s+\S.*)?\s*>"
    r"|[A-Za-z]:\\[^>]*>"
    r"|[\w.@-]+@[\w.-]+:[^$#]*[$#]"
    r")\s*$"
)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def normalize_text(text: str, max_lines: int = 20) -> str:
    """去 ANSI、去行尾空白、去掉末尾空行，并只保留最后 max_lines 行。"""
    cleaned = strip_ansi(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in cleaned.split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    if max_lines and len(lines) > max_lines:
        lines = lines[-max_lines:]
    return "\n".join(lines)


def looks_like_error(text: str) -> bool:
    if not text or not text.strip():
        return False
    return bool(ERROR_HINT_RE.search(strip_ansi(text)))


def last_meaningful_line(text: str) -> str:
    """返回最后一行"有信息量"的文本（跳过空行和 shell 提示符）。"""
    lines = normalize_text(text, max_lines=500).split("\n")
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if _PROMPT_LINE_RE.match(stripped):
            continue
        return stripped
    return ""


def is_prompt_line(line: str) -> bool:
    """该行是否是 shell 提示符（如 PS C:\\...>、C:\\...>、user@host:$ 等）。"""
    return bool(_PROMPT_LINE_RE.match((line or "").strip()))


# 比 ERROR_HINT_RE 更严格：只在新增输出里出现"真正像报错"的结构时才认为出现了新报错，
# 避免普通输出里恰好带 error / failed 字样（如 "error handling"、"0 failed"）被误判。
_FRESH_ERROR_PATTERNS = [
    re.compile(r"Traceback \(most recent call last\)"),
    re.compile(r"^\s*\[?(?:ERROR|FATAL|CRITICAL)\]?\s*:", re.M),
    re.compile(r"^\s*(?:error|fatal):\s", re.M | re.IGNORECASE),
    re.compile(r"^\s*(?:[\w.]+\.)?[A-Z]\w*(?:Error|Exception)\b", re.M),
    re.compile(r"^\s*(?:Error|Exception)\s*:", re.M),
    re.compile(
        r"\b(?:command not found|is not recognized as an internal or external command|"
        r"No such file or directory|Permission denied|Access is denied)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*(?:npm ERR!|ERR!|error TS\d+|error\[E\d+\]|FAILED\b)", re.M),
    re.compile(r"^\s*E\s+\w*(?:Error|Exception)\b", re.M),
    re.compile(r"\bpanicked at\b|^\s*thread '.*' panicked", re.M),
]


def looks_like_fresh_error(text: str) -> bool:
    """判断"命令新增输出"里是否出现了真正像报错的信号（用于 fresh_after_exec / followup）。"""
    if not text or not text.strip():
        return False
    cleaned = strip_ansi(text)
    return any(p.search(cleaned) for p in _FRESH_ERROR_PATTERNS)


# ---------------------------------------------------------------------------
# 模块名 → PyPI 包名映射（只收录常见、确定无误的对应关系）
# ---------------------------------------------------------------------------

PIP_PACKAGE_MAP: dict[str, str] = {
    "cv2": "opencv-python",
    "PIL": "pillow",
    "sklearn": "scikit-learn",
    "skimage": "scikit-image",
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodome",
    "jwt": "PyJWT",
    "jose": "python-jose",
    "dateutil": "python-dateutil",
    "serial": "pyserial",
    "usb": "pyusb",
    "win32api": "pywin32",
    "win32gui": "pywin32",
    "win32con": "pywin32",
    "win32com": "pywin32",
    "win32clipboard": "pywin32",
    "win32process": "pywin32",
    "win32event": "pywin32",
    "pywintypes": "pywin32",
    "pythoncom": "pywin32",
    "docx": "python-docx",
    "pptx": "python-pptx",
    "fitz": "PyMuPDF",
    "MySQLdb": "mysqlclient",
    "psycopg2": "psycopg2-binary",
    "grpc": "grpcio",
    "multipart": "python-multipart",
    "OpenSSL": "pyOpenSSL",
    "nacl": "PyNaCl",
    "mpl_toolkits": "matplotlib",
    "rest_framework": "djangorestframework",
    "telebot": "pyTelegramBotAPI",
    "discord": "discord.py",
    "pymysql": "PyMySQL",
    "redis": "redis",
    "sqlalchemy": "SQLAlchemy",
    "pydantic": "pydantic",
    "flask": "Flask",
    "django": "Django",
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "requests": "requests",
    "jinja2": "Jinja2",
    "httpx": "httpx",
    "aiohttp": "aiohttp",
    "pytest": "pytest",
    "numpy": "numpy",
    "pandas": "pandas",
    "scipy": "scipy",
    "matplotlib": "matplotlib",
    "seaborn": "seaborn",
    "openpyxl": "openpyxl",
    "xlrd": "xlrd",
    "lxml": "lxml",
    "tqdm": "tqdm",
    "rich": "rich",
    "click": "click",
    "loguru": "loguru",
    "psutil": "psutil",
    "torch": "torch",
    "torchvision": "torchvision",
    "torchaudio": "torchaudio",
    "tensorflow": "tensorflow",
    "keras": "keras",
    "transformers": "transformers",
    "datasets": "datasets",
    "accelerate": "accelerate",
    "openai": "openai",
    "anthropic": "anthropic",
    "streamlit": "streamlit",
    "gradio": "gradio",
    "playwright": "playwright",
    "selenium": "selenium",
    "pyautogui": "pyautogui",
    "pynput": "pynput",
    "uiautomation": "uiautomation",
    "pystray": "pystray",
    "websockets": "websockets",
    "networkx": "networkx",
    "sympy": "sympy",
    "nltk": "nltk",
    "spacy": "spacy",
    "pdfplumber": "pdfplumber",
    "PyPDF2": "PyPDF2",
    "pypdf": "pypdf",
    "tabulate": "tabulate",
    "colorama": "colorama",
    "schedule": "schedule",
    "qrcode": "qrcode",
    "pkg_resources": "setuptools",
    "setuptools": "setuptools",
    "watchdog": "watchdog",
    "isort": "isort",
    "black": "black",
    "ruff": "ruff",
    "flake8": "flake8",
    "mypy": "mypy",
}

# 标准库/解释器相关：不能简单 pip install 同名包的模块
# 值为 str → 只解释、不给命令；值为 (解释, 命令) → 给安全命令
STDLIB_SPECIAL: dict[str, str | tuple[str, str]] = {
    "tkinter": "tkinter 是 Python 自带的 GUI 组件，不能用 pip 安装：请重装 python.org 官方安装包并勾选 tcl/tk 组件。",
    "ssl": "ssl 是标准库组件，当前 Python 缺少 OpenSSL 支持：请改用 python.org 官方安装包重装。",
    "sqlite3": "sqlite3 是标准库组件，当前 Python 缺少 SQLite 支持：请使用官方安装包修复安装。",
    "venv": "venv 是标准库组件，当前 Python 安装不完整：请使用官方安装包修复/重装 Python。",
    "ensurepip": "ensurepip 是标准库组件，当前 Python 安装不完整：请使用官方安装包修复/重装 Python。",
    "distutils": ("Python 3.12+ 移除了标准库 distutils，安装 setuptools 即可恢复兼容。", "python -m pip install setuptools"),
    "imp": "imp 模块已在 Python 3.12 移除：请改用 importlib 系列 API。",
}

# 这些名字更像"本地项目里的模块"，缺了不应 pip install 同名包
_LOCAL_MODULE_HINTS = {
    "src", "app", "config", "configs", "utils", "util", "main", "models", "model", "api", "core",
    "tests", "test", "data", "scripts", "script", "server", "client", "common", "lib", "libs",
    "package", "project", "backend", "frontend", "handlers", "services", "views", "routes",
    "settings", "constants", "helpers", "modules", "controllers", "schemas", "database", "db",
}

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MODULE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _pip_install(pkg: str) -> str:
    return f"python -m pip install {pkg}"


def _is_stdlib_module(name: str) -> bool:
    """标准库模块缺失时应修复 Python，而不是 pip install 同名包。"""
    top = (name or "").split(".")[0]
    if not top:
        return False
    stdlib = getattr(sys, "stdlib_module_names", ())
    return top in stdlib or name in stdlib


# ---------------------------------------------------------------------------
# 规则数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Built:
    """builder 的返回值；字段为 None 时回退到 Rule 上的默认值。"""

    command: str | None = None
    summary: str | None = None
    title: str | None = None
    risk: str | None = None
    confidence: float | None = None
    note: str | None = None
    # 用于区分"builder 有意不给命令"和"builder 没设置命令"：
    # builder 永远显式返回 command（None 表示无命令），因此无需额外标记。


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    patterns: tuple[re.Pattern[str], ...]
    summary: str
    command: str | None = None
    builder: Callable[[re.Match[str], str], Built | None] | None = None
    risk: str = RISK_SAFE
    confidence: float = 0.9
    priority: int = 50

    def match_last(self, text: str) -> re.Match[str] | None:
        """返回该规则所有 pattern 中"最靠后结束"的一次匹配。"""
        best: re.Match[str] | None = None
        for pat in self.patterns:
            last = None
            for last in pat.finditer(text):
                pass
            if last is not None and (best is None or last.end() >= best.end()):
                best = last
        return best


def _p(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.MULTILINE) for p in patterns)


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def _extract_port(text: str) -> int | None:
    patterns = (
        re.compile(r"Port\s+(\d{2,5})\s+is already in use", re.IGNORECASE),
        re.compile(r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0)[:\s]+(\d{2,5})"),
        re.compile(r"\(\s*['\"][^'\"]*['\"]\s*,\s*(\d{2,5})\s*\)"),
        re.compile(r":{2,3}(\d{2,5})\b"),
        re.compile(r"\bport\s*[:=]\s*(\d{2,5})", re.IGNORECASE),
    )
    for pat in patterns:
        for m in pat.finditer(text):
            port = int(m.group(1))
            if 1 <= port <= 65535:
                return port
    return None


def _build_py_module_missing(m: re.Match[str], text: str) -> Built | None:
    module = (m.group("module") or "").strip().rstrip(".")
    if not module or not re.match(r"^\.?[A-Za-z_][A-Za-z0-9_.]*$", module):
        return None
    if module.startswith("."):
        return Built(
            summary="相对导入失败：请检查包目录结构（是否有 __init__.py）以及运行方式（推荐在项目根目录用 python -m 包名 运行）。",
            confidence=0.6,
        )

    top = module.split(".")[0]

    if module == "google.protobuf" or module.startswith("google.protobuf."):
        return Built(
            command=_pip_install("protobuf"),
            summary="缺少 protobuf 库（google.protobuf 由 protobuf 包提供）。",
            confidence=0.92,
        )

    special = STDLIB_SPECIAL.get(module) or STDLIB_SPECIAL.get(top)
    if special is not None:
        if isinstance(special, tuple):
            return Built(command=special[1], summary=special[0], confidence=0.9)
        return Built(summary=special, confidence=0.85)

    if _is_stdlib_module(module) or _is_stdlib_module(top):
        return Built(
            summary=f"“{module}” 是 Python 标准库模块，当前环境找不到它：请修复或重装官方 Python，不要用 pip 安装同名第三方包。",
            confidence=0.84,
        )

    pkg = PIP_PACKAGE_MAP.get(module) or PIP_PACKAGE_MAP.get(top)
    if pkg is not None:
        if not _PACKAGE_RE.match(pkg):
            return None
        note = "" if pkg.lower() == module.lower() else f"模块名 “{module}” 对应的 PyPI 包名是 “{pkg}”。"
        return Built(
            command=_pip_install(pkg),
            summary=f"缺少 Python 模块 “{module}”，安装对应的 pip 包即可。",
            confidence=0.95,
            note=note,
        )

    if top.lower() in _LOCAL_MODULE_HINTS:
        return Built(
            summary=f"找不到本地模块/包 “{module}”：请在项目根目录运行（推荐 python -m 包名），并检查目录名拼写、是否缺少 __init__.py。",
            confidence=0.65,
        )

    if not _MODULE_IDENT_RE.match(top) or len(top) > 60:
        return None
    return Built(
        command=_pip_install(top),
        summary=f"缺少 Python 模块 “{module}”，按同名包尝试安装。",
        confidence=0.7,
        note="未在内置映射表中找到该模块，按同名包安装；若安装后仍报错，请核对 PyPI 上的真实包名。",
    )


def _build_import_name(m: re.Match[str], text: str) -> Built | None:
    mod = m.group("mod")
    name = m.group("name")
    top = mod.split(".")[0]
    pkg = PIP_PACKAGE_MAP.get(mod) or PIP_PACKAGE_MAP.get(top)
    if pkg and _PACKAGE_RE.match(pkg):
        return Built(
            command=f"python -m pip install --upgrade {pkg}",
            risk=RISK_CONFIRM,
            confidence=0.78,
            summary=f"无法从 {mod} 导入 {name}：常见于包版本不匹配或循环导入。先尝试升级 {pkg}；若无效请检查循环导入。",
        )
    if _MODULE_IDENT_RE.match(top) and top.lower() not in _LOCAL_MODULE_HINTS and len(top) <= 50:
        return Built(
            command=f"python -m pip install --upgrade {top}",
            risk=RISK_CONFIRM,
            confidence=0.62,
            summary=f"无法从 {mod} 导入 {name}：常见于包版本不匹配或循环导入。若 {mod} 是第三方库，可尝试升级（按同名包）；若它是你的本地模块，请检查循环导入。",
        )
    return Built(
        summary=f"无法从 {mod} 导入 {name}：常见于循环导入，或已安装的库版本与代码不匹配。",
        confidence=0.7,
    )


def _build_dll_load(m: re.Match[str], text: str) -> Built | None:
    mod = m.group("module")
    top = mod.split(".")[0]
    pkg = PIP_PACKAGE_MAP.get(mod) or PIP_PACKAGE_MAP.get(top)
    if pkg and _PACKAGE_RE.match(pkg):
        return Built(
            command=f"python -m pip install --force-reinstall {pkg}",
            risk=RISK_CONFIRM,
            confidence=0.8,
            summary=f"加载 {mod} 的 DLL 失败：通常是包安装损坏或与当前 Python 版本/位数不匹配，重新安装 {pkg} 可解决大部分情况。",
        )
    return Built(
        summary=f"加载 {mod} 的 DLL 失败：请确认该库的位数与 Python 一致（64 位），并尝试重新安装对应包。",
        confidence=0.65,
    )


_MIRROR_SET_CMD = "python -m pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple"


def _is_pip_context(text: str) -> bool:
    low = text.lower()
    return any(k in low for k in ("pip", "pypi", "could not fetch url", "retrying", "collecting", "downloading"))


def _build_pip_ssl(m: re.Match[str], text: str) -> Built | None:
    if not _is_pip_context(text):
        return None
    return Built(
        command=_MIRROR_SET_CMD,
        summary="pip 下载时 SSL 证书校验失败：常见于代理/抓包工具或系统时间异常；可切换国内镜像源后重试。",
        risk=RISK_CONFIRM,
        confidence=0.75,
    )


def _build_pip_network(m: re.Match[str], text: str) -> Built | None:
    if not _is_pip_context(text):
        return None
    return Built(
        command=_MIRROR_SET_CMD,
        summary="pip 无法连接到包源：检查网络/代理，或切换国内镜像源后重试。",
        risk=RISK_CONFIRM,
        confidence=0.72,
    )


def _build_pip_no_version(m: re.Match[str], text: str) -> Built | None:
    raw = m.group("name").strip().strip("'\"")
    base = re.split(r"[<>=!~\[;\s]", raw)[0]
    if not _PACKAGE_RE.match(base):
        return None
    if not re.match(r"^[A-Za-z0-9_.\-\[\]=<>!~,]+$", raw):
        return None
    rendered = raw if re.match(r"^[A-Za-z0-9_.\-]+$", raw) else f'"{raw}"'
    return Built(
        command=f"python -m pip install {rendered} -i https://pypi.tuna.tsinghua.edu.cn/simple",
        risk=RISK_CONFIRM,
        confidence=0.72,
        summary="找不到满足条件的包版本：先核对包名拼写与版本约束；若包名正确，尝试换清华镜像源安装。",
        note="若版本号确实不存在，请去掉版本限制或查询可用版本。",
    )


def _build_port_in_use(m: re.Match[str], text: str) -> Built:
    port = _extract_port(text)
    if port is None:
        return Built(
            summary="端口已被占用：找到占用端口的进程并结束它，或改用其它端口（例如 8001）。",
            confidence=0.82,
        )
    return Built(
        command=f"netstat -ano | findstr :{port} | findstr LISTENING",
        confidence=0.9,
        summary=f"端口 {port} 已被占用：先查出占用进程的 PID（最后一列），再执行 taskkill /F /PID <PID>，或改用其它端口。",
        note="只给安全的查询命令，不会自动结束进程。",
    )


def _build_conn_refused(m: re.Match[str], text: str) -> Built:
    port = _extract_port(text)
    if port is None:
        return Built(
            summary="连接被拒绝：目标服务没有启动，或地址/端口写错。先启动服务（如后端、数据库、Docker 容器）再重试。",
            confidence=0.78,
        )
    return Built(
        command=f"netstat -ano | findstr :{port} | findstr LISTENING",
        confidence=0.8,
        summary=f"连接被拒绝：目标服务没有启动或端口写错。先确认 {port} 端口是否真的在监听。",
    )


def _build_npm_missing_package_json(m: re.Match[str], text: str) -> Built | None:
    """只有明确指向 package.json 缺失时才建议 npm init，避免其它 ENOENT 误伤。"""
    if "package.json" not in (text or "").lower():
        return None
    return Built(
        command="npm init -y",
        risk=RISK_CONFIRM,
        confidence=0.72,
        summary="当前目录没有 package.json：先 cd 到前端项目根目录；如果这是新项目，用 npm init -y 生成默认配置。",
    )


def _build_docker_daemon(m: re.Match[str], text: str) -> Built | None:
    low = (text or "").lower()
    if "docker" not in low and "docker_engine" not in low:
        return None
    return Built(
        command='Start-Process "C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe"',
        risk=RISK_CONFIRM,
        confidence=0.78,
        summary="Docker 守护进程没有运行：启动 Docker Desktop（已安装的话执行下面的命令），等它就绪后重试。",
    )


def _build_npm_module_missing(m: re.Match[str], text: str) -> Built:
    mod = (m.group("module") or "").strip()
    if mod.startswith(".") or mod.startswith("/") or mod.startswith("node:"):
        return Built(
            summary=f"找不到本地模块 “{mod}”：检查相对路径、文件扩展名（.js/.mjs）和 package.json 的 type 设置。",
            confidence=0.65,
        )
    return Built(
        command="npm install",
        summary=f"缺少 npm 依赖 “{mod}”：在 package.json 所在目录执行 npm install。",
        confidence=0.85,
    )


# 命令缺失时的修复映射：(说明, 命令, 风险, 置信度, 补充说明)
_CMD_NOT_FOUND_MAP: dict[str, tuple[str, str | None, str, float, str]] = {
    "pip": ("pip 命令不在 PATH 中：用内置 ensurepip 修复后，可继续用 python -m pip。", "python -m ensurepip --upgrade", RISK_SAFE, 0.9, ""),
    "pip3": ("pip3 命令不在 PATH 中：用内置 ensurepip 修复后，可继续用 python -m pip。", "python -m ensurepip --upgrade", RISK_SAFE, 0.9, ""),
    "pytest": ("pytest 命令不可用：安装到当前 Python 后，用 python -m pytest 运行测试。", "python -m pip install pytest", RISK_SAFE, 0.85, ""),
    "uvicorn": ("uvicorn 命令不可用：安装到当前 Python 后，用 python -m uvicorn 启动服务。", "python -m pip install uvicorn", RISK_SAFE, 0.85, ""),
    "jupyter": ("jupyter 命令不可用：安装到当前 Python 后，用 python -m jupyter 启动。", "python -m pip install jupyter", RISK_SAFE, 0.85, ""),
    "jupyter-lab": ("jupyter-lab 命令不可用：安装到当前 Python 后，用 python -m jupyter lab 启动。", "python -m pip install jupyterlab", RISK_SAFE, 0.85, ""),
    "flask": ("flask 命令不可用：安装到当前 Python 后，用 python -m flask 运行。", "python -m pip install flask", RISK_SAFE, 0.85, ""),
    "django-admin": ("django-admin 命令不可用：安装到当前 Python 后，用 python -m django 运行。", "python -m pip install django", RISK_SAFE, 0.85, ""),
    "django-admin.py": ("django-admin 命令不可用：安装到当前 Python 后，用 python -m django 运行。", "python -m pip install django", RISK_SAFE, 0.85, ""),
    "streamlit": ("streamlit 命令不可用：安装到当前 Python 后，用 python -m streamlit 启动。", "python -m pip install streamlit", RISK_SAFE, 0.85, ""),
    "uv": ("uv 命令不可用：先安装到当前 Python。", "python -m pip install uv", RISK_SAFE, 0.85, ""),
    "black": ("black 命令不可用：安装到当前 Python 后，用 python -m black 运行。", "python -m pip install black", RISK_SAFE, 0.85, ""),
    "ruff": ("ruff 命令不可用：安装到当前 Python 后，用 python -m ruff 运行。", "python -m pip install ruff", RISK_SAFE, 0.85, ""),
    "flake8": ("flake8 命令不可用：安装到当前 Python 后，用 python -m flake8 运行。", "python -m pip install flake8", RISK_SAFE, 0.85, ""),
    "mypy": ("mypy 命令不可用：安装到当前 Python 后，用 python -m mypy 运行。", "python -m pip install mypy", RISK_SAFE, 0.85, ""),
    "python": ("系统找不到 python 命令：Python 可能没加入 PATH。可以改用 py 启动器。", "py --version", RISK_SAFE, 0.8, "若 py 能显示版本，把命令里的 python 换成 py 即可。"),
    "python3": ("系统找不到 python3 命令：Windows 上通常用 python 或 py 启动器。", "py --version", RISK_SAFE, 0.75, "若 py 能显示版本，把命令里的 python3 换成 py 即可。"),
    "py": ("系统找不到 py 启动器：Python 可能未安装或安装时未勾选 py launcher。", None, RISK_SAFE, 0.75, "到 python.org 下载安装并勾选 Add python.exe to PATH 与 py launcher。"),
    "node": ("找不到 Node.js 命令：通过 winget 安装 LTS 版并重开终端。", "winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements", RISK_CONFIRM, 0.8, "若 winget 不可用，请到 nodejs.org 下载 LTS 安装包。"),
    "npm": ("找不到 Node.js 命令：通过 winget 安装 LTS 版并重开终端。", "winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements", RISK_CONFIRM, 0.8, "若 winget 不可用，请到 nodejs.org 下载 LTS 安装包。"),
    "npx": ("找不到 Node.js 命令：通过 winget 安装 LTS 版并重开终端。", "winget install --id OpenJS.NodeJS.LTS -e --accept-source-agreements --accept-package-agreements", RISK_CONFIRM, 0.8, "若 winget 不可用，请到 nodejs.org 下载 LTS 安装包。"),
    "git": ("找不到 git 命令：通过 winget 安装 Git 并重开终端。", "winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements", RISK_CONFIRM, 0.8, "安装后需重开终端才能刷新 PATH。"),
    "go": ("找不到 Go 命令：通过 winget 安装 Go 并重开终端。", "winget install --id GoLang.Go -e --accept-source-agreements --accept-package-agreements", RISK_CONFIRM, 0.8, "安装后需重开终端才能刷新 PATH。"),
    "docker": ("找不到 docker 命令：请安装并启动 Docker Desktop，重开终端后再试。", None, RISK_SAFE, 0.8, "也可确认 Docker Desktop 已把 docker.exe 加入 PATH。"),
    "conda": ("找不到 conda 命令：请使用 Anaconda Prompt，或把 Anaconda 的 Scripts 目录加入 PATH。", None, RISK_SAFE, 0.8, ""),
    "java": ("找不到 Java 命令：请安装 JDK（如 Temurin 17），并配置 JAVA_HOME 与 PATH。", None, RISK_SAFE, 0.8, ""),
    "javac": ("找不到 Java 编译器：请安装 JDK（不是只装 JRE），并配置 JAVA_HOME 与 PATH。", None, RISK_SAFE, 0.8, ""),
    "gcc": ("找不到 C/C++ 编译器：Windows 上可安装 MSYS2/MinGW-w64 或 Visual Studio Build Tools。", None, RISK_SAFE, 0.8, ""),
    "g++": ("找不到 C++ 编译器：Windows 上可安装 MSYS2/MinGW-w64 或 Visual Studio Build Tools。", None, RISK_SAFE, 0.8, ""),
    "clang": ("找不到 clang：请安装 LLVM 并把 bin 目录加入 PATH。", None, RISK_SAFE, 0.75, ""),
    "make": ("找不到 make：Windows 上可安装 MSYS2 的 make，或使用 cmake --build。", None, RISK_SAFE, 0.75, ""),
    "cmake": ("找不到 cmake：请安装 CMake 并勾选加入 PATH。", None, RISK_SAFE, 0.75, ""),
    "code": ("找不到 code 命令：在 VS Code 里执行 “Shell Command: Install 'code' command in PATH”，或重装时勾选加入 PATH。", None, RISK_SAFE, 0.75, ""),
    "ls": ("“ls” 是 Linux/macOS 的命令，Windows PowerShell/cmd 默认没有：请改用 dir，或使用 WSL / Git Bash。", None, RISK_SAFE, 0.8, ""),
    "cat": ("“cat” 是 Linux/macOS 的命令，Windows PowerShell 请改用 Get-Content，cmd 请改用 type。", None, RISK_SAFE, 0.8, ""),
    "rm": ("“rm” 是 Linux/macOS 的命令，Windows 请改用 Remove-Item（PowerShell）或 del（cmd）；不要直接复制 rm -rf。", None, RISK_SAFE, 0.8, ""),
    "cp": ("“cp” 是 Linux/macOS 的命令，Windows 请改用 Copy-Item（PowerShell）或 copy（cmd）。", None, RISK_SAFE, 0.8, ""),
    "mv": ("“mv” 是 Linux/macOS 的命令，Windows 请改用 Move-Item（PowerShell）或 move（cmd）。", None, RISK_SAFE, 0.8, ""),
    "grep": ("“grep” 是 Linux/macOS 的命令，Windows 请改用 Select-String（PowerShell）或 findstr（cmd）。", None, RISK_SAFE, 0.8, ""),
    "touch": ("“touch” 是 Linux/macOS 的命令，PowerShell 请改用 New-Item 文件名 -ItemType File。", None, RISK_SAFE, 0.75, ""),
    "chmod": ("“chmod” 是 Linux/macOS 的命令：Windows 请用 icacls 管理权限，或改用 WSL / Git Bash。", None, RISK_SAFE, 0.75, ""),
    "sudo": ("“sudo” 是 Linux/macOS 的命令：Windows 请以管理员身份打开 PowerShell，或使用 WSL。", None, RISK_SAFE, 0.75, ""),
}


def _build_cmd_not_found(m: re.Match[str], text: str) -> Built:
    cmd = (m.group("cmd") or "").strip().strip("'\"").lower()
    # 去掉可能的 .exe 后缀
    base = cmd[:-4] if cmd.endswith(".exe") else cmd
    entry = _CMD_NOT_FOUND_MAP.get(base)
    if entry is not None:
        summary, command, risk, confidence, note = entry
        return Built(command=command, summary=summary, risk=risk, confidence=confidence, note=note)
    return Built(
        summary=f"找不到命令 “{cmd}”：可能未安装，或安装目录没有加入 PATH。",
        confidence=0.72,
        note=f"安装后请重开终端；可用 where.exe {cmd} 检查命令路径。",
    )


# ---------------------------------------------------------------------------
# 规则定义
# ---------------------------------------------------------------------------

RULES: list[Rule] = [
    # ------------------------------------------------------------------ Python 模块 / pip
    Rule(
        id="pip_core_missing",
        title="pip 自身缺失",
        patterns=_p(r"No module named ['\"]?pip['\"]?"),
        summary="当前 Python 里没有安装 pip：用内置 ensurepip 引导安装。",
        command="python -m ensurepip --upgrade",
        priority=92,
        confidence=0.95,
    ),
    Rule(
        id="py_module_missing",
        title="缺少 Python 模块",
        patterns=_p(
            r"ModuleNotFoundError:\s*No module named ['\"](?P<module>[^'\"\n]+)['\"]",
            r"ModuleNotFoundError:\s*No module named (?P<module>[A-Za-z_][\w.]*)",
            r"ImportError:\s*No module named ['\"](?P<module>[^'\"\n]+)['\"]",
            r"ImportError:\s*No module named (?P<module>[A-Za-z_][\w.]*)",
        ),
        summary="缺少 Python 模块。",
        builder=_build_py_module_missing,
        priority=80,
        confidence=0.9,
    ),
    Rule(
        id="py_import_name",
        title="导入名称失败",
        patterns=_p(r"ImportError:\s*cannot import name ['\"](?P<name>[^'\"]+)['\"] from ['\"](?P<mod>[^'\"]+)['\"]"),
        summary="无法导入指定名称：常见于循环导入或包版本不匹配。",
        builder=_build_import_name,
        priority=70,
        confidence=0.8,
    ),
    Rule(
        id="py_dll_load",
        title="DLL 加载失败",
        patterns=_p(r"ImportError:\s*DLL load failed while importing (?P<module>[\w.]+)"),
        summary="DLL 加载失败：包损坏或与当前 Python 版本不匹配。",
        builder=_build_dll_load,
        priority=70,
        confidence=0.8,
    ),
    Rule(
        id="py_numpy2_conflict",
        title="NumPy 2.x 兼容性问题",
        patterns=_p(
            r"A module that was compiled using NumPy 1\.x cannot be run in NumPy 2\.",
            r"numpy\.core\.multiarray failed to import",
            r"_ARRAY_API not found",
        ),
        summary="依赖包是用 NumPy 1.x 编译的，和已安装的 NumPy 2.x 不兼容。",
        command='python -m pip install "numpy<2"',
        risk=RISK_CONFIRM,
        priority=85,
        confidence=0.88,
    ),
    Rule(
        id="pip_ssl_error",
        title="pip 的 SSL 证书校验失败",
        patterns=_p(
            r"CERTIFICATE_VERIFY_FAILED",
            r"\[SSL: CERTIFICATE_VERIFY_FAILED\]",
        ),
        summary="pip 下载时 SSL 证书校验失败：常见于代理/抓包工具或系统时间异常；可切换国内镜像源。",
        builder=_build_pip_ssl,
        risk=RISK_CONFIRM,
        priority=62,
        confidence=0.75,
    ),
    Rule(
        id="pip_network_error",
        title="pip 网络连接失败",
        patterns=_p(
            r"(?:ReadTimeoutError|ConnectTimeoutError|ProxyError|Failed to establish a new connection)",
        ),
        summary="pip 无法连接到包源：检查网络/代理，或切换国内镜像源后重试。",
        builder=_build_pip_network,
        risk=RISK_CONFIRM,
        priority=60,
        confidence=0.72,
    ),
    Rule(
        id="pip_no_matching_version",
        title="找不到匹配的包版本",
        patterns=_p(
            r"Could not find a version that satisfies the requirement (?P<name>[^\s]+)",
            r"No matching distribution found for (?P<name>[^\s]+)",
        ),
        summary="找不到满足条件的包：检查包名与版本约束。",
        builder=_build_pip_no_version,
        priority=66,
        confidence=0.75,
    ),
    Rule(
        id="pip_externally_managed",
        title="系统 Python 禁止直接安装",
        patterns=_p(r"externally-managed-environment"),
        summary="系统 Python 受 PEP 668 保护，不能直接装包：先创建虚拟环境，再在虚拟环境里安装。",
        command="python -m venv .venv",
        priority=65,
        confidence=0.85,
    ),
    Rule(
        id="pip_vc_compiler_missing",
        title="缺少 C++ 编译环境",
        patterns=_p(
            r"Microsoft Visual C\+\+ 14\.0 or greater is required",
            r"error: Microsoft Visual C\+\+",
            r"Failed building wheel for (?P<pkg>[A-Za-z0-9_.\-]+)",
            r"building wheel for (?P<pkg>[A-Za-z0-9_.\-]+) \(pyproject\.toml\) did not run successfully",
        ),
        summary="安装的包需要编译 C/C++ 扩展，但本机缺少编译器：安装 Visual Studio Build Tools（勾选使用 C++ 的桌面开发），或优先安装预编译 wheel。",
        priority=60,
        confidence=0.75,
    ),
    # ------------------------------------------------------------------ Python 常见异常（解释型）
    Rule(
        id="py_file_not_found",
        title="找不到文件或目录",
        patterns=_p(
            r"FileNotFoundError:\s*\[Errno 2\][^\n]*",
            r"FileNotFoundError:\s*\[WinError [23]\][^\n]*",
        ),
        summary="找不到目标文件/目录：检查路径拼写、当前工作目录是否正确（相对路径是相对当前目录的），必要时先创建该文件。",
        priority=55,
        confidence=0.85,
    ),
    Rule(
        id="py_permission_error",
        title="权限不足或文件被占用",
        patterns=_p(
            r"PermissionError:\s*\[Errno 13\]",
            r"PermissionError:\s*\[WinError (?:5|32)\]",
            r"PermissionError:\s*\[Errno 1\]",
        ),
        summary="权限不足或文件被占用：关闭正在占用该文件的程序（Excel、VS Code、终端），或换一个可写目录 / 以管理员身份运行。",
        priority=55,
        confidence=0.85,
    ),
    Rule(
        id="py_directory_confusion",
        title="路径是目录 / 不是目录",
        patterns=_p(r"IsADirectoryError", r"NotADirectoryError", r"\[Errno 21\]"),
        summary="把目录当成了文件（或反过来）：检查路径最后是否少了文件名，或误把文件当目录打开。",
        priority=50,
        confidence=0.8,
    ),
    Rule(
        id="py_syntax_error",
        title="语法错误",
        patterns=_p(r"SyntaxError:"),
        summary="代码语法错误：看 traceback 里行号与 ^ 指向的位置——常见是漏写冒号/括号/引号、用了中文标点、字符串没闭合。修好后重新运行。",
        priority=50,
        confidence=0.85,
    ),
    Rule(
        id="py_indentation_error",
        title="缩进错误",
        patterns=_p(r"IndentationError:", r"TabError:"),
        summary="缩进不对：统一使用 4 个空格，不要混用 Tab 和空格；检查报错行前后的缩进层级是否一致。",
        priority=52,
        confidence=0.85,
    ),
    Rule(
        id="py_name_error",
        title="变量或函数未定义",
        patterns=_p(
            r"NameError:\s*name ['\"](?P<name>[^'\"]+)['\"] is not defined",
            r"UnboundLocalError:",
        ),
        summary="名字未定义：检查拼写、大小写和作用域（函数内修改外部变量需要 global/nonlocal），或忘了 import。",
        priority=50,
        confidence=0.82,
    ),
    Rule(
        id="py_attribute_none",
        title="对 None 使用了属性或方法",
        patterns=_p(r"AttributeError:\s*['\"]?NoneType['\"]? object has no attribute ['\"]?(?P<attr>[^'\"\s]+)['\"]?"),
        summary="对 None 调用属性：上一步的函数/查询返回了 None（常见于没找到记录、忘了 return、初始化失败）。先判空，或检查返回值。",
        priority=56,
        confidence=0.85,
    ),
    Rule(
        id="py_attribute_error",
        title="对象没有该属性",
        patterns=_p(r"AttributeError:\s*['\"](?P<type>[^'\"]+)['\"] object has no attribute ['\"](?P<attr>[^'\"]+)['\"]"),
        summary="对象没有这个属性/方法：检查拼写和对象是否已正确初始化，或库版本与代码不匹配。",
        priority=48,
        confidence=0.8,
    ),
    Rule(
        id="py_type_none",
        title="None 类型不可调用/不可下标",
        patterns=_p(
            r"TypeError:\s*['\"]?NoneType['\"]? object is not (?:callable|subscriptable|iterable|a container)",
        ),
        summary="把 None 当成了函数或列表/字典在用：检查函数是否忘了 return、变量是否初始化失败、回调参数是否为 None。",
        priority=54,
        confidence=0.82,
    ),
    Rule(
        id="py_type_error",
        title="类型不匹配",
        patterns=_p(r"TypeError:.+"),
        summary="类型或参数不匹配：对照报错行检查函数需要几个参数、类型是否一致（int/str、None、列表等）。",
        priority=40,
        confidence=0.7,
    ),
    Rule(
        id="py_key_error",
        title="字典里没有这个键",
        patterns=_p(r"KeyError:\s*(?P<key>[^\n]+)"),
        summary="字典中不存在该键：检查键名拼写与数据是否完整；不确定是否存在时用 dict.get(key, 默认值)。",
        priority=50,
        confidence=0.8,
    ),
    Rule(
        id="py_index_error",
        title="下标越界",
        patterns=_p(r"IndexError:\s*(?:list|string|tuple|byte) index out of range", r"IndexError:\s*index .* out of range"),
        summary="下标越界：列表/字符串可能为空，或索引超过了长度；先判断长度，或用 for 遍历。",
        priority=50,
        confidence=0.82,
    ),
    Rule(
        id="py_zero_division",
        title="除数为 0",
        patterns=_p(r"ZeroDivisionError"),
        summary="除数为 0：在除法/取模前判断分母是否为 0（尤其是用户输入、长度、统计结果）。",
        priority=48,
        confidence=0.85,
    ),
    Rule(
        id="py_unpack_error",
        title="解包数量不匹配",
        patterns=_p(r"ValueError:\s*(?:not enough|too many) values to unpack"),
        summary="解包数量不对：左边变量个数和返回值/可迭代对象的元素个数不一致，检查函数返回什么。",
        priority=52,
        confidence=0.85,
    ),
    Rule(
        id="py_value_convert",
        title="字符串无法转成数字",
        patterns=_p(r"ValueError:\s*could not convert string to (?:float|int)"),
        summary="字符串转数字失败：数据里可能混入了空字符串或带单位的脏数据，转换前先判空和清洗。",
        priority=52,
        confidence=0.85,
    ),
    Rule(
        id="py_value_error",
        title="值不合法",
        patterns=_p(r"ValueError:.+"),
        summary="传入了不合法的值：查看报错行的具体提示（常见于 math 定义域、转换失败、集合里没有该元素）。",
        priority=38,
        confidence=0.68,
    ),
    Rule(
        id="py_recursion_error",
        title="递归过深",
        patterns=_p(r"RecursionError:\s*maximum recursion depth exceeded"),
        summary="递归没有终止条件或层数太深：检查递归出口和每层是否向出口收敛，必要时改成循环。",
        priority=50,
        confidence=0.85,
    ),
    Rule(
        id="py_unicode_decode_error",
        title="文本解码失败",
        patterns=_p(r"UnicodeDecodeError:\s*['\"](?P<enc>[^'\"]+)['\"] codec can't decode byte"),
        summary="读取文件/网络数据时用了错误编码：打开文件时显式指定 encoding='utf-8'（Windows 默认常是 gbk），或加 errors='ignore'。",
        priority=52,
        confidence=0.85,
    ),
    Rule(
        id="py_unicode_encode_error",
        title="文本编码失败",
        patterns=_p(r"UnicodeEncodeError:\s*['\"](?P<enc>[^'\"]+)['\"] codec can't encode"),
        summary="字符无法用当前编码输出（常见于 Windows 控制台用 gbk 输出中文/特殊符号）：先设置 PYTHONUTF8=1 再运行，或写入文件时用 encoding='utf-8'。",
        priority=52,
        confidence=0.85,
    ),
    Rule(
        id="py_json_decode",
        title="JSON 格式错误",
        patterns=_p(r"(?:json\.decoder\.)?JSONDecodeError:"),
        summary="JSON 文本不合法：检查是否为空文件、混入注释/尾逗号/单引号，或用了中文引号；用编辑器 JSON 校验定位具体位置。",
        priority=50,
        confidence=0.82,
    ),
    Rule(
        id="py_cuda_oom",
        title="显存不足",
        patterns=_p(r"CUDA out of memory", r"torch\.cuda\.OutOfMemoryError", r"OutOfMemoryError"),
        summary="显存不足：减小 batch size / 输入尺寸，或释放不用的模型/张量（del + torch.cuda.empty_cache()）。",
        priority=56,
        confidence=0.82,
    ),
    Rule(
        id="py_torch_cuda_missing",
        title="PyTorch 没有可用的 CUDA",
        patterns=_p(
            r"Torch not compiled with CUDA enabled",
            r"Found no NVIDIA driver",
            r"CUDA driver version is insufficient",
        ),
        summary="当前环境用不了 GPU：可能装的是 CPU 版 PyTorch 或显卡驱动不匹配。到 pytorch.org 按 CUDA 版本选择安装命令，或先把 device 改成 'cpu'。",
        priority=55,
        confidence=0.82,
    ),
    Rule(
        id="py_memory_error",
        title="内存不足",
        patterns=_p(r"MemoryError", r"JavaScript heap out of memory", r"std::bad_alloc"),
        summary="内存不足：减小数据量/批大小并释放无用对象；Node 可设置环境变量 NODE_OPTIONS=--max-old-space-size=4096 后重试。",
        priority=46,
        confidence=0.75,
    ),
    Rule(
        id="py_ssl_error",
        title="SSL 证书校验失败",
        patterns=_p(r"CERTIFICATE_VERIFY_FAILED", r"SSLCertVerificationError", r"ssl\.SSLError"),
        summary="SSL 证书校验失败：常见于代理/抓包工具、系统时间不对或公司网络证书；检查系统时间和代理设置。",
        priority=44,
        confidence=0.75,
    ),
    Rule(
        id="py_timeout",
        title="操作超时",
        patterns=_p(r"TimeoutError:", r"\bReadTimeout\b", r"\bConnectTimeout\b", r"timed out", r"Timeout \d+ms exceeded"),
        summary="操作超时：检查网络或目标服务是否可用、是否响应太慢；适当增大 timeout，或稍后重试。",
        priority=42,
        confidence=0.72,
    ),
    Rule(
        id="py_connection_refused",
        title="连接被拒绝",
        patterns=_p(
            r"ConnectionRefusedError",
            r"ECONNREFUSED",
            r"Connection refused",
            r"Failed to connect to (?:localhost|127\.0\.0\.1)",
            r"couldn't connect to server",
        ),
        summary="连接被拒绝：目标服务没有启动或端口写错。",
        builder=_build_conn_refused,
        priority=58,
        confidence=0.8,
    ),
    Rule(
        id="py_connection_reset",
        title="连接被对方断开",
        patterns=_p(r"BrokenPipeError", r"ConnectionResetError", r"RemoteDisconnected", r"Connection aborted"),
        summary="连接被对方关闭：服务端提前断开、超时或网络不稳；查看服务端日志，或加重试。",
        priority=40,
        confidence=0.7,
    ),
    Rule(
        id="py_assert_error",
        title="断言失败",
        patterns=_p(r"AssertionError"),
        summary="assert 断言为 False：查看报错行附近的 assert 与相关变量的实际值（先 print 或调试），确认是数据问题还是逻辑问题。",
        priority=40,
        confidence=0.8,
    ),
    Rule(
        id="py_not_implemented",
        title="功能尚未实现",
        patterns=_p(r"NotImplementedError"),
        summary="调用了尚未实现的方法：检查子类是否重写了抽象方法，或当前库版本尚未支持该功能。",
        priority=40,
        confidence=0.75,
    ),
    # ------------------------------------------------------------------ 端口 / 网络 / Docker
    Rule(
        id="port_in_use",
        title="端口已被占用",
        patterns=_p(
            r"Address already in use",
            r"EADDRINUSE",
            r"Port \d+ is already in use",
            r"\[WinError 10048\]",
            r"\[Errno (?:98|48|10048)\]",
            r"error while attempting to bind on address",
        ),
        summary="端口已被占用。",
        builder=_build_port_in_use,
        priority=78,
        confidence=0.88,
    ),
    Rule(
        id="docker_port_conflict",
        title="Docker 端口映射冲突",
        patterns=_p(r"Ports are not available", r"port is already allocated", r"Bind for .+ failed: port is already allocated"),
        summary="Docker 端口映射冲突：用 docker ps 查看正在运行的容器，停掉旧容器或改用其它映射端口。",
        command="docker ps",
        priority=74,
        confidence=0.78,
    ),
    Rule(
        id="docker_daemon_down",
        title="Docker 守护进程未启动",
        patterns=_p(
            r"Cannot connect to the Docker daemon",
            r"error during connect",
            r"Is the docker daemon running",
        ),
        summary="Docker 守护进程没有运行：启动 Docker Desktop（已安装的话执行下面的命令），等它就绪后重试。",
        builder=_build_docker_daemon,
        command='Start-Process "C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe"',
        risk=RISK_CONFIRM,
        priority=70,
        confidence=0.78,
    ),
    # ------------------------------------------------------------------ 命令找不到 / PowerShell 策略
    Rule(
        id="ps_execution_policy",
        title="PowerShell 禁止运行脚本",
        patterns=_p(
            r"因为在此系统上禁止运行脚本",
            r"running scripts is disabled on this system",
            r"PSSecurityException",
            r"cannot be loaded because running scripts is disabled",
        ),
        summary="PowerShell 禁止执行本地脚本（常见于激活 venv 的 Activate.ps1）：为当前用户放开 RemoteSigned 策略即可。",
        command='powershell -NoProfile -Command "Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force"',
        risk=RISK_CONFIRM,
        priority=86,
        confidence=0.92,
    ),
    Rule(
        id="cmd_not_found",
        title="找不到命令",
        patterns=_p(
            r"'(?P<cmd>[A-Za-z0-9_.\-]+)' 不是内部或外部命令",
            r"(?P<cmd>[A-Za-z0-9_.\-]+)\s*:\s*无法将\s*[“\"']?(?P=cmd)[”\"']?\s*项识别为",
            r"['\"](?P<cmd>[A-Za-z0-9_.\-]+)['\"] is not recognized as an internal or external command",
            r"The term ['\"](?P<cmd>[A-Za-z0-9_.\-]+)['\"] is not recognized as the name of a cmdlet",
            r"(?m)^(?P<cmd>[A-Za-z0-9_.\-]+): command not found",
            r"Command ['\"](?P<cmd>[A-Za-z0-9_.\-]+)['\"] not found",
            r"bash:\s*(?P<cmd>[A-Za-z0-9_.\-]+): command not found",
        ),
        summary="找不到该命令：检查是否已安装、是否加入 PATH。",
        builder=_build_cmd_not_found,
        priority=84,
        confidence=0.85,
    ),
    Rule(
        id="win_path_not_found",
        title="路径不存在",
        patterns=_p(r"系统找不到指定的路径", r"The system cannot find the path specified"),
        summary="路径不存在：cd 到正确的目录（注意盘符、空格和大小写），或先创建该目录。",
        priority=58,
        confidence=0.8,
    ),
    Rule(
        id="win_access_denied",
        title="拒绝访问",
        patterns=_p(r"拒绝访问。", r"Access is denied", r"Access denied"),
        summary="权限不足：尝试以管理员身份运行终端，或检查文件是否被占用/设为只读、是否位于受保护目录。",
        priority=46,
        confidence=0.75,
    ),
    # ------------------------------------------------------------------ Git
    Rule(
        id="git_not_repo",
        title="当前目录不是 Git 仓库",
        patterns=_p(r"fatal: not a git repository"),
        summary="当前目录不是 Git 仓库：如果这是新项目，初始化它；如果仓库在子目录，请先 cd 到正确目录再执行。",
        command="git init",
        risk=RISK_CONFIRM,
        priority=66,
        confidence=0.9,
    ),
    Rule(
        id="git_push_rejected",
        title="推送被远端拒绝（非快进）",
        patterns=_p(r"Updates were rejected because", r"failed to push some refs", r"non-fast-forward", r"\[rejected\]"),
        summary="远端有本地没有的新提交：先 git pull --rebase 拉取并重放本地提交（遇到冲突需手动解决），再重新 push。",
        command="git pull --rebase",
        risk=RISK_CONFIRM,
        priority=62,
        confidence=0.85,
    ),
    Rule(
        id="git_unrelated_histories",
        title="合并了不相关的历史",
        patterns=_p(r"refusing to merge unrelated histories"),
        summary="本地和远端的提交历史没有共同祖先：确认这是同一个项目后，允许合并不相关历史再拉取。",
        command="git pull --allow-unrelated-histories",
        risk=RISK_CONFIRM,
        priority=64,
        confidence=0.88,
    ),
    Rule(
        id="git_divergent_branches",
        title="分支已分叉",
        patterns=_p(r"You have divergent branches", r"Need to specify how to reconcile divergent branches"),
        summary="本地与远端分支各自有新提交：选择一种整合方式（这里用拉取并 rebase），然后重新 push。",
        command="git pull --rebase",
        risk=RISK_CONFIRM,
        priority=63,
        confidence=0.82,
    ),
    Rule(
        id="git_publickey_denied",
        title="Git SSH 公钥认证失败",
        patterns=_p(r"Permission denied \(publickey\)", r"Could not read from remote repository"),
        summary="SSH 公钥认证失败：确认已把本机公钥添加到 GitHub/GitLab，或改用 HTTPS 地址 / 配置 SSH key。下面的命令用于测试 SSH 连通性。",
        command="ssh -T git@github.com",
        priority=60,
        confidence=0.78,
    ),
    Rule(
        id="git_auth_failed",
        title="Git 认证失败",
        patterns=_p(
            r"fatal: Authentication failed",
            r"Support for password authentication was removed",
            r"remote: Invalid username or password",
        ),
        summary="Git 认证失败：HTTPS 方式请使用 Personal Access Token 或 Git Credential Manager（不要用登录密码）；SSH 方式请检查公钥是否已添加。",
        priority=60,
        confidence=0.8,
    ),
    # ------------------------------------------------------------------ npm / Node
    Rule(
        id="npm_module_missing",
        title="缺少 npm 依赖",
        patterns=_p(
            r"Cannot find module ['\"](?P<module>[^'\"]+)['\"]",
            r"ERR_MODULE_NOT_FOUND",
            r"npm ERR! code MODULE_NOT_FOUND",
        ),
        summary="缺少 npm 依赖。",
        builder=_build_npm_module_missing,
        priority=68,
        confidence=0.82,
    ),
    Rule(
        id="npm_eresolve",
        title="npm 依赖版本冲突",
        patterns=_p(r"npm ERR! code ERESOLVE", r"unable to resolve dependency tree", r"ERESOLVE could not resolve"),
        summary="依赖版本冲突：临时用 --legacy-peer-deps 忽略 peerDependencies 冲突安装（多数旧项目可行）；长期应升级冲突的包或 Node 版本。",
        command="npm install --legacy-peer-deps",
        risk=RISK_CONFIRM,
        priority=66,
        confidence=0.82,
    ),
    Rule(
        id="npm_permission",
        title="npm 权限不足",
        patterns=_p(r"npm ERR! code EACCES", r"npm ERR! code EPERM"),
        summary="npm 权限不足：不要用管理员硬跑；检查是否向受保护目录安装，或把 npm 全局目录改到用户目录（npm config set prefix）。",
        priority=62,
        confidence=0.78,
    ),
    Rule(
        id="npm_no_package_json",
        title="找不到 package.json",
        patterns=_p(
            r"npm ERR! code ENOENT",
            r"Could not read package\.json",
            r"ENOENT: no such file or directory, open ['\"][^'\"]*package\.json",
        ),
        summary="当前目录没有 package.json：先 cd 到前端项目根目录；如果这是新项目，用 npm init -y 生成默认配置。",
        builder=_build_npm_missing_package_json,
        command="npm init -y",
        risk=RISK_CONFIRM,
        priority=64,
        confidence=0.72,
    ),
    Rule(
        id="npm_ejsonparse",
        title="package.json 格式错误",
        patterns=_p(r"npm ERR! code EJSONPARSE", r"Invalid package\.json", r"Unexpected token .+ in JSON at position"),
        summary="package.json 不是合法 JSON：检查是否多了逗号/少了引号（JSON 不允许注释和尾逗号）。",
        priority=62,
        confidence=0.8,
    ),
    Rule(
        id="node_enoent",
        title="找不到文件或目录",
        patterns=_p(r"Error: ENOENT: no such file or directory", r"ENOENT: no such file or directory, (?:stat|open|scandir)"),
        summary="Node 找不到文件/目录：检查路径拼写和当前工作目录（相对路径相对的是启动 node 的目录）。",
        priority=50,
        confidence=0.75,
    ),
    Rule(
        id="node_eacces",
        title="权限不足",
        patterns=_p(r"EACCES: permission denied", r"EPERM: operation not permitted"),
        summary="权限不足：不要把输出写到系统目录（如 Program Files），检查文件权限或换到用户目录。",
        priority=48,
        confidence=0.75,
    ),
    Rule(
        id="node_enospc",
        title="磁盘空间不足",
        patterns=_p(r"ENOSPC: no space left on device", r"No space left on device", r"磁盘空间不足", r"There is not enough space on the disk"),
        summary="磁盘空间不足：清理磁盘（Windows 可运行 cleanmgr，或删除 node_modules / 旧缓存）后重试。",
        priority=54,
        confidence=0.82,
    ),
    # ------------------------------------------------------------------ 其它语言 / 构建
    Rule(
        id="go_missing_package",
        title="Go 缺少依赖",
        patterns=_p(r"no required module provides package", r"cannot find package", r"missing go\.sum entry"),
        summary="Go 找不到依赖包：在模块根目录运行 go mod tidy，自动补全 go.mod/go.sum 并下载依赖。",
        command="go mod tidy",
        priority=62,
        confidence=0.86,
    ),
    Rule(
        id="cpp_missing_header",
        title="缺少头文件",
        patterns=_p(r"fatal error:\s*(?P<header>[^:\n]+):\s*No such file or directory"),
        summary="编译时找不到头文件：确认已安装对应开发库，或在编译命令里用 -I 添加头文件所在目录。",
        priority=48,
        confidence=0.8,
    ),
    Rule(
        id="java_class_not_found",
        title="Java 找不到类",
        patterns=_p(r"ClassNotFoundException", r"NoClassDefFoundError", r"Could not find or load main class"),
        summary="Java 找不到类：检查类名大小写、包路径与 classpath；运行时应指向 class 文件所在根目录或 jar 包。",
        priority=48,
        confidence=0.78,
    ),
    Rule(
        id="segfault",
        title="程序崩溃（非法内存访问）",
        patterns=_p(r"Segmentation fault", r"core dumped", r"Access violation (?:reading|writing)"),
        summary="程序崩溃：检查空指针、数组越界、野指针或栈溢出（大数组别放栈上）；用调试器定位崩溃行。",
        priority=44,
        confidence=0.75,
    ),
    Rule(
        id="py_script_not_found",
        title="找不到要运行的 Python 文件",
        patterns=_p(
            r"can't open file ['\"].+?['\"]: \[Errno 2\] No such file or directory",
            r"can't open file .+?: \[Errno 2\] No such file or directory",
        ),
        summary="当前目录下没有这个 Python 文件：先确认文件名和所在目录，或进入项目目录后再运行。",
        priority=72,
        confidence=0.86,
    ),
    Rule(
        id="pip_broken_launcher",
        title="pip 启动器损坏",
        patterns=_p(r"Fatal error in launcher: Unable to create process"),
        summary="pip.exe 启动器失效：改用当前 Python 模块方式调用 pip。",
        command="python -m pip --version",
        priority=83,
        confidence=0.9,
    ),
    Rule(
        id="py_store_stub",
        title="python 指向了微软商店占位程序",
        patterns=_p(
            r"Python was not found; run without arguments to install from the Microsoft Store",
            r"Python was not found but can be installed from the Microsoft Store",
        ),
        summary="当前 python 命令是商店占位程序：改用 py 启动器，或安装官方 Python 并勾选加入 PATH。",
        command="py --version",
        priority=85,
        confidence=0.9,
    ),
    Rule(
        id="ps_legacy_ampersand",
        title="当前 PowerShell 不支持 &&",
        patterns=_p(r"The token '&&' is not a valid statement separator"),
        summary="Windows PowerShell 5.1 不支持 &&：改用分号依次执行，或升级到 PowerShell 7。",
        priority=70,
        confidence=0.88,
    ),
    Rule(
        id="npm_missing_script",
        title="npm 找不到脚本",
        patterns=_p(r"npm ERR! Missing script: \"?(?P<script>[A-Za-z0-9:_-]+)\"?", r"Missing script: \"(?P<script>[A-Za-z0-9:_-]+)\""),
        summary="package.json 里没有这个 npm script：先查看已有脚本，再改命令或补上 scripts 字段。",
        command="npm run",
        priority=67,
        confidence=0.84,
    ),
]


def _compile_order() -> list[Rule]:
    # 预排序：优先级高的先评估；同优先级里由实际匹配位置决定
    return sorted(RULES, key=lambda r: (r.priority, r.confidence), reverse=True)


_SORTED_RULES: list[Rule] = _compile_order()


# ---------------------------------------------------------------------------
# 诊断入口
# ---------------------------------------------------------------------------


def _safe_format(template: str, match: re.Match[str]) -> str | None:
    if "{" not in template:
        return template
    groups = {k: (v or "") for k, v in match.groupdict().items()}
    try:
        return template.format(**groups)
    except (KeyError, IndexError, ValueError):
        return None


def _build_from_rule(rule: Rule, match: re.Match[str], text: str) -> Diagnosis | None:
    if rule.builder is not None:
        built = rule.builder(match, text)
        if built is None:
            return None
        command = built.command
        summary = built.summary or rule.summary
        title = built.title or rule.title
        risk = built.risk or rule.risk
        confidence = built.confidence if built.confidence is not None else rule.confidence
        note = built.note or ""
    else:
        command = _safe_format(rule.command, match) if rule.command else None
        if rule.command and command is None:
            return None
        summary = _safe_format(rule.summary, match)
        if summary is None:
            summary = rule.summary
        title = rule.title
        risk = rule.risk
        confidence = rule.confidence
        note = ""

    matched_text = re.sub(r"\s+", " ", match.group(0)).strip()
    if len(matched_text) > 160:
        matched_text = matched_text[:157] + "..."

    return Diagnosis(
        matched=True,
        source="rule",
        rule_id=rule.id,
        title=title,
        summary=summary,
        command=command or None,
        risk=risk,
        confidence=confidence,
        error_line=last_meaningful_line(text),
        matched_text=matched_text,
        note=note,
    )


def diagnose(text: str, max_lines: int = 20, rules: list[Rule] | None = None) -> Diagnosis:
    """对终端文本做本地规则诊断，返回最可能的根因和修复命令。"""
    t0 = time.perf_counter()
    cleaned = normalize_text(text, max_lines=max_lines)
    error_line = last_meaningful_line(cleaned)

    if not cleaned.strip():
        return Diagnosis(
            matched=False,
            source="none",
            summary="没有可分析的文本。",
            error_line="",
            latency_ms=(time.perf_counter() - t0) * 1000,
        )

    candidates: list[tuple[int, int, float, Rule, re.Match[str]]] = []
    for rule in rules if rules is not None else _SORTED_RULES:
        match = rule.match_last(cleaned)
        if match is not None:
            candidates.append((rule.priority, match.end(), rule.confidence, rule, match))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

    for _, _, _, rule, match in candidates:
        diagnosis = _build_from_rule(rule, match, cleaned)
        if diagnosis is not None:
            diagnosis.latency_ms = (time.perf_counter() - t0) * 1000
            return diagnosis

    return Diagnosis(
        matched=False,
        source="none",
        summary="本地规则库未命中。",
        error_line=error_line,
        latency_ms=(time.perf_counter() - t0) * 1000,
    )
