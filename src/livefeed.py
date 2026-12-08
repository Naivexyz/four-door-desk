"""币安官方行情：最新价与正在形成的 K 线。

与后台 REST 扫描解耦：报价不需要等一轮全市场扫描结束。
信号与通道仍用已收盘 K 线计算；图上会合并未收盘的当前棒。
本模块不使用 API Key，不下单。

现货走官方 spot WebSocket；U 本位合约在部分网络下会出现「握手成功但不推数据」，
因此合约价与正在看的 K 线同时用 REST 短轮询兜底，保证当前品种亚秒到 1 秒内更新。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import requests

SPOT_WS = "wss://stream.binance.com:9443/ws/!miniTicker@arr"
FUT_WS_CANDIDATES = (
    "wss://fstream.binance.com/stream?streams=!miniTicker@arr",
    "wss://fstream.binance.com/ws/!miniTicker@arr",
)
SPOT_KLINE_BASE = "wss://stream.binance.com:9443/ws"
FUT_KLINE_BASE = "wss://fstream.binance.com/ws"
SPOT_TICKER = "https://api.binance.com/api/v3/ticker/price"
FUT_TICKER = "https://fapi.binance.com/fapi/v1/ticker/price"
SPOT_KLINES = "https://api.binance.com/api/v3/klines"
FUT_KLINES = "https://fapi.binance.com/fapi/v1/klines"
SPOT_TICKER_URLS = (
    "https://api.binance.com/api/v3/ticker/price",
    "https://api1.binance.com/api/v3/ticker/price",
    "https://data-api.binance.vision/api/v3/ticker/price",
)
FUT_TICKER_URLS = (
    "https://fapi.binance.com/fapi/v1/ticker/price",
    "https://fapi1.binance.com/fapi/v1/ticker/price",
    "https://fapi2.binance.com/fapi/v1/ticker/price",
    "https://fapi3.binance.com/fapi/v1/ticker/price",
)
SPOT_KLINES_URLS = (
    "https://api.binance.com/api/v3/klines",
    "https://api1.binance.com/api/v3/klines",
    "https://data-api.binance.vision/api/v3/klines",
)
FUT_KLINES_URLS = (
    "https://fapi1.binance.com/fapi/v1/klines",
    "https://fapi2.binance.com/fapi/v1/klines",
    "https://fapi3.binance.com/fapi/v1/klines",
    "https://fapi.binance.com/fapi/v1/klines",
)

_SESSION_HEADERS = {"User-Agent": "channel-signal/1.3 (live fallback)", "Accept": "application/json"}


def _key(symbol: str, market: str) -> str:
    return f"{symbol.upper()}|{market}"


class LiveFeed:
    def __init__(self):
        self._lock = threading.Lock()
        self._prices: dict[str, dict[str, Any]] = {}
        self._forming: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._watch: tuple[str, str, str] | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._watch_event = threading.Event()
        self.ok_spot = False
        self.ok_fut = False
        self.last_spot_event_ms = 0
        self.last_fut_event_ms = 0
        self._fut_ticker_block_until = 0.0

    def start(self) -> None:
        if any(t.is_alive() for t in self._threads):
            return
        self._stop.clear()
        for name, target in (
            ("ws-spot", self._run_spot),
            ("ws-fut", self._run_fut),
            ("ws-kline", self._run_kline),
            ("rest-backup", self._run_rest_backup),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._watch_event.set()

    def watch_kline(self, symbol: str, market: str, interval: str) -> None:
        item = (symbol.upper(), market, interval)
        with self._lock:
            changed = self._watch != item
            self._watch = item
        if changed:
            self._watch_event.set()
            threading.Thread(target=self._prime_watch, args=item, name="prime-watch", daemon=True).start()

    def _snapshot_prices(self) -> dict[str, float]:
        out: dict[str, float] = {}
        with self._lock:
            for key, rec in self._prices.items():
                try:
                    px = float((rec or {}).get("price"))
                except (TypeError, ValueError):
                    continue
                if px > 0:
                    out[key] = px
        return out

    def refresh_public_tickers(
        self,
        markets: list[str] | tuple[str, ...] | None = None,
        needed: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, float]:
        """公开 ticker 拉一遍最新价（无 API Key，不下单），并写入内存报价。

        部分网络上 fapi.binance.com 会 418，此时改走 fapi1/2/3；仍失败则用同名现货价，
        再对缺口品种用 1 分钟 K 线收盘价补齐。
        """
        session = requests.Session()
        session.headers.update(_SESSION_HEADERS)
        wanted = list(markets) if markets else ["futures_um", "spot"]
        for market in wanted:
            try:
                self._pull_tickers(session, market)
            except Exception:
                continue
        out = self._snapshot_prices()
        missing = [k for k in (needed or []) if k not in out]
        for key in missing:
            if "|" not in key:
                continue
            symbol, market = key.split("|", 1)
            try:
                # 合约缺价不要再单笔打 fapi ticker（容易 429）；走种子/一根 1m K 线
                self._pull_last_close(session, symbol, market)
            except Exception:
                continue
            time.sleep(0.15)
        return self._snapshot_prices()

    def quotes(self) -> dict[str, Any]:
        with self._lock:
            prices = {k: dict(v) for k, v in self._prices.items()}
            spot_ms = self.last_spot_event_ms
            fut_ms = self.last_fut_event_ms
        now = int(time.time() * 1000)
        return {
            "prices": prices,
            "spot_age_ms": (now - spot_ms) if spot_ms else None,
            "futures_age_ms": (now - fut_ms) if fut_ms else None,
            "spot_connected": self.ok_spot,
            "futures_connected": self.ok_fut,
            "server_time_ms": now,
        }

    def forming_candle(self, symbol: str, market: str, interval: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._forming.get((symbol.upper(), market, interval))
            return dict(row) if row else None

    def _set_price(self, symbol: str, market: str, price: float, event_ms: int, high: float | None = None, low: float | None = None) -> None:
        key = _key(symbol, market)
        rec = {"symbol": symbol.upper(), "market": market, "price": float(price), "event_ms": int(event_ms)}
        if high is not None:
            rec["high"] = float(high)
        if low is not None:
            rec["low"] = float(low)
        with self._lock:
            self._prices[key] = rec
            if market == "spot":
                self.last_spot_event_ms = int(event_ms)
                self.ok_spot = True
            else:
                self.last_fut_event_ms = int(event_ms)
                self.ok_fut = True

    def _set_forming(self, symbol: str, market: str, interval: str, candle: dict[str, Any]) -> None:
        candle = dict(candle)
        candle["symbol"] = symbol.upper()
        candle["market"] = market
        candle["interval"] = interval
        with self._lock:
            self._forming[(symbol.upper(), market, interval)] = candle

    def _run_spot(self) -> None:
        self._ws_loop(SPOT_WS, "spot", self._on_mini)

    def _run_fut(self) -> None:
        idx = 0
        while not self._stop.is_set():
            url = FUT_WS_CANDIDATES[idx % len(FUT_WS_CANDIDATES)]
            self._ws_loop(url, "futures_um", self._on_mini, once=True)
            idx += 1
            if not self._stop.wait(3):
                continue
            break

    def _on_mini(self, market: str, payload: Any) -> None:
        # 现货 !miniTicker@arr 通常直接给数组；合约/组合流可能包一层 data。
        if isinstance(payload, dict):
            data = payload.get("data")
            if isinstance(data, list):
                payload = data
            elif isinstance(data, dict) and "s" in data and "c" in data:
                payload = [data]
            elif "s" in payload and "c" in payload:
                payload = [payload]
        if not isinstance(payload, list):
            return
        for item in payload:
            try:
                symbol = item.get("s")
                price = float(item.get("c"))
                event_ms = int(item.get("E") or time.time() * 1000)
                high = float(item["h"]) if "h" in item else None
                low = float(item["l"]) if "l" in item else None
            except (TypeError, ValueError, AttributeError):
                continue
            if symbol:
                self._set_price(symbol, market, price, event_ms, high, low)

    def _ws_loop(self, url: str, market: str, handler: Callable[[str, Any], None], once: bool = False) -> None:
        try:
            import websocket
        except ImportError:
            return
        while not self._stop.is_set():
            try:
                def on_message(_ws, message: str):
                    try:
                        handler(market, json.loads(message))
                    except Exception:
                        pass

                def on_open(_ws):
                    if market == "spot":
                        self.ok_spot = True
                    else:
                        self.ok_fut = True

                def on_close(_ws, *_args):
                    if market == "spot":
                        self.ok_spot = False
                    else:
                        # 合约 WS 常能握手却不推数据；REST 兜底会维持 ok_fut
                        pass

                ws = websocket.WebSocketApp(
                    url,
                    on_message=on_message,
                    on_open=on_open,
                    on_close=on_close,
                    header=["User-Agent: Mozilla/5.0", "Origin: https://www.binance.com"],
                )
                ws.run_forever(ping_interval=20, ping_timeout=10)
            except Exception:
                if market == "spot":
                    self.ok_spot = False
            if once or self._stop.wait(3):
                break

    def _run_kline(self) -> None:
        try:
            import websocket
        except ImportError:
            websocket = None
        current: tuple[str, str, str] | None = None
        ws_holder: list[Any] = [None]
        worker: list[threading.Thread | None] = [None]

        def loop_one(symbol: str, market: str, interval: str):
            if websocket is None:
                return
            base = SPOT_KLINE_BASE if market == "spot" else FUT_KLINE_BASE
            url = f"{base}/{symbol.lower()}@kline_{interval}"

            def on_message(_ws, message: str):
                try:
                    data = json.loads(message)
                    if isinstance(data.get("data"), dict):
                        data = data["data"]
                    k = data.get("k") or {}
                    candle = {
                        "time": int(k["t"] // 1000),
                        "open": float(k["o"]),
                        "high": float(k["h"]),
                        "low": float(k["l"]),
                        "close": float(k["c"]),
                        "volume": float(k.get("v") or 0),
                        "closed": bool(k.get("x")),
                        "event_ms": int(data.get("E") or k.get("T") or time.time() * 1000),
                    }
                    self._set_forming(symbol, market, interval, candle)
                    self._set_price(symbol, market, float(k["c"]), candle["event_ms"], float(k["h"]), float(k["l"]))
                except Exception:
                    pass

            ws = websocket.WebSocketApp(
                url,
                on_message=on_message,
                header=["User-Agent: Mozilla/5.0", "Origin: https://www.binance.com"],
            )
            ws_holder[0] = ws
            ws.run_forever(ping_interval=20, ping_timeout=10)

        while not self._stop.is_set():
            with self._lock:
                watch = self._watch
            if watch is None:
                self._watch_event.wait(0.3)
                self._watch_event.clear()
                continue
            died = worker[0] is not None and not worker[0].is_alive()
            if watch != current or died:
                old = ws_holder[0]
                if old is not None:
                    try:
                        old.close()
                    except Exception:
                        pass
                    ws_holder[0] = None
                current = watch
                t = threading.Thread(target=loop_one, args=watch, name="ws-kline-one", daemon=True)
                worker[0] = t
                t.start()
            self._watch_event.wait(0.5)
            self._watch_event.clear()

    def _prime_watch(self, symbol: str, market: str, interval: str) -> None:
        try:
            session = requests.Session()
            session.headers.update(_SESSION_HEADERS)
            self._pull_forming(session, symbol, market, interval)
            self._pull_tickers(session, market, symbol=symbol)
        except Exception:
            pass

    def _run_rest_backup(self) -> None:
        session = requests.Session()
        session.headers.update(_SESSION_HEADERS)
        while not self._stop.is_set():
            try:
                self._rest_tick(session)
            except Exception:
                pass
            self._stop.wait(0.6)

    def _rest_tick(self, session: requests.Session) -> None:
        now = int(time.time() * 1000)
        with self._lock:
            fut_ms = self.last_fut_event_ms
            spot_ms = self.last_spot_event_ms
            watch = self._watch
            forming = self._forming.get(watch) if watch else None
        if not fut_ms or now - fut_ms > 1500:
            self._pull_tickers(session, "futures_um")
        if not spot_ms or now - spot_ms > 2500:
            self._pull_tickers(session, "spot")
        if watch:
            ev = int((forming or {}).get("event_ms") or 0)
            if not forming or now - ev > 800:
                self._pull_forming(session, *watch)

    def _http_json(self, session: requests.Session, urls: tuple[str, ...] | list[str], params=None, timeout: int = 5, block_on_ban: bool = False):
        """顺序尝试 URL。遇到 418/403/429 立即停止，避免把备用 IP 也打满。"""
        for url in urls:
            try:
                r = session.get(url, params=params, timeout=timeout)
                if r.status_code in (418, 403, 429):
                    if block_on_ban:
                        self._fut_ticker_block_until = max(self._fut_ticker_block_until, time.monotonic() + 60)
                    return None
                if r.status_code >= 400:
                    continue
                data = r.json()
                if isinstance(data, dict) and data.get("code") not in (None, 0, "0"):
                    continue
                return data
            except Exception:
                continue
        return None

    def _apply_ticker_rows(self, rows, market: str, event_ms: int) -> None:
        for item in rows:
            try:
                self._set_price(item["symbol"], market, float(item["price"]), event_ms)
            except (TypeError, ValueError, KeyError):
                continue

    def _pull_tickers(self, session: requests.Session, market: str, symbol: str | None = None) -> None:
        params = {"symbol": symbol.upper()} if symbol else None
        now = int(time.time() * 1000)
        if market == "spot":
            data = self._http_json(session, SPOT_TICKER_URLS, params)
            if data is None:
                return
            rows = data if isinstance(data, list) else [data]
            self._apply_ticker_rows(rows, "spot", now)
            return
        data = None
        if time.monotonic() >= self._fut_ticker_block_until:
            # 主站 418 时不要连打 fapi1/2/3 全市场 ticker，否则 0.6s 兜底会把镜像打到 429
            data = self._http_json(session, FUT_TICKER_URLS[:1], params, block_on_ban=True)
        if data is not None:
            rows = data if isinstance(data, list) else [data]
            self._apply_ticker_rows(rows, "futures_um", now)
            return
        # fapi 不可用：用同名现货最新价作为合约标记价兜底（公开接口，无 Key）
        data = self._http_json(session, SPOT_TICKER_URLS, params)
        if data is None:
            return
        rows = data if isinstance(data, list) else [data]
        self._apply_ticker_rows(rows, "futures_um", now)

    def _seed_last_close(self, symbol: str, market: str) -> float | None:
        try:
            from pathlib import Path
            import json as _json
            root = Path(__file__).resolve().parents[1] / "var" / "kline_seed"
        except Exception:
            return None
        best = None
        best_t = -1
        for interval in ("1m", "15m", "1h", "4h", "1d"):
            path = root / f"{symbol.upper()}_{market}_{interval}.json"
            if not path.is_file():
                continue
            try:
                raw = _json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, list) or not raw:
                continue
            row = raw[-1]
            try:
                close = float(row[4])
                ts = int(row[6] if len(row) > 6 else row[0])
            except (TypeError, ValueError, IndexError):
                continue
            if close > 0 and ts >= best_t:
                best, best_t = close, ts
        return best

    def _pull_last_close(self, session: requests.Session, symbol: str, market: str) -> None:
        seed = self._seed_last_close(symbol, market)
        if seed:
            # 先记下种子价，若随后公开 K 线成功会被覆盖
            self._set_price(symbol, market, seed, int(time.time() * 1000))
        # 主站 ticker 418 的冷却只跳过 fapi.binance.com 全市场 ticker，不阻止 fapi1 的 1m K 线
        urls = SPOT_KLINES_URLS[:1] if market == "spot" else FUT_KLINES_URLS[:1]
        data = self._http_json(
            session,
            urls,
            {"symbol": symbol.upper(), "interval": "1m", "limit": 1},
            timeout=5,
        )
        if not isinstance(data, list) or not data:
            return
        try:
            close = float(data[-1][4])
        except (TypeError, ValueError, IndexError):
            return
        if close > 0:
            self._set_price(symbol, market, close, int(time.time() * 1000))

    def _pull_forming(self, session: requests.Session, symbol: str, market: str, interval: str) -> None:
        url = SPOT_KLINES if market == "spot" else FUT_KLINES
        rows = session.get(
            url,
            params={"symbol": symbol.upper(), "interval": interval, "limit": 2},
            timeout=5,
        ).json()
        if not isinstance(rows, list) or not rows:
            return
        row = rows[-1]
        now = int(time.time() * 1000)
        close_time = int(row[6])
        candle = {
            "time": int(int(row[0]) // 1000),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
            "volume": float(row[5]),
            "closed": now >= close_time,
            "event_ms": now,
        }
        self._set_forming(symbol, market, interval, candle)
        self._set_price(symbol, market, float(row[4]), now, float(row[2]), float(row[3]))

    def _rest_fallback(self, market: str) -> None:
        # 兼容旧调用：退化到 ticker 短轮询
        session = requests.Session()
        session.headers.update(_SESSION_HEADERS)
        while not self._stop.is_set():
            try:
                self._pull_tickers(session, market)
            except Exception:
                pass
            self._stop.wait(2.0)


LIVE = LiveFeed()
