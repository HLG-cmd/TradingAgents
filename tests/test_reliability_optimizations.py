"""长期运行可靠性与无缓存并发优化的回归单测（纯离线）。

覆盖本轮优化锁定的关键行为，防止后续重构退化：
1. `_net.is_retryable`：区分 429/5xx（可重试）与 400/401/403/404（立即失败）。
2. `stocktwits`：遇到 Cloudflare 403 时不再空等 3 秒重试 urllib，首轮即切换 curl_cffi。
3. `date_window.filter_by_date_window`：共享美东日期窗口过滤（无未来泄露）。
4. `nan_daily_fix._NY_TZ`：使用 IANA `America/New_York`（夏令时 -4 / 冬令时 -5 自动切换）。
5. `collect._safe_call` / 预测市场与宏观并发章节：不可重试异常立即止损，并发采集严格保序。
6. `index_options.fetch_option_structure`：单遍并发扫描全部到期日并同步统计新鲜度，不再二次全量重扫。
7. `_seal_run._post_seal_selfcheck`：Windows 下正确关闭 `_source.zip` 句柄，防止文件锁泄漏。
"""
from __future__ import annotations

import datetime as dt
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd
import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tradingagents.dataflows import date_window, nan_daily_fix, stocktwits  # noqa: E402
from wb_analysis import _net, _seal_run, collect, index_options  # noqa: E402


@pytest.mark.unit
class TestNetRetryableStatus:
    @pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
    def test_urllib_http_transient_codes_are_retryable(self, code):
        exc = HTTPError("https://example.com", code, "err", {}, None)
        assert _net.is_retryable(exc) is True

    @pytest.mark.parametrize("code", [400, 401, 403, 404])
    def test_urllib_http_client_errors_are_not_retryable(self, code):
        exc = HTTPError("https://example.com", code, "err", {}, None)
        assert _net.is_retryable(exc) is False

    @pytest.mark.parametrize(("code", "expected"), [(429, True), (503, True), (403, False), (404, False)])
    def test_requests_http_error_status_classification(self, code, expected):
        resp = SimpleNamespace(status_code=code)
        exc = requests.HTTPError("http fail", response=resp)
        assert _net.is_retryable(exc) is expected


@pytest.mark.unit
class TestStockTwitsFast403Fallback:
    def test_403_skips_urllib_retry_sleeps_and_falls_back_immediately(self, monkeypatch):
        urlopen_calls = []
        sleeps = []

        def fake_urlopen(req, timeout=None):
            urlopen_calls.append(1)
            raise HTTPError(req.full_url, 403, "Forbidden", {}, None)

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "messages": [
                        {
                            "created_at": "2026-11-18T15:00:00Z",
                            "user": {"username": "trader1"},
                            "entities": {"sentiment": {"basic": "Bullish"}},
                            "body": "Strong quarter",
                        }
                    ]
                }

        fake_creq = SimpleNamespace(get=lambda *a, **k: _FakeResp())
        fake_curl_cffi = SimpleNamespace(requests=fake_creq)

        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
        with (
            patch.object(stocktwits, "urlopen", side_effect=fake_urlopen),
            patch.dict(sys.modules, {"curl_cffi": fake_curl_cffi}),
        ):
            out = stocktwits.fetch_stocktwits_messages("NFLX")

        assert len(urlopen_calls) == 1, "403 应立即跳出 urllib 循环，不得重试 3 次"
        assert sleeps == [], "403 应直接切 curl_cffi，不得白等退避睡眠"
        assert "Bullish: 1" in out


@pytest.mark.unit
class TestSharedDateWindowAndDst:
    def test_filter_by_date_window_trims_future_items(self):
        items = [
            {"ts": dt.datetime(2026, 11, 16, 12, 0, tzinfo=dt.timezone.utc)},
            {"ts": dt.datetime(2026, 11, 18, 12, 0, tzinfo=dt.timezone.utc)},
            {"ts": dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)},
        ]
        kept = date_window.filter_by_date_window(items, "2026-11-15", "2026-11-18", lambda x: x["ts"])
        assert len(kept) == 2

    def test_nan_daily_fix_ny_tz_handles_winter_and_summer_dst(self):
        winter = dt.datetime(2026, 11, 19, 12, 0, tzinfo=nan_daily_fix._NY_TZ)
        summer = dt.datetime(2026, 7, 15, 12, 0, tzinfo=nan_daily_fix._NY_TZ)
        assert winter.utcoffset() == dt.timedelta(hours=-5)
        assert summer.utcoffset() == dt.timedelta(hours=-4)


@pytest.mark.unit
class TestCollectConcurrencyAndSafeCall:
    def test_safe_call_stops_immediately_on_non_retryable_error(self, monkeypatch):
        calls = []
        sleeps = []
        monkeypatch.setattr(collect.time, "sleep", lambda s: sleeps.append(s))

        def bad():
            calls.append(1)
            raise ValueError("bad input")

        st, msg = collect._safe_call("test", bad, retries=3)
        assert st == "fail" and "ValueError" in msg
        assert len(calls) == 1
        assert sleeps == []

    def test_prediction_and_macro_sections_preserve_order_and_flag_unavailable(self, monkeypatch):
        def fake_route(name, *args):
            if name == "get_prediction_markets":
                topic = args[0]
                if topic == collect.PREDICTION_TOPICS[0]:
                    return "<polymarket unavailable: TimeoutError>"
                return f"odds for {topic}"
            if name == "get_macro_indicators":
                return f"Date,Value\n2026-11-17,4.25\n# {args[0]}"
            return "ok"

        pred_h, pred_blk = collect._collect_prediction_section(fake_route)
        assert list(pred_h.keys()) == [f"prediction:{t}" for t in collect.PREDICTION_TOPICS]
        assert pred_h[f"prediction:{collect.PREDICTION_TOPICS[0]}"] == "unavailable"
        positions = [pred_blk.index(f"### {t}") for t in collect.PREDICTION_TOPICS]
        assert positions == sorted(positions), "并发抓取后预测市场小节必须严格保序"

        macro_h, macro_blk = collect._collect_macro_section(fake_route, "2026-11-18")
        assert list(macro_h.keys()) == [f"macro:{a}" for a in collect.MACRO_ALIASES]
        m_positions = [macro_blk.index(f"### {a}") for a in collect.MACRO_ALIASES]
        assert m_positions == sorted(m_positions), "并发抓取后宏观指标小节必须严格保序"


@pytest.mark.unit
class TestSinglePassOptionStructure:
    def test_fetch_option_structure_scans_each_expiry_once_without_double_probe(self, monkeypatch):
        today = dt.date(2026, 11, 18)
        exps = ["2026-12-04", "2026-12-18", "2027-01-15"]
        now_iso = pd.Timestamp.now(tz="UTC").isoformat()
        chain_calls: list[str] = []

        def _make_side(is_call: bool) -> pd.DataFrame:
            strikes = [90.0, 95.0, 100.0, 105.0, 110.0]
            bids = [11.2, 6.8, 3.6, 1.5, 0.5] if is_call else [0.6, 1.7, 3.7, 6.9, 11.4]
            asks = [b + 0.2 for b in bids]
            return pd.DataFrame(
                {
                    "strike": strikes,
                    "bid": bids,
                    "ask": asks,
                    "openInterest": [500] * 5,
                    "volume": [100] * 5,
                    "lastTradeDate": [now_iso] * 5,
                }
            )

        class _FakeTicker:
            options = exps
            fast_info = {"lastPrice": 100.0}

            def option_chain(self, exp):
                chain_calls.append(exp)
                return SimpleNamespace(calls=_make_side(True), puts=_make_side(False))

            def history(self, period="5d"):
                return pd.DataFrame({"Close": [4.5]})

        monkeypatch.setattr(index_options, "market_date", lambda: today)
        monkeypatch.setattr(index_options, "_should_use_cboe_source", lambda: (False, "in session"))
        monkeypatch.setattr(
            index_options,
            "probe_option_freshness",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("不应再二次全量调用 probe_option_freshness")),
        )
        fake_yf = SimpleNamespace(Ticker=lambda _sym: _FakeTicker())
        with patch.dict(sys.modules, {"yfinance": fake_yf}):
            res = index_options.fetch_option_structure("TEST", known_div_yield=0.01)

        assert res.get("error") is None
        assert sorted(chain_calls) == sorted(exps), "每个到期日只应抓取一次，避免重复全链请求"
        assert res["freshness"]["stale"] is False
        assert res["freshness"]["n_fresh"] > 0
        assert res["freshness"]["expiries_checked"] == len(exps)


@pytest.mark.unit
class TestSealRunZipHandleClosed:
    def test_post_seal_selfcheck_closes_zip_handle(self, tmp_path):
        zp = tmp_path / "_source.zip"
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("SEAL.json", "{}\n")
        _seal_run._post_seal_selfcheck(zp)
        # Windows 下若 ZipFile 句柄未关闭，此处 unlink 会抛 PermissionError
        zp.unlink()
        assert not zp.exists()
