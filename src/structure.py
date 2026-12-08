"""通道（上升/下降平行通道）与横盘箱体（震荡区间）识别。

画法依据公开技术分析，而不是某张图的具体起笔或价位：
  - StockCharts ChartSchool「Price Channel」：主趋势线至少两个反应高/低点
    决定斜率；通道线（channel / return line）与之平行，理想情况对侧也有两点，
    至少用一个明显对侧摆动极值定位宽度。
  - 等距/平行通道（equidistant / parallel channel）：上升通道用至少两个更高的
    摆动低点做主趋势线，再把平行线移到其间最显著的摆动高点；下降通道相反
    （至少两个更低的摆动高点 + 对侧低点）。
  - 横盘不是斜通道：双方边界近似水平、各至少两次触及，画成矩形箱体
    （rectangle / trading range）。影线刺破后收盘回到内视为试探，不是破坏。
  - 只用已确认的明显摆动点（左右各 N 根，并过滤过近、过弱的点）。
  - 不要把几段独立结构硬连成一条又长又乱的通道；有多段就画多条（主通道 + 至多两条次级）。
  - 允许少量影线穿轨；结构破坏看收盘明显越出。突破后仍保留突破前的轨道，并识别回踩不破。
  - 回踩不破是向上突破后的确认，与「向下跌破箱体就卖」不是同一件事。仍不做上轨空。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd


@dataclass
class Swing:
    index: int
    price: float


@dataclass
class Channel:
    valid: bool
    reason: str
    kind: str = ""  # 下降 / 上升 / 横盘震荡
    upper_slope: float = 0.0
    upper_intercept: float = 0.0
    lower_slope: float = 0.0
    lower_intercept: float = 0.0
    width: float = 0.0
    inside_ratio: float = 0.0
    start_index: int = 0
    end_index: int = 0  # 画图延伸到的最后一根（通常是当前已收盘）
    fit_end_index: int = 0  # 拟合所用的最后一根（突破前）
    swing_highs: list[Swing] = field(default_factory=list)
    swing_lows: list[Swing] = field(default_factory=list)
    breakout: str | None = None  # "up" / "down" / None
    break_state: str | None = None  # pending_retest / false_break / true_turn
    breakout_index: int | None = None
    retest_hold: bool = False  # 仅真拐点（回踩后继续沿突破方向）
    retest_note: str = ""
    state_cn: str = "有效"
    score: float = -1e9
    role: str = "main"  # main | secondary
    alternates: list = field(default_factory=list)

    def upper_at(self, i: int | float) -> float:
        return self.upper_slope * float(i) + self.upper_intercept

    def lower_at(self, i: int | float) -> float:
        return self.lower_slope * float(i) + self.lower_intercept

    @property
    def mid_at_end(self) -> float:
        i = self.end_index
        return (self.upper_at(i) + self.lower_at(i)) / 2.0


@dataclass
class Box:
    valid: bool
    reason: str
    top: float = 0.0
    bottom: float = 0.0
    start_index: int = 0
    end_index: int = 0
    height: float = 0.0
    inside_ratio: float = 0.0
    touches_top: int = 0
    touches_bot: int = 0
    breakout: str | None = None
    break_state: str | None = None
    breakout_index: int | None = None
    retest_hold: bool = False
    retest_note: str = ""
    state_cn: str = "有效"

    @property
    def mid(self) -> float:
        return (self.top + self.bottom) / 2.0


def find_swing_points(df: pd.DataFrame, n: int) -> tuple[list[Swing], list[Swing]]:
    """左右各 n 根确认的摆动高/低点。"""
    n = int(n)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    size = len(df)
    swing_highs: list[Swing] = []
    swing_lows: list[Swing] = []
    if size < 2 * n + 1:
        return swing_highs, swing_lows

    for i in range(n, size - n):
        window_h = highs[i - n : i + n + 1]
        window_l = lows[i - n : i + n + 1]
        if highs[i] >= window_h.max() and (window_h == highs[i]).sum() == 1:
            swing_highs.append(Swing(i, float(highs[i])))
        if lows[i] <= window_l.min() and (window_l == lows[i]).sum() == 1:
            swing_lows.append(Swing(i, float(lows[i])))
    return swing_highs, swing_lows




def _dedup_swings(swings: list[Swing], *, keep_high: bool, min_gap: int = 5) -> list[Swing]:
    """过近的摆动只保留更极端的一个，避免把小毛刺当成结构点。"""
    if not swings:
        return []
    ordered = sorted(swings, key=lambda s: s.index)
    out: list[Swing] = [ordered[0]]
    for sw in ordered[1:]:
        prev = out[-1]
        if sw.index - prev.index < min_gap:
            if keep_high and sw.price >= prev.price:
                out[-1] = sw
            elif (not keep_high) and sw.price <= prev.price:
                out[-1] = sw
            continue
        out.append(sw)
    return out


def _significant_swings(
    highs: list[Swing], lows: list[Swing], atr: float, min_prom_atr: float = 0.45
) -> tuple[list[Swing], list[Swing]]:
    """只保留相对对侧有足够幅度的明显摆动高/低点。"""
    thr = min_prom_atr * atr
    hi_out: list[Swing] = []
    lo_out: list[Swing] = []
    for h in highs:
        nearby = [l for l in lows if abs(l.index - h.index) <= 24]
        if not nearby:
            nearby = lows
        if nearby and (h.price - min(l.price for l in nearby)) >= thr:
            hi_out.append(h)
    for l in lows:
        nearby = [h for h in highs if abs(h.index - l.index) <= 24]
        if not nearby:
            nearby = highs
        if nearby and (max(h.price for h in nearby) - l.price) >= thr:
            lo_out.append(l)
    return hi_out, lo_out


def _pierce_tol(atr: float, width: float, ch_cfg: dict) -> float:
    pierce_atr = float(ch_cfg.get("pierce_atr", 0.35))
    pierce_width = float(ch_cfg.get("pierce_width", 0.10))
    return max(pierce_atr * atr, pierce_width * max(width, 0.0))


def _invalid_channel(reason: str) -> Channel:
    return Channel(valid=False, reason=reason)


def _count_touches(swings: list[Swing], slope: float, intercept: float, tol: float, t0: int, t1: int) -> list[Swing]:
    hits: list[Swing] = []
    for s in swings:
        if s.index < t0 - 2 or s.index > t1 + 8:
            continue
        if abs(s.price - (slope * s.index + intercept)) <= tol:
            hits.append(s)
    return hits


def _build_parallel_channel(
    a: Swing,
    b: Swing,
    opp: list[Swing],
    base_swings: list[Swing],
    kind: str,
    atr: float,
    last: int,
    ch_cfg: dict,
    df: pd.DataFrame,
) -> Channel | None:
    """主趋势线由两点决定斜率，对侧平行线落到最显著的对侧摆动极值。"""
    if b.index - a.index < 8:
        return None
    slope = (b.price - a.price) / float(b.index - a.index)
    min_drop_atr = float(ch_cfg.get("min_drop_atr", 0.8))
    min_width_atr = float(ch_cfg.get("min_width_atr", 0.8))
    max_width_atr = float(ch_cfg.get("max_width_atr", 12.0))
    min_inside = float(ch_cfg.get("min_inside_ratio", 0.70))
    if kind == "下降" and slope >= 0:
        return None
    if kind == "上升" and slope <= 0:
        return None
    if abs(slope) * (b.index - a.index) < min_drop_atr * atr:
        return None

    intercept_base = a.price - slope * a.index
    # 对侧点优先取两个基点之间（教科书 intervening），并略向两侧放宽
    lo_i = a.index - 4
    hi_i = b.index + 12
    cands = [s for s in opp if lo_i <= s.index <= hi_i]
    if not cands:
        return None

    def resid(s: Swing) -> float:
        return s.price - (slope * s.index + intercept_base)

    if kind == "下降":
        opp_pt = min(cands, key=resid)
        if resid(opp_pt) > -min_width_atr * atr:
            return None
        intercept_h = intercept_base
        intercept_l = opp_pt.price - slope * opp_pt.index
        base_is_upper = True
    else:
        opp_pt = max(cands, key=resid)
        if resid(opp_pt) < min_width_atr * atr:
            return None
        intercept_l = intercept_base
        intercept_h = opp_pt.price - slope * opp_pt.index
        base_is_upper = False

    if intercept_h <= intercept_l:
        return None

    t0 = int(min(a.index, opp_pt.index, b.index))
    t1_touch = int(max(a.index, opp_pt.index, b.index))
    mid = (t0 + t1_touch) / 2.0
    width = (slope * mid + intercept_h) - (slope * mid + intercept_l)
    if width <= 0 or width < min_width_atr * atr or width > max_width_atr * atr:
        return None

    touch_tol = max(0.30 * atr, 0.08 * width)
    # 后续同侧摆动若仍贴线，视为确认并延伸；若明显切穿则结构结束
    for s in base_swings:
        if s.index <= t1_touch:
            continue
        line = slope * s.index + intercept_base
        if abs(s.price - line) <= touch_tol:
            t1_touch = s.index
        elif (base_is_upper and s.price > line + touch_tol) or ((not base_is_upper) and s.price < line - touch_tol):
            break

    base_hits = _count_touches(base_swings, slope, intercept_base, touch_tol, t0, t1_touch)
    ret_int = intercept_l if base_is_upper else intercept_h
    ret_hits = _count_touches(opp, slope, ret_int, touch_tol, t0, t1_touch)
    if len(base_hits) < 2 or len(ret_hits) < 1:
        return None

    # 内含率只算通道体（最后确认点之前），影线可轻微穿轨
    t1_fit = min(last, t1_touch)
    tol = _pierce_tol(atr, width, ch_cfg)
    window = df.iloc[t0 : t1_fit + 1]
    if window.empty:
        return None
    positions = np.arange(t0, t1_fit + 1, dtype=float)
    upper = slope * positions + intercept_h
    lower = slope * positions + intercept_l
    highs_w = window["high"].to_numpy(dtype=float)
    lows_w = window["low"].to_numpy(dtype=float)
    closes_w = window["close"].to_numpy(dtype=float)
    wick_ok = (highs_w <= upper + tol) & (lows_w >= lower - tol)
    close_ok = (closes_w <= upper + 0.35 * tol) & (closes_w >= lower - 0.35 * tol)
    inside = wick_ok | close_ok
    inside_ratio = float(inside.mean()) if len(inside) else 0.0
    if inside_ratio < min_inside:
        return None

    # 最后确认点之后，若收盘仍在轨内则把画线延伸到破坏前
    fit_end = t1_fit
    for i in range(t1_fit + 1, last + 1):
        cl = float(df["close"].iloc[i])
        up = slope * i + intercept_h
        lo = slope * i + intercept_l
        if cl > up + 0.35 * tol or cl < lo - 0.35 * tol:
            break
        fit_end = i

    span = max(fit_end - t0, 1)
    last_touch_r = t1_touch / max(last, 1)
    last_close = float(df["close"].iloc[last])
    up_now = slope * last + intercept_h
    lo_now = slope * last + intercept_l
    near_now = 1.0 if (lo_now - 1.2 * atr) <= last_close <= (up_now + 1.2 * atr) else 0.0
    # t1902：一眼更像通道——双侧触及、包络干净；不因「更早/更晚」加减分，也不奖励过窄的贴身细通道。
    n_base = len(base_hits)
    n_ret = len(ret_hits)
    balance = min(n_base, n_ret)
    w_atr = (width / atr) if atr and atr > 0 else 0.0
    if w_atr < 1.5:
        width_q = -1.8  # 过窄，像贴在最近小波段上的细带
    elif w_atr > 9.0:
        width_q = -1.0  # 过宽，包得太松
    else:
        width_q = 1.0 - abs(w_atr - 4.5) / 8.0
    score = (
        3.0 * min(balance, 5)
        + 1.2 * min(n_base + n_ret, 10)
        + inside_ratio * 8.0
        + (1.5 if n_base >= 2 and n_ret >= 2 else 0.0)
        + last_touch_r * 2.0
        + near_now * 1.0
        + width_q
    )
    reason = f"{kind}通道有效"
    return Channel(
        valid=True,
        reason=reason,
        kind=kind,
        upper_slope=slope,
        upper_intercept=intercept_h,
        lower_slope=slope,
        lower_intercept=intercept_l,
        width=float(width),
        inside_ratio=inside_ratio,
        start_index=t0,
        end_index=last,
        fit_end_index=int(fit_end),
        swing_highs=list(base_hits if kind == "下降" else ret_hits),
        swing_lows=list(ret_hits if kind == "下降" else base_hits),
        score=score,
    )


def _candidate_channels(
    highs: list[Swing],
    lows: list[Swing],
    kind: str,
    atr: float,
    last: int,
    ch_cfg: dict,
    df: pd.DataFrame,
    max_span: int,
) -> list[Channel]:
    min_sep = 8
    if kind == "下降":
        bases, opp = highs, lows
        descending = True
    elif kind == "上升":
        bases, opp = lows, highs
        descending = False
    else:
        return []
    found: list[Channel] = []
    n = len(bases)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = bases[i], bases[j]
            sep = b.index - a.index
            if sep < min_sep or sep > max_span:
                continue
            if descending and b.price >= a.price:
                continue
            if (not descending) and b.price <= a.price:
                continue
            ch = _build_parallel_channel(a, b, opp, bases, kind, atr, last, ch_cfg, df)
            if ch is not None and ch.valid:
                found.append(ch)
    return found


def _overlap(a: Channel, b: Channel) -> float:
    lo = max(a.start_index, b.start_index)
    hi = min(a.fit_end_index or a.end_index, b.fit_end_index or b.end_index)
    if hi <= lo:
        return 0.0
    span = max((a.fit_end_index or a.end_index) - a.start_index, (b.fit_end_index or b.end_index) - b.start_index, 1)
    return (hi - lo) / span


def _is_dup(a: Channel, b: Channel) -> bool:
    if a.kind != b.kind:
        return False
    if _overlap(a, b) < 0.55:
        return False
    sa = (a.upper_slope + a.lower_slope) / 2.0
    sb = (b.upper_slope + b.lower_slope) / 2.0
    denom = abs(sa) + abs(sb) + 1e-12
    if abs(sa - sb) / denom > 0.28:
        return False
    # 几乎同一对轨道
    mid = (max(a.start_index, b.start_index) + min(a.fit_end_index, b.fit_end_index)) / 2.0
    return abs(a.upper_at(mid) - b.upper_at(mid)) < 0.6 * max(a.width, b.width, 1e-9)



BREAK_STATE_CN = {
    None: "有效",
    "pending_retest": "突破待回踩",
    "false_break": "假突破",
    "true_turn": "真拐点",
}


def _classify_break_sequence(df: pd.DataFrame, start: int, last: int, upper_at, lower_at, tol: float, near: float) -> dict:
    """首次收盘越出边界 → 突破待回踩；回踩后再顺着突破方向走出去 → 真拐点；
    回踩重新进入且站不回外侧 → 假突破（结构仍有效）。第一次刺破本身不是拐点。
    上升/下降、向上/向下对称。确认只用已收盘 K。
    """
    first_up = None
    first_down = None
    for i in range(start, last + 1):
        close = float(df["close"].iloc[i])
        if first_up is None and close > upper_at(i) + tol:
            first_up = i
        if first_down is None and close < lower_at(i) - tol:
            first_down = i
    empty = {
        "breakout": None,
        "break_state": None,
        "breakout_index": None,
        "retest_hold": False,
        "retest_note": "",
        "state_cn": "有效",
    }
    if first_up is None and first_down is None:
        return empty
    if first_up is not None and (first_down is None or first_up <= first_down):
        side = "up"
        brk = first_up
        break_level = float(upper_at(brk))
    else:
        side = "down"
        brk = first_down
        break_level = float(lower_at(brk))

    band = max(near, tol)
    touched_retest = False
    true_at = None
    inside_at = None
    for i in range(brk + 1, last + 1):
        close = float(df["close"].iloc[i])
        high = float(df["high"].iloc[i])
        low = float(df["low"].iloc[i])
        up = float(upper_at(i))
        lo = float(lower_at(i))
        if side == "up":
            rails = [up, break_level]
            rail = min(rails)
            touched = any((low <= s + near) and (low >= s - band) for s in rails)
            other_ok = close > lo + 0.35 * tol
            outside = close > rail + 0.25 * tol
            well_inside = close < rail - band
        else:
            rails = [lo, break_level]
            rail = max(rails)
            touched = any((high >= s - near) and (high <= s + band) for s in rails)
            other_ok = close < up - 0.35 * tol
            outside = close < rail - 0.25 * tol
            well_inside = close > rail + band
        if not other_ok:
            # 回踩已破另一侧，结构破坏方向反转，仍只标待回踩/假突破以外的反向突破由第一次方向决定
            inside_at = i
            continue
        if touched:
            touched_retest = True
            if outside:
                true_at = i
                break
        elif touched_retest and outside:
            true_at = i
            break
        if well_inside:
            inside_at = i

    last_close = float(df["close"].iloc[last])
    last_up = float(upper_at(last))
    last_lo = float(lower_at(last))
    if side == "up":
        last_inside = last_close <= last_up + 0.25 * tol
    else:
        last_inside = last_close >= last_lo - 0.25 * tol

    if true_at is not None and not last_inside:
        state = "true_turn"
        note = "回踩不破后继续沿突破方向走出，真拐点"
    elif last_inside:
        state = "false_break"
        note = "突破后回踩重新进入，未站回外侧，假突破"
    else:
        state = "pending_retest"
        note = "已收盘突破，待回踩确认（不是拐点）"

    return {
        "breakout": side,
        "break_state": state,
        "breakout_index": int(brk),
        "retest_hold": state == "true_turn",
        "retest_note": note,
        "state_cn": BREAK_STATE_CN[state],
    }


def _apply_break_result(obj, result: dict, valid_reason: str) -> None:
    obj.breakout = result["breakout"]
    obj.break_state = result["break_state"]
    obj.breakout_index = result["breakout_index"]
    obj.retest_hold = bool(result["retest_hold"])
    obj.retest_note = result["retest_note"] or ""
    obj.state_cn = result["state_cn"]
    if result["break_state"]:
        obj.reason = f"{valid_reason} · {result['state_cn']}"
    else:
        obj.reason = valid_reason


def _annotate_breakout_retest(ch: Channel, df: pd.DataFrame, cfg: dict) -> None:
    """拟合之后标注突破待回踩 / 假突破 / 真拐点。刚刺破不否结构，也不当作拐点。"""
    if not ch.valid or df.empty:
        return
    ch_cfg = cfg.get("channel") or {}
    last = len(df) - 1
    atr = float(df["atr"].iloc[last]) if "atr" in df.columns else ch.width / 3.0
    if not np.isfinite(atr) or atr <= 0:
        atr = max(ch.width / 3.0, 1e-9)
    tol = _pierce_tol(atr, ch.width, ch_cfg)
    near = float((cfg.get("buy") or {}).get("near_rail_atr", 0.4)) * atr
    start = min(last, max(int(ch.fit_end_index or ch.start_index), int(ch.start_index)))
    result = _classify_break_sequence(df, start, last, ch.upper_at, ch.lower_at, tol, near)
    _apply_break_result(ch, result, f"{ch.kind}通道有效")


def fit_price_channel(df: pd.DataFrame, cfg: dict) -> Channel:
    """按标准等距通道规则识别主通道，必要时附加 1–2 条更早的独立通道。"""
    ch_cfg = cfg.get("channel", {})
    n = int(cfg.get("swing_n", 5))
    lookback = int(ch_cfg.get("lookback", 80))
    secondary_lb = int(ch_cfg.get("secondary_lookback", 140))
    # 只扩大候选池，避免漏掉更像通道的结构；排序不再按跨度/起点早晚。
    trend_lb = max(secondary_lb, 240)

    if df is None or df.empty or "atr" not in df.columns or len(df) < 30:
        return _invalid_channel("无有效通道（数据不足）")

    last = len(df) - 1
    atr = float(df["atr"].iloc[last])
    if not np.isfinite(atr) or atr <= 0:
        return _invalid_channel("无有效通道（ATR 无效）")

    highs_all, lows_all = find_swing_points(df, n)
    start = max(0, last + 1 - max(lookback, secondary_lb, trend_lb, 80))
    highs = [s for s in highs_all if s.index >= start]
    lows = [s for s in lows_all if s.index >= start]
    highs = _dedup_swings(highs, keep_high=True)
    lows = _dedup_swings(lows, keep_high=False)
    highs, lows = _significant_swings(highs, lows, atr)

    found: list[Channel] = []
    # 近期与更长窗口都只用来产生候选；最终用视觉通道感挑选，不把短窗口结果当主通道优先。
    searches = [
        (max(0, last + 1 - lookback), lookback),
        (max(0, last + 1 - trend_lb), trend_lb),
    ]
    for w_start, max_span in searches:
        hi = [s for s in highs if s.index >= w_start]
        lo = [s for s in lows if s.index >= w_start]
        bucket: list[Channel] = []
        for kind in ("下降", "上升"):
            bucket.extend(_candidate_channels(hi, lo, kind, atr, last, ch_cfg, df, max_span=max_span))
        found.extend(bucket)

    if not found:
        return _invalid_channel("无有效通道（未形成足够清晰的下跌或上升平行通道）")

    for ch in found:
        _annotate_breakout_retest(ch, df, cfg)

    def _rank(ch: Channel) -> tuple:
        # t1902：主通道看一眼是否更像通道（平行等距已由拟合保证，这里比双侧触及、包络干净、宽度是否得体）。
        # 不按起点更早/更晚或跨度大小排序。未破或假突破仍优先于待回踩/真拐点。
        st = getattr(ch, "break_state", None)
        last_close = float(df["close"].iloc[last])
        up_now = ch.upper_at(last)
        lo_now = ch.lower_at(last)
        contains = lo_now <= last_close <= up_now
        intact = 1 if (st in (None, "false_break") or (st is None and ch.breakout is None) or contains) and st not in ("pending_retest", "true_turn") else 0
        if contains and st not in ("pending_retest", "true_turn"):
            intact = 1
        dist = min(abs(last_close - up_now), abs(last_close - lo_now), abs(last_close - (up_now + lo_now) / 2.0))
        return (intact, ch.score if intact else -int(dist), ch.score)

    # 去重保留视觉通道感更好的候选；避免短窗口先入池后，把更像通道的长结构当重复扔掉。
    unique: list[Channel] = []
    for ch in sorted(found, key=_rank, reverse=True):
        if not any(_is_dup(ch, prev) for prev in unique):
            unique.append(ch)
    found = unique
    main = found[0]
    main.role = "main"
    extras: list[Channel] = []
    for ch in found[1:]:
        if len(extras) >= 2:
            break
        if _overlap(ch, main) > 0.70 and ch.kind == main.kind:
            continue
        ch.role = "secondary"
        extras.append(ch)
    main.alternates = extras
    return main


def fit_descending_channel(df: pd.DataFrame, cfg: dict) -> Channel:
    """兼容旧接口：返回主通道（不限于下降）。"""
    return fit_price_channel(df, cfg)


def find_structure_guides(df: pd.DataFrame, cfg: dict, channels: list, box) -> list[dict]:
    """少量趋势线与水平支撑/阻力，不把图塞满。"""
    if df is None or df.empty or "atr" not in df.columns or len(df) < 30:
        return []
    n = int(cfg.get("swing_n", 5))
    last = len(df) - 1
    atr = float(df["atr"].iloc[last])
    if not np.isfinite(atr) or atr <= 0:
        return []
    highs, lows = find_swing_points(df, n)
    start = max(0, last + 1 - 160)
    highs = [s for s in highs if s.index >= start]
    lows = [s for s in lows if s.index >= start]
    guides: list[dict] = []

    # 水平支撑/阻力：多次触及的摆动价位
    levels: list[tuple[float, int, int, int]] = []  # price, touches, first, last
    pts = [(s, "h") for s in highs] + [(s, "l") for s in lows]
    used = [False] * len(pts)
    for i, (s, _side) in enumerate(pts):
        if used[i]:
            continue
        cluster = [s]
        used[i] = True
        for j in range(i + 1, len(pts)):
            if used[j]:
                continue
            if abs(pts[j][0].price - s.price) <= 0.45 * atr:
                cluster.append(pts[j][0])
                used[j] = True
        if len(cluster) < 2:
            continue
        price = float(np.median([c.price for c in cluster]))
        # 不要与箱体上下沿重复
        if box is not None and getattr(box, "valid", False):
            if abs(price - box.top) <= 0.4 * atr or abs(price - box.bottom) <= 0.4 * atr:
                continue
        first = min(c.index for c in cluster)
        last_i = max(c.index for c in cluster)
        levels.append((price, len(cluster), first, last_i))
    levels.sort(key=lambda x: (-x[1], -x[3]))
    for price, touches, first, last_i in levels[:3]:
        guides.append({
            "kind": "sr",
            "price": price,
            "start_index": int(first),
            "end_index": int(max(last_i, last)),
            "label": "阻力/支撑",
        })

    # 一条额外趋势线：用未被主通道占用的两个近期同向摆动点
    main = channels[0] if channels else None
    if main is not None and getattr(main, "valid", False):
        rail_hi = {(s.index, round(s.price, 6)) for s in (main.swing_highs or [])}
        leftovers = [s for s in highs if (s.index, round(s.price, 6)) not in rail_hi and last - 120 <= s.index <= last]
        if len(leftovers) >= 2:
            a, b = leftovers[-2], leftovers[-1]
            if b.index - a.index >= 8:
                guides.append({
                    "kind": "trend",
                    "start_index": int(a.index),
                    "end_index": int(min(last, b.index + 6)),
                    "start_price": float(a.price),
                    "end_price": float(b.price),
                    "label": "趋势线",
                })
    return guides[:5]


def _cluster_by_price(swings: list[Swing], thresh: float) -> list[list[Swing]]:
    if not swings:
        return []
    ordered = sorted(swings, key=lambda s: s.price)
    clusters: list[list[Swing]] = [[ordered[0]]]
    for sw in ordered[1:]:
        mean_p = sum(x.price for x in clusters[-1]) / len(clusters[-1])
        if sw.price - mean_p <= thresh:
            clusters[-1].append(sw)
        else:
            clusters.append([sw])
    return clusters



def _linfit(xs: np.ndarray, ys: np.ndarray) -> tuple[float, float, float, float]:
    if len(xs) < 2 or float(np.std(xs)) < 1e-12:
        return 0.0, float(np.mean(ys) if len(ys) else 0.0), 0.0, 0.0
    slope, intercept = np.polyfit(xs, ys, 1)
    yhat = slope * xs + intercept
    resid = ys - yhat
    ss_res = float(np.sum(resid ** 2))
    ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
    r2 = 0.0 if ss_tot < 1e-18 else 1.0 - ss_res / ss_tot
    mae = float(np.mean(np.abs(resid)))
    return float(slope), float(intercept), float(r2), mae


def _flat_enough(swings: list[Swing], window_len: int, atr: float, flat_drift_atr: float) -> bool:
    if len(swings) < 2:
        return True
    xs = np.array([s.index for s in swings], dtype=float)
    ys = np.array([s.price for s in swings], dtype=float)
    slope, _intercept, _r2, _mae = _linfit(xs, ys)
    drift = abs(slope) * window_len
    return drift <= flat_drift_atr * atr


def _invalid_box(reason: str) -> Box:
    return Box(valid=False, reason=reason)


def _annotate_box_retest(box: Box, df: pd.DataFrame, cfg: dict) -> None:
    if not box.valid or df.empty:
        return
    last = len(df) - 1
    atr = float(df["atr"].iloc[last]) if "atr" in df.columns else box.height / 3.0
    if not np.isfinite(atr) or atr <= 0:
        atr = max(box.height / 3.0, 1e-9)
    box_cfg = cfg.get("box") or {}
    tol = float(box_cfg.get("pierce_atr", 0.45)) * atr
    near = float((cfg.get("buy") or {}).get("near_rail_atr", 0.4)) * atr
    start = min(last, max(int(box.end_index) + 1, int(box.start_index)))
    result = _classify_break_sequence(
        df, start, last, lambda i: box.top, lambda i: box.bottom, tol, near
    )
    _apply_break_result(box, result, "横盘箱体有效")


def find_horizontal_box(df: pd.DataFrame, cfg: dict, exclude_last: int = 1) -> Box:
    """在近 20–60 根（默认不含最后 exclude_last 根）中寻找横盘箱体。"""
    box_cfg = cfg.get("box", {})
    n = int(cfg.get("swing_n", 5))
    min_lb = int(box_cfg.get("min_lookback", 20))
    max_lb = int(box_cfg.get("max_lookback", 60))
    cluster_atr = float(box_cfg.get("cluster_atr", 0.5))
    min_touches = int(box_cfg.get("min_touches", 2))
    flat_drift_atr = float(box_cfg.get("flat_drift_atr", 0.7))
    min_height_atr = float(box_cfg.get("min_height_atr", 0.7))
    max_height_atr = float(box_cfg.get("max_height_atr", 8.0))
    min_inside = float(box_cfg.get("min_inside_ratio", 0.55))
    pierce_atr = float(box_cfg.get("pierce_atr", 0.45))

    if df is None or df.empty or "atr" not in df.columns:
        return _invalid_box("无有效箱体（数据不足）")

    end = len(df) - int(exclude_last)
    work = df.iloc[:end]
    if len(work) < min_lb + 2:
        return _invalid_box("无有效箱体（K 线不足）")

    atr = float(df["atr"].iloc[end - 1] if end >= 1 else df["atr"].iloc[-1])
    if not np.isfinite(atr) or atr <= 0:
        return _invalid_box("无有效箱体（ATR 无效）")

    all_highs, all_lows = find_swing_points(work, n)
    best: Box | None = None
    best_score = -1e9

    for w in range(min_lb, min(max_lb, len(work)) + 1):
        start = len(work) - w
        highs = [s for s in all_highs if s.index >= start]
        lows = [s for s in all_lows if s.index >= start]
        if len(highs) < min_touches or len(lows) < min_touches:
            continue

        thresh = cluster_atr * atr
        h_clusters = [c for c in _cluster_by_price(highs, thresh) if len(c) >= min_touches]
        l_clusters = [c for c in _cluster_by_price(lows, thresh) if len(c) >= min_touches]
        if not h_clusters or not l_clusters:
            continue

        top_cluster = max(h_clusters, key=lambda c: sum(s.price for s in c) / len(c))
        bot_cluster = min(l_clusters, key=lambda c: sum(s.price for s in c) / len(c))
        top = float(np.median([s.price for s in top_cluster]))
        bottom = float(np.median([s.price for s in bot_cluster]))
        height = top - bottom
        if height < min_height_atr * atr or height > max_height_atr * atr:
            continue
        if not _flat_enough(top_cluster, w, atr, flat_drift_atr):
            continue
        if not _flat_enough(bot_cluster, w, atr, flat_drift_atr):
            continue

        window = work.iloc[start:]
        tol = pierce_atr * atr
        highs_w = window["high"].to_numpy(dtype=float)
        lows_w = window["low"].to_numpy(dtype=float)
        closes_w = window["close"].to_numpy(dtype=float)
        wick_ok = (highs_w <= top + tol) & (lows_w >= bottom - tol)
        close_ok = (closes_w <= top + 0.35 * tol) & (closes_w >= bottom - 0.35 * tol)
        inside = wick_ok | close_ok
        inside_ratio = float(inside.mean()) if len(inside) else 0.0
        if inside_ratio < min_inside:
            continue

        touches_top = len(top_cluster)
        touches_bot = len(bot_cluster)
        drift_top = 0.0
        if len(top_cluster) >= 2:
            xs = np.array([s.index for s in top_cluster], dtype=float)
            ys = np.array([s.price for s in top_cluster], dtype=float)
            slope, _, _, _ = _linfit(xs, ys)
            drift_top = abs(slope) * w / atr
        mid_pref = 1.0 - abs((w - 40) / 40.0)
        score = (
            touches_top * 1.5
            + touches_bot * 1.5
            + inside_ratio * 8.0
            + mid_pref * 1.5
            - drift_top
        )
        if score > best_score:
            best_score = score
            best = Box(
                valid=True,
                reason="横盘箱体有效",
                top=top,
                bottom=bottom,
                start_index=start,
                end_index=end - 1,
                height=height,
                inside_ratio=inside_ratio,
                touches_top=touches_top,
                touches_bot=touches_bot,
            )

    if best is None:
        return _invalid_box("无有效箱体（近 20–60 根未形成走平、高度合理的箱体）")
    _annotate_box_retest(best, df, cfg)
    return best
