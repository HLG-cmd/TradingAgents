"""Comprehensive offline unit tests for wb_analysis/index_options.py."""

from __future__ import annotations

import datetime as dt
import math
from types import SimpleNamespace

import pandas as pd
import pytest

from wb_analysis import _clock, index_math as im, index_options as io_mod


def _make_bsm_chain(
    spot: float,
    days: int,
    rate: float = 0.04,
    div_yield: float = 0.005,
    call_iv: float = 0.22,
    put_iv_atm: float = 0.23,
    put_skew_add: float = 0.06,
    oi_scale: int = 2000,
    vol_scale: int = 500,
    age_hours: float = 1.0,
):
    """Build a realistic BSM-priced option chain DataFrame pair (calls, puts)."""
    t = days / 365.0
    now_utc = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=age_hours)
    strikes = [round(spot * (0.85 + 0.01 * i), 2) for i in range(31)]
    calls, puts = [], []
    for k in strikes:
        c_vol = call_iv
        p_vol = put_iv_atm + (put_skew_add if k < spot else 0.0)
        cp = im._bs_price(spot, k, t, c_vol, rate, div_yield, True)
        pp = im._bs_price(spot, k, t, p_vol, rate, div_yield, False)
        if cp > 0.02:
            calls.append({
                "strike": k,
                "bid": round(cp * 0.98, 4),
                "ask": round(cp * 1.02, 4),
                "volume": vol_scale,
                "openInterest": oi_scale,
                "lastTradeDate": now_utc,
            })
        if pp > 0.02:
            puts.append({
                "strike": k,
                "bid": round(pp * 0.98, 4),
                "ask": round(pp * 1.02, 4),
                "volume": vol_scale,
                "openInterest": oi_scale,
                "lastTradeDate": now_utc,
            })
    return SimpleNamespace(calls=pd.DataFrame(calls), puts=pd.DataFrame(puts))


@pytest.mark.unit
class TestProbeFreshnessAndDivYield:
    def test_probe_option_freshness_fresh_and_stale(self, monkeypatch):
        today = dt.date(2026, 12, 4)
        exp1 = (today + dt.timedelta(days=14)).isoformat()
        exp_past = (today - dt.timedelta(days=1)).isoformat()

        class _FakeTicker:
            options = [exp_past, exp1]

            def option_chain(self, exp):
                return _make_bsm_chain(100.0, 14, age_hours=2.0)

        import yfinance as yf

        monkeypatch.setattr(yf, "Ticker", lambda sym: _FakeTicker())
        monkeypatch.setattr(io_mod, "market_date", lambda: today)
        monkeypatch.setattr(
            io_mod._clock,
            "now",
            lambda tz=None: dt.datetime(2026, 12, 4, 11, 0, tzinfo=_clock.MARKET_TZ),
        )
        res = io_mod.probe_option_freshness("QQQ")
        assert res["in_session"] is True
        assert res["expiries_checked"] == 1
        assert res["n_fresh"] > 0
        assert res["stale"] is False

        # Now after-hours with stale 15-day quotes
        class _StaleTicker:
            options = [exp1]

            def option_chain(self, exp):
                return _make_bsm_chain(100.0, 14, age_hours=24 * 15)

        monkeypatch.setattr(yf, "Ticker", lambda sym: _StaleTicker())
        monkeypatch.setattr(
            io_mod._clock,
            "now",
            lambda tz=None: dt.datetime(2026, 12, 4, 18, 0, tzinfo=_clock.MARKET_TZ),
        )
        res2 = io_mod.probe_option_freshness("QQQ")
        assert res2["in_session"] is False
        assert res2["stale"] is True
        assert "盘后" in res2["session_note"]

    def test_estimate_div_yield_known_parity_and_fallback(self):
        today = dt.date(2026, 12, 4)
        exp = (today + dt.timedelta(days=180)).isoformat()

        q_known, note_k = io_mod._estimate_div_yield(None, [exp], today, 100.0, 0.04, 0.012)
        assert q_known == pytest.approx(0.012)
        assert "成分股聚合加权" in note_k

        chain = _make_bsm_chain(
            100.0, 180, rate=0.04, div_yield=0.015, call_iv=0.22, put_iv_atm=0.22, put_skew_add=0.0
        )
        fake_t = SimpleNamespace(option_chain=lambda e: chain)
        q_par, note_p = io_mod._estimate_div_yield(fake_t, [exp], today, 100.0, 0.04, None)
        assert math.isclose(q_par, 0.015, abs_tol=0.004)
        assert "put-call parity" in note_p

        bad_t = SimpleNamespace(option_chain=lambda e: (_ for _ in ()).throw(RuntimeError("fail")))
        q_fb, note_fb = io_mod._estimate_div_yield(bad_t, [exp], today, 100.0, 0.04, None)
        assert q_fb == pytest.approx(0.006)
        assert "兜底值" in note_fb


@pytest.mark.unit
class TestFetchOptionStructureEndToEnd:
    def test_full_bsm_multi_expiry_structure_and_term_structure(self, monkeypatch):
        today = dt.date(2026, 12, 4)
        e14 = (today + dt.timedelta(days=14)).isoformat()
        e35 = (today + dt.timedelta(days=35)).isoformat()
        e95 = (today + dt.timedelta(days=95)).isoformat()
        chains = {
            e14: _make_bsm_chain(100.0, 14, call_iv=0.20, put_iv_atm=0.21, put_skew_add=0.07),
            e35: _make_bsm_chain(100.0, 35, call_iv=0.28, put_iv_atm=0.29, put_skew_add=0.05),
            e95: _make_bsm_chain(100.0, 95, call_iv=0.24, put_iv_atm=0.25, put_skew_add=0.03),
        }

        class _FakeTicker:
            options = [e14, e35, e95]
            fast_info = {"lastPrice": 100.0}

            def option_chain(self, exp):
                return chains[exp]

        class _TnxTicker:
            def history(self, period="5d"):
                return pd.DataFrame({"Close": [4.25]})

        import yfinance as yf

        monkeypatch.setattr(yf, "Ticker", lambda sym: _TnxTicker() if sym == "^TNX" else _FakeTicker())
        monkeypatch.setattr(io_mod, "_should_use_cboe_source", lambda: (False, "盘中实时"))
        monkeypatch.setattr(io_mod, "market_date", lambda: today)

        res = io_mod.fetch_option_structure("QQQ", known_div_yield=0.005)
        assert "error" not in res
        assert res["source"] == "yfinance"
        assert res["iv_available"] is True
        assert res["iv_grade"] == "FULL"
        assert res["skew_available"] is True
        assert res["n_expiries_scanned"] == 3
        assert res["term_structure"] is not None
        assert res["term_structure"]["hump"] is not None  # 35d IV=28.5 > 14d & 95d by >3pp
        assert res["oi_walls"] is not None
        assert res["oi_note"] is None

    def test_oi_unreliable_and_far_expiry_fallback(self, monkeypatch):
        today = dt.date(2026, 12, 4)
        e180 = (today + dt.timedelta(days=180)).isoformat()
        chain = _make_bsm_chain(100.0, 180, oi_scale=1, vol_scale=1000)

        class _FakeTicker:
            options = [e180]
            fast_info = {}

            def history(self, period="5d"):
                return pd.DataFrame({"Close": [100.0]})

            def option_chain(self, exp):
                return chain

        import yfinance as yf

        monkeypatch.setattr(yf, "Ticker", lambda sym: _FakeTicker())
        monkeypatch.setattr(io_mod, "_should_use_cboe_source", lambda: (False, "盘中"))
        monkeypatch.setattr(io_mod, "market_date", lambda: today)

        res = io_mod.fetch_option_structure("QQQ", known_div_yield=0.005)
        assert res["used_fallback"] is True
        assert res["fallback_note"] is not None
        assert res["oi_note"] is not None
        assert all(r["pc_oi"] is None for r in res["by_expiry"])

    def test_cboe_fallback_failure_and_no_options_error(self, monkeypatch):
        import yfinance as yf

        import wb_analysis._option_source as os_mod

        monkeypatch.setattr(io_mod, "_should_use_cboe_source", lambda: (True, "盘后切 CBOE"))
        monkeypatch.setattr(os_mod, "fetch_chain", lambda sym: (_ for _ in ()).throw(RuntimeError("403")))
        monkeypatch.setattr(yf, "Ticker", lambda sym: SimpleNamespace(options=[]))
        res = io_mod.fetch_option_structure("NOOPT")
        assert res == {"error": "无期权链数据"}


@pytest.mark.unit
class TestVolatilityAndCrossAssetProxies:
    def test_fetch_volatility_proxies_with_1y_percentile_and_1m_backfill(self, monkeypatch):
        idx_1y = pd.date_range("2025-12-01", periods=250, freq="B")
        # Stop 1 day before ref_date="2026-12-03" to exercise agg_1m_daily missing-row fill
        vix_df = pd.DataFrame(
            {"Open": 18.0, "High": 20.0, "Low": 17.0, "Close": [15.0 + (i % 10) for i in range(250)], "Volume": 0},
            index=idx_1y,
        )
        tnx_df = pd.DataFrame(
            {"Open": [4.1, 4.2], "High": [4.2, 4.35], "Low": [4.0, 4.15], "Close": [4.15, 4.30], "Volume": [0, 0]},
            index=pd.DatetimeIndex(["2026-12-01", "2026-12-02"]),
        )

        class _FakeTicker:
            def __init__(self, sym):
                self.sym = sym

            def history(self, period="8d"):
                if self.sym in ("^VIX", "^VXN"):
                    return vix_df
                if self.sym == "^TNX":
                    return tnx_df
                return pd.DataFrame()

        import yfinance as yf

        import tradingagents.dataflows.nan_daily_fix as ndf

        monkeypatch.setattr(yf, "Ticker", lambda sym: _FakeTicker(sym))
        monkeypatch.setattr(ndf, "patch_nan_ohlcv", lambda df, tk: (df, []))
        monkeypatch.setattr(
            ndf,
            "agg_1m_daily",
            lambda tk, ref: {"Open": 4.25, "High": 4.40, "Low": 4.20, "Close": 4.35, "Volume": 0}
            if tk == "^TNX"
            else None,
        )

        res = io_mod.fetch_volatility_proxies(as_of="2026-12-04", days=5, ref_date="2026-12-03")
        by_tk = {p["ticker"]: p for p in res["proxies"]}
        assert "^VIX" in by_tk and by_tk["^VIX"].get("pct_1y") is not None
        assert "^TNX" in by_tk and by_tk["^TNX"]["last_date"] == "2026-12-03"
        assert any(b.get("range_bp") is not None for b in by_tk["^TNX"]["bars"])
        assert any("1 分钟 bar 聚合补入" in n for n in res["notes"])

    def test_fetch_cross_asset_proxies_group_statuses(self, monkeypatch):
        df_fresh = pd.DataFrame(
            {
                "Open": [100.0, 102.0],
                "High": [105.0, 106.0],
                "Low": [99.0, 101.0],
                "Close": [102.0, 104.0],
                "Volume": [1000, 1200],
            },
            index=pd.DatetimeIndex(["2026-12-03", "2026-12-04"]),
        )
        df_stale = pd.DataFrame(
            {"Open": [70.0], "High": [72.0], "Low": [69.0], "Close": [71.0], "Volume": [500]},
            index=pd.DatetimeIndex(["2026-12-01"]),
        )

        class _FakeTicker:
            def __init__(self, sym):
                self.sym = sym

            def history(self, period="8d"):
                if self.sym == "NQ=F":
                    return df_fresh
                if self.sym in ("CL=F", "BZ=F"):
                    return df_stale
                return pd.DataFrame()

        import yfinance as yf

        import tradingagents.dataflows.nan_daily_fix as ndf

        monkeypatch.setattr(yf, "Ticker", lambda sym: _FakeTicker(sym))
        monkeypatch.setattr(ndf, "patch_nan_ohlcv", lambda df, tk: (df, []))
        monkeypatch.setattr(ndf, "agg_1m_daily", lambda tk, ref: None)

        res = io_mod.fetch_cross_asset_proxies(as_of="2026-12-04", ref_date="2026-12-03", days=5)
        gs = res["group_status"]
        assert gs["cross_asset:nq_futures"]["status"] == "ok"
        assert gs["cross_asset:crude"]["status"] == "stale"
        assert gs["cross_asset:treasury"]["status"] == "unavailable"
        nq = next(p for p in res["proxies"] if p["ticker"] == "NQ=F")
        assert len(nq["partial_bars"]) == 1  # 2026-12-04 > ref_date 2026-12-03
