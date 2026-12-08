"""币安官方 REST 交易封装。仅在自动交易开启且已有密钥时由 autotrade 调用。

本模块不打印 API Key / Secret，也不把它们写入异常消息。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any
from urllib.parse import urlencode

import requests

from .activity import redact


SPOT_LIVE = "https://api.binance.com"
FAPI_LIVE = "https://fapi.binance.com"
SPOT_TEST = "https://testnet.binance.vision"
FAPI_TEST = "https://testnet.binancefuture.com"

# 常见错误码 → 中文
ERROR_CN = {
    -1000: "未知错误",
    -1003: "请求过于频繁，已被限制",
    -1015: "下单过于频繁",
    -1021: "本机时间与交易所不同步",
    -1022: "签名无效",
    -1100: "请求参数非法",
    -1111: "数量精度不符合交易对规则",
    -2010: "下单被拒绝（余额不足、交易对限制或其他规则）",
    -2011: "撤单被拒绝",
    -2014: "API 密钥格式无效",
    -2015: "API 密钥无效、权限不足，或 IP 未加入白名单",
    -2019: "保证金不足",
    -2021: "订单无法完成",
    -2022: "reduceOnly 被拒绝（可能没有对应持仓）",
    -4015: "无效的 API 密钥或权限",
    -4061: "持仓模式不匹配（单向/双向）",
    -4164: "订单名义金额小于交易所下限",
    -4400: "交易对不可交易或权限不足",
}


class BrokerError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def explain_error(exc: Exception) -> str:
    text = redact(str(exc))
    code = getattr(exc, "code", None)
    if code in ERROR_CN:
        return f"{ERROR_CN[code]}（代码 {code}）"
    # 从消息里抓 -2015 这类
    for c, msg in ERROR_CN.items():
        if f'"{c}"' in text or f" {c} " in text or text.endswith(str(c)) or f"code={c}" in text or f": {c}" in text:
            return f"{msg}（代码 {c}）"
    if "429" in text:
        return "请求过于频繁，已被限制（HTTP 429）"
    if "401" in text or "403" in text:
        return "认证失败或权限不足（HTTP 401/403）"
    return text


def _sign(secret: str, query: str) -> str:
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


class BinanceBroker:
    def __init__(self, api_key: str, api_secret: str, use_testnet: bool = False, timeout: int = 15):
        if not api_key or not api_secret:
            raise BrokerError("尚未填写有效的 API Key 和 Secret")
        self._key = api_key
        self._secret = api_secret
        self.use_testnet = use_testnet
        self.timeout = timeout
        self.spot_base = SPOT_TEST if use_testnet else SPOT_LIVE
        self.fapi_base = FAPI_TEST if use_testnet else FAPI_LIVE
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "channel-signal/1.1 (local autotrade; official REST)",
                "X-MBX-APIKEY": api_key,
            }
        )
        self._filters: dict[tuple[str, str], dict[str, Any]] = {}

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    def _request(self, method: str, base: str, path: str, params: dict | None = None, signed: bool = False) -> Any:
        params = dict(params or {})
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params.setdefault("recvWindow", 5000)
            query = urlencode(params, doseq=True)
            params["signature"] = _sign(self._secret, query)
        try:
            resp = self.session.request(method, base + path, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise BrokerError(f"网络错误：{redact(str(exc))}") from exc
        try:
            data = resp.json()
        except ValueError:
            raise BrokerError(f"交易所返回无法解析的响应（HTTP {resp.status_code}）")
        if isinstance(data, dict) and "code" in data and data.get("code") not in (0, "0", None) and "msg" in data:
            code = data.get("code")
            try:
                code_i = int(code)
            except (TypeError, ValueError):
                code_i = None
            msg = redact(str(data.get("msg") or data))
            raise BrokerError(explain_error(BrokerError(msg, code_i)) if code_i in ERROR_CN else f"{msg}（代码 {code}）", code_i)
        if resp.status_code >= 400:
            raise BrokerError(f"HTTP {resp.status_code}：{redact(resp.text[:200])}", resp.status_code)
        return data

    def test_connection(self) -> dict[str, Any]:
        """只读校验密钥，不下单。"""
        result: dict[str, Any] = {
            "ok": False,
            "testnet": self.use_testnet,
            "spot": None,
            "futures": None,
            "message": "",
        }
        errors: list[str] = []
        try:
            acc = self._request("GET", self.spot_base, "/api/v3/account", signed=True)
            perms = acc.get("permissions") or []
            can_trade = bool(acc.get("canTrade"))
            result["spot"] = {
                "ok": True,
                "can_trade": can_trade,
                "permissions": [str(p) for p in perms][:12],
                "account_type": acc.get("accountType") or "",
            }
        except BrokerError as exc:
            errors.append("现货：" + explain_error(exc))
            result["spot"] = {"ok": False, "error": explain_error(exc)}
        try:
            acc = self._request("GET", self.fapi_base, "/fapi/v2/account", signed=True)
            can_trade = bool(acc.get("canTrade")) if "canTrade" in acc else True
            result["futures"] = {"ok": True, "can_trade": can_trade}
        except BrokerError as exc:
            errors.append("合约：" + explain_error(exc))
            result["futures"] = {"ok": False, "error": explain_error(exc)}
        result["ok"] = bool((result["spot"] and result["spot"].get("ok")) or (result["futures"] and result["futures"].get("ok")))
        if result["ok"] and not errors:
            result["message"] = "连接成功（只读校验，未下单）" + ("，当前为测试网" if self.use_testnet else "，当前为正式盘")
        elif result["ok"]:
            result["message"] = "部分成功。" + "；".join(errors)
        else:
            result["message"] = "连接失败。" + "；".join(errors) if errors else "连接失败，请检查密钥、权限与 IP 白名单。"
        return result

    def _load_filters(self, market: str, symbol: str) -> dict[str, Any]:
        key = (market, symbol)
        if key in self._filters:
            return self._filters[key]
        if market == "spot":
            info = self._request("GET", self.spot_base, "/api/v3/exchangeInfo", params={"symbol": symbol})
        else:
            info = self._request("GET", self.fapi_base, "/fapi/v1/exchangeInfo")
        symbols = info.get("symbols") or []
        meta = next((x for x in symbols if x.get("symbol") == symbol), None)
        if not meta:
            raise BrokerError(f"{symbol} 在该市场的交易对信息中不存在，可能未开通或不支持")
        parsed: dict[str, Any] = {
            "status": meta.get("status") or meta.get("contractStatus"),
            "base": meta.get("baseAsset"),
            "quote": meta.get("quoteAsset"),
            "qty_step": 0.001,
            "qty_min": 0.0,
            "qty_prec": int(meta.get("quantityPrecision") or 3),
            "price_prec": int(meta.get("pricePrecision") or 2),
            "min_notional": 5.0,
        }
        for flt in meta.get("filters") or []:
            t = flt.get("filterType")
            if t in {"LOT_SIZE", "MARKET_LOT_SIZE"}:
                parsed["qty_step"] = float(flt.get("stepSize") or parsed["qty_step"])
                parsed["qty_min"] = float(flt.get("minQty") or 0)
            if t in {"MIN_NOTIONAL", "NOTIONAL"}:
                parsed["min_notional"] = float(flt.get("minNotional") or flt.get("notional") or parsed["min_notional"])
        self._filters[key] = parsed
        return parsed

    def spot_free(self, asset: str) -> float:
        acc = self._request("GET", self.spot_base, "/api/v3/account", signed=True)
        for b in acc.get("balances") or []:
            if b.get("asset") == asset:
                return float(b.get("free") or 0)
        return 0.0

    def futures_usdt_free(self) -> float:
        data = self._request("GET", self.fapi_base, "/fapi/v2/balance", signed=True)
        for b in data or []:
            if b.get("asset") == "USDT":
                return float(b.get("availableBalance") or b.get("balance") or 0)
        return 0.0

    def futures_long_qty(self, symbol: str) -> float:
        data = self._request("GET", self.fapi_base, "/fapi/v2/positionRisk", params={"symbol": symbol}, signed=True)
        total = 0.0
        for p in data or []:
            amt = float(p.get("positionAmt") or 0)
            # 只关心多头；单向模式下正数即多
            if amt > 0:
                total += amt
        return total

    def list_futures_positions(self) -> list[dict]:
        """只读合约持仓，不下单。"""
        data = self._request("GET", self.fapi_base, "/fapi/v2/positionRisk", signed=True)
        out = []
        for p in data or []:
            amt = float(p.get("positionAmt") or 0)
            if abs(amt) < 1e-12:
                continue
            def _f(key):
                try:
                    v = float(p.get(key) or 0)
                    return v if v != 0 else None
                except (TypeError, ValueError):
                    return None
            out.append(
                {
                    "symbol": str(p.get("symbol") or "").upper(),
                    "market": "futures_um",
                    "market_cn": "合约",
                    "side": "long" if amt > 0 else "short",
                    "qty": abs(amt),
                    "entry_price": _f("entryPrice"),
                    "mark_price": _f("markPrice"),
                    "unrealized_pnl": None if p.get("unRealizedProfit") in (None, "") else float(p.get("unRealizedProfit")),
                    "leverage": p.get("leverage"),
                    "liquidation_price": _f("liquidationPrice"),
                    "notional": _f("notional"),
                    "margin_type": p.get("marginType"),
                    "position_side": p.get("positionSide"),
                    "source": "binance",
                    "source_label": "币安合约（只读，不下单）",
                    "note": "币安真实持仓，本面板仅读取、不下单",
                }
            )
        return out

    def list_spot_positions(self) -> list[dict]:
        """只读现货非稳定币余额，映射为对应 USDT 交易对的多头。不下单。"""
        stables = {"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "BFUSD", "BNFCR", "USD1"}
        acc = self._request("GET", self.spot_base, "/api/v3/account", signed=True)
        out = []
        for b in acc.get("balances") or []:
            asset = str(b.get("asset") or "").upper()
            if not asset or asset in stables:
                continue
            qty = float(b.get("free") or 0) + float(b.get("locked") or 0)
            if qty <= 0:
                continue
            out.append(
                {
                    "symbol": asset + "USDT",
                    "asset": asset,
                    "market": "spot",
                    "market_cn": "现货",
                    "side": "long",
                    "qty": qty,
                    "entry_price": None,
                    "source": "binance",
                    "source_label": "币安现货（只读，不下单）",
                    "note": "现货持有记为对应 USDT 交易对的多头，仅读取、不下单",
                }
            )
        return out

    @staticmethod
    def _round_step(qty: float, step: float) -> float:
        if step <= 0:
            return qty
        # 向下取整到步进，避免超余额
        n = int(qty / step + 1e-12)
        return n * step

    def round_qty(self, market: str, symbol: str, qty: float) -> float:
        flt = self._load_filters(market, symbol)
        qty = self._round_step(qty, float(flt["qty_step"]))
        prec = int(flt["qty_prec"])
        return float(f"{qty:.{prec}f}")

    def place_market(self, market: str, symbol: str, side: str, quantity: float | None = None, quote_qty: float | None = None, reduce_only: bool = False) -> dict[str, Any]:
        flt = self._load_filters(market, symbol)
        if flt.get("status") and str(flt["status"]) not in {"TRADING", "trading"}:
            raise BrokerError(f"{symbol} 当前不可交易（状态 {flt.get('status')}）")
        side = side.upper()
        params: dict[str, Any] = {"symbol": symbol, "side": side, "type": "MARKET"}
        if market == "spot":
            if quote_qty is not None:
                if quote_qty < float(flt["min_notional"]):
                    raise BrokerError(f"名义金额 {quote_qty:.4f} USDT 低于该交易对下限 {flt['min_notional']}")
                params["quoteOrderQty"] = f"{quote_qty:.8f}".rstrip("0").rstrip(".")
            elif quantity is not None:
                qty = self.round_qty(market, symbol, quantity)
                if qty < float(flt["qty_min"]):
                    raise BrokerError(f"数量 {qty} 低于最小下单量 {flt['qty_min']}")
                params["quantity"] = f"{qty:.8f}".rstrip("0").rstrip(".")
            else:
                raise BrokerError("现货下单缺少数量")
            data = self._request("POST", self.spot_base, "/api/v3/order", params=params, signed=True)
        else:
            if quantity is None:
                raise BrokerError("合约下单缺少数量")
            qty = self.round_qty(market, symbol, quantity)
            if qty < float(flt["qty_min"]):
                raise BrokerError(f"数量 {qty} 低于最小下单量 {flt['qty_min']}")
            params["quantity"] = f"{qty:.8f}".rstrip("0").rstrip(".")
            if reduce_only:
                params["reduceOnly"] = "true"
            data = self._request("POST", self.fapi_base, "/fapi/v1/order", params=params, signed=True)
        oid = data.get("orderId") or data.get("clientOrderId") or ""
        status = data.get("status") or ""
        return {
            "order_id": oid,
            "status": status,
            "symbol": symbol,
            "market": market,
            "side": side,
            "executed_qty": data.get("executedQty") or data.get("origQty"),
            "raw_status": status,
        }
