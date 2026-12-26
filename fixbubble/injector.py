"""命令安全校验与终端注入。

安全模型：
1. 只接受单行、长度受限、不含控制字符的命令；
2. 对命令内容做独立的风险扫描（blocked / confirm / safe），只能把风险等级"升级"；
3. 只允许把命令自动输入到受支持的终端窗口（Windows Terminal / cmd 控制台），
   或焦点已在集成终端里的 IDE；
4. 用 KEYEVENTF_UNICODE 逐字符输入，再单独发送 Enter，不覆盖用户剪贴板；
5. 任一步骤失败都把命令复制到剪贴板并明确告知用户，不留下半截输入。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .models import RISK_BLOCKED, RISK_CONFIRM, RISK_SAFE, max_risk
from .winutil import (
    force_foreground,
    get_foreground_window,
    get_window_info,
    same_process_window,
    send_enter,
    send_unicode_text,
    set_clipboard_text,
)

MAX_COMMAND_LEN = 512
# PowerShell 退出码探针会追加在原命令后面，长度校验必须给这段包装留出空间
MAX_PAYLOAD_LEN = MAX_COMMAND_LEN + 160


class CommandRejected(ValueError):
    """命令未通过基础格式校验。"""


# ---------------------------------------------------------------------------
# 基础格式校验
# ---------------------------------------------------------------------------


def ensure_single_line(command: str | None, max_len: int = MAX_COMMAND_LEN) -> str:
    """校验并返回可安全注入的单行命令；不合法时抛 CommandRejected。"""
    if command is None:
        raise CommandRejected("没有可执行的命令")
    if not isinstance(command, str):
        raise CommandRejected("命令格式错误")
    cmd = command.strip()
    if not cmd:
        raise CommandRejected("命令为空")
    if len(cmd) > max_len:
        raise CommandRejected(f"命令过长（超过 {max_len} 字符）")
    if "\n" in cmd or "\r" in cmd:
        raise CommandRejected("拒绝执行多行命令")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cmd):
        raise CommandRejected("命令包含控制字符")
    return cmd


# ---------------------------------------------------------------------------
# 命令内容风险扫描
# ---------------------------------------------------------------------------

# 命中即禁止自动执行（只允许复制）
_BLOCKED_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b",
        r"\bformat\s+[a-z]:",
        r"\bdiskpart\b",
        r"\bdel\s+/[fsq]",
        r"\brd\s+/s\b|\brmdir\s+/s\b",
        r"remove-item\b.*(?:-recurse|-rf).*(?:[a-z]:\\?(?:\s|$|\*)|[a-z]:\\windows|\\windows\\system32)",
        r"remove-item\b.*(?:[a-z]:\\windows|\\windows\\system32).*(?:-recurse|-rf)",
        r"\bbcdedit\b",
        r"\bvssadmin\s+delete\b",
        r"\bcipher\s+/w",
        r"\bshutdown\b|\brestart-computer\b|\bstop-computer\b",
        r"git\s+push\b.*(?:--force\b|\s-f\b)",
        r"(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b.*\|\s*(?:sh|bash|zsh|iex|invoke-expression)\b",
        r"\binvoke-expression\b",
        r"(?:^|[;|&]\s*)iex\b",
        r"-encodedcommand\b|\s-enc\s",
        r"\bdd\s+if=",
        r"\bmkfs\b",
        r"\bchmod\s+-r\s+777\b",
        r"\bdrop\s+(?:database|table|schema)\b",
        r"\btruncate\s+table\b",
        r">\s*[a-z]:\\windows\\",
        r"\bnet\s+user\b.*\/add",
        r":\(\)\s*\{.*\}\s*;",
    )
)

# 命中则必须二次确认（再按一次 Enter）
_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(?<![\w-])(?:del|erase|remove-item|rm|rmdir|rd)\s",
        r"\btaskkill\b|\bstop-process\b",
        r"git\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f",
        r"\bgit\s+pull\b",
        r"pip\s+uninstall\b",
        r"pip\s+config\s+set\b",
        r"\breg\s+(?:add|delete)\b",
        r"\bsc\s+(?:stop|delete|config)\b",
        r"\btakeown\b|\bicacls\b",
        r"\bsudo\b|\bchmod\b|\bchown\b",
        r"\b(?:winget|choco|scoop)\s+install\b",
        r"(?:^|\s)>\s*\S",
        r"--force-reinstall\b|--legacy-peer-deps\b",
        r"\bnpm\s+init\b",
        r"\bnet\s+user\b",
        r"\bregedit\b",
    )
)


def scan_command_risk(command: str) -> str:
    """仅基于命令文本做静态风险扫描，返回 safe / confirm / blocked。"""
    if not command:
        return RISK_SAFE
    compact = re.sub(r"[ \t]+", " ", command.strip())
    for pat in _BLOCKED_PATTERNS:
        if pat.search(compact):
            return RISK_BLOCKED
    for pat in _CONFIRM_PATTERNS:
        if pat.search(compact):
            return RISK_CONFIRM
    return RISK_SAFE


def finalize_risk(command: str | None, base_risk: str) -> str:
    """规则自带风险 + 命令扫描风险的较大者。"""
    risk = base_risk or RISK_SAFE
    if command:
        risk = max_risk(risk, scan_command_risk(command))
    return risk


# ---------------------------------------------------------------------------
# 终端注入
# ---------------------------------------------------------------------------


@dataclass
class ExecResult:
    ok: bool
    method: str = "none"  # typed / copied / none
    message: str = ""


def execute_in_terminal(
    hwnd: int,
    command: str,
    *,
    payload: str | None = None,
    settle: float = 0.12,
    clipboard_fallback: bool = True,
) -> ExecResult:
    """把命令敲进目标终端并回车执行；失败时回退为复制到剪贴板。

    payload: 实际输入的文本（用于 PowerShell 退出码探针等包装）；风险校验与剪贴板兜底仍用原命令。
    """
    try:
        cmd = ensure_single_line(command)
    except CommandRejected as exc:
        return ExecResult(False, "none", str(exc))
    if scan_command_risk(cmd) == RISK_BLOCKED:
        return ExecResult(False, "none", "该命令风险过高，已禁止自动执行")
    if payload:
        try:
            send_cmd = ensure_single_line(payload, max_len=MAX_PAYLOAD_LEN)
        except CommandRejected as exc:
            return ExecResult(False, "none", str(exc))
        if send_cmd != cmd and not send_cmd.startswith(cmd):
            return ExecResult(False, "none", "注入内容与待执行命令不一致")
    else:
        send_cmd = cmd

    info = get_window_info(hwnd)
    ide_ready = False
    if info.is_ide:
        from .capture import focus_ide_terminal, ide_terminal_focused

        ide_ready = ide_terminal_focused() or focus_ide_terminal(hwnd)
    if not info.is_terminal and not ide_ready:
        if clipboard_fallback and set_clipboard_text(cmd):
            if info.is_ide:
                return ExecResult(False, "copied", "集成终端没有获得焦点，命令已复制到剪贴板。请先点进终端再粘贴执行")
            return ExecResult(False, "copied", "目标窗口不是受支持的终端，命令已复制到剪贴板")
        return ExecResult(False, "none", "目标窗口不是可注入的终端")

    def _fallback(reason: str) -> ExecResult:
        if clipboard_fallback and set_clipboard_text(cmd):
            return ExecResult(False, "copied", f"{reason}，命令已复制到剪贴板")
        return ExecResult(False, "none", reason)

    if not force_foreground(hwnd):
        return _fallback("无法把终端切回前台")

    fg = get_foreground_window()
    if fg != hwnd and not same_process_window(fg, hwnd):
        return _fallback("终端没有获得焦点")

    expected_events = (len(send_cmd.encode("utf-16-le")) // 2) * 2
    sent = send_unicode_text(send_cmd)
    if sent != expected_events:
        return _fallback(
            f"命令未能完整输入（SendInput {sent}/{expected_events}，可能是权限不一致；若终端以管理员身份运行，请以管理员身份启动 FixBubble）"
        )

    time.sleep(max(0.0, settle))

    fg = get_foreground_window()
    if fg != hwnd and not same_process_window(fg, hwnd):
        return _fallback("回车前窗口焦点被切走，命令未执行")

    if send_enter() != 2:
        return _fallback("回车键注入失败")

    return ExecResult(True, "typed", "已输入并回车执行")


# ---------------------------------------------------------------------------
# PowerShell 退出码探针（用于回执"命令语义上是否成功"）
# ---------------------------------------------------------------------------

EXIT_PROBE_MARKER = "__FIXBUBBLE_RC__="
_EXIT_PROBE_SUFFIX = (
    "; Write-Host ('__FIXBUBBLE_RC__=' + $(if ($?) { 0 } else { 1 }) + '/' + $LASTEXITCODE)"
)
_EXIT_PROBE_RE = re.compile(r"__FIXBUBBLE_RC__=(\d)/(\d+|\S*)")


def detect_shell(baseline_text: str) -> str:
    """根据执行前快照判断 shell：powershell / cmd / bash / unknown。"""
    from .context import parse_shell_context

    return parse_shell_context(baseline_text).shell


def prompted_by_powershell(baseline_text: str) -> bool:
    """根据执行前快照的最后一条提示符判断当前 shell 是否为 PowerShell（含 venv/conda 前缀）。"""
    from .rules import is_prompt_line
    from .stale import snapshot_lines

    for line in reversed(snapshot_lines(baseline_text)):
        if not is_prompt_line(line):
            continue
        text = line.strip()
        if text.startswith("("):
            close = text.find(")")
            if close != -1:
                text = text[close + 1 :].strip()
        return text == "PS>" or text.startswith("PS ") or text.startswith("PS>")
    return False


def wrap_with_exit_probe(command: str, baseline_text: str) -> tuple[str, bool]:
    """给命令追加退出码探针。PowerShell、cmd、bash 都能解析；认不出 shell 时原样返回。

    探针输出格式：__FIXBUBBLE_RC__=<0 表示上一条命令成功，1 表示失败>/<退出码>
    """
    shell = detect_shell(baseline_text)
    if shell == "powershell" or prompted_by_powershell(baseline_text):
        return command + _EXIT_PROBE_SUFFIX, True
    if shell == "cmd":
        return (
            command + " & if errorlevel 1 (echo __FIXBUBBLE_RC__=1/1) else (echo __FIXBUBBLE_RC__=0/0)",
            True,
        )
    if shell == "bash":
        return command + "; echo __FIXBUBBLE_RC__=$?/$?", True
    return command, False


def parse_exit_probe(text: str) -> tuple[bool | None, int | None]:
    """从命令新增输出里解析退出码探针，返回 (是否成功, 退出码)；没有探针时返回 (None, None)。"""
    matches = _EXIT_PROBE_RE.findall(text or "")
    if not matches:
        return None, None
    ok_flag, last_exit = matches[-1]
    try:
        last_code = int(last_exit) if last_exit != "" else None
    except ValueError:
        last_code = None
    if last_code is not None:
        return last_code == 0, last_code
    if ok_flag == "0":
        return True, 0
    return False, 1
