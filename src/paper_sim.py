"""纸面模拟策略：按已收盘 K 线、合约箱体/通道开平仓。

规则（t2008 + t2010）：
  - 合约 futures_um；MACD / 均线交叉 / 均线压制不直接开平仓。
  - 结构行情分类：箱体/横盘=震荡（range）；上升/下降通道或已确认真拐点=趋势。
  - 震荡：下沿做多、上沿可做空（均值回归）；有效对侧止盈；半宽硬止损。
  - 趋势：不逆势；不做趋势通道的贴边接飞刀。只做顺势真拐点
    （向下真拐点开/持空；向上真拐点开/持多），结构仍朝该方向则继续拿，不 scalp 第一次反抽。
  - 结构仍标为下降通道时不开新多（即使出现向上真拐点，也要等不再是下降通道）；
    对称地，仍标为上升通道时不开新空（即使出现向下真拐点）。已有仓不因此强平。
  - MACD 常规背离只作开仓质量过滤：动量明显打架则跳过弱单；顺势真拐点不强制要求背离。
  - 硬止损：多空浮亏价格距离 ≥ 约半宽即平，不绑定 pending_retest。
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
MAX_STOP_LOSS_PCT = 0.10  # 半宽硬止损最多亏入场价的 10%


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


def _stop_level(existing: dict[str, Any], st_width: float) -> float | None:
    """半宽硬止损；半宽超过入场价 10%（或落到负价）时，用入场价 ±10% 封顶。"""
    entry = _num(existing.get("entry_price"))
    width = _ref_width(existing, st_width)
    if entry <= 0 or width <= 0:
        return None
    half = HALF_WIDTH_K * width
    cap = entry * MAX_STOP_LOSS_PCT
    if str(existing.get("side") or "long") == "short":
        raw = entry + half
        return min(raw, entry + cap)
    raw = entry - half
    return max(raw, entry - cap)


def _hard_stop_hit(
    existing: dict[str, Any],
    pos_key: str,
    st_width: float,
    ledger: "PaperLedger",
    *,
    bar_high: float | None = None,
    bar_low: float | None = None,
    bar_time: str | None = None,
) -> tuple[bool, float | None]:
    """返回 (是否触发, 止损价)。

    半宽硬止损以标记/实时浮亏为准。
    收盘 K 线高低刺穿仅在该 K 线时间晚于开仓时间时计入，避免入场前影线或同根入场棒假平。
    """
    stop = _stop_level(existing, st_width)
    width = _ref_width(existing, st_width)
    if stop is None or width <= 0:
        return False, None
    side = str(existing.get("side") or "long")
    entry = _num(existing.get("entry_price"))
    # 浮亏触发距离 = min(半宽, 入场价10%)，与封顶后的止损价一致
    half = HALF_WIDTH_K * width
    trigger_loss = min(half, entry * MAX_STOP_LOSS_PCT) if entry > 0 else half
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
    """从四道门门3主动关键区取宽度，供已有半宽硬止损沿用；没有则返回 None（不发明新止损）。"""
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
    """从本轮扫描 charts 评估四道门，只返回 status=可交易机会 的行（1m 已被机会层降级）。"""
    from .opportunity import evaluate_chart, style_for_interval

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
        out.append(row)
    return out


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


def plan_four_door(ledger: "PaperLedger", charts: dict[str, Any] | None, now: str) -> list[Decision]:
    """仅对「新出现」的四道门可交易机会开纸面仓；不做旧通道开仓。"""
    allow_short = bool(ALLOW_REVERSE_SHORT)
    ledger.allow_reverse_short = allow_short
    decisions: list[Decision] = []
    used_keys: set[str] = set()
    used_pos: set[str] = set()

    for row in collect_four_door_tradeables(charts):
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



# 2026-12-08 22:01 店小二同意的四道门出场五条：
#   1) 四道门开的仓不再套用震荡的上沿止盈 / 下沿止盈（four_door 之前被当成 range）。
#   2) 顺势突破通道继续拿：多单向上离开通道、空单向下离开通道，先不平。
#   3) 只有趋势结束才平：高一级（5m→15m、15m→1h、1h→4h、4h→1d）收盘确认原趋势被破坏
#      （多单：收盘跌破下轨；空单：收盘升破上轨）才平；更高两级说法相反 → 有分歧，不平。
#   4) 突破后又收回通道里不算；确认用收盘，不用影线。
#   5) 半宽硬止损保留，距离不改。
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

    2026-12-08 22:28 店小二：主通道可能是价格早已离开的旧通道。选择规则：
      1) 主通道包含该周期收盘 → 仍用主通道；
      2) 主通道不包含 → 在主通道 + 次级通道里找包含该收盘的通道；多条时依次比较：
         a. 与持仓方向一致（多单→上升通道，空单→下降通道）；
         b. 最近仍包住价格：起点 start_index 更靠后（更近的结构）；
         c. 通道更窄；
      3) 都没有包含收盘的通道（或该周期没有通道）→ 返回 None，视为无法判断，不平仓。
    """
    cands, close = _fd_channel_candidates(sig)
    if not cands or close <= 0:
        return None
    main = next((c for c in cands if c["role"] == "主通道"), None)
    chosen: dict[str, Any] | None = None
    if main is not None and main["contains"]:
        chosen = main
        pick = "主通道包含收盘"
    else:
        containing = [c for c in cands if c["contains"]]
        if not containing:
            return None
        want = "上升" if side == "long" else ("下降" if side == "short" else "")
        containing.sort(
            key=lambda c: (
                0 if (want and c["kind"].startswith(want)) else 1,
                -c["start_index"],
                c["upper"] - c["lower"],
            )
        )
        chosen = containing[0]
        aligned = bool(want and chosen["kind"].startswith(want))
        pick = f"主通道不含收盘，改用{chosen['role']}（{'与持仓方向一致' if aligned else '无同向通道，取最近包住价格者'}）"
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


def plan(ledger: "PaperLedger", signals: list[Signal], now: str) -> list[Decision]:
    """根据本轮已收盘合约结构信号给出纸面开平仓决定（不含 MACD/均线直接驱动）。"""
    near_k = float(getattr(ledger, "near_rail_atr", 0.4) or 0.4)
    allow_short = bool(ALLOW_REVERSE_SHORT)
    ledger.allow_reverse_short = allow_short
    # entry_mode four_door：跳过通道开仓；平仓/硬止损仍走本函数与 live hard stop
    four_door_mode = str(getattr(ledger, "entry_mode", "") or "").lower() == "four_door"

    by_key: dict[str, list[Signal]] = {}
    for sig in signals:
        if getattr(sig, "market", "") != SIM_MARKET:
            continue
        # 2026-12-09：1 分钟不参与平仓判断。1m 已禁止开仓，但仍会用 1m 硬止损平掉其他周期的仓。
        if str(getattr(sig, "interval", "") or "") == "1m":
            continue
        if sig.price is None or float(sig.price) <= 0:
            continue
        by_key.setdefault(_pos_key(sig.symbol, sig.market), []).append(sig)

    decisions: list[Decision] = []
    used_keys: set[str] = set()

    def accept(dec: Decision) -> None:
        if four_door_mode and dec.op in ("open_long", "open_short"):
            return
        if dec.fill_key in ledger.filled_keys or dec.fill_key in used_keys:
            return
        used_keys.add(dec.fill_key)
        decisions.append(dec)

    for pos_key, sigs in by_key.items():
        existing = ledger.positions.get(pos_key)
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
                                f"硬止损：{st['name']}浮亏达半宽或入场价10%上限。纸面已平多",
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
                                f"硬止损：{st['name']}空单浮亏达半宽或入场价10%上限。纸面已平空",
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
    if entry_mode == "four_door":
        mode = "四道门：仅「可交易机会」开仓；机会靠近/有分歧/等与1m不开；沿用半宽硬止损（有区宽时）"
        note = (
            f"纸面/非实盘；合约；下单口径保证金{margin}U×{lev}倍→名义{float(margin or 0)*float(lev or 0):.0f}U；"
            "开启时已挂机会不追开；同标的同周期同方向不重复；含VIP0 taker/滑点/资金费。"
        )
    else:
        mode = "结构行情：震荡贴边均值回归 / 趋势只做顺势真拐点（下降通道不开多、上升通道不开空）；MACD背离仅过滤；半宽硬止损≤10%"
        note = "只做合约；贴轨须现价仍有效；半宽硬止损按实时浮亏（最多亏入场价10%；不用24h/入场前影线假平）；含VIP0 taker/滑点/资金费。非实盘。"
    return {
        "running": bool(getattr(ledger, "sim_running", False)),
        "mode": mode,
        "entry_mode": entry_mode,
        "order_margin_usdt": margin,
        "leverage": lev,
        "allow_reverse_short": bool(ALLOW_REVERSE_SHORT),
        "started_at": getattr(ledger, "sim_started_at", None),
        "four_door_baseline_at": getattr(ledger, "four_door_baseline_at", None),
        "report_at": getattr(ledger, "sim_report_at", REPORT_AT),
        "markets": [SIM_MARKET],
        "note": note,
    }
