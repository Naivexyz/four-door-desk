"""买卖规则：以通道/箱体策略为底，叠加 EMA、RSI、成交量与多周期共振。

主规则（不推翻）：
    - 下降通道下轨附近买；上升通道下轨/回踩买。
    - 箱体或上升/横盘通道向下跌破卖。
    - 上轨先不做空。
    - 「回踩不破」是向上突破后的回踩确认，用作买/持有强化，
      与「向下跌破就卖」不是同一方向的信号。
    - 通道/箱体结构定方向；MACD / EMA20 / 均线交叉只作质量对照，不单独定方向，也不凭它们升级为「强烈」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from .structure import Box, Channel, find_horizontal_box, fit_price_channel


MARKET_CN = {
    "spot": "现货",
    "futures_um": "合约",
}

INTERVAL_CN = {
    "1m": "1分钟",
    "5m": "5分钟",
    "15m": "15分钟",
    "30m": "30分钟",
    "1h": "1小时",
    "4h": "4小时",
    "1d": "日线",
}

ENTRY_INTERVALS = ("15m", "1h")
DIRECTION_INTERVALS = ("4h", "1d")

def _num(value, default=None):
    """把 pandas NA / NaN 转成普通 float，避免 float(pd.NA) 抛错。"""
    try:
        if value is None:
            return default
        if value != value:  # NaN
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


BUY_ACTIONS = {"该买", "强烈该买"}
SELL_ACTIONS = {"该卖", "强烈该卖"}


@dataclass
class Signal:
    action: str  # 该买 / 该卖 / 强烈该买 / 强烈该卖 / 观望
    symbol: str
    market: str
    interval: str
    price: float
    bar_time: str
    reasons: list[str] = field(default_factory=list)
    strengthened: bool = False
    suppressed: bool = False
    resonance: bool = False
    channel: Channel | None = None
    box: Box | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    @property
    def market_cn(self) -> str:
        return MARKET_CN.get(self.market, self.market)

    @property
    def interval_cn(self) -> str:
        return INTERVAL_CN.get(self.interval, self.interval)

    @property
    def base_action(self) -> str:
        if self.action in BUY_ACTIONS:
            return "该买"
        if self.action in SELL_ACTIONS:
            return "该卖"
        return "观望"


def _fmt_time(ts) -> str:
    if ts is None or (isinstance(ts, float) and pd.isna(ts)):
        return "-"
    try:
        return pd.Timestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)


def _macd_golden(df: pd.DataFrame, i: int, lookback: int) -> tuple[bool, str]:
    start = max(1, i - lookback + 1)
    crossed = False
    hist_turn = False
    for j in range(start, i + 1):
        prev_d, prev_a = float(df["dif"].iloc[j - 1]), float(df["dea"].iloc[j - 1])
        cur_d, cur_a = float(df["dif"].iloc[j]), float(df["dea"].iloc[j])
        if prev_d <= prev_a and cur_d > cur_a:
            crossed = True
        prev_h, cur_h = float(df["macd_hist"].iloc[j - 1]), float(df["macd_hist"].iloc[j])
        if prev_h <= 0 and cur_h > 0:
            hist_turn = True
    parts = []
    if crossed:
        parts.append("MACD金叉（DIF上穿DEA）")
    if hist_turn:
        parts.append("MACD柱状图由负转正")
    return (crossed or hist_turn), "，".join(parts)


def _macd_death(df: pd.DataFrame, i: int) -> bool:
    if i < 1:
        return False
    prev_d, prev_a = float(df["dif"].iloc[i - 1]), float(df["dea"].iloc[i - 1])
    cur_d, cur_a = float(df["dif"].iloc[i]), float(df["dea"].iloc[i])
    return prev_d >= prev_a and cur_d < cur_a


def _macd_divergence_hint(df: pd.DataFrame, i: int, lookback: int = 40) -> dict[str, Any]:
    """用已有 MACD 柱与价格摆动做常规背离提示，只供纸面开仓质量过滤，本身不发单。"""
    out: dict[str, Any] = {
        "bullish": False,
        "bearish": False,
        "price_lower_low": False,
        "price_higher_high": False,
        "hist_falling": False,
        "hist_rising": False,
        "hist": None,
        "note": "",
    }
    if df is None or i < 10 or "macd_hist" not in df.columns:
        return out
    try:
        hist_now = float(df["macd_hist"].iloc[i])
    except (TypeError, ValueError):
        return out
    out["hist"] = hist_now
    if i >= 3:
        try:
            h3 = float(df["macd_hist"].iloc[i - 3])
            out["hist_falling"] = bool(hist_now < h3 and hist_now < 0)
            out["hist_rising"] = bool(hist_now > h3 and hist_now > 0)
        except (TypeError, ValueError):
            pass

    j0 = max(0, i - int(lookback))
    swing_lows: list[tuple[int, float, float]] = []
    swing_highs: list[tuple[int, float, float]] = []
    for j in range(j0 + 2, max(j0 + 2, i - 1)):
        try:
            lo = float(df["low"].iloc[j])
            hi = float(df["high"].iloc[j])
            hist = float(df["macd_hist"].iloc[j])
            lo_l1 = float(df["low"].iloc[j - 1])
            lo_r1 = float(df["low"].iloc[j + 1])
            hi_l1 = float(df["high"].iloc[j - 1])
            hi_r1 = float(df["high"].iloc[j + 1])
        except (TypeError, ValueError):
            continue
        if lo <= lo_l1 and lo <= lo_r1:
            ok = True
            if j - 2 >= 0 and j + 2 <= i:
                try:
                    ok = lo <= float(df["low"].iloc[j - 2]) and lo <= float(df["low"].iloc[j + 2])
                except (TypeError, ValueError):
                    ok = True
            if ok:
                swing_lows.append((j, lo, hist))
        if hi >= hi_l1 and hi >= hi_r1:
            ok = True
            if j - 2 >= 0 and j + 2 <= i:
                try:
                    ok = hi >= float(df["high"].iloc[j - 2]) and hi >= float(df["high"].iloc[j + 2])
                except (TypeError, ValueError):
                    ok = True
            if ok:
                swing_highs.append((j, hi, hist))

    def _thin(pts: list[tuple[int, float, float]], mode: str) -> list[tuple[int, float, float]]:
        kept: list[tuple[int, float, float]] = []
        for p in pts:
            if not kept or p[0] - kept[-1][0] >= 3:
                kept.append(p)
                continue
            prev = kept[-1]
            if mode == "low" and p[1] <= prev[1]:
                kept[-1] = p
            elif mode == "high" and p[1] >= prev[1]:
                kept[-1] = p
        return kept

    swing_lows = _thin(swing_lows, "low")
    swing_highs = _thin(swing_highs, "high")
    if len(swing_lows) >= 2:
        a, b = swing_lows[-2], swing_lows[-1]
        if b[1] < a[1]:
            out["price_lower_low"] = True
            if b[2] > a[2]:
                out["bullish"] = True
    if len(swing_highs) >= 2:
        a, b = swing_highs[-2], swing_highs[-1]
        if b[1] > a[1]:
            out["price_higher_high"] = True
            if b[2] < a[2]:
                out["bearish"] = True
    notes: list[str] = []
    if out["bullish"]:
        notes.append("MACD柱与价格底背离")
    if out["bearish"]:
        notes.append("MACD柱与价格顶背离")
    if out["hist_falling"] and not out["bullish"]:
        notes.append("MACD柱下行扩大")
    if out["hist_rising"] and not out["bearish"]:
        notes.append("MACD柱上行扩大")
    out["note"] = "，".join(notes)
    return out


def _ema_structure(df: pd.DataFrame, i: int) -> dict[str, Any]:
    e20 = _num(df["ema"].iloc[i])
    e50 = _num(df["ema50"].iloc[i]) if "ema50" in df.columns else e20
    e200 = _num(df["ema200"].iloc[i]) if "ema200" in df.columns else e50
    close = _num(df["close"].iloc[i])
    if e20 is None or e50 is None or e200 is None or close is None:
        return {"bull": False, "bear": False, "cross_up": False, "cross_down": False, "note": "均线数据不足"}
    bull = close > e20 and e20 > e50 and e50 > e200
    bear = close < e20 and e20 < e50 and e50 < e200
    cross_up = False
    cross_down = False
    if i >= 1 and "ema50" in df.columns:
        p20, p50 = _num(df["ema"].iloc[i - 1]), _num(df["ema50"].iloc[i - 1])
        if p20 is None or p50 is None:
            p20, p50 = e20, e50
        if p20 <= p50 and e20 > e50:
            cross_up = True
        if p20 >= p50 and e20 < e50:
            cross_down = True
    note = "均线多头排列（收盘>EMA20>EMA50>EMA200）" if bull else (
        "均线空头排列（收盘<EMA20<EMA50<EMA200）" if bear else "均线结构中性"
    )
    if cross_up:
        note += "，EMA20上穿EMA50"
    if cross_down:
        note += "，EMA20下穿EMA50"
    return {"bull": bull, "bear": bear, "cross_up": cross_up, "cross_down": cross_down, "note": note}


def _rsi_state(df: pd.DataFrame, i: int) -> dict[str, Any]:
    if "rsi" not in df.columns or i < 1:
        return {"value": None, "oversold_bounce": False, "overbought_fade": False, "note": "RSI数据不足"}
    val = _num(df["rsi"].iloc[i])
    prev = _num(df["rsi"].iloc[i - 1])
    if val is None or prev is None:
        return {"value": None, "oversold_bounce": False, "overbought_fade": False, "note": "RSI数据不足"}
    # 近 3 根曾落入超卖/超买，再回头
    window = [_num(df["rsi"].iloc[j]) for j in range(max(0, i - 3), i + 1)]
    window = [v for v in window if v is not None] or [val]
    oversold_bounce = (min(window) <= 30 and val > prev and val <= 45) or (prev <= 30 and val > 30)
    overbought_fade = (max(window) >= 70 and val < prev and val >= 55) or (prev >= 70 and val < 70)
    if oversold_bounce:
        note = f"RSI从超卖区回升（{val:.1f}）"
    elif overbought_fade:
        note = f"RSI从超买区回落（{val:.1f}）"
    elif val <= 30:
        note = f"RSI超卖（{val:.1f}）"
    elif val >= 70:
        note = f"RSI超买（{val:.1f}）"
    else:
        note = f"RSI中性（{val:.1f}）"
    return {"value": val, "oversold_bounce": oversold_bounce, "overbought_fade": overbought_fade, "note": note}


def _volume_confirm(df: pd.DataFrame, i: int) -> dict[str, Any]:
    if "volume" not in df.columns or "vol_sma" not in df.columns:
        return {"ok": False, "note": "无成交量数据"}
    vol = _num(df["volume"].iloc[i], 0.0) or 0.0
    sma = _num(df["vol_sma"].iloc[i])
    if sma is None or sma <= 0:
        return {"ok": False, "note": "成交量均线不足"}
    sma_f = float(sma)
    ratio = vol / sma_f if sma_f else 0.0
    ok = ratio >= 1.4
    note = f"成交量{'放量' if ok else '未明显放量'}（{ratio:.2f}×20期均量）"
    return {"ok": ok, "ratio": ratio, "note": note}


def evaluate_bar(df: pd.DataFrame, cfg: dict, symbol: str, market: str, interval: str) -> Signal:
    """对单一交易对、单一市场、单一周期，用最后一根已收盘 K 线判定信号。"""
    empty = Signal(
        action="观望",
        symbol=symbol,
        market=market,
        interval=interval,
        price=0.0,
        bar_time="-",
        reasons=["数据不足，无法判定"],
    )
    if df is None or len(df) < 30:
        return empty

    i = len(df) - 1
    close = float(df["close"].iloc[i])
    low = float(df["low"].iloc[i])
    high = float(df["high"].iloc[i])
    ema20 = float(df["ema"].iloc[i])
    atr = float(df["atr"].iloc[i])
    bar_time = _fmt_time(df["open_time"].iloc[i])
    extras: dict[str, Any] = {
        "dif": float(df["dif"].iloc[i]),
        "dea": float(df["dea"].iloc[i]),
        "macd_hist": float(df["macd_hist"].iloc[i]),
        "ema": ema20,
        "atr": atr,
        "close": close,
        "high": high,
        "low": low,
        "bar_closed": True,
    }
    extras["macd_div"] = _macd_divergence_hint(df, i)
    if "ema50" in df.columns:
        extras["ema50"] = _num(df["ema50"].iloc[i])
    if "ema200" in df.columns:
        extras["ema200"] = _num(df["ema200"].iloc[i])
    if "rsi" in df.columns and df["rsi"].iloc[i] == df["rsi"].iloc[i]:
        extras["rsi"] = _num(df["rsi"].iloc[i])

    channel = fit_price_channel(df, cfg)
    box = find_horizontal_box(df, cfg, exclude_last=1)
    ema_s = _ema_structure(df, i)
    rsi_s = _rsi_state(df, i)
    vol_s = _volume_confirm(df, i)
    extras["ema_structure"] = ema_s
    extras["rsi_state"] = rsi_s
    extras["volume"] = vol_s
    extras["factors"] = []

    reasons: list[str] = []
    action = "观望"
    strengthened = False
    buy_cfg = cfg.get("buy", {})
    near_k = float(buy_cfg.get("near_rail_atr", 0.4))
    macd_lb = int(buy_cfg.get("macd_lookback_bars", 2))

    # —— 卖出：仅「真拐点」才当转折（第一次刺破只是突破待回踩，假突破则结构仍有效）——
    sell = False
    extras["box_state"] = getattr(box, "state_cn", "") if box.valid else ""
    extras["channel_state"] = getattr(channel, "state_cn", "") if channel.valid else ""
    if box.valid:
        bstate = getattr(box, "break_state", None)
        extras["box_top"] = float(box.top)
        extras["box_bottom"] = float(box.bottom)
        extras["box_height"] = float(box.height or (box.top - box.bottom))
        extras["box_break_state"] = bstate
        extras["box_note"] = box.reason or f"箱体 {box.bottom:.4f}–{box.top:.4f}"
        if bstate == "true_turn" and box.breakout == "down":
            sell = True
            reasons.append("箱体向下真拐点（回踩后继续跌破）")
            # MACD / EMA20 只作质量对照，不再「加强」或改方向
            death = _macd_death(df, i)
            below_ema = close < ema20
            qbits = []
            if death:
                qbits.append("MACD死叉（对照）")
            if below_ema:
                qbits.append("跌破EMA20（对照）")
            if qbits:
                reasons.append("质量对照：" + "、".join(qbits))
        elif bstate == "pending_retest":
            extras["box_note"] = "箱体突破待回踩"
        elif bstate == "false_break":
            extras["box_note"] = "箱体假突破，结构仍有效"

    if channel.valid and atr > 0 and i >= 1:
        lower = channel.lower_at(i)
        prev_lower = channel.lower_at(i - 1)
        prev_close = float(df["close"].iloc[i - 1])
        extras["channel_lower"] = lower
        extras["channel_upper"] = channel.upper_at(i)
        extras["channel_kind"] = channel.kind
        extras["channel_breakout"] = channel.breakout
        extras["channel_retest_hold"] = channel.retest_hold
        # 第一次刺破只标待回踩，不作为卖出拐点；真拐点（回踩后再顺着跌破方向走）才卖。
        cstate = getattr(channel, "break_state", None)
        extras["channel_state"] = getattr(channel, "state_cn", "") or ""
        if cstate == "true_turn" and channel.breakout == "down" and not sell:
            sell = True
            reasons.append(f"{channel.kind}通道向下真拐点")
        elif cstate == "pending_retest":
            extras["channel_note"] = "通道突破待回踩"
        elif cstate == "false_break":
            extras["channel_note"] = "通道假突破，结构仍有效"

    # —— 买入：下降通道下轨附近 / 上升通道下轨或回踩 / 突破后回踩不破 ——
    # 上轨先不做空。若本根同时满足卖出，优先卖出。
    buy = False
    buy_bits: list[str] = []
    structure_buy = False
    retest_boost = False

    if channel.valid and atr > 0:
        lower = channel.lower_at(i)
        upper = channel.upper_at(i)
        touched_low = (low <= lower <= high) or abs(close - lower) <= 1e-10
        near_low = abs(close - lower) <= near_k * atr or abs(low - lower) <= near_k * atr
        not_fallen_through = close >= lower - near_k * atr
        if channel.kind == "下降" and not_fallen_through and (near_low or touched_low):
            structure_buy = True
            if touched_low:
                buy_bits.append(f"影线或收盘触及下降通道下轨（下轨 {lower:.4f}）")
            else:
                buy_bits.append(f"价格走到下降通道下轨附近（下轨 {lower:.4f}，距离 ≤ {near_k}×ATR）")
        elif channel.kind == "上升" and not_fallen_through and (near_low or touched_low):
            structure_buy = True
            buy_bits.append(f"上升通道下轨附近/回踩（下轨 {lower:.4f}）")
        elif getattr(channel, "break_state", None) == "true_turn" and channel.breakout == "up":
            structure_buy = True
            retest_boost = True
            buy_bits.append("通道向上真拐点（回踩不破后继续突破）")
        else:
            if channel.kind == "下降" and close < lower - near_k * atr:
                extras["channel_note"] = (
                    f"{channel.reason}，但收盘已明显跌破下轨（下轨 {lower:.4f}，收盘 {close:.4f}），不视为下轨买点"
                )
            else:
                extras["channel_note"] = channel.reason + (
                    f"；价格未到下轨附近（下轨 {lower:.4f}，收盘 {close:.4f}）"
                    if channel.valid
                    else ""
                )
    else:
        extras["channel_note"] = channel.reason

    if box.valid and getattr(box, "break_state", None) == "true_turn" and box.breakout == "up" and not structure_buy:
        structure_buy = True
        retest_boost = True
        buy_bits.append("箱体向上真拐点（回踩不破后继续突破）")

    macd_ok, macd_txt = _macd_golden(df, i, macd_lb)
    ema_ok = close > ema20
    quality_notes: list[str] = []
    if structure_buy:
        # 结构本身即可定买方向；MACD / EMA20 只作对照备注
        buy = True
        if macd_ok:
            quality_notes.append(macd_txt + "（对照）")
            buy_bits.append(macd_txt + "（对照，不定方向）")
        else:
            quality_notes.append("MACD未金叉/柱未翻红（对照）")
            buy_bits.append("MACD对照：尚未金叉或柱翻红")
        if ema_ok:
            quality_notes.append("收盘站上EMA20（对照）")
            buy_bits.append("收盘站上EMA20（对照，不定方向）")
        else:
            quality_notes.append("收盘未站上EMA20（对照）")
            buy_bits.append("EMA20对照：收盘未站上")

    # 定方向/升级只用结构与执行类因子；MACD/EMA/均线排列只进质量对照
    factors: list[str] = []
    if structure_buy and buy:
        factors.append("结构买点")
    if retest_boost:
        factors.append("回踩不破")
    if vol_s["ok"] and (buy or sell):
        factors.append("放量确认")
    extras["factors"] = factors
    extras["quality_notes"] = quality_notes
    extras["indicator_quality"] = {
        "macd_ok": bool(macd_ok),
        "ema20_ok": bool(ema_ok),
        "ema_structure": ema_s.get("note"),
        "note": "MACD/EMA20/均线只作对照与质量参考，不单独定方向",
    }
    extras["factor_notes"] = [note for note in (ema_s["note"], vol_s["note"]) if note]

    if sell:
        action = "该卖"
        qsell = []
        if ema_s["bear"]:
            qsell.append("均线空头（对照）")
        if _macd_death(df, i):
            qsell.append("MACD死叉（对照）")
        if close < ema20:
            qsell.append("跌破EMA20（对照）")
        if qsell:
            extras["quality_notes"] = list(dict.fromkeys((extras.get("quality_notes") or []) + qsell))
            reasons.append("质量对照：" + "、".join(qsell))
        # 不再凭 MACD/EMA/均线 升级为强烈该卖；结构卖出保持「该卖」
        sell_factors = extras["factors"]
        if len([f for f in sell_factors if f in {"放量确认"}]) >= 1 and retest_boost:
            # 仅结构相关加成，不含指标
            pass
    elif buy:
        action = "该买"
        reasons = buy_bits
        # 强烈升级只用结构/执行类加成，不用 MACD、EMA20、均线多头
        bonus = [f for f in factors if f in {"回踩不破", "放量确认"}]
        if len(bonus) >= 2:
            action = "强烈该买"
            extras["resonance"] = True
            reasons.append("结构多项同向，强烈该买：" + "、".join(factors))
    else:
        if buy_bits:
            reasons.extend(["未形成完整买入条件："] + buy_bits)
        if not box.valid:
            reasons.append(box.reason)
        elif not sell:
            reasons.append(extras.get("box_note", "箱体有效但未跌破下沿"))
        if not channel.valid:
            reasons.append(channel.reason)
        elif extras.get("channel_note"):
            reasons.append(extras["channel_note"])
        if channel.valid and channel.retest_hold:
            reasons.append(channel.retest_note)
        if box.valid and box.retest_hold:
            reasons.append(box.retest_note)
        reasons.append(ema_s["note"])
        if not reasons:
            reasons.append("无买入/卖出触发条件，观望")

    return Signal(
        action=action,
        symbol=symbol,
        market=market,
        interval=interval,
        price=close,
        bar_time=bar_time,
        reasons=reasons,
        strengthened=strengthened or action in {"强烈该买", "强烈该卖"},
        resonance=action in {"强烈该买", "强烈该卖"},
        channel=channel,
        box=box,
        extras=extras,
    )


def apply_multi_timeframe(signals: list[Signal]) -> list[Signal]:
    """多级别：日线/4小时定方向，1小时/15分钟找进出点。

    更高周期刚跌破箱体或通道则抑制买入。
    更高周期若为上升通道、或突破后回踩不破，则为买入加分，可能升级为强烈该买。
    """
    breakdown_keys: set[tuple[str, str]] = set()
    bullish_htf: set[tuple[str, str]] = set()

    for sig in signals:
        key = (sig.symbol, sig.market)
        if sig.interval in DIRECTION_INTERVALS:
            if sig.base_action == "该卖":
                breakdown_keys.add(key)
                sig.strengthened = True
                if "更高周期跌破，卖出信号更强" not in sig.reasons:
                    sig.reasons.append("更高周期跌破箱体或通道，卖出信号更强")
                # 高周期结构卖保持「该卖」；不再用 MACD/EMA 等指标因子升级为强烈该卖
            ch = sig.channel
            bx = sig.box
            htf_bull = False
            if ch is not None and ch.valid and (ch.kind == "上升" or getattr(ch, "break_state", None) == "true_turn"):
                htf_bull = True
            if bx is not None and bx.valid and getattr(bx, "break_state", None) == "true_turn" and bx.breakout == "up":
                htf_bull = True
            if sig.base_action == "该买":
                htf_bull = True
            if htf_bull:
                bullish_htf.add(key)
                sig.extras["htf_buy_context"] = True

    for sig in signals:
        key = (sig.symbol, sig.market)
        if sig.base_action == "该买" and sig.interval in ENTRY_INTERVALS:
            if key in breakdown_keys:
                sig.action = "观望"
                sig.suppressed = True
                sig.resonance = False
                sig.reasons.insert(0, "更高周期（4小时或日线）刚向下跌破，不推荐买入")
            elif key in bullish_htf:
                factors = list(sig.extras.get("factors") or [])
                if "多周期同向" not in factors:
                    factors.append("多周期同向")
                    sig.extras["factors"] = factors
                    sig.reasons.append("更高周期方向一致（上升通道、突破或回踩不破）")
                bonus = [f for f in factors if f in {"回踩不破", "放量确认", "多周期同向"}]
                if sig.action == "该买" and len(bonus) >= 2:
                    sig.action = "强烈该买"
                    sig.resonance = True
                    sig.strengthened = True
                    if not any("强烈该买" in r for r in sig.reasons):
                        sig.reasons.append("结构/多周期同向，强烈该买：" + "、".join(factors))
        elif sig.base_action == "该买" and sig.interval in DIRECTION_INTERVALS:
            sig.extras["htf_buy_context"] = True
    return signals


def is_primary(sig: Signal) -> bool:
    """主推荐：15m/1h 的该买/强烈该买，或任一周期的该卖/强烈该卖。"""
    if sig.base_action == "该卖":
        return True
    if sig.base_action == "该买" and sig.interval in ENTRY_INTERVALS and not sig.suppressed:
        return True
    return False


def normalize_action(action: str) -> str:
    if action in BUY_ACTIONS:
        return "该买"
    if action in SELL_ACTIONS:
        return "该卖"
    return "观望"
