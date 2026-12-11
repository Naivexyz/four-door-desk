"""本地面板服务。默认只提醒不下单；可在面板配置本机 API 后开启自动交易。"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path
from typing import Any

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, Body
import asyncio
import json as json_lib
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .activity import log_event, recent_events
from .autotrade import process_signals as autotrade_process
from .briefing import briefing_payload, write_briefing
from .broker import BinanceBroker, BrokerError, explain_error
from .ledger import PaperLedger
from .main import DEFAULT_CONFIG, log_write, render_report, setup_logger
from .notify import send_windows_toast
from .rules import is_primary
from .scan import ScanBundle, scan_all
from .secrets_store import (
    autotrade_armed,
    clamp_leverage,
    clear_ai_provider,
    has_keys,
    load_prefs,
    load_secrets,
    looks_masked,
    public_ai_status,
    public_status,
    save_ai_config,
    save_leverage_config,
    save_prefs,
    save_secrets,
    set_active_ai_provider,
)
from .universe import load_universe, universe_payload
from .livefeed import LIVE
from .ticker24h import futures_ticker_24h
from .oi_watch import snapshot as oi_snapshot, start as oi_start, stop as oi_stop, refresh as oi_refresh
from .alpha_screener import SCREENER, DEFAULT_PROMPT
from .ai_gateway import build_chart_context, complete, load_history, test_connection as ai_test_connection
from .positions import apply_live_marks, position_snapshot, refresh_now
from .strategies import annotate_chart, catalog as strategy_catalog


ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"


def load_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _price_str(price: float) -> str:
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:.4f}"
    return f"{price:.6f}"


def pick_port(host: str, preferred: int, extra: int = 5) -> int:
    candidates = [preferred] + list(range(preferred + 1, preferred + 1 + extra))
    for port in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
            sock.close()
            return port
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
    raise RuntimeError(f"Port {preferred}-{preferred + extra} already in use.")


def port_in_use(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        return sock.connect_ex((host, port)) == 0
    finally:
        try:
            sock.close()
        except OSError:
            pass


def stop_other_panel_processes() -> int:
    """结束其他 src.server 进程，避免双实例同时扫行情。不结束当前进程。"""
    killed = 0
    my_pid = os.getpid()
    if os.name != "nt":
        return 0
    try:
        import subprocess

        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and $_.CommandLine -match 'src\\.server' } | "
            "Select-Object ProcessId,CommandLine | ConvertTo-Csv -NoTypeInformation",
        ]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        lines = (out.stdout or "").splitlines()
        pids = []
        for line in lines[1:]:
            parts = line.replace('"', "").split(",", 1)
            if not parts:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid != my_pid:
                pids.append(pid)
        for pid in pids:
            try:
                os.kill(pid, 9)
                killed += 1
            except OSError:
                pass
    except Exception:
        return killed
    return killed



# 2026-12-08 21:46 店小二：剔除 1 分钟级别——只在面板展示上去掉 1m（分周期信号 / 趋势通道内交易信号 /
# 信号雷达 / 左侧标的信号 / 当日简报）。扫描仍保留 1m。账本成交记录不改写。
# 2026-12-09：paper_sim.plan 也不再使用 1m 信号做平仓或硬止损判断。
DISPLAY_HIDDEN_INTERVALS = frozenset({"1m"})


def _hide_1m_signals_for_display(signals: list) -> list:
    out = []
    for s in signals or []:
        iv = s.get("interval") if isinstance(s, dict) else getattr(s, "interval", None)
        if str(iv or "") in DISPLAY_HIDDEN_INTERVALS:
            continue
        out.append(s)
    return out


def _hide_1m_briefing_for_display(text: str) -> str:
    if not text:
        return text
    lines = str(text).split("\n")
    out: list[str] = []
    skip_reason = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("- ") and "1分钟" in line:
            skip_reason = True
            continue
        if skip_reason and stripped.startswith("理由："):
            continue
        skip_reason = False
        out.append(line)
    return "\n".join(out)


class DeskState:
    def __init__(self, cfg: dict, cfg_path: Path | None = None):
        self.cfg = cfg
        self.cfg_path = Path(cfg_path) if cfg_path is not None else None
        self.tz_name = cfg.get("timezone", "Asia/Shanghai")
        self.refresh = int(cfg.get("refresh_seconds", 60))
        self.log_path = setup_logger(self.tz_name)
        self.ledger = PaperLedger.load(cfg)
        self.lock = threading.Lock()
        self.bundle: ScanBundle | None = None
        self.scanning = False
        self.last_error: str | None = None
        self.last_alert_keys: set[str] = set()
        self._stop = threading.Event()

    def scan_once(self) -> None:
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        try:
            bundle = scan_all(self.cfg)
            with self.lock:
                self.ledger = PaperLedger.load(self.cfg)
                self.ledger.apply_signals(bundle.signals, bundle.prices, charts=getattr(bundle, "charts", None))
                write_briefing(self.cfg, bundle, self.ledger)
                self.bundle = bundle
                self.last_error = None
                report = render_report(bundle.signals, bundle.fetched_ok, bundle.errors, self.tz_name)
            log_write(self.log_path, report)
            print(report, flush=True)
            if autotrade_armed(self.cfg):
                autotrade_process(self.cfg, bundle.signals)
            self._maybe_notify(bundle)
        except Exception as exc:
            msg = f"本轮扫描异常：{exc}"
            print(msg, flush=True)
            traceback.print_exc()
            log_write(self.log_path, msg)
            log_event(self.cfg, "扫描异常", msg)
            with self.lock:
                self.last_error = msg
        finally:
            with self.lock:
                self.scanning = False

    def _maybe_notify(self, bundle: ScanBundle) -> None:
        notify_cfg = self.cfg.get("notify", {})
        if not notify_cfg.get("enabled", True):
            return
        new_keys: set[str] = set()
        for sig in bundle.signals:
            if not is_primary(sig):
                continue
            key = f"{sig.action}|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
            new_keys.add(key)
            if key in self.last_alert_keys:
                continue
            title = f"{sig.action} {sig.symbol} {sig.market_cn} {sig.interval_cn}"
            body = f"价格 {_price_str(sig.price)}  {sig.bar_time}  " + "；".join(sig.reasons)
            send_windows_toast(title, body)
        self.last_alert_keys = new_keys or self.last_alert_keys

    def loop(self) -> None:
        self.scan_once()
        while not self._stop.wait(max(5, self.refresh)):
            self.scan_once()

    def stop(self) -> None:
        self._stop.set()

    def reset_ledger(self) -> None:
        with self.lock:
            self.ledger.reset()
            if self.bundle is not None:
                write_briefing(self.cfg, self.bundle, self.ledger)

    def snapshot(self) -> dict[str, Any]:
        # 状态轮询前先用内存行情刷纸面标记价，避免权益/未实现盈亏卡在上一轮扫描。
        try:
            apply_live_marks(self.ledger)
        except Exception:
            pass
        with self.lock:
            cfg_panel = self.cfg.get("panel") or {}
            instruments = load_universe(self.cfg)
            st = public_status(self.cfg)
            base: dict[str, Any] = {
                "title": cfg_panel.get("title", "Grok Bot Trading Desk"),
                "mode": st["mode_label"],
                "autotrade": st,
                "timezone": self.tz_name,
                "refresh_seconds": self.refresh,
                "scanning": self.scanning,
                "last_error": self.last_error,
                "universe": universe_payload(instruments),
                "symbols": [i.symbol for i in instruments],
                "markets": list(self.cfg.get("markets", [])),
                "intervals": list(self.cfg.get("intervals", [])),
                "scalp_intervals": list((self.cfg.get("scan") or {}).get("scalp_intervals") or []),
                "activity": recent_events(self.cfg, 40),
                "live": {
                    "spot_connected": LIVE.ok_spot,
                    "futures_connected": LIVE.ok_fut,
                },
            }
            if self.bundle is None:
                base.update(
                    {
                        "ready": False,
                        "scanned_at": None,
                        "primary": {"action": "观望", "count": 0, "items": [], "headline": "正在拉取币安公开行情…"},
                        "signals": [],
                        "prices": {},
                        "fetched_ok": [],
                        "errors": [],
                        "ok_count": 0,
                        "expected": 0,
                        "paper": self.ledger.snapshot(),
                        "briefing": "",
                        "briefing_path": "",
                    }
                )
                base["positions"] = position_snapshot(self.cfg, self.ledger)
                try:
                    base["oi"] = oi_snapshot(self.cfg)
                except Exception:
                    base["oi"] = {"ok": False, "items": {}, "alerts": [], "note": "暂无数据"}
                return base
            payload = briefing_payload(self.cfg, self.bundle, self.ledger)
            base.update(
                {
                    "ready": True,
                    "scanned_at": self.bundle.scanned_at,
                    "primary": payload["primary"],
                    "signals": _hide_1m_signals_for_display(payload["signals"]),
                    "prices": self.bundle.prices,
                    "fetched_ok": payload["fetched_ok"],
                    "errors": payload["errors"],
                    "ok_count": payload["ok_count"],
                    "expected": payload["expected"],
                    "paper": payload["paper"],
                    "briefing": _hide_1m_briefing_for_display(payload["markdown"]),
                    "briefing_path": payload["path"],
                }
            )
            base["positions"] = position_snapshot(self.cfg, self.ledger)
            try:
                base["oi"] = oi_snapshot(self.cfg)
            except Exception:
                base["oi"] = {"ok": False, "items": {}, "alerts": [], "note": "暂无数据"}
            return base

    def chart(self, symbol: str, market: str, interval: str) -> dict[str, Any]:
        symbol_u = (symbol or "").upper()
        with self.lock:
            key = f"{symbol_u}|{market}|{interval}"
            if self.bundle is not None:
                data = self.bundle.charts.get(key)
                if data is not None:
                    return data
                instruments = list(getattr(self.bundle, "instruments", None) or [])
            else:
                instruments = []
            cfg = self.cfg
        # On-demand even before first full scan finishes (or when IP ban skipped this symbol).
        try:
            from .scan import _one_job, chart_key
            from .universe import load_universe
            cat = "crypto"
            cat_cn = ""
            for inst in instruments or load_universe(cfg):
                if getattr(inst, "symbol", "").upper() == symbol_u:
                    cat = getattr(inst, "category", "crypto") or "crypto"
                    cat_cn = getattr(inst, "category_cn", "") or ""
                    break
            result = _one_job(cfg, symbol_u, market, interval, cat, cat_cn, interactive=True)
            chart = result.get("chart")
            if not chart or not chart.get("candles"):
                raise HTTPException(status_code=404, detail=f"没有 {symbol_u} {market} {interval} 的图数据。")
            with self.lock:
                if self.bundle is not None:
                    self.bundle.charts[chart_key(symbol_u, market, interval)] = chart
                    pk = f"{symbol_u}|{market}"
                    if result.get("price") is not None:
                        self.bundle.prices[pk] = float(result["price"])
            return chart
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=404,
                detail=f"没有 {symbol_u} {market} {interval} 的图数据（按需拉取失败：{exc}）。",
            ) from exc


def create_app(state: DeskState) -> FastAPI:
    app = FastAPI(title="Grok Bot Trading Desk", docs_url=None, redoc_url=None)
    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    def index():
        index_path = WEB_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=500, detail="缺少 web/index.html")
        return FileResponse(index_path, headers={"Cache-Control": "no-store, no-cache, must-revalidate"})

    @app.get("/api/state")
    def api_state():
        return state.snapshot()

    def _merge_forming(data: dict, symbol: str, market: str, interval: str) -> dict:
        LIVE.watch_kline(symbol, market, interval)
        forming = LIVE.forming_candle(symbol, market, interval)
        data = dict(data)
        if not forming:
            data["live"] = False
            return data
        candle = {
            "time": int(forming["time"]),
            "open": float(forming["open"]),
            "high": float(forming["high"]),
            "low": float(forming["low"]),
            "close": float(forming["close"]),
        }
        bars = list(data.get("candles") or [])
        if bars and int(bars[-1]["time"]) == candle["time"]:
            bars[-1] = candle
        elif not bars or int(bars[-1]["time"]) < candle["time"]:
            bars.append(candle)
        data["candles"] = bars
        data["live"] = True
        data["live_price"] = candle["close"]
        data["forming"] = forming
        # 把现价点到 EMA 线末端，避免看起来停在收盘
        if data.get("ema") and bars:
            ema = list(data["ema"])
            if int(ema[-1]["time"]) == candle["time"]:
                # 不改已收盘 EMA 算法，仅把展示末端接到最新时间；值仍用上一根 EMA
                pass
            elif int(ema[-1]["time"]) < candle["time"]:
                ema.append({"time": candle["time"], "value": float(ema[-1]["value"])})
                data["ema"] = ema
        return data

    @app.get("/api/chart")
    def api_chart(
        symbol: str = Query(..., min_length=3),
        market: str = Query(..., min_length=3),
        interval: str = Query(..., min_length=2),
        strategy: str = Query("channel_local"),
        style: str | None = Query(None),
    ):
        data = state.chart(symbol.upper(), market, interval)
        data = _merge_forming(data, symbol.upper(), market, interval)
        data = annotate_chart(data, strategy, cfg=state.cfg)
        # 四道门机会摘要：供前端通道轨标「四道门·做多/做空」（只读）
        try:
            from .opportunity import attach_chart_opportunity
            data = attach_chart_opportunity(data, style=style)
        except Exception as exc:  # noqa: BLE001
            data["opportunity"] = {"ok": False, "error": str(exc), "status": "等", "direction": None}
        return data

    @app.get("/api/quotes")
    def api_quotes():
        return LIVE.quotes()

    @app.get("/api/ticker24h")
    def api_ticker24h(market: str = Query("futures_um")):
        # t1898 左侧列表按合约 24h 成交额排序；只提供 USDT-M 公开行情，不拉现货。
        if market not in ("futures_um", "all"):
            market = "futures_um"
        return futures_ticker_24h()

    @app.get("/api/oi")
    def api_oi(refresh: bool = Query(False)):
        """OI 异动盯盘（公开接口，只读；不改仓位/不开单）。"""
        if refresh:
            try:
                return oi_refresh(state.cfg, force=True)
            except Exception as exc:
                out = oi_snapshot(state.cfg)
                out["error"] = str(exc)
                return out
        return oi_snapshot(state.cfg)

    @app.get("/api/strategies")
    def api_strategies():
        all_items = strategy_catalog()
        active = [s for s in all_items if s.get("enabled", True)]
        return {
            "items": active,
            "items_all": all_items,
            "active_ids": [s["id"] for s in active],
            "disclaimer": "公开技术规则回放，建议止盈/止损只作对照，默认只提醒不下单，不是收益承诺。暂时只开放：通道/箱体、MACD、均线交叉、日线EMA120。",
        }

    @app.get("/api/positions")
    def api_positions(refresh: bool = Query(False)):
        # 先瞬时写入 LIVE 内存价，立刻返回；REST/币安账户刷新放到后台，避免抽屉卡死。
        try:
            apply_live_marks(state.ledger)
        except Exception:
            pass
        if refresh:
            def _bg_refresh() -> None:
                try:
                    refresh_now(state.cfg, state.ledger)
                except Exception:
                    pass
            threading.Thread(target=_bg_refresh, name="pos-refresh", daemon=True).start()
        return position_snapshot(state.cfg, state.ledger)

    @app.get("/api/forming")
    def api_forming(
        symbol: str = Query(..., min_length=3),
        market: str = Query(..., min_length=3),
        interval: str = Query(..., min_length=2),
    ):
        LIVE.watch_kline(symbol.upper(), market, interval)
        return {"forming": LIVE.forming_candle(symbol.upper(), market, interval), "quotes": LIVE.quotes()}

    @app.post("/api/ledger/reset")
    def api_reset():
        state.reset_ledger()
        return state.snapshot()

    @app.post("/api/refresh")
    def api_refresh():
        threading.Thread(target=state.scan_once, daemon=True).start()
        return {"ok": True, "scanning": True}

    @app.get("/api/settings")
    def api_settings():
        return public_status(state.cfg)

    @app.post("/api/settings")
    def api_settings_save(body: dict[str, Any]):
        # 密钥只写入本机文件，不回显、不记日志正文
        key = body.get("api_key")
        secret = body.get("api_secret")
        if key is not None and not looks_masked(str(key)):
            save_secrets(state.cfg, str(key), None)
        if secret is not None and not looks_masked(str(secret)):
            save_secrets(state.cfg, None, str(secret))
        updates = {}
        for name in ("autotrade_enabled", "use_testnet", "trade_fraction", "max_notional_usdt", "min_notional_usdt", "order_type"):
            if name in body and body[name] is not None:
                updates[name] = body[name]
        if updates:
            save_prefs(state.cfg, updates)
        # 2026-12-09：面板改杠杆——写回 config.yaml（手术式替换，写前备份），
        # 同步内存 cfg，下一轮扫描重载账本即生效（在手仓位保持进场杠杆不动）。
        lev_updates: dict[str, int] = {}
        if body.get("paper_leverage") is not None:
            lev_updates["paper"] = clamp_leverage(body.get("paper_leverage"))
        if body.get("autotrade_leverage") is not None:
            lev_updates["autotrade"] = clamp_leverage(body.get("autotrade_leverage"))
        if lev_updates and state.cfg_path is not None:
            save_leverage_config(
                state.cfg_path,
                paper_lev=lev_updates.get("paper"),
                live_lev=lev_updates.get("autotrade"),
            )
            for section, value in lev_updates.items():
                (state.cfg.setdefault(section, {}))["leverage"] = value
            with state.lock:
                try:
                    if "paper" in lev_updates:
                        state.ledger.leverage = float(lev_updates["paper"])
                except Exception:
                    pass
            lev_saved = True
        else:
            lev_saved = False
        st = public_status(state.cfg)
        bits = ["已保存本机配置"]
        if lev_saved:
            lev_bits = []
            if "paper" in lev_updates:
                lev_bits.append(f"纸面杠杆 {lev_updates['paper']}x")
            if "autotrade" in lev_updates:
                lev_bits.append(f"实盘杠杆 {lev_updates['autotrade']}x")
            bits.append("；".join(lev_bits) + "（新开仓生效，在手仓不变）")
        if st["autotrade_armed"]:
            bits.append("自动交易已开启，将按规则向币安真实下单")
        else:
            bits.append("自动交易关闭，仅提醒与纸面记账")
        log_event(state.cfg, "配置", "；".join(bits))
        return st

    @app.post("/api/settings/test-connection")
    def api_test_connection(body: dict[str, Any] | None = None):
        body = body or {}
        secrets = load_secrets(state.cfg)
        prefs = load_prefs(state.cfg)
        key = body.get("api_key")
        secret = body.get("api_secret")
        if key and not looks_masked(str(key)):
            secrets["api_key"] = str(key).strip()
        if secret and not looks_masked(str(secret)):
            secrets["api_secret"] = str(secret).strip()
        use_testnet = prefs["use_testnet"]
        if "use_testnet" in body and body["use_testnet"] is not None:
            use_testnet = bool(body["use_testnet"])
        if not has_keys(secrets):
            msg = "尚未填写有效的 API Key 和 Secret，无法测试连接（此次未下单）。"
            log_event(state.cfg, "测试连接", msg)
            return {"ok": False, "message": msg}
        broker = BinanceBroker(secrets["api_key"], secrets["api_secret"], use_testnet=use_testnet)
        try:
            result = broker.test_connection()
        except BrokerError as exc:
            result = {"ok": False, "message": explain_error(exc), "testnet": use_testnet}
        finally:
            broker.close()
        log_event(state.cfg, "测试连接", result.get("message") or ("成功" if result.get("ok") else "失败"))
        return result

    @app.get("/api/activity")
    def api_activity():
        return {"events": recent_events(state.cfg, 80)}

    def _ai_override(body: dict) -> dict:
        out = {}
        if body.get("api_key") and not looks_masked(str(body.get("api_key"))):
            out["api_key"] = str(body.get("api_key")).strip()
        if body.get("model"):
            out["model"] = str(body.get("model")).strip()
        if body.get("base_url"):
            out["base_url"] = str(body.get("base_url")).strip()
        return out

    def _chart_ctx(body: dict) -> str | None:
        if not body.get("include_chart_context"):
            return None
        payload = body.get("chart") if isinstance(body.get("chart"), dict) else {}
        if not payload:
            symbol = str(body.get("symbol") or "").upper()
            market = str(body.get("market") or "spot")
            interval = str(body.get("interval") or "1h")
            if symbol:
                try:
                    data = state.chart(symbol, market, interval)
                    live = LIVE.quotes().get(symbol) or LIVE.quotes().get(f"{symbol}|{market}") or {}
                    payload = {
                        "symbol": symbol,
                        "market": market,
                        "interval": interval,
                        "price": live.get("price") or (data.get("candles") or [{}])[-1].get("close"),
                        "candles": (data.get("candles") or [])[-20:],
                    }
                except Exception:
                    payload = {"symbol": symbol, "market": market, "interval": interval}
        labels = {"spot": "现货", "futures": "合约", "15m": "15分钟", "1h": "1小时", "4h": "4小时", "1d": "日线"}
        if payload.get("market") in labels and not payload.get("market_cn"):
            payload["market_cn"] = labels[payload["market"]]
        if payload.get("interval") in labels and not payload.get("interval_cn"):
            payload["interval_cn"] = labels[payload["interval"]]
        return build_chart_context(payload)

    @app.get("/api/ai/status")
    def api_ai_status():
        return public_ai_status(state.cfg)

    @app.post("/api/ai/settings")
    def api_ai_settings_save(body: dict[str, Any] | None = Body(default=None)):
        body = body or {}
        pid = str(body.get("provider") or body.get("provider_id") or "").strip().lower()
        if not pid:
            raise HTTPException(status_code=400, detail="请选择提供商")
        key = body.get("api_key")
        model = body.get("model")
        base_url = body.get("base_url")
        if key is not None and looks_masked(str(key)):
            key = None
        st = save_ai_config(
            state.cfg,
            pid,
            api_key=None if key is None else str(key),
            model=None if model is None else str(model),
            base_url=None if base_url is None else str(base_url),
            set_active=True,
        )
        log_event(state.cfg, "AI 接入", f"已保存 {pid} 的本机配置（密钥不回显）")
        return st

    @app.post("/api/ai/select")
    def api_ai_select(body: dict[str, Any] | None = Body(default=None)):
        body = body or {}
        pid = str(body.get("provider") or body.get("provider_id") or "").strip().lower()
        if not pid:
            raise HTTPException(status_code=400, detail="请选择提供商")
        return set_active_ai_provider(state.cfg, pid)

    @app.post("/api/ai/clear")
    def api_ai_clear(body: dict[str, Any] | None = Body(default=None)):
        body = body or {}
        pid = str(body.get("provider") or body.get("provider_id") or "").strip().lower() or None
        st = clear_ai_provider(state.cfg, pid)
        log_event(state.cfg, "AI 接入", f"已清除 {pid or '全部'} 的本机密钥")
        return st

    @app.post("/api/ai/test")
    def api_ai_test(body: dict[str, Any] | None = Body(default=None)):
        body = body or {}
        pid = str(body.get("provider") or body.get("provider_id") or "").strip().lower()
        if not pid:
            return {"ok": False, "message": "请选择提供商"}
        result = ai_test_connection(state.cfg, pid, _ai_override(body) or None)
        log_event(state.cfg, "AI 接入", f"测试连接 {pid}：" + ("成功" if result.get("ok") else "失败"))
        return result

    @app.post("/api/ai/query")
    def api_ai_query(body: dict[str, Any] | None = Body(default=None)):
        body = body or {}
        pid = str(body.get("provider") or body.get("provider_id") or "").strip().lower()
        prompt = str(body.get("prompt") or "")
        if not pid:
            return {"ok": False, "message": "请选择提供商", "text": ""}
        # 查询只用本机已保存的密钥，不接受请求里的密钥以免误存
        result = complete(state.cfg, pid, prompt, _chart_ctx(body))
        short = (prompt or "").replace("\n", " ")[:40]
        if result.get("ok"):
            log_event(state.cfg, "AI 接入", f"查询 {pid} 完成")
        else:
            log_event(state.cfg, "AI 接入", f"查询 {pid} 未完成（提示词片段不记密钥）")
        del short
        return result

    @app.get("/api/ai/history")
    def api_ai_history():
        return {"items": load_history(state.cfg)}


    @app.websocket("/ws")
    async def quotes_ws(ws: WebSocket):
        await ws.accept()
        watch = {"symbol": "BTCUSDT", "market": "spot", "interval": "1h"}
        LIVE.watch_kline(watch["symbol"], watch["market"], watch["interval"])
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(ws.receive_text(), timeout=0.35)
                    try:
                        msg = json_lib.loads(raw)
                    except ValueError:
                        msg = {}
                    if msg.get("op") == "watch":
                        watch["symbol"] = str(msg.get("symbol") or watch["symbol"]).upper()
                        watch["market"] = str(msg.get("market") or watch["market"])
                        watch["interval"] = str(msg.get("interval") or watch["interval"])
                        LIVE.watch_kline(watch["symbol"], watch["market"], watch["interval"])
                except asyncio.TimeoutError:
                    pass
                payload = {
                    "type": "tick",
                    "quotes": LIVE.quotes(),
                    "forming": LIVE.forming_candle(watch["symbol"], watch["market"], watch["interval"]),
                    "watch": watch,
                }
                await ws.send_json(payload)
        except WebSocketDisconnect:
            return
        except Exception:
            return


    @app.get("/api/opportunities")
    def api_opportunities(
        style: str = Query("swing"),
        market: str = Query("futures_um"),
        category: str = Query("all"),
    ):
        """四道门机会层：定周期→价格结构趋势→关键位→区内信号。面板只读；纸面开仓由 ledger entry_mode=four_door 在扫描时消费「可交易机会」。"""
        from .opportunity import build_opportunities

        with state.lock:
            bundle = state.bundle
        return build_opportunities(bundle, style=style, market=market, category=category)

    @app.get("/api/rwa")
    def api_rwa(refresh: bool = Query(False)):
        """RWA/TradFi 只读目录（币安 U 本位 TRADIFI_PERPETUAL）。不进扫描、不记账、不下单。"""
        from .rwa_catalog import get_catalog

        return get_catalog(state.cfg, refresh=refresh)

    @app.get("/api/rwa_ai")
    def api_rwa_ai(refresh: bool = Query(False)):
        """美股/RWA AI 策略只读诊断：双动量 + Walk-Forward AI 多因子推荐仓位与 RSI-2 顺势回调信号。不自动下单。"""
        from .rwa_history import DEFAULT_RWA_SYMBOLS, load_rwa_history
        from .rwa_strategies import evaluate_rwa_live

        data = {}
        for sym in DEFAULT_RWA_SYMBOLS:
            try:
                df = load_rwa_history(sym, "1d", refresh=refresh)
                if not df.empty:
                    data[sym] = df
            except Exception:
                continue
        return evaluate_rwa_live(data)

    @app.get("/api/spec_signals")
    def api_spec_signals():
        """全能投机组合（1h EMA9/26 + 4h Donchian 20/10 + 4h 三重共振）实时触发信号列表。"""
        from .spec_combo import scan_spec_signals

        with state.lock:
            charts = getattr(state.bundle, "charts", None) if state.bundle else None
        return scan_spec_signals(charts, only_tradfi=True)

    @app.get("/api/alpha/defaults")
    def api_alpha_defaults():
        return {"prompt": DEFAULT_PROMPT, "engine": "local-rules"}

    @app.post("/api/alpha/run")
    def api_alpha_run(payload: dict | None = Body(default=None)):
        body = payload or {}
        prompt = str(body.get("prompt") or DEFAULT_PROMPT)
        job_id = SCREENER.start(prompt)
        return {"job_id": job_id, "engine": "local-rules"}

    @app.get("/api/alpha/job/{job_id}")
    def api_alpha_job(job_id: str):
        snap = SCREENER.snapshot(job_id)
        if not snap:
            raise HTTPException(status_code=404, detail="没有这个筛选任务")
        return snap

    @app.get("/api/alpha/stream")
    def api_alpha_stream(job_id: str = Query(..., min_length=4)):
        if not SCREENER.snapshot(job_id):
            raise HTTPException(status_code=404, detail="没有这个筛选任务")

        def gen():
            after = 0
            # 先推一份快照，再跟事件
            snap = SCREENER.snapshot(job_id)
            yield "data: " + json_lib.dumps({"type": "snapshot", **snap}, ensure_ascii=False) + "\n\n"
            while True:
                evs, done = SCREENER.wait_events(job_id, after, timeout=1.0)
                after += len(evs)
                for ev in evs:
                    yield "data: " + json_lib.dumps(ev, ensure_ascii=False) + "\n\n"
                if done:
                    snap = SCREENER.snapshot(job_id)
                    yield "data: " + json_lib.dumps({"type": "snapshot", **(snap or {})}, ensure_ascii=False) + "\n\n"
                    break

        return StreamingResponse(gen(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        })

    return app


def _open_browser(url: str, delay: float = 1.6) -> None:
    time.sleep(delay)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grok Bot Trading Desk 本地面板")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--replace", action="store_true", help="先结束旧的面板进程再启动")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    if not cfg_path.is_file():
        print(f"Cannot find config: {cfg_path}", file=sys.stderr)
        return 2
    cfg = load_config(cfg_path)
    # 2026-12-09：四道门 ATR 倍数走 config opportunity.atr_mults
    try:
        from .opportunity import apply_config as _apply_opp_cfg

        _apply_opp_cfg(cfg)
    except Exception:
        pass
    panel_cfg = cfg.get("panel") or {}
    host = str(panel_cfg.get("host", "127.0.0.1"))
    preferred = int(panel_cfg.get("port", 8765))

    if args.replace:
        n = stop_other_panel_processes()
        if n:
            print(f"Stopped {n} old panel process(es).")
            time.sleep(1.2)

    try:
        port = pick_port(host, preferred)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        print(f"If the panel is already running, open http://{host}:{preferred}/", file=sys.stderr)
        return 2

    if port != preferred:
        print(f"Port {preferred} busy, using {port}.")

    state = DeskState(cfg, cfg_path)
    LIVE.start()
    oi_start(cfg)
    app = create_app(state)
    url = f"http://{host}:{port}/"
    print(f"Config: {cfg_path}")
    print(f"Log: {state.log_path}")
    print(f"Panel: {url}")
    print("This window is the service log. Default mode: alerts only, no orders.")
    print()

    threading.Thread(target=state.loop, daemon=True, name="scan-loop").start()
    open_browser = bool(panel_cfg.get("open_browser", True)) and not args.no_browser
    if open_browser:
        threading.Thread(target=_open_browser, args=(url,), daemon=True).start()

    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        state.stop()
        oi_stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
