"""Comprehensive offline unit tests for wb_analysis/collect.py."""

from __future__ import annotations

import datetime as dt
import json

import pandas as pd
import pytest

from wb_analysis import _clock, collect as col


@pytest.mark.unit
class TestOptionAndVolRenderers:
    def test_render_option_block_full_cboe_hump_and_oi_warning(self):
        opts = {
            "spot": 135.0,
            "session_close": 130.0,
            "rate_used": 0.042,
            "div_yield_used": 0.0003,
            "n_expiries_scanned": 5,
            "n_expiries_total": 5,
            "iv_grade": "FULL",
            "source": "cboe_delayed",
            "source_note": "盘后快照",
            "quote_age_filter_days": 5,
            "freshness": {
                "min_age_days": None,
                "source": "cboe_delayed",
                "skipped_reason": "CBOE 延迟报价",
                "session_note": "2026-12-01 20:00 美东（盘后）⇒ 切 CBOE 官方延迟报价",
                "stale": False,
            },
            "by_expiry": [
                {
                    "expiry": "2026-12-18",
                    "days": 17,
                    "n_quoted_call": 50,
                    "n_quoted_put": 45,
                    "pc_volume": 1.25,
                    "atm_call_iv": 42.0,
                    "atm_put_iv": 43.0,
                    "skew_25d_pp": 4.5,
                    "skew_25d_mn": -8.0,
                    "skew_25d_call_mn": 7.5,
                    "skew_25d_band": "20-30D",
                    "n_skew_put": 3,
                    "n_skew_call": 3,
                    "otm_put_iv": None,
                    "n_otm_put": 0,
                    "skew_10pct_pp": 3.8,
                },
                {
                    "expiry": "2027-01-15",
                    "days": 45,
                    "n_quoted_call": 40,
                    "n_quoted_put": 38,
                    "pc_volume": 0.9,
                    "atm_call_iv": None,
                    "atm_put_iv": None,
                    "skew_25d_pp": None,
                    "otm_put_iv": 48.0,
                    "n_otm_put": 4,
                    "skew_10pct_pp": None,
                },
            ],
            "all_expiry_scan": [
                {"expiry": "2026-12-18", "days": 17, "n_quoted_call": 50, "n_quoted_put": 45, "grade": "FULL"}
            ],
            "put_skew_ratio": 1.12,
            "term_structure": {
                "near_expiry": "2026-12-18",
                "near_days": 17,
                "near_atm_iv": 42.5,
                "far_expiry": "2027-03-19",
                "far_days": 108,
                "far_atm_iv": 46.0,
                "slope_pp": 3.5,
                "contango": True,
                "atm_series": [{"days": 17, "atm_iv": 42.5}, {"days": 45, "atm_iv": 51.0}, {"days": 108, "atm_iv": 46.0}],
                "hump": {"days": 45, "atm_iv": 51.0, "excess_pp": 5.0, "window_from": "2026-12-18", "window_to": "2027-03-19"},
                "skew_term_structure": {
                    "n_expiries": 5,
                    "near_days": 17,
                    "near_skew_pp": 4.5,
                    "far_days": 108,
                    "far_skew_pp": 2.0,
                    "median_skew_pp": 3.0,
                    "min_skew_pp": 1.5,
                    "max_skew_pp": 5.0,
                    "near_skew_term_pct": 80.0,
                },
            },
            "fallback_note": "已回退至远月",
            "oi_note": "OI 异常偏低",
        }
        md = col._render_option_block("NVDA", opts)
        assert "spot 与常规收盘不一致" in md
        assert "报价新鲜度闸门**：**不适用**" in md
        assert "曲线非单调" in md
        assert "25Δ 偏斜全期限横截面分布" in md
        assert "持仓量（OI）口径不可信" in md
        assert "单边OTM_PutIV" in md

    def test_render_option_block_error_and_stale_variants(self):
        assert col._render_option_block("NVDA", {"error": "no chain"}) == "(不可用: no chain)"

        stale_opts = {
            "spot": 100.0,
            "source": "yfinance",
            "iv_grade": "NONE",
            "quote_age_filter_days": 5,
            "freshness": {"stale": True, "expiries_checked": 4, "n_quoted": 120, "min_age_days": 9.0, "n_fresh": 0},
            "by_expiry": [],
            "all_expiry_scan": [],
        }
        md = col._render_option_block("NVDA", stale_opts)
        assert "本次期权快照整体陈旧" in md
        assert "无任何到期日有新鲜报价" in md

        for grade, expected in [
            ("SKEW_ONLY", "可给 25Δ 偏斜"),
            ("ATM_ONLY", "只有 ATM IV 可用"),
            ("PARTIAL", "降级读数"),
            ("NONE", "IV 与偏斜本次不可用"),
        ]:
            notes = "\n".join(col._render_option_notes({"iv_note": "缺报价"}, {"stale": False}, grade))
            assert expected in notes

    def test_render_vol_proxy_block_handles_tnx_and_empty(self):
        assert col._render_vol_proxy_block({"proxies": []}) == "(无数据)"
        vp = {
            "proxies": [
                {
                    "ticker": "^TNX",
                    "bars": [
                        {
                            "date": "2026-12-01",
                            "open": 4.2,
                            "high": 4.3,
                            "low": 4.1,
                            "close": 4.25,
                            "volume": 0,
                            "intraday_range_pct": 4.88,
                            "close_vs_high_pct": -1.16,
                            "range_bp": 20.0,
                        }
                    ],
                    "pct_1y": 65.0,
                    "n_1y": 252,
                    "min_1y": 3.8,
                    "max_1y": 4.7,
                }
            ],
            "notes": ["^TNX 补齐 1m"],
        }
        md = col._render_vol_proxy_block(vp)
        assert "12-01=20.0bp" in md
        assert "1年历史分位：65.0%" in md
        assert "**通道说明**" in md


@pytest.mark.unit
class TestRealtimeAndExtendedHours:
    def test_realtime_close_block_and_formatting_branches(self, monkeypatch):
        et = _clock.MARKET_TZ
        idx_d = pd.date_range("2026-11-01", periods=25, freq="B")
        daily_df = pd.DataFrame(
            {"Open": 100.0, "High": 105.0, "Low": 99.0, "Close": 102.0, "Volume": 1_000_000},
            index=idx_d,
        )
        m_idx = pd.date_range("2026-12-04 09:30", periods=10, freq="1min", tz=et)
        m_df = pd.DataFrame(
            {"Open": 103.0, "High": 106.0, "Low": 102.5, "Close": 105.0, "Volume": 5000},
            index=m_idx,
        )

        class _FakeTicker:
            info = {
                "regularMarketTime": int(dt.datetime(2026, 12, 4, 15, 0, tzinfo=et).timestamp()),
                "regularMarketPrice": 105.2,
                "regularMarketPreviousClose": 102.0,
                "regularMarketDayHigh": 106.0,
                "regularMarketDayLow": 102.5,
                "regularMarketVolume": 500_000,
            }

            def history(self, period="30d", interval="1d"):
                return daily_df if interval == "1d" else m_df

        import yfinance as yf

        monkeypatch.setattr(yf, "Ticker", lambda tk: _FakeTicker())
        monkeypatch.setattr(col._clock, "now", lambda tz=None: dt.datetime(2026, 12, 4, 14, 0, tzinfo=et))
        monkeypatch.setattr(col, "_session_in_progress", lambda d, c="": d == "2026-12-04")
        import tradingagents.dataflows.nan_daily_fix as ndf

        monkeypatch.setattr(ndf, "patch_nan_ohlcv", lambda df, tk, as_of=None: (df, []))

        md, stats = col._realtime_close_block("NVDA", "2026-12-04")
        assert stats["realtime_price"] == 105.2
        assert stats["intraday"]["n_bars"] == 10
        assert "实时时段比日线末日新" in md
        assert "时点判据优先于量比" in md

    def test_extended_hours_block_merges_live_and_handles_empty(self, monkeypatch):
        et = _clock.MARKET_TZ
        idx_1m = pd.DatetimeIndex(
            [
                dt.datetime(2026, 12, 4, 8, 30, tzinfo=et),
                dt.datetime(2026, 12, 4, 17, 15, tzinfo=et),
            ]
        )
        df_1m = pd.DataFrame(
            {"Open": [101.0, 106.0], "High": [102.0, 108.0], "Low": [100.5, 105.5], "Close": [101.5, 107.0], "Volume": [200, 300]},
            index=idx_1m,
        )
        df_d = pd.DataFrame(
            {"Close": [100.0, 105.0]},
            index=pd.DatetimeIndex([dt.datetime(2026, 12, 3, tzinfo=et), dt.datetime(2026, 12, 4, tzinfo=et)]),
        )

        class _FakeTicker:
            def history(self, **kw):
                return df_1m if kw.get("interval") == "1m" else df_d

        import yfinance as yf

        import tradingagents.dataflows.nan_daily_fix as ndf

        monkeypatch.setattr(yf, "Ticker", lambda tk: _FakeTicker())
        monkeypatch.setattr(ndf, "patch_nan_ohlcv", lambda df, tk, as_of=None: (df, []))
        monkeypatch.setattr(
            col,
            "_fetch_us_live_extended_quote",
            lambda tk, now, closes: {
                "day": "2026-12-04",
                "label": "盘后",
                "open": 106.0,
                "high": 109.0,
                "low": 105.5,
                "last": 109.0,
                "volume": 350.0,
                "bars": 1,
                "ref_close": 105.0,
                "chg_pct": 3.81,
                "source": "Yahoo v8",
            },
        )
        md, stats = col._extended_hours_block("NVDA", "2026-12-04")
        assert stats["sessions"] == 2
        assert stats["latest"]["last"] == 109.0
        assert "最新扩展时段读数" in md


@pytest.mark.unit
class TestSectionsOrchestrationAndCli:
    def test_benchmark_rs_and_eps_revisions(self, monkeypatch):
        import yfinance as yf

        dates = pd.date_range("2026-11-01", periods=25, freq="B")
        bench_df = pd.DataFrame({"Close": [100.0 + i for i in range(25)]}, index=dates)
        monkeypatch.setattr(yf, "download", lambda *a, **kw: bench_df)

        stats = {"last_bar_date": str(dates[-1])[:10], "ret_5d": 8.0, "ret_20d": 25.0}
        rs = col._benchmark_rs_lines("NVDA", stats)
        assert "bench_symbol:" in rs
        assert "rs_20d" in stats

        class _FakeEpsTicker:
            eps_revisions = pd.DataFrame({"upLast30days": [5, 3], "downLast30days": [1, 1]}, index=["0q", "+1q"])
            eps_trend = pd.DataFrame({"current": [1.2, 1.4]}, index=["0q", "+1q"])

        monkeypatch.setattr(yf, "Ticker", lambda tk: _FakeEpsTicker())
        eps_md = col._eps_revisions_block("NVDA")
        assert "eps_rev_net_30d: +6" in eps_md

    def test_news_fallback_and_social_span(self, tmp_path, monkeypatch):
        monkeypatch.setattr(col, "EV_DIR", tmp_path)
        monkeypatch.setattr(col, "_NET_RETRIES", 1)

        # Skip branches
        assert col._collect_news_sections(None, "NVDA", "2026-11-24", "2026-12-01", False)[0]["get_news"] == "skipped"
        assert col._collect_social_section("NVDA", "2026-12-01", False)[0]["social:StockTwits"] == "skipped"

        # Primary get_news fails -> Google News RSS remedy succeeds
        def _fake_route(method, *args):
            if method == "get_news":
                raise RuntimeError("down")
            return "Global macro headline"

        monkeypatch.setattr(col, "_google_news_rss", lambda tk, s, e: "### Item 1\n### Item 2\n")
        nh, nblks = col._collect_news_sections(_fake_route, "NVDA", "2026-11-24", "2026-12-01", True)
        assert nh["get_news"] == "fail"
        assert "Google News RSS" in nblks[0]
        assert (tmp_path / "NVDA_2026-12-01.news.json").is_file()

        # Social StockTwits span calculation
        monkeypatch.setattr(
            col,
            "_stocktwits_block",
            lambda tk, s, e: "2026-12-01T14:00:00Z Bullish\n2026-12-01T14:25:00Z Bearish",
        )
        monkeypatch.setattr(col, "_hackernews_block", lambda tk, s, e: "HN thread")
        sh, sblks = col._collect_social_section("NVDA", "2026-12-01", True)
        assert sh == {"social:StockTwits": "ok", "social:HackerNews": "ok"}
        assert "跨度仅 **25 分钟**" in sblks[0]

    def test_print_option_session_gate_weekend_morning_is_non_trading_day(self, monkeypatch, capsys):
        et = _clock.MARKET_TZ
        # Saturday 08:00 ET must report 非交易日, NOT 盘前
        monkeypatch.setattr(col._clock, "now", lambda tz=None: dt.datetime(2026, 12, 5, 8, 0, tzinfo=et))
        col._print_option_session_gate()
        assert "非交易日" in capsys.readouterr().out

        # Weekday 11:00 ET -> in session
        monkeypatch.setattr(col._clock, "now", lambda tz=None: dt.datetime(2026, 12, 4, 11, 0, tzinfo=et))
        col._print_option_session_gate()
        assert "常规交易时段" in capsys.readouterr().out

    def test_date_caliber_guard_and_emit_stub_and_retry(self, tmp_path, monkeypatch):
        et = _clock.MARKET_TZ
        monkeypatch.setattr(col._clock, "now", lambda tz=None: dt.datetime(2026, 12, 4, 12, 0, tzinfo=et))
        assert col.date_caliber_guard("bad-date", False) is False
        assert col.date_caliber_guard("2026-12-04", False) is True
        assert col.date_caliber_guard("2026-12-05", True) is False
        assert col.date_caliber_guard("2026-12-03", False) is False
        assert col.date_caliber_guard("2026-12-03", True) is True

        # _emit_stub writes LF once and never overwrites
        monkeypatch.setattr(col, "ANALYSIS_DIR", tmp_path)
        ev_md = tmp_path / "NVDA_2026-12-04.md"
        p = col._emit_stub("NVDA", "2026-12-04", ev_md, {"get_news": "fail"})
        assert p is not None and b"\r\n" not in p.read_bytes()
        assert "get_news" in json.loads(p.read_text(encoding="utf-8"))["notes"]
        assert col._emit_stub("NVDA", "2026-12-04", ev_md, {}) is None

        # _retry succeeds after transient failure
        calls = {"n": 0}

        def _flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise ConnectionError("blip")
            return "ok"

        assert col._retry(_flaky, retries=2, delay=0.0) == "ok"

    def test_collect_one_and_main_end_to_end_offline(self, tmp_path, monkeypatch):
        ev_dir = tmp_path / "ev"
        an_dir = tmp_path / "an"
        monkeypatch.setattr(col, "EV_DIR", ev_dir)
        monkeypatch.setattr(col, "ANALYSIS_DIR", an_dir)

        csv_bars = "Date,Open,High,Low,Close,Volume\n2026-12-01,100,105,99,102,1000\n2026-12-02,102,108,101,106,1200\n"

        def _fake_route(method, *args):
            if method == "get_stock_data":
                return csv_bars
            if method == "get_fundamentals":
                return "PE Ratio (TTM): 30.0\nPrice to Book: 12.0\n"
            if method == "get_indicators":
                return "2026-12-02: 55.2\n"
            if method == "get_prediction_markets":
                return "Fed hold: 80%"
            if method == "get_macro_indicators":
                return "2026-12-01: 4.25"
            return "Revenue,100\nNet Income,30\n"

        monkeypatch.setattr(col, "_get_router", lambda: _fake_route)
        monkeypatch.setattr(col, "_benchmark_rs_lines", lambda tk, st: "")
        monkeypatch.setattr(col, "_eps_revisions_block", lambda tk: "")
        monkeypatch.setattr(col, "_session_in_progress", lambda d, c="": False)
        import wb_analysis._sec_filings as sf

        monkeypatch.setattr(sf, "collect_sec_filings_block", lambda tk, d: ("", {"applicable": False}))
        monkeypatch.setattr(
            col,
            "_collect_realtime_and_extended_sections",
            lambda tk, d: ({"realtime_close": "ok", "extended_hours": "ok"}, ["## 13\n\nok", "## 14\n\nok"], {}),
        )
        monkeypatch.setattr(col, "date_caliber_guard", lambda d, a: True)

        rc = col.main(["NVDA", "--date", "2026-12-02", "--no-news", "--no-social", "--no-options"])
        assert rc == 0
        assert (ev_dir / "NVDA_2026-12-02.md").is_file()
        assert (ev_dir / "NVDA_2026-12-02.md.integrity.json").is_file()
        assert (ev_dir / "NVDA_2026-12-02.json").is_file()
        assert (an_dir / "NVDA_2026-12-02.json").is_file()
