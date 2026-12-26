"""从终端提示符识别 shell、目录和虚拟环境，并改写修复命令。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .models import RISK_CONFIRM, Diagnosis
from .rules import is_prompt_line
from .stale import snapshot_lines

_VENV_PREFIX_RE = re.compile(r"^\((?P<venv>[^)\r\n]{1,64})\)\s+")
_PS_CWD_RE = re.compile(r"^PS\s+(?P<cwd>[A-Za-z]:\\[^>]*)>", re.IGNORECASE)
_CMD_CWD_RE = re.compile(r"^(?P<cwd>[A-Za-z]:\\[^>]*)>")
_BASH_CWD_RE = re.compile(r"^[\w.@-]+@[\w.-]+:(?P<cwd>[^$#]*)[$#]\s*$")
_PROMPT_WITH_CMD_RE = re.compile(
    r"^\s*(?:\([^)\r\n]{0,64}\)\s*)?(?:PS\s+)?(?:[A-Za-z]:\\[^>\r\n]*|.+?@.+?:[^$#\r\n]*)(?:>|[$#])\s+(?P<cmd>\S.*)$"
)
_RERUN_SAFE_RE = re.compile(
    r"^(?:python|py|pytest|pip|npm|npx|node|pnpm|yarn|go|cargo|dotnet|java|javac|git|uv)\b",
    re.IGNORECASE,
)


@dataclass
class ShellContext:
    shell: str = "unknown"  # powershell / cmd / bash / unknown
    cwd: str = ""
    venv: str = ""
    prompt: str = ""


def parse_shell_context(text: str) -> ShellContext:
    """读取文本里最后一条提示符。"""
    ctx = ShellContext()
    for line in reversed(snapshot_lines(text)):
        raw = line.strip()
        if not raw:
            continue
        candidate = raw
        cmd_match = _PROMPT_WITH_CMD_RE.match(raw)
        if cmd_match and not is_prompt_line(raw):
            # 提示符和命令在同一行时，只取提示符部分
            candidate = raw[: cmd_match.start("cmd")].rstrip()
        if not is_prompt_line(candidate) and not candidate.endswith((">", "$", "#")):
            continue
        ctx.prompt = candidate
        venv = _VENV_PREFIX_RE.match(candidate)
        body = candidate[venv.end() :] if venv else candidate
        if venv:
            ctx.venv = venv.group("venv").strip()
        ps = _PS_CWD_RE.match(body)
        if ps or body.upper().startswith("PS"):
            ctx.shell = "powershell"
            ctx.cwd = (ps.group("cwd").strip() if ps else "")
            return ctx
        cmd = _CMD_CWD_RE.match(body)
        if cmd:
            ctx.shell = "cmd"
            ctx.cwd = cmd.group("cwd").strip()
            return ctx
        bash = _BASH_CWD_RE.match(body)
        if bash:
            ctx.shell = "bash"
            ctx.cwd = bash.group("cwd").strip()
            return ctx
    return ctx


def find_venv_python(cwd: str) -> str:
    """在提示符目录下查找常见虚拟环境里的 python.exe。"""
    if not cwd:
        return ""
    root = Path(cwd)
    if not root.is_dir():
        return ""
    for name in (".venv", "venv", "env"):
        candidate = root / name / "Scripts" / "python.exe"
        if candidate.is_file():
            return str(candidate)
    return ""


def _quote_python(path: str, shell: str) -> str:
    quoted = f'"{path}"'
    if shell == "powershell":
        return f"& {quoted}"
    return quoted


def adapt_diagnosis(diag: Diagnosis, text: str) -> Diagnosis:
    """按当前提示符改写 Python 命令。虚拟环境存在但未激活时，改用其中的解释器。"""
    if not diag.matched or not diag.command:
        return diag
    ctx = parse_shell_context(text)
    command = diag.command
    if not command.startswith("python "):
        return diag
    if ctx.venv:
        return diag
    venv_py = find_venv_python(ctx.cwd)
    if not venv_py:
        return diag
    rewritten = _quote_python(venv_py, ctx.shell) + command[len("python") :]
    diag.command = rewritten
    extra = f"提示符里没有虚拟环境，但目录中找到了 {venv_py}，命令已改用这个解释器。"
    diag.note = f"{diag.note} {extra}".strip() if diag.note else extra
    return diag


def extract_failed_command(text: str) -> str:
    """从报错前的提示符行里取出用户刚才执行的命令。"""
    lines = snapshot_lines(text)
    for line in reversed(lines):
        match = _PROMPT_WITH_CMD_RE.match(line.strip())
        if not match:
            continue
        cmd = match.group("cmd").strip()
        if cmd and not cmd.startswith("__FIXBUBBLE_RC__"):
            return cmd
    return ""


def rerun_diagnosis(failed_command: str, fix_command: str) -> Diagnosis | None:
    """修复成功后，给出重新运行原命令的建议。原命令必须看起来像常见开发命令。"""
    cmd = (failed_command or "").strip()
    if not cmd or cmd == (fix_command or "").strip():
        return None
    if not _RERUN_SAFE_RE.match(cmd):
        return None
    if any(ch in cmd for ch in "\r\n|&;"):
        return None
    return Diagnosis(
        matched=True,
        source="rule",
        rule_id="rerun_original",
        title="可以重新运行原命令",
        summary=f"修复命令已成功结束。原来失败的命令是：{cmd}。确认后可以再跑一次，看原报错是否消失。",
        command=cmd,
        risk=RISK_CONFIRM,
        confidence=0.7,
        note="这是你刚才执行过的命令，重新运行前请确认。",
    )
