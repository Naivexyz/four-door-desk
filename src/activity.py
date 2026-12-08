"""面板活动日志：中文说明，自动过滤密钥与过长令牌。"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "var" / "activity.jsonl"
_lock = threading.Lock()

# 避免把误写进消息的密钥复述出去
_SECRETISH = re.compile(r"(?i)(api[_-]?secret|secret|apikey|api_key)\s*[:=]\s*\S+")
_LONG_TOKEN = re.compile(r"\b[A-Za-z0-9]{40,}\b")


def activity_path(cfg: dict | None = None) -> Path:
    if not cfg:
        return DEFAULT_PATH
    auto = cfg.get("autotrade") or {}
    path = auto.get("activity_path", "var/activity.jsonl")
    return Path(path) if Path(path).is_absolute() else (ROOT / path)


def redact(text: str) -> str:
    text = _SECRETISH.sub(r"\1=***", str(text))
    text = _LONG_TOKEN.sub("***", text)
    return text


def log_event(cfg: dict, kind: str, message: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    tz = ZoneInfo((cfg or {}).get("timezone", "Asia/Shanghai"))
    row = {
        "time": datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S"),
        "kind": kind,
        "message": redact(message),
    }
    if extra:
        safe = {}
        for k, v in extra.items():
            if str(k).lower() in {"api_key", "api_secret", "secret", "signature", "key"}:
                continue
            safe[k] = redact(str(v)) if isinstance(v, str) else v
        row["extra"] = safe
    path = activity_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False)
    with _lock:
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    return row


def recent_events(cfg: dict, limit: int = 80) -> list[dict[str, Any]]:
    path = activity_path(cfg)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines[-max(1, limit) :]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                if "message" in row:
                    row["message"] = redact(str(row["message"]))
                out.append(row)
        except json.JSONDecodeError:
            continue
    out.reverse()
    return out
