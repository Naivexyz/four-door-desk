"""纸面模拟策略：按已收盘 K 线、合约箱体/通道开平仓。

规则（t2008 + t2010）：
  - 合约 futures_um；MACD / 均线交叉 / 均线压制不直接开平仓。
  - 结构行情分类：箱体/横盘=震荡（range）；上升/下降通道或已确认真拐点=趋势。
  - 震荡：下沿做多、上沿可做空（均值回归）；有效对侧止盈；新版硬止损。
  - 趋势：不逆势；不做趋势通道的贴边接飞刀。只做顺势真拐点
    （向下真拐点开/持空；向上真拐点开/持多），结构仍朝该方向则继续拿，不 scalp 第一次反抽。
  - 结构仍标为下降通道时不开新多（即使出现向上真拐点，也要等不再是下降通道）；
    对称地，仍标为上升通道时不开新空（即使出现向下真拐点）。已有仓不因此强平。
  - MACD 常规背离只作开仓质量过滤：动量明显打架则跳过弱单；顺势真拐点不强制要求背离。
  - 硬止损：多空浮亏价格距离 ≥ 止损距离即平，不绑定 pending_retest。
  - 平空只是买平，不自动反手开多。

绝不向交易所下单。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

from .rules import Signal

if TYPE_CHECKING:
    from .ledger import PaperLedger

ALLOW_REVERSE_SHORT = True
REPORT_AT = "2026-12-05 21:29"
SIM_MARKET = "futures_um"
INTERVAL_RANK = {"1h": 0, "4h": 1, "15m": 2, "1d": 3}
HALF_WIDTH_K = 0.5
STOP_ATR_MULT = 1.0  # 2026-12-09：止损距离 = max(区宽半宽, 1×ATR)，封顶入场价 10%
MAX_STOP_LOSS_PCT = 0.10  # 硬止损最多亏入场价的 10%


def _stop_distance(entry: float, width: float, atr: float | None = None) -> float:
    """硬止损距离（canonical 定义，ledger._stop_price 与回测沿用同一口径）。

    距离 = max(区宽半宽, STOP_ATR_MULT × ATR)，封顶入场价 10%。
    无 ATR 时回退旧口径（仅区宽半宽，同样封顶 10%）。
    """
    half = HALF_WIDTH_K * width if width > 0 else 0.0
    atr_part = STOP_ATR_MULT * atr if atr is not None and atr > 0 else 0.0
    dist = max(half, atr_part)
    if entry > 0:
        dist = min(dist, entry * MAX_STOP_LOSS_PCT)
    return dist


@dataclass
class Decision:
    fill_key: str
    op: str  # open_long / close_long / open_short / close_short
    sig: Signal
    price: float
    note: str
    kind: str
    fill_price: float | None = None  # 止损等指定成交价（再由账本加滑点）
    block_new_long: bool = False


def _pos_key(symbol: str, market: str) -> str:
    return f"{symbol}|{market}"


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _near_level(level: float, close: float, high: float, low: float, atr: float, near_k: float, width: float) -> bool:
    if level <= 0:
        return False
    tol = max(near_k * atr if atr > 0 else 0.0, 0.08 * width if width > 0 else 0.0)
    if tol <= 0:
        tol = abs(level) * 1e-6
    touched = low <= level <= high
    near = abs(close - level) <= tol or abs(low - level) <= tol or abs(high - level) <= tol
    return bool(touched or near)


def _live_still_near(ledger: "PaperLedger", pos_key: str, level: float, atr: float, width: float, near_k: float) -> bool:
    """贴轨开仓前：现价必须仍在轨附近，否则视为信号过期，不开仓。"""
    if level <= 0:
        return False
    px = _num((getattr(ledger, "last_prices", None) or {}).get(pos_key))
    if px <= 0:
        try:
            from .ledger import _live_quote_price
            sym, mkt = pos_key.split("|", 1)
            live = _live_quote_price(sym, mkt)
            px = _num(live)
        except Exception:
            px = 0.0
    if px <= 0:
        return False
    return _near_level(level, px, px, px, atr, near_k, width)


def _bar_geom(sig: Signal) -> tuple[float, float, float, float]:
    ex = sig.extras or {}
    close = _num(ex.get("close"), _num(sig.price))
    high = _num(ex.get("high"), close)
    low = _num(ex.get("low"), close)
    atr = _num(ex.get("atr"))
    return close, high, low, atr


def _structures(sig: Signal) -> list[dict[str, Any]]:
    """当前已收盘信号上的有效箱体/通道。"""
    close, high, low, atr = _bar_geom(sig)
    ex = sig.extras or {}
    out: list[dict[str, Any]] = []
    ch = sig.channel
    if ch is not None and getattr(ch, "valid", False):
        lower = _num(ex.get("channel_lower"), _num(getattr(ch, "lower_at", lambda _i: 0)(getattr(ch, "end_index", 0))))
        upper = _num(ex.get("channel_upper"), _num(getattr(ch, "upper_at", lambda _i: 0)(getattr(ch, "end_index", 0))))
        width = _num(getattr(ch, "width", 0), abs(upper - lower))
        slope_kind = str(ex.get("channel_kind") or getattr(ch, "kind", "") or "")
        out.append(
            {
                "kind": "channel",
                "slope_kind": slope_kind,
                "name": f"{slope_kind}通道".replace("通道通道", "通道") or "通道",
                "lower": lower,
                "upper": upper,
                "width": width if width > 0 else abs(upper - lower),
                "state": getattr(ch, "break_state", None),
                "breakout": getattr(ch, "breakout", None),
                "state_cn": getattr(ch, "state_cn", "") or "",
            }
        )
    box = sig.box
    if box is not None and getattr(box, "valid", False):
        lower = _num(ex.get("box_bottom"), _num(getattr(box, "bottom", 0)))
        upper = _num(ex.get("box_top"), _num(getattr(box, "top", 0)))
        width = _num(ex.get("box_height"), _num(getattr(box, "height", 0), abs(upper - lower)))
        out.append(
            {
                "kind": "box",
                "slope_kind": "箱体",
                "name": "箱体",
                "lower": lower,
                "upper": upper,
                "width": width if width > 0 else abs(upper - lower),
                "state": getattr(box, "break_state", None),
                "breakout": getattr(box, "breakout", None),
                "state_cn": getattr(box, "state_cn", "") or "",
            }
        )
    for item in out:
        item["close"] = close
        item["high"] = high
        item["low"] = low
        item["atr"] = atr
        item["regime"] = _regime_of(item)
    return out


def _prefer(sigs: list[Signal]) -> list[Signal]:
    return sorted(sigs, key=lambda s: INTERVAL_RANK.get(s.interval, 9))


def _ref_width(existing: dict[str, Any] | None, st_width: float) -> float:
    ew = _num((existing or {}).get("entry_width"))
    if ew > 0:
        return ew
    return st_width if st_width > 0 else 0.0


def _price_loss(existing: dict[str, Any], pos_key: str, ledger: "PaperLedger") -> float:
    entry = _num(existing.get("entry_price"))
    mark = _num(ledger._mark(existing, pos_key), entry)
    side = str(existing.get("side") or "long")
    if side == "short":
        return mark - entry
    return entry - mark


def _stop_level(existing: dict[str, Any], st_width: float, atr: float | None = None) -> float | None:
    """硬止损价：距离 = max(区宽半宽, 1×ATR)，封顶入场价 10%（或落到负价时用封顶价）。

    atr：入场时刻 ATR（持仓 entry_atr）；无 ATR 回退旧口径（仅区宽半宽）。
    """
    entry = _num(existing.get("entry_price"))
    width = _ref_width(existing, st_width)
    if entry <= 0 or width <= 0:
        return None
    dist = _stop_distance(entry, width, atr)
    if str(existing.get("side") or "long") == "short":
        return entry + dist
    return entry - dist


def _hard_stop_hit(
    existing: dict[str, Any],
    pos_key: str,
    st_width: float,
    ledger: "PaperLedger",
    *,
    bar_high: float | None = None,
    bar_low: float | None = None,
    bar_time: str | None = None,
    atr: float | None = None,
) -> tuple[bool, float | None]:
    """返回 (是否触发, 止损价)。

    硬止损以标记/实时浮亏为准，距离 = max(区宽半宽, 1×ATR)，封顶入场价 10%。
    收盘 K 线高低刺穿仅在该 K 线时间晚于开仓时间时计入，避免入场前影线或同根入场棒假平。
    atr 未传时用持仓 entry_atr（入场时刻 ATR），都没有则回退仅区宽半宽。
    """
    if atr is None:
        atr = _num(existing.get("entry_atr")) or None
    stop = _stop_level(existing, st_width, atr)
    width = _ref_width(existing, st_width)
    if stop is None or width <= 0:
        return False, None
    side = str(existing.get("side") or "long")
    entry = _num(existing.get("entry_price"))
    # 浮亏触发距离与封顶后的止损价一致
    trigger_loss = _stop_distance(entry, width, atr)
    mark_loss = _price_loss(existing, pos_key, ledger)
    if trigger_loss > 0 and mark_loss >= trigger_loss:
        return True, stop
    entry_time = str(existing.get("entry_time") or "")
    bt = str(bar_time or "")
    # 无可靠时间序时，不以历史高低假平（只保留浮亏路径）
    if not entry_time or not bt or bt <= entry_time:
        return False, stop
    if side == "long":
        if bar_low is not None and float(bar_low) <= stop:
            return True, stop
    else:
        if bar_high is not None and float(bar_high) >= stop:
            return True, stop
    return False, stop


def _is_descending(st: dict[str, Any]) -> bool:
    sk = str(st.get("slope_kind") or "")
    return sk == "下降" or sk.startswith("下降")


def _is_ascending(st: dict[str, Any]) -> bool:
    sk = str(st.get("slope_kind") or "")
    return sk == "上升" or sk.startswith("上升")


def _is_down_channel(st: dict[str, Any]) -> bool:
    """结构仍为下降通道（kind=channel 且 slope 下降）。"""
    return str(st.get("kind") or "") == "channel" and _is_descending(st)


def _is_up_channel(st: dict[str, Any]) -> bool:
    """结构仍为上升通道。"""
    return str(st.get("kind") or "") == "channel" and _is_ascending(st)


def _regime_of(st: dict[str, Any]) -> str:
    """由结构判定行情：range / trend_up / trend_down。不用 ADX 等外加指标。"""
    state = st.get("state")
    brk = st.get("breakout")
    if state == "true_turn":
        return "trend_down" if brk == "down" else "trend_up"
    if st.get("kind") == "box":
        return "range"
    sk = str(st.get("slope_kind") or "")
    if _is_descending(st):
        return "trend_down"
    if _is_ascending(st):
        return "trend_up"
    if "横盘" in sk:
        return "range"
    return "range"


def _infer_entry_regime(existing: dict[str, Any] | None) -> str:
    if not existing:
        return "range"
    er = str(existing.get("entry_regime") or "")
    if er in ("range", "trend_up", "trend_down"):
        return er
    slope = str(existing.get("entry_slope") or "")
    struct = str(existing.get("entry_structure") or "")
    if slope.startswith("下降") or "下降" in slope:
        return "trend_down"
    if slope.startswith("上升") or "上升" in slope:
        return "trend_up"
    if struct == "box" or "箱" in slope:
        return "range"
    # 旧空单多来自向下真拐点
    if str(existing.get("side") or "") == "short":
        return "trend_down"
    return "range"


def _valid_long_tp_upper(st: dict[str, Any], entry: float) -> bool:
    if _is_descending(st) or st.get("regime") == "trend_down":
        return False
    upper = _num(st.get("upper"))
    if upper <= 0 or entry <= 0:
        return False
    if upper < entry:
        return False
    return True


def _macd_div(sig: Signal) -> dict[str, Any]:
    ex = sig.extras if isinstance(sig.extras, dict) else {}
    div = ex.get("macd_div")
    return div if isinstance(div, dict) else {}


def _blocks_range_long(sig: Signal) -> bool:
    """震荡下沿多：动量明显打架则跳过（不要求必须有底背离）。"""
    div = _macd_div(sig)
    if div.get("bullish"):
        return False
    hist = _num((sig.extras or {}).get("macd_hist"), _num(div.get("hist")))
    if div.get("price_lower_low") and hist < 0 and (div.get("hist_falling") or not div.get("bullish")):
        # 价格创新低且无底背离、柱仍偏空 → 跳过
        if div.get("hist_falling") or hist < 0:
            return True
    if div.get("hist_falling") and hist < 0 and not div.get("bullish"):
        return True
    return False


def _blocks_range_short(sig: Signal) -> bool:
    """震荡上沿空：动量明显打架则跳过。"""
    div = _macd_div(sig)
    if div.get("bearish"):
        return False
    hist = _num((sig.extras or {}).get("macd_hist"), _num(div.get("hist")))
    if div.get("price_higher_high") and hist > 0 and (div.get("hist_rising") or not div.get("bearish")):
        if div.get("hist_rising") or hist > 0:
            return True
    if div.get("hist_rising") and hist > 0 and not div.get("bearish"):
        return True
    return False


def _blocks_trend_short(sig: Signal) -> bool:
    """顺势向下真拐点开空：不强制背离；仅在强底背离顶牛动量时跳过。"""
    div = _macd_div(sig)
    return bool(div.get("bullish") and div.get("hist_rising"))


def _blocks_trend_long(sig: Signal) -> bool:
    """顺势向上真拐点开多：不强制背离；仅在强顶背离顶熊动量时跳过。"""
    div = _macd_div(sig)
    return bool(div.get("bearish") and div.get("hist_falling"))


def _stamp_extras(sig: Signal, st: dict[str, Any], regime: str) -> None:
    ex = sig.extras if isinstance(sig.extras, dict) else {}
    ex["sim_entry_width"] = st["width"]
    ex["sim_entry_structure"] = st["kind"]
    ex["sim_entry_slope"] = st.get("slope_kind")
    ex["sim_entry_regime"] = regime
    sig.extras = ex



def _zone_width(row: dict[str, Any]) -> float | None:
    """从四道门门3主动关键区取宽度，供已有硬止损沿用；没有则返回 None（不发明新止损）。"""
    doors = row.get("doors") or {}
    d3 = doors.get("3") or {}
    zones = d3.get("zones") or []
    active = [z for z in zones if isinstance(z, dict) and z.get("in_zone") and z.get("aligned")]
    if not active:
        active = [z for z in zones if isinstance(z, dict) and z.get("in_zone")]
    for z in active:
        try:
            hi = float(z.get("high"))
            lo = float(z.get("low"))
        except (TypeError, ValueError):
            continue
        w = hi - lo
        if w > 0:
            return w
    return None


def _four_door_fill_key(side: str, symbol: str, market: str, interval: str, bar_time: str) -> str:
    op = "open_long" if side == "long" else "open_short"
    return f"fd|{op}|{symbol}|{market}|{interval}|{bar_time}"


def collect_four_door_tradeables(charts: dict[str, Any] | None) -> list[dict[str, Any]]:
    """从本轮扫描 charts 评估四道门，只返回 status=可交易机会 的行（1m/5m 已被机会层降级）。

    每行附 entry_atr：信号根的 ATR（opportunity._atr 截尾均值），供硬止损
    max(区宽半宽, 1×ATR) 与备用出场 ATR 追踪止损使用。这是入场时刻 ATR，
    不是当前 ATR（实时轮询无 K 线可算当前 ATR）。
    """
    from .opportunity import _atr, _closed_candles, evaluate_chart, style_for_interval

    out: list[dict[str, Any]] = []
    if not charts:
        return out
    for _ck, chart in charts.items():
        if not isinstance(chart, dict):
            continue
        if str(chart.get("market") or "") != SIM_MARKET:
            continue
        iv = str(chart.get("interval") or "")
        if not iv or iv == "1m":
            continue
        try:
            row = evaluate_chart(chart, style_for_interval(iv))
        except Exception:
            continue
        if not row or row.get("status") != "可交易机会":
            continue
        direction = row.get("direction")
        if direction not in ("多", "空"):
            continue
        if not row.get("symbol") or not row.get("bar_time"):
            continue
        try:
            px = float(row.get("price") or 0)
        except (TypeError, ValueError):
            px = 0.0
        if px <= 0:
            continue
        try:
            bars = _closed_candles(chart)
            row["entry_atr"] = _atr(bars) or None
        except Exception:
            row["entry_atr"] = None
        out.append(row)
    return out


def _fd_row_rank(row: dict[str, Any]) -> tuple:
    """四道门开仓排序：质量备注数越少越好、门 4 命中形态数越少越好，
    再按标的 / 周期 / bar_time / 方向升序（确定性平局打破）。"""
    d4 = (row.get("doors") or {}).get("4") or {}
    patterns = d4.get("patterns") or []
    quality = row.get("quality") or []
    return (
        len(quality),
        len(patterns),
        str(row.get("symbol") or ""),
        str(row.get("interval") or ""),
        str(row.get("bar_time") or ""),
        str(row.get("direction") or ""),
    )


def seed_four_door_baseline(ledger: "PaperLedger", charts: dict[str, Any] | None) -> int:
    """开启瞬间已挂着的可交易机会写入 filled_keys，避免一次性全开。返回写入条数。"""
    n = 0
    for row in collect_four_door_tradeables(charts):
        side = "long" if row.get("direction") == "多" else "short"
        fk = _four_door_fill_key(
            side,
            str(row.get("symbol")),
            str(row.get("market") or SIM_MARKET),
            str(row.get("interval")),
            str(row.get("bar_time")),
        )
        if fk not in ledger.filled_keys:
            ledger.filled_keys.add(fk)
            n += 1
    return n


def four_door_listed_keys(charts: dict[str, Any] | None) -> set[str]:
    """本轮扫描里所有四道门「可交易机会」的信号 K 键（不论本轮能否开仓）。"""
    keys: set[str] = set()
    for row in collect_four_door_tradeables(charts):
        side = "long" if row.get("direction") == "多" else "short"
        keys.add(
            _four_door_fill_key(
                side,
                str(row.get("symbol")),
                str(row.get("market") or SIM_MARKET),
                str(row.get("interval")),
                str(row.get("bar_time")),
            )
        )
    return keys


# 2026-12-09 店小二：因资金/保证金不足跳过的四道门信号 K 作废，资金回来或重启后不补开。
FD_FUND_SKIP_MARKERS = ("现金不足", "保证金不足")


def is_fd_fund_skip_note(note: Any) -> bool:
    text = str(note or "")
    return any(m in text for m in FD_FUND_SKIP_MARKERS)


def historical_fd_fund_skip_keys(trades: list[dict[str, Any]] | None) -> set[str]:
    """历史流水里四道门开仓因资金/保证金不足被跳过的信号 K 键。"""
    keys: set[str] = set()
    for t in trades or []:
        if not isinstance(t, dict):
            continue
        kind = str(t.get("kind") or "")
        if not t.get("skipped") and "跳过" not in kind:
            continue
        if not is_fd_fund_skip_note(t.get("note")):
            continue
        reasons = t.get("reasons") or []
        if not any("四道门" in str(r) for r in reasons) and "四道门" not in str(t.get("note") or ""):
            continue
        action = str(t.get("action") or "")
        if kind.startswith("买入") or action == "该买":
            side = "long"
        elif kind.startswith("卖出") or kind.startswith("开空") or action == "该卖":
            side = "short"
        else:
            continue
        symbol = str(t.get("symbol") or "")
        interval = str(t.get("interval") or "")
        bar_time = str(t.get("bar_time") or "")
        if not symbol or not interval or not bar_time:
            continue
        keys.add(
            _four_door_fill_key(
                side,
                symbol,
                str(t.get("market") or SIM_MARKET),
                interval,
                bar_time,
            )
        )
    return keys


def _fd_position_caps(ledger: "PaperLedger") -> tuple[int, float]:
    """四道门仓位上限（由杠杆推导，未填则按公式算；显式填值可覆盖为更紧的数）。

    max_concurrent_positions 默认 = 本金 / 单笔保证金（1 万 / 500 = 20 仓）；
    max_total_notional_usdt 默认 = 仓数 × 单笔保证金 × paper.leverage
    （3X 时 20×500×3 = 30000U；改 5X 自动变 50000U，10X 变 100000U）。
    """
    cfg = getattr(ledger, "cfg", None) or {}
    paper_cfg = cfg.get("paper") or {}
    margin = _num(getattr(ledger, "order_margin_usdt", None))
    if margin <= 0:
        margin = _num(paper_cfg.get("order_margin_usdt"), 500.0) or 500.0
    lev = _num(getattr(ledger, "leverage", None))
    if lev <= 0:
        lev = _num(paper_cfg.get("leverage"), 3.0) or 3.0
    cash = _num(getattr(ledger, "initial_cash", None))
    if cash <= 0:
        cash = _num(paper_cfg.get("initial_cash"), 10000.0) or 10000.0
    default_pos = int(cash // margin) if margin > 0 else 20
    try:
        max_pos = int(paper_cfg.get("max_concurrent_positions") or default_pos)
    except (TypeError, ValueError):
        max_pos = default_pos
    default_notional = max_pos * margin * lev
    try:
        max_notional = float(paper_cfg.get("max_total_notional_usdt") or default_notional)
    except (TypeError, ValueError):
        max_notional = default_notional
    return (max_pos if max_pos > 0 else default_pos, max_notional if max_notional > 0 else default_notional)


def plan_four_door(ledger: "PaperLedger", charts: dict[str, Any] | None, now: str) -> list[Decision]:
    """仅对「新出现」的四道门可交易机会开纸面仓；不做旧通道开仓。

    仓位上限由杠杆推导（见 _fd_position_caps；默认满杠杆 20 仓 / 30000U，
    改 paper.leverage 为 5X 则名义上限自动变 50000U）：
    按 _fd_row_rank 只开最好的；被上限拦下的机会
    不生成 Decision、不写流水、不贴"现金不足/保证金不足"标签——上限拦下
    只是本轮不开，那两个文案会把信号 K 永久作废。
    """
    allow_short = bool(ALLOW_REVERSE_SHORT)
    ledger.allow_reverse_short = allow_short
    decisions: list[Decision] = []
    used_keys: set[str] = set()
    used_pos: set[str] = set()

    max_pos, max_notional = _fd_position_caps(ledger)
    margin = _num(getattr(ledger, "order_margin_usdt", None))
    lev = _num(getattr(ledger, "leverage", None))
    per_trade_notional = margin * lev if margin > 0 and lev > 0 else 1500.0
    open_count = len(getattr(ledger, "positions", None) or {})
    try:
        open_notional = float(ledger.open_entry_notional())
    except Exception:
        open_notional = 0.0

    rows = sorted(collect_four_door_tradeables(charts), key=_fd_row_rank)
    for row in rows:
        direction = row.get("direction")
        side = "long" if direction == "多" else "short"
        if side == "short" and not allow_short:
            continue
        symbol = str(row.get("symbol"))
        market = str(row.get("market") or SIM_MARKET)
        interval = str(row.get("interval"))
        bar_time = str(row.get("bar_time"))
        pos_key = _pos_key(symbol, market)
        if pos_key in ledger.positions or pos_key in used_pos:
            continue
        if side == "long" and hasattr(ledger, "is_block_new_long") and ledger.is_block_new_long(pos_key):
            continue
        fk = _four_door_fill_key(side, symbol, market, interval, bar_time)
        if fk in ledger.filled_keys or fk in used_keys:
            continue
        # 同一标的同一周期同一方向：额外键，防止同 bar 重复口径
        dedupe = f"fd|pos|{symbol}|{market}|{interval}|{side}"
        if dedupe in ledger.filled_keys or dedupe in used_keys:
            continue
        # 仓位上限：本轮不开，不生成 Decision、不写流水、不贴资金不足标签
        if open_count + len(decisions) >= max_pos:
            continue
        if open_notional + per_trade_notional * (len(decisions) + 1) > max_notional + 1e-9:
            continue
        price = float(row.get("price"))
        width = _zone_width(row)
        why = str(row.get("why") or "四道门可交易机会")
        action = "该买" if side == "long" else "该卖"
        extras: dict[str, Any] = {
            "sim_entry_regime": "four_door",
            "sim_entry_structure": "four_door",
            "entry_source": "four_door",
            "four_door_status": "可交易机会",
            "four_door_why": why,
        }
        if width is not None:
            extras["sim_entry_width"] = width
        entry_atr = row.get("entry_atr")
        if entry_atr is not None and _num(entry_atr) > 0:
            extras["entry_atr"] = float(entry_atr)
        sig = Signal(
            action=action,
            symbol=symbol,
            market=market,
            interval=interval,
            price=price,
            bar_time=bar_time,
            reasons=[f"四道门·可交易机会：{why}"],
            extras=extras,
        )
        op = "open_long" if side == "long" else "open_short"
        kind = "买入" if side == "long" else "开空"
        note = (
            f"四道门可交易机会开{'多' if side == 'long' else '空'}（{interval}）。"
            f"{why}。纸面已开{'多' if side == 'long' else '空'}"
        )
        used_keys.add(fk)
        used_keys.add(dedupe)
        used_pos.add(pos_key)
        decisions.append(Decision(fk, op, sig, price, note, kind))
    return decisions


def _rwa_rsi2_cfg(ledger: "PaperLedger") -> dict[str, Any]:
    paper = ((getattr(ledger, "cfg", None) or {}).get("paper") or {})
    sub = paper.get("rwa_rsi2") or {}
    return {
        "risk_pct": float(sub.get("risk_pct", 0.007) or 0.007),
        "scale_in_enabled": bool(sub.get("scale_in_enabled", True)),
        "scale_in_risk_pct": float(sub.get("scale_in_risk_pct", 0.006) or 0.006),
        "rsi_entry": float(sub.get("rsi_entry", 10.0) or 10.0),
        "rsi_scale_in": float(sub.get("rsi_scale_in", 5.0) or 5.0),
        "stop_atr_mult": float(sub.get("stop_atr_mult", 2.5) or 2.5),
        "max_hold_days": int(sub.get("max_hold_days", 10) or 10),
        "max_gap_pct": float(sub.get("max_gap_pct", 0.06) or 0.06),
        "max_drop_1d_pct": float(sub.get("max_drop_1d_pct", 0.10) or 0.10),
        "max_atr_pct": float(sub.get("max_atr_pct", 0.08) or 0.08),
        "max_notional_equity_pct": float(sub.get("max_notional_equity_pct", 0.60) or 0.60),
    }


def plan_rwa_rsi2(ledger: "PaperLedger", charts: dict[str, Any] | None, now: str) -> list[Decision]:
    """美股/RWA 顺势回调 RSI-2 高胜率纸面规划（2026-12-11 升级版）。

    仅作用于 category == 'tradfi' 且 interval == '1d' 的已收盘日线：
      - 极端跳空/财报暴雷风控：|开盘/昨收 - 1| > 6% 或 单日跌 > 10% 或 ATR% > 8% 禁止开/加仓；
      - 首仓（以损定仓 0.7% 风险）：Close > MA160 且 RSI(2) < 10 且 Close < MA5；
        硬止损 = 入场价 - 2.5×ATR(14)，动态名义 = 权益 × 0.7% / (止损距离 / 入场价)；
      - 二次加码（0.6% 风险，最多 1 次）：已持有且未加过仓、收盘低于均价、RSI(2) < 5、仍在 MA160 上方；
      - 平仓（只管 entry_source == 'rwa_rsi2' 仓位）：
        1) 日线低点触及或跌破止损价 → 硬止损平多；
        2) 日线收盘站上 MA5 → 止盈平多；
        3) 持仓满 10 个日线周期 → 超时平多。
    """
    if not charts:
        return []
    import pandas as pd
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from .indicators import atr as _atr_s, rsi as _rsi_s
    from .opportunity import _closed_candles

    rc = _rwa_rsi2_cfg(ledger)
    tz = ZoneInfo("Asia/Shanghai")
    decisions: list[Decision] = []
    used_keys: set[str] = set()
    max_pos, max_notional = _fd_position_caps(ledger)
    try:
        equity = float(ledger.equity()) if hasattr(ledger, "equity") else float(getattr(ledger, "initial_cash", 10000.0))
    except Exception:
        equity = float(getattr(ledger, "initial_cash", 10000.0))
    equity = max(0.0, equity)
    open_count = len(getattr(ledger, "positions", None) or {})
    try:
        open_notional = float(ledger.open_entry_notional())
    except Exception:
        open_notional = 0.0
    opened_now = 0
    added_notional_now = 0.0

    for chart in charts.values():
        if not isinstance(chart, dict):
            continue
        if str(chart.get("market") or "") != SIM_MARKET:
            continue
        if str(chart.get("category") or "") != "tradfi":
            continue
        if str(chart.get("interval") or "") != "1d":
            continue
        bars = _closed_candles(chart)
        if len(bars) < 165:
            continue
        df = pd.DataFrame(bars)
        close_s = df["close"].astype(float)
        open_s = df["open"].astype(float)
        ma160 = float(close_s.rolling(160).mean().iloc[-1])
        ma5 = float(close_s.rolling(5).mean().iloc[-1])
        rsi2 = float(_rsi_s(close_s, 2).iloc[-1])
        atr14 = float(_atr_s(df, 14).iloc[-1])
        last_close = float(close_s.iloc[-1])
        prev_close = float(close_s.iloc[-2])
        last_open = float(open_s.iloc[-1])
        last_low = float(df["low"].astype(float).iloc[-1])
        last_t = int(bars[-1]["time"])
        bar_time = datetime.fromtimestamp(last_t, tz).strftime("%Y-%m-%d %H:%M")
        symbol = str(chart.get("symbol") or "")
        market = str(chart.get("market") or SIM_MARKET)
        pos_key = _pos_key(symbol, market)
        existing = ledger.positions.get(pos_key)

        # 财报/极端跳空与高波动风控检查
        gap_pct = abs(last_open / prev_close - 1.0) if prev_close > 0 else 0.0
        ret1_pct = (last_close / prev_close - 1.0) if prev_close > 0 else 0.0
        atr_pct = (atr14 / last_close) if last_close > 0 else 1.0
        risk_blocked = (
            gap_pct > rc["max_gap_pct"]
            or ret1_pct < -rc["max_drop_1d_pct"]
            or atr_pct > rc["max_atr_pct"]
        )

        # —— 已持有的 rwa_rsi2 多单：止损 / 站上 MA5 止盈 / 超时 / 二次加码 ——
        if existing and str(existing.get("entry_source") or "") == "rwa_rsi2":
            if ledger._pos_side(existing) != "long":
                continue
            stop_px = _num(existing.get("rwa_stop_price"))
            entry_px = _num(existing.get("entry_price"))
            entry_bar_t = int(_num(existing.get("rwa_entry_bar_ts"), 0))
            bars_held = int((last_t - entry_bar_t) // 86400) if entry_bar_t > 0 and last_t > entry_bar_t else 0
            exit_reason = ""
            fill_px: float | None = None
            if stop_px > 0 and last_low <= stop_px:
                exit_reason = f"美股RSI-2硬止损（触及 {stop_px:.4g}）"
                fill_px = stop_px
            elif ma5 == ma5 and last_close > ma5 and bars_held >= 1:
                exit_reason = f"美股RSI-2站上MA5止盈（收盘 {last_close:.4g} > MA5 {ma5:.4g}）"
            elif bars_held >= rc["max_hold_days"]:
                exit_reason = f"美股RSI-2持仓满{bars_held}天超时平仓"
            if exit_reason:
                fk = f"rwa_rsi2|close_long|{symbol}|{market}|1d|{bar_time}"
                if fk not in ledger.filled_keys and fk not in used_keys:
                    sig = Signal(
                        action="该卖", symbol=symbol, market=market, interval="1d",
                        price=fill_px or last_close, bar_time=bar_time,
                        reasons=[exit_reason], extras={"entry_source": "rwa_rsi2"},
                    )
                    used_keys.add(fk)
                    decisions.append(Decision(fk, "close_long", sig, fill_px or last_close,
                                              f"{exit_reason}。纸面已平多", "卖出", fill_price=fill_px))
                continue

            # 二次加码检查：未加过仓、价格低于持仓均价、极度超卖 RSI(2)<5、仍在 MA160 上方、无暴雷跳空
            if (
                rc["scale_in_enabled"]
                and not bool(existing.get("rwa_scaled_in"))
                and not risk_blocked
                and bars_held >= 1
                and entry_px > 0 and last_close < entry_px
                and ma160 == ma160 and last_close > ma160
                and rsi2 == rsi2 and rsi2 < rc["rsi_scale_in"]
                and atr14 == atr14 and atr14 > 0
            ):
                fk_add = f"rwa_rsi2|add_long|{symbol}|{market}|1d|{bar_time}"
                if fk_add not in ledger.filled_keys and fk_add not in used_keys:
                    dist2 = max(last_close - stop_px, atr14) if stop_px > 0 else rc["stop_atr_mult"] * atr14
                    stop_pct2 = dist2 / last_close
                    notional2 = min(
                        equity * rc["scale_in_risk_pct"] / max(stop_pct2, 1e-4),
                        equity * 0.40,
                    )
                    if notional2 >= 10.0 and open_notional + added_notional_now + notional2 <= max_notional + 1e-9:
                        why_add = (
                            f"美股RSI-2二次加码（极度超卖RSI2={rsi2:.1f}<{rc['rsi_scale_in']:.0f}，"
                            f"低于均价{entry_px:.4g}，以损定仓{notional2:.0f}U）"
                        )
                        sig_add = Signal(
                            action="该买", symbol=symbol, market=market, interval="1d",
                            price=last_close, bar_time=bar_time, reasons=[why_add],
                            extras={
                                "entry_source": "rwa_rsi2",
                                "risk_notional_usdt": round(notional2, 2),
                                "rwa_rsi2": round(rsi2, 2),
                            },
                        )
                        used_keys.add(fk_add)
                        added_notional_now += notional2
                        decisions.append(Decision(fk_add, "add_long", sig_add, last_close,
                                                  f"{why_add}。纸面已加仓", "加仓"))
            continue

        # —— 空仓：检查顺势回调 RSI-2 首仓买点 ——
        if existing:
            continue
        if risk_blocked:
            continue
        if not (ma160 == ma160 and ma5 == ma5 and rsi2 == rsi2 and atr14 == atr14 and atr14 > 0):
            continue
        if not (last_close > ma160 and rsi2 < rc["rsi_entry"] and last_close < ma5):
            continue
        fk = f"rwa_rsi2|open_long|{symbol}|{market}|1d|{bar_time}"
        if fk in ledger.filled_keys or fk in used_keys:
            continue
        if open_count + opened_now >= max_pos:
            continue
        stop_dist = rc["stop_atr_mult"] * atr14
        stop_px = last_close - stop_dist
        if stop_px <= 0:
            continue
        # 以损定仓：单笔亏到 2.5×ATR 止损 = 权益 × risk_pct（0.7%），名义封顶权益 60%
        stop_pct = stop_dist / last_close
        risk_notional = min(
            equity * rc["risk_pct"] / max(stop_pct, 1e-4),
            equity * rc["max_notional_equity_pct"],
        )
        if risk_notional < 10.0:
            continue
        if open_notional + added_notional_now + risk_notional > max_notional + 1e-9:
            continue
        extras = {
            "sim_entry_regime": "rwa_rsi2",
            "sim_entry_structure": "rwa_rsi2",
            "entry_source": "rwa_rsi2",
            "entry_atr": atr14,
            "sim_entry_width": 2.0 * stop_dist,  # HALF_WIDTH_K=0.5 -> 实时硬止损 2.5×ATR
            "rwa_stop_price": stop_px,
            "rwa_entry_bar_ts": last_t,
            "rwa_rsi2": round(rsi2, 2),
            "risk_notional_usdt": round(risk_notional, 2),
        }
        why = (
            f"美股顺势回调RSI-2（收盘{last_close:.4g}>MA160 {ma160:.4g}，RSI2={rsi2:.1f}<{rc['rsi_entry']:.0f}，"
            f"以损定仓{risk_notional:.0f}U，止损{stop_px:.4g}，目标MA5 {ma5:.4g}）"
        )
        sig = Signal(
            action="该买", symbol=symbol, market=market, interval="1d",
            price=last_close, bar_time=bar_time, reasons=[why], extras=extras,
        )
        used_keys.add(fk)
        opened_now += 1
        added_notional_now += risk_notional
        decisions.append(Decision(fk, "open_long", sig, last_close, f"{why}。纸面已开多", "买入"))
    return decisions



# 2026-12-08 22:01 店小二同意的四道门出场五条：
#   1) 四道门开的仓不再套用震荡的上沿止盈 / 下沿止盈（four_door 之前被当成 range）。
#   2) 顺势突破通道继续拿：多单向上离开通道、空单向下离开通道，先不平。
#   3) 只有趋势结束才平：高一级（5m→15m、15m→1h、1h→4h、4h→1d）收盘确认原趋势被破坏
#      （多单：收盘跌破下轨；空单：收盘升破上轨）才平；更高两级说法相反 → 有分歧，不平。
#   4) 突破后又收回通道里不算；确认用收盘，不用影线。
#   5) 硬止损保留，距离改为 max(区宽半宽, 1×ATR）（2026-12-09）。
FD_HIGHER_INTERVAL = {"1m": "5m", "5m": "15m", "15m": "1h", "30m": "1h", "1h": "4h", "4h": "1d"}


def _is_four_door_pos(existing: dict[str, Any] | None) -> bool:
    if not existing:
        return False
    for k in ("entry_regime", "entry_structure", "entry_source"):
        if str(existing.get(k) or "") == "four_door":
            return True
    return False


def _fd_channel_candidates(sig: Signal) -> tuple[list[dict[str, Any]], float]:
    """主通道 + 次级通道（alternates），统一在主通道 end_index（最后一根已收盘）处取上下轨。"""
    close, _h, _l, _atr = _bar_geom(sig)
    out: list[dict[str, Any]] = []
    ch = getattr(sig, "channel", None)
    if ch is None or not getattr(ch, "valid", False):
        return out, close
    idx = int(getattr(ch, "end_index", 0) or 0)
    items = [("主通道", ch)] + [("次级通道", a) for a in (getattr(ch, "alternates", None) or [])]
    for role, c in items:
        if c is None or not getattr(c, "valid", False):
            continue
        try:
            lower = float(c.lower_at(idx))
            upper = float(c.upper_at(idx))
        except Exception:
            continue
        if upper <= lower:
            continue
        kind = str(getattr(c, "kind", "") or "")
        out.append(
            {
                "role": role,
                "kind": kind,
                "name": f"{kind}通道".replace("通道通道", "通道") or "通道",
                "lower": lower,
                "upper": upper,
                "start_index": int(getattr(c, "start_index", 0) or 0),
                "contains": bool(close > 0 and lower <= close <= upper),
            }
        )
    return out, close


def _fd_tf_view(sig: Signal, side: str | None = None) -> dict[str, Any] | None:
    """某一周期用于趋势结束判断的通道，以及该周期已收盘 K 的收盘价相对上下轨的位置（只用收盘）。

    2026-12-09 根因修复：以前只选"包含收盘价"的通道，where 恒为 inside，
    _fd_trend_end 的 exit/conflict 实际不可达。现改为：
      1) 主通道包含该周期收盘 → 仍用主通道；
      2) 主通道不包含收盘 → 仍用主通道比出 below/above（主通道才是趋势结构）；
      3) 无主通道 → 取离收盘最近的次级通道比出 below/above；
      4) 该周期没有任何通道 → 返回 None，视为无法判断，不平仓。
    """
    cands, close = _fd_channel_candidates(sig)
    if not cands or close <= 0:
        return None
    main = next((c for c in cands if c["role"] == "主通道"), None)
    chosen: dict[str, Any] | None = None
    if main is not None and main["contains"]:
        chosen = main
        pick = "主通道包含收盘"
    elif main is not None:
        chosen = main
        pick = "主通道不含收盘，仍用主通道比对收盘位置"
    else:
        def _dist(c: dict[str, Any]) -> float:
            if close < c["lower"]:
                return c["lower"] - close
            if close > c["upper"]:
                return close - c["upper"]
            return 0.0

        chosen = min(cands, key=lambda c: (_dist(c), c["upper"] - c["lower"]))
        pick = "无主通道，取离收盘最近的次级通道"
    lower = chosen["lower"]
    upper = chosen["upper"]
    if close < lower:
        where = "below"
    elif close > upper:
        where = "above"
    else:
        where = "inside"
    st = {"name": f"{chosen['role']}·{chosen['name']}", "kind": "channel", "slope_kind": chosen["kind"], "lower": lower, "upper": upper}
    return {"sig": sig, "st": st, "close": close, "upper": upper, "lower": lower, "where": where, "pick": pick}



def _fd_trend_end(side: str, entry_interval: str, sigs: list[Signal]) -> tuple[str, Signal | None, str]:
    """返回 (verdict, 用于记录的高一级信号, 说明)。verdict: exit / hold / conflict / unknown。"""
    by_iv: dict[str, Signal] = {}
    for s in sigs:
        by_iv.setdefault(str(s.interval), s)
    h1 = FD_HIGHER_INTERVAL.get(str(entry_interval or ""))
    if not h1:
        return "unknown", None, "无更高一级周期"
    s1 = by_iv.get(h1)
    v1 = _fd_tf_view(s1, side) if s1 is not None else None
    if v1 is None:
        return "unknown", None, f"高一级 {h1} 无可用于判断的通道（主通道与次级通道都不包含收盘），不平"
    broken_where = "below" if side == "long" else "above"
    rail1 = v1["lower"] if side == "long" else v1["upper"]
    broke1 = v1["where"] == broken_where
    h2 = FD_HIGHER_INTERVAL.get(h1)
    v2 = None
    if h2 and h2 in by_iv:
        v2 = _fd_tf_view(by_iv[h2], side)
    broke2 = None if v2 is None else (v2["where"] == broken_where)
    dirword = "跌破下轨" if side == "long" else "升破上轨"
    base = f"高一级 {h1} 收盘 {v1['close']:.6g}，{v1['st']['name']}下轨 {v1['lower']:.6g} / 上轨 {v1['upper']:.6g}（{v1.get('pick') or ''}）"
    if broke1:
        if broke2 is False:
            return "conflict", v1["sig"], f"有分歧：{base} 已{dirword}，但更高一级 {h2} 收盘仍未{dirword}，不平"
        return "exit", v1["sig"], f"趋势结束：{base}，收盘{dirword}"
    return "hold", v1["sig"], f"继续持有：{base}，收盘未{dirword}"


def _fd_exit_cfg(ledger: "PaperLedger") -> tuple[float, int]:
    """备用出场参数（config paper.four_door_exit，默认追踪 2.0×ATR / 高一级连续 unknown 3 根平）。"""
    cfg = getattr(ledger, "cfg", None) or {}
    fd_exit = (cfg.get("paper") or {}).get("four_door_exit") or {}
    try:
        mult = float(fd_exit.get("trailing_atr_mult", 2.0) or 2.0)
    except (TypeError, ValueError):
        mult = 2.0
    try:
        bars = int(fd_exit.get("no_channel_bars", 3) or 3)
    except (TypeError, ValueError):
        bars = 3
    return (mult if mult > 0 else 2.0, bars if bars > 0 else 3)


def _fd_backup_exit(
    side: str,
    entry_interval: str,
    sigs: list[Signal],
    existing: dict[str, Any],
    trend_verdict: str,
    *,
    trailing_atr_mult: float = 2.0,
    no_channel_bars: int = 3,
) -> tuple[str, Signal | None, str]:
    """四道门备用出场：只在 _fd_trend_end 非 exit 时触发。

    (a) ATR 追踪止损：极值（多单持仓以来最高价 / 空单最低价）回撤
        trailing_atr_mult × 入场时刻 ATR 即平。极值存持仓 fd_trail_extreme，
        随持仓经 ledger.save() 整 dict 落盘，重启不丢。
    (b) 高一级连续 unknown：_fd_trend_end 连续 no_channel_bars 根无法判断
        （高一级无可用通道）即平。计数存持仓 fd_unknown_bars。
    返回 (verdict, 用于记录的信号, 说明)，verdict: exit / hold。
    无入场 ATR 时追踪止损跳过（不发明止损）。
    """
    if trend_verdict == "exit":
        return "hold", None, "趋势结束已触发，备用出场不重复"
    entry_sig: Signal | None = None
    for s in sigs:
        if str(s.interval) == str(entry_interval):
            entry_sig = s
            break
    if entry_sig is None and sigs:
        entry_sig = sigs[0]
    if entry_sig is None:
        return "hold", None, "无本轮信号，备用出场无法判断"

    # (b) 高一级连续 unknown 计数
    if trend_verdict == "unknown":
        n = int(_num(existing.get("fd_unknown_bars"), 0) or 0) + 1
        existing["fd_unknown_bars"] = n
        if n >= no_channel_bars:
            return (
                "exit",
                entry_sig,
                f"备用出场：高一级连续 {n} 根无可用通道（unknown），按纪律平仓。纸面已平"
                f"{'多' if side == 'long' else '空'}",
            )
    else:
        if existing.get("fd_unknown_bars"):
            existing["fd_unknown_bars"] = 0

    # (a) ATR 追踪止损
    atr = _num(existing.get("entry_atr"))
    if atr is None or atr <= 0:
        return "hold", entry_sig, "备用出场：无入场 ATR，追踪止损跳过"
    ex = entry_sig.extras or {}
    close = _num(ex.get("close"), _num(entry_sig.price))
    high = _num(ex.get("high"), close)
    low = _num(ex.get("low"), close)
    entry_px = _num(existing.get("entry_price"))
    if side == "long":
        extreme = _num(existing.get("fd_trail_extreme"), entry_px)
        extreme = max(extreme, high)
        existing["fd_trail_extreme"] = extreme
        stop = extreme - trailing_atr_mult * atr
        if close <= stop:
            return (
                "exit",
                entry_sig,
                f"备用出场：ATR 追踪止损（极值 {extreme:.6g} 回撤 {trailing_atr_mult}×ATR 至 {stop:.6g}，收盘 {close:.6g} 跌破）。纸面已平多",
            )
    else:
        extreme = _num(existing.get("fd_trail_extreme"), entry_px)
        extreme = min(extreme, low)
        existing["fd_trail_extreme"] = extreme
        stop = extreme + trailing_atr_mult * atr
        if close >= stop:
            return (
                "exit",
                entry_sig,
                f"备用出场：ATR 追踪止损（极值 {extreme:.6g} 回撤 {trailing_atr_mult}×ATR 至 {stop:.6g}，收盘 {close:.6g} 升破）。纸面已平空",
            )
    return "hold", entry_sig, "备用出场：未触发（追踪止损未破，高一级可判断）"


def plan(ledger: "PaperLedger", signals: list[Signal], now: str) -> list[Decision]:
    """根据本轮已收盘合约结构信号给出纸面开平仓决定（不含 MACD/均线直接驱动）。"""
    near_k = float(getattr(ledger, "near_rail_atr", 0.4) or 0.4)
    allow_short = bool(ALLOW_REVERSE_SHORT)
    ledger.allow_reverse_short = allow_short
    fd_trail_mult, fd_no_channel_bars = _fd_exit_cfg(ledger)
    # entry_mode four_door / rwa_rsi2 / spec_combo：跳过通道开仓；平仓/硬止损仍走本函数与 live hard stop
    block_channel_open = str(getattr(ledger, "entry_mode", "") or "").lower() in ("four_door", "rwa_rsi2", "spec_combo")

    by_key: dict[str, list[Signal]] = {}
    for sig in signals:
        if getattr(sig, "market", "") != SIM_MARKET:
            continue
        # 2026-12-09：1m 既不开仓也不参与平仓判断（含硬止损）。
        if str(getattr(sig, "interval", "") or "") == "1m":
            continue
        if sig.price is None or float(sig.price) <= 0:
            continue
        by_key.setdefault(_pos_key(sig.symbol, sig.market), []).append(sig)

    decisions: list[Decision] = []
    used_keys: set[str] = set()

    def accept(dec: Decision) -> None:
        if block_channel_open and dec.op in ("open_long", "open_short"):
            return
        if dec.fill_key in ledger.filled_keys or dec.fill_key in used_keys:
            return
        used_keys.add(dec.fill_key)
        decisions.append(dec)

    for pos_key, sigs in by_key.items():
        existing = ledger.positions.get(pos_key)
        if existing and str(existing.get("entry_source") or "") in ("rwa_rsi2", "spec_combo"):
            # 美股/RWA 专属策略仓位由各自引擎独立管理出场，不被旧通道/四道门逻辑误平
            continue
        side = ledger._pos_side(existing) if existing else ""
        sigs = _prefer(sigs)
        closed = False
        reverse_short_sig: Signal | None = None
        reverse_short_st: dict[str, Any] | None = None

        # —— 已有多单：硬止损 → 真止损 →（仅震荡仓）有效上沿止盈 ——
        if side == "long" and existing:
            entry_interval = str(existing.get("entry_interval") or "")
            entry_px = _num(existing.get("entry_price"))
            entry_regime = _infer_entry_regime(existing)
            is_fd = _is_four_door_pos(existing)
            ordered = [s for s in sigs if s.interval == entry_interval] + [s for s in sigs if s.interval != entry_interval]
            for sig in ordered:
                if closed:
                    break
                for st in _structures(sig):
                    width = st["width"] or _num(existing.get("entry_width"))
                    state = st["state"]
                    brk = st["breakout"]
                    close, high, low, atr = st["close"], st["high"], st["low"], st["atr"]
                    fill = f"sim|close|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"

                    hit, stop_px = _hard_stop_hit(
                        existing, pos_key, width, ledger, bar_high=high, bar_low=low, bar_time=sig.bar_time
                    )
                    if hit:
                        accept(
                            Decision(
                                fill,
                                "close_long",
                                sig,
                                float(stop_px or sig.price),
                                f"硬止损：{st['name']}浮亏达止损距离或入场价10%上限。纸面已平多",
                                "卖出",
                                fill_price=float(stop_px) if stop_px else None,
                            )
                        )
                        closed = True
                        break

                    # 四道门仓：本周期的真拐点 / 震荡上沿止盈都不再平仓，只看高一级收盘（见循环后）
                    if is_fd:
                        continue

                    if state == "true_turn" and brk == "down":
                        accept(
                            Decision(
                                fill,
                                "close_long",
                                sig,
                                float(sig.price),
                                f"真止损：{st['name']}向下真拐点（回踩未能站回，价格继续向下）。纸面已平多",
                                "卖出",
                                block_new_long=True,
                            )
                        )
                        if hasattr(ledger, "set_block_new_long"):
                            ledger.set_block_new_long(pos_key, f"{st['name']}向下真拐点")
                        if allow_short and not _blocks_trend_short(sig):
                            reverse_short_sig = sig
                            reverse_short_st = st
                        closed = True
                        break

                    if state == "pending_retest":
                        pending_bar = existing.get("pending_bar")
                        if not pending_bar:
                            existing["pending_bar"] = sig.bar_time
                        continue

                    if state == "false_break":
                        existing["pending_bar"] = None
                    if state not in ("pending_retest", "true_turn"):
                        existing["pending_bar"] = None

                    # 趋势多单不拿到上沿就 scalp；震荡多单才用有效上沿止盈
                    if entry_regime.startswith("trend"):
                        continue
                    if (
                        state != "pending_retest"
                        and _valid_long_tp_upper(st, entry_px)
                        and _near_level(st["upper"], close, high, low, atr, near_k, width)
                    ):
                        if close < st["upper"] + max(near_k * atr, 0.08 * width if width else 0):
                            accept(
                                Decision(
                                    fill,
                                    "close_long",
                                    sig,
                                    float(sig.price),
                                    f"{st['name']}上沿卖出（震荡止盈平多）。纸面已平多",
                                    "卖出",
                                )
                            )
                            closed = True
                            break

            if closed and reverse_short_sig is not None and reverse_short_st is not None and allow_short:
                rs, rst = reverse_short_sig, reverse_short_st
                fill_s = f"sim|open_short|{rs.symbol}|{rs.market}|{rs.interval}|{rs.bar_time}"
                accept(
                    Decision(
                        fill_s,
                        "open_short",
                        rs,
                        float(rs.price),
                        f"{rst['name']}向下真拐点后反手开空（趋势顺势；背离仅作过滤）。纸面已开空",
                        "开空",
                    )
                )
                _stamp_extras(rs, rst, "trend_down")
                continue
            if closed:
                continue
            if is_fd:
                verdict, hsig, why = _fd_trend_end("long", entry_interval, sigs)
                if verdict == "exit" and hsig is not None:
                    fill = f"sim|close|{hsig.symbol}|{hsig.market}|{hsig.interval}|{hsig.bar_time}|fd_trend_end"
                    accept(
                        Decision(
                            fill,
                            "close_long",
                            hsig,
                            float(hsig.price),
                            f"{why}。纸面已平多",
                            "卖出",
                        )
                    )
                elif verdict != "exit":
                    bverdict, bsig, bwhy = _fd_backup_exit(
                        "long", entry_interval, sigs, existing, verdict,
                        trailing_atr_mult=fd_trail_mult, no_channel_bars=fd_no_channel_bars,
                    )
                    if bverdict == "exit" and bsig is not None:
                        fill = f"sim|close|{bsig.symbol}|{bsig.market}|{bsig.interval}|{bsig.bar_time}|fd_backup_exit"
                        accept(
                            Decision(
                                fill,
                                "close_long",
                                bsig,
                                float(bsig.price),
                                f"{bwhy}",
                                "卖出",
                            )
                        )
            continue

        # —— 已有空单：硬止损 → 向上真拐点；趋势空不贴边 scalp ——
        if side == "short" and existing:
            entry_interval = str(existing.get("entry_interval") or "")
            entry_regime = _infer_entry_regime(existing)
            is_fd = _is_four_door_pos(existing)
            ordered = [s for s in sigs if s.interval == entry_interval] + [s for s in sigs if s.interval != entry_interval]
            for sig in ordered:
                if closed:
                    break
                for st in _structures(sig):
                    width = st["width"] or _num(existing.get("entry_width"))
                    state = st["state"]
                    brk = st["breakout"]
                    close, high, low, atr = st["close"], st["high"], st["low"], st["atr"]
                    fill = f"sim|close_short|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"

                    hit, stop_px = _hard_stop_hit(
                        existing, pos_key, width, ledger, bar_high=high, bar_low=low, bar_time=sig.bar_time
                    )
                    if hit:
                        accept(
                            Decision(
                                fill,
                                "close_short",
                                sig,
                                float(stop_px or sig.price),
                                f"硬止损：{st['name']}空单浮亏达止损距离或入场价10%上限。纸面已平空",
                                "平空",
                                fill_price=float(stop_px) if stop_px else None,
                            )
                        )
                        closed = True
                        break

                    # 四道门仓：本周期的真拐点 / 震荡下沿止盈都不再平仓，只看高一级收盘（见循环后）
                    if is_fd:
                        continue

                    if state == "true_turn" and brk == "up":
                        accept(
                            Decision(
                                fill,
                                "close_short",
                                sig,
                                float(sig.price),
                                f"{st['name']}向上真拐点，平空。纸面已平空",
                                "平空",
                            )
                        )
                        # 平空不自动开多；若同根有独立向上真拐点开多，留给空仓分支
                        closed = True
                        break

                    if state == "pending_retest":
                        continue

                    # 震荡空单：可靠下沿止盈；趋势空单继续拿
                    if entry_regime == "range" and state not in ("pending_retest", "true_turn"):
                        if _near_level(st["lower"], close, high, low, atr, near_k, width):
                            if close > st["lower"] - max(near_k * atr, 0.08 * width if width else 0):
                                accept(
                                    Decision(
                                        fill,
                                        "close_short",
                                        sig,
                                        float(sig.price),
                                        f"{st['name']}下沿买平（震荡止盈平空）。纸面已平空",
                                        "平空",
                                    )
                                )
                                closed = True
                                break
            if closed:
                continue
            if is_fd:
                verdict, hsig, why = _fd_trend_end("short", entry_interval, sigs)
                if verdict == "exit" and hsig is not None:
                    fill = f"sim|close_short|{hsig.symbol}|{hsig.market}|{hsig.interval}|{hsig.bar_time}|fd_trend_end"
                    accept(
                        Decision(
                            fill,
                            "close_short",
                            hsig,
                            float(hsig.price),
                            f"{why}。纸面已平空",
                            "平空",
                        )
                    )
                elif verdict != "exit":
                    bverdict, bsig, bwhy = _fd_backup_exit(
                        "short", entry_interval, sigs, existing, verdict,
                        trailing_atr_mult=fd_trail_mult, no_channel_bars=fd_no_channel_bars,
                    )
                    if bverdict == "exit" and bsig is not None:
                        fill = f"sim|close_short|{bsig.symbol}|{bsig.market}|{bsig.interval}|{bsig.bar_time}|fd_backup_exit"
                        accept(
                            Decision(
                                fill,
                                "close_short",
                                bsig,
                                float(bsig.price),
                                f"{bwhy}",
                                "平空",
                            )
                        )
            continue

        # —— 空仓：趋势真拐点优先，其次震荡贴边 ——
        if side in ("long", "short"):
            continue

        blocked = bool(hasattr(ledger, "is_block_new_long") and ledger.is_block_new_long(pos_key))
        pending = False
        down_turn: tuple[Signal, dict[str, Any]] | None = None
        up_turn: tuple[Signal, dict[str, Any]] | None = None
        range_long: tuple[Signal, dict[str, Any]] | None = None
        range_short: tuple[Signal, dict[str, Any]] | None = None

        for sig in sigs:
            for st in _structures(sig):
                regime = st["regime"]
                state = st["state"]
                brk = st["breakout"]
                close, high, low, atr = st["close"], st["high"], st["low"], st["atr"]
                width = st["width"]

                if state == "pending_retest":
                    pending = True
                    continue

                if state == "true_turn" and brk == "down" and down_turn is None:
                    down_turn = (sig, st)
                if state == "true_turn" and brk == "up" and up_turn is None:
                    up_turn = (sig, st)

                # 震荡均值回归：仅 range，且非突破态
                if regime == "range" and state not in ("pending_retest", "true_turn"):
                    if range_long is None and _near_level(st["lower"], close, high, low, atr, near_k, width):
                        slop = max(near_k * atr, 0.08 * width if width else 0)
                        if close >= st["lower"] - slop:
                            range_long = (sig, st)
                    if range_short is None and _near_level(st["upper"], close, high, low, atr, near_k, width):
                        slop = max(near_k * atr, 0.08 * width if width else 0)
                        if close <= st["upper"] + slop:
                            range_short = (sig, st)
                # 趋势通道禁止逆势贴边：下降不做下沿多，上升不做上沿空（上面 regime!=range 已自然禁止）

        # 缓存震荡轨供实时贴轨（状态轮询时若现价仍在轨则立刻开，不必等收盘事后补单）
        if hasattr(ledger, "update_rail_watch"):
            import time as _time
            for hint, pair in (("long", range_long), ("short", range_short)):
                if pair is None:
                    continue
                s0, st0 = pair
                ledger.update_rail_watch(
                    pos_key,
                    {
                        "symbol": s0.symbol,
                        "market": s0.market,
                        "interval": s0.interval,
                        "bar_time": s0.bar_time,
                        "name": st0.get("name"),
                        "kind": st0.get("kind"),
                        "slope_kind": st0.get("slope_kind"),
                        "lower": st0.get("lower"),
                        "upper": st0.get("upper"),
                        "width": st0.get("width"),
                        "atr": st0.get("atr"),
                        "regime": "range",
                        "side_hint": hint,
                        "watched_ts": _time.time(),
                    },
                )

        # 1) 向下真拐点 → 顺势开空（不强制背离）；仍为上升通道则不开（不逆势）
        if allow_short and down_turn is not None:
            sig, st = down_turn
            if _is_up_channel(st):
                pass  # 结构尚未翻转，跳过开空
            elif not _blocks_trend_short(sig):
                fill = f"sim|open_short|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
                note_div = _macd_div(sig).get("note") or ""
                extra = f"；过滤参考：{note_div}" if note_div else ""
                accept(
                    Decision(
                        fill,
                        "open_short",
                        sig,
                        float(sig.price),
                        f"{st['name']}向下真拐点开空（趋势顺势，结构仍向下则继续持有）{extra}。纸面已开空",
                        "开空",
                    )
                )
                _stamp_extras(sig, st, "trend_down")
                continue

        # 2) 向上真拐点 → 顺势开多；仍为下降通道则不开（不逆势，等结构翻转）
        if up_turn is not None:
            sig, st = up_turn
            if _is_down_channel(st):
                pass  # 结构仍标下降通道：不开新多
            elif not _blocks_trend_long(sig):
                if hasattr(ledger, "clear_block_new_long"):
                    ledger.clear_block_new_long(pos_key)
                fill = f"sim|open|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
                note_div = _macd_div(sig).get("note") or ""
                extra = f"；过滤参考：{note_div}" if note_div else ""
                accept(
                    Decision(
                        fill,
                        "open_long",
                        sig,
                        float(sig.price),
                        f"{st['name']}向上真拐点开多（趋势顺势，结构已非下降通道）{extra}。纸面已开多",
                        "买入",
                    )
                )
                _stamp_extras(sig, st, "trend_up")
                continue

        # 3) 震荡贴边；待回踩期间不加仓；向下阻断后不逆势开多
        if pending:
            continue

        if (not blocked) and range_long is not None:
            sig, st = range_long
            # 收盘贴轨只作候选；必须现价仍在下沿附近，否则信号过期不开
            if not _blocks_range_long(sig) and _live_still_near(
                ledger, pos_key, st["lower"], st["atr"], st["width"], near_k
            ):
                fill = f"sim|open|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
                note_div = _macd_div(sig).get("note") or ""
                extra = f"；质量过滤：{note_div}" if note_div else ""
                accept(
                    Decision(
                        fill,
                        "open_long",
                        sig,
                        float(sig.price),
                        f"{st['name']}下沿买入（震荡均值回归；现价仍贴轨{extra}）。纸面已开多",
                        "买入",
                    )
                )
                _stamp_extras(sig, st, "range")
                continue

        if allow_short and range_short is not None:
            sig, st = range_short
            if not _blocks_range_short(sig) and _live_still_near(
                ledger, pos_key, st["upper"], st["atr"], st["width"], near_k
            ):
                fill = f"sim|open_short|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
                note_div = _macd_div(sig).get("note") or ""
                extra = f"；质量过滤：{note_div}" if note_div else ""
                accept(
                    Decision(
                        fill,
                        "open_short",
                        sig,
                        float(sig.price),
                        f"{st['name']}上沿开空（震荡均值回归；现价仍贴轨{extra}）。纸面已开空",
                        "开空",
                    )
                )
                _stamp_extras(sig, st, "range")
                continue

    return decisions


def sim_snapshot_fields(ledger: "PaperLedger") -> dict[str, Any]:
    entry_mode = str(getattr(ledger, "entry_mode", "channel") or "channel")
    margin = getattr(ledger, "order_margin_usdt", None)
    lev = getattr(ledger, "leverage", None)
    # 纸面单笔名义 vs 实盘单笔上限（永远并排显示 + 不一致警告）
    cfg = getattr(ledger, "cfg", None) or {}
    live_cap = float((cfg.get("autotrade") or {}).get("max_notional_usdt", 50) or 50)
    paper_notional = float(margin or 0) * float(lev or 0) if margin is not None and lev else 0.0
    aligned = bool((cfg.get("paper") or {}).get("align_with_live", False))
    if aligned:
        paper_vs_live = f"已按实盘对齐：{paper_notional:.0f}U = {live_cap:.0f}U"
    elif paper_notional > 0 and live_cap > 0:
        paper_vs_live = (
            f"paper_notional {paper_notional:.0f}U vs live {live_cap:.0f}U，"
            f"纸面是实盘的 {paper_notional / live_cap:.1f} 倍"
        )
    else:
        paper_vs_live = ""
    if entry_mode == "four_door":
        mode = "四道门：仅「可交易机会」开仓；机会靠近/有分歧/等与1m/5m不开；沿用新版硬止损 max(区宽半宽, 1×ATR)（有区宽时）"
        note = (
            f"纸面/非实盘；合约；下单口径保证金{margin}U×{lev}倍→名义{float(margin or 0)*float(lev or 0):.0f}U；"
            "开启时已挂机会不追开；同标的同周期同方向不重复；含VIP0 taker/滑点/资金费。"
        )
    else:
        mode = "结构行情：震荡贴边均值回归 / 趋势只做顺势真拐点（下降通道不开多、上升通道不开空）；MACD背离仅过滤；新版硬止损 max(区宽半宽, 1×ATR)≤10%"
        note = "只做合约；贴轨须现价仍有效；新版硬止损按实时浮亏（最多亏入场价10%；不用24h/入场前影线假平）；含VIP0 taker/滑点/资金费。非实盘。"
    return {
        "running": bool(getattr(ledger, "sim_running", False)),
        "mode": mode,
        "entry_mode": entry_mode,
        "order_margin_usdt": margin,
        "leverage": lev,
        "paper_notional_usdt": paper_notional,
        "live_max_notional_usdt": live_cap,
        "align_with_live": aligned,
        "paper_vs_live": paper_vs_live,
        "allow_reverse_short": bool(ALLOW_REVERSE_SHORT),
        "started_at": getattr(ledger, "sim_started_at", None),
        "four_door_baseline_at": getattr(ledger, "four_door_baseline_at", None),
        "report_at": getattr(ledger, "sim_report_at", REPORT_AT),
        "markets": [SIM_MARKET],
        "note": note,
    }
