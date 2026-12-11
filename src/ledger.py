"""本地纸面账本：信号/结构仍看已收盘 K 线，成交价用下单当时的实时价。

同一根已收盘 K 线、同一信号只在真正成交时记 filled_keys。
开仓失败（现金不足等）不烧信号；现金回来后须重新校验结构/贴轨/现价才开仓。
合约纸面仓只使用合约行情，禁止现货价回退。绝不向交易所下单。
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from .paper_filters import round_qty_for_paper, validate_order_notional
from .rules import Signal, normalize_action
from .paper_sim import (
    ALLOW_REVERSE_SHORT,
    HALF_WIDTH_K,
    MAX_STOP_LOSS_PCT,
    REPORT_AT,
    STOP_ATR_MULT,
    plan as plan_paper_sim,
    plan_four_door,
    plan_rwa_rsi2,
    seed_four_door_baseline,
    sim_snapshot_fields,
    four_door_listed_keys,
    historical_fd_fund_skip_keys,
    is_fd_fund_skip_note,
)


# 2026-12-09 店小二：进程每次启动后的第一轮扫描，把当时已挂着的四道门机会记为已用，本轮不开。
# 只放进程内存：重启后自动回到「首轮」，账本重载（每轮扫描都会重新 load）不影响。
_FD_PROCESS_STATE: dict[str, bool] = {"startup_baseline_done": False}


ROOT = Path(__file__).resolve().parent.parent

# 币安 USDT-M Regular/VIP0：Maker 0.02% / Taker 0.05%
DEFAULT_TAKER_FEE = 0.0005
DEFAULT_MAKER_FEE = 0.0002
DEFAULT_SLIPPAGE_BPS = 5.0
DEFAULT_FUNDING = 0.0001  # 0.01% / 8h 默认 interest


def _now(tz_name: str) -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S")


def _pos_key(symbol: str, market: str) -> str:
    return f"{symbol}|{market}"


def _fill_key(sig: Signal) -> str:
    return f"{normalize_action(sig.action)}|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"


def _strategy_explain(sig: Signal) -> str:
    parts: list[str] = []
    conf = (sig.extras or {}).get("confluence") if isinstance(getattr(sig, "extras", None), dict) else {}
    if not isinstance(conf, dict):
        conf = {}
    if conf.get("active") or conf.get("summary") or conf.get("label"):
        head = str(conf.get("summary") or "").strip()
        if not head:
            head = " ".join(x for x in (conf.get("label") or "多策略共振", conf.get("tally") or "") if x).strip()
        if head:
            parts.append(head)
    for raw in list(getattr(sig, "reasons", None) or []):
        s = str(raw or "").strip().rstrip("；;").strip()
        if not s or s.endswith(("：", ":")):
            continue
        if s not in parts:
            parts.append(s)
    return "；".join(parts)


def _trade_note(sig: Signal, outcome: str) -> str:
    why = _strategy_explain(sig)
    return f"{why}。{outcome}" if why else outcome


def _live_quote_price(symbol: str, market: str) -> float | None:
    """下单瞬间取价。合约严禁现货回退。"""
    try:
        from .livefeed import LIVE
        from .positions import _price_from_quotes
    except Exception:
        return None
    try:
        quotes = (LIVE.quotes() or {}).get("prices") or {}
    except Exception:
        return None
    key = _pos_key(symbol, market)
    cross = market != "futures_um"
    return _price_from_quotes(quotes, key, allow_cross_market=cross)


_funding_cache: dict[str, float] = {}
_funding_cache_ts = 0.0
_funding_lock = threading.Lock()


def _fetch_funding_rates() -> dict[str, float]:
    """公开 premiumIndex：lastFundingRate。失败则空 dict。"""
    global _funding_cache_ts, _funding_cache
    now = time.time()
    with _funding_lock:
        if _funding_cache and now - _funding_cache_ts < 300:
            return dict(_funding_cache)
    urls = (
        "https://fapi.binance.com/fapi/v1/premiumIndex",
        "https://fapi1.binance.com/fapi/v1/premiumIndex",
    )
    out: dict[str, float] = {}
    for url in urls:
        try:
            r = requests.get(url, timeout=8, headers={"User-Agent": "channel-signal/paper-funding"})
            if r.status_code != 200:
                continue
            data = r.json()
            if isinstance(data, dict):
                data = [data]
            for row in data or []:
                sym = str(row.get("symbol") or "").upper()
                try:
                    rate = float(row.get("lastFundingRate"))
                except (TypeError, ValueError):
                    continue
                if sym:
                    out[sym] = rate
            if out:
                break
        except Exception:
            continue
    with _funding_lock:
        if out:
            _funding_cache = out
            _funding_cache_ts = now
            return dict(out)
        return dict(_funding_cache)


def _funding_slot_utc(dt: datetime | None = None) -> str:
    """最近一个已到点的资金费结算槽（UTC 00/08/16）。"""
    now = dt or datetime.now(timezone.utc)
    hour = (now.hour // 8) * 8
    slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return slot.strftime("%Y-%m-%dT%H:00:00Z")


def _filled_trades(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """实际成交（qty>0 且非跳过）。只读，不修改传入列表。"""
    out = []
    for t in trades:
        if not isinstance(t, dict) or t.get("skipped"):
            continue
        if "跳过" in str(t.get("kind") or ""):
            continue
        try:
            if float(t.get("qty") or 0) > 0:
                out.append(t)
        except (TypeError, ValueError):
            continue
    return out


class PaperLedger:
    def __init__(self, cfg: dict):
        paper = cfg.get("paper") or {}
        self.cfg = cfg
        self.tz_name = cfg.get("timezone", "Asia/Shanghai")
        self.initial_cash = float(paper.get("initial_cash", 10000))
        self.currency = str(paper.get("currency", "USDT"))
        self.trade_fraction = float(paper.get("trade_fraction", 0.05))
        self.auto_fill = bool(paper.get("auto_fill", True))
        self.entry_mode = str(paper.get("entry_mode", "channel") or "channel").lower()
        self.rwa_rsi2_enabled = bool(paper.get("rwa_rsi2_enabled", True))
        self.order_margin_usdt = float(paper["order_margin_usdt"]) if paper.get("order_margin_usdt") is not None else None
        self.leverage = float(paper["leverage"]) if paper.get("leverage") is not None else None
        # 2026-12-09：align_with_live=true 时单笔保证金改写为实盘上限/实盘杠杆
        # （50U / autotrade.leverage，默认 3 → ≈ 16.67U；改 5X 则为 10U）；
        # 默认 false，不静默改变正在跑的纸面规模（仍是 500U×paper.leverage）。
        self.align_with_live = bool(paper.get("align_with_live", False))
        if self.align_with_live:
            at = cfg.get("autotrade") or {}
            live_cap = float(at.get("max_notional_usdt", 50) or 50)
            live_lev = float(at.get("leverage", 0) or 0) or float(self.leverage or 3)
            self.order_margin_usdt = live_cap / live_lev
        self.four_door_baseline_at: str | None = None
        self.taker_fee_rate = float(paper.get("taker_fee_rate", DEFAULT_TAKER_FEE))
        self.maker_fee_rate = float(paper.get("maker_fee_rate", DEFAULT_MAKER_FEE))
        self.slippage_bps = float(paper.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
        self.funding_rate_default = float(paper.get("funding_rate_default", DEFAULT_FUNDING))
        self.funding_interval_hours = float(paper.get("funding_interval_hours", 8))
        path = paper.get("ledger_path", "var/paper_ledger.json")
        self.path = Path(path) if Path(path).is_absolute() else (ROOT / path)
        self.cash = self.initial_cash
        self.positions: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.filled_keys: set[str] = set()
        self.equity_curve: list[dict[str, Any]] = []
        self.peak_equity = self.initial_cash
        self.max_drawdown = 0.0
        self.last_prices: dict[str, float] = {}
        self.reset_at: str | None = None
        self.updated_at: str | None = None
        self.near_rail_atr = float((cfg.get("buy") or {}).get("near_rail_atr", 0.4))
        self.sim_running = False
        self.sim_started_at: str | None = None
        self.sim_report_at = REPORT_AT
        self.allow_reverse_short = bool(ALLOW_REVERSE_SHORT)
        # 标的级状态：不随仓位删除而丢失
        self.symbol_blocks: dict[str, dict[str, Any]] = {}
        # 最近扫描得到的震荡轨监控，供实时贴轨入场
        self.rail_watch: dict[str, dict[str, Any]] = {}
        self.last_funding_slot: str | None = None
        self.fees_paid = 0.0
        self.funding_paid = 0.0
        self._risk_lock = threading.Lock()
        # 四道门已出现/已作废的信号 K（持久化到账本 fd_seen_keys；与 filled_keys 合并判断）
        self.fd_seen_keys: set[str] = set()

    @classmethod
    def load(cls, cfg: dict) -> "PaperLedger":
        book = cls(cfg)
        if book.path.is_file():
            try:
                data = json.loads(book.path.read_text(encoding="utf-8"))
                book.cash = float(data.get("cash", book.initial_cash))
                stored_initial = float(data.get("initial_cash", book.initial_cash))
                if data.get("trades") or data.get("positions"):
                    book.initial_cash = stored_initial
                book.positions = {k: dict(v) for k, v in (data.get("positions") or {}).items()}
                book.trades = list(data.get("trades") or [])
                book.filled_keys = set(data.get("filled_keys") or [])
                book.fd_seen_keys = set(data.get("fd_seen_keys") or [])
                book.equity_curve = list(data.get("equity_curve") or [])
                book.peak_equity = float(data.get("peak_equity", book.initial_cash))
                book.max_drawdown = float(data.get("max_drawdown", 0.0))
                book.last_prices = {k: float(v) for k, v in (data.get("last_prices") or {}).items()}
                book.reset_at = data.get("reset_at")
                book.updated_at = data.get("updated_at")
                book.symbol_blocks = {k: dict(v) for k, v in (data.get("symbol_blocks") or {}).items()}
                book.rail_watch = {k: dict(v) for k, v in (data.get("rail_watch") or {}).items()}
                book.last_funding_slot = data.get("last_funding_slot")
                book.fees_paid = float(data.get("fees_paid") or 0.0)
                book.funding_paid = float(data.get("funding_paid") or 0.0)
                sim = data.get("sim") or {}
                if isinstance(sim, dict):
                    book.sim_running = bool(sim.get("running", book.sim_running))
                    book.sim_started_at = sim.get("started_at") or book.sim_started_at
                    book.sim_report_at = sim.get("report_at") or book.sim_report_at
                    book.four_door_baseline_at = sim.get("four_door_baseline_at") or book.four_door_baseline_at
                    book.allow_reverse_short = bool(ALLOW_REVERSE_SHORT)
            except (OSError, ValueError, TypeError):
                pass
        # 历史里四道门因资金/保证金不足跳过的信号 K 也算已用（重启后不补开）
        try:
            book.fd_seen_keys |= historical_fd_fund_skip_keys(book.trades)
        except Exception:
            pass
        return book

    def is_block_new_long(self, pos_key: str) -> bool:
        blk = self.symbol_blocks.get(pos_key) or {}
        return bool(blk.get("block_new_long"))

    def set_block_new_long(self, pos_key: str, reason: str) -> None:
        self.symbol_blocks[pos_key] = {
            "block_new_long": True,
            "reason": reason,
            "since": _now(self.tz_name),
        }

    def clear_block_new_long(self, pos_key: str) -> None:
        blk = self.symbol_blocks.get(pos_key)
        if not blk:
            return
        blk = dict(blk)
        blk["block_new_long"] = False
        blk["cleared_at"] = _now(self.tz_name)
        self.symbol_blocks[pos_key] = blk

    def update_rail_watch(self, pos_key: str, watch: dict[str, Any]) -> None:
        self.rail_watch[pos_key] = dict(watch)

    def _mark(self, pos: dict[str, Any], key: str) -> float:
        entry = float(pos.get("entry_price") or 0)
        px = self.last_prices.get(key)
        return float(entry if px is None else px)

    def _slippage_mult(self, is_buy: bool) -> float:
        bps = max(0.0, float(self.slippage_bps))
        slip = bps / 10000.0
        return (1.0 + slip) if is_buy else (1.0 - slip)

    def _apply_slippage(self, raw: float, *, is_buy: bool) -> float:
        return float(raw) * self._slippage_mult(is_buy)

    def _fee(self, notional: float) -> float:
        return abs(float(notional)) * float(self.taker_fee_rate)

    def _fill_price(self, sig: Signal, *, is_buy: bool, override: float | None = None) -> float:
        """开/平仓成交价：优先 override（止损价），其次 LIVE 实时价，再账本标记，最后收盘价；再加滑点。"""
        key = _pos_key(sig.symbol, sig.market)
        raw = None
        if override is not None and float(override) > 0:
            raw = float(override)
        if raw is None:
            live = _live_quote_price(sig.symbol, sig.market)
            if live is not None and live > 0:
                self.last_prices[key] = float(live)
                raw = float(live)
        if raw is None:
            cached = self.last_prices.get(key)
            if cached is not None and float(cached) > 0:
                raw = float(cached)
        if raw is None:
            raw = float(sig.price)
        return self._apply_slippage(raw, is_buy=is_buy)

    def _unrealized(self, pos: dict[str, Any], key: str) -> float:
        qty = float(pos.get("qty") or 0)
        if qty <= 0:
            return 0.0
        entry = float(pos.get("entry_price") or 0)
        mark = self._mark(pos, key)
        if str(pos.get("side") or "long") == "short":
            return (entry - mark) * qty
        return (mark - entry) * qty

    def equity(self) -> float:
        total = float(self.cash)
        for key, pos in self.positions.items():
            qty = float(pos.get("qty") or 0)
            if qty <= 0:
                continue
            entry = float(pos.get("entry_price") or 0)
            mark = self._mark(pos, key)
            if str(pos.get("side") or "long") == "short":
                total += qty * entry + (entry - mark) * qty
            else:
                total += qty * mark
        return total

    def drawdown_pct(self) -> float:
        eq = self.equity()
        peak = max(self.peak_equity, eq, 0.0)
        if peak <= 0:
            return 0.0
        return max(0.0, (peak - eq) / peak)

    def _touch_equity(self, now: str) -> None:
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        dd = self.drawdown_pct()
        if dd > self.max_drawdown:
            self.max_drawdown = dd
        point = {"time": now, "equity": round(eq, 4)}
        if self.equity_curve and self.equity_curve[-1].get("time") == now:
            self.equity_curve[-1] = point
        else:
            self.equity_curve.append(point)
        if len(self.equity_curve) > 2000:
            self.equity_curve = self.equity_curve[-2000:]

    def update_marks(self, prices: dict[str, float]) -> None:
        if not prices:
            return
        now = _now(self.tz_name)
        self.last_prices.update({k: float(v) for k, v in prices.items() if v is not None})
        self.updated_at = now
        self._touch_equity(now)

    def on_live_tick(self, quotes: dict | None = None) -> list[dict[str, Any]]:
        """状态轮询/持仓刷新时调用：资金费 + 硬止损 + 实时贴轨入场。"""
        if not self._risk_lock.acquire(blocking=False):
            return []
        try:
            rows: list[dict[str, Any]] = []
            self._closed_this_tick = set()
            # 2026-12-08 店小二：模拟交易先关掉。paper.auto_fill=false 时纸面账本冻结：
            # 实时贴轨不开新仓、实时硬止损不平仓、不记资金费；已有持仓原样保留（不平仓、不重置）。
            # 行情 / K 线 / 信号展示不受影响。
            if not getattr(self, "auto_fill", True):
                return []
            rows.extend(self.apply_funding_if_due())
            rows.extend(self.check_hard_stops_live(quotes))
            rows.extend(self.check_rail_entries_live(quotes))
            if rows:
                self.updated_at = _now(self.tz_name)
                self._touch_equity(self.updated_at)
                self.save()
            return rows
        finally:
            self._closed_this_tick = set()
            self._risk_lock.release()

    def apply_funding_if_due(self) -> list[dict[str, Any]]:
        # 2026-12-08 店小二：模拟交易关掉。paper.auto_fill=false 时纸面资金费记账也不执行（纸面账本冻结）。
        if not getattr(self, "auto_fill", True):
            return []
        if not self.positions:
            return []
        slot = _funding_slot_utc()
        if self.last_funding_slot == slot:
            return []
        # 仅在结算点之后、且本槽未结算时收取；启动时若从未结算，记当前槽避免回溯狂收
        if self.last_funding_slot is None:
            self.last_funding_slot = slot
            return []
        rates = _fetch_funding_rates()
        now = _now(self.tz_name)
        rows: list[dict[str, Any]] = []
        for key, pos in list(self.positions.items()):
            qty = float(pos.get("qty") or 0)
            if qty <= 0:
                continue
            mark = self._mark(pos, key)
            if mark <= 0:
                continue
            notional = qty * mark
            sym = str(pos.get("symbol") or key.split("|", 1)[0]).upper()
            rate = rates.get(sym)
            if rate is None:
                rate = float(self.funding_rate_default)
            side = str(pos.get("side") or "long")
            # 正费率：多付空收 → 多头现金减少
            signed = rate if side == "long" else -rate
            pay = notional * signed
            self.cash = float(self.cash) - pay
            self.funding_paid = float(self.funding_paid) + pay
            row = {
                "id": f"funding|{key}|{slot}",
                "kind": "资金费",
                "paper": True,
                "sim": True,
                "symbol": sym,
                "market": pos.get("market"),
                "market_cn": pos.get("market_cn"),
                "price": mark,
                "qty": qty,
                "notional": notional,
                "pnl": -pay,
                "fee": 0.0,
                "funding": pay,
                "funding_rate": rate,
                "recorded_at": now,
                "note": f"纸面资金费结算 {slot} rate={rate:.6%} side={side}",
            }
            self.trades.append(row)
            rows.append(row)
        self.last_funding_slot = slot
        return rows

    def _stop_price(self, pos: dict[str, Any]) -> float | None:
        """实时硬止损价：距离 = max(区宽半宽, 1×入场时刻 ATR)，封顶入场价 10%。

        与 paper_sim._stop_distance 同口径（canonical 定义见 paper_sim，
        本函数只复用公式、不反向 import 该函数）。
        无 entry_atr（改动前已开的老仓）回退仅区宽半宽。
        """
        entry = float(pos.get("entry_price") or 0)
        width = float(pos.get("entry_width") or 0)
        if entry <= 0 or width <= 0:
            return None
        atr = float(pos.get("entry_atr") or 0) or None
        half = HALF_WIDTH_K * width
        atr_part = STOP_ATR_MULT * atr if atr else 0.0
        dist = min(max(half, atr_part), entry * MAX_STOP_LOSS_PCT)
        if str(pos.get("side") or "long") == "short":
            return entry + dist
        return entry - dist

    def check_hard_stops_live(self, quotes: dict | None = None) -> list[dict[str, Any]]:
        """用实时标记价判断硬止损；成交价=止损价±滑点。

        不用 miniTicker 的 24h high/low，也不用已收盘 K 线缓存高低：
        入场前影线 / 同根入场棒会导致现价仍完好时假平。
        """
        # 2026-12-08 店小二：模拟交易关掉。paper.auto_fill=false 时实时硬止损平仓也不执行（纸面账本冻结）。
        if not getattr(self, "auto_fill", True):
            return []
        from .positions import _price_from_quotes

        quotes = quotes or {}
        now = _now(self.tz_name)
        rows: list[dict[str, Any]] = []
        closed = getattr(self, "_closed_this_tick", None)
        if closed is None:
            closed = set()
            self._closed_this_tick = closed
        for key, pos in list(self.positions.items()):
            stop = self._stop_price(pos)
            if stop is None:
                continue
            side = str(pos.get("side") or "long")
            mark = self._mark(pos, key)
            live = (
                _price_from_quotes(quotes, key, allow_cross_market=False)
                if key.endswith("|futures_um")
                else _price_from_quotes(quotes, key)
            )
            if live is not None and live > 0:
                mark = float(live)
                self.last_prices[key] = mark
            hit = False
            if mark > 0:
                if side == "long" and mark <= stop:
                    hit = True
                elif side == "short" and mark >= stop:
                    hit = True
            if not hit:
                continue
            fill_key = f"sim|hard_stop|{key}|{now}"
            if fill_key in self.filled_keys:
                continue
            sig = Signal(
                action="该卖" if side == "long" else "该买",
                symbol=str(pos.get("symbol") or key.split("|")[0]),
                market=str(pos.get("market") or "futures_um"),
                interval=str(pos.get("entry_interval") or "1h"),
                price=float(stop),
                bar_time=str(pos.get("pending_bar") or now),
                reasons=["硬止损：实时浮亏超过约半个宽度"],
            )
            if side == "long":
                row = self._close_long(
                    sig, now, pos, price_override=stop, note_override="硬止损（实时）：浮亏达止损距离或入场价10%上限。纸面已平多"
                )
                row["kind"] = "卖出"
            else:
                row = self._close_short(
                    sig, now, pos, price_override=stop, note_override="硬止损（实时）：浮亏达止损距离或入场价10%上限。纸面已平空"
                )
                row["kind"] = "平空"
            row["sim"] = True
            row["stop_price"] = stop
            self.filled_keys.add(fill_key)
            self.trades.append(row)
            rows.append(row)
            closed.add(key)
        return rows

    def check_rail_entries_live(self, quotes: dict | None = None) -> list[dict[str, Any]]:
        """扫描缓存的震荡轨：现价仍贴轨则立刻按现价开仓（不再等下一轮收盘事后补单）。"""
        # 2026-12-08 店小二：paper.auto_fill=false 时纸面冻结（on_live_tick 已整体跳过），此处再兜底。
        if not getattr(self, "auto_fill", True):
            return []
        # 四道门模式：禁止旧通道「贴轨实时开仓」
        if str(getattr(self, "entry_mode", "") or "").lower() == "four_door":
            return []
        from .positions import _price_from_quotes
        from .paper_sim import _near_level, _num

        quotes = quotes or {}
        now = _now(self.tz_name)
        rows: list[dict[str, Any]] = []
        near_k = float(self.near_rail_atr or 0.4)
        closed_tick = getattr(self, "_closed_this_tick", None) or set()
        for key, watch in list(self.rail_watch.items()):
            if key in self.positions:
                continue
            if key in closed_tick:
                # 同一轮刚硬止损平掉的标的，不立刻贴轨重开
                continue
            if str(watch.get("regime") or "") != "range":
                continue
            if self.is_block_new_long(key) and watch.get("side_hint") == "long":
                continue
            live = _price_from_quotes(
                quotes,
                key,
                allow_cross_market=not key.endswith("|futures_um"),
            )
            if live is None or live <= 0:
                live = self.last_prices.get(key)
            if live is None or float(live) <= 0:
                continue
            live = float(live)
            self.last_prices[key] = live
            lower = _num(watch.get("lower"))
            upper = _num(watch.get("upper"))
            width = _num(watch.get("width"))
            atr = _num(watch.get("atr"))
            side_hint = str(watch.get("side_hint") or "")
            # 过期：超过 2 个周期不再用旧轨
            interval = str(watch.get("interval") or "1h")
            max_age = {"15m": 1800, "1h": 7200, "4h": 28800, "1d": 172800}.get(interval, 7200)
            try:
                watched_at = float(watch.get("watched_ts") or 0)
            except (TypeError, ValueError):
                watched_at = 0.0
            if watched_at and time.time() - watched_at > max_age:
                continue

            want_long = side_hint == "long" or (
                not side_hint and _near_level(lower, live, live, live, atr, near_k, width)
            )
            want_short = side_hint == "short" or (
                not side_hint and _near_level(upper, live, live, live, atr, near_k, width)
            )
            if want_long and _near_level(lower, live, live, live, atr, near_k, width):
                if self.is_block_new_long(key):
                    continue
                sig = Signal(
                    action="该买",
                    symbol=str(watch.get("symbol") or key.split("|")[0]),
                    market=str(watch.get("market") or "futures_um"),
                    interval=interval,
                    price=live,
                    bar_time=str(watch.get("bar_time") or now),
                    reasons=[f"{watch.get('name') or '箱体/通道'}下沿实时贴轨开多"],
                    extras={
                        "sim_entry_width": width,
                        "sim_entry_structure": watch.get("kind"),
                        "sim_entry_slope": watch.get("slope_kind"),
                        "sim_entry_regime": "range",
                    },
                )
                # 实时入场专用 fill_key，避免与扫描键冲突；仍要求现价有效
                fk = f"sim|rail_long|{key}|{watch.get('bar_time')}|{int(live * 1e6)}"
                # 同一根 bar 只允许一次实时贴轨开多
                bar_fk = f"sim|rail_long|{key}|{watch.get('bar_time')}"
                if bar_fk in self.filled_keys:
                    continue
                row = self._open_position(sig, now, side="long")
                if row.get("kind") == "买入":
                    pos = self.positions.get(key)
                    if pos:
                        pos["entry_width"] = width
                        pos["entry_structure"] = watch.get("kind")
                        pos["entry_slope"] = watch.get("slope_kind")
                        pos["entry_regime"] = "range"
                    row["note"] = f"{watch.get('name') or '结构'}下沿实时贴轨开多（现价仍在轨）。纸面已开多"
                    row["sim"] = True
                    self.filled_keys.add(bar_fk)
                    self.filled_keys.add(fk)
                    self.trades.append(row)
                    rows.append(row)
                    # 开仓后清掉该侧 hint，避免连开
                    watch = dict(watch)
                    watch["side_hint"] = ""
                    self.rail_watch[key] = watch
                # 现金不足等：不烧 filled_keys
                continue

            if want_short and ALLOW_REVERSE_SHORT and _near_level(upper, live, live, live, atr, near_k, width):
                sig = Signal(
                    action="该卖",
                    symbol=str(watch.get("symbol") or key.split("|")[0]),
                    market=str(watch.get("market") or "futures_um"),
                    interval=interval,
                    price=live,
                    bar_time=str(watch.get("bar_time") or now),
                    reasons=[f"{watch.get('name') or '箱体/通道'}上沿实时贴轨开空"],
                    extras={
                        "sim_entry_width": width,
                        "sim_entry_structure": watch.get("kind"),
                        "sim_entry_slope": watch.get("slope_kind"),
                        "sim_entry_regime": "range",
                    },
                )
                bar_fk = f"sim|rail_short|{key}|{watch.get('bar_time')}"
                if bar_fk in self.filled_keys:
                    continue
                row = self._open_position(sig, now, side="short")
                if row.get("kind") == "开空":
                    pos = self.positions.get(key)
                    if pos:
                        pos["entry_width"] = width
                        pos["entry_structure"] = watch.get("kind")
                        pos["entry_slope"] = watch.get("slope_kind")
                        pos["entry_regime"] = "range"
                    row["note"] = f"{watch.get('name') or '结构'}上沿实时贴轨开空（现价仍在轨）。纸面已开空"
                    row["sim"] = True
                    self.filled_keys.add(bar_fk)
                    self.trades.append(row)
                    rows.append(row)
                    watch = dict(watch)
                    watch["side_hint"] = ""
                    self.rail_watch[key] = watch
                continue
        return rows

    def apply_signals(self, signals: list[Signal], prices: dict[str, float], charts: dict | None = None) -> list[dict[str, Any]]:
        """按纸面模拟规则记账：合约箱体/通道开多开空，新版硬止损 max(区宽半宽, 1×ATR）。"""
        with self._risk_lock:
            return self._apply_signals_unlocked(signals, prices, charts=charts)

    def _apply_signals_unlocked(self, signals: list[Signal], prices: dict[str, float], charts: dict | None = None) -> list[dict[str, Any]]:
        now = _now(self.tz_name)
        if prices:
            for k, v in prices.items():
                if v is None:
                    continue
                # 扫描价仅种子；合约键不接受被现货污染（扫描 prices 本身应按 market 键）
                if k not in self.last_prices:
                    self.last_prices[k] = float(v)
        try:
            from .livefeed import LIVE
            from .positions import _price_from_quotes

            live_prices = (LIVE.quotes() or {}).get("prices") or {}
            for k, rec in live_prices.items():
                cross = not str(k).endswith("|futures_um")
                px = _price_from_quotes({k: rec}, k, allow_cross_market=cross)
                if px is not None:
                    self.last_prices[k] = float(px)
        except Exception:
            pass
        if not self.sim_started_at:
            self.sim_started_at = now
        self.sim_running = True
        # 2026-12-09：REPORT_AT 只保留作回退；每轮扫描把 sim_report_at 写成当下时间。
        self.sim_report_at = now
        self.allow_reverse_short = bool(ALLOW_REVERSE_SHORT)
        new_rows: list[dict[str, Any]] = []

        def _stamp_entry(pos: dict[str, Any] | None, sig) -> None:
            if not pos:
                return
            ex = sig.extras or {}
            pos["entry_width"] = ex.get("sim_entry_width")
            pos["entry_structure"] = ex.get("sim_entry_structure")
            pos["entry_slope"] = ex.get("sim_entry_slope")
            pos["entry_regime"] = ex.get("sim_entry_regime")
            # 2026-12-09：入场时刻 ATR（供硬止损 max(区宽半宽, 1×ATR) 与备用出场追踪止损用）
            if ex.get("entry_atr") is not None:
                pos["entry_atr"] = ex.get("entry_atr")
            # 2026-12-11：美股/RWA 策略（rwa_rsi2 / spec_combo）字段落盘
            for k in (
                "entry_source", "rwa_stop_price", "rwa_entry_bar_ts", "rwa_rsi2",
                "spec_strategy", "spec_strategy_name", "spec_exit_mode",
                "spec_stop_price", "spec_entry_bar_ts", "spec_extreme",
            ):
                if ex.get(k) is not None:
                    pos[k] = ex.get(k)
            pos["pending_bar"] = None
            # 不用入场棒高低作止损依据（入场前影线会假平）
            pos["last_bar_high"] = None
            pos["last_bar_low"] = None

        if not getattr(self, "auto_fill", True):
            self.sim_running = True
            return []

        SUCCESS = {"买入", "开空", "卖出", "平空", "加仓"}

        # 四道门：首次真正开仓前，把当前已挂「可交易机会」写入 baseline，避免开启瞬间全开
        if str(getattr(self, "entry_mode", "") or "").lower() == "four_door" and not getattr(self, "four_door_baseline_at", None):
            seeded = seed_four_door_baseline(self, charts)
            self.four_door_baseline_at = now
            self.sim_started_at = now
            # 立刻落盘，防止重启后重复种子前又扫到同一批
            self.updated_at = now
            self.save()

        fd_mode = str(getattr(self, "entry_mode", "") or "").lower() == "four_door"
        fd_listed: set[str] = set()
        if fd_mode:
            fd_listed = four_door_listed_keys(charts)
            seen = getattr(self, "fd_seen_keys", None)
            if seen is None:
                seen = set()
                self.fd_seen_keys = seen
            # 进程启动后的第一轮扫描：当时已挂着的机会全部记为已用，本轮不开这些旧机会
            fd_startup_scan = not _FD_PROCESS_STATE.get("startup_baseline_done")
            if fd_startup_scan and charts:
                seen |= fd_listed
            # 已用 = 已出现过 / 已因资金不足跳过 / 启动前已挂 → 本轮不得再开
            self.filled_keys |= {k for k in seen if k.startswith("fd|open_")}

        mode_low = str(getattr(self, "entry_mode", "") or "").lower()
        spec_only_mode = mode_low == "spec_combo"
        rwa_only_mode = mode_low == "rwa_rsi2"
        decisions = []
        if spec_only_mode:
            from .spec_combo import plan_spec_combo
            decisions.extend(plan_spec_combo(self, charts, now))
        if rwa_only_mode or getattr(self, "rwa_rsi2_enabled", False):
            decisions.extend(plan_rwa_rsi2(self, charts, now))
        if fd_mode and not rwa_only_mode and not spec_only_mode:
            decisions.extend(plan_four_door(self, charts, now))
            # 通道 plan 仅保留平仓/硬止损类（开仓已被 plan 内门禁跳过）
            decisions.extend(plan_paper_sim(self, signals, now))
        else:
            # spec_combo / rwa_rsi2 模式下 plan_paper_sim 同样已拦截新开仓，仅负责遗留旧仓的平仓/硬止损
            decisions.extend(plan_paper_sim(self, signals, now))

        for dec in decisions:
            if dec.fill_key in self.filled_keys:
                continue
            row = None
            if dec.op == "open_long":
                row = self._open_position(dec.sig, now, side="long")
                pos = self.positions.get(f"{dec.sig.symbol}|{dec.sig.market}")
                if row.get("kind") == "买入":
                    _stamp_entry(pos, dec.sig)
                    row["note"] = dec.note
                    row["kind"] = dec.kind
                    self.clear_block_new_long(f"{dec.sig.symbol}|{dec.sig.market}")
            elif dec.op == "open_short":
                row = self._open_position(dec.sig, now, side="short")
                pos = self.positions.get(f"{dec.sig.symbol}|{dec.sig.market}")
                if row.get("kind") == "开空":
                    _stamp_entry(pos, dec.sig)
                    row["note"] = dec.note
                    row["kind"] = dec.kind
            elif dec.op == "add_long":
                pos_key = f"{dec.sig.symbol}|{dec.sig.market}"
                existing = self.positions.get(pos_key)
                if not existing or self._pos_side(existing) != "long":
                    continue
                row = self._add_long_position(dec.sig, now, existing)
                if row.get("kind") == "加仓":
                    row["note"] = dec.note
                    row["kind"] = dec.kind
            elif dec.op == "close_long":
                pos_key = f"{dec.sig.symbol}|{dec.sig.market}"
                existing = self.positions.get(pos_key)
                if not existing or self._pos_side(existing) != "long":
                    continue
                override = getattr(dec, "fill_price", None)
                row = self._close_long(dec.sig, now, existing, price_override=override)
                row["note"] = dec.note
                row["kind"] = dec.kind
                if getattr(dec, "block_new_long", False):
                    self.set_block_new_long(pos_key, dec.note)
            elif dec.op == "close_short":
                pos_key = f"{dec.sig.symbol}|{dec.sig.market}"
                existing = self.positions.get(pos_key)
                if not existing or self._pos_side(existing) != "short":
                    continue
                override = getattr(dec, "fill_price", None)
                row = self._close_short(dec.sig, now, existing, price_override=override)
                row["note"] = dec.note
                row["kind"] = dec.kind
            else:
                continue
            if row is None:
                continue
            if row.get("kind") in SUCCESS:
                self.filled_keys.add(dec.fill_key)
                if str(dec.fill_key).startswith("fd|open_"):
                    self.fd_seen_keys.add(dec.fill_key)
                row["sim"] = True
                self.trades.append(row)
                new_rows.append(row)
            elif row.get("kind") and "跳过" in str(row.get("kind")):
                row["sim"] = True
                row["skipped"] = True
                # 2026-12-09 店小二：四道门开仓因资金/保证金不足跳过 → 该信号 K 作废，之后不补开
                if (
                    dec.op in ("open_long", "open_short")
                    and str(dec.fill_key).startswith("fd|open_")
                    and is_fd_fund_skip_note(row.get("note"))
                ):
                    self.filled_keys.add(dec.fill_key)
                    self.fd_seen_keys.add(dec.fill_key)
                    row["note"] = str(row.get("note") or "").replace("信号未作废，现金回来后须重新校验", "信号作废，资金回来或重启后不补开").replace("信号未作废", "信号作废，资金回来或重启后不补开")
                self.trades.append(row)
                new_rows.append(row)
        # 仅同步开仓之后的新收盘棒高低（供展示）；实时硬止损已改为只看标记价
        for sig in signals:
            if getattr(sig, "market", "") != "futures_um":
                continue
            key = _pos_key(sig.symbol, sig.market)
            pos = self.positions.get(key)
            if not pos:
                continue
            entry_time = str(pos.get("entry_time") or "")
            bar_time = str(getattr(sig, "bar_time", "") or "")
            if entry_time and bar_time and bar_time <= entry_time:
                continue
            ex = sig.extras or {}
            if ex.get("high") is not None:
                pos["last_bar_high"] = ex.get("high")
            if ex.get("low") is not None:
                pos["last_bar_low"] = ex.get("low")
        # 扫描结束：本轮已列出的四道门「可交易机会」信号 K 记为已出现。
        # 本轮第一次出现的 K 已在上面的 decisions 里正常判断过开仓；
        # 从下一轮起，同一根 K 即使资金释放也不再补开。
        if fd_mode:
            self.fd_seen_keys |= fd_listed
        self.updated_at = now
        self._touch_equity(now)
        self.save()
        # 首轮标记已落盘后才算完成；charts 为空（扫描失败）时留到下一轮
        if fd_mode and fd_startup_scan and charts:
            _FD_PROCESS_STATE["startup_baseline_done"] = True
        return new_rows

    def _pos_side(self, pos: dict[str, Any] | None) -> str:
        if not pos or float(pos.get("qty") or 0) <= 0:
            return ""
        return str(pos.get("side") or "long")

    def _pos_leverage(self, pos: dict[str, Any] | None = None) -> float:
        lev = None
        if pos is not None and pos.get("leverage") not in (None, ""):
            lev = pos.get("leverage")
        if lev in (None, "") and getattr(self, "leverage", None) is not None:
            lev = self.leverage
        try:
            lev = float(lev)
        except (TypeError, ValueError):
            lev = 1.0
        return lev if lev > 0 else 1.0

    def used_margin(self) -> float:
        """已占用保证金 = Σ 开仓名义 / 该仓杠杆（按实际开仓名义，不按配置的 500 字段）。"""
        total = 0.0
        for pos in self.positions.values():
            qty = float(pos.get("qty") or 0)
            if qty <= 0:
                continue
            entry = float(pos.get("entry_price") or 0)
            total += abs(qty * entry) / self._pos_leverage(pos)
        return total

    def open_entry_notional(self) -> float:
        total = 0.0
        for pos in self.positions.values():
            qty = float(pos.get("qty") or 0)
            if qty <= 0:
                continue
            total += abs(qty * float(pos.get("entry_price") or 0))
        return total

    def available_margin(self) -> float:
        """可用保证金 = 权益 − 已占用保证金。
        2026-12-09 店小二：本金 1 万、3 倍杠杆，总名义可开到约 3 万。
        账本 cash 字段仍是「扣全额名义后的余额」，只用于权益恒等式，不再作为开仓上限。"""
        return float(self.equity()) - self.used_margin()

    def _open_position(self, sig: Signal, now: str, side: str) -> dict[str, Any]:
        if side == "short" and not (ALLOW_REVERSE_SHORT and self.allow_reverse_short):
            return self._row(
                sig,
                now,
                kind="开空跳过",
                qty=0.0,
                notional=0.0,
                pnl=None,
                note="未成交：当前纸面规则未开启开空",
            )
        pos_key = _pos_key(sig.symbol, sig.market)
        if side == "long" and self.is_block_new_long(pos_key):
            return self._row(
                sig,
                now,
                kind="买入跳过",
                qty=0.0,
                notional=0.0,
                pnl=None,
                note=_trade_note(sig, "未成交：标的级阻断开多（向下真拐点后），信号保留待结构扭转"),
            )
        eq = max(0.0, float(self.equity()))
        frac = max(0.0, float(self.trade_fraction))
        equity_cap = eq * frac
        # 固定保证金×杠杆优先（店小二：500U×3x → 名义1500）；否则回退权益比例
        # 2026-12-09 店小二：占用按保证金算。可用保证金 = 权益 − Σ(开仓名义/杠杆)，
        # 3 倍时总名义上限 ≈ 权益×3（约 3 万）。不再用账本 cash（按全额名义扣）限制开仓，
        # 可用保证金不够一整笔 500U 保证金（含开仓手续费）时跳过，不把名义缩小成小仓。
        margin_mode = (
            getattr(self, "order_margin_usdt", None) is not None
            and getattr(self, "leverage", None) is not None
        )
        skip_kind = "买入跳过" if side == "long" else "卖出跳过"
        if margin_mode:
            lev = self._pos_leverage()
            # 2026-12-11：支持以损定仓动态名义（如 rwa_rsi2 按 2.5×ATR 止损距离反推）
            risk_notional = float((sig.extras or {}).get("risk_notional_usdt") or 0.0)
            target_notional = risk_notional if risk_notional > 0 else max(0.0, float(self.order_margin_usdt) * lev)
            avail_m = self.available_margin()
            need_m = target_notional / lev + target_notional * float(self.taker_fee_rate)
            if target_notional < 1.0 or avail_m + 1e-9 < need_m:
                return self._row(
                    sig,
                    now,
                    kind=skip_kind,
                    qty=0.0,
                    notional=0.0,
                    pnl=None,
                    note=_trade_note(
                        sig,
                        f"未成交：可用保证金不足一整笔（需 {need_m:.2f}U，可用 {avail_m:.2f}U；"
                        f"已占用 {self.used_margin():.2f}U），不缩小仓位，未开仓（信号未作废）",
                    ),
                )
            notional_cap = target_notional
        else:
            risk_notional = float((sig.extras or {}).get("risk_notional_usdt") or 0.0)
            notional_cap = min(risk_notional if risk_notional > 0 else equity_cap, max(0.0, float(self.cash)))
            if notional_cap < 1.0:
                return self._row(
                    sig,
                    now,
                    kind=skip_kind,
                    qty=0.0,
                    notional=0.0,
                    pnl=None,
                    note=_trade_note(sig, "未成交：纸面现金不足或未达权益仓位下限，未开仓（信号未作废，现金回来后须重新校验）"),
                )
        is_buy = side == "long"
        # 开空视为卖出方向滑点
        price = self._fill_price(sig, is_buy=is_buy)
        if price <= 0:
            return self._row(
                sig,
                now,
                kind=skip_kind,
                qty=0.0,
                notional=0.0,
                pnl=None,
                note=_trade_note(sig, "未成交：无有效实时价（合约不回退现货）"),
            )
        raw_qty = notional_cap / price
        qty, flt = round_qty_for_paper(sig.market, sig.symbol, raw_qty)
        ok, why, meta = validate_order_notional(sig.market, sig.symbol, qty, price)
        if not ok:
            return self._row(
                sig,
                now,
                kind=skip_kind,
                qty=0.0,
                notional=0.0,
                pnl=None,
                note=_trade_note(sig, f"未成交：交易所过滤器不满足（{why}）"),
            )
        qty = float(meta.get("qty_rounded") or qty)
        notional = qty * price
        fee = self._fee(notional)
        if margin_mode:
            # 取整后的实际名义再核一次可用保证金（保证金 = 名义 / 杠杆）
            lev = self._pos_leverage()
            avail_m = self.available_margin()
            need_m = notional / lev + fee
            if avail_m + 1e-9 < need_m:
                return self._row(
                    sig,
                    now,
                    kind=skip_kind,
                    qty=0.0,
                    notional=0.0,
                    pnl=None,
                    note=_trade_note(
                        sig,
                        f"未成交：可用保证金不足以覆盖保证金+手续费（需 {need_m:.2f}U，可用 {avail_m:.2f}U；信号未作废）",
                    ),
                )
        elif float(self.cash) < notional + fee:
            return self._row(
                sig,
                now,
                kind=skip_kind,
                qty=0.0,
                notional=0.0,
                pnl=None,
                note=_trade_note(sig, "未成交：现金不足以覆盖名义+手续费（信号未作废）"),
            )
        # 账本 cash 仍按全额名义 + 手续费扣减（权益 = cash + 持仓开仓名义 + 浮盈亏，保持不变）
        self.cash = float(self.cash) - notional - fee
        self.fees_paid = float(self.fees_paid) + fee
        pos_rec = {
            "symbol": sig.symbol,
            "market": sig.market,
            "market_cn": sig.market_cn,
            "side": side,
            "qty": qty,
            "entry_price": price,
            "entry_time": now,
            "entry_interval": sig.interval,
            "entry_interval_cn": sig.interval_cn,
            "fill_source": "live",
            "entry_fee": fee,
        }
        if getattr(self, "order_margin_usdt", None) is not None:
            if getattr(self, "leverage", None) is not None:
                pos_rec["margin_usdt"] = notional / self._pos_leverage()
            else:
                pos_rec["margin_usdt"] = float(self.order_margin_usdt)
        if getattr(self, "leverage", None) is not None:
            pos_rec["leverage"] = float(self.leverage)
        ex0 = sig.extras if isinstance(getattr(sig, "extras", None), dict) else {}
        if ex0.get("entry_source"):
            pos_rec["entry_source"] = ex0.get("entry_source")
        self.positions[pos_key] = pos_rec
        opened = "纸面已开多" if side == "long" else "纸面已开空"
        return self._row(
            sig,
            now,
            kind="买入" if side == "long" else "开空",
            qty=qty,
            notional=notional,
            pnl=None,
            note=_trade_note(sig, f"{opened}；fee={fee:.4f} slip={self.slippage_bps}bps"),
            fill_price=price,
            fee=fee,
        )

    def _add_long_position(self, sig: Signal, now: str, existing: dict[str, Any]) -> dict[str, Any]:
        """对已有纸面多单执行一次二次加码（如美股 RSI-2 < 5 极度超卖低吸），重算加权入场均价。"""
        ex = sig.extras if isinstance(getattr(sig, "extras", None), dict) else {}
        risk_notional = float(ex.get("risk_notional_usdt") or 0.0)
        lev = self._pos_leverage(existing)
        margin_mode = (
            getattr(self, "order_margin_usdt", None) is not None
            and getattr(self, "leverage", None) is not None
        )
        target_notional = risk_notional if risk_notional > 0 else (
            max(0.0, float(self.order_margin_usdt) * lev) if margin_mode else max(0.0, float(self.equity()) * float(self.trade_fraction))
        )
        if target_notional < 1.0:
            return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None, note="未成交：加仓名义过小")
        if margin_mode:
            need_m = target_notional / lev + target_notional * float(self.taker_fee_rate)
            if self.available_margin() + 1e-9 < need_m:
                return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None,
                                 note=f"未成交：加仓可用保证金不足（需 {need_m:.2f}U）")
        price = self._fill_price(sig, is_buy=True)
        if price <= 0:
            return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None, note="未成交：无有效实时价")
        raw_qty = target_notional / price
        qty, _flt = round_qty_for_paper(sig.market, sig.symbol, raw_qty)
        ok, why, meta = validate_order_notional(sig.market, sig.symbol, qty, price)
        if not ok:
            return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None, note=f"未成交：过滤器不满足（{why}）")
        qty = float(meta.get("qty_rounded") or qty)
        notional = qty * price
        fee = self._fee(notional)
        if margin_mode:
            if self.available_margin() + 1e-9 < notional / lev + fee:
                return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None, note="未成交：取整后保证金不足")
        elif float(self.cash) + 1e-9 < notional + fee:
            return self._row(sig, now, kind="加仓跳过", qty=0.0, notional=0.0, pnl=None, note="未成交：现金不足")

        old_qty = float(existing.get("qty") or 0.0)
        old_entry = float(existing.get("entry_price") or price)
        new_qty = old_qty + qty
        new_entry = (old_qty * old_entry + qty * price) / new_qty if new_qty > 0 else price
        self.cash = float(self.cash) - notional - fee
        self.fees_paid = float(self.fees_paid) + fee
        existing["qty"] = new_qty
        existing["entry_price"] = new_entry
        existing["entry_fee"] = float(existing.get("entry_fee") or 0.0) + fee
        if "margin_usdt" in existing:
            existing["margin_usdt"] = float(existing.get("margin_usdt") or 0.0) + notional / lev
        existing["rwa_scaled_in"] = True
        existing["rwa_add_time"] = now
        return self._row(
            sig,
            now,
            kind="加仓",
            qty=qty,
            notional=notional,
            pnl=None,
            note=_trade_note(sig, f"纸面已加仓；均价 {old_entry:.4g}→{new_entry:.4g}，fee={fee:.4f}"),
            fill_price=price,
            fee=fee,
        )

    def _close_long(
        self,
        sig: Signal,
        now: str,
        existing: dict[str, Any],
        price_override: float | None = None,
        note_override: str | None = None,
    ) -> dict[str, Any]:
        pos_key = _pos_key(sig.symbol, sig.market)
        qty = float(existing["qty"])
        entry = float(existing["entry_price"])
        price = self._fill_price(sig, is_buy=False, override=price_override)
        notional = qty * price
        fee = self._fee(notional)
        pnl = (price - entry) * qty - fee - float(existing.get("entry_fee") or 0)
        self.cash = float(self.cash) + notional - fee
        self.fees_paid = float(self.fees_paid) + fee
        del self.positions[pos_key]
        return self._row(
            sig,
            now,
            kind="卖出",
            qty=qty,
            notional=notional,
            pnl=pnl,
            note=note_override or _trade_note(sig, f"纸面已平多；fee={fee:.4f}"),
            extra={
                "entry_price": entry,
                "entry_time": existing.get("entry_time"),
                "fill_source": "live" if price_override is None else "stop",
                "stop_price": price_override,
            },
            fill_price=price,
            fee=fee,
        )

    def _close_short(
        self,
        sig: Signal,
        now: str,
        existing: dict[str, Any],
        price_override: float | None = None,
        note_override: str | None = None,
    ) -> dict[str, Any]:
        pos_key = _pos_key(sig.symbol, sig.market)
        qty = float(existing["qty"])
        entry = float(existing["entry_price"])
        price = self._fill_price(sig, is_buy=True, override=price_override)  # 买平
        notional = qty * price
        fee = self._fee(notional)
        pnl = (entry - price) * qty - fee - float(existing.get("entry_fee") or 0)
        self.cash = float(self.cash) + qty * entry + (entry - price) * qty - fee
        self.fees_paid = float(self.fees_paid) + fee
        del self.positions[pos_key]
        return self._row(
            sig,
            now,
            kind="平空",
            qty=qty,
            notional=notional,
            pnl=pnl,
            note=note_override or _trade_note(sig, f"纸面已平空；fee={fee:.4f}"),
            extra={
                "entry_price": entry,
                "entry_time": existing.get("entry_time"),
                "fill_source": "live" if price_override is None else "stop",
                "stop_price": price_override,
            },
            fill_price=price,
            fee=fee,
        )

    def _row(
        self,
        sig: Signal,
        now: str,
        kind: str,
        qty: float,
        notional: float,
        pnl: float | None,
        note: str,
        extra: dict[str, Any] | None = None,
        fill_price: float | None = None,
        fee: float | None = None,
    ) -> dict[str, Any]:
        row = {
            "id": f"{_fill_key(sig)}|{now}",
            "kind": kind,
            "paper": True,
            "action": sig.action,
            "symbol": sig.symbol,
            "market": sig.market,
            "market_cn": sig.market_cn,
            "interval": sig.interval,
            "interval_cn": sig.interval_cn,
            "price": float(fill_price if fill_price is not None else sig.price),
            "qty": float(qty),
            "notional": float(notional),
            "pnl": None if pnl is None else float(pnl),
            "fee": None if fee is None else float(fee),
            "bar_time": sig.bar_time,
            "recorded_at": now,
            "reasons": list(sig.reasons),
            "strengthened": bool(sig.strengthened),
            "confluence": dict(((sig.extras or {}).get("confluence") or {}) if isinstance(getattr(sig, "extras", None), dict) else {}),
            "factors": list(((sig.extras or {}).get("factors") or []) if isinstance(getattr(sig, "extras", None), dict) else []),
            "note": note,
        }
        if extra:
            row.update(extra)
        return row

    def reset(self) -> None:
        now = _now(self.tz_name)
        self.cash = self.initial_cash
        self.positions = {}
        self.trades = []
        self.filled_keys = set()
        self.fd_seen_keys = set()
        self._fd_resetting = True
        self.peak_equity = self.initial_cash
        self.max_drawdown = 0.0
        self.reset_at = now
        self.updated_at = now
        self.equity_curve = [{"time": now, "equity": self.initial_cash}]
        self.symbol_blocks = {}
        self.rail_watch = {}
        self.last_funding_slot = None
        self.fees_paid = 0.0
        self.funding_paid = 0.0
        try:
            self.save()
        finally:
            self._fd_resetting = False

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "paper": True,
            "disclaimer": "纸面/本地模拟，非实盘成交。本账本不会向交易所下单。",
            "currency": self.currency,
            "initial_cash": self.initial_cash,
            "cash": self.cash,
            "positions": self.positions,
            "trades": self.trades,
            "filled_keys": sorted(self.filled_keys),
            "fd_seen_keys": sorted(getattr(self, "fd_seen_keys", set()) or set()),
            "equity_curve": self.equity_curve,
            "peak_equity": self.peak_equity,
            "max_drawdown": self.max_drawdown,
            "last_prices": self.last_prices,
            "reset_at": self.reset_at,
            "updated_at": self.updated_at,
            "trade_fraction": self.trade_fraction,
            "symbol_blocks": self.symbol_blocks,
            "rail_watch": self.rail_watch,
            "last_funding_slot": self.last_funding_slot,
            "fees_paid": self.fees_paid,
            "funding_paid": self.funding_paid,
            "costs": {
                "taker_fee_rate": self.taker_fee_rate,
                "maker_fee_rate": self.maker_fee_rate,
                "slippage_bps": self.slippage_bps,
                "funding_rate_default": self.funding_rate_default,
            },
            "sim": sim_snapshot_fields(self),
        }
        if not getattr(self, "_fd_resetting", False):
            try:
                if self.path.is_file():
                    disk = json.loads(self.path.read_text(encoding="utf-8"))
                    disk_seen = set(disk.get("fd_seen_keys") or [])
                    if not disk_seen.issubset(self.fd_seen_keys):
                        self.fd_seen_keys |= disk_seen
                        payload["fd_seen_keys"] = sorted(self.fd_seen_keys)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def snapshot(self) -> dict[str, Any]:
        eq = self.equity()
        filled_trades = _filled_trades(self.trades)
        positions = []
        for key, pos in self.positions.items():
            mark = self._mark(pos, key)
            positions.append(
                {
                    **pos,
                    "mark_price": mark,
                    "unrealized_pnl": self._unrealized(pos, key),
                    "paper": True,
                }
            )
        return {
            "paper": True,
            "disclaimer": "以下为纸面/本地模拟数字，不是实盘成交。",
            "currency": self.currency,
            "initial_cash": self.initial_cash,
            "cash": round(self.cash, 4),
            "equity": round(eq, 4),
            "pnl": round(eq - self.initial_cash, 4),
            "pnl_pct": round((eq - self.initial_cash) / self.initial_cash, 6) if self.initial_cash else 0.0,
            "peak_equity": round(self.peak_equity, 4),
            "drawdown_pct": round(self.drawdown_pct(), 6),
            "max_drawdown_pct": round(self.max_drawdown, 6),
            "fees_paid": round(self.fees_paid, 4),
            "funding_paid": round(self.funding_paid, 4),
            "costs": {
                "taker_fee_rate": self.taker_fee_rate,
                "slippage_bps": self.slippage_bps,
                "funding_rate_default": self.funding_rate_default,
            },
            "positions": positions,
            # 2026-12-08 21:40：成交明细/成交流水要看到全部实际成交。此前只返回最近 80 条，
            # 其中大量是「跳过」记录，把较早的开仓/平仓（如 BTW 四笔空单）挤掉了。
            # 现在只返回实际成交（开仓、平仓），全部给出、不截断；跳过记录不再占用名额。
            # 只读筛选，不改写、不删除账本记录。
            "trades": list(reversed(filled_trades)),
            "filled_trade_count": len(filled_trades),
            "skipped_trade_count": len(self.trades) - len(filled_trades),
            "trade_count": len(self.trades),
            "updated_at": self.updated_at,
            "reset_at": self.reset_at,
            "path": str(self.path),
            "trade_fraction": self.trade_fraction,
            "trade_fraction_basis": "equity",
            "entry_mode": getattr(self, "entry_mode", "channel"),
            "order_margin_usdt": getattr(self, "order_margin_usdt", None),
            "leverage": getattr(self, "leverage", None),
            # 2026-12-09 保证金占用口径（只读计算，不改账本）
            "capital_basis": "margin",
            "used_margin_usdt": round(self.used_margin(), 4),
            "available_margin_usdt": round(self.available_margin(), 4),
            "open_entry_notional_usdt": round(self.open_entry_notional(), 4),
            "notional_capacity_usdt": round(eq * self._pos_leverage(), 4),
            "order_notional_usdt": (
                float(self.order_margin_usdt) * float(self.leverage)
                if getattr(self, "order_margin_usdt", None) is not None
                and getattr(self, "leverage", None) is not None
                else None
            ),
            "symbol_blocks": self.symbol_blocks,
            "sim": sim_snapshot_fields(self),
        }
