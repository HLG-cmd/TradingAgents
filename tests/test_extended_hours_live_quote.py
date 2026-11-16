# lifecycle: reusable
# created: 2026-11-16
# usage: pytest tests/test_extended_hours_live_quote.py -q
"""`collect._fetch_us_live_extended_quote()` 的回归测试（此前**零覆盖**）。

## 为什么必须锁

该探针补的是 yfinance `1m prepost=True` 覆盖不到的两段：
**盘前 04:00–09:30 ET 的实时盘口** 与 **隔夜夜盘 20:00–04:00 ET（BOATS）**。
它直接写进 §14「最新扩展时段读数」，而 §14 又喂给 `_gap_ledger` 的
`detect_extended_hours_gap()`（决定性缺口检测器）与派生层首屏 —— 探针取错
时段 / 取错参照收盘，会安静地把一条不存在的跳空写成失败模式 S。

本文件锁四类判据：
1. **时段边界**：常规时段、非美股、周末不产生请求；
2. **价格来源**：盘前取 `preMarketPrice`，夜盘取 `fulldayPrice`；
3. **参照日归属**：盘前参照前一交易日收盘；夜盘归属**下一**常规交易日；
4. **坏数据降级**：陈旧夜盘价、非美时区、残缺 payload 一律返回 None（不编造）。
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.request

import pytest

from wb_analysis import _clock, collect

ET = _clock.MARKET_TZ

#: 2026-11-16 是周一（同 test_session_calendar 的日历锚点）
MON = dt.date(2026, 11, 16)
FRI = dt.date(2026, 11, 13)


def _et(hh: int, mm: int, *, day: dt.date = MON) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hh, mm, tzinfo=ET)


def _et_ts(hh: int, mm: int, *, day: dt.date = MON) -> int:
    return int(_et(hh, mm, day=day).timestamp())


def _chart_meta(**overrides) -> dict:
    meta = {
        "exchangeTimezoneName": "America/New_York",
        "regularMarketPrice": 100.0,
        "preMarketPrice": 95.0,
        "currentTradingPeriod": {"regular": {"start": _et_ts(9, 30)}},
    }
    meta.update(overrides)
    return {"chart": {"result": [{"meta": meta}]}}


class _Resp:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _install(monkeypatch, body: dict) -> list[str]:
    """替换 urlopen 并返回请求 URL 列表（用于断言「压根没发请求」）。"""
    calls: list[str] = []

    def _fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _Resp(body)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return calls


@pytest.mark.unit
class TestGatekeeping:
    def test_non_us_ticker_makes_no_request(self, monkeypatch):
        calls = _install(monkeypatch, _chart_meta())
        assert collect._fetch_us_live_extended_quote("0700.HK", _et(8, 0), {}) is None
        assert calls == []

    def test_regular_session_makes_no_request(self, monkeypatch):
        calls = _install(monkeypatch, _chart_meta())
        assert collect._fetch_us_live_extended_quote("NVDA", _et(11, 0), {}) is None
        assert calls == []

    @pytest.mark.parametrize("moment", [
        _et(4, 0),      # 盘前起点
        _et(9, 29),     # 盘前最后一分钟
        _et(20, 0),     # 夜盘起点
        _et(23, 59),    # 夜盘
    ])
    def test_extended_window_boundaries_do_request(self, monkeypatch, moment):
        calls = _install(monkeypatch, _chart_meta(preMarketPrice=None, fulldayPrice=101.0))
        assert collect._fetch_us_live_extended_quote("NVDA", moment, {}) is not None
        assert len(calls) == 1

    def test_regular_session_boundaries_do_not_request(self, monkeypatch):
        calls = _install(monkeypatch, _chart_meta())
        assert collect._fetch_us_live_extended_quote("NVDA", _et(9, 30), {}) is None
        assert collect._fetch_us_live_extended_quote("NVDA", _et(19, 59), {}) is None
        assert calls == []

    def test_friday_night_is_not_an_overnight_session(self, monkeypatch):
        calls = _install(monkeypatch, _chart_meta())
        assert collect._fetch_us_live_extended_quote("NVDA", _et(21, 0, day=FRI), {}) is None
        assert calls == []


@pytest.mark.unit
class TestPriceSource:
    def test_premarket_prefers_premarket_price(self, monkeypatch):
        _install(monkeypatch, _chart_meta(preMarketPrice=95.0, fulldayPrice=94.0))
        out = collect._fetch_us_live_extended_quote("NVDA", _et(8, 0), {FRI: 100.0})
        assert out["label"] == "盘前"
        assert out["last"] == pytest.approx(95.0)
        assert out["source"] == "Yahoo 盘前实时盘口"

    def test_overnight_prefers_fullday_price(self, monkeypatch):
        _install(monkeypatch, _chart_meta(preMarketPrice=99.0, fulldayPrice=101.0))
        out = collect._fetch_us_live_extended_quote("NVDA", _et(21, 0), {FRI: 98.0, MON: 100.0})
        assert out["label"] == "夜盘"
        assert out["last"] == pytest.approx(101.0)
        assert "fulldayPrice" in out["source"]


@pytest.mark.unit
class TestReferenceClose:
    def test_premarket_refers_to_previous_trading_day(self, monkeypatch):
        _install(monkeypatch, _chart_meta())
        out = collect._fetch_us_live_extended_quote("NVDA", _et(8, 0), {FRI: 100.0})
        assert out["day"] == "2026-11-16"       # 盘前属于当日常规时段
        assert out["ref_close"] == pytest.approx(100.0)
        assert out["chg_pct"] == pytest.approx(-5.0)

    def test_overnight_belongs_to_next_trading_day(self, monkeypatch):
        _install(monkeypatch, _chart_meta(fulldayPrice=101.0))
        out = collect._fetch_us_live_extended_quote("NVDA", _et(21, 0), {FRI: 98.0, MON: 100.0})
        assert out["day"] == "2026-11-17"       # 周一夜盘 ⇒ 归属周二
        assert out["ref_close"] == pytest.approx(100.0)
        assert out["chg_pct"] == pytest.approx(1.0)

    def test_sunday_night_skips_the_weekend_to_monday(self, monkeypatch):
        sunday = dt.date(2026, 11, 15)
        _install(monkeypatch, _chart_meta(fulldayPrice=101.0))
        out = collect._fetch_us_live_extended_quote("NVDA", _et(21, 0, day=sunday), {FRI: 98.0})
        assert out["day"] == "2026-11-16"       # 周日夜盘 ⇒ 归属周一
        assert out["ref_close"] == pytest.approx(98.0)


@pytest.mark.unit
class TestBadDataDegradesToNone:
    def test_stale_overnight_quote_equal_to_regular_close_is_discarded(self, monkeypatch):
        _install(monkeypatch, _chart_meta(fulldayPrice=100.0))
        assert collect._fetch_us_live_extended_quote("NVDA", _et(21, 0), {}) is None

    def test_non_us_timezone_in_meta_is_rejected(self, monkeypatch):
        _install(monkeypatch, _chart_meta(exchangeTimezoneName="Asia/Tokyo"))
        assert collect._fetch_us_live_extended_quote("NVDA", _et(8, 0), {}) is None

    def test_malformed_payload_returns_none(self, monkeypatch):
        _install(monkeypatch, {"chart": {"result": []}})
        assert collect._fetch_us_live_extended_quote("NVDA", _et(8, 0), {}) is None

    @pytest.mark.parametrize("price", [None, 0, -1.0])
    def test_non_positive_price_returns_none(self, monkeypatch, price):
        _install(monkeypatch, _chart_meta(preMarketPrice=price, fulldayPrice=price))
        assert collect._fetch_us_live_extended_quote("NVDA", _et(8, 0), {}) is None
