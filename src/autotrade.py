"""按现有主推荐规则下单。默认关闭；仅在密钥有效且用户打开开关时执行。

该买 → 开多 / 现货买入；该卖 → 平多 / 现货卖出（不超过可用余额）。
不做通道上轨空单。同一已收盘 K 线同一信号不下第二单。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .activity import log_event
from .broker import BinanceBroker, BrokerError, explain_error
from .rules import Signal, is_primary, normalize_action
from .secrets_store import autotrade_armed, load_prefs, load_secrets


ROOT = Path(__file__).resolve().parent.parent
_lock = threading.Lock()


def _state_path(cfg: dict) -> Path:
    auto = cfg.get("autotrade") or {}
    path = auto.get("state_path", "var/autotrade_state.json")
    return Path(path) if Path(path).is_absolute() else (ROOT / path)


def _fill_key(sig: Signal) -> str:
    return f"{normalize_action(sig.action)}|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"


def _load_state(cfg: dict) -> dict[str, Any]:
    path = _state_path(cfg)
    if not path.is_file():
        return {"filled_keys": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"filled_keys": []}
    except (OSError, ValueError):
        return {"filled_keys": []}


def _save_state(cfg: dict, state: dict[str, Any]) -> None:
    path = _state_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = list(state.get("filled_keys") or [])
    if len(keys) > 4000:
        keys = keys[-4000:]
        state["filled_keys"] = keys
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def process_signals(cfg: dict, signals: list[Signal]) -> list[dict[str, Any]]:
    """处理本轮主推荐。开关关闭或无密钥时立即返回，不下单。"""
    if not autotrade_armed(cfg):
        return []
    secrets = load_secrets(cfg)
    prefs = load_prefs(cfg)
    broker = BinanceBroker(secrets["api_key"], secrets["api_secret"], use_testnet=bool(prefs["use_testnet"]))
    results: list[dict[str, Any]] = []
    try:
        with _lock:
            state = _load_state(cfg)
            filled = set(state.get("filled_keys") or [])
            for sig in signals:
                if not is_primary(sig):
                    continue
                if normalize_action(sig.action) not in ("该买", "该卖"):
                    continue
                if sig.price is None or float(sig.price) <= 0:
                    continue
                key = _fill_key(sig)
                if key in filled:
                    continue
                # 先占位，避免同轮或扫描重叠时重复打单
                filled.add(key)
                try:
                    row = _execute(broker, prefs, sig)
                except BrokerError as exc:
                    msg = f"{sig.action} {sig.symbol} {sig.market_cn} {sig.interval_cn} 下单失败：{explain_error(exc)}"
                    log_event(cfg, "下单失败", msg, {"symbol": sig.symbol, "market": sig.market, "interval": sig.interval})
                    results.append({"ok": False, "key": key, "message": msg})
                    continue
                except Exception as exc:  # 保底：不让一轮异常中断其余标的
                    msg = f"{sig.action} {sig.symbol} 下单出现意外错误：{exc}"
                    log_event(cfg, "下单失败", msg, {"symbol": sig.symbol})
                    results.append({"ok": False, "key": key, "message": msg})
                    continue
                log_event(cfg, "已下单", row["message"], {"symbol": sig.symbol, "market": sig.market, "order_id": row.get("order_id")})
                results.append(row)
            state["filled_keys"] = sorted(filled)
            _save_state(cfg, state)
    finally:
        broker.close()
    return results


def _execute(broker: BinanceBroker, prefs: dict, sig: Signal) -> dict[str, Any]:
    fraction = float(prefs["trade_fraction"])
    max_notional = float(prefs["max_notional_usdt"])
    min_notional = float(prefs["min_notional_usdt"])
    price = float(sig.price)
    symbol = sig.symbol
    market = sig.market

    if normalize_action(sig.action) == "该买":
        if market == "spot":
            free = broker.spot_free("USDT")
            notional = min(free * fraction, max_notional)
            if notional < min_notional:
                raise BrokerError(
                    f"可用 USDT {free:.4f}，按比例与上限计算后名义 {notional:.4f}，低于最小名义 {min_notional}，已跳过"
                )
            placed = broker.place_market(market, symbol, "BUY", quote_qty=notional)
            msg = (
                f"按规则该买，已提交现货市价买入 {symbol}，名义约 {notional:.2f} USDT"
                f"（订单 {placed.get('order_id') or '—'}）"
            )
        else:
            free = broker.futures_usdt_free()
            notional = min(free * fraction, max_notional)
            if notional < min_notional:
                raise BrokerError(
                    f"合约可用 USDT {free:.4f}，按比例与上限计算后名义 {notional:.4f}，低于最小名义 {min_notional}，已跳过"
                )
            qty = notional / price
            placed = broker.place_market(market, symbol, "BUY", quantity=qty, reduce_only=False)
            msg = (
                f"按规则该买，已提交合约市价开多 {symbol}，名义约 {notional:.2f} USDT"
                f"（订单 {placed.get('order_id') or '—'}）"
            )
        return {"ok": True, "key": _fill_key(sig), "message": msg, "order_id": placed.get("order_id")}

    # 该卖：只平多 / 卖出现货，不开空
    if market == "spot":
        base = symbol.replace("USDT", "")
        # 部分合约名如 1000PEPE，现货可能不存在；这里按交易对 baseAsset 更稳，但 spot 交易对即 symbol 去掉报价
        if symbol.endswith("USDT"):
            base = symbol[:-4]
        free = broker.spot_free(base)
        if free <= 0:
            raise BrokerError(f"现货 {base} 可用余额为 0，未开空、未下卖单")
        cap_qty = (max_notional / price) if max_notional > 0 else free
        qty = min(free, cap_qty)
        placed = broker.place_market(market, symbol, "SELL", quantity=qty)
        msg = (
            f"按规则该卖，已提交现货市价卖出 {symbol}，数量不超过可用余额"
            f"（订单 {placed.get('order_id') or '—'}）"
        )
    else:
        long_qty = broker.futures_long_qty(symbol)
        if long_qty <= 0:
            raise BrokerError("合约当前没有多头持仓，按规则不在上轨/无仓时开空，已跳过")
        cap_qty = (max_notional / price) if max_notional > 0 else long_qty
        qty = min(long_qty, cap_qty)
        placed = broker.place_market(market, symbol, "SELL", quantity=qty, reduce_only=True)
        msg = (
            f"按规则该卖，已提交合约市价平多 {symbol}"
            f"（订单 {placed.get('order_id') or '—'}）"
        )
    return {"ok": True, "key": _fill_key(sig), "message": msg, "order_id": placed.get("order_id")}
