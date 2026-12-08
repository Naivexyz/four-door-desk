"""本机 Grok Bot 策略盒：按自然语言规则筛选币安 Alpha 代币。

数据源均为公开接口，不使用 API Key，不下单，也不调用云端模型。
IO 按币安 U 本位未平仓合约名义（USDT，即 Open Interest × 标记价格）计算。
某项暂时拿不到则标记「暂无数据」，不填假数。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlencode

import requests


ALPHA_LIST = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list"
ALPHA_KLINES = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
FAPI_EXCHANGE = "https://fapi.binance.com/fapi/v1/exchangeInfo"
SPOT_EXCHANGE = "https://api.binance.com/api/v3/exchangeInfo"
FAPI_OI = "https://fapi.binance.com/fapi/v1/openInterest"
FAPI_PREMIUM = "https://fapi.binance.com/fapi/v1/premiumIndex"
FAPI_KLINES = "https://fapi.binance.com/fapi/v1/klines"
SPOT_KLINES = "https://api.binance.com/api/v3/klines"
CG_SEARCH = "https://api.coingecko.com/api/v3/search"
CG_TICKERS = "https://api.coingecko.com/api/v3/coins/{id}/tickers"

UA = {"User-Agent": "channel-signal/1.3 (local desk; public market data)"}

DEFAULT_PROMPT = (
    "1. 代币属于 BSC 链\n"
    "2. 代币已经上市币安合约\n"
    "3. 如果其他交易所也有现货、合约，请列出\n"
    "4. IO/市值 不小于 30%\n"
    "5. IO 按 U 本位计算不低于 5M\n"
    "6. 代币近一年没有超过 1000% 涨幅"
)

BSC_NAMES = {"BSC", "BNB", "BNB CHAIN", "BNB SMART CHAIN", "BNBSmartCHAIN", "OPBNB"}


@dataclass
class ScreenSpec:
    chain: str | None = "BSC"
    require_binance_futures: bool = True
    list_other_exchanges: bool = True
    io_mcap_min: float | None = 0.30
    io_usdt_min: float | None = 5_000_000.0
    max_year_gain: float | None = 10.0  # 10 = 1000%
    raw: str = ""
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "chain": self.chain,
            "require_binance_futures": self.require_binance_futures,
            "list_other_exchanges": self.list_other_exchanges,
            "io_mcap_min": self.io_mcap_min,
            "io_usdt_min": self.io_usdt_min,
            "max_year_gain": self.max_year_gain,
            "notes": list(self.notes),
        }


def parse_prompt(text: str) -> ScreenSpec:
    """从自然语言里抽出可执行规则。只识别明确条件，不编造用户没写的门槛。"""
    raw = (text or "").strip() or DEFAULT_PROMPT
    spec = ScreenSpec(raw=raw, chain=None, require_binance_futures=False,
                      list_other_exchanges=False, io_mcap_min=None,
                      io_usdt_min=None, max_year_gain=None)
    t = raw.replace("＋", "+")
    low = t.lower()

    if re.search(r"\bBSC\b|币安智能链|BNB\s*Chain|BNB Smart Chain", t, re.I):
        spec.chain = "BSC"
    if re.search(r"币安(U\s*本位)?合约|已(经)?上市币安合约|U\s*本位", t):
        spec.require_binance_futures = True
    if re.search(r"其他交易所|别的交易所|现货[、,，]?合约", t):
        spec.list_other_exchanges = True

    m = re.search(r"IO\s*/\s*市值[^0-9]{0,12}(\d+(?:\.\d+)?)\s*%", t, re.I)
    if not m:
        m = re.search(r"市值比[^0-9]{0,8}(\d+(?:\.\d+)?)\s*%", t)
    if m:
        spec.io_mcap_min = float(m.group(1)) / 100.0

    m = re.search(r"IO[^0-9]{0,24}(\d+(?:\.\d+)?)\s*(百万|百万U|M|m|万)", t)
    if m:
        n = float(m.group(1))
        unit = m.group(2)
        if unit in {"百万", "百万U", "M", "m"}:
            spec.io_usdt_min = n * 1_000_000
        else:
            spec.io_usdt_min = n * 10_000
    else:
        m = re.search(r"IO[^0-9]{0,24}(\d+(?:\.\d+)?)\s*U", t)
        if m:
            spec.io_usdt_min = float(m.group(1))

    m = re.search(r"(一年|近一年|12\s*个?月).{0,16}(不超过|没有超过|未超过|低于|小于)\s*(\d+(?:\.\d+)?)\s*%", t)
    if not m:
        m = re.search(r"(不超过|没有超过|未超过)\s*(\d+(?:\.\d+)?)\s*%\s*涨幅", t)
        if m:
            spec.max_year_gain = float(m.group(2)) / 100.0
    else:
        spec.max_year_gain = float(m.group(3)) / 100.0

    # 与默认示例高度相似时，补全 6 条标准条件
    if (spec.chain == "BSC" and spec.require_binance_futures and spec.list_other_exchanges
            and spec.io_mcap_min is None and "30%" in t and "IO" in t.upper()):
        spec.io_mcap_min = 0.30
    if "5M" in t.upper() or "5m" in t or "500万" in t:
        if spec.io_usdt_min is None and re.search(r"IO", t, re.I):
            spec.io_usdt_min = 5_000_000.0

    recognized = []
    if spec.chain:
        recognized.append(f"链={spec.chain}")
    if spec.require_binance_futures:
        recognized.append("需已上币安 U 本位合约")
    if spec.list_other_exchanges:
        recognized.append("列出其他交易所现货/合约")
    if spec.io_mcap_min is not None:
        recognized.append(f"IO/市值 ≥ {spec.io_mcap_min:.0%}")
    if spec.io_usdt_min is not None:
        recognized.append(f"IO 名义 ≥ {spec.io_usdt_min/1e6:.2f}M USDT")
    if spec.max_year_gain is not None:
        recognized.append(f"近一年最大涨幅 ≤ {spec.max_year_gain:.0%}")
    if not recognized:
        spec.notes.append("未能从这段话里解析出可执行条件，请写明链、合约、IO 或涨幅门槛。")
    else:
        spec.notes.append("已按规则解析：" + "；".join(recognized) + "。本机规则筛选，未调用云端模型。")
    return spec


class AlphaScreener:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._session = requests.Session()
        self._session.headers.update(UA)

    def start(self, prompt: str) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "status": "running",
            "prompt": prompt,
            "spec": {},
            "steps": [],
            "logs": [],
            "counts": {"total": 0, "kept": 0, "eliminated": 0},
            "results": [],
            "eliminated": [],
            "error": None,
            "started_at": time.time(),
            "finished_at": None,
            "events": [],
            "cv": threading.Condition(),
        }
        with self._lock:
            self._jobs[job_id] = job
        t = threading.Thread(target=self._run, args=(job_id, prompt), name=f"alpha-{job_id}", daemon=True)
        t.start()
        return job_id

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            return self._public(job)

    def wait_events(self, job_id: str, after: int, timeout: float = 1.0) -> tuple[list[dict], bool]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return [], True
            cv: threading.Condition = job["cv"]
        with cv:
            if len(job["events"]) <= after and job["status"] == "running":
                cv.wait(timeout)
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return [], True
            ev = list(job["events"][after:])
            done = job["status"] != "running"
            return ev, done

    def _public(self, job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["id"],
            "status": job["status"],
            "prompt": job["prompt"],
            "spec": job["spec"],
            "steps": list(job["steps"]),
            "logs": list(job["logs"][-80:]),
            "counts": dict(job["counts"]),
            "results": list(job["results"]),
            "eliminated_sample": list(job["eliminated"][:40]),
            "eliminated_count": len(job["eliminated"]),
            "error": job["error"],
            "engine": "local-rules",
        }

    def _emit(self, job: dict[str, Any], event: dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault("ts", time.time())
        with self._lock:
            job["events"].append(event)
            if event.get("type") == "log":
                job["logs"].append(event.get("text") or "")
            if event.get("type") == "counts":
                job["counts"].update({k: event[k] for k in ("total", "kept", "eliminated") if k in event})
            if event.get("type") == "step":
                sid = event.get("id")
                found = False
                for step in job["steps"]:
                    if step.get("id") == sid:
                        step.update(event)
                        found = True
                        break
                if not found:
                    job["steps"].append({k: event[k] for k in ("id", "title", "status", "detail") if k in event})
            cv: threading.Condition = job["cv"]
        with cv:
            cv.notify_all()

    def _get_json(self, url: str, timeout: int = 20) -> Any:
        r = self._session.get(url, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def _run(self, job_id: str, prompt: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
        try:
            spec = parse_prompt(prompt)
            job["spec"] = spec.as_dict()
            self._emit(job, {"type": "step", "id": "parse", "title": "解析策略条件", "status": "running"})
            for note in spec.notes:
                self._emit(job, {"type": "log", "text": note})
            if not any([spec.chain, spec.require_binance_futures, spec.io_mcap_min, spec.io_usdt_min, spec.max_year_gain]):
                self._emit(job, {"type": "step", "id": "parse", "title": "解析策略条件", "status": "fail", "detail": "没有可执行条件"})
                job["status"] = "error"
                job["error"] = "没有可执行条件"
                job["finished_at"] = time.time()
                self._emit(job, {"type": "done"})
                return
            self._emit(job, {"type": "step", "id": "parse", "title": "解析策略条件", "status": "ok", "detail": "；".join(spec.notes)})

            tokens = self._load_alpha(job)
            kept = tokens
            eliminated: list[dict[str, Any]] = []

            if spec.chain:
                kept, dropped = self._filter_chain(job, kept, spec.chain)
                eliminated.extend(dropped)

            fut_map, spot_map = self._load_binance_markets(job)
            if spec.require_binance_futures:
                kept, dropped = self._filter_binance_futures(job, kept, fut_map, spot_map)
                eliminated.extend(dropped)
            else:
                # 即使不强制，也标注是否已上合约，便于展示
                for tok in kept:
                    self._annotate_binance(tok, fut_map, spot_map)

            # 余下代币通常不多，再查 IO、年涨幅、其他交易所
            self._enrich_oi_and_mcap(job, kept)
            if spec.io_usdt_min is not None or spec.io_mcap_min is not None:
                kept, dropped = self._filter_io(job, kept, spec)
                eliminated.extend(dropped)

            self._enrich_year_gain(job, kept)
            if spec.max_year_gain is not None:
                kept, dropped = self._filter_gain(job, kept, spec.max_year_gain)
                eliminated.extend(dropped)

            if spec.list_other_exchanges:
                self._enrich_other_exchanges(job, kept)

            job["results"] = kept
            job["eliminated"] = eliminated
            job["counts"] = {"total": len(tokens), "kept": len(kept), "eliminated": len(eliminated)}
            self._emit(job, {"type": "counts", **job["counts"]})
            self._emit(job, {"type": "step", "id": "done", "title": "汇总结果", "status": "ok",
                             "detail": f"通过 {len(kept)} 个，淘汰 {len(eliminated)} 个"})
            job["status"] = "done"
            job["finished_at"] = time.time()
            self._emit(job, {"type": "done", "results": kept, "counts": job["counts"]})
        except Exception as exc:
            job["status"] = "error"
            job["error"] = str(exc)
            job["finished_at"] = time.time()
            self._emit(job, {"type": "log", "text": f"筛选中断：{exc}"})
            self._emit(job, {"type": "done"})

    def _load_alpha(self, job: dict[str, Any]) -> list[dict[str, Any]]:
        self._emit(job, {"type": "step", "id": "alpha", "title": "拉取币安官方 Alpha 列表", "status": "running"})
        self._emit(job, {"type": "log", "text": "请求 Binance Alpha Token List（公开接口，无需密钥）…"})
        data = self._get_json(ALPHA_LIST, timeout=30)
        if not (isinstance(data, dict) and data.get("success") and data.get("code") in ("000000", 0, "0", None)):
            # 有的成功响应只有 data
            if not (isinstance(data, dict) and data.get("data")):
                raise RuntimeError(f"Alpha 列表返回异常：{data.get('code') if isinstance(data, dict) else '非 JSON 对象'}")
        rows = data.get("data") or []
        tokens = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("offline"):
                continue
            tokens.append({
                "symbol": str(row.get("symbol") or "").strip(),
                "name": str(row.get("name") or row.get("symbol") or "").strip(),
                "chain": str(row.get("chainName") or "").strip(),
                "chain_id": str(row.get("chainId") or "").strip(),
                "contract": str(row.get("contractAddress") or "").strip(),
                "alpha_id": str(row.get("alphaId") or "").strip(),
                "cex_coin": str(row.get("cexCoinName") or "").strip(),
                "listing_cex": bool(row.get("listingCex")),
                "market_cap": _to_float(row.get("marketCap")),
                "fdv": _to_float(row.get("fdv")),
                "price": _to_float(row.get("price")),
                "listing_time": row.get("listingTime"),
                "source": "binance-alpha-token-list",
            })
        self._emit(job, {"type": "step", "id": "alpha", "title": "拉取币安官方 Alpha 列表", "status": "ok",
                         "detail": f"共 {len(tokens)} 个在线代币"})
        self._emit(job, {"type": "log", "text": f"官方列表返回 {len(tokens)} 个在线 Alpha 代币（已排除 offline）。"})
        self._emit(job, {"type": "counts", "total": len(tokens), "kept": len(tokens), "eliminated": 0})
        return tokens

    def _filter_chain(self, job: dict[str, Any], tokens: list[dict], chain: str) -> tuple[list, list]:
        self._emit(job, {"type": "step", "id": "chain", "title": f"筛选链 = {chain}", "status": "running"})
        kept, dropped = [], []
        for tok in tokens:
            if _is_bsc(tok) if chain.upper() == "BSC" else tok["chain"].upper() == chain.upper():
                kept.append(tok)
            else:
                dropped.append(_drop(tok, f"链为 {tok['chain'] or '未知'}，不是 {chain}"))
        self._emit(job, {"type": "step", "id": "chain", "title": f"筛选链 = {chain}", "status": "ok",
                         "detail": f"通过 {len(kept)}，淘汰 {len(dropped)}"})
        self._emit(job, {"type": "log", "text": f"BSC/链筛选：{len(kept)} 通过，{len(dropped)} 淘汰。"})
        self._emit(job, {"type": "counts", "total": job["counts"].get("total") or len(tokens) + len(dropped),
                         "kept": len(kept), "eliminated": (job["counts"].get("eliminated") or 0) + len(dropped)})
        return kept, dropped

    def _load_binance_markets(self, job: dict[str, Any]) -> tuple[dict[str, dict], dict[str, dict]]:
        self._emit(job, {"type": "step", "id": "bn_markets", "title": "对照币安现货与 U 本位合约", "status": "running"})
        fut: dict[str, dict] = {}
        spot: dict[str, dict] = {}
        try:
            data = self._get_json(FAPI_EXCHANGE, timeout=20)
            for s in data.get("symbols") or []:
                if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
                    continue
                if s.get("contractType") not in {"PERPETUAL", "TRADIFI_PERPETUAL"}:
                    continue
                fut[s["symbol"]] = {
                    "symbol": s["symbol"],
                    "contractType": s.get("contractType"),
                    "base": s.get("baseAsset"),
                }
        except Exception as exc:
            self._emit(job, {"type": "log", "text": f"U 本位 exchangeInfo 失败：{exc}"})
        try:
            data = self._get_json(SPOT_EXCHANGE, timeout=20)
            for s in data.get("symbols") or []:
                if s.get("quoteAsset") != "USDT" or s.get("status") != "TRADING":
                    continue
                spot[s["symbol"]] = {"symbol": s["symbol"], "base": s.get("baseAsset")}
        except Exception as exc:
            self._emit(job, {"type": "log", "text": f"现货 exchangeInfo 失败：{exc}"})
        self._emit(job, {"type": "step", "id": "bn_markets", "title": "对照币安现货与 U 本位合约", "status": "ok",
                         "detail": f"合约 {len(fut)} 个，现货 {len(spot)} 个交易对"})
        return fut, spot

    def _annotate_binance(self, tok: dict[str, Any], fut: dict, spot: dict) -> None:
        names = _name_candidates(tok)
        fut_hits = [fut[f"{n}USDT"] for n in names if f"{n}USDT" in fut]
        spot_hits = [spot[f"{n}USDT"] for n in names if f"{n}USDT" in spot]
        tok["binance_futures"] = [x["symbol"] for x in fut_hits]
        tok["binance_spot"] = [x["symbol"] for x in spot_hits]
        tok["binance_futures_on"] = bool(fut_hits)
        tok["binance_spot_on"] = bool(spot_hits)

    def _filter_binance_futures(self, job, tokens, fut, spot) -> tuple[list, list]:
        self._emit(job, {"type": "step", "id": "bn_fut", "title": "要求已上币安 U 本位合约", "status": "running"})
        kept, dropped = [], []
        for tok in tokens:
            self._annotate_binance(tok, fut, spot)
            if tok["binance_futures_on"]:
                kept.append(tok)
            else:
                extra = "（币安现货有 " + ",".join(tok["binance_spot"]) + "）" if tok["binance_spot_on"] else ""
                dropped.append(_drop(tok, "未在币安 U 本位合约找到对应交易对" + extra))
        self._emit(job, {"type": "step", "id": "bn_fut", "title": "要求已上币安 U 本位合约", "status": "ok",
                         "detail": f"通过 {len(kept)}，淘汰 {len(dropped)}"})
        self._emit(job, {"type": "log", "text": f"币安合约筛选：{len(kept)} 通过，{len(dropped)} 淘汰。"})
        self._emit(job, {"type": "counts", "kept": len(kept),
                         "eliminated": (job["counts"].get("eliminated") or 0) + len(dropped),
                         "total": job["counts"].get("total") or 0})
        return kept, dropped

    def _enrich_oi_and_mcap(self, job, tokens: list[dict]) -> None:
        self._emit(job, {"type": "step", "id": "oi", "title": "查询 U 本位 IO（未平仓名义）与市值", "status": "running"})
        self._emit(job, {"type": "log", "text": f"对 {len(tokens)} 个候选逐个拉取 openInterest 与标记价格…"})
        ok = 0
        for i, tok in enumerate(tokens, 1):
            tok["io_usdt"] = None
            tok["io_source"] = None
            tok["io_note"] = "暂无数据"
            tok["io_mcap"] = None
            if tok.get("market_cap") is None:
                tok["mcap_note"] = "暂无数据"
            else:
                tok["mcap_note"] = "来自币安 Alpha 列表 marketCap"
            for sym in tok.get("binance_futures") or []:
                try:
                    oi = self._get_json(f"{FAPI_OI}?symbol={sym}", timeout=10)
                    px = self._get_json(f"{FAPI_PREMIUM}?symbol={sym}", timeout=10)
                    qty = _to_float((oi or {}).get("openInterest"))
                    mark = _to_float((px or {}).get("markPrice"))
                    if qty is None or mark is None:
                        continue
                    tok["io_usdt"] = qty * mark
                    tok["io_source"] = f"{sym} openInterest×markPrice"
                    tok["io_note"] = f"{sym} 未平仓 {qty:.4g} × 标记价 {mark:g}"
                    ok += 1
                    break
                except Exception as exc:
                    tok["io_note"] = f"暂无数据（{sym}：{exc}）"
            if tok["io_usdt"] is not None and tok.get("market_cap"):
                if tok["market_cap"] > 0:
                    tok["io_mcap"] = tok["io_usdt"] / tok["market_cap"]
            if i % 5 == 0 or i == len(tokens):
                self._emit(job, {"type": "log", "text": f"IO 进度 {i}/{len(tokens)}，已取到 {ok} 个。"})
            time.sleep(0.12)
        self._emit(job, {"type": "step", "id": "oi", "title": "查询 U 本位 IO（未平仓名义）与市值", "status": "ok",
                         "detail": f"{ok}/{len(tokens)} 取到 IO"})

    def _filter_io(self, job, tokens, spec: ScreenSpec) -> tuple[list, list]:
        kept, dropped = [], []
        for tok in tokens:
            reasons = []
            if spec.io_usdt_min is not None:
                if tok.get("io_usdt") is None:
                    reasons.append("IO 暂无数据，无法验证 ≥ 门槛")
                elif tok["io_usdt"] < spec.io_usdt_min:
                    reasons.append(f"IO 名义 {tok['io_usdt']/1e6:.2f}M < {spec.io_usdt_min/1e6:.2f}M")
            if spec.io_mcap_min is not None:
                if tok.get("io_mcap") is None:
                    reasons.append("IO/市值 暂无数据，无法验证")
                elif tok["io_mcap"] < spec.io_mcap_min:
                    reasons.append(f"IO/市值 {tok['io_mcap']:.1%} < {spec.io_mcap_min:.0%}")
            if reasons:
                dropped.append(_drop(tok, "；".join(reasons)))
            else:
                kept.append(tok)
        self._emit(job, {"type": "step", "id": "io_filter", "title": "按 IO 与市值比筛选", "status": "ok",
                         "detail": f"通过 {len(kept)}，淘汰 {len(dropped)}"})
        self._emit(job, {"type": "log", "text": f"IO/市值筛选：{len(kept)} 通过，{len(dropped)} 淘汰。"})
        self._emit(job, {"type": "counts", "kept": len(kept),
                         "eliminated": (job["counts"].get("eliminated") or 0) + len(dropped),
                         "total": job["counts"].get("total") or 0})
        return kept, dropped

    def _enrich_year_gain(self, job, tokens: list[dict]) -> None:
        self._emit(job, {"type": "step", "id": "gain", "title": "计算近一年最大涨幅", "status": "running"})
        got = 0
        for i, tok in enumerate(tokens, 1):
            tok["year_gain"] = None
            tok["year_gain_note"] = "暂无数据"
            tok["year_span_days"] = None
            bars = None
            source = ""
            # 优先 U 本位日线，其次现货，再次 Alpha 日线
            for sym in tok.get("binance_futures") or []:
                bars = self._klines(FAPI_KLINES, sym, "1d", 366)
                if bars:
                    source = f"币安合约 {sym} 1d"
                    break
            if not bars:
                for sym in tok.get("binance_spot") or []:
                    bars = self._klines(SPOT_KLINES, sym, "1d", 366)
                    if bars:
                        source = f"币安现货 {sym} 1d"
                        break
            if not bars and tok.get("alpha_id"):
                bars = self._alpha_klines(f"{tok['alpha_id']}USDT", "1d", 366)
                if bars:
                    source = f"Alpha {tok['alpha_id']}USDT 1d"
            if bars and len(bars) >= 2:
                gain, days = _max_rally(bars)
                tok["year_gain"] = gain
                tok["year_span_days"] = days
                span = f"{days} 日可得K线"
                if days < 300:
                    span += "（上市或历史不足一年，按可得数据计算）"
                tok["year_gain_note"] = f"{source}，{span}"
                got += 1
            if i % 4 == 0 or i == len(tokens):
                self._emit(job, {"type": "log", "text": f"年涨幅进度 {i}/{len(tokens)}，已算得 {got} 个。"})
            time.sleep(0.12)
        self._emit(job, {"type": "step", "id": "gain", "title": "计算近一年最大涨幅", "status": "ok",
                         "detail": f"{got}/{len(tokens)} 算得涨幅"})

    def _klines(self, base: str, symbol: str, interval: str, limit: int) -> list[list]:
        try:
            data = self._get_json(f"{base}?symbol={symbol}&interval={interval}&limit={limit}", timeout=15)
            if isinstance(data, list):
                return data
        except Exception:
            return []
        return []

    def _alpha_klines(self, symbol: str, interval: str, limit: int) -> list[list]:
        try:
            data = self._get_json(f"{ALPHA_KLINES}?symbol={symbol}&interval={interval}&limit={limit}", timeout=15)
            rows = data.get("data") if isinstance(data, dict) else data
            if isinstance(rows, list):
                return rows
        except Exception:
            return []
        return []

    def _filter_gain(self, job, tokens, max_gain: float) -> tuple[list, list]:
        kept, dropped = [], []
        for tok in tokens:
            if tok.get("year_gain") is None:
                dropped.append(_drop(tok, "近一年涨幅暂无数据，无法验证"))
            elif tok["year_gain"] > max_gain:
                dropped.append(_drop(tok, f"近一年最大涨幅 {tok['year_gain']:.0%} 超过 {max_gain:.0%}"))
            else:
                kept.append(tok)
        self._emit(job, {"type": "step", "id": "gain_filter", "title": "按近一年涨幅筛选", "status": "ok",
                         "detail": f"通过 {len(kept)}，淘汰 {len(dropped)}"})
        self._emit(job, {"type": "log", "text": f"年涨幅筛选：{len(kept)} 通过，{len(dropped)} 淘汰。"})
        self._emit(job, {"type": "counts", "kept": len(kept),
                         "eliminated": (job["counts"].get("eliminated") or 0) + len(dropped),
                         "total": job["counts"].get("total") or 0})
        return kept, dropped

    def _enrich_other_exchanges(self, job, tokens: list[dict]) -> None:
        self._emit(job, {"type": "step", "id": "others", "title": "查询其他交易所现货/合约", "status": "running"})
        self._emit(job, {"type": "log", "text": "使用 CoinGecko 公开 search/tickers；失败则标记暂无数据。"})
        got = 0
        for i, tok in enumerate(tokens, 1):
            tok["other_spot"] = []
            tok["other_futures"] = []
            tok["other_note"] = "暂无数据"
            try:
                q = tok.get("cex_coin") or tok.get("symbol") or tok.get("name")
                data = self._get_json(f"{CG_SEARCH}?{urlencode({'query': q})}", timeout=15)
                coin = _pick_cg_coin(data, tok)
                if not coin:
                    tok["other_note"] = "暂无数据（CoinGecko 未匹配到该代币）"
                else:
                    detail = self._get_json(CG_TICKERS.format(id=coin["id"]), timeout=15)
                    tickers = detail.get("tickers") or []
                    spot, futs = _classify_tickers(tickers, tok)
                    tok["other_spot"] = spot
                    tok["other_futures"] = futs
                    tok["other_note"] = (
                        f"现货 {len(spot)} 所，合约 {len(futs)} 所" if (spot or futs) else "暂无数据（未发现其他中心化交易所）"
                    )
                    tok["coingecko_id"] = coin["id"]
                    got += 1
            except Exception as exc:
                tok["other_note"] = f"暂无数据（{exc}）"
            self._emit(job, {"type": "log", "text": f"其他交易所 {i}/{len(tokens)}：{tok['symbol']} {tok['other_note']}"})
            time.sleep(1.15)  # 尊重 CoinGecko 公共频率
        self._emit(job, {"type": "step", "id": "others", "title": "查询其他交易所现货/合约", "status": "ok",
                         "detail": f"{got}/{len(tokens)} 查到外部行情"})


def _to_float(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    if n != n:
        return None
    return n


def _is_bsc(tok: dict[str, Any]) -> bool:
    name = (tok.get("chain") or "").upper().replace("_", " ")
    if name in BSC_NAMES or "BNB" in name or name == "BSC":
        return True
    return str(tok.get("chain_id") or "") in {"56", "CT_56"}


def _name_candidates(tok: dict[str, Any]) -> list[str]:
    out = []
    for raw in (tok.get("cex_coin"), tok.get("symbol"), tok.get("name")):
        if not raw:
            continue
        s = re.sub(r"[^A-Za-z0-9]", "", str(raw)).upper()
        if s and s not in out:
            out.append(s)
        # 1000PEPE style already fine
    return out


def _drop(tok: dict[str, Any], reason: str) -> dict[str, Any]:
    row = dict(tok)
    row["eliminate_reason"] = reason
    return row


def _max_rally(bars: list) -> tuple[float, int]:
    """从可得日线里计算期间最大上涨（先低后高）。"""
    min_low = None
    max_rally = 0.0
    days = 0
    for row in bars:
        try:
            low = float(row[3])
            high = float(row[2])
        except (TypeError, ValueError, IndexError):
            continue
        days += 1
        if min_low is None or low < min_low:
            if min_low is None:
                min_low = low
            else:
                min_low = low
        if min_low and min_low > 0:
            rally = high / min_low - 1.0
            if rally > max_rally:
                max_rally = rally
        if min_low is None:
            min_low = low
    return max_rally, days


def _pick_cg_coin(data: dict, tok: dict) -> dict | None:
    coins = (data or {}).get("coins") or []
    if not coins:
        return None
    names = {n.lower() for n in _name_candidates(tok)}
    names.add((tok.get("symbol") or "").lower())
    names.add((tok.get("name") or "").lower())
    for c in coins:
        sym = str(c.get("symbol") or "").lower()
        name = str(c.get("name") or "").lower()
        if sym in names or name in names or sym == (tok.get("cex_coin") or "").lower():
            return c
    return coins[0] if len(coins) == 1 else None


_DEX_KEYS = (
    "uniswap", "pancake", "sushi", "curve", "balancer", "raydium", "orca",
    "aerodrome", "camelot", "trader joe", "traderjoe", "velodrome", "quickswap",
    "spookyswap", "baseswap", "thruster", "kyberswap", "thena", "biswap",
    "apeswap", "mdex", "bakeryswap", "syncswap", "meteora", "pumpswap",
    "pump.fun", "sunswap", "ambient finance", "liquidswap",
)


def _is_dex_venue(ident: str, name: str) -> bool:
    blob = f"{ident} {name}".lower()
    if any(k in blob for k in _DEX_KEYS):
        return True
    if "swap" in blob and any(k in blob for k in ("v2", "v3", "v4", "pool", "amm", "dex")):
        return True
    return False


def _clean_exchange_name(name: str) -> str:
    s = re.sub(r"\s+(Spot|Futures|Future|Perp|Perpetual|Swap|Derivatives?)$", "", str(name or "").strip(), flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _classify_tickers(tickers: list, tok: dict) -> tuple[list[str], list[str]]:
    """只返回去重后的交易所名称，不含交易对、合约地址、链上池子或 CoinGecko id。"""
    spot, futs = [], []
    seen_s, seen_f = set(), set()
    bn_names = {"binance", "binance_futures", "binance_us"}
    for t in tickers:
        market = t.get("market") or {}
        ident = str(market.get("identifier") or "").lower()
        raw_name = str(market.get("name") or ident or "").strip()
        if not raw_name:
            continue
        if ident in bn_names or raw_name.lower().startswith("binance"):
            continue
        if _is_dex_venue(ident, raw_name):
            continue
        typ = str(t.get("contract_type") or t.get("category") or "").lower()
        is_fut = any(k in ident or k in typ or k in raw_name.lower() for k in ("future", "perp", "perpetual", "deriv"))
        # 纯 "swap" 容易误伤 DEX，上面已排除；CEX 永续常用 perpetual/future
        name = _clean_exchange_name(raw_name)
        if not name:
            continue
        key = name.lower()
        if is_fut:
            if key not in seen_f:
                futs.append(name)
                seen_f.add(key)
        else:
            if key not in seen_s:
                spot.append(name)
                seen_s.add(key)
    return spot[:16], futs[:16]


SCREENER = AlphaScreener()
