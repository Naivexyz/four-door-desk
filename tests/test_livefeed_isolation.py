"""LiveFeed 合约/现货价格隔离回归测试（2026-12-11 新增）。

防止回归：当 fapi 不可用时，绝不能用现货退市旧币（如 ANTUSDT=7.407）冒充
TradFi/RWA 永续合约价格（ANTUSDT≈117.5）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.livefeed import FUT_TICKER_URLS, SPOT_TICKER_URLS, LiveFeed


def test_futures_never_falls_back_to_spot_ticker():
    lf = LiveFeed()
    # 先写入一个有效的合约旧价（模拟 WebSocket / 上一轮 K 线已拿到的 TradFi 价格）
    lf._set_price("ANTUSDT", "futures_um", 117.52, 1_700_000_000_000)

    called_urls: list[tuple[str, ...]] = []

    def fake_http_json(session, urls, params=None, timeout=5.0, block_on_ban=False):
        called_urls.append(tuple(urls))
        if tuple(urls) == FUT_TICKER_URLS:
            return None  # 模拟 fapi 418 / 不可用
        if tuple(urls) == SPOT_TICKER_URLS:
            return [{"symbol": "ANTUSDT", "price": "7.407"}]
        return None

    lf._http_json = fake_http_json  # type: ignore[method-assign]
    lf._pull_tickers(session=None, market="futures_um")  # type: ignore[arg-type]

    # 断言：只请求了合约 ticker，从未请求现货 ticker；且合约价格仍保持 117.52 未被 7.407 污染
    assert FUT_TICKER_URLS in called_urls
    assert SPOT_TICKER_URLS not in called_urls
    snap = lf._snapshot_prices()
    assert abs(snap["ANTUSDT|futures_um"] - 117.52) < 1e-6


def main() -> int:
    test_futures_never_falls_back_to_spot_ticker()
    print("PASS test_futures_never_falls_back_to_spot_ticker")
    print("1 passed, 0 failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
