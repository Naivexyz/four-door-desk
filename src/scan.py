"""扫描全部交易对/市场/周期：拉 K 线、计算指标与信号、准备面板图数据。

不调用任何交易接口，不下单，不读取 API Key。多标的时并行限速拉取。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .fetch_klines import KlineFetchError, fetch_klines
from .indicators import add_indicators
from .rules import Signal, apply_multi_timeframe, evaluate_bar, is_primary
from .structure import Box, Channel, find_structure_guides
from .strategies import evaluate_confluence
from .universe import Instrument, load_universe, scan_jobs


MARKET_CN = {"spot": "现货", "futures_um": "合约"}
INTERVAL_CN = {"1m": "1分钟", "5m": "5分钟", "15m": "15分钟", "30m": "30分钟", "1h": "1小时", "4h": "4小时", "1d": "日线"}
CHART_BARS = 240


@dataclass
class ScanBundle:
    signals: list[Signal]
    fetched_ok: list[str]
    errors: list[str]
    charts: dict[str, dict[str, Any]]
    prices: dict[str, float]
    scanned_at: str
    expected: int
    tz_name: str
    instruments: list[Instrument]

    @property
    def ok_count(self) -> int:
        return len(self.fetched_ok)


def chart_key(symbol: str, market: str, interval: str) -> str:
    return f"{symbol}|{market}|{interval}"


def price_key(symbol: str, market: str) -> str:
    return f"{symbol}|{market}"


def _bar_unix(df, i: int) -> int:
    return int(df["open_time_ms"].iloc[i] // 1000)


def _channel_dict(ch: Channel | None, df, start_i: int, end_i: int, extend: int | None = None) -> dict[str, Any]:
    if ch is None:
        return {"valid": False, "reason": "未计算通道"}
    payload: dict[str, Any] = {
        "valid": bool(ch.valid),
        "reason": ch.reason,
        "kind": getattr(ch, "kind", "") or "",
        "breakout": getattr(ch, "breakout", None),
        "break_state": getattr(ch, "break_state", None),
        "state_cn": getattr(ch, "state_cn", "") or "",
        "breakout_index": getattr(ch, "breakout_index", None),
        "retest_hold": bool(getattr(ch, "retest_hold", False)),
        "retest_note": getattr(ch, "retest_note", "") or "",
        "start_index": int(ch.start_index),
        "end_index": int(ch.end_index),
        "fit_end_index": int(getattr(ch, "fit_end_index", ch.end_index) or ch.end_index),
        "upper": [],
        "mid": [],
        "lower": [],
    }
    if not ch.valid:
        return payload
    bix = getattr(ch, "breakout_index", None)
    if bix is not None and 0 <= int(bix) < len(df):
        try:
            payload["breakout_time"] = _bar_unix(df, int(bix))
        except Exception:
            payload["breakout_time"] = None
    payload["role"] = getattr(ch, "role", "main") or "main"
    lo = max(int(ch.start_index), int(start_i))
    role = payload["role"]
    hi = int(end_i)
    if role == "secondary":
        hi = min(hi, int(getattr(ch, "fit_end_index", ch.end_index) or ch.end_index) + 8)
    if lo > hi:
        return payload
    for i in range(lo, hi + 1):
        t = _bar_unix(df, i)
        up = float(ch.upper_at(i))
        low = float(ch.lower_at(i))
        payload["upper"].append({"time": t, "value": up})
        payload["lower"].append({"time": t, "value": low})
        payload["mid"].append({"time": t, "value": (up + low) / 2.0})
    # 主通道只做短投影，避免第一版那种干净通道被拉得很长
    if extend is None:
        extend = 6 if role != "secondary" else 3
    if hi >= 1 and "open_time_ms" in getattr(df, "columns", []) and extend > 0:
        step_s = int(_bar_unix(df, hi) - _bar_unix(df, hi - 1))
        if step_s <= 0:
            step_s = 3600
        last_t = _bar_unix(df, hi)
        for k in range(1, extend + 1):
            i = hi + k
            t = last_t + step_s * k
            up = float(ch.upper_at(i))
            low = float(ch.lower_at(i))
            payload["upper"].append({"time": t, "value": up})
            payload["lower"].append({"time": t, "value": low})
        payload["extend_bars"] = extend
        if role != "secondary":
            payload["rail_arrows"] = {
                "time": last_t + step_s * extend,
                "upper": float(ch.upper_at(hi + extend)),
                "lower": float(ch.lower_at(hi + extend)),
            }
    return payload


def _box_dict(box: Box | None, df, end_i: int) -> dict[str, Any]:
    if box is None:
        return {"valid": False, "reason": "未计算箱体"}
    payload: dict[str, Any] = {
        "valid": bool(box.valid),
        "reason": box.reason,
        "top": float(box.top) if box.valid else 0.0,
        "bottom": float(box.bottom) if box.valid else 0.0,
        "mid": float(box.mid) if box.valid else 0.0,
        "start_index": int(box.start_index),
        "end_index": int(box.end_index),
        "breakout": getattr(box, "breakout", None),
        "break_state": getattr(box, "break_state", None),
        "state_cn": getattr(box, "state_cn", "") or "",
        "breakout_index": getattr(box, "breakout_index", None),
        "retest_hold": bool(getattr(box, "retest_hold", False)),
        "retest_note": getattr(box, "retest_note", "") or "",
        "top_line": [],
        "bottom_line": [],
        "mid_line": [],
    }
    if not box.valid:
        return payload
    lo = int(box.start_index)
    hi = int(end_i)
    if lo > hi or lo < 0:
        return payload
    for i in range(lo, hi + 1):
        t = _bar_unix(df, i)
        payload["top_line"].append({"time": t, "value": float(box.top)})
        payload["bottom_line"].append({"time": t, "value": float(box.bottom)})
        payload["mid_line"].append({"time": t, "value": float(box.mid)})
    return payload



def _guides_dict(df, start_i: int, end_i: int, sig) -> list[dict[str, Any]]:
    chans = []
    if sig.channel is not None and getattr(sig.channel, "valid", False):
        chans.append(sig.channel)
        chans.extend(getattr(sig.channel, "alternates", None) or [])
    try:
        raw = find_structure_guides(df, {}, chans, sig.box)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for g in raw or []:
        lo = max(int(g.get("start_index", start_i)), int(start_i))
        hi = min(int(g.get("end_index", end_i)), int(end_i))
        if lo > hi:
            continue
        item = {"kind": g.get("kind"), "label": g.get("label") or "", "line": []}
        if g.get("kind") == "sr":
            price = float(g.get("price") or 0)
            for i in range(lo, hi + 1):
                item["line"].append({"time": _bar_unix(df, i), "value": price})
        elif g.get("kind") == "trend":
            a, b = int(g["start_index"]), int(g["end_index"])
            pa, pb = float(g["start_price"]), float(g["end_price"])
            if b == a:
                continue
            slope = (pb - pa) / (b - a)
            lo = max(lo, a)
            hi = min(hi, b)
            for i in range(lo, hi + 1):
                item["line"].append({"time": _bar_unix(df, i), "value": pa + slope * (i - a)})
        if item["line"]:
            out.append(item)
    return out


def build_chart_payload(df, sig: Signal, max_bars: int = CHART_BARS) -> dict[str, Any]:
    n = len(df)
    start_i = max(0, n - max_bars)
    end_i = n - 1
    sl = df.iloc[start_i : end_i + 1]

    candles: list[dict[str, Any]] = []
    ema_line: list[dict[str, Any]] = []
    macd_hist: list[dict[str, Any]] = []
    dif_line: list[dict[str, Any]] = []
    dea_line: list[dict[str, Any]] = []
    for i, row in sl.iterrows():
        t = int(row["open_time_ms"] // 1000)
        candles.append(
            {
                "time": t,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
            }
        )
        if row.get("ema") is not None and row["ema"] == row["ema"]:
            ema_line.append({"time": t, "value": float(row["ema"])})
        if row.get("macd_hist") is not None and row["macd_hist"] == row["macd_hist"]:
            hist = float(row["macd_hist"])
            macd_hist.append(
                {
                    "time": t,
                    "value": hist,
                    "color": "rgba(18, 184, 134, 0.80)" if hist >= 0 else "rgba(240, 62, 94, 0.80)",
                }
            )
        if row.get("dif") is not None and row["dif"] == row["dif"]:
            dif_line.append({"time": t, "value": float(row["dif"])})
        if row.get("dea") is not None and row["dea"] == row["dea"]:
            dea_line.append({"time": t, "value": float(row["dea"])})

    return {
        "symbol": sig.symbol,
        "market": sig.market,
        "market_cn": sig.market_cn,
        "interval": sig.interval,
        "interval_cn": sig.interval_cn,
        "action": sig.action,
        "suppressed": bool(sig.suppressed),
        "strengthened": bool(sig.strengthened),
        "price": float(sig.price),
        "bar_time": sig.bar_time,
        "reasons": list(sig.reasons),
        "candles": candles,
        "ema": ema_line,
        "macd_hist": macd_hist,
        "dif": dif_line,
        "dea": dea_line,
        "channel": _channel_dict(sig.channel, df, start_i, end_i),
        "channels": [_channel_dict(c, df, start_i, end_i) for c in (getattr(sig.channel, "alternates", None) or []) if c is not None and getattr(c, "valid", False)],
        "guides": _guides_dict(df, start_i, end_i, sig),
        "box": _box_dict(sig.box, df, end_i),
        "markers": [],
        "atr": float(sig.extras.get("atr") or 0.0),
        "ema_value": float(sig.extras.get("ema") or 0.0),
        "category": (sig.extras or {}).get("category") or "",
    }


def _confluence_of(sig: Signal) -> dict[str, Any]:
    conf = (sig.extras or {}).get("confluence")
    return conf if isinstance(conf, dict) else {}


def _markers_for(sig: Signal, last_t: int | None) -> list[dict[str, Any]]:
    if last_t is None:
        return []
    conf = _confluence_of(sig)
    if conf.get("active"):
        side = conf.get("side")
        times = [int(v["time"]) for v in (conf.get("agree") or []) if v.get("time") is not None]
        t = times[-1] if times else last_t
        long_side = side != "short"
        return [
            {
                "time": t,
                "position": "belowBar" if long_side else "aboveBar",
                "color": "#0ca678" if long_side else "#f03e5e",
                "shape": "arrowUp" if long_side else "arrowDown",
                "text": "多策略共振买" if long_side else "多策略共振卖",
            }
        ]
    if sig.action in {"该买", "强烈该买"} and not sig.suppressed:
        strong = sig.action == "强烈该买" or sig.resonance
        return [{"time": last_t, "position": "belowBar", "color": "#0ca678", "shape": "arrowUp", "text": "强烈该买" if strong else "该买"}]
    if sig.action in {"该卖", "强烈该卖"}:
        strong = sig.action == "强烈该卖" or sig.resonance
        return [
            {
                "time": last_t,
                "position": "aboveBar",
                "color": "#f03e5e",
                "shape": "arrowDown",
                "text": "强烈该卖" if strong else ("该卖" + ("·加强" if sig.strengthened else "")),
            }
        ]
    return []


def signal_to_dict(sig: Signal) -> dict[str, Any]:
    ch = sig.channel
    bx = sig.box
    return {
        "action": sig.action,
        "symbol": sig.symbol,
        "market": sig.market,
        "market_cn": sig.market_cn,
        "interval": sig.interval,
        "interval_cn": sig.interval_cn,
        "price": float(sig.price),
        "bar_time": sig.bar_time,
        "reasons": list(sig.reasons),
        "strengthened": bool(sig.strengthened),
        "suppressed": bool(sig.suppressed),
        "primary": bool(is_primary(sig)),
        "htf_buy_context": bool((sig.extras or {}).get("htf_buy_context")),
        "category": (sig.extras or {}).get("category") or "",
        "category_cn": (sig.extras or {}).get("category_cn") or "",
        "channel_valid": bool(ch.valid) if ch is not None else False,
        "channel_reason": ch.reason if ch is not None else "",
        "channel_inside_ratio": float(ch.inside_ratio) if ch is not None and ch.valid else None,
        "channel_lower": float(sig.extras["channel_lower"]) if "channel_lower" in sig.extras else None,
        "channel_upper": float(sig.extras["channel_upper"]) if "channel_upper" in sig.extras else None,
        "box_valid": bool(bx.valid) if bx is not None else False,
        "box_reason": bx.reason if bx is not None else "",
        "box_top": float(bx.top) if bx is not None and bx.valid else None,
        "box_bottom": float(bx.bottom) if bx is not None and bx.valid else None,
        "extras_note": {
            "box_note": sig.extras.get("box_note"),
            "channel_note": sig.extras.get("channel_note"),
        },
        "resonance": bool(getattr(sig, "resonance", False) or sig.action.startswith("强烈")),
        "confluence": dict(_confluence_of(sig)),
        "multi_resonance": bool(_confluence_of(sig).get("active")),
        "factors": list((sig.extras or {}).get("factors") or []),
        "factor_notes": list((sig.extras or {}).get("factor_notes") or []),
        "channel_kind": (sig.channel.kind if sig.channel is not None else "") or (sig.extras or {}).get("channel_kind") or "",
        "retest_hold": bool((sig.channel.retest_hold if sig.channel is not None else False) or (sig.box.retest_hold if sig.box is not None else False)),
        "breakout": (sig.channel.breakout if sig.channel is not None else None) or (sig.box.breakout if sig.box is not None else None),
        "break_state": (getattr(sig.channel, "break_state", None) if sig.channel is not None else None) or (getattr(sig.box, "break_state", None) if sig.box is not None else None),
        "state_cn": (getattr(sig.channel, "state_cn", "") if sig.channel is not None else "") or (getattr(sig.box, "state_cn", "") if sig.box is not None else ""),
        "rsi": (sig.extras or {}).get("rsi"),
    }


def _conf_rank(sig: Signal) -> tuple[int, int]:
    conf = _confluence_of(sig)
    if conf.get("active"):
        return (0, -int(conf.get("agree_count") or 0))
    if sig.action.startswith("强烈"):
        return (1, 0)
    return (2, 0)


def primary_summary(signals: list[Signal]) -> dict[str, Any]:
    primaries = [s for s in signals if is_primary(s)]
    sells = [s for s in primaries if s.action in {"该卖", "强烈该卖"}]
    sells.sort(key=lambda s: (*_conf_rank(s), 0 if s.action == "强烈该卖" else 1))
    buys = [s for s in primaries if s.action in {"该买", "强烈该买"}]
    buys.sort(key=lambda s: (*_conf_rank(s), 0 if s.action == "强烈该买" else 1))
    # 展示用：把「多策略共振」但通道规则仍为观望的行也列入主推荐区，不改变 is_primary / 纸面记账。
    extra_res = [
        s
        for s in signals
        if _confluence_of(s).get("active") and s not in sells and s not in buys
    ]
    extra_res.sort(key=lambda s: _conf_rank(s))
    extra_sells = [s for s in extra_res if _confluence_of(s).get("side") == "short"]
    extra_buys = [s for s in extra_res if _confluence_of(s).get("side") == "long"]
    if sells or extra_sells:
        lead = extra_sells + sells
        action = "该卖"
    elif buys or extra_buys:
        lead = extra_buys + buys
        action = "该买"
    else:
        action = "观望"
        lead = []
    # 去重并保持优先顺序
    seen: set[tuple] = set()
    uniq: list[Signal] = []
    for s in lead:
        key = (s.symbol, s.market, s.interval)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(s)
    lead = uniq
    display_action = action
    lead_conf = _confluence_of(lead[0]) if lead else {}
    if lead and lead_conf.get("active"):
        display_action = lead_conf.get("label") or (
            "多策略共振卖出" if lead_conf.get("side") == "short" else "多策略共振买入"
        )
        action = display_action
    elif lead:
        action = lead[0].action
        display_action = action
    def _head_bit(s: Signal) -> str:
        conf = _confluence_of(s)
        base = f"{s.symbol} {s.market_cn} {s.interval_cn}"
        if conf.get("active"):
            return base + f" {conf.get('label') or '多策略共振'}（{conf.get('tally') or ''}）"
        if s.strengthened and s.action == "该卖":
            return base + "【加强】"
        if s.action.startswith("强烈"):
            return base + f" {s.action}"
        return base

    preview_n = 6
    head_bits = [_head_bit(s) for s in lead[:preview_n]]
    if lead and len(lead) > preview_n:
        headline = "、".join(head_bits) + f"，还有 {len(lead) - preview_n} 条"
    elif lead:
        headline = "、".join(head_bits)
    else:
        headline = "当前无主推荐买卖信号，观望。"
    return {
        "action": action,
        "display_action": display_action,
        "count": len(lead),
        "item_preview": preview_n,
        "items": [signal_to_dict(s) for s in lead],
        "confluence": lead_conf if lead_conf.get("active") else {},
        "headline": headline,
    }


def _one_job(cfg: dict, symbol: str, market: str, interval: str, category: str, category_cn: str, *, interactive: bool = False) -> dict[str, Any]:
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    endpoints = cfg.get("endpoints", {})
    limit = int(cfg.get("kline_limit", 500))
    if interval in ("1m", "5m"):
        scalp_lim = int((cfg.get("scan") or {}).get("scalp_kline_limit", 300))
        limit = min(limit, max(120, scalp_lim))
    label = f"{symbol} {MARKET_CN.get(market, market)} {interval}"
    df_all = fetch_klines(
        symbol=symbol,
        interval=interval,
        market=market,
        limit=limit,
        endpoints=endpoints,
        tz_name=tz_name,
        use_cache=True,
        include_forming=True,
        timeout=5 if interactive else 8,
        retries=1 if interactive else 2,
        quick_fallback=interactive,
    )
    forming_row = None
    df = df_all
    try:
        import time as _time
        step = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}.get(interval, 3600)
        last = df_all.iloc[-1]
        last_open = None
        if "open_time_ms" in df_all.columns:
            last_open = float(last["open_time_ms"]) / 1000.0
        elif "time" in df_all.columns:
            last_open = float(last["time"])
        if last_open is not None and last_open + step > _time.time() + 1 and len(df_all) >= 2:
            forming_row = last
            df = df_all.iloc[:-1].copy()
    except Exception:
        df = df_all
        forming_row = None
    df = add_indicators(df, cfg)
    sig = evaluate_bar(df, cfg, symbol, market, interval)
    sig.extras["category"] = category
    sig.extras["category_cn"] = category_cn
    chart = build_chart_payload(df, sig)
    chart["category"] = category
    if forming_row is not None:
        try:
            t = int(forming_row["open_time_ms"] // 1000) if "open_time_ms" in forming_row else int(forming_row.get("time") or 0)
            bar = {
                "time": t,
                "open": float(forming_row["open"]),
                "high": float(forming_row["high"]),
                "low": float(forming_row["low"]),
                "close": float(forming_row["close"]),
            }
            bars = list(chart.get("candles") or [])
            if bars and int(bars[-1]["time"]) == bar["time"]:
                bars[-1] = bar
            elif not bars or int(bars[-1]["time"]) < bar["time"]:
                bars.append(bar)
            chart["candles"] = bars
            chart["live"] = True
            chart["live_price"] = bar["close"]
        except Exception:
            pass
    try:
        conf = evaluate_confluence(chart)
    except Exception:
        conf = {"active": False}
    chart["confluence"] = conf
    sig.extras["confluence"] = conf
    # 扫描阶段不同步去拉 15m/1h/4h/1d：那会把公开接口打满，拖慢用户正在看的主图。
    # 多周期均线改由 /api/chart 在出图后按缓存/并行短等待补上。
    return {"ok": True, "label": label, "sig": sig, "chart": chart, "price": float(sig.price)}


def scan_all(cfg: dict) -> ScanBundle:
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    intervals = list(cfg.get("intervals", ["15m", "1h", "4h", "1d"]))
    instruments = load_universe(cfg)
    jobs = list(scan_jobs(instruments, intervals))
    # 短线 1m/5m：只追加配置的市场（默认仅 futures_um），不扫现货短周期
    scan_cfg = cfg.get("scan") or {}
    scalp_intervals = list(scan_cfg.get("scalp_intervals") or [])
    scalp_markets = set(scan_cfg.get("scalp_markets") or ["futures_um"])
    if scalp_intervals:
        seen = set(jobs)
        for job in scan_jobs(instruments, scalp_intervals):
            if job[1] in scalp_markets and job not in seen:
                jobs.append(job)
                seen.add(job)
    stamp = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M:%S")
    cat_cn = {i.symbol: i.category_cn for i in instruments}
    cat = {i.symbol: i.category for i in instruments}

    signals: list[Signal] = []
    errors: list[str] = []
    fetched_ok: list[str] = []
    charts: dict[str, dict[str, Any]] = {}
    prices: dict[str, float] = {}
    expected = len(jobs)

    workers = int((cfg.get("scan") or {}).get("workers", 6))
    workers = max(1, min(workers, 8))

    def run(job):
        symbol, market, interval, category = job
        return symbol, market, interval, _one_job(cfg, symbol, market, interval, category, cat_cn.get(symbol, ""))

    if expected == 0:
        return ScanBundle([], [], ["配置中没有可扫描的交易对"], {}, {}, stamp, 0, tz_name, instruments)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(run, job) for job in jobs]
        for fut in as_completed(futs):
            try:
                symbol, market, interval, result = fut.result()
            except KlineFetchError as exc:
                errors.append(str(exc))
                continue
            except Exception as exc:
                errors.append(f"计算失败: {exc}")
                continue
            if not result.get("ok"):
                errors.append(result.get("error") or "未知错误")
                continue
            sig: Signal = result["sig"]
            signals.append(sig)
            charts[chart_key(symbol, market, interval)] = result["chart"]
            fetched_ok.append(result["label"])
            # 同一市场保留更短周期的最新价（任务按 15m -> 1d 排列，先写入的优先）
            pk = price_key(symbol, market)
            if pk not in prices:
                # as_completed 不保序，下面再按周期覆盖修正
                prices[pk] = float(result["price"])

    # 用最短周期修正价格（15m 优先，其次 1h …）
    rank = {"1m": 0, "5m": 1, "15m": 2, "30m": 3, "1h": 4, "4h": 5, "1d": 6}
    best: dict[str, tuple[int, float]] = {}
    for sig in signals:
        pk = price_key(sig.symbol, sig.market)
        r = rank.get(sig.interval, 9)
        if pk not in best or r < best[pk][0]:
            best[pk] = (r, float(sig.price))
    prices = {k: v[1] for k, v in best.items()}

    signals = apply_multi_timeframe(signals)
    for sig in signals:
        if not sig.extras.get("category"):
            sig.extras["category"] = cat.get(sig.symbol, "")
            sig.extras["category_cn"] = cat_cn.get(sig.symbol, "")
        key = chart_key(sig.symbol, sig.market, sig.interval)
        if key not in charts:
            continue
        charts[key]["action"] = sig.action
        charts[key]["suppressed"] = bool(sig.suppressed)
        charts[key]["strengthened"] = bool(sig.strengthened)
        charts[key]["reasons"] = list(sig.reasons)
        charts[key]["category"] = sig.extras.get("category")
        last_t = charts[key]["candles"][-1]["time"] if charts[key]["candles"] else None
        charts[key]["markers"] = _markers_for(sig, last_t)
        if (sig.extras or {}).get("confluence"):
            charts[key]["confluence"] = sig.extras["confluence"]

    # 为日志阅读体验保持稳定顺序
    fetched_ok.sort()
    errors.sort()
    return ScanBundle(
        signals=signals,
        fetched_ok=fetched_ok,
        errors=errors,
        charts=charts,
        prices=prices,
        scanned_at=stamp,
        expected=expected,
        tz_name=tz_name,
        instruments=instruments,
    )
