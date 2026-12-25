"""核心数据结构：诊断结果与风险等级。"""

from __future__ import annotations

from dataclasses import asdict, dataclass

RISK_SAFE = "safe"
RISK_CONFIRM = "confirm"
RISK_BLOCKED = "blocked"

_RISK_ORDER = {RISK_SAFE: 0, RISK_CONFIRM: 1, RISK_BLOCKED: 2}

RISK_LABELS = {
    RISK_SAFE: "安全",
    RISK_CONFIRM: "需确认",
    RISK_BLOCKED: "已拦截",
}

SOURCE_LABELS = {
    "rule": "本地规则",
    "ai": "AI 分析",
    "fallback": "未命中",
    "none": "未命中",
}


def max_risk(a: str, b: str) -> str:
    """取两个风险等级中更严格的一个。"""
    return a if _RISK_ORDER.get(a, 0) >= _RISK_ORDER.get(b, 0) else b


@dataclass
class Diagnosis:
    """一次报错诊断的完整结果，同时供 UI、日志和 CLI 使用。"""

    matched: bool = False
    source: str = "none"  # rule / ai / fallback / none
    rule_id: str = ""
    title: str = ""
    summary: str = ""
    command: str | None = None
    risk: str = RISK_SAFE
    confidence: float = 0.0
    latency_ms: float = 0.0
    error_line: str = ""
    matched_text: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)
