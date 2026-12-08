"""只读持仓汇总：币安真实仓位（若已配置密钥）、纸面账本、本地测试仓位。

测试仓位只用于验证列表颜色，不会被说成用户的真实仓位。本模块不下单。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import yaml

from .secrets_store import ROOT, has_keys, load_prefs, load_secrets, secrets_path

TEST_PATH = ROOT / "var" / "test_positions.yaml"
STABLES = {"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "BFUSD", "BNFCR", "USD1"}

_lock = threading.Lock()
_cache: dict[str, Any] = {"ts": 0.0, "items": [], "error": "", "ok": False}
_refreshing = False

DEFAULT_TEST = """# 本地测试持仓：仅用于验证列表颜色（绿=开多，红=开空）。
# 这不是交易所真实仓位，也不是用户的实盘持仓。
# 配置币安 API 后将优先读取真实持仓（只读，不下单）；可将 enabled 改为 false 关闭测试仓位。
enabled: true
items:
  - symbol: BTCUSDT
    market: spot
    side: long
    qty: 0.01
    note: 本地测试（非实盘）
  - symbol: ETHUSDT
    market: futures_um
    side: short
    qty: 0.1
    note: 本地测试（非实盘）
"""


def _ensure_test_file() -> None:
    if TEST_PATH.is_file():
        return
    try:
        TEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        TEST_PATH.write_text(DEFAULT_TEST, encoding="utf-8")
    except OSError:
        pass


def load_test_positions() -> list[dict[str, Any]]:
    _ensure_test_file()
    if not TEST_PATH.is_file():
        data = yaml.safe_load(DEFAULT_TEST) or {}
    else:
        try:
            data = yaml.safe_load(TEST_PATH.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            data = yaml.safe_load(DEFAULT_TEST) or {}
    if not isinstance(data, dict) or not data.get("enabled", True):
        return []
    out = []
    for raw in data.get("items") or []:
        if not isinstance(raw, dict):
            continue
        symbol = str(raw.get("symbol") or "").upper().strip()
        side = str(raw.get("side") or "long").lower()
        if not symbol or side not in {"long", "short"}:
            continue
        market = str(raw.get("market") or "spot")
        out.append(
            {
                "symbol": symbol,
                "market": market,
                "market_cn": "合约" if "future" in market else "现货",
                "side": side,
                "qty": float(raw.get("qty") or 0),
                "entry_price": raw.get("entry_price"),
                "source": "test",
                "source_label": "测试",
                "note": str(raw.get("note") or ""),
            }
        )
    return out


def _as_pos_float(v):
    if v is None or v == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n:  # NaN
        return None
    return n


def _lookup_mark(symbol: str, market: str, ledger) -> float | None:
    if ledger is None:
        return None
    key = f"{symbol}|{market}"
    prices = getattr(ledger, "last_prices", None) or {}
    n = _as_pos_float(prices.get(key))
    if n is not None and n > 0:
        return n
    return None


def enrich_local_position(row: dict[str, Any], ledger=None) -> dict[str, Any]:
    """为纸面/测试仓补齐标记价、持仓金额、未实现盈亏、杠杆。不编造开仓价或账户杠杆。"""
    out = dict(row)
    qty = abs(float(out.get("qty") or 0))
    entry = _as_pos_float(out.get("entry_price"))
    if entry is not None and entry <= 0:
        entry = None
    mark = _as_pos_float(out.get("mark_price"))
    if mark is not None and mark <= 0:
        mark = None
    if mark is None:
        mark = _lookup_mark(str(out.get("symbol") or ""), str(out.get("market") or ""), ledger)
    notional = None
    notional_basis = None
    if mark is not None and qty:
        notional = qty * mark
        notional_basis = "mark"
    elif entry is not None and qty:
        notional = qty * entry
        notional_basis = "entry"
    pnl = None
    if mark is not None and entry is not None and qty:
        if str(out.get("side") or "long") == "short":
            pnl = (entry - mark) * qty
        else:
            pnl = (mark - entry) * qty
    source = out.get("source")
    leverage = _as_pos_float(out.get("leverage")) if out.get("leverage") not in (None, "") else None
    if source == "paper":
        # 仅显示口径（2026-12-08）：优先用这一行带来的账本持仓杠杆；没有时回退到账本/sim 配置杠杆
        # （paper.leverage，当前 3）；都没有才保留原来的 1x。不改下单倍数，不改现金扣减。
        if leverage is None and ledger is not None:
            leverage = _as_pos_float(getattr(ledger, "leverage", None))
        if leverage is None:
            leverage = 1
    elif source == "test":
        # 测试仓不占纸面现金，没有真实杠杆字段就不填写。
        leverage = None
    out["entry_price"] = entry
    out["mark_price"] = mark
    out["notional"] = None if notional is None else round(notional, 4)
    out["notional_ccy"] = "USDT"
    out["notional_basis"] = notional_basis
    out["unrealized_pnl"] = None if pnl is None else round(pnl, 4)
    out["leverage"] = None if leverage is None else int(leverage) if float(leverage) == int(leverage) else leverage
    return out


def paper_positions(ledger) -> list[dict[str, Any]]:
    if ledger is None:
        return []
    try:
        snap = ledger.snapshot()
    except Exception:
        return []
    out = []
    for pos in snap.get("positions") or []:
        qty = float(pos.get("qty") or 0)
        if qty == 0:
            continue
        side = str(pos.get("side") or "long").lower()
        if side not in {"long", "short"}:
            side = "long" if qty > 0 else "short"
        row = {
            "symbol": str(pos.get("symbol") or "").upper(),
            "market": pos.get("market") or "spot",
            "market_cn": pos.get("market_cn") or "",
            "side": side,
            "qty": abs(qty),
            "entry_price": pos.get("entry_price"),
            "mark_price": pos.get("mark_price"),
            "unrealized_pnl": pos.get("unrealized_pnl"),
            "source": "paper",
            "source_label": "纸面",
            "note": "",
        }
        # 把账本持仓记录的杠杆/保证金带到展示行（仅显示，不改下单）
        if pos.get("leverage") not in (None, ""):
            row["leverage"] = pos.get("leverage")
        if pos.get("margin_usdt") not in (None, ""):
            row["margin_usdt"] = pos.get("margin_usdt")
        out.append(enrich_local_position(row, ledger))
    return out


def _fetch_binance(cfg: dict) -> tuple[list[dict[str, Any]], str]:
    secrets = load_secrets(cfg)
    if not has_keys(secrets):
        return [], ""
    prefs = load_prefs(cfg)
    from .broker import BinanceBroker, BrokerError

    broker = BinanceBroker(secrets["api_key"], secrets["api_secret"], use_testnet=bool(prefs.get("use_testnet")), timeout=8)
    items: list[dict[str, Any]] = []
    err = ""
    try:
        try:
            items.extend(broker.list_futures_positions())
        except BrokerError as exc:
            err = f"合约持仓读取失败：{exc}"
        try:
            items.extend(broker.list_spot_positions())
        except BrokerError as exc:
            bit = f"现货余额读取失败：{exc}"
            err = (err + "；" + bit) if err else bit
    finally:
        try:
            broker.close()
        except Exception:
            pass
    return items, err


def _refresh(cfg: dict) -> None:
    global _refreshing
    try:
        items, err = _fetch_binance(cfg)
        with _lock:
            _cache["ts"] = time.time()
            _cache["items"] = items
            _cache["error"] = err
            _cache["ok"] = not err
    except Exception:
        with _lock:
            _cache["ts"] = time.time()
            _cache["error"] = "币安持仓读取失败（只读，未下单）"
            _cache["ok"] = False
    finally:
        with _lock:
            _refreshing = False


def _needed_mark_keys(ledger=None) -> set[str]:
    needed: set[str] = set()
    if ledger is not None:
        for key, pos in (getattr(ledger, "positions", None) or {}).items():
            try:
                if float((pos or {}).get("qty") or 0) != 0:
                    needed.add(str(key))
            except (TypeError, ValueError):
                continue
    for row in load_test_positions():
        sym = str((row or {}).get("symbol") or "").upper()
        mkt = str((row or {}).get("market") or "spot")
        if sym:
            needed.add(f"{sym}|{mkt}")
    return needed


def _price_from_quotes(quotes: dict, key: str, *, allow_cross_market: bool = True) -> float | None:
    """从 LIVE.quotes()['prices'] 取价。

    allow_cross_market=False 时只取精确 market 键（纸面合约禁止用现货价顶替）。
    """
    if not quotes or not key:
        return None
    candidates = [key]
    if allow_cross_market and "|" in key:
        sym, mkt = key.split("|", 1)
        # 仅非纸面展示场景才允许跨市场；合约↔现货价差可能很大
        alt = "spot" if mkt != "spot" else "futures_um"
        candidates.append(f"{sym}|{alt}")
        candidates.append(sym)
    for cand in candidates:
        rec = quotes.get(cand)
        if rec is None:
            continue
        try:
            px = float((rec or {}).get("price")) if isinstance(rec, dict) else float(rec)
        except (TypeError, ValueError):
            continue
        if px > 0:
            return px
    return None


def _quote_high_low(quotes: dict, key: str) -> tuple[float | None, float | None]:
    """取 LIVE 报价里的当日/会话 high、low（若有）。"""
    rec = (quotes or {}).get(key)
    if not isinstance(rec, dict):
        return None, None
    hi = lo = None
    try:
        if rec.get("high") is not None:
            hi = float(rec["high"])
        if rec.get("low") is not None:
            lo = float(rec["low"])
    except (TypeError, ValueError):
        return None, None
    return hi, lo


def apply_live_marks(ledger=None) -> dict[str, float]:
    """只用 LIVE 内存报价刷新纸面标记价，并顺带检查硬止损/资金费。不打 REST、不阻塞。"""
    if ledger is None:
        return {}
    from .livefeed import LIVE
    quotes = (LIVE.quotes() or {}).get("prices") or {}
    needed = _needed_mark_keys(ledger)
    prices: dict[str, float] = {}
    for key in needed:
        # 纸面合约仓：严禁现货价回退
        cross = not (isinstance(key, str) and key.endswith("|futures_um"))
        if hasattr(ledger, "positions") and key in (getattr(ledger, "positions", None) or {}):
            mkt = str((ledger.positions.get(key) or {}).get("market") or "")
            if mkt == "futures_um" or key.endswith("|futures_um"):
                cross = False
        px = _price_from_quotes(quotes, key, allow_cross_market=cross)
        if px is not None:
            prices[key] = px
    if prices:
        ledger.update_marks(prices)
    # 实时风控：硬止损 / 贴轨入场 / 资金费（有持仓或监控时才干活）
    try:
        if hasattr(ledger, "on_live_tick"):
            ledger.on_live_tick(quotes)
    except Exception:
        pass
    return prices


def refresh_local_marks(ledger=None) -> dict[str, float]:
    """用公开行情刷新纸面/测试仓标记价。不需要 API Key，不开仓、不改本金。"""
    needed = _needed_mark_keys(ledger)
    markets = sorted({(k.split("|", 1)[1] if "|" in k else "futures_um") for k in needed})
    if not markets:
        markets = ["futures_um", "spot"]
    from .livefeed import LIVE
    prices = LIVE.refresh_public_tickers(markets, needed=list(needed)) or {}
    # 内存报价里可能已有所需品种（即使这次 REST 失败），一并写回账本
    quotes = (LIVE.quotes() or {}).get("prices") or {}
    for key in needed:
        cross = not str(key).endswith("|futures_um")
        px = _price_from_quotes(quotes, key, allow_cross_market=cross)
        if px is not None:
            prices[key] = px
    for key, rec in quotes.items():
        try:
            px = float((rec or {}).get("price")) if isinstance(rec, dict) else float(rec)
        except (TypeError, ValueError):
            continue
        if px > 0:
            prices[key] = px
    if ledger is not None and prices:
        ledger.update_marks(prices)
    return prices


def refresh_now(cfg: dict, ledger=None) -> None:
    """刷新纸面标记价，并在有密钥时拉取币安只读持仓（不下单）。

    先写内存报价；REST 与币安账户读取留给调用方后台线程，避免卡住持仓抽屉。
    """
    try:
        apply_live_marks(ledger)
    except Exception:
        pass
    try:
        refresh_local_marks(ledger)
    except Exception:
        pass
    items, err = _fetch_binance(cfg)
    with _lock:
        _cache["ts"] = time.time()
        _cache["items"] = items
        _cache["error"] = err
        _cache["ok"] = not err


def position_snapshot(cfg: dict, ledger=None) -> dict[str, Any]:
    global _refreshing
    try:
        apply_live_marks(ledger)
    except Exception:
        pass
    paper = paper_positions(ledger)
    secrets_ok = has_keys(load_secrets(cfg))
    test = [] if secrets_ok else [enrich_local_position(r, ledger) for r in load_test_positions()]
    real: list[dict[str, Any]] = []
    err = ""
    if secrets_ok:
        with _lock:
            real = list(_cache["items"] or [])
            err = _cache.get("error") or ""
            stale = time.time() - float(_cache.get("ts") or 0) > 20
            if stale and not _refreshing:
                _refreshing = True
                threading.Thread(target=_refresh, args=(cfg,), daemon=True).start()
    # 同一 symbol+market：真实 > 纸面 > 测试
    merged: dict[tuple, dict] = {}
    order = [("test", test), ("paper", paper), ("binance", real)]
    for _, rows in order:
        for row in rows:
            key = (row["symbol"], row["market"])
            merged[key] = row
    items = [merged[k] for k in sorted(merged)]
    sources = sorted({r["source"] for r in items})
    real_items = [r for r in real if r.get("source") == "binance"]
    paper_items = list(paper)
    test_items = list(test)
    note = ""
    paper_book = {}
    if ledger is not None:
        try:
            snap = ledger.snapshot()
            paper_book = {
                "cash": snap.get("cash"),
                "equity": snap.get("equity"),
                "pnl": snap.get("pnl"),
                "pnl_pct": snap.get("pnl_pct"),
                "trade_count": snap.get("trade_count"),
                "updated_at": snap.get("updated_at"),
                "currency": snap.get("currency") or "USDT",
                "initial_cash": snap.get("initial_cash"),
            }
        except Exception:
            paper_book = {}
    return {
        "items": items,
        "real": real_items,
        "paper": paper_items,
        "test": test_items,
        "sources": sources,
        "has_binance_keys": secrets_ok,
        "binance_error": err,
        "test_path": str(TEST_PATH),
        "secrets_path": str(secrets_path(cfg)),
        "note": note,
        "legend": "",
        "paper_book": paper_book,
        "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


__all__ = ["position_snapshot", "load_test_positions", "refresh_now", "refresh_local_marks", "apply_live_marks"]
