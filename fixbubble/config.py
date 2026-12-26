"""配置加载：默认配置 + %APPDATA%\\FixBubble\\config.json + 环境变量覆盖。"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

APP_DIR_NAME = "FixBubble"


def appdata_dir() -> Path:
    base = os.environ.get("APPDATA") or (Path.home() / ".config")
    return Path(base) / APP_DIR_NAME


def local_appdata_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / ".cache")
    return Path(base) / APP_DIR_NAME


def default_config_path() -> Path:
    return appdata_dir() / "config.json"


def default_log_path() -> Path:
    return local_appdata_dir() / "fixbubble.log"


@dataclass
class AIConfig:
    enabled: bool = False
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    timeout_sec: float = 8.0


@dataclass
class Config:
    hotkey: str = "alt+e"
    quit_hotkey: str = "ctrl+alt+q"
    capture_lines: int = 20
    auto_hide_sec: float = 30.0
    log_file: str = ""
    ai: AIConfig = field(default_factory=AIConfig)

    def resolved_log_file(self) -> Path:
        if self.log_file:
            return Path(self.log_file).expanduser()
        env = os.environ.get("FIXBUBBLE_LOG_FILE")
        if env:
            return Path(env).expanduser()
        return default_log_path()

    def ai_ready(self) -> bool:
        return bool(self.ai.enabled and self.ai.api_key.strip() and self.ai.base_url.strip() and self.ai.model.strip())


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_bool(value, default: bool = False) -> bool:
    """把 JSON / 环境变量里的开关转成 bool；字符串 false/0/off 不会被当成 True。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off", ""}:
            return False
        return default
    if value is None:
        return default
    return default


def _coerce(raw: dict) -> Config:
    """把任意 JSON 字典容错转换成 Config，未知字段忽略、类型错误回退默认值。"""
    cfg = Config()
    if not isinstance(raw, dict):
        return cfg

    def _get(key, default):
        value = raw.get(key, default)
        return value if value is not None else default

    try:
        cfg.hotkey = str(_get("hotkey", cfg.hotkey))
        cfg.quit_hotkey = str(_get("quit_hotkey", cfg.quit_hotkey))
        cfg.capture_lines = max(5, min(500, int(_get("capture_lines", cfg.capture_lines))))
        cfg.auto_hide_sec = max(2.0, min(600.0, float(_get("auto_hide_sec", cfg.auto_hide_sec))))
        cfg.log_file = str(_get("log_file", cfg.log_file) or "")
        ai_raw = _get("ai", {}) or {}
        if isinstance(ai_raw, dict):
            cfg.ai.enabled = _as_bool(ai_raw.get("enabled", cfg.ai.enabled), cfg.ai.enabled)
            cfg.ai.base_url = str(ai_raw.get("base_url", cfg.ai.base_url) or cfg.ai.base_url)
            cfg.ai.api_key = str(ai_raw.get("api_key", cfg.ai.api_key) or "")
            cfg.ai.model = str(ai_raw.get("model", cfg.ai.model) or cfg.ai.model)
            cfg.ai.timeout_sec = max(1.0, min(60.0, float(ai_raw.get("timeout_sec", cfg.ai.timeout_sec))))
    except (TypeError, ValueError):
        # 单个字段类型不对时，回退到"逐字段安全读取"的默认值
        return _coerce_lenient(raw, cfg)
    return cfg


def _coerce_lenient(raw: dict, cfg: Config) -> Config:
    for key, caster in (("hotkey", str), ("quit_hotkey", str), ("capture_lines", int), ("auto_hide_sec", float)):
        try:
            setattr(cfg, key, caster(raw.get(key, getattr(cfg, key))))
        except (TypeError, ValueError):
            pass
    cfg.capture_lines = max(5, min(500, cfg.capture_lines))
    return cfg


def write_default_config(path: Path | None = None) -> Path:
    """首次运行时写出带默认值的配置文件，方便用户直接编辑。"""
    target = path or default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text(json.dumps(asdict(Config()), ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def load_config(path: str | os.PathLike | None = None) -> Config:
    """读取配置。优先级：显式参数 > 环境变量 FIXBUBBLE_CONFIG > 默认路径。"""
    cfg_path: Path | None = None
    if path:
        cfg_path = Path(path)
    else:
        env_path = os.environ.get("FIXBUBBLE_CONFIG")
        if env_path:
            cfg_path = Path(env_path)
        else:
            cfg_path = default_config_path()

    raw: dict = {}
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
    elif path is None:
        # 仅在默认路径下自动生成模板；显式传入的路径不存在时不产生副作用
        try:
            write_default_config(cfg_path)
        except OSError:
            pass

    cfg = _coerce(raw)

    # 环境变量覆盖：便于 CI / 演示时临时注入 API Key，不必改配置文件
    if os.environ.get("FIXBUBBLE_API_KEY"):
        cfg.ai.api_key = os.environ["FIXBUBBLE_API_KEY"].strip()
    if os.environ.get("FIXBUBBLE_AI_BASE_URL"):
        cfg.ai.base_url = os.environ["FIXBUBBLE_AI_BASE_URL"].strip()
    if os.environ.get("FIXBUBBLE_AI_MODEL"):
        cfg.ai.model = os.environ["FIXBUBBLE_AI_MODEL"].strip()
    if os.environ.get("FIXBUBBLE_AI_ENABLED"):
        cfg.ai.enabled = _truthy(os.environ["FIXBUBBLE_AI_ENABLED"])
    if os.environ.get("FIXBUBBLE_HOTKEY"):
        cfg.hotkey = os.environ["FIXBUBBLE_HOTKEY"].strip()
    return cfg
