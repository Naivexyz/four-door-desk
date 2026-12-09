"""每周刷新标的宇宙（2026-12-09 新增）。

默认 dry-run 只打印，不写 config.yaml。
  python3 scripts/refresh_universe.py --dry-run
  python3 scripts/refresh_universe.py --write   # 写前备份 config.yaml.bak.<时间戳>，只手术替换 universe: 段

规则（config universe_filters）：
  - 现货 24h ticker 按 USDT quoteVolume 取 TOP N（默认 30），过滤 min_quote_volume_usdt（默认 1e6）。
  - 排除稳定币对与代币化 TradFi（币安现货里 <名字>B 形式的代币化股票/ETF，如 NVDAB、SOXLB）。
  - TradFi 段原样保留（合约 fapi 本机 451，无法拉取验证）；pinned 点名标的缺失时警告。
  - 新标的 markets 只写 [spot]（config 规矩：只写实际存在的市场，不写假数据）；
    合约市场待有网络时核实后补，写 note 标注。

网络：先试 api.binance.com（本机 451），自动 fallback 到 data-api.binance.vision（实测 200）。
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
CONFIG_PATH = ROOT / "config.yaml"

TICKER_URLS = (
    "https://api.binance.com/api/v3/ticker/24hr",
    "https://data-api.binance.vision/api/v3/ticker/24hr",
)

STABLE_BASES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "USD1", "BUSD", "USDE",
    "USDT", "EUR", "AEUR", "PAX", "USDK", "USDJ", "UST", "USTC",
    # 2026-12-09 实测 ≈$1 的锚定币：RLUSD（Ripple USD）、RWUSD、U
    "RLUSD", "RWUSD", "U",
}

# 黄金代币（锚定金价，与 tradfi 的 XAU 重复，不进 crypto 段）
GOLD_BASES = {"XAUT", "PAXG"}

# 常见代币化 TradFi 名字（不含尾巴 B）；现货里出现 <名字>BUSDT 即视为代币化 TradFi。
TOKENIZED_TRADFI_NAMES = {
    "NVDA", "SOXL", "SOXS", "XAU", "XAG", "SNDK", "SKHY", "SKHYNIX", "QQQ", "SPY",
    "TSLA", "AMD", "MU", "MUU", "COIN", "MSTR", "GOOGL", "INTC", "SPCX", "BZ", "CL",
    "CRCL", "TQQQ", "EWY", "SAMSUNG", "DRAM", "NBIS", "KORU", "SNXX", "ANT",
}


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def fetch_tickers() -> list[dict]:
    last_err: Exception | None = None
    for url in TICKER_URLS:
        try:
            r = requests.get(url, timeout=30, headers={"User-Agent": "four-door-desk/refresh-universe"})
            if r.status_code != 200:
                last_err = RuntimeError(f"{url} HTTP {r.status_code}")
                continue
            data = r.json()
            if isinstance(data, list) and data:
                print(f"24h ticker 来源：{url}（{len(data)} 个交易对）")
                return data
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise RuntimeError(f"24h ticker 拉取失败：{last_err}")


def is_tokenized_tradfi(symbol: str, tradfi_names: set[str]) -> bool:
    """代币化 TradFi：base = <TradFi 名> + 'B'（如 NVDAB、SOXLB）。"""
    if not symbol.endswith("USDT"):
        return False
    base = symbol[:-4]
    if base in STABLE_BASES:
        return False
    if base.endswith("B") and base[:-1] in (tradfi_names | TOKENIZED_TRADFI_NAMES):
        return True
    return False


def refresh_universe(cfg: dict, tickers: list[dict]) -> dict:
    filt = cfg.get("universe_filters") or {}
    min_qv = float(filt.get("min_quote_volume_usdt", 1_000_000) or 1_000_000)
    top_n_crypto = int(filt.get("top_n_crypto", 30) or 30)
    top_n_tradfi = int(filt.get("top_n_tradfi", 30) or 30)
    pinned = [str(p).upper() for p in (filt.get("pinned") or [])]

    uni = cfg.get("universe") or {}
    old_crypto = list(uni.get("crypto") or [])
    old_tradfi = list(uni.get("tradfi") or [])
    old_crypto_syms = [str(r.get("symbol", "")).upper() for r in old_crypto if isinstance(r, dict)]
    old_tradfi_names = {str(r.get("name", "")).upper() for r in old_tradfi if isinstance(r, dict)}
    tradfi_names = old_tradfi_names | {str(r.get("symbol", "")).replace("USDT", "").upper() for r in old_tradfi if isinstance(r, dict)}

    # 现货 USDT 对按 quoteVolume 排序
    rows = []
    excluded_tokenized: list[str] = []
    excluded_stable: list[str] = []
    for t in tickers:
        sym = str(t.get("symbol", "")).upper()
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        try:
            qv = float(t.get("quoteVolume") or 0)
        except (TypeError, ValueError):
            continue
        if base in STABLE_BASES:
            excluded_stable.append(sym)
            continue
        if base in GOLD_BASES:
            excluded_stable.append(sym)  # 黄金代币与 tradfi XAU 重复，不进 crypto
            continue
        if is_tokenized_tradfi(sym, tradfi_names):
            excluded_tokenized.append(sym)
            continue
        if qv < min_qv:
            continue
        rows.append((sym, base, qv))
    rows.sort(key=lambda r: -r[2])
    top = rows[:top_n_crypto]

    old_by_sym = {str(r.get("symbol", "")).upper(): r for r in old_crypto if isinstance(r, dict)}
    new_crypto: list[dict] = []
    for sym, base, qv in top:
        if sym in old_by_sym:
            new_crypto.append(dict(old_by_sym[sym]))  # 保留原有 markets/note
        else:
            new_crypto.append(
                {
                    "symbol": sym,
                    "name": base,
                    "markets": ["spot"],
                    "note": "新增：现货量 TOP30；合约市场待核实（本机 fapi 451，无法验证）",
                }
            )

    # TradFi 原样保留（fapi 本机 451，无法验证）；pinned 缺失警告
    new_tradfi = [dict(r) for r in old_tradfi if isinstance(r, dict)][:top_n_tradfi]
    missing_pinned = [p for p in pinned if p not in old_tradfi_names]
    added = [c["symbol"] for c in new_crypto if c["symbol"] not in old_crypto_syms]
    removed = [s for s in old_crypto_syms if s not in {c["symbol"] for c in new_crypto}]
    return {
        "crypto": new_crypto,
        "tradfi": new_tradfi,
        "added": added,
        "removed": removed,
        "excluded_tokenized": sorted(set(excluded_tokenized)),
        "excluded_stable": sorted(set(excluded_stable)),
        "missing_pinned": missing_pinned,
        "top_n_crypto": top_n_crypto,
        "top_n_tradfi": top_n_tradfi,
    }


def render_universe_block(result: dict, cfg: dict) -> str:
    """只渲染 universe: 段（与 config.yaml 现有风格一致）。"""
    lines = ["universe:"]
    lines.append("  crypto:")
    for r in result["crypto"]:
        markets = "[" + ", ".join(str(m) for m in (r.get("markets") or ["spot"])) + "]"
        note = r.get("note")
        suffix = f', note: "{note}"' if note else ""
        lines.append(f"    - {{symbol: {r['symbol']}, name: {r.get('name') or r['symbol'].replace('USDT', '')}, markets: {markets}{suffix}}}")
    lines.append("  tradfi:")
    for r in result["tradfi"]:
        markets = "[" + ", ".join(str(m) for m in (r.get("markets") or ["futures_um"])) + "]"
        note = r.get("note")
        suffix = f', note: "{note}"' if note else ""
        lines.append(f"    - {{symbol: {r['symbol']}, name: {r.get('name') or r['symbol'].replace('USDT', '')}, markets: {markets}{suffix}}}")
    return "\n".join(lines) + "\n"


def replace_universe_section(text: str, new_block: str) -> str:
    """只手术替换 universe: 段：从 'universe:' 行到下一个顶层段前的注释/键之前。"""
    lines = text.splitlines(keepends=True)
    start = next(i for i, ln in enumerate(lines) if ln.rstrip("\n") == "universe:")
    end = None
    for i in range(start + 1, len(lines)):
        stripped = lines[i].rstrip("\n")
        if stripped.startswith("# 兼容旧字段"):
            end = i
            break
        if stripped and not stripped.startswith((" ", "#")) and stripped.endswith(":"):
            end = i
            break
    if end is None:
        raise RuntimeError("找不到 universe: 段的结束位置，未改写")
    return "".join(lines[:start]) + new_block + "".join(lines[end:])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="刷新标的宇宙（默认 dry-run）")
    parser.add_argument("--dry-run", action="store_true", default=True, help="只打印，不写 config（默认）")
    parser.add_argument("--write", action="store_true", help="写回 config.yaml（先备份）")
    args = parser.parse_args(argv)
    cfg = load_config()
    tickers = fetch_tickers()
    result = refresh_universe(cfg, tickers)
    print(f"crypto {len(cfg.get('universe', {}).get('crypto', []))} → {len(result['crypto'])}"
          f"（新增 {len(result['added'])}、移出 {len(result['removed'])}）")
    print(f"  新增：{', '.join(result['added']) or '无'}")
    print(f"  移出：{', '.join(result['removed']) or '无'}")
    print(f"  排除代币化 TradFi：{', '.join(result['excluded_tokenized']) or '无'}")
    print(f"  排除稳定币：{', '.join(result['excluded_stable']) or '无'}")
    print(f"tradfi 原样保留 {len(result['tradfi'])} 个（合约 fapi 本机 451，无法验证，未刷新）")
    if result["missing_pinned"]:
        print(f"  警告：点名标的缺失：{', '.join(result['missing_pinned'])}")
    if not args.write:
        print("dry-run：未改写 config.yaml（加 --write 才会写，写前自动备份）。")
        return 0
    text = CONFIG_PATH.read_text(encoding="utf-8")
    stamp = datetime.now(TZ).strftime("%Y%m%d%H%M%S")
    backup = CONFIG_PATH.with_name(f"config.yaml.bak.{stamp}")
    backup.write_text(text, encoding="utf-8")
    new_text = replace_universe_section(text, render_universe_block(result, cfg))
    CONFIG_PATH.write_text(new_text, encoding="utf-8")
    print(f"已备份：{backup}")
    print(f"已写回：{CONFIG_PATH}（仅替换 universe: 段）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
