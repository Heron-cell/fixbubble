"""日志与外发文本的脱敏。"""

from __future__ import annotations

import re

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1***"),
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{8,})"), "sk-***"),
    (re.compile(r"\b(AKIA[0-9A-Z]{12,})"), "AKIA***"),
    (re.compile(r"(?i)\b((?:api[_-]?key|token|secret|password|passwd|pwd)\s*[=:]\s*)\S+"), r"\1***"),
    (re.compile(r"(?i)(authorization:\s*)\S+"), r"\1***"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "***PRIVATE KEY***"),
    (re.compile(r"\b[A-Za-z0-9_\-]{32,}\.[A-Za-z0-9_\-]{16,}\.[A-Za-z0-9_\-]{16,}\b"), "***JWT***"),
)


def redact_secrets(text: str) -> str:
    """去掉常见密钥、令牌和密码，保留其余文本方便排查。"""
    cleaned = text or ""
    for pattern, repl in _REDACT_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned
