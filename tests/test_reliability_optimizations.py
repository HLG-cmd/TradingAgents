"""长期运行可靠性与无缓存并发优化的回归单测（纯离线）。

覆盖本轮优化锁定的关键行为，防止后续重构退化：
1. `_net.is_retryable`：区分 429/5xx（可重试）与 400/401/403/404（立即失败）。
2. `stocktwits`：遇到 Cloudflare 403 时不再空等 3 秒重试 urllib，首轮即切换 curl_cffi。
3. `date_window.filter_by_date_window`：共享美东日期窗口过滤（无未来泄露）。
4. `nan_daily_fix._NY_TZ`：使用 IANA `America/New_York`（夏令时 -4 / 冬令时 -5 自动切换）。
5. `collect._safe_call` / 预测市场与宏观并发章节：不可重试异常立即止损，并发采集严格保序。
6. `index_options.fetch_option_structure`：单遍并发扫描全部到期日并同步统计新鲜度，不再二次全量重扫。
7. `_seal_run._post_seal_selfcheck`：Windows 下正确关闭 `_source.zip` 句柄，防止文件锁泄漏。
8. `collect.TECH_INDICATORS` / `y_finance` / `market_data_validator`：支持 `kdjk` / `kdjd` / `kdjj`。
9. `collect._compute_hv_stats` & `index_options`：计算 20/60 日 HV 及 1 年分位、`^VIX/^VXN` 1 年分位、25Δ 偏斜横截面分布。
10. `collect._auto_calibrate_options` & `_gap_ledger`：自动校准非盘中 CBOE 期权快照并将 `CBOE_fallback_used` 降级为 `resolved`。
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

from tradingagents.dataflows import (  # noqa: E402
    date_window,
    market_data_validator,
    nan_daily_fix,
    stocktwits,
    y_finance,
)
from wb_analysis import _gap_ledger, _net, _seal_run, collect, index_options  # noqa: E402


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


@pytest.mark.unit
class TestKdjAndVolatilityGapsFixed:
    def test_kdj_registered_in_collect_validator_and_yfinance(self, monkeypatch):
        for ind in ("kdjk", "kdjd", "kdjj"):
            assert ind in collect.TECH_INDICATORS
            assert ind in market_data_validator.DEFAULT_SNAPSHOT_INDICATORS

        dates = pd.bdate_range("2026-10-01", "2026-11-18")
        closes = [100.0 + i * 0.6 + (1.5 if i % 3 == 0 else -0.5) for i in range(len(dates))]
        df = pd.DataFrame({
            "Date": dates,
            "Open": [c - 0.4 for c in closes],
            "High": [c + 1.2 for c in closes],
            "Low": [c - 1.1 for c in closes],
            "Close": closes,
            "Volume": [1_000_000] * len(dates),
        })
        monkeypatch.setattr(y_finance, "load_ohlcv", lambda *_a, **_k: df.copy())
        for ind in ("kdjk", "kdjd", "kdjj"):
            out = y_finance.get_stock_stats_indicators_window("TEST", ind, "2026-11-18", 10)
            assert f"## {ind} values" in out
            assert "KDJ" in out

    def test_price_summary_computes_hv_and_1y_percentile(self, monkeypatch):
        monkeypatch.setattr(collect, "_session_in_progress", lambda *a, **kw: False)
        dates = pd.bdate_range("2025-11-01", periods=100)
        rows = ["Date,Open,High,Low,Close,Volume"]
        px = 100.0
        for i, d in enumerate(dates):
            px *= 1.0 + (0.015 if i % 2 == 0 else -0.01)
            rows.append(f"{d.date()},{px:.2f},{px * 1.01:.2f},{px * 0.99:.2f},{px:.2f},1000000")
        csv_text = "\n".join(rows) + "\n"

        text, stats = collect._price_summary(csv_text, "TEST")
        for key in ("hv_20d", "hv_60d", "hv_20d_pct_1y", "hv_20d_min_1y", "hv_20d_max_1y"):
            assert key in stats and stats[key] is not None
            assert f"- {key}: {stats[key]}" in text
        assert 0.0 <= stats["hv_20d_pct_1y"] <= 100.0
        assert stats["hv_20d_min_1y"] <= stats["hv_20d"] <= stats["hv_20d_max_1y"]

    def test_skew_term_structure_and_vol_proxy_1y_percentile(self):
        profiles = [
            {"expiry": "2026-12-04", "days": 16, "skew_25d_pp": 9.0, "atm_put_iv": 55.0, "atm_call_iv": 54.0},
            {"expiry": "2026-12-18", "days": 30, "skew_25d_pp": 6.0, "atm_put_iv": 50.0, "atm_call_iv": 49.0},
            {"expiry": "2027-03-19", "days": 121, "skew_25d_pp": 4.0, "atm_put_iv": 48.0, "atm_call_iv": 47.0},
        ]
        ts = index_options._build_term_structure(profiles)
        assert ts is not None
        sts = ts["skew_term_structure"]
        assert sts is not None
        assert sts["n_expiries"] == 3
        assert sts["median_skew_pp"] == 6.0
        assert sts["min_skew_pp"] == 4.0 and sts["max_skew_pp"] == 9.0
        assert sts["near_skew_term_pct"] == 100.0

        idx = pd.bdate_range("2026-01-01", periods=60)
        vals = [15.0 + i * 0.2 for i in range(60)]
        h_df = pd.DataFrame({"Close": vals}, index=idx)
        ref = idx[-2].strftime("%Y-%m-%d")  # 验证 <= ref 无未来前视泄漏
        entry = {"ticker": "^VIX", "bars": [{"date": ref, "close": vals[-2]}]}
        index_options._attach_1y_vol_percentile(entry, h_df, ref)
        assert entry["n_1y"] == 59
        assert entry["pct_1y"] == 100.0
        assert entry["min_1y"] == 15.0
        assert entry["max_1y"] == round(vals[-2], 2)

    def test_auto_calibrate_options_resolves_cboe_fallback_gap(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_gap_ledger, "ROOT", tmp_path)
        monkeypatch.setattr(_gap_ledger, "EVID", tmp_path)
        ev_md = tmp_path / "NVDA_2026-11-18.md"
        ev_md.write_text(
            "# 证据包：NVDA\n\n"
            "## 11. 期权市场内部结构（NVDA 自身期权链）\n\n"
            "- IV 数据等级：FULL\n"
            "- 采集时点：采集时点 2026-11-18 22:34 美东，处于盘后——切 CBOE 官方延迟报价（上一时段收盘快照）\n"
            "- 数据来源：CBOE 官方延迟报价（cdn.cboe.com）\n"
            "- （2天）ATM IV 76.02\n"
            "- Put/Call: 0.43\n\n"
            "## 通道健康度\n\n- 成功: 39 / 39\n",
            encoding="utf-8",
            newline="\n",
        )
        res = collect._auto_calibrate_options("NVDA", "2026-11-18", ev_md, with_options=True)
        assert res is not None and res["status"] == "calibrated"
        assert (tmp_path / "NVDA_2026-11-18.options.json").exists()

        ledger = _gap_ledger.build("NVDA", "2026-11-18")
        cboe_gaps = [g for g in ledger["gaps"] if g["channel"] == "CBOE_fallback_used"]
        assert len(cboe_gaps) == 1
        assert cboe_gaps[0]["status"] == "resolved"
        assert cboe_gaps[0]["decisive"] is False
        assert ledger["decisive_count"] == 0

        ev_none = tmp_path / "NONE_2026-11-18.md"
        ev_none.write_text(
            "## 11. 期权市场内部结构\n\n- IV 数据等级：NONE\n- 采集时点：切 CBOE 官方延迟报价\n- 未来到期日 5\n",
            encoding="utf-8",
            newline="\n",
        )
        assert collect._auto_calibrate_options("NONE", "2026-11-18", ev_none, with_options=True) is None
        assert not (tmp_path / "NONE_2026-11-18.options.json").exists()

    def test_cboe_fallback_not_emitted_when_reverted_to_yfinance(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_gap_ledger, "ROOT", tmp_path)
        monkeypatch.setattr(_gap_ledger, "EVID", tmp_path)
        ev_md = tmp_path / "NVDA_2026-11-20.md"
        ev_md.write_text(
            "# 证据包：NVDA\n\n"
            "## 11. 期权市场内部结构（NVDA 自身期权链）\n\n"
            "- IV 数据等级：FULL\n"
            "- 采集时点：2026-11-20 21:44 美东（盘后）⇒ 切 CBOE 官方延迟报价"
            "（拿的是上一时段收盘快照，非实时报价）｜⚠️ **但 CBOE 取数未成功，本轮回退 yfinance 主源**\n\n"
            "## 通道健康度\n\n- 成功: 42 / 42\n",
            encoding="utf-8",
            newline="\n",
        )
        info = _gap_ledger.parse_evidence("NVDA", "2026-11-20")
        assert info["cboe_fallback"] is False
        ledger = _gap_ledger.build("NVDA", "2026-11-20")
        assert all(g["channel"] != "CBOE_fallback_used" for g in ledger["gaps"])
        assert ledger["decisive_count"] == 0
