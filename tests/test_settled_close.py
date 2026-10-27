"""`settled_close` 与「边界日收盘价补齐」的回归测试。

## 为什么需要（2026-10-26 20:25 美东，NFLX 实测）

周一收盘 4.4 小时后采集，Yahoo 日线 2026-10-26 那根 **O/H/L/Volume 齐全或整行 NaN、
Close 一律 NaN**（收盘聚合尚未落库）。旧实现 `if d >= today_et: continue` 直接跳过，
这根 bar 被 `_fill_price_gaps` 整行删掉 ⇒ `last_bar_date` 回退到 10-23，
「最新收盘」静默变成三天前的 65.85，而真实收盘是 63.90。

## 这里锁住的三件事

1. **只在确认已收盘时才补**：`regularMarketTime` 必须落在目标日且 >= 16:00 美东。
   盘中的 `regularMarketPrice` 是「此刻价」，拿它填日线就是 2026-10-26 A 股那次的
   事故形态（半根 bar 冒充完整 bar）。
2. **OHLC 不得前向填充**：整行 NaN 时若只补 Close，`_fill_price_gaps` 会把前一日的
   High/Low ffill 进来 —— 外观完整、高低价是假的，ATR/布林带全错。必须走 1 分钟聚合。
3. **拿不到收盘证明就退回旧行为**（该 bar 由上层丢弃），不臆造。
"""
from __future__ import annotations

import pandas as pd
import pytest
import requests

from tradingagents.dataflows import nan_daily_fix as ndf

#: 2026-10-26 16:00:01 美东（= 官方收盘时刻）
CLOSE_TS = 1793044801
#: 同日 11:00 美东（盘中）
INTRADAY_TS = CLOSE_TS - 5 * 3600


def _chart_body(*, ts: int, price: float, day_high: float = 65.49) -> dict:
    return {
        "chart": {
            "result": [{
                "meta": {
                    "regularMarketPrice": price,
                    "regularMarketTime": ts,
                    "regularMarketDayHigh": day_high,
                    "regularMarketDayLow": 62.865,
                    "regularMarketVolume": 54193966,
                }
            }]
        }
    }


class _Resp:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self._body = body

    def json(self) -> dict:
        return self._body


@pytest.mark.unit
class TestSettledClose:
    def test_returns_official_close_after_settlement(self, monkeypatch):
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _Resp(200, _chart_body(ts=CLOSE_TS, price=63.9)))
        price, why = ndf.settled_close("NFLX", "2026-10-26", high=65.49)
        assert price == pytest.approx(63.9)
        assert "官方收盘价" in why

    def test_refuses_intraday_price(self, monkeypatch):
        """盘中 meta 价是「此刻价」，不得当作收盘价。"""
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _Resp(200, _chart_body(ts=INTRADAY_TS, price=64.5)))
        price, why = ndf.settled_close("NFLX", "2026-10-26", high=64.6)
        assert price is None
        assert "尚未收盘" in why

    def test_refuses_other_session(self, monkeypatch):
        """meta 只描述最近一个时段；问历史日必须拒绝。"""
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _Resp(200, _chart_body(ts=CLOSE_TS, price=63.9)))
        price, why = ndf.settled_close("NFLX", "2026-10-23", high=67.82)
        assert price is None
        assert "不在目标日" in why

    def test_rejects_split_mismatch(self, monkeypatch):
        """bar.High 与 meta 日高相差超过 5% ⇒ 数据不同源，放弃补救。"""
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _Resp(200, _chart_body(ts=CLOSE_TS, price=63.9,
                                                                   day_high=130.98)))
        price, why = ndf.settled_close("NFLX", "2026-10-26", high=65.49)
        assert price is None
        assert "复权因子异常" in why

    def test_scales_by_adjustment_factor(self, monkeypatch):
        """复权口径下按 bar.High ÷ meta 日高 缩放，而不是直接用原始价。

        比值须在 ±5% 护栏内（护栏本身由 `test_rejects_split_mismatch` 覆盖）。
        """
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: _Resp(200, _chart_body(ts=CLOSE_TS, price=63.9,
                                                                   day_high=63.0)))
        price, why = ndf.settled_close("NFLX", "2026-10-26", high=65.49)
        assert price == pytest.approx(63.9 * (65.49 / 63.0), rel=1e-6)
        assert "复权因子" in why

    def test_futures_skipped(self):
        price, why = ndf.settled_close("CL=F", "2026-10-26")
        assert price is None
        assert "期货" in why


@pytest.mark.unit
class TestBoundaryBarRepair:
    def _frame(self, *, nan_ohlc: bool) -> pd.DataFrame:
        idx = pd.DatetimeIndex(["2026-10-22", "2026-10-23", "2026-10-26"])
        nan = float("nan")
        return pd.DataFrame(
            {
                "Open": [65.11, 67.01, nan if nan_ohlc else 65.16],
                "High": [67.49, 67.82, nan if nan_ohlc else 65.49],
                "Low": [65.02, 65.78, nan if nan_ohlc else 62.865],
                "Close": [67.05, 65.85, nan],
                "Volume": [58748800, 37815400, 54193966],
            },
            index=idx,
        )

    def test_nan_ohlc_row_uses_1m_aggregation(self, monkeypatch):
        """整行 NaN 时必须用 1 分钟聚合补 O/H/L —— 绝不能让 ffill 拿前一日高低价顶上。"""
        monkeypatch.setattr(ndf, "settled_close", lambda *a, **k: (63.9, "meta 官方收盘价 63.9000"))
        monkeypatch.setattr(ndf, "agg_1m_daily", lambda *a, **k: {
            "Open": 65.16, "High": 65.49, "Low": 62.865, "Close": 63.895, "Volume": 70271663})

        df, notes = ndf.patch_nan_ohlcv(self._frame(nan_ohlc=True), "NFLX", as_of="2026-10-26")
        row = df.loc["2026-10-26"]
        assert row["Close"] == pytest.approx(63.9)
        assert row["High"] == pytest.approx(65.49)      # 不是 10-23 的 67.82
        assert row["Low"] == pytest.approx(62.865)
        assert row["Open"] == pytest.approx(65.16)
        assert row["Volume"] == pytest.approx(54193966)  # 保留日线自带成交量
        assert any("1 分钟 bar 聚合" in n for n in notes)

    def test_only_close_missing_keeps_daily_ohlc(self, monkeypatch):
        """O/H/L 齐全时只补 Close，不覆盖已有高低价。"""
        monkeypatch.setattr(ndf, "settled_close", lambda *a, **k: (63.9, "meta 官方收盘价 63.9000"))
        called: list[str] = []
        monkeypatch.setattr(ndf, "agg_1m_daily",
                            lambda c, d, **k: called.append(d) or {})

        df, notes = ndf.patch_nan_ohlcv(self._frame(nan_ohlc=False), "NFLX", as_of="2026-10-26")
        row = df.loc["2026-10-26"]
        assert row["Close"] == pytest.approx(63.9)
        assert row["High"] == pytest.approx(65.49)
        assert "2026-10-26" not in called   # 该日无需 1 分钟聚合
        assert any("仅缺收盘价" in n for n in notes)

    def test_unsettled_boundary_left_untouched(self, monkeypatch):
        """拿不到「已收盘」证明 ⇒ 保持 NaN（上层按旧逻辑丢弃），不臆造、不刷 note。"""
        monkeypatch.setattr(ndf, "settled_close",
                            lambda *a, **k: (None, "目标日尚未收盘（meta 时间 11:00）"))
        # 「缺失整行」补救循环也会问 1 分钟聚合，桩掉以免打网络
        monkeypatch.setattr(ndf, "agg_1m_daily", lambda *a, **k: None)
        df, notes = ndf.patch_nan_ohlcv(self._frame(nan_ohlc=False), "NFLX", as_of="2026-10-26")
        assert pd.isna(df.loc["2026-10-26", "Close"])
        assert notes == []
