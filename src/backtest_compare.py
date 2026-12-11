"""长样本对比回测（2026-12-11 新增）。

在同一份长历史（默认 3 年，data/history/）、同一套费用口径下对比：

  A  四道门·原版        原止损 max(区宽半宽, 1×ATR) + 原出场（_fd_trend_end / _fd_backup_exit），固定名义 1500U
  B  四道门·2R+以损定仓  原止损不变；加 2R 固定止盈；每笔风险 = 本金 1%
  C  四道门·B+三重滤网方向  B 的基础上，只保留与 MA40/MA160 方向一致的信号
  D  三重滤网            src/triple_screen.py（七步口诀），2R 止盈，以损定仓 1%

四道门信号逐根重放 evaluate_chart，代价高（约 30–40ms/根），结果缓存到
var/bt_cache/fd_<SYM>_<IV>_<首根>_<末根>.json，多进程并行生成。

样本内 / 样本外：按时间前 70% / 后 30% 切分（全部系列取同一个切分时点）。
三重滤网的参数只按资料默认值，不在样本外上调参。

用法：
  python -m src.backtest_compare --symbols BTCUSDT,ETHUSDT,SOLUSDT --intervals 1h,4h --days 1095 --workers 12
输出：var/backtest_compare.md、var/backtest_compare_trades.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from .bt_engine import TABLE_HEAD, EngineConfig, EntrySignal, fmt_row, simulate, summarize
from .history import load_history
from .triple_screen import TSParams, find_signals, trend_side

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "var" / "bt_cache"
TZ = ZoneInfo("Asia/Shanghai")
HOURS = {"15m": 0.25, "1h": 1.0, "4h": 4.0, "1d": 24.0}
HIGHER = {"15m": "1h", "1h": "4h", "4h": "1d"}
WARMUP = 200
WINDOW = 260


def _cfg() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ------------------------------------------------------------------ 四道门信号重放

CHUNK_SIZE = 2000


def _fd_chunk_job(args: tuple[str, str, int, int, int]) -> list[dict[str, Any]]:
    """对 [start_i, end_i) 区间逐根重放 evaluate_chart（只取前面 WINDOW 根，结果与全量逐根完全等价）。"""
    sym, iv, days, start_i, end_i = args
    df = load_history(sym, iv, days, refresh=False)
    if df.empty or start_i >= len(df):
        return []
    cfg = _cfg()
    from .indicators import add_indicators
    from .opportunity import _atr, _closed_candles, apply_config, evaluate_chart, style_for_interval
    from .paper_sim import _zone_width
    from .rules import evaluate_bar
    from .scan import build_chart_payload
    apply_config(cfg)
    lo_all = max(0, start_i - WINDOW - 50)
    hi_all = min(len(df), end_i)
    sub = df.iloc[lo_all:hi_all].copy()
    sub["open_time"] = pd.to_datetime(sub["open_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    sub["close_time"] = pd.to_datetime(sub["close_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    sub = add_indicators(sub, cfg)
    out: list[dict[str, Any]] = []
    for i in range(start_i, hi_all):
        rel = i - lo_all
        win = sub.iloc[max(0, rel + 1 - WINDOW): rel + 1]
        try:
            sig = evaluate_bar(win, cfg, sym, "futures_um", iv)
            chart = build_chart_payload(win, sig)
            chart["market"] = "futures_um"
            row = evaluate_chart(chart, style_for_interval(iv))
        except Exception:
            continue
        if not row or row.get("status") != "可交易机会" or row.get("direction") not in ("多", "空"):
            continue
        width = _zone_width(row)
        try:
            entry_atr = float(_atr(_closed_candles(chart)) or 0.0)
        except Exception:
            entry_atr = 0.0
        out.append({"i": i, "ms": int(df["open_time_ms"].iloc[i]),
                    "side": "long" if row["direction"] == "多" else "short",
                    "width": width, "atr": entry_atr})
    return out


def _collect_fd_signals(
    data: dict[tuple[str, str], pd.DataFrame],
    symbols: list[str],
    intervals: list[str],
    days: int,
    workers: int,
    t0: float,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    fd: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pending_chunks: list[tuple[str, str, int, int, int]] = []
    cache_paths: dict[tuple[str, str], Path] = {}
    for sym in symbols:
        for iv in intervals:
            df = data[(sym, iv)]
            if df.empty:
                fd[(sym, iv)] = []
                continue
            key = f"fd_{sym}_{iv}_{int(df['open_time_ms'].iloc[0])}_{int(df['open_time_ms'].iloc[-1])}.json"
            path = CACHE / key
            cache_paths[(sym, iv)] = path
            if path.is_file():
                fd[(sym, iv)] = json.loads(path.read_text(encoding="utf-8"))
                print(f"  四道门信号 {sym} {iv}: {len(fd[(sym, iv)])} 个（命中缓存）", flush=True)
            else:
                fd[(sym, iv)] = []
                for st in range(WARMUP, len(df), CHUNK_SIZE):
                    pending_chunks.append((sym, iv, days, st, min(len(df), st + CHUNK_SIZE)))
    if pending_chunks:
        print(f"  开始并行重放四道门信号：共 {len(pending_chunks)} 块（workers={workers}）...", flush=True)
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for (sym, iv, _, _, _), res in zip(pending_chunks, ex.map(_fd_chunk_job, pending_chunks)):
                fd[(sym, iv)].extend(res)
        CACHE.mkdir(parents=True, exist_ok=True)
        for (sym, iv), path in cache_paths.items():
            if not path.is_file():
                fd[(sym, iv)].sort(key=lambda x: x["i"])
                path.write_text(json.dumps(fd[(sym, iv)]), encoding="utf-8")
                print(f"  四道门信号 {sym} {iv}: {len(fd[(sym, iv)])} 个（累计 {time.time() - t0:.0f}s）", flush=True)
    return fd


# ------------------------------------------------------------------ A：原版出场

def _original_exit_fn(sym: str, iv: str, df: pd.DataFrame, series: dict, cfg: dict):
    """复刻 src/backtest.py 的出场：硬止损由引擎处理，这里只做 _fd_trend_end + _fd_backup_exit。"""
    from .paper_sim import _fd_backup_exit, _fd_trend_end
    from .rules import evaluate_bar

    fd_exit = (cfg.get("paper") or {}).get("four_door_exit") or {}
    trail = float(fd_exit.get("trailing_atr_mult", 2.0) or 2.0)
    nob = int(fd_exit.get("no_channel_bars", 3) or 3)
    step_ms = int(HOURS[iv] * 3_600_000)
    dfi = {k: v for k, v in series.items()}

    def sig_at(d: pd.DataFrame, s: str, ivx: str, end_i: int):
        win = d.iloc[max(0, end_i + 1 - WINDOW): end_i + 1]
        if len(win) < 30:
            return None
        try:
            return evaluate_bar(win, cfg, s, "futures_um", ivx)
        except Exception:
            return None

    def fn(j: int, pos: dict[str, Any]) -> float | None:
        pos.setdefault("fd_trail_extreme", pos["fill"])
        pos.setdefault("fd_unknown_bars", 0)
        pos.setdefault("entry_atr", pos.get("atr", 0.0))
        sigs = []
        s0 = sig_at(df, sym, iv, j)
        if s0 is not None:
            sigs.append(s0)
        bar_ms = int(df["open_time_ms"].iloc[j])
        h = HIGHER.get(iv)
        while h and (sym, h) in dfi:
            hdf = dfi[(sym, h)]
            cut = bar_ms + step_ms - int(HOURS[h] * 3_600_000)
            k = int(hdf["open_time_ms"].searchsorted(cut, side="right")) - 1
            if k >= 0:
                hs = sig_at(hdf, sym, h, k)
                if hs is not None:
                    sigs.append(hs)
            h = HIGHER.get(h)
        if not sigs:
            return None
        verdict, hsig, _ = _fd_trend_end(pos["side"], iv, sigs)
        if verdict == "exit" and hsig is not None:
            pos["exit_reason"] = "趋势结束"
            return float(hsig.price)
        b, bsig, why = _fd_backup_exit(pos["side"], iv, sigs, pos, verdict,
                                       trailing_atr_mult=trail, no_channel_bars=nob)
        if b == "exit" and bsig is not None:
            pos["exit_reason"] = "ATR追踪止损" if "追踪" in why else "高一级连续unknown"
            return float(bsig.price)
        return None

    return fn


def _prep_df(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    from .indicators import add_indicators
    out = df.copy()
    out["open_time"] = pd.to_datetime(out["open_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    out["close_time"] = pd.to_datetime(out["close_time_ms"], unit="ms", utc=True).dt.tz_convert(TZ)
    return add_indicators(out, cfg)


def _variant_a_job(args: tuple[str, str, int, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    sym, iv, days, sigs = args
    from .paper_sim import _stop_distance
    cfg = _cfg()
    paper = cfg.get("paper") or {}
    ec = EngineConfig(sizing="fixed",
                      fixed_notional=float(paper.get("order_margin_usdt", 500)) * float(paper.get("leverage", 3)),
                      max_stop_pct=1.0)
    df = _prep_df(load_history(sym, iv, days, refresh=False), cfg)
    series = {(sym, iv): df}
    h = HIGHER.get(iv)
    while h:
        series[(sym, h)] = _prep_df(load_history(sym, h, days, refresh=False), cfg)
        h = HIGHER.get(h)
    entries = []
    for s in sigs:
        w = s.get("width")
        if not w or w <= 0:
            continue
        c = float(df["close"].iloc[s["i"]])
        dist = _stop_distance(c, w, s["atr"] or None)
        stop = c - dist if s["side"] == "long" else c + dist
        entries.append(EntrySignal(i=s["i"], side=s["side"], stop=stop, target_r=None, tag="四道门",
                                   meta={"atr": s["atr"]}))
    fn = _original_exit_fn(sym, iv, df, series, cfg)
    return simulate(df, entries, ec, symbol=sym, interval=iv, bar_hours=HOURS[iv],
                    exit_fn=fn, strategy="A 四道门·原版")


# ------------------------------------------------------------------ 主流程

def _fd_entries(df: pd.DataFrame, sigs: list[dict[str, Any]], *, ts_filter: bool) -> list[EntrySignal]:
    from .paper_sim import _stop_distance
    tside = trend_side(df).to_numpy() if ts_filter else None
    out = []
    for s in sigs:
        w = s.get("width")
        if not w or w <= 0:
            continue
        if tside is not None:
            need = 1 if s["side"] == "long" else -1
            if int(tside[s["i"]]) != need:
                continue
        c = float(df["close"].iloc[s["i"]])
        dist = _stop_distance(c, w, s["atr"] or None)
        stop = c - dist if s["side"] == "long" else c + dist
        out.append(EntrySignal(i=s["i"], side=s["side"], stop=stop, target_r=2.0, tag="四道门"))
    return out


def run(symbols: list[str], intervals: list[str], days: int, workers: int, skip_a: bool = False, refresh: bool = False) -> dict[str, Any]:
    t0 = time.time()
    # 先确保历史数据就绪（含高一级周期）
    need = set()
    for s in symbols:
        for iv in intervals:
            need.add((s, iv))
            h = HIGHER.get(iv)
            while h:
                need.add((s, h))
                h = HIGHER.get(h)
    data: dict[tuple[str, str], pd.DataFrame] = {}
    for s, iv in sorted(need):
        data[(s, iv)] = load_history(s, iv, days, refresh=refresh)
    fd = _collect_fd_signals(data, symbols, intervals, days, workers, t0)
    split = min(int(data[(s, iv)]["open_time_ms"].iloc[int(len(data[(s, iv)]) * 0.7)])
                for s in symbols for iv in intervals)
    ec = EngineConfig()   # 以损定仓 1%，3 倍名义上限
    trades: dict[str, list[dict[str, Any]]] = {}
    if not skip_a:
        a: list[dict[str, Any]] = []
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for tr in ex.map(_variant_a_job, [(s, iv, days, fd[(s, iv)]) for s in symbols for iv in intervals]):
                a += tr
        trades["A 四道门·原版"] = a
        print(f"  A 完成（{time.time() - t0:.0f}s）", flush=True)
    b, c, d = [], [], []
    ts_p = TSParams()
    for s in symbols:
        for iv in intervals:
            df = data[(s, iv)]
            b += simulate(df, _fd_entries(df, fd[(s, iv)], ts_filter=False), ec, symbol=s, interval=iv,
                          bar_hours=HOURS[iv], strategy="B 四道门·2R+以损定仓")
            c += simulate(df, _fd_entries(df, fd[(s, iv)], ts_filter=True), ec, symbol=s, interval=iv,
                          bar_hours=HOURS[iv], strategy="C 四道门·B+三重滤网方向")
            d += simulate(df, find_signals(df, ts_p), ec, symbol=s, interval=iv,
                          bar_hours=HOURS[iv], strategy="D 三重滤网")
    trades["B 四道门·2R+以损定仓"] = b
    trades["C 四道门·B+三重滤网方向"] = c
    trades["D 三重滤网"] = d
    first = min(int(data[(s, iv)]["open_time_ms"].iloc[0]) for s in symbols for iv in intervals)
    last = max(int(data[(s, iv)]["open_time_ms"].iloc[-1]) for s in symbols for iv in intervals)
    return {"symbols": symbols, "intervals": intervals, "days": days, "split_ms": split,
            "first_ms": first, "last_ms": last, "trades": trades, "cash": ec.cash,
            "ts_params": ts_p.to_dict(), "elapsed": time.time() - t0}


def _d(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y-%m-%d")


def write_report(res: dict[str, Any]) -> tuple[Path, Path]:
    var = ROOT / "var"
    var.mkdir(exist_ok=True)
    cash = res["cash"]
    L: list[str] = []
    L.append("# 长样本对比回测报告")
    L.append("")
    L.append(f"生成时间：{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')} 北京时间")
    L.append(f"标的：{', '.join(res['symbols'])}；周期：{', '.join(res['intervals'])}；"
             f"区间：{_d(res['first_ms'])} → {_d(res['last_ms'])}（约 {res['days']} 天）")
    L.append(f"样本内 / 样本外切分点：{_d(res['split_ms'])}（前 70% / 后 30%）")
    L.append("")
    sums = {k: summarize(v, cash, res["split_ms"]) for k, v in res["trades"].items()}
    L.append("## 总览（全样本）")
    L.append("")
    L.append(TABLE_HEAD)
    for k, s in sums.items():
        L.append(fmt_row(k, s["all"]))
    L.append("")
    L.append("## 样本内 vs 样本外")
    L.append("")
    L.append(TABLE_HEAD)
    for k, s in sums.items():
        L.append(fmt_row(f"{k}·样本内", s["in_sample"]))
        L.append(fmt_row(f"{k}·样本外", s["out_sample"]))
    for k, s in sums.items():
        L.append("")
        L.append(f"## {k} 拆分")
        for g, title in (("by_interval", "按周期"), ("by_symbol", "按标的"), ("by_side", "按方向"),
                         ("by_year", "按年份"), ("by_tag", "按位置标签")):
            if len(s[g]) <= 1 and g == "by_tag":
                continue
            L.append("")
            L.append(f"**{title}**")
            L.append("")
            L.append(TABLE_HEAD)
            for kk, vv in s[g].items():
                L.append(fmt_row(kk, vv))
        reasons: dict[str, list] = {}
        for t in res["trades"][k]:
            reasons.setdefault(t["exit_reason"], []).append(t)
        L.append("")
        L.append("**出场分布**：" + "；".join(
            f"{r} {len(v)} 笔 / {sum(x['pnl_net'] for x in v):+.1f}U" for r, v in sorted(reasons.items(), key=lambda kv: -len(kv[1]))))
    L.append("")
    L.append("## 口径")
    L.append("")
    L.append("- 数据：data-api.binance.vision 现货 K 线作永续价格代理（本机 fapi 不可用）；资金费按 0.01%/8h 默认费率、多付空收。")
    L.append("- 成交：信号根收盘价 ± 滑点 5bps；taker 0.05%/边；同一根内止损止盈都触及按止损计；跳空按开盘价成交。")
    L.append("- 同一 (标的, 周期) 同时最多一仓；不同系列可同时持仓（未设组合总仓位上限）。")
    L.append("- A：固定名义 1500U（500U×3）；B/C/D：以损定仓，每笔亏到止损 = 本金 1%（100U），单笔名义上限 3 倍本金。R = 净盈亏 / 初始风险（含费用）。")
    L.append("- A 的出场完整复用 paper_sim._fd_trend_end / _fd_backup_exit；B/C 只换出场（2R 止盈）与仓位，入场信号与止损和 A 完全相同。")
    L.append(f"- D 三重滤网参数（资料默认，未调参）：`{json.dumps(res['ts_params'], ensure_ascii=False)}`")
    L.append("- 回测不等于实盘；样本外结果才是主要参考，样本量小于 30 笔的分组不要下结论。")
    rp = var / "backtest_compare.md"
    rp.write_text("\n".join(L) + "\n", encoding="utf-8")
    cp = var / "backtest_compare_trades.csv"
    rows = [t for v in res["trades"].values() for t in v]
    if rows:
        with open(cp, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    return rp, cp


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="长样本对比回测：四道门 vs 三重滤网")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    ap.add_argument("--intervals", default="1h,4h")
    ap.add_argument("--days", type=int, default=1095)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--skip-a", action="store_true", help="跳过 A（原版出场较慢）")
    ap.add_argument("--refresh", action="store_true", help="强制从远程补拉最新历史 K 线")
    a = ap.parse_args(argv)
    res = run([s.strip().upper() for s in a.symbols.split(",") if s.strip()],
              [s.strip() for s in a.intervals.split(",") if s.strip()], a.days, a.workers, a.skip_a, a.refresh)
    rp, cp = write_report(res)
    cash = res["cash"]
    for k, v in res["trades"].items():
        s = summarize(v, cash, res["split_ms"])
        print(fmt_row(k, s["all"]), "| 样本外", fmt_row("", s["out_sample"]))
    print(f"报告：{rp}\n逐笔：{cp}\n耗时：{res['elapsed']:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
