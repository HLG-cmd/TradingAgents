"""Comprehensive offline unit tests for wb_analysis/collect_index.py."""

from __future__ import annotations

import json

import pytest

from wb_analysis import collect_index as ci


@pytest.mark.unit
class TestCollectIndexSectionHelpers:
    def test_collect_index_indicators_marks_empty_payload_unavailable(self, monkeypatch):
        def _fake_safe(name, router, method, ticker, ind, as_of, lookback):
            if ind == "rsi":
                return "ok", "## rsi\nno numbers here\n"
            return "ok", f"## {ind}\n2026-12-01: 100.0\n2026-12-02: 101.5\n"

        monkeypatch.setattr(ci, "_safe_call", _fake_safe)
        health, blk = ci._collect_index_indicators(router=None, index_ticker="^NDX", as_of="2026-12-02")
        assert health["index:indicator:rsi"] == "unavailable"
        assert health["index:indicator:macd"] == "ok"
        assert "## 2. 指数技术指标" in blk

    def test_render_index_insiders_block(self):
        assert ci._render_index_insiders_block([]) is None
        blk = ci._render_index_insiders_block(
            [
                {"ticker": "AAPL", "buy_shares": 100, "buy_value": 20000.0, "sell_shares": 500, "sell_value": 100000.0},
                {"ticker": "MSFT", "buy_shares": 0, "buy_value": 0.0, "sell_shares": 200, "sell_value": 80000.0},
            ]
        )
        assert blk is not None
        assert "前 2 大权重股" in blk
        assert "9.0x" in blk

    def test_news_social_and_prediction_macro_helpers(self, monkeypatch):
        def _fake_safe(name, *args):
            if name == "get_news":
                tk = args[2]
                return ("ok", "No news found") if tk == "^NDX" else ("ok", "QQQ headline")
            if name == "get_global_news":
                return "ok", "Fed holds rates"
            if name in ("StockTwits", "HackerNews"):
                return "ok", f"{name} chatter"
            if name == "get_prediction_markets":
                topic = args[2]
                return ("ok", "<polymarket unavailable>") if topic == ci.PREDICTION_TOPICS[0] else ("ok", "62% yes")
            if name == "get_macro_indicators":
                return "ok", "2026-12-01: 4.25"
            return "ok", "ok"

        monkeypatch.setattr(ci, "_safe_call", _fake_safe)
        h_ns, blks_ns = ci._collect_index_news_and_social(None, "^NDX", "QQQ", "2026-01-01", "2026-12-02", True, True)
        assert h_ns["index:get_news"] == "ok"
        assert h_ns["social:StockTwits"] == "ok"
        assert any("QQQ headline" in b for b in blks_ns)
        assert any("社媒情绪" in b for b in blks_ns)

        h_skip, blks_skip = ci._collect_index_news_and_social(None, "^NDX", "QQQ", "2026-01-01", "2026-12-02", False, False)
        assert h_skip["index:get_news"] == "skipped"
        assert h_skip["social:HackerNews"] == "skipped"
        assert blks_skip == []

        h_pm, blks_pm = ci._collect_index_prediction_and_macro(None, "2026-12-02")
        assert h_pm[f"prediction:{ci.PREDICTION_TOPICS[0]}"] == "unavailable"
        assert any("预测市场" in b for b in blks_pm)
        assert any("宏观经济指标" in b for b in blks_pm)

    def test_vol_proxies_and_cross_asset_sections_ok_and_error(self, monkeypatch):
        monkeypatch.setattr(
            ci,
            "fetch_volatility_proxies",
            lambda as_of, ref_date=None: {
                "proxies": [
                    {
                        "ticker": "^TNX",
                        "bars": [
                            {"date": "2026-12-02", "open": 4.2, "high": 4.3, "low": 4.15, "close": 4.25, "volume": 0, "intraday_range_pct": 3.5, "close_vs_high_pct": -1.16, "range_bp": 15.0}
                        ],
                    },
                    {"ticker": "EMPTY", "bars": [{"date": "2026-12-02", "close": None}]},
                ],
                "notes": ["1m backfill"],
            },
        )
        vh, vblk = ci._collect_index_vol_proxies_section("2026-12-02", "2026-12-02")
        assert vh == {"vol_proxies": "ok"}
        assert "15.0bp" in vblk and "1m backfill" in vblk

        monkeypatch.setattr(ci, "fetch_volatility_proxies", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net")))
        vh_err, vblk_err = ci._collect_index_vol_proxies_section("2026-12-02", "2026-12-02")
        assert vh_err == {"vol_proxies": "error"} and "RuntimeError" in vblk_err

        monkeypatch.setattr(
            ci,
            "fetch_cross_asset_proxies",
            lambda as_of, ref_date=None: {
                "group_status": {g: {"status": "ok"} for g in ci.CROSS_ASSET_GROUPS},
                "proxies": [
                    {
                        "ticker": "NQ=F",
                        "label": "纳指期货",
                        "bars": [
                            {"date": "2026-12-02", "open": 21000, "high": 21100, "low": 20900, "close": 21050, "volume": 100000, "intraday_range_pct": 0.95},
                            {"date": "2026-12-03", "open": 21060, "high": 21120, "low": 21020, "close": 21100, "volume": 0, "intraday_range_pct": None},
                        ],
                    }
                ],
                "notes": ["overnight bar noted"],
            },
        )
        ch, cblk, ca = ci._collect_index_cross_asset_section("2026-12-03", "2026-12-02")
        assert all(v == "ok" for v in ch.values())
        assert "←当日未收盘（隔夜时段）" in cblk and "overnight bar noted" in cblk

        monkeypatch.setattr(ci, "fetch_cross_asset_proxies", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad")))
        ch_err, cblk_err, ca_err = ci._collect_index_cross_asset_section("2026-12-03", "2026-12-02")
        assert all(v == "error" for v in ch_err.values()) and "error" in ca_err

    def test_render_index_options_section_covers_grades_hump_cboe_and_error(self):
        eh, eblk = ci._render_index_options_section("QQQ", {"error": "无期权链"})
        assert eh == {"etf:option_structure": "error"} and "无期权链" in eblk

        full_opts = {
            "source": "cboe_delayed",
            "source_note": "非盘中切 CBOE",
            "spot": 500.0,
            "rate_used": 0.042,
            "div_yield_used": 0.006,
            "n_expiries_scanned": 3,
            "n_expiries_total": 10,
            "iv_grade": "FULL",
            "skew_available": True,
            "put_skew_ratio": 1.18,
            "div_note": "已知真值",
            "fallback_note": "回退说明",
            "oi_note": "OI 不可信",
            "oi_walls": None,
            "freshness": {"skipped_reason": "CBOE 跳过探测"},
            "term_structure": {
                "near_expiry": "2026-12-18",
                "near_days": 14,
                "near_atm_iv": 20.0,
                "far_expiry": "2027-03-19",
                "far_days": 95,
                "far_atm_iv": 22.0,
                "slope_pp": 2.0,
                "contango": True,
                "atm_series": [{"days": 14, "atm_iv": 20.0}, {"days": 35, "atm_iv": 28.0}],
                "hump": {"days": 35, "atm_iv": 28.0, "excess_pp": 6.0, "window_from": "2026-12-18", "window_to": "2027-03-19"},
            },
            "by_expiry": [
                {
                    "expiry": "2026-12-18",
                    "days": 14,
                    "n_quoted_call": 20,
                    "n_quoted_put": 20,
                    "pc_volume": 1.25,
                    "atm_call_iv": 20.0,
                    "atm_put_iv": 20.5,
                    "skew_25d_pp": 4.2,
                    "skew_25d_mn": -3.0,
                    "skew_25d_call_mn": 3.0,
                    "n_skew_put": 4,
                    "n_skew_call": 4,
                    "otm_put_iv": None,
                    "n_otm_put": 0,
                    "skew_10pct_pp": 5.1,
                }
            ],
            "all_expiry_scan": [{"expiry": "2026-12-18", "days": 14, "n_quoted_call": 20, "n_quoted_put": 20, "grade": "FULL"}],
        }
        h, blk = ci._render_index_options_section("QQQ", full_opts)
        assert h["etf:option_iv"] == "ok"
        assert h["etf:option_skew"] == "ok"
        assert h["etf:option_oi"] == "unavailable"
        assert h["etf:option_quote_freshness"] == "not_applicable"
        assert "驼峰" in blk and "交易所模型" in blk and "OI 不可信" in blk

        # Partial / SKEW_ONLY / ATM_ONLY / NONE + backwardation branches
        for grade, needle in (
            ("SKEW_ONLY", "可给 25Δ 偏斜"),
            ("ATM_ONLY", "只有 ATM IV 可用"),
            ("PARTIAL", "降级读数"),
            ("NONE", "IV 与偏斜本次不可用"),
        ):
            opts_g = {
                "source": "yfinance",
                "spot": 500.0,
                "iv_grade": grade,
                "freshness": {"n_fresh": 10, "min_age_days": 0.1},
                "term_structure": {
                    "near_expiry": "2026-12-18", "near_days": 14, "near_atm_iv": 25.0,
                    "far_expiry": "2027-03-19", "far_days": 95, "far_atm_iv": 20.0,
                    "slope_pp": -5.0, "contango": False,
                },
                "by_expiry": [
                    {
                        "expiry": "2026-12-18", "days": 14, "n_quoted_call": 5, "n_quoted_put": 5,
                        "pc_volume": None, "atm_call_iv": None, "atm_put_iv": None,
                        "skew_25d_pp": None, "otm_put_iv": 25.0, "n_otm_put": 2, "skew_10pct_pp": None,
                    }
                ],
            }
            _, blk_g = ci._render_index_options_section("QQQ", opts_g)
            assert needle in blk_g and "倒挂" in blk_g


@pytest.mark.unit
class TestCollectIndexEndToEndAndCli:
    def test_collect_index_end_to_end_and_main_cli(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ci, "EV_DIR", tmp_path)
        monkeypatch.setattr(ci, "_get_router", lambda: object())
        monkeypatch.setattr(ci, "_clean_universe", lambda raw: ["AAPL", "MSFT"])
        monkeypatch.setattr(
            ci,
            "_safe_call",
            lambda name, *a: (
                "ok",
                "Date,Open,High,Low,Close,Volume\n2026-12-01,20000,20100,19900,20050,1000\n2026-12-02,20050,20200,20000,20150,1200\n",
            )
            if name == "get_stock_data"
            else ("ok", "stub ok"),
        )
        monkeypatch.setattr(
            ci,
            "_collect_index_indicators",
            lambda r, tk, d: ({"index:indicator:rsi": "ok"}, "## 2. 指数技术指标\n\nok"),
        )
        monkeypatch.setattr(
            ci,
            "compute_breadth",
            lambda u: {
                "n_valid": 2,
                "n_universe": 2,
                "pct_above_200sma": 100.0,
                "pct_above_50sma": 50.0,
                "pct_up_20d": 100.0,
                "pct_up_60d": 100.0,
                "pct_up_120d": 100.0,
                "median_ret20": 5.0,
                "equal_weight_ret20": 5.0,
                "median_ret60": 10.0,
                "equal_weight_ret60": 10.0,
                "dispersion_ret20": 1.0,
                "candidates": [
                    {"ticker": "AAPL", "last": 200.0, "ret20": 6.0, "ret60": 12.0, "ret120": 20.0, "above_200": True, "above_50": True},
                    {"ticker": "MSFT", "last": 400.0, "ret20": 4.0, "ret60": 8.0, "ret120": 15.0, "above_200": True, "above_50": False},
                ],
            },
        )
        monkeypatch.setattr(
            ci,
            "fetch_universe_infos",
            lambda u: {
                "AAPL": {"_name": "Apple", "marketCap": 3e12, "trailingPE": 30.0, "forwardPE": 25.0, "priceToBook": 40.0, "priceToSalesTrailing12Months": 8.0, "sector": "Tech", "dividendYield": 0.5},
                "MSFT": {"_name": "Microsoft", "marketCap": 3e12, "trailingPE": 30.0, "forwardPE": 25.0, "priceToBook": 12.0, "priceToSalesTrailing12Months": 10.0, "sector": "Tech", "dividendYield": 0.7},
            },
        )
        monkeypatch.setattr(ci, "fetch_top_holdings", lambda: [{"symbol": "AAPL", "name": "Apple", "weight_pct": 9.0}])
        monkeypatch.setattr(
            ci,
            "fetch_insiders",
            lambda syms, router: [{"ticker": "AAPL", "buy_shares": 10, "buy_value": 2000.0, "sell_shares": 20, "sell_value": 4000.0}],
        )
        monkeypatch.setattr(ci, "_collect_index_news_and_social", lambda *a: ({"index:get_news": "ok"}, ["## 7. 指数相关新闻\n\nok"]))
        monkeypatch.setattr(ci, "_collect_index_prediction_and_macro", lambda *a: ({"macro:vix": "ok"}, ["## 10. 预测市场\n\nok"]))
        monkeypatch.setattr(ci, "_collect_index_vol_proxies_section", lambda *a: ({"vol_proxies": "ok"}, "## 12. 波动率\n\nok"))
        monkeypatch.setattr(ci, "fetch_option_structure", lambda *a, **k: {"error": "off-hours"})
        monkeypatch.setattr(ci, "_collect_index_cross_asset_section", lambda *a: ({"cross_asset:crude": "ok"}, "## 14. 跨资产\n\nok", {}))

        res = ci.collect_index("2026-12-02", 365, True, True, 2, "NDX")
        assert res["md"].exists() and res["json"].exists()
        payload = json.loads(res["json"].read_text(encoding="utf-8"))
        assert payload["ticker"] == "NDX"
        assert payload["valuation"]["agg_pe"] == 30.0

        # main() guard refusal -> rc=2; success -> rc=0; exception -> rc=1
        monkeypatch.setattr(ci, "date_caliber_guard", lambda d, allow: False)
        assert ci.main(["--date", "2026-11-01"]) == 2

        monkeypatch.setattr(ci, "date_caliber_guard", lambda d, allow: True)
        monkeypatch.setattr(ci, "today_eastern", lambda: "2026-12-02")
        assert ci.main(["--index", "NDX", "--no-news", "--no-social"]) == 0

        monkeypatch.setattr(ci, "collect_index", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
        assert ci.main(["--date", "2026-12-02", "--allow-stale-date"]) == 1
