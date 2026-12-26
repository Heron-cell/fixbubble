"""旧报错去重：判断本次捕获是否只是执行修复命令前的残留旧报错。

背景：修复命令执行成功后，旧 traceback 仍留在终端缓冲区里；用户再次按热键时，
本地规则依然会命中同一段旧报错。这里把"执行命令时的终端行快照"记录下来：
下一次捕获若只是旧快照后面追加了不含报错的新输出，就判定为旧报错残留；
若新增输出里出现了新的报错（哪怕同一类错误再次发生），仍按新报错正常诊断。

隐私与持久化（0.1.4）：
- 记录正文先用当前 Windows 用户的 DPAPI 加密再落盘（version 3），磁盘上不出现明文命令、
  标题、摘要或原始终端文本；正文内部仍只保存"行哈希"（SHA-256 截断）做重叠判定。
- 记录落盘到 %LOCALAPPDATA%\\FixBubble\\handled.json（可用 FIXBUBBLE_HANDLED_FILE 覆盖），
  FixBubble 重启后从磁盘恢复；窗口重建导致 hwnd 变化时，依次按同 hwnd、同标题、纯内容高重叠重绑定。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .injector import EXIT_PROBE_MARKER, finalize_risk
from .models import RISK_CONFIRM, RISK_SAFE, Diagnosis
from .rules import is_prompt_line, last_meaningful_line

MAX_WINDOWS = 32
PER_HWND = 10
STORE_VERSION = 3
_DPAPI_ENTROPY = b"FixBubble.HandledStore.v3"
_DPAPI_FLAG_UI_FORBIDDEN = 0x01


# ---------------------------------------------------------------------------
# DPAPI 加密（记录文件不再明文保存命令/标题/摘要等任何元数据）
# ---------------------------------------------------------------------------


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data: bytes) -> bytes | None:
    """用当前 Windows 用户的 DPAPI 加密数据；不可用时返回 None。"""
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob, _keep1 = _blob(data)
        ent_blob, _keep2 = _blob(_DPAPI_ENTROPY)
        out = _DataBlob()
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None, _DPAPI_FLAG_UI_FORBIDDEN, ctypes.byref(out)
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            kernel32.LocalFree(out.pbData)
    except Exception:
        return None


def dpapi_unprotect(data: bytes) -> bytes | None:
    """解密 dpapi_protect 产生的数据；失败（损坏/换了用户或机器）返回 None。"""
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_blob, _keep1 = _blob(data)
        ent_blob, _keep2 = _blob(_DPAPI_ENTROPY)
        out = _DataBlob()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None, _DPAPI_FLAG_UI_FORBIDDEN, ctypes.byref(out)
        )
        if not ok:
            return None
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            kernel32.LocalFree(out.pbData)
    except Exception:
        return None


def classify_outcome(
    command: str, cleaned: str, completed: bool, had_error: bool, exit_code: int | None = None
) -> str:
    """把一次命令执行归为 success / failed / completed / timeout。

    - 有退出码时以退出码为准（0 成功，非 0 失败）；
    - 没有退出码时：有严格报错信号 → failed；出现常见成功输出 → success；否则 completed（已完成、未发现报错）。
    """
    if not completed:
        return "timeout"
    if exit_code is not None:
        if exit_code != 0:
            return "failed"
        return "failed" if had_error else "success"
    if had_error:
        return "failed"
    if re.search(
        r"Successfully installed|Requirement already satisfied|Successfully uninstalled|"
        r"Already up to date|up to date, audited|added \d+ package|Successfully",
        cleaned or "",
        re.IGNORECASE,
    ):
        return "success"
    return "completed"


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
    exit_code: int | None = None  # PowerShell 退出码探针解析出的退出码（其它 shell 为 None）
    outcome: str = ""        # success / completed / failed / timeout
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
            "exit_code": self.exit_code,
            "outcome": self.outcome,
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
            exit_raw = obj.get("exit_code")
            exit_code = int(exit_raw) if exit_raw is not None else None
            completed = bool(obj.get("completed", True))
            had_error = bool(obj.get("had_error", False))
            outcome = str(obj.get("outcome") or "")
            if not outcome:
                if not completed:
                    outcome = "timeout"
                elif (exit_code is not None and exit_code != 0) or had_error:
                    outcome = "failed"
                elif exit_code == 0:
                    outcome = "success"
                else:
                    outcome = "completed"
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
                completed=completed,
                had_error=had_error,
                exit_code=exit_code,
                outcome=outcome,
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
    exit_code: int | None = None,
    outcome: str = "",
) -> HandledRecord:
    """根据执行命令时的终端快照与诊断结果生成去重记录（屏幕文本只存哈希）。"""
    lines = snapshot_lines(snapshot_text)
    error_line = (diag.error_line or last_meaningful_line(snapshot_text) or (lines[-1] if lines else "")).strip()
    if not outcome:
        if not completed:
            outcome = "timeout"
        elif exit_code is not None and exit_code != 0:
            outcome = "failed"
        elif had_error:
            outcome = "failed"
        elif exit_code == 0:
            outcome = "success"
        else:
            outcome = "completed"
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
        exit_code=exit_code,
        outcome=outcome,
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
    """判断一行是否是注入命令在终端里的回显（如 "PS C:\\proj> python -m pip install x"，含退出码探针包装）。"""
    cmd = (command or "").strip()
    if not cmd:
        return False
    s = (line or "").strip()
    if not s:
        return False
    if s == cmd:
        return True
    if EXIT_PROBE_MARKER in s:
        idx = s.find(cmd)
        if idx > 0:
            prefix = s[:idx].rstrip()
            if prefix.endswith((">", "$", "#")) or is_prompt_line(prefix):
                return True
    if s.endswith(cmd):
        prefix = s[: -len(cmd)].rstrip()
        if prefix and (prefix.endswith((">", "$", "#")) or is_prompt_line(prefix)):
            return True
    return False


def strip_noise_lines(text: str, command: str = "") -> str:
    """去掉提示符行、注入命令回显行与退出码探针输出行，只保留真正的命令输出。"""
    kept: list[str] = []
    for line in snapshot_lines(text):
        if is_prompt_line(line):
            continue
        if EXIT_PROBE_MARKER in line:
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
        """从磁盘读取记录；文件不存在/损坏/版本不符/解密失败时返回 0 并保持空状态。"""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        if not isinstance(raw, dict) or raw.get("version") != STORE_VERSION:
            return 0
        payload: dict | None = None
        if raw.get("protected") == "dpapi":
            try:
                blob = base64.b64decode(str(raw.get("blob") or ""), validate=True)
            except (ValueError, TypeError):
                return 0
            plain = dpapi_unprotect(blob)
            if plain is None:
                return 0
            try:
                payload = json.loads(plain.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return 0
        elif raw.get("protected") == "none":
            payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else None
        if not isinstance(payload, dict):
            return 0
        data: dict[int, list[HandledRecord]] = {}
        for obj in payload.get("records") or []:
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
        """原子写入 JSON；记录正文先用当前用户 DPAPI 加密，磁盘上不出现明文命令/标题/摘要。"""
        records = [rec.to_dict() for recs in self._data.values() for rec in recs]
        plain = {"records": records}
        raw_plain = json.dumps(plain, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        blob = dpapi_protect(raw_plain)
        if blob is not None:
            envelope: dict = {
                "version": STORE_VERSION,
                "protected": "dpapi",
                "blob": base64.b64encode(blob).decode("ascii"),
            }
        else:
            # 非 Windows / DPAPI 不可用时的降级：仍只存行哈希，内容退化为可读 JSON
            envelope = {"version": STORE_VERSION, "protected": "none", "payload": plain}
        tmp = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="handled.", suffix=".tmp", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(envelope, fh, ensure_ascii=False)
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

    def find_content_match(
        self, new_text: str, min_ratio: float = 0.6, min_overlap: int = 4
    ) -> tuple[HandledRecord, StaleCheck] | None:
        """终端窗口重建且标题也变了时的兜底：按"内容高度重叠 + 旧报错仍在"在所有记录里找同一段旧报错。"""
        best: tuple[tuple[int, float], HandledRecord, StaleCheck] | None = None
        for recs in self._data.values():
            for rec in recs:
                check = check_stale(rec, new_text)
                if check.record_gone or not check.is_stale:
                    continue
                need = min(len(rec.line_hashes), max(min_overlap, int(len(rec.line_hashes) * min_ratio + 0.999)))
                if check.overlap < need:
                    continue
                score = (check.overlap, rec.ts)
                if best is None or score > best[0]:
                    best = (score, rec, check)
        return (best[1], best[2]) if best is not None else None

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
