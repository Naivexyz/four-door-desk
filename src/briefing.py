"""把本轮主推荐、分周期状态和纸面权益写成简报（Markdown + 结构化数据）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .ledger import PaperLedger
from .rules import Signal, is_primary
from .scan import ScanBundle, primary_summary, signal_to_dict
from .universe import load_universe


ROOT = Path(__file__).resolve().parent.parent

INTERVAL_ORDER = {"15m": 0, "1h": 1, "4h": 2, "1d": 3}


def _money(v: float) -> str:
    return f"{v:,.2f}"


def _price(price: float) -> str:
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:.4f}"
    return f"{price:.6f}"


def briefing_path(cfg: dict) -> Path:
    paper = cfg.get("paper") or {}
    path = paper.get("briefing_path", "var/briefing.md")
    return Path(path) if Path(path).is_absolute() else (ROOT / path)


def build_briefing_text(cfg: dict, bundle: ScanBundle, ledger: PaperLedger) -> str:
    summary = primary_summary(bundle.signals)
    snap = ledger.snapshot()
    inst = bundle.instruments or load_universe(cfg)
    n_crypto = sum(1 for i in inst if i.category == "crypto")
    n_tradfi = sum(1 for i in inst if i.category == "tradfi")
    lines: list[str] = []
    lines.append("# Grok Bot Trading Desk · 纸面简报")
    lines.append("")
    lines.append(f"- 生成时间：{bundle.scanned_at}（{bundle.tz_name}）")
    lines.append("- 模式：只提醒或按本机开关自动交易。下列资金与成交数字均为**纸面 / 本地模拟**，不是实盘成交；实盘下单另见活动日志。")
    lines.append(f"- 标的：加密 {n_crypto} 个，传统金融 {n_tradfi} 个")
    lines.append(f"- 行情：本轮成功拉取 {bundle.ok_count}/{bundle.expected} 路（已收盘 K 线）")
    if bundle.errors:
        lines.append(f"- 拉取失败 {len(bundle.errors)} 路（详见面板活动/日志，不在此展开全部）")
    act = summary.get("display_action") or summary["action"]
    if "共振卖" in str(act) or "该卖" in str(act):
        act_mark = "🔴 "
    elif "共振买" in str(act) or "该买" in str(act):
        act_mark = "🟢 "
    else:
        act_mark = ""
    headline = summary.get("headline") or ""
    if summary.get("count") and int(summary.get("count") or 0) > 6 and "还有" not in headline:
        # 兜底：旧字段若仍是全量拼接，只写入前 6 段
        parts = [x for x in headline.split("、") if x]
        if len(parts) > 6:
            headline = "、".join(parts[:6]) + f"，还有 {len(parts) - 6} 条"
    lines.append(f"- 主推荐：{act_mark}**{act}** — {headline}")
    lines.append(
        f"- 纸面权益：{_money(snap['equity'])} {snap['currency']}（本金 {_money(snap['initial_cash'])}）"
    )
    lines.append(
        f"- 纸面盈亏：{_money(snap['pnl'])} {snap['currency']}（{snap['pnl_pct']*100:.2f}%）"
    )
    lines.append(
        f"- 纸面回撤：当前 {snap['drawdown_pct']*100:.2f}% ，最大 {snap['max_drawdown_pct']*100:.2f}%"
    )
    if snap["positions"]:
        lines.append("- 纸面持仓：")
        for pos in snap["positions"]:
            lines.append(
                f"  - {pos['symbol']} {pos.get('market_cn') or pos['market']} "
                f"{'空' if pos.get('side') == 'short' else '多'} "
                f"{pos['qty']:.6f} @ {_price(pos['entry_price'])}，"
                f"标记 {_price(pos['mark_price'])}，浮动 {_money(pos['unrealized_pnl'])}"
            )
    else:
        lines.append("- 纸面持仓：无")
    lines.append("")
    lines.append("## 主推荐与非观望")
    lines.append("")
    def _conf(sig: Signal) -> dict:
        raw = (sig.extras or {}).get("confluence")
        return raw if isinstance(raw, dict) else {}

    notable = [
        s
        for s in bundle.signals
        if s.action != "观望" or s.suppressed or _conf(s).get("active")
    ]
    if not notable:
        lines.append("本轮全部为观望，无该买/该卖（含强烈提示或多策略共振）。")
        lines.append("")
    else:
        for sig in notable:
            conf = _conf(sig)
            tag = sig.action
            if sig.action == "该卖" and sig.strengthened:
                tag = "该卖【加强】"
            if sig.action == "强烈该卖":
                tag = "强烈该卖"
            if sig.action == "强烈该买":
                tag = "强烈该买"
            if conf.get("active"):
                names = "、".join(
                    (v.get("short") or v.get("name") or "")
                    for v in (conf.get("agree") or [])
                )
                tag = f"{conf.get('label') or '多策略共振'}（{conf.get('tally') or ''}；{names}）"
            elif sig.suppressed:
                tag = "观望（买入被更高周期抑制）"
            primary = "（主推荐）" if is_primary(sig) else ""
            if "共振卖" in tag or "该卖" in tag:
                mark = "🔴 "
            elif "共振买" in tag or "该买" in tag:
                mark = "🟢 "
            else:
                mark = ""
            lines.append(
                f"- {mark}{sig.symbol} {sig.market_cn} {sig.interval_cn} {tag}{primary}  价格 {_price(sig.price)}  时间 {sig.bar_time}"
            )
            bits = list(sig.reasons or [])
            if conf.get("active") and conf.get("summary"):
                bits.insert(0, "多策略共振：" + str(conf["summary"]))
            if bits:
                lines.append(f"  理由：{'；'.join(bits)}")
        lines.append("")
    watch_n = sum(1 for s in bundle.signals if s.action == "观望" and not s.suppressed)
    lines.append(f"其余 {watch_n} 路为观望。完整分周期状态见面板表格。")
    lines.append("")
    lines.append("本简报由本地程序根据币安公开已收盘 K 线生成。密钥不会写入本文件。")
    lines.append("")
    return "\n".join(lines)


def write_briefing(cfg: dict, bundle: ScanBundle, ledger: PaperLedger) -> Path:
    path = briefing_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_briefing_text(cfg, bundle, ledger), encoding="utf-8")
    return path


def briefing_payload(cfg: dict, bundle: ScanBundle, ledger: PaperLedger) -> dict[str, Any]:
    summary = primary_summary(bundle.signals)
    return {
        "generated_at": bundle.scanned_at,
        "timezone": bundle.tz_name,
        "markdown": build_briefing_text(cfg, bundle, ledger),
        "path": str(briefing_path(cfg)),
        "primary": summary,
        "signals": [signal_to_dict(s) for s in bundle.signals],
        "paper": ledger.snapshot(),
        "fetched_ok": list(bundle.fetched_ok),
        "errors": list(bundle.errors),
        "ok_count": bundle.ok_count,
        "expected": bundle.expected,
    }
