"""本机密钥与自动交易开关。密钥只写在本地文件，绝不写入日志或接口回显。"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SECRETS = ROOT / "var" / "secrets.yaml"
DEFAULT_PREFS = ROOT / "var" / "autotrade.yaml"

# 面板传来的掩码占位，保存时不得覆盖原密钥
MASK_PLACEHOLDER = "********"


def secrets_path(cfg: dict) -> Path:
    auto = cfg.get("autotrade") or {}
    path = auto.get("secrets_path", "var/secrets.yaml")
    return Path(path) if Path(path).is_absolute() else (ROOT / path)


def prefs_path(cfg: dict) -> Path:
    auto = cfg.get("autotrade") or {}
    path = auto.get("prefs_path", "var/autotrade.yaml")
    return Path(path) if Path(path).is_absolute() else (ROOT / path)


def mask_key(value: str | None) -> str:
    if not value:
        return ""
    text = str(value)
    if len(text) <= 4:
        return MASK_PLACEHOLDER
    return MASK_PLACEHOLDER + text[-4:]


def looks_masked(value: str | None) -> bool:
    if not value:
        return True
    text = str(value).strip()
    return (not text) or text.startswith(MASK_PLACEHOLDER) or set(text) <= {"*", "•"}


def tighten_acl(path: Path) -> None:
    """尽量把密钥文件权限收紧到当前用户。失败不影响主流程。"""
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
            if not user:
                return
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
                check=False,
                capture_output=True,
                timeout=8,
            )
        else:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        pass


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def _load_all_secrets(cfg: dict) -> dict[str, Any]:
    return _read_yaml(secrets_path(cfg))


def load_secrets(cfg: dict) -> dict[str, Any]:
    data = _load_all_secrets(cfg)
    return {
        "api_key": str(data.get("api_key") or "").strip(),
        "api_secret": str(data.get("api_secret") or "").strip(),
    }


def load_ai_config(cfg: dict) -> dict[str, Any]:
    """读取本机 AI 接入配置。密钥只留在内存与本地文件，不向外回显。"""
    data = _load_all_secrets(cfg)
    raw = data.get("ai") if isinstance(data.get("ai"), dict) else {}
    providers: dict[str, Any] = {}
    src = raw.get("providers") if isinstance(raw.get("providers"), dict) else {}
    # 兼容旧的扁平写法 ai.claude.api_key
    for pid, item in src.items():
        if not isinstance(item, dict):
            continue
        providers[str(pid)] = {
            "api_key": str(item.get("api_key") or "").strip(),
            "model": str(item.get("model") or "").strip(),
            "base_url": str(item.get("base_url") or "").strip(),
        }
    return {
        "active_provider": str(raw.get("active_provider") or "").strip(),
        "providers": providers,
    }


def load_prefs(cfg: dict) -> dict[str, Any]:
    auto = cfg.get("autotrade") or {}
    data = _read_yaml(prefs_path(cfg))
    def _f(name: str, default: float) -> float:
        if name in data and data[name] is not None:
            return float(data[name])
        return float(auto.get(name, default))

    enabled = bool(data.get("autotrade_enabled", False))
    return {
        "autotrade_enabled": enabled,
        "use_testnet": bool(data.get("use_testnet", auto.get("use_testnet", False))),
        "trade_fraction": _f("trade_fraction", 0.05),
        "max_notional_usdt": _f("max_notional_usdt", 50),
        "min_notional_usdt": _f("min_notional_usdt", 11),
        "order_type": str(data.get("order_type") or auto.get("order_type") or "MARKET").upper(),
    }


def has_keys(secrets: dict) -> bool:
    return bool(secrets.get("api_key") and secrets.get("api_secret"))


def autotrade_armed(cfg: dict) -> bool:
    """只有「已保存密钥」且「用户打开自动交易开关」才视为可下单。"""
    return has_keys(load_secrets(cfg)) and bool(load_prefs(cfg).get("autotrade_enabled"))


def _write_secrets_file(cfg: dict, data: dict[str, Any]) -> None:
    path = secrets_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "api_key": str(data.get("api_key") or ""),
        "api_secret": str(data.get("api_secret") or ""),
    }
    ai = data.get("ai")
    if isinstance(ai, dict) and ai:
        payload["ai"] = ai
    for key, value in data.items():
        if key in {"api_key", "api_secret", "ai", "#"}:
            continue
        payload[key] = value
    text = (
        "# 本机密钥，切勿分享或提交版本库。本文件由面板写入。\n"
        + yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    )
    path.write_text(text, encoding="utf-8")
    tighten_acl(path)


def save_secrets(cfg: dict, api_key: str | None, api_secret: str | None) -> None:
    current = _load_all_secrets(cfg)
    if api_key is not None and not looks_masked(api_key):
        current["api_key"] = api_key.strip()
    if api_secret is not None and not looks_masked(api_secret):
        current["api_secret"] = api_secret.strip()
    _write_secrets_file(cfg, current)


def save_ai_config(
    cfg: dict,
    provider_id: str,
    *,
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    set_active: bool = True,
) -> dict[str, Any]:
    """保存某一家的本机密钥与可选字段。掩码占位不会覆盖已有密钥。"""
    pid = (provider_id or "").strip().lower()
    if not pid:
        raise ValueError("缺少提供商")
    data = _load_all_secrets(cfg)
    ai = data.get("ai") if isinstance(data.get("ai"), dict) else {}
    providers = ai.get("providers") if isinstance(ai.get("providers"), dict) else {}
    entry = dict(providers.get(pid) or {}) if isinstance(providers.get(pid), dict) else {}
    if api_key is not None and not looks_masked(api_key):
        entry["api_key"] = api_key.strip()
    if model is not None:
        entry["model"] = str(model).strip()
    if base_url is not None:
        entry["base_url"] = str(base_url).strip()
    providers[pid] = entry
    ai["providers"] = providers
    if set_active:
        ai["active_provider"] = pid
    elif not str(ai.get("active_provider") or "").strip():
        ai["active_provider"] = pid
    data["ai"] = ai
    _write_secrets_file(cfg, data)
    return public_ai_status(cfg)


def set_active_ai_provider(cfg: dict, provider_id: str) -> dict[str, Any]:
    pid = (provider_id or "").strip().lower()
    data = _load_all_secrets(cfg)
    ai = data.get("ai") if isinstance(data.get("ai"), dict) else {}
    if pid:
        ai["active_provider"] = pid
    data["ai"] = ai
    _write_secrets_file(cfg, data)
    return public_ai_status(cfg)


def clear_ai_provider(cfg: dict, provider_id: str | None = None) -> dict[str, Any]:
    data = _load_all_secrets(cfg)
    ai = data.get("ai") if isinstance(data.get("ai"), dict) else {}
    providers = ai.get("providers") if isinstance(ai.get("providers"), dict) else {}
    if provider_id:
        pid = provider_id.strip().lower()
        providers.pop(pid, None)
        if str(ai.get("active_provider") or "") == pid:
            ai["active_provider"] = ""
    else:
        providers = {}
        ai["active_provider"] = ""
    if providers:
        ai["providers"] = providers
    else:
        ai.pop("providers", None)
        if not ai.get("active_provider"):
            data.pop("ai", None)
        else:
            data["ai"] = ai
            _write_secrets_file(cfg, data)
            return public_ai_status(cfg)
    if ai.get("providers") or ai.get("active_provider"):
        data["ai"] = ai
    else:
        data.pop("ai", None)
    _write_secrets_file(cfg, data)
    return public_ai_status(cfg)


def public_ai_status(cfg: dict) -> dict[str, Any]:
    conf = load_ai_config(cfg)
    providers_out = []
    # 延迟导入，避免循环：目录在 ai_gateway 中定义
    from .ai_gateway import PROVIDERS

    stored = conf.get("providers") or {}
    for meta in PROVIDERS:
        entry = stored.get(meta["id"]) or {}
        key = str(entry.get("api_key") or "")
        providers_out.append({
            "id": meta["id"],
            "name": meta["name"],
            "docs": meta.get("docs") or "",
            "keys_url": meta.get("keys_url") or "",
            "default_model": meta.get("default_model") or "",
            "models": list(meta.get("models") or []),
            "needs_base_url": bool(meta.get("needs_base_url")),
            "note": meta.get("note") or "",
            "has_key": bool(key),
            "api_key_masked": mask_key(key) if key else "",
            "model": str(entry.get("model") or meta.get("default_model") or ""),
            "base_url": str(entry.get("base_url") or meta.get("base_url") or ""),
        })
    active = str(conf.get("active_provider") or "")
    if not active:
        for row in providers_out:
            if row["has_key"]:
                active = row["id"]
                break
        if not active and providers_out:
            active = providers_out[0]["id"]
    any_key = any(r["has_key"] for r in providers_out)
    return {
        "active_provider": active,
        "has_any_key": any_key,
        "providers": providers_out,
        "secrets_path": str(secrets_path(cfg)),
        "disclaimer": (
            "这是本机调用该模型的官方 API，不是在桌面登录 Grok Bot / Claude 等应用就会自动连上，"
            "也未连接本机的 Grok Bot 对话。没有密钥时，通道、信号、雷达仍可用币安公开行情运行；"
            "默认不会请求任何云端模型。"
        ),
    }


def save_prefs(cfg: dict, updates: dict[str, Any]) -> dict[str, Any]:
    path = prefs_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = load_prefs(cfg)
    allowed = {
        "autotrade_enabled",
        "use_testnet",
        "trade_fraction",
        "max_notional_usdt",
        "min_notional_usdt",
        "order_type",
    }
    for k, v in updates.items():
        if k not in allowed or v is None:
            continue
        if k in {"trade_fraction", "max_notional_usdt", "min_notional_usdt"}:
            current[k] = float(v)
        elif k in {"autotrade_enabled", "use_testnet"}:
            current[k] = bool(v)
        elif k == "order_type":
            current[k] = str(v).upper()
    # 安全夹紧
    current["trade_fraction"] = min(max(float(current["trade_fraction"]), 0.001), 0.25)
    current["max_notional_usdt"] = max(float(current["max_notional_usdt"]), 0.0)
    current["min_notional_usdt"] = max(float(current["min_notional_usdt"]), 0.0)
    if current["order_type"] not in {"MARKET", "LIMIT"}:
        current["order_type"] = "MARKET"
    text = (
        "# 自动交易偏好（不含密钥）。默认自动交易关闭。\n"
        + yaml.safe_dump(current, allow_unicode=True, sort_keys=False)
    )
    path.write_text(text, encoding="utf-8")
    tighten_acl(path)
    return current


def public_status(cfg: dict) -> dict[str, Any]:
    secrets = load_secrets(cfg)
    prefs = load_prefs(cfg)
    configured = has_keys(secrets)
    enabled = bool(prefs["autotrade_enabled"])
    armed = configured and enabled
    paper = cfg.get("paper") or {}
    auto = cfg.get("autotrade") or {}
    return {
        "configured": configured,
        "api_key_masked": mask_key(secrets["api_key"]) if configured else "",
        "autotrade_enabled": enabled,
        "autotrade_armed": armed,
        "use_testnet": bool(prefs["use_testnet"]),
        "trade_fraction": prefs["trade_fraction"],
        "max_notional_usdt": prefs["max_notional_usdt"],
        "min_notional_usdt": prefs["min_notional_usdt"],
        "order_type": prefs["order_type"],
        "paper_leverage": clamp_leverage(paper.get("leverage", 3)),
        "autotrade_leverage": clamp_leverage(auto.get("leverage", 3)),
        "mode_label": "已开启自动交易" if armed else "只提醒 · 不下单",
        "secrets_path": str(secrets_path(cfg)),
        "prefs_path": str(prefs_path(cfg)),
    }


# 2026-12-09：面板改杠杆——杠杆只允许 1–10 倍，面板输入与接口都夹紧。
LEVERAGE_MIN = 1
LEVERAGE_MAX = 10


def clamp_leverage(value: Any, default: int = 3) -> int:
    """把面板/接口传来的杠杆夹紧到 1–10 倍整数；非法值回退默认 3。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if n != n:  # NaN
        return default
    return int(min(LEVERAGE_MAX, max(LEVERAGE_MIN, round(n))))


def save_leverage_config(cfg_path: str | Path, paper_lev: Any = None, live_lev: Any = None) -> dict[str, int]:
    """把杠杆写回 config.yaml（手术式替换本节的 leverage: 行，保留注释与其它内容；写前备份）。

    只改 paper.leverage / autotrade.leverage 两处；返回实际写入的倍数。
    """
    path = Path(cfg_path)
    text = path.read_text(encoding="utf-8")
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    backup.write_text(text, encoding="utf-8")

    def _set_section(lines: list[str], section: str, value: int) -> list[str]:
        in_section = False
        done = False
        out: list[str] = []
        for line in lines:
            if re.match(r"^[A-Za-z_][^:]*:\s*(#.*)?$", line) and not line.startswith((" ", "\t")):
                in_section = line.split(":")[0].strip() == section
            if in_section and not done and re.match(r"^\s+leverage:\s*\S+", line):
                indent = line[: len(line) - len(line.lstrip())]
                out.append(f"{indent}leverage: {value}\n")
                done = True
                continue
            out.append(line)
        if not done:
            # 该节没有 leverage: 行，插在节标题后
            res: list[str] = []
            inserted = False
            for line in out:
                res.append(line)
                if not inserted and re.match(rf"^{section}:\s*(#.*)?$", line):
                    res.append(f"  leverage: {value}\n")
                    inserted = True
            out = res
        return out

    lines = text.splitlines(keepends=True)
    result: dict[str, int] = {}
    if paper_lev is not None:
        value = clamp_leverage(paper_lev)
        lines = _set_section(lines, "paper", value)
        result["paper_leverage"] = value
    if live_lev is not None:
        value = clamp_leverage(live_lev)
        lines = _set_section(lines, "autotrade", value)
        result["autotrade_leverage"] = value
    path.write_text("".join(lines), encoding="utf-8")
    return result
