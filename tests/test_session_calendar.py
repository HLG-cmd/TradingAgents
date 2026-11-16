# lifecycle: reusable
# created: 2026-11-12
# usage: pytest tests/test_session_calendar.py -q
"""交易所日历「唯一事实源」的回归测试。

## 锁住什么（2026-11-12 事故）

韩/日/港支持加进来后，`(交易所 → 收盘时刻)` 被写了四份，其中
`nan_daily_fix.settled_close()` 那份把亚洲三市统一写成 **15:00**，而
`collect.py` / `_precheck.py` 写的是 15:30 / 15:30 / 16:00。

`settled_close` 的判据是「meta 时间戳 ≥ 收盘时刻 ⇒ 认作官方收盘价」，于是：

- 港股 15:00–16:00、韩日 15:00–15:30 的 `regularMarketPrice` 是**盘中价**，
  却会被当成收盘价补进日线 ⇒ 半根 bar 冒充完整 bar（2026-10-26 A 股事故的亚洲版）；
- 且三处判据互相矛盾，改一处漏三处。

本文件用三类断言封住它：
1. **注册表本身**：每个市场的时区与收盘时刻；
2. **各消费方与注册表一致**：`collect._session_in_progress` 的边界行为、
   `_precheck.CLOSE_BY_ZONE` 的数值、`settled_close` 的接受/拒绝点；
3. **不许再出现第二份**：两个消费方源码里不得再出现硬编码的亚洲时区字面量。
"""
from __future__ import annotations

import datetime as dt
import zoneinfo

import pytest
import requests

from tradingagents.dataflows import nan_daily_fix as ndf
from tradingagents.dataflows.session_calendar import (
    MARKETS,
    is_us_listing,
    session_by_tz,
    session_of,
)
from wb_analysis import _clock, _precheck, collect

#: 2026-11-11 是周三，六个市场都在交易（用「同一天」避免周末误判）
D = "2026-11-11"


def _ts(tz_name: str, hh: int, mm: int) -> int:
    """某时区某日 hh:mm 的 UNIX 时间戳。"""
    tz = zoneinfo.ZoneInfo(tz_name)
    return int(dt.datetime(2026, 11, 11, hh, mm, tzinfo=tz).timestamp())


def _chart_body(*, ts: int, price: float, tz_name: str) -> dict:
    return {
        "chart": {
            "result": [{
                "meta": {
                    "regularMarketPrice": price,
                    "regularMarketTime": ts,
                    "exchangeTimezoneName": tz_name,
                    "regularMarketDayHigh": 99.0,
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


def _patch_chart(monkeypatch, *, ts: int, price: float, tz_name: str) -> None:
    monkeypatch.setattr(
        requests, "get",
        lambda *a, **k: _Resp(200, _chart_body(ts=ts, price=price, tz_name=tz_name)),
    )


@pytest.mark.unit
class TestRegistry:
    """注册表本身：市场 → (时区, 收盘时刻)。"""

    @pytest.mark.parametrize(("key", "tz_name", "close_hm"), [
        ("US", "America/New_York", (16, 0)),
        ("KR", "Asia/Seoul", (15, 30)),
        ("JP", "Asia/Tokyo", (15, 30)),
        ("HK", "Asia/Hong_Kong", (16, 0)),
        ("CN", "Asia/Shanghai", (15, 0)),
    ])
    def test_market_definitions(self, key, tz_name, close_hm):
        sess = MARKETS[key]
        assert sess.tz_name == tz_name
        assert sess.close_hm == close_hm
        assert sess.tz == zoneinfo.ZoneInfo(tz_name)

    @pytest.mark.parametrize(("ticker", "key"), [
        ("NVDA", "US"),
        ("BRK-B", "US"),
        ("^NDX", "US"),
        ("000660.KS", "KR"),
        ("035720.KQ", "KR"),
        ("7203.T", "JP"),
        ("0700.HK", "HK"),
        ("600519.SS", "CN"),
        ("000001.SZ", "CN"),
        ("  nvda  ", "US"),
        ("", "US"),
        (None, "US"),
    ])
    def test_ticker_suffix_routing(self, ticker, key):
        assert session_of(ticker).key == key

    @pytest.mark.parametrize(("tz_name", "key"), [
        ("America/New_York", "US"),
        ("Asia/Seoul", "KR"),
        ("Asia/Tokyo", "JP"),
        ("Asia/Hong_Kong", "HK"),
        ("Asia/Shanghai", "CN"),
        ("Europe/London", "EU"),
        ("Europe/Berlin", "EU"),
        ("America/Toronto", "US"),   # 未知时区退回美股，保持历史行为
        ("", "US"),
        (None, "US"),
    ])
    def test_tz_name_routing(self, tz_name, key):
        assert session_by_tz(tz_name).key == key

    def test_close_hour_is_float_for_compact_series(self):
        assert MARKETS["KR"].close_hour == pytest.approx(15.5)
        assert MARKETS["HK"].close_hour == pytest.approx(16.0)
        assert MARKETS["CN"].close_hour == pytest.approx(15.0)


@pytest.mark.unit
class TestIsUsListing:
    """「是不是美股常规时段」的唯一判据（1 分钟 bar 归一 / 扩展时段探针共用）。"""

    @pytest.mark.parametrize(("ticker", "tz_name", "expected"), [
        ("NVDA", "America/New_York", True),
        ("NVDA", "US/Eastern", True),           # 时区名写法兜底
        ("NVDA", "EST", True),                  # 时区名不可识别 ⇒ 后缀按美股
        ("000660.KS", "Asia/Seoul", False),
        ("7203.T", "Asia/Tokyo", False),
        ("0700.HK", "Asia/Hong_Kong", False),
        ("600519.SS", "Asia/Shanghai", False),
        ("VOD.L", "Europe/London", False),      # 欧洲后缀即使走时区也判非美
        ("SAP.DE", "", False),                  # 时区缺失时后缀仍兜底
        ("", "", True),                         # 历史行为：未知一律按美股
        (None, None, True),
    ])
    def test_judgement(self, ticker, tz_name, expected):
        assert is_us_listing(ticker, tz_name) is expected


@pytest.mark.unit
class TestNoSecondCopy:
    """消费方源码里不许再出现亚洲时区字面量（防止再次分叉）。"""

    @pytest.mark.parametrize("rel", [
        "wb_analysis/collect.py",
        "tradingagents/dataflows/nan_daily_fix.py",
    ])
    def test_no_hardcoded_asian_tz(self, rel):
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / rel).read_text(encoding="utf-8")
        for lit in ("Asia/Seoul", "Asia/Tokyo", "Asia/Hong_Kong"):
            assert lit not in text, (
                f"{rel} 里又出现了硬编码时区 {lit} —— 请改用 "
                f"tradingagents.dataflows.session_calendar"
            )

    def test_nan_daily_fix_uses_shared_listing_judge(self):
        """后缀表不得在 `nan_daily_fix` 里复活（1 分钟 bar 归一）。

        此前 `agg_1m_daily()` 自己写了一份 `.KS/.KQ/.T/.HK/.L/.DE/.SS/.SZ`
        ⇒ 注册表新增市场时会静默漏改，亚洲标的的 1 分钟 bar 被转成美东时段。
        """
        from pathlib import Path

        rel = "tradingagents/dataflows/nan_daily_fix.py"
        text = (Path(__file__).resolve().parent.parent / rel).read_text(encoding="utf-8")
        assert '(".KS", ".KQ", ".T", ".HK", ".L", ".DE", ".SS", ".SZ")' not in text
        assert "is_us_listing" in text, "必须改用 session_calendar.is_us_listing"

    def test_no_typeerror_shim(self):
        """`_is_session_in_progress` 兼容壳不得复活。

        它用 `except TypeError` 包住整个调用，会吞掉 `_session_in_progress`
        内部真实的 TypeError，然后按「无 canonical」重跑 ⇒ 韩/日/港标的
        静默回落到美股 16:00 口径。正确做法是让测试的打桩签名与真实函数一致。
        """
        assert not hasattr(collect, "_is_session_in_progress"), (
            "兼容壳 `_is_session_in_progress` 又出现了：它会吞掉真实 TypeError。"
            "请改测试里的打桩签名为 `lambda *a, **kw: ...`，不要迁就生产代码。"
        )


@pytest.mark.unit
class TestConsumersAgreeWithRegistry:
    """三处消费方必须与注册表给出**同一个**收盘时刻。"""

    def test_precheck_close_by_zone_matches_registry(self):
        assert _precheck.CLOSE_BY_ZONE["KST"] == MARKETS["KR"].close_hm
        assert _precheck.CLOSE_BY_ZONE["HKT"] == MARKETS["HK"].close_hm
        assert _precheck.CLOSE_BY_ZONE["ET"] == MARKETS["US"].close_hm
        assert _precheck.CLOSE_BY_ZONE["美东"] == MARKETS["US"].close_hm
        assert _precheck.CLOSE_BY_ZONE["CST"] == MARKETS["CN"].close_hm

    @pytest.mark.parametrize(("ticker", "tz_name", "before", "after"), [
        # 韩/日 15:30 收盘：15:29 仍在盘中，15:30 起算已收盘
        ("000660.KS", "Asia/Seoul", (15, 29), (15, 30)),
        ("7203.T", "Asia/Tokyo", (15, 29), (15, 30)),
        # 港股 16:00 收盘
        ("0700.HK", "Asia/Hong_Kong", (15, 59), (16, 0)),
        # 美股 16:00 收盘
        ("NVDA", "America/New_York", (15, 59), (16, 0)),
    ])
    def test_session_in_progress_boundaries(self, monkeypatch, ticker, tz_name, before, after):
        def _fake_now(tz=_clock.MARKET_TZ, _hm=before):
            return dt.datetime(2026, 11, 11, _hm[0], _hm[1], tzinfo=tz)

        monkeypatch.setattr(_clock, "now", _fake_now)
        assert collect._session_in_progress(D, ticker) is True, "收盘前必须判为盘中"

        def _fake_now2(tz=_clock.MARKET_TZ, _hm=after):
            return dt.datetime(2026, 11, 11, _hm[0], _hm[1], tzinfo=tz)

        monkeypatch.setattr(_clock, "now", _fake_now2)
        assert collect._session_in_progress(D, ticker) is False, "收盘后不得再判为盘中"

    def test_previous_day_is_always_settled(self, monkeypatch):
        monkeypatch.setattr(
            _clock, "now",
            lambda tz=_clock.MARKET_TZ: dt.datetime(2026, 11, 11, 10, 0, tzinfo=tz),
        )
        assert collect._session_in_progress("2026-11-10", "0700.HK") is False


@pytest.mark.unit
class TestSettledClosePerMarket:
    """`settled_close` 的接受/拒绝点必须按**该交易所**收盘时刻判定。

    这是本次事故的直接回归测试：旧实现把韩/日/港的收盘时刻写成 15:00，
    于是下面 `test_hk_1530_is_still_intraday` 这一档会**返回价格**（错误）。
    """

    @pytest.mark.parametrize(("canonical", "tz_name", "hh", "mm"), [
        ("000660.KS", "Asia/Seoul", 15, 29),
        ("000660.KS", "Asia/Seoul", 15, 0),      # 旧实现从这里起就误判为已收盘
        ("7203.T", "Asia/Tokyo", 15, 0),
        ("0700.HK", "Asia/Hong_Kong", 15, 30),   # 旧实现从这里起就误判为已收盘
        ("0700.HK", "Asia/Hong_Kong", 15, 59),
        ("600519.SS", "Asia/Shanghai", 14, 59),
    ])
    def test_intraday_price_is_refused(self, monkeypatch, canonical, tz_name, hh, mm):
        _patch_chart(monkeypatch, ts=_ts(tz_name, hh, mm), price=88.8, tz_name=tz_name)
        price, why = ndf.settled_close(canonical, D)
        assert price is None, f"{canonical} {hh:02d}:{mm:02d} {tz_name} 仍是盘中价，不得当作收盘价"
        assert "尚未收盘" in why

    @pytest.mark.parametrize(("canonical", "tz_name", "hh", "mm"), [
        ("000660.KS", "Asia/Seoul", 15, 30),
        ("7203.T", "Asia/Tokyo", 15, 30),
        ("0700.HK", "Asia/Hong_Kong", 16, 0),
        ("600519.SS", "Asia/Shanghai", 15, 0),
        ("NVDA", "America/New_York", 16, 0),
    ])
    def test_close_price_is_accepted(self, monkeypatch, canonical, tz_name, hh, mm):
        _patch_chart(monkeypatch, ts=_ts(tz_name, hh, mm), price=88.8, tz_name=tz_name)
        price, why = ndf.settled_close(canonical, D)
        assert price == pytest.approx(88.8)
        assert "官方收盘价" in why

    def test_missing_tz_name_falls_back_to_us_close(self, monkeypatch):
        """上游不给 exchangeTimezoneName 时按美股 16:00 判（历史行为）。"""
        body = {
            "chart": {"result": [{
                "meta": {"regularMarketPrice": 88.8, "regularMarketTime": _ts("America/New_York", 15, 30)},
            }]}
        }
        monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, body))
        price, why = ndf.settled_close("NVDA", D)
        assert price is None
        assert "尚未收盘" in why
