"""本地规则未命中时的轻量 AI 兜底（OpenAI 兼容 /chat/completions 接口）。

安全约束：
- 只在用户显式启用并配置 API Key 后才会发起网络请求；
- 发送的只有最后若干行终端文本（会去除 ANSI），不发送文件内容或环境变量；
- AI 返回的命令必须通过单行校验与风险扫描，且风险等级强制至少为 confirm（需要二次确认），
  永远不会被当作"安全命令"直接回车执行。
"""

from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any

from .config import AIConfig
from .injector import CommandRejected, ensure_single_line, finalize_risk
from .models import RISK_BLOCKED, RISK_CONFIRM, RISK_SAFE, Diagnosis
from .privacy import redact_secrets
from .rules import last_meaningful_line, normalize_text

SYSTEM_PROMPT = """你是终端报错修复助手。用户会给你一段终端最后输出的文本。
请判断最可能的根因，并给出可选的修复命令。要求：
1. 只输出一个 JSON 对象，不要 markdown 代码块、不要任何额外文字。
2. JSON 字段：
   - title: 中文短标题（不超过 20 字）
   - summary: 一到两句中文解释与操作建议
   - command: 单行命令字符串，或 null（不确定时）
   - risk: "safe" | "confirm" | "blocked"
   - confidence: 0 到 1 的小数
3. 命令必须单行、非交互式，尽量兼容 Windows PowerShell 与 cmd。
4. 不要编造不存在的包名；不确定时 command 设为 null。
5. 禁止给出删除、格式化、强制推送、提权、修改注册表、管道执行远程脚本等破坏性命令。
6. 如果文本不是报错或信息不足，command 设为 null 并说明还需要什么信息。"""

_AI_SNIPPET_LIMIT = 6000


class AIError(Exception):
    """AI 请求或解析失败（消息可直接展示给用户）。"""


def _extract_json(text: str) -> dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    raise AIError("AI 返回的内容不是合法 JSON，无法解析")


def build_request(cfg: AIConfig, text: str, max_lines: int = 20) -> tuple[str, dict[str, str], bytes]:
    """构造 HTTP 请求（拆成纯函数方便测试）。"""
    url = cfg.base_url.rstrip("/") + "/chat/completions"
    cleaned = redact_secrets(normalize_text(text, max_lines=max_lines))
    if len(cleaned) > _AI_SNIPPET_LIMIT:
        cleaned = cleaned[-_AI_SNIPPET_LIMIT:]
    payload = {
        "model": cfg.model,
        "temperature": 0.1,
        "stream": False,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "终端最近输出如下：\n" + cleaned},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
        "User-Agent": "FixBubble/0.1.7",
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return url, headers, body


def parse_ai_content(content: str, latency_ms: float, clean_text: str = "") -> Diagnosis:
    """把模型返回的 JSON 文本解析成 Diagnosis（纯函数，便于单测）。"""
    obj = _extract_json(content)

    title = str(obj.get("title") or "AI 分析结果").strip()[:60] or "AI 分析结果"
    summary = str(obj.get("summary") or "").strip()[:400]
    raw_cmd = obj.get("command")
    command: str | None = None
    note = "该结论由 AI 生成，执行前请确认命令与你的项目环境匹配。"

    if isinstance(raw_cmd, str) and raw_cmd.strip() and raw_cmd.strip().lower() not in {"null", "none"}:
        try:
            command = ensure_single_line(raw_cmd)
        except CommandRejected as exc:
            command = None
            note = f"AI 返回的命令未通过安全校验（{exc}），已丢弃，请参考说明手动处理。"

    raw_risk = str(obj.get("risk") or RISK_CONFIRM).strip().lower()
    if raw_risk not in (RISK_SAFE, RISK_CONFIRM, RISK_BLOCKED):
        raw_risk = RISK_CONFIRM
    risk = finalize_risk(command, raw_risk)
    if command:
        # AI 生成的命令永远至少需要二次确认
        if risk == RISK_SAFE:
            risk = RISK_CONFIRM

    try:
        confidence = float(obj.get("confidence", 0.6))
    except (TypeError, ValueError):
        confidence = 0.6
    confidence = max(0.0, min(1.0, confidence))

    if not summary:
        summary = "AI 没有给出具体说明，请查看原始报错并手动排查。"

    return Diagnosis(
        matched=True,
        source="ai",
        rule_id="",
        title=title,
        summary=summary,
        command=command,
        risk=risk,
        confidence=confidence,
        latency_ms=latency_ms,
        error_line=last_meaningful_line(clean_text),
        matched_text="",
        note=note,
    )


def analyze(text: str, cfg: AIConfig, max_lines: int = 20) -> Diagnosis:
    """同步调用 AI 接口（调用方负责放到后台线程，避免阻塞 UI）。"""
    if not (cfg.enabled and cfg.api_key.strip() and cfg.base_url.strip() and cfg.model.strip()):
        raise AIError("AI 兜底未启用（需要在配置中开启并填写 API Key）")

    cleaned = normalize_text(text, max_lines=max_lines)
    if not cleaned.strip():
        raise AIError("没有可发送给 AI 的文本")

    url, headers, body = build_request(cfg, cleaned, max_lines=max_lines)
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    t0 = time.perf_counter()

    try:
        with urllib.request.urlopen(request, timeout=cfg.timeout_sec) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if exc.code in (401, 403):
            raise AIError(f"AI 接口鉴权失败（HTTP {exc.code}），请检查 API Key 与模型权限") from exc
        if exc.code == 404:
            raise AIError("AI 接口地址或模型名不存在（HTTP 404），请检查 base_url 与 model") from exc
        if exc.code == 429:
            raise AIError("AI 接口限流或额度不足（HTTP 429），请稍后再试") from exc
        raise AIError(f"AI 接口返回错误（HTTP {exc.code}）{('：' + detail) if detail else ''}") from exc
    except socket.timeout as exc:
        raise AIError(f"AI 请求超时（{cfg.timeout_sec:.0f}s），请检查网络或换更快的模型") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):
            raise AIError(f"AI 请求超时（{cfg.timeout_sec:.0f}s），请检查网络或换更快的模型") from exc
        raise AIError(f"无法连接 AI 接口：{reason}") from exc
    except OSError as exc:
        raise AIError(f"AI 请求失败：{exc}") from exc

    latency_ms = (time.perf_counter() - t0) * 1000
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise AIError("AI 接口返回结构异常（缺少 choices[0].message.content）") from exc

    if not isinstance(content, str) or not content.strip():
        raise AIError("AI 返回了空内容")

    diagnosis = parse_ai_content(content, latency_ms, clean_text=cleaned)
    return diagnosis
