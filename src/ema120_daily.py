"""多周期均线压制 / 支撑 / 突破（15m / 1h / 4h / 1d）。

日线 EMA120 在历史不够 120 根时不算有效均线，改为同时给出：
该周期 EMA120（走满才作主判）、未走满时的参考均线，以及近期高/低点结构
（避免再用短样本 EMA 否定「日线压制」）。阈值放宽；突破可先报待确认。
默认只提醒不下单。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

import numpy as np
import pandas as pd

from .indicators import ema, atr as atr_fn
from .fetch_klines import KlineFetchError, fetch_klines

PERIOD = 120
INTERVALS = ("15m", "1h", "4h", "1d")
INTERVAL_CN = {"15m": "15分钟", "1h": "1小时", "4h": "4小时", "1d": "日线"}
HTF = {"15m": "1h", "1h": "4h", "4h": "1d", "1d": "1d"}
# 放宽：接近阈值按周期，不再用过紧的 1.5%
APPROACH_PCT = {"15m": 0.025, "1h": 0.03, "4h": 0.035, "1d": 0.04}
BREAK_CONFIRM_BARS = 1
EMA_READY_BARS = 120
EMA_REF_BARS = 20  # 少于此根连参考均线也不画主判
SWING_LOOKBACK = {"15m": 80, "1h": 60, "4h": 40, "1d": 20}

_DEFAULT_ENDPOINTS = {
    "spot": "https://api.binance.com/api/v3/klines",
    "futures_um": "https://fapi.binance.com/fapi/v1/klines",
}

# (symbol, market, interval) -> {ts, df, source}
_tf_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
_tf_lock = threading.Lock()
_TF_TTL = {"15m": 45.0, "1h": 120.0, "4h": 300.0, "1d": 45.0}
_prefetch_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ema120-tf")


def _endpoints(cfg: dict | None) -> dict:
    ep = dict(_DEFAULT_ENDPOINTS)
    ep.update((cfg or {}).get("endpoints") or {})
    return ep


def _bar_unix(df: pd.DataFrame, i: int) -> int:
    row = df.iloc[i]
    if "open_time_ms" in df.columns and pd.notna(row.get("open_time_ms")):
        return int(row["open_time_ms"] // 1000)
    if "time" in df.columns:
        return int(row["time"])
    return 0


def _closed_index(df: pd.DataFrame, interval: str) -> int:
    n = len(df)
    if n < 1:
        return -1
    i = n - 1
    step = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}.get(interval, 3600)
    try:
        import time as _time
        last_t = _bar_unix(df, i)
        if last_t and last_t + step > int(_time.time()) + 30 and n >= 2:
            return n - 2
    except Exception:
        pass
    return i


def _step_sec(interval: str) -> int:
    return {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}.get(interval, 3600)


def _has_forming_bar(df: pd.DataFrame, interval: str) -> bool:
    if df is None or df.empty:
        return False
    step = _step_sec(interval)
    now = time.time()
    last = df.iloc[-1]
    if "close_time_ms" in df.columns and pd.notna(last.get("close_time_ms")):
        return int(last["close_time_ms"]) > int(now * 1000)
    if "open_time_ms" in df.columns and pd.notna(last.get("open_time_ms")):
        return int(last["open_time_ms"]) / 1000 + step > now + 1
    if "time" in df.columns and pd.notna(last.get("time")):
        return int(last["time"]) + step > now + 1
    return False


def _cache_get(symbol: str, market: str, interval: str) -> pd.DataFrame | None:
    key = (symbol.upper(), market, interval)
    with _tf_lock:
        item = _tf_cache.get(key)
    if not item:
        return None
    df = item.get("df")
    if df is None or getattr(df, "empty", True):
        return None
    source = item.get("source") or "live"
    age = time.time() - float(item.get("ts") or 0)
    ttl = _TF_TTL.get(interval, 60.0)
    # 种子或没有未收盘棒：很快过期，避免长期挡住真实日线高点
    if source == "seed" or not _has_forming_bar(df, interval):
        ttl = min(ttl, 5.0)
    if age > ttl:
        return None
    return df


def _cache_put(symbol: str, market: str, interval: str, df: pd.DataFrame, source: str = "live") -> None:
    key = (symbol.upper(), market, interval)
    with _tf_lock:
        _tf_cache[key] = {"ts": time.time(), "df": df, "source": source or "live"}


def clear_tf_cache() -> None:
    with _tf_lock:
        _tf_cache.clear()


def _prepare_tf_df(df: pd.DataFrame) -> pd.DataFrame | None:
    if df is None or df.empty or "close" not in df.columns:
        return None
    out = df.copy()
    out["ema120"] = ema(out["close"].astype(float), PERIOD)
    try:
        out["atr"] = atr_fn(out, 14)
    except Exception:
        out["atr"] = float("nan")
    return out


def _df_from_candles(candles: list[dict], interval: str) -> pd.DataFrame | None:
    """用主图已有 K 线（含未收盘当前棒）做本周期均线判断，避免再拉一次。"""
    if not candles:
        return None
    step_ms = _step_sec(interval) * 1000
    rows = []
    for c in candles:
        try:
            t = int(c.get("time") or 0)
            if t <= 0:
                continue
            rows.append(
                {
                    "time": t,
                    "open_time_ms": t * 1000,
                    "close_time_ms": t * 1000 + step_ms - 1,
                    "open": float(c["open"]),
                    "high": float(c["high"]),
                    "low": float(c["low"]),
                    "close": float(c["close"]),
                }
            )
        except (TypeError, ValueError, KeyError):
            continue
    if not rows:
        return None
    df = pd.DataFrame(rows).drop_duplicates("time").sort_values("time").reset_index(drop=True)
    return _prepare_tf_df(df)


def fetch_tf(
    symbol: str,
    market: str,
    interval: str,
    cfg: dict | None = None,
    *,
    interactive: bool = False,
    use_tf_cache: bool = True,
) -> pd.DataFrame | None:
    if use_tf_cache:
        hit = _cache_get(symbol, market, interval)
        if hit is not None:
            return hit
    cfg = cfg or {}
    limit = 800 if interval in {"15m", "1h"} else 500
    try:
        df = fetch_klines(
            symbol=symbol,
            interval=interval,
            market=market,
            limit=limit,
            endpoints=_endpoints(cfg),
            tz_name=cfg.get("timezone", "Asia/Shanghai"),
            use_cache=True,
            include_forming=True,
            timeout=5 if interactive else 8,
            retries=1 if interactive else 2,
            quick_fallback=interactive,
        )
    except (KlineFetchError, Exception):
        return None
    out = _prepare_tf_df(df)
    if out is None:
        return None
    source = "live"
    try:
        source = str(df.attrs.get("kline_source") or "live")
    except Exception:
        source = "live"
    _cache_put(symbol, market, interval, out, source)
    return out


def classify_tf(df: pd.DataFrame, interval: str) -> dict[str, Any]:
    cn = INTERVAL_CN.get(interval, interval)
    n = 0 if df is None else len(df)
    empty = {
        "ok": False,
        "interval": interval,
        "interval_cn": cn,
        "state": "unknown",
        "state_cn": f"{cn}暂不可用",
        "ema120": None,
        "ema_ready": False,
        "close": None,
        "dist_pct": None,
        "approach_pct": APPROACH_PCT.get(interval, 0.03) * 100,
        "confirm_bars": BREAK_CONFIRM_BARS,
        "period": PERIOD,
        "bars": n,
        "note": "",
        "side_hint": None,
        "structure_high": None,
        "structure_low": None,
        "source": "",
    }
    if df is None or n < 5:
        return empty
    i_closed = _closed_index(df, interval)
    if i_closed < 0:
        return empty
    i_last = n - 1
    forming = i_last > i_closed
    # 结构（高/低点、冲高回落）看最新一根，含未收盘；均线突破确认仍以已收盘为主。
    i_struct = i_last
    i = i_closed
    row = df.iloc[i]
    close = float(row["close"])
    high = float(row["high"])
    low = float(row["low"])
    row_s = df.iloc[i_struct]
    close_s = float(row_s["close"])
    high_s = float(row_s["high"])
    low_s = float(row_s["low"])
    approach = APPROACH_PCT.get(interval, 0.03)
    atr_v = None
    if "atr" in df.columns and pd.notna(row.get("atr")):
        try:
            atr_v = float(row["atr"])
        except Exception:
            atr_v = None
    # ATR 放宽：接近带取 max(固定比例, 0.6×ATR/价格)
    if atr_v and close > 0:
        approach = max(approach, 0.6 * atr_v / close)

    ee = None
    if "ema120" in df.columns and pd.notna(row.get("ema120")):
        try:
            ev = float(row["ema120"])
            if np.isfinite(ev) and ev > 0:
                ee = ev
        except Exception:
            ee = None
    ema_ready = bool(ee is not None and n >= EMA_READY_BARS)
    ema_ref = bool(ee is not None and n >= EMA_REF_BARS)

    lb = min(n, SWING_LOOKBACK.get(interval, 20))
    sl = df.iloc[max(0, i_struct - lb + 1) : i_struct + 1]
    structure_high = float(sl["high"].max())
    structure_low = float(sl["low"].min())

    dist_ema = ((close - ee) / ee * 100.0) if ee else None
    dist_high = (close_s - structure_high) / structure_high * 100.0 if structure_high else None
    dist_low = (close_s - structure_low) / structure_low * 100.0 if structure_low else None

    def side_of(c, e):
        if e is None:
            return None
        if c > e:
            return "above"
        if c < e:
            return "below"
        return "on"

    def break_flags():
        bu = bd = tent_up = tent_dn = False
        if not ema_ready or ee is None or i < 1:
            return bu, bd, tent_up, tent_dn
        conf = BREAK_CONFIRM_BARS
        def s(j):
            if j < 0:
                return None
            c = float(df["close"].iloc[j])
            e = float(df["ema120"].iloc[j]) if np.isfinite(float(df["ema120"].iloc[j])) else None
            return side_of(c, e)
        cur = s(i)
        prev = s(i - 1)
        if cur == "above" and prev in {"below", "on"}:
            tent_up = True
        if cur == "below" and prev in {"above", "on"}:
            tent_dn = True
        if i >= conf + 1:
            ok_up = cur == "above" and all(s(i - k) == "above" for k in range(0, conf + 1))
            before = s(i - conf - 1)
            if ok_up and before in {"below", "on"}:
                bu = True
            ok_dn = cur == "below" and all(s(i - k) == "below" for k in range(0, conf + 1))
            if ok_dn and before in {"above", "on"}:
                bd = True
        return bu, bd, tent_up, tent_dn

    break_up, break_dn, tent_up, tent_dn = break_flags()

    # 高点拒绝：本根高点触及近期高点带，收盘明显回落（日线压制的常见形态）
    def _reject(h, c, l, sh):
        return (
            sh > 0
            and h >= sh * (1 - approach)
            and c <= sh * (1 - max(0.015, approach * 0.5))
            and c < (h + l) / 2.0
        )
    def _bounce(h, c, l, slo):
        return (
            slo > 0
            and l <= slo * (1 + approach)
            and c >= slo * (1 + max(0.015, approach * 0.5))
            and c > (h + l) / 2.0
        )
    high_reject = _reject(high_s, close_s, low_s, structure_high) or _reject(high, close, low, structure_high)
    low_bounce = _bounce(high_s, close_s, low_s, structure_low) or _bounce(high, close, low, structure_low)
    forming_tag = forming and (_reject(high_s, close_s, low_s, structure_high) or _bounce(high_s, close_s, low_s, structure_low))

    state = "watch"
    state_cn = f"{cn}观察"
    side_hint = None
    source = ""
    note = ""

    if break_up:
        state, state_cn, side_hint, source = "break_up", f"{cn}向上突破", "long", "ema120"
        note = f"收盘站上{cn}EMA120并确认（距 {dist_ema:+.2f}%）"
    elif break_dn:
        state, state_cn, side_hint, source = "break_down", f"{cn}向下破位", "short", "ema120"
        note = f"收盘跌破{cn}EMA120并确认（距 {dist_ema:+.2f}%）"
    elif tent_up and ema_ready:
        state, state_cn, side_hint, source = "break_up_pending", f"{cn}向上突破（待确认）", "long", "ema120"
        note = f"收盘刚站上{cn}EMA120，待再收1根确认（距 {dist_ema:+.2f}%）"
    elif tent_dn and ema_ready:
        state, state_cn, side_hint, source = "break_down_pending", f"{cn}向下破位（待确认）", "short", "ema120"
        note = f"收盘刚跌破{cn}EMA120，待再收1根确认（距 {dist_ema:+.2f}%）"
    elif ema_ready and ee is not None and close < ee:
        near = abs(close - ee) / ee <= approach or high >= ee * (1 - approach)
        state, state_cn, side_hint, source = "resist", f"{cn}压制", "short", "ema120"
        if near and high >= ee * (1 - approach) and close < ee:
            note = f"上探{cn}EMA120后收在下方（距 {dist_ema:+.2f}%）"
        else:
            note = f"收盘在{cn}EMA120下方（距 {dist_ema:+.2f}%）"
    elif ema_ready and ee is not None and close > ee:
        near = abs(close - ee) / ee <= approach or low <= ee * (1 + approach)
        state, state_cn, side_hint, source = "support", f"{cn}支撑", "long", "ema120"
        if near and low <= ee * (1 + approach) and close > ee:
            note = f"回踩{cn}EMA120后收在上方（距 {dist_ema:+.2f}%）"
        else:
            note = f"价格在{cn}EMA120上方运行（距 {dist_ema:+.2f}%）"
    elif high_reject:
        state, state_cn, side_hint, source = "resist", f"{cn}高点压制", "short", "swing_high"
        note = f"上探近期高点 {structure_high:.4f} 后回落（价距高点 {dist_high:+.2f}%）"
        if forming_tag:
            note += "；含未收盘当前棒，待收盘确认"
        if not ema_ready:
            note += f"；{cn}仅 {n} 根，EMA120 未走满，以高点结构为主"
    elif low_bounce:
        state, state_cn, side_hint, source = "support", f"{cn}低点支撑", "long", "swing_low"
        note = f"下探近期低点 {structure_low:.4f} 后弹起（价距低点 {dist_low:+.2f}%）"
        if forming_tag:
            note += "；含未收盘当前棒，待收盘确认"
        if not ema_ready:
            note += f"；{cn}仅 {n} 根，EMA120 未走满，以低点结构为主"
    else:
        state, state_cn, source = "watch", f"{cn}观察", "structure"
        if not ema_ready:
            note = f"{cn}仅 {n} 根，EMA120 未走满（需 {EMA_READY_BARS}）"
            if dist_high is not None:
                note += f"；距近期高点 {dist_high:+.2f}%，低点 {dist_low:+.2f}%"
        elif dist_ema is not None:
            note = f"{cn}EMA120 距 {dist_ema:+.2f}%"


    # 未收盘棒若明显拒绝有效均线，覆盖为压制（待收盘）
    if forming and ema_ref and ee is not None:
        ee_s = float(row_s["ema120"]) if "ema120" in df.columns and pd.notna(row_s.get("ema120")) else ee
        if close_s < ee_s and high_s >= ee_s * (1 - approach):
            state, state_cn, side_hint, source = "resist", f"{cn}压制", "short", "ema120"
            dist_ema_s = (close_s - ee_s) / ee_s * 100.0
            note = f"未收盘棒上探{cn}EMA120后回落（距 {dist_ema_s:+.2f}%），待收盘确认"
            dist_ema = dist_ema_s
            close = close_s

    return {
        "ok": True,
        "interval": interval,
        "interval_cn": cn,
        "state": state,
        "state_cn": state_cn,
        "ema120": round(ee, 6) if ee is not None else None,
        "ema_ready": ema_ready,
        "ema_ref": ema_ref,
        "close": close,
        "dist_pct": round(dist_ema, 3) if dist_ema is not None else None,
        "dist_high_pct": round(dist_high, 3) if dist_high is not None else None,
        "dist_low_pct": round(dist_low, 3) if dist_low is not None else None,
        "approach_pct": round(approach * 100, 2),
        "confirm_bars": BREAK_CONFIRM_BARS,
        "period": PERIOD,
        "bars": n,
        "near": bool(ema_ready and ee and abs(close - ee) / ee <= approach),
        "note": note,
        "side_hint": side_hint,
        "asof_time": _bar_unix(df, i),
        "structure_high": round(structure_high, 6),
        "structure_low": round(structure_low, 6),
        "source": source,
    }


def classify_state(daily: pd.DataFrame) -> dict[str, Any]:
    """兼容旧调用：只判日线。"""
    return classify_tf(daily, "1d")


def project_line(chart_candles: list[dict], src: pd.DataFrame, col: str = "ema120") -> list[dict[str, float]]:
    if src is None or src.empty or not chart_candles or col not in src.columns:
        return []
    day_vals: list[tuple[int, float]] = []
    for i in range(len(src)):
        t = _bar_unix(src, i)
        v = src[col].iloc[i]
        if not np.isfinite(float(v)):
            continue
        day_vals.append((int(t), float(v)))
    if not day_vals:
        return []
    day_vals.sort()
    # 若源周期是日线，按日阶梯对齐到当前图
    step = 1
    if len(day_vals) >= 2:
        diffs = [day_vals[i][0] - day_vals[i - 1][0] for i in range(1, min(6, len(day_vals)))]
        med = sorted(diffs)[len(diffs) // 2]
        if med >= 80000:
            step = 86400
    out: list[dict[str, float]] = []
    j = 0
    cur = None
    for c in chart_candles:
        t = int(c.get("time") or 0)
        key = (t // step) * step if step > 1 else t
        while j < len(day_vals):
            src_key = (day_vals[j][0] // step) * step if step > 1 else day_vals[j][0]
            if src_key <= key:
                cur = day_vals[j][1]
                j += 1
            else:
                break
        if cur is None:
            continue
        out.append({"time": t, "value": cur})
    return out


def project_horizontal(chart_candles: list[dict], price: float | None) -> list[dict[str, float]]:
    if not chart_candles or price is None or not np.isfinite(price):
        return []
    t0 = int(chart_candles[0]["time"])
    t1 = int(chart_candles[-1]["time"])
    return [{"time": t0, "value": float(price)}, {"time": t1, "value": float(price)}]


def scan_events(df: pd.DataFrame, interval: str = "1d") -> list[dict[str, Any]]:
    """回放交易点：只在 4小时/日线、EMA120 走满且收盘确认时记买/卖。

    15分钟/1小时的距离与压制/支撑说明仍由 classify_tf 供给图上短徽章和悬停，不在这里刷交易信号。
    短样本高点拒绝/低点反弹不再记为买卖点。
    """
    if interval not in ("4h", "1d"):
        return []
    if df is None or len(df) < EMA_READY_BARS:
        return []
    if "ema120" not in df.columns:
        return []
    events: list[dict[str, Any]] = []
    approach = APPROACH_PCT.get(interval, 0.03)
    ready = True
    for i in range(max(PERIOD, 2), len(df)):
        c = float(df["close"].iloc[i])
        h = float(df["high"].iloc[i])
        l = float(df["low"].iloc[i])
        t = _bar_unix(df, i)
        atr_proxy = abs(h - l) or (c * 0.01)
        if ready and "ema120" in df.columns:
            ee = float(df["ema120"].iloc[i])
            if np.isfinite(ee) and ee > 0:
                pc = float(df["close"].iloc[i - 1])
                pe = float(df["ema120"].iloc[i - 1])
                if c < ee and h >= ee * (1 - approach) and pc <= pe * 1.005:
                    events.append({"time": t, "side": "short", "reason": f"{INTERVAL_CN.get(interval, interval)}EMA120压制拒绝",
                                   "sl": ee + 0.25 * atr_proxy, "tp": c - 1.5 * max(c * 0.002, (ee + 0.25 * atr_proxy) - c)})
                elif c > ee and l <= ee * (1 + approach) and pc >= pe * 0.995:
                    events.append({"time": t, "side": "long", "reason": f"{INTERVAL_CN.get(interval, interval)}EMA120支撑反弹",
                                   "sl": ee - 0.25 * atr_proxy, "tp": c + 1.5 * max(c * 0.002, c - (ee - 0.25 * atr_proxy))})
                if i >= 2:
                    c1, e1 = float(df["close"].iloc[i - 1]), float(df["ema120"].iloc[i - 1])
                    if c > ee and c1 > e1 and pc <= pe:
                        events.append({"time": t, "side": "long", "reason": f"{INTERVAL_CN.get(interval, interval)}EMA120向上突破确认",
                                       "sl": ee - 0.5 * atr_proxy, "tp": c + 1.5 * max(c * 0.002, c - (ee - 0.5 * atr_proxy))})
                    if c < ee and c1 < e1 and pc >= pe:
                        events.append({"time": t, "side": "short", "reason": f"{INTERVAL_CN.get(interval, interval)}EMA120向下破位确认",
                                       "sl": ee + 0.5 * atr_proxy, "tp": c - 1.5 * max(c * 0.002, (ee + 0.5 * atr_proxy) - c)})
        # 高点/低点结构说明留给徽章，不再当作买卖触发。
    return events


def _summary_cn(states: dict[str, dict[str, Any]], current: str) -> str:
    parts = []
    for iv in ("1d", "4h", "1h", "15m"):
        st = states.get(iv) or {}
        if not st.get("ok"):
            continue
        bit = st.get("state_cn") or iv
        if st.get("source") == "ema120" and st.get("dist_pct") is not None:
            bit += f"（距 {st['dist_pct']:+.2f}%）"
        elif st.get("source") == "swing_high" and st.get("dist_high_pct") is not None:
            bit += f"（距高点 {st['dist_high_pct']:+.2f}%）"
        elif st.get("source") == "swing_low" and st.get("dist_low_pct") is not None:
            bit += f"（距低点 {st['dist_low_pct']:+.2f}%）"
        if iv == current:
            bit = "本周期·" + bit
        parts.append(bit)
    return "；".join(parts)


def attach_ema120_to_chart(
    chart: dict[str, Any],
    cfg: dict | None = None,
    *,
    wait_s: float = 0.4,
) -> dict[str, Any]:
    data = dict(chart)
    symbol = str(data.get("symbol") or "")
    market = str(data.get("market") or "futures_um")
    current = str(data.get("interval") or "1h")
    if current not in INTERVALS:
        current = "1h"
    if not symbol:
        return data

    states: dict[str, dict[str, Any]] = {}
    frames: dict[str, pd.DataFrame] = {}
    pending = False

    # 本周期优先用主图已有蜡烛（含未收盘棒），不再为出图串行重拉四档
    candles = data.get("candles") or []
    cur_df = _df_from_candles(candles, current)
    if cur_df is not None and not cur_df.empty:
        frames[current] = cur_df
        states[current] = classify_tf(cur_df, current)

    missing: list[str] = []
    for iv in INTERVALS:
        if iv in frames:
            continue
        hit = _cache_get(symbol, market, iv)
        if hit is not None and not hit.empty:
            frames[iv] = hit
            states[iv] = classify_tf(hit, iv)
        else:
            missing.append(iv)

    if missing and wait_s > 0:
        futs = [
            _prefetch_pool.submit(fetch_tf, symbol, market, iv, cfg, interactive=True, use_tf_cache=True)
            for iv in missing
        ]
        done, not_done = wait(futs, timeout=max(0.05, float(wait_s)))
        for fut, iv in zip(futs, missing):
            if fut in not_done:
                pending = True
                continue
            try:
                df = fut.result()
            except Exception:
                df = None
            if df is None or df.empty:
                states[iv] = classify_tf(df, iv)
                continue
            frames[iv] = df
            states[iv] = classify_tf(df, iv)
        if not_done:
            def _finish(fs=list(not_done)):
                for fut in fs:
                    try:
                        fut.result()
                    except Exception:
                        pass
            _prefetch_pool.submit(_finish)
    elif missing:
        pending = True
        for iv in missing:
            _prefetch_pool.submit(fetch_tf, symbol, market, iv, cfg, interactive=True, use_tf_cache=True)

    for iv in INTERVALS:
        if iv not in states:
            states[iv] = classify_tf(None, iv)
    daily_state = states.get("1d") or {"ok": False, "state": "unknown", "state_cn": "日线暂不可用"}
    cur_state = states.get(current) or daily_state

    ov = dict(data.get("overlays") or {})
    # 当前周期 EMA120
    if current in frames:
        ov["ema120"] = project_line(candles, frames[current], "ema120")
    # 日线 EMA120（走满才当主线）；未走满则投影日线高点
    daily_df = frames.get("1d")
    if daily_df is not None and daily_state.get("ema_ready"):
        ov["ema120d"] = project_line(candles, daily_df, "ema120")
    else:
        ov["ema120d"] = []
        if daily_state.get("structure_high"):
            ov["ema120_high"] = project_horizontal(candles, daily_state.get("structure_high"))
        else:
            ov["ema120_high"] = []

    data["overlays"] = ov
    # 兼容旧字段：日线状态仍放 ema120_daily，并带上 mtf
    compat = dict(daily_state)
    compat["mtf_summary"] = _summary_cn(states, current)
    data["ema120_daily"] = compat
    data["ema120_mtf"] = {
        "current": current,
        "intervals": states,
        "summary": _summary_cn(states, current),
        "approach_note": "接近阈值约 2.5%–4%（并与 0.6×ATR 取宽）；突破先报待确认，再收1根确认。",
        "pending": bool(pending),
    }

    guides = list(data.get("guides") or [])
    # 日线有效均线水平；否则日线高点
    if daily_state.get("ok"):
        t0 = int(candles[0]["time"]) if candles else 0
        t1 = int(candles[-1]["time"]) if candles else 0
        if t0 and t1:
            if daily_state.get("ema_ready") and daily_state.get("ema120") is not None:
                guides.append({
                    "kind": "sr",
                    "label": "日线EMA120",
                    "line": [{"time": t0, "value": float(daily_state["ema120"])},
                             {"time": t1, "value": float(daily_state["ema120"])}],
                })
            elif daily_state.get("structure_high"):
                guides.append({
                    "kind": "sr",
                    "label": "日线高点",
                    "line": [{"time": t0, "value": float(daily_state["structure_high"])},
                             {"time": t1, "value": float(daily_state["structure_high"])}],
                })
    data["guides"] = guides
    return data


# 兼容旧名
def _daily_df(symbol: str, market: str, cfg: dict | None = None) -> pd.DataFrame | None:
    return fetch_tf(symbol, market, "1d", cfg)


def project_ema120_line(chart_candles: list[dict], daily: pd.DataFrame) -> list[dict[str, float]]:
    return project_line(chart_candles, daily, "ema120")


__all__ = [
    "PERIOD",
    "APPROACH_PCT",
    "BREAK_CONFIRM_BARS",
    "attach_ema120_to_chart",
    "classify_state",
    "classify_tf",
    "scan_events",
    "project_ema120_line",
    "fetch_tf",
    "clear_tf_cache",
]
