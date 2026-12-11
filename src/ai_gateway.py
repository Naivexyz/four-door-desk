"""本机调用各家官方模型 API。密钥只从本机 secrets.yaml 读取，默认不发起请求。

这不是桌面登录 Grok Bot / Claude 应用，也不会自动接到本机 Grok Bot 对话。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

from .secrets_store import (
    ROOT,
    clear_ai_provider,
    load_ai_config,
    public_ai_status,
    save_ai_config,
    secrets_path,
)

# 官方接入信息（2026-12 查阅各家文档，模型名可在面板改）
PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "claude",
        "name": "Anthropic Claude",
        "docs": "https://platform.claude.com/docs/en/api/messages",
        "keys_url": "https://console.anthropic.com/settings/keys",
        "auth": "anthropic",
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-opus-5-5",
        "models": [
            "claude-opus-5-5",
            "claude-sonnet-4-5",
            "claude-opus-4-5",
            "claude-3-7-sonnet-latest",
        ],
        "needs_base_url": False,
        "note": "POST /v1/messages，请求头 x-api-key 与 anthropic-version。",
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "docs": "https://platform.openai.com/docs/api-reference/chat/create",
        "keys_url": "https://platform.openai.com/api-keys",
        "auth": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-6.2-astra",
        "models": ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-5", "gpt-4.1", "o3"],
        "needs_base_url": False,
        "note": "POST /v1/chat/completions。生产环境文档示例模型为 gpt-6.2-astra。",
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "docs": "https://aistudio.google.com/api-reference/generate-content",
        "keys_url": "https://aistudio.google.com/apikey",
        "auth": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
        "models": [
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-4-hydrogen",
            "gemini-4-carbon",
            "gemini-4-neon",
        ],
        "needs_base_url": False,
        "note": "POST /v1beta/models/{model}:generateContent。推荐 gemini-2.5-flash（稳定快速）；遇 503 高峰自动重试并降级备选模型。",
    },
    {
        "id": "xai",
        "name": "xAI Grok",
        "docs": "https://docs.x.ai/developers/rest-api-reference/inference/chat-completions",
        "keys_url": "https://console.x.ai/",
        "auth": "openai",
        "base_url": "https://api.x.ai/v1",
        "default_model": "grok-4.7",
        "models": ["grok-4.7", "grok-4.6", "grok-4.5"],
        "needs_base_url": False,
        "note": "OpenAI 兼容，POST https://api.x.ai/v1/chat/completions。这是官方 API，不是桌面 Grok Bot 登录。",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "docs": "https://api-docs.deepseek.com/",
        "keys_url": "https://platform.deepseek.com/",
        "auth": "openai",
        "base_url": "https://api.deepseek.com",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner", "deepseek-flash", "deepseek-v4-pro"],
        "needs_base_url": False,
        "note": "OpenAI 兼容，POST https://api.deepseek.com/chat/completions。",
    },
    {
        "id": "custom",
        "name": "自定义 OpenAI 兼容",
        "docs": "",
        "keys_url": "",
        "auth": "openai",
        "base_url": "",
        "default_model": "",
        "models": [],
        "needs_base_url": True,
        "note": "填写兼容 OpenAI Chat Completions 的 Base URL 与模型名，例如本地或第三方网关。",
    },
]

ANTHROPIC_VERSION = "2026-10-21"
HISTORY_LIMIT = 30
REQUEST_TIMEOUT = 90


def provider_catalog() -> list[dict[str, Any]]:
    out = []
    for p in PROVIDERS:
        item = {k: v for k, v in p.items()}
        out.append(item)
    return out


def _provider(pid: str) -> dict[str, Any] | None:
    pid = (pid or "").strip().lower()
    for p in PROVIDERS:
        if p["id"] == pid:
            return p
    return None


def history_path(cfg: dict) -> Path:
    auto = cfg.get("autotrade") or {}
    path = auto.get("ai_history_path", "var/ai_history.json")
    p = Path(path) if Path(path).is_absolute() else (ROOT / path)
    return p


def load_history(cfg: dict) -> list[dict[str, Any]]:
    path = history_path(cfg)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data if isinstance(data, list) else data.get("items") or []
        return [r for r in rows if isinstance(r, dict)][-HISTORY_LIMIT:]
    except (OSError, json.JSONDecodeError, TypeError):
        return []


def _save_history(cfg: dict, rows: list[dict[str, Any]]) -> None:
    path = history_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows[-HISTORY_LIMIT:], ensure_ascii=False, indent=2), encoding="utf-8")


def _append_history(cfg: dict, item: dict[str, Any]) -> None:
    rows = load_history(cfg)
    rows.append(item)
    _save_history(cfg, rows)


def _explain_http(status: int, body: str) -> str:
    text = (body or "").strip().replace("\n", " ")
    if len(text) > 400:
        text = text[:400] + "…"
    if status in {401, 403}:
        return f"密钥无效、没有权限或未开通该模型（HTTP {status}）" + (f"：{text}" if text else "")
    if status == 429:
        return f"额度不足或请求过于频繁（HTTP 429）" + (f"：{text}" if text else "")
    if status == 400:
        return f"请求不被接口接受（HTTP 400）" + (f"：{text}" if text else "")
    if status >= 500:
        return f"对方服务暂时不可用（HTTP {status}）" + (f"：{text}" if text else "")
    return f"调用失败（HTTP {status}）" + (f"：{text}" if text else "")


def _safe_body(resp: requests.Response) -> str:
    try:
        return resp.text or ""
    except Exception:
        return ""


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "channel-signal/ai-gateway (local official API client)"})
    return s


def _normalize_openai_base(url: str) -> str:
    base = (url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")].rstrip("/")
    return base


def _openai_chat_url(base: str) -> str:
    base = _normalize_openai_base(base)
    if base.endswith("/v1"):
        return base + "/chat/completions"
    # DeepSeek 官方 base 是 https://api.deepseek.com（不含 /v1）
    return base + "/chat/completions"


def _openai_models_url(base: str) -> str:
    base = _normalize_openai_base(base)
    if base.endswith("/v1"):
        return base + "/models"
    return base + "/models"


def test_connection(cfg: dict, provider_id: str, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """用模型列表或密钥探活接口，不发送业务提示词。"""
    meta = _provider(provider_id)
    if not meta:
        return {"ok": False, "message": "未知的提供商"}
    conf = dict((load_ai_config(cfg).get("providers") or {}).get(meta["id"]) or {})
    if override:
        for k in ("api_key", "model", "base_url"):
            if override.get(k):
                conf[k] = override[k]
    key = str(conf.get("api_key") or "").strip()
    if not key:
        return {"ok": False, "message": f"尚未配置 {meta['name']} 的 API Key。请先在本机保存密钥。"}
    base = str(conf.get("base_url") or meta.get("base_url") or "").strip()
    if meta["needs_base_url"] and not base:
        return {"ok": False, "message": "自定义接口需要填写 Base URL"}
    try:
        if meta["auth"] == "anthropic":
            resp = _session().get(
                "https://api.anthropic.com/v1/models",
                headers={
                    "x-api-key": key,
                    "anthropic-version": ANTHROPIC_VERSION,
                    "content-type": "application/json",
                },
                timeout=20,
            )
        elif meta["auth"] == "gemini":
            resp = _session().get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": key},
                params={"key": key, "pageSize": 1},
                timeout=20,
            )
        else:
            if not base:
                return {"ok": False, "message": "缺少 Base URL"}
            resp = _session().get(
                _openai_models_url(base),
                headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
                timeout=20,
            )
    except requests.Timeout:
        return {"ok": False, "message": "连接超时，请检查网络或 Base URL"}
    except requests.RequestException as exc:
        return {"ok": False, "message": f"无法连到官方接口：{exc.__class__.__name__}"}
    if resp.status_code >= 400:
        return {"ok": False, "message": _explain_http(resp.status_code, _safe_body(resp))}
    return {"ok": True, "message": f"{meta['name']} 连接成功（已访问官方模型列表/探活接口，未发送业务提示）。"}


def _extract_openai_text(data: dict) -> str:
    choices = data.get("choices") or []
    if choices:
        msg = (choices[0] or {}).get("message") or {}
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and block.get("text"):
                    parts.append(str(block["text"]))
                elif isinstance(block, str):
                    parts.append(block)
            if parts:
                return "\n".join(parts)
    if data.get("output_text"):
        return str(data["output_text"])
    return ""


def _extract_claude_text(data: dict) -> str:
    bits = []
    for block in data.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            bits.append(str(block.get("text") or ""))
    return "\n".join(bits).strip()


def _extract_gemini_text(data: dict) -> str:
    bits = []
    for cand in data.get("candidates") or []:
        content = (cand or {}).get("content") or {}
        for part in content.get("parts") or []:
            if isinstance(part, dict) and part.get("text"):
                bits.append(str(part["text"]))
    return "\n".join(bits).strip()


def complete(cfg: dict, provider_id: str, prompt: str, chart_context: str | None = None) -> dict[str, Any]:
    meta = _provider(provider_id)
    if not meta:
        return {"ok": False, "message": "未知的提供商", "text": ""}
    conf = dict((load_ai_config(cfg).get("providers") or {}).get(meta["id"]) or {})
    key = str(conf.get("api_key") or "").strip()
    if not key:
        return {
            "ok": False,
            "message": f"尚未配置 {meta['name']} 的 API Key。请先在「AI 接入」里保存密钥后再查询。没有密钥时，通道和信号仍可使用币安公开行情。",
            "text": "",
        }
    model = str(conf.get("model") or meta.get("default_model") or "").strip()
    base = str(conf.get("base_url") or meta.get("base_url") or "").strip()
    if meta["needs_base_url"] and not base:
        return {"ok": False, "message": "自定义接口需要填写 Base URL", "text": ""}
    if not model:
        return {"ok": False, "message": "请填写要调用的模型名", "text": ""}
    user_text = (prompt or "").strip()
    if not user_text:
        return {"ok": False, "message": "请输入提示词", "text": ""}
    if chart_context:
        user_text = user_text + "\n\n" + chart_context.strip()

    t0 = time.time()
    try:
        if meta["auth"] == "anthropic":
            resp = _session().post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": key,
                    "anthropic-version": ANTHROPIC_VERSION,
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 2048,
                    "messages": [{"role": "user", "content": user_text}],
                },
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code >= 400:
                return {"ok": False, "message": _explain_http(resp.status_code, _safe_body(resp)), "text": ""}
            text = _extract_claude_text(resp.json())
        elif meta["auth"] == "gemini":
            # 2026-12-11：Gemini 高峰期容易 503 (high demand)，支持自动退避重试 + 备选稳定模型无缝降级
            fallbacks = [m for m in ("gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.5-pro") if m != model]
            candidates = [model] + fallbacks
            sess = _session()
            last_resp = None
            used_model = model
            for idx_m, cand in enumerate(candidates):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{cand}:generateContent"
                tries = 2 if idx_m == 0 else 1
                for attempt in range(tries):
                    resp = sess.post(
                        url,
                        headers={"x-goog-api-key": key, "content-type": "application/json"},
                        params={"key": key},
                        json={"contents": [{"role": "user", "parts": [{"text": user_text}]}]},
                        timeout=REQUEST_TIMEOUT,
                    )
                    last_resp = resp
                    if resp.status_code < 400:
                        used_model = cand
                        break
                    if resp.status_code in (429, 503, 500) and attempt + 1 < tries:
                        time.sleep(1.5)
                        continue
                    break
                if last_resp is not None and last_resp.status_code < 400:
                    break
                if last_resp is not None and last_resp.status_code in (401, 403):
                    break
            assert last_resp is not None
            if last_resp.status_code >= 400:
                return {"ok": False, "message": _explain_http(last_resp.status_code, _safe_body(last_resp)), "text": ""}
            model = used_model
            data = last_resp.json()
            feedback = (data.get("promptFeedback") or {}).get("blockReason")
            if feedback:
                return {"ok": False, "message": f"提示被安全策略拦截（{feedback}）", "text": ""}
            text = _extract_gemini_text(data)
        else:
            if not base:
                return {"ok": False, "message": "缺少 Base URL", "text": ""}
            resp = _session().post(
                _openai_chat_url(base),
                headers={"Authorization": f"Bearer {key}", "content-type": "application/json"},
                json={"model": model, "messages": [{"role": "user", "content": user_text}]},
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code >= 400:
                return {"ok": False, "message": _explain_http(resp.status_code, _safe_body(resp)), "text": ""}
            text = _extract_openai_text(resp.json())
    except requests.Timeout:
        return {"ok": False, "message": "等待模型回复超时", "text": ""}
    except requests.RequestException as exc:
        return {"ok": False, "message": f"无法连到官方接口：{exc.__class__.__name__}", "text": ""}
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "message": "对方返回的内容无法解析", "text": ""}

    if not (text or "").strip():
        return {"ok": False, "message": "模型没有返回可显示的文本", "text": ""}
    elapsed_ms = int((time.time() - t0) * 1000)
    record = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "provider": meta["id"],
        "provider_name": meta["name"],
        "model": model,
        "prompt": prompt.strip(),
        "text": text.strip(),
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "used_chart_context": bool(chart_context),
    }
    _append_history(cfg, record)
    return {"ok": True, "message": "完成", "text": text.strip(), "record": record}


def build_chart_context(payload: dict[str, Any] | None) -> str | None:
    if not payload:
        return None
    symbol = payload.get("symbol") or ""
    market = payload.get("market_cn") or payload.get("market") or ""
    interval = payload.get("interval_cn") or payload.get("interval") or ""
    price = payload.get("price") or payload.get("live_price")
    bars = payload.get("candles") or []
    lines = [
        "【用户选择附加的当前图表上下文，仅作参考】",
        f"标的：{symbol} {market} {interval}",
    ]
    if price is not None:
        lines.append(f"最新价：{price}")
    if bars:
        tail = bars[-20:]
        compact = []
        for b in tail:
            compact.append(
                f"{b.get('time')} O:{b.get('open')} H:{b.get('high')} L:{b.get('low')} C:{b.get('close')}"
            )
        lines.append("最近K线（最多20根，可能含未收盘当前棒）：")
        lines.extend(compact)
    text = "\n".join(lines).strip()
    return text or None


__all__ = [
    "PROVIDERS",
    "provider_catalog",
    "test_connection",
    "complete",
    "load_history",
    "build_chart_context",
    "public_ai_status",
    "save_ai_config",
    "clear_ai_provider",
    "secrets_path",
]
