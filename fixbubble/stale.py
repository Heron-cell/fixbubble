"""旧报错去重：判断本次捕获是否只是执行修复命令前的残留旧报错。

背景：修复命令执行成功后，旧 traceback 仍留在终端缓冲区里；用户再次按热键时，
本地规则依然会命中同一段旧报错。这里把"执行命令时的终端行快照"记录下来：
下一次捕获若只是旧快照后面追加了不含报错的新输出，就判定为旧报错残留；
若新增输出里出现了新的报错（哪怕同一类错误再次发生），仍按新报错正常诊断。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Diagnosis
from .rules import last_meaningful_line


def snapshot_lines(text: str) -> list[str]:
    """把终端文本切成去行尾空白、去空行的行列表。"""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return [line.rstrip() for line in cleaned.split("\n") if line.strip()]


@dataclass
class HandledRecord:
    """一次已执行过修复命令的记录（按终端窗口 hwnd 保存）。"""

    hwnd: int
    lines: list[str] = field(default_factory=list)
    command: str = ""
    rule_id: str = ""
    title: str = ""
    error_line: str = ""
    matched_text: str = ""
    source: str = "rule"
    ts: float = 0.0


def make_handled(hwnd: int, snapshot_text: str, command: str, diag: Diagnosis, ts: float = 0.0) -> HandledRecord:
    """根据执行命令时的终端快照与诊断结果生成去重记录。"""
    lines = snapshot_lines(snapshot_text)
    error_line = (diag.error_line or last_meaningful_line(snapshot_text) or (lines[-1] if lines else "")).strip()
    return HandledRecord(
        hwnd=int(hwnd),
        lines=lines,
        command=command,
        rule_id=diag.rule_id or "",
        title=diag.title or "",
        error_line=error_line,
        matched_text=(diag.matched_text or "").strip(),
        source=diag.source or "rule",
        ts=ts,
    )


def find_overlap(old: list[str], new: list[str]) -> int:
    """返回 new 的前缀与 old 中某段连续行的最长匹配行数。

    终端捕获的都是"最后 N 行"，所以修复命令执行后的新屏幕通常长这样：
    - 内容还没满 N 行：new = old + 新增输出（最后一行的提示符可能被追加了命令）；
    - 已经满 N 行：new = old[len(old)-k:] + 新增输出（顶部被滚掉）。
    两种形态都表现为 new 的前缀等于 old 的某段连续切片，这里取最长匹配。
    """
    max_k = min(len(old), len(new))
    for k in range(max_k, 0, -1):
        target = new[:k]
        for start in range(0, len(old) - k + 1):
            if old[start : start + k] == target:
                return k
    return 0


def _squash(text: str) -> str:
    return " ".join((text or "").split())


def error_in_lines(record: HandledRecord, lines: list[str]) -> bool:
    """旧报错的特征行是否仍出现在给定行区域里。"""
    stripped = [line.strip() for line in lines]
    if record.error_line:
        key = record.error_line.strip()
        if any(key == item or key in item for item in stripped):
            return True
    if record.matched_text:
        key = _squash(record.matched_text)
        if key and key in _squash("\n".join(stripped)):
            return True
    return False


@dataclass
class StaleCheck:
    """一次"是否旧报错残留"的判定结果。"""

    is_stale: bool = False
    overlap: int = 0
    appended_text: str = ""    # 执行命令后的新增输出（不含旧内容）
    record_gone: bool = False  # 旧快照与当前屏幕已无重叠，或旧报错已消失 → 可丢弃记录


def check_stale(record: HandledRecord, new_text: str) -> StaleCheck:
    """判断新捕获文本是否只是旧快照的延续（旧报错仍在、旧区域与新增区域需调用方进一步判断）。"""
    if not record.lines:
        return StaleCheck(is_stale=False, record_gone=True)
    new_lines = snapshot_lines(new_text)
    k = find_overlap(record.lines, new_lines)
    if k == 0:
        return StaleCheck(is_stale=False, overlap=0, appended_text="\n".join(new_lines), record_gone=True)
    prefix = new_lines[:k]
    appended = "\n".join(new_lines[k:])
    if not error_in_lines(record, prefix):
        return StaleCheck(is_stale=False, overlap=k, appended_text=appended, record_gone=True)
    return StaleCheck(is_stale=True, overlap=k, appended_text=appended, record_gone=False)
