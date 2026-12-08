"""从 config.yaml 读取交易对宇宙：分类、可用市场（现货/合约）。"""

from __future__ import annotations

from dataclasses import dataclass, field


CATEGORY_CN = {
    "crypto": "加密",
    "tradfi": "传统金融",
}

MARKET_CN = {"spot": "现货", "futures_um": "合约"}


@dataclass
class Instrument:
    symbol: str
    category: str  # crypto / tradfi
    markets: list[str] = field(default_factory=list)
    name: str = ""
    note: str = ""

    @property
    def category_cn(self) -> str:
        return CATEGORY_CN.get(self.category, self.category)

    @property
    def display(self) -> str:
        return self.name or self.symbol.replace("USDT", "")


def load_universe(cfg: dict) -> list[Instrument]:
    """优先读 cfg['universe']；若没有则回退到旧的 symbols + markets。"""
    raw = cfg.get("universe")
    out: list[Instrument] = []
    seen: set[str] = set()
    if raw:
        for category in ("crypto", "tradfi"):
            rows = raw.get(category) or []
            for row in rows:
                if isinstance(row, str):
                    symbol = row.upper()
                    markets = list(cfg.get("markets") or ["spot", "futures_um"])
                    name = symbol.replace("USDT", "")
                    note = ""
                else:
                    symbol = str(row.get("symbol", "")).upper()
                    markets = list(row.get("markets") or [])
                    name = str(row.get("name") or symbol.replace("USDT", ""))
                    note = str(row.get("note") or "")
                if not symbol or symbol in seen:
                    continue
                if not markets:
                    markets = list(cfg.get("markets") or ["spot", "futures_um"])
                seen.add(symbol)
                out.append(
                    Instrument(
                        symbol=symbol,
                        category=category,
                        markets=markets,
                        name=name,
                        note=note,
                    )
                )
        return out

    symbols = list(cfg.get("symbols") or ["BTCUSDT", "BNBUSDT"])
    markets = list(cfg.get("markets") or ["spot", "futures_um"])
    for sym in symbols:
        symbol = str(sym).upper()
        if symbol in seen:
            continue
        seen.add(symbol)
        out.append(Instrument(symbol=symbol, category="crypto", markets=list(markets), name=symbol.replace("USDT", "")))
    return out


def scan_jobs(instruments: list[Instrument], intervals: list[str]) -> list[tuple[str, str, str, str]]:
    """(symbol, market, interval, category) 任务列表。只扫配置里声明的市场，不虚构。"""
    jobs: list[tuple[str, str, str, str]] = []
    for inst in instruments:
        for market in inst.markets:
            for interval in intervals:
                jobs.append((inst.symbol, market, interval, inst.category))
    return jobs


def instrument_map(instruments: list[Instrument]) -> dict[str, Instrument]:
    return {i.symbol: i for i in instruments}


def universe_payload(instruments: list[Instrument]) -> list[dict]:
    return [
        {
            "symbol": i.symbol,
            "name": i.display,
            "category": i.category,
            "category_cn": i.category_cn,
            "markets": list(i.markets),
            "note": i.note,
        }
        for i in instruments
    ]
