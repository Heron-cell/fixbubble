"""旧报错去重：判断本次捕获是否只是执行修复命令前的残留旧报错。

背景：修复命令执行成功后，旧 traceback 仍留在终端缓冲区里；用户再次按热键时，
本地规则依然会命中同一段旧报错。这里把"执行命令时的终端行快照"记录下来：
下一次捕获若只是旧快照后面追加了不含报错的新输出，就判定为旧报错残留；
若新增输出里出现了新的报错（哪怕同一类错误再次发生），仍按新报错正常诊断。

隐私与持久化（0.1.3）：
- 落盘只保存"行哈希"（SHA-256 截断），不保存原始终端文本；JSON 里仅保留命令、标题等元数据。
- 记录落盘到 %LOCALAPPDATA%\\FixBubble\\handled.json（可用 FIXBUBBLE_HANDLED_FILE 覆盖），
  FixBubble 重启后从磁盘恢复；窗口重建导致 hwnd 变化时可按窗口标题 + 快照重叠重新绑定。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .injector import finalize_risk
from .models import RISK_CONFIRM, RISK_SAFE, Diagnosis
from .rules import is_prompt_line, last_meaningful_line

MAX_WINDOWS = 32
PER_HWND = 10
STORE_VERSION = 2


def handled_store_path() -> Path:
    """去重记录的默认落盘位置（可用 FIXBUBBLE_HANDLED_FILE 覆盖）。"""
    env = os.environ.get("FIXBUBBLE_HANDLED_FILE", "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "FixBubble" / "handled.json"


def snapshot_lines(text: str) -> list[str]:
    """把终端文本切成去行尾空白、去空行的行列表。"""
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return [line.rstrip() for line in cleaned.split("\n") if line.strip()]


def hash_line(line: str) -> str:
    """行的稳定哈希（去首尾空白后 SHA-256 截断 24 位十六进制），用于落盘而不泄露原始文本。"""
    return hashlib.sha256((line or "").strip().encode("utf-8")).hexdigest()[:24]


def snapshot_hashes(text: str) -> list[str]:
    return [hash_line(line) for line in snapshot_lines(text)]


@dataclass
class HandledRecord:
    """一次已执行过修复命令的记录（只保存行哈希，不保存原始屏幕文本）。"""

    hwnd: int
    line_hashes: list[str] = field(default_factory=list)
    command: str = ""
    rule_id: str = ""
    title: str = ""
    error_hash: str = ""
    source: str = "rule"
    risk: str = RISK_SAFE
    summary: str = ""
    confidence: float = 0.0
    window_title: str = ""
    completed: bool = True   # 命令是否已返回提示符/输出稳定（False 表示等待超时、可能仍在执行）
    had_error: bool = False  # 命令输出里是否出现了新的报错信号
    ts: float = 0.0

    def to_dict(self) -> dict:
        return {
            "hwnd": self.hwnd,
            "line_hashes": self.line_hashes,
            "command": self.command,
            "rule_id": self.rule_id,
            "title": self.title,
            "error_hash": self.error_hash,
            "source": self.source,
            "risk": self.risk,
            "summary": self.summary,
            "confidence": self.confidence,
            "window_title": self.window_title,
            "completed": bool(self.completed),
            "had_error": bool(self.had_error),
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, obj: dict) -> "HandledRecord | None":
        try:
            hwnd = int(obj.get("hwnd") or 0)
            hashes = [str(x) for x in (obj.get("line_hashes") or []) if str(x).strip()]
            command = str(obj.get("command") or "")
            if hwnd <= 0 or not hashes or not command:
                return None
            return cls(
                hwnd=hwnd,
                line_hashes=hashes,
                command=command,
                rule_id=str(obj.get("rule_id") or ""),
                title=str(obj.get("title") or ""),
                error_hash=str(obj.get("error_hash") or ""),
                source=str(obj.get("source") or "rule"),
                risk=str(obj.get("risk") or RISK_SAFE),
                summary=str(obj.get("summary") or ""),
                confidence=float(obj.get("confidence") or 0.0),
                window_title=str(obj.get("window_title") or ""),
                completed=bool(obj.get("completed", True)),
                had_error=bool(obj.get("had_error", False)),
                ts=float(obj.get("ts") or 0.0),
            )
        except (TypeError, ValueError, AttributeError):
            return None


def make_handled(
    hwnd: int,
    snapshot_text: str,
    command: str,
    diag: Diagnosis,
    ts: float = 0.0,
    window_title: str = "",
    completed: bool = True,
    had_error: bool = False,
) -> HandledRecord:
    """根据执行命令时的终端快照与诊断结果生成去重记录（屏幕文本只存哈希）。"""
    lines = snapshot_lines(snapshot_text)
    error_line = (diag.error_line or last_meaningful_line(snapshot_text) or (lines[-1] if lines else "")).strip()
    return HandledRecord(
        hwnd=int(hwnd),
        line_hashes=[hash_line(line) for line in lines],
        command=command,
        rule_id=diag.rule_id or "",
        title=diag.title or "",
        error_hash=hash_line(error_line) if error_line else "",
        source=diag.source or "rule",
        risk=diag.risk or RISK_SAFE,
        summary=diag.summary or "",
        confidence=float(diag.confidence or 0.0),
        window_title=(window_title or "").strip(),
        completed=bool(completed),
        had_error=bool(had_error),
        ts=ts,
    )


def diagnosis_from_record(record: HandledRecord) -> Diagnosis:
    """把已处理记录还原成可重新执行的 Diagnosis（按 R 重试时使用，重新做风险扫描）。"""
    risk = finalize_risk(record.command, record.risk or RISK_CONFIRM)
    if (record.source or "rule") == "ai" and risk == RISK_SAFE:
        risk = RISK_CONFIRM  # 与 AI 兜底一致：AI 生成的命令永远至少二次确认
    return Diagnosis(
        matched=True,
        source=record.source or "rule",
        rule_id=record.rule_id or "",
        title=record.title or "重新执行上次修复命令",
        summary=record.summary or "按 R 重新执行上次已执行过的修复命令。",
        command=record.command,
        risk=risk,
        confidence=record.confidence,
        error_line="",
        matched_text="",
    )


def find_overlap(old: list[str], new: list[str]) -> int:
    """返回 new 的前缀与 old 中某段连续元素的匹配长度（对行或行哈希都适用）。

    终端捕获的都是"最后 N 行"，命令执行后的新屏幕通常长这样：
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


def error_in_hashes(record: HandledRecord, line_hashes: list[str]) -> bool:
    """旧报错的特征行哈希是否仍出现在给定区域的行哈希里。"""
    return bool(record.error_hash) and record.error_hash in line_hashes


def is_echo_line(line: str, command: str) -> bool:
    """判断一行是否是注入命令在终端里的回显（如 "PS C:\\proj> python -m pip install x"）。"""
    cmd = (command or "").strip()
    if not cmd:
        return False
    s = (line or "").strip()
    if not s:
        return False
    if s == cmd:
        return True
    if s.endswith(cmd):
        prefix = s[: -len(cmd)].rstrip()
        if prefix and (prefix.endswith((">", "$", "#")) or is_prompt_line(prefix)):
            return True
    return False


def strip_noise_lines(text: str, command: str = "") -> str:
    """去掉提示符行与注入命令的回显行，只保留真正的命令输出。"""
    kept: list[str] = []
    for line in snapshot_lines(text):
        if is_prompt_line(line):
            continue
        if command and is_echo_line(line, command):
            continue
        kept.append(line)
    return "\n".join(kept)


@dataclass
class StaleCheck:
    """一次"是否旧报错残留"的判定结果。"""

    is_stale: bool = False
    overlap: int = 0
    appended_text: str = ""    # 执行命令后的新增输出（原文，不含旧内容）
    record_gone: bool = False  # 旧快照与当前屏幕已无重叠，或旧报错已消失 → 可丢弃记录


def check_stale(record: HandledRecord, new_text: str) -> StaleCheck:
    """判断新捕获文本是否只是旧快照的延续（旧报错仍在、旧区域与新增区域需调用方进一步判断）。"""
    if not record.line_hashes:
        return StaleCheck(is_stale=False, record_gone=True)
    new_lines = snapshot_lines(new_text)
    new_hashes = [hash_line(line) for line in new_lines]
    k = find_overlap(record.line_hashes, new_hashes)
    if k == 0:
        return StaleCheck(is_stale=False, overlap=0, appended_text="\n".join(new_lines), record_gone=True)
    appended = "\n".join(new_lines[k:])
    if not error_in_hashes(record, new_hashes[:k]):
        return StaleCheck(is_stale=False, overlap=k, appended_text=appended, record_gone=True)
    return StaleCheck(is_stale=True, overlap=k, appended_text=appended, record_gone=False)


class HandledStore:
    """按终端窗口保存已处理记录（最新在前）并落盘为 JSON（只含行哈希，不含原始屏幕文本）。"""

    def __init__(self, path: str | Path | None = None, max_windows: int = MAX_WINDOWS, per_hwnd: int = PER_HWND) -> None:
        self.path = Path(path) if path is not None else handled_store_path()
        self.max_windows = max_windows
        self.per_hwnd = per_hwnd
        self._data: dict[int, list[HandledRecord]] = {}

    # ------------------------------------------------------------------ 读写
    def load(self) -> int:
        """从磁盘读取记录；文件不存在/损坏/版本不符时返回 0 并保持空状态。"""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(raw, dict) or raw.get("version") != STORE_VERSION:
            return 0
        data: dict[int, list[HandledRecord]] = {}
        for obj in raw.get("records") or []:
            rec = HandledRecord.from_dict(obj) if isinstance(obj, dict) else None
            if rec is not None:
                data.setdefault(rec.hwnd, []).append(rec)
        for recs in data.values():
            recs.sort(key=lambda r: r.ts, reverse=True)
            del recs[self.per_hwnd :]
        self._data = data
        self._trim_windows()
        return len(self)

    def save(self) -> bool:
        """原子写入 JSON（先写临时文件再替换）；失败只返回 False，不影响主流程。"""
        records = [rec.to_dict() for recs in self._data.values() for rec in recs]
        payload = {"version": STORE_VERSION, "records": records}
        tmp = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="handled.", suffix=".tmp", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
            return True
        except OSError:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return False

    # ------------------------------------------------------------------ 增删查
    def for_hwnd(self, hwnd: int) -> list[HandledRecord]:
        """返回某终端窗口的记录（最新在前）。"""
        return list(self._data.get(int(hwnd), []))

    def for_window_title(self, title: str) -> list[HandledRecord]:
        """返回所有窗口标题相同的记录（按时间倒序），用于终端窗口重建后 hwnd 变化的兜底匹配。"""
        key = (title or "").strip()
        if not key:
            return []
        found = [r for recs in self._data.values() for r in recs if r.window_title == key]
        found.sort(key=lambda r: r.ts, reverse=True)
        return found

    def add(self, record: HandledRecord) -> None:
        recs = [
            r
            for r in self._data.get(record.hwnd, [])
            if not (r.command == record.command and r.line_hashes == record.line_hashes)
        ]
        recs.insert(0, record)
        self._data[record.hwnd] = recs[: max(1, self.per_hwnd)]
        self._trim_windows()

    def rebind(self, record: HandledRecord, new_hwnd: int) -> HandledRecord:
        """把记录重新绑定到新的 hwnd（窗口重建后按标题+快照重新识别为同一终端）。"""
        self.remove(record)
        record.hwnd = int(new_hwnd)
        recs = [
            r
            for r in self._data.get(record.hwnd, [])
            if not (r.command == record.command and r.line_hashes == record.line_hashes)
        ]
        recs.insert(0, record)
        self._data[record.hwnd] = recs[: max(1, self.per_hwnd)]
        self._trim_windows()
        return record

    def remove(self, record: HandledRecord) -> None:
        recs = [
            r
            for r in self._data.get(record.hwnd, [])
            if not (r.ts == record.ts and r.command == record.command and r.line_hashes == record.line_hashes)
        ]
        if recs:
            self._data[record.hwnd] = recs
        else:
            self._data.pop(record.hwnd, None)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return sum(len(v) for v in self._data.values())

    def _trim_windows(self) -> None:
        while len(self._data) > self.max_windows:
            oldest_hwnd = min(self._data, key=lambda h: max(r.ts for r in self._data[h]))
            self._data.pop(oldest_hwnd, None)
