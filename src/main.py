"""命令行扫描、日志与纸面简报。默认只提醒，不下单。

本地面板请用 `python -m src.server` 或双击 run.bat。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .autotrade import process_signals as autotrade_process
from .briefing import write_briefing
from .ledger import PaperLedger
from .notify import send_windows_toast
from .rules import Signal, is_primary
from .scan import scan_all
from .secrets_store import autotrade_armed, public_status


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.yaml"
LOG_DIR = ROOT / "logs"


def load_config(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def now_tz(tz_name: str) -> datetime:
    return datetime.now(ZoneInfo(tz_name))


def setup_logger(tz_name: str):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    day = now_tz(tz_name).strftime("%Y-%m-%d")
    log_path = LOG_DIR / f"signal_{day}.log"
    return log_path


def log_write(log_path: Path, text: str) -> None:
    with log_path.open("a", encoding="utf-8") as f:
        f.write(text)
        if not text.endswith("\n"):
            f.write("\n")


def _price_str(price: float) -> str:
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:.4f}"
    return f"{price:.6f}"


def format_signal_line(sig: Signal, indent: str = "  ") -> str:
    tag = sig.action
    if sig.action == "该卖" and sig.strengthened:
        tag = "该卖【加强】"
    if sig.action == "强烈该卖":
        tag = "强烈该卖"
    if sig.action == "强烈该买":
        tag = "强烈该买"
    if sig.suppressed:
        tag = "观望（买入被更高周期抑制）"
    head = (
        f"{indent}{tag}  {sig.symbol}  {sig.market_cn}  {sig.interval_cn}  "
        f"价格 {_price_str(sig.price)}  时间 {sig.bar_time}（K线开盘，时区 Asia/Shanghai）"
    )
    reason = "；".join(sig.reasons) if sig.reasons else ""
    if reason:
        return f"{head}\n{indent}  理由：{reason}"
    return head


def render_report(signals: list[Signal], fetched_ok: list[str], errors: list[str], tz_name: str) -> str:
    stamp = now_tz(tz_name).strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append(f"Grok Bot Trading Desk  {stamp}  {tz_name}")
    lines.append("默认只提醒，不下单。主推荐：15分钟/1小时找买点；任一周期跌破箱体则卖。")
    lines.append("=" * 72)

    if errors:
        lines.append("")
        lines.append(f"【拉取失败】{len(errors)} 路")
        for err in errors[:12]:
            lines.append(f"  - {err}")
        if len(errors) > 12:
            lines.append(f"  - … 另有 {len(errors) - 12} 条，详见面板")

    primaries = [s for s in signals if is_primary(s)]
    lines.append("")
    lines.append("【主推荐】")
    if primaries:
        for sig in primaries:
            lines.append(format_signal_line(sig, indent=""))
    else:
        lines.append("当前无主推荐买卖信号，观望。")

    notable = [s for s in signals if (s.action != "观望" or s.suppressed) and not is_primary(s)]
    if notable:
        lines.append("")
        lines.append("【其他非观望】")
        for sig in notable:
            lines.append(format_signal_line(sig, indent=""))

    watch_n = sum(1 for s in signals if s.action == "观望" and not s.suppressed)
    if fetched_ok:
        lines.append("")
        lines.append(f"【本轮已成功拉取】 {len(fetched_ok)} 路；观望 {watch_n} 路。完整列表见面板。")
    lines.append("")
    return "\n".join(lines)


def run_once(cfg: dict, log_path: Path, last_alert_keys: set[str] | None) -> set[str]:
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    bundle = scan_all(cfg)
    ledger = PaperLedger.load(cfg)
    ledger.apply_signals(bundle.signals, bundle.prices)
    briefing = write_briefing(cfg, bundle, ledger)
    if autotrade_armed(cfg):
        autotrade_process(cfg, bundle.signals)

    report = render_report(bundle.signals, bundle.fetched_ok, bundle.errors, tz_name)
    snap = ledger.snapshot()
    st = public_status(cfg)
    report += (
        f"【纸面账本】权益 {snap['equity']:,.2f} {snap['currency']} "
        f"（本金 {snap['initial_cash']:,.2f}，回撤 {snap['drawdown_pct']*100:.2f}%）"
        f"  路径 {snap['path']}\n"
        f"【纸面简报】{briefing}\n"
        f"【模式】{st['mode_label']}\n"
        "以上资金与成交为纸面/本地模拟，不是实盘成交。\n"
    )
    print(report, flush=True)
    log_write(log_path, report)

    notify_cfg = cfg.get("notify", {})
    alert_keys: set[str] = set()
    if notify_cfg.get("enabled", True):
        primaries = [s for s in bundle.signals if is_primary(s)]
        for sig in primaries:
            key = f"{sig.action}|{sig.symbol}|{sig.market}|{sig.interval}|{sig.bar_time}"
            alert_keys.add(key)
            if last_alert_keys is not None and key in last_alert_keys:
                continue
            title = f"{sig.action} {sig.symbol} {sig.market_cn} {sig.interval_cn}"
            body = f"价格 {_price_str(sig.price)}  {sig.bar_time}  " + "；".join(sig.reasons)
            send_windows_toast(title, body)
    return alert_keys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grok Bot Trading Desk 本地信号（默认只提醒，不下单）")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出（用于验证）")
    parser.add_argument("--reset-ledger", action="store_true", help="清空纸面账本后退出")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    if not cfg_path.is_file():
        print(f"找不到配置文件：{cfg_path}", file=sys.stderr)
        return 2

    cfg = load_config(cfg_path)
    # 2026-12-09：四道门 ATR 倍数走 config opportunity.atr_mults
    try:
        from .opportunity import apply_config as _apply_opp_cfg

        _apply_opp_cfg(cfg)
    except Exception:
        pass
    tz_name = cfg.get("timezone", "Asia/Shanghai")
    log_path = setup_logger(tz_name)
    refresh = int(cfg.get("refresh_seconds", 60))

    if args.reset_ledger:
        ledger = PaperLedger.load(cfg)
        ledger.reset()
        print(f"已清空纸面账本：{ledger.path}")
        print(f"纸面本金已重置为 {ledger.initial_cash:,.2f} {ledger.currency}（本地模拟，非实盘）。")
        return 0

    print(f"配置：{cfg_path}")
    print(f"日志：{log_path}")
    print(f"时区：{tz_name}  刷新间隔：{refresh} 秒  模式：{'只跑一轮' if args.once else '循环刷新（无面板）'}")
    print(f"模式：{public_status(cfg)['mode_label']}")
    print("本地面板请使用 run.bat（或 python -m src.server）。")
    print()

    last_keys: set[str] = set()
    if args.once:
        run_once(cfg, log_path, last_alert_keys=set())
        return 0

    while True:
        try:
            last_keys = run_once(cfg, log_path, last_alert_keys=last_keys) or last_keys
        except KeyboardInterrupt:
            print("\n已停止。", flush=True)
            return 0
        except Exception as exc:
            msg = f"本轮异常：{exc}"
            print(msg, flush=True)
            log_write(log_path, msg)
        try:
            time.sleep(max(5, refresh))
        except KeyboardInterrupt:
            print("\n已停止。", flush=True)
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
