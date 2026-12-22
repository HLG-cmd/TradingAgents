"""Comprehensive offline unit tests for quant backtest and screener pipelines."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant import (
    factor_backtest as fb,
    fundamental_backtest as fbt,
    screener_engine as se,
    smart_screener as ss,
)


def _synthetic_price_panel(n_days: int = 460, n_tickers: int = 12):
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rng = np.random.default_rng(42)
    closes, vols = {}, {}
    for i in range(n_tickers):
        tk = f"TK{i:02d}"
        drift = 0.0002 * (i + 1)
        rets = drift + rng.normal(0, 0.012, size=n_days)
        closes[tk] = 100.0 * np.cumprod(1.0 + rets)
        vols[tk] = rng.integers(100_000, 500_000, size=n_days)
    return pd.DataFrame(closes, index=dates), pd.DataFrame(vols, index=dates)


@pytest.mark.unit
class TestFundamentalBacktestPipeline:
    def test_load_facts_raw_factors_and_main_end_to_end_with_watch_and_spread(self, tmp_path, capsys, monkeypatch):
        C, _ = _synthetic_price_panel(n_days=760, n_tickers=12)
        tickers = list(C.columns)
        sector_map = {tk: ("Tech" if i < 6 else "Health") for i, tk in enumerate(tickers)}

        monkeypatch.setattr(fbt, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(fbt, "get_latest_nasdaq_100", lambda: tickers)
        monkeypatch.setattr(fbt, "get_nasdaq100_sectors", lambda: sector_map)
        monkeypatch.setattr(fbt, "load_prices", lambda pool, as_of: (C, []))

        def _fake_fetch_facts(tk):
            if tk == "TK11":
                raise RuntimeError("sec 404")
            return {"tk": tk}

        monkeypatch.setattr(fbt, "fetch_facts", _fake_fetch_facts)
        monkeypatch.setattr(
            fbt,
            "get_point_in_time",
            lambda tk, as_of, fact: {
                "net_income": 1e9 * (1 + int(tk[2:]) * 0.1),
                "shares": 1e8,
                "equity": 5e9,
                "roe": 0.10 + int(tk[2:]) * 0.02,
                "margin": 0.15 + int(tk[2:]) * 0.01,
                "revenue_growth": 0.05 + int(tk[2:]) * 0.02,
                "revenue_cagr_3y": 0.08 + int(tk[2:]) * 0.01,
            },
        )
        monkeypatch.setattr(
            fbt,
            "cumulative_split_factor",
            lambda tk, as_of: (_ for _ in ()).throw(RuntimeError("split fail")) if tk == "TK00" else 1.0,
        )

        # Explicitly exercise load_facts error path & raw_factors_at
        facts, ffailed = fbt.load_facts(["TK01", "TK11"])
        assert "TK01" in facts and len(ffailed) == 1

        # Patch cumulative_split_factor back to clean after testing failure in warmup
        calls = {"n": 0}

        def _split_once_fail(tk, as_of):
            calls["n"] += 1
            if tk == "TK00" and calls["n"] == 1:
                raise RuntimeError("split fail")
            return 1.0

        monkeypatch.setattr(fbt, "cumulative_split_factor", _split_once_fail)

        rc = fbt.main(["--pool", "nasdaq", "--forward", "21", "--rebalance", "1", "--neutral", "--watch", "--recent", "6"])
        assert rc in (0, 2)
        out = capsys.readouterr().out
        # Regression check for the fixed `{prefix}_SP_composite` bug
        assert "综合分分组价差（高20% − 低20%）" in out
        assert "行业中性化前后对照" in out
        assert "逐年 IC" in out
        assert list((tmp_path / "reports" / "_datasets").glob("fundamental_backtest_*.csv"))

    def test_main_returns_1_on_insufficient_samples_and_overlap_warnings(self, tmp_path, capsys, monkeypatch):
        C, _ = _synthetic_price_panel(n_days=220, n_tickers=12)
        monkeypatch.setattr(fbt, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(fbt, "get_latest_nasdaq_100", lambda: list(C.columns))
        monkeypatch.setattr(fbt, "load_prices", lambda pool, as_of: (C, []))
        monkeypatch.setattr(fbt, "load_facts", lambda cols: ({}, []))
        monkeypatch.setattr(fbt, "cumulative_split_factor", lambda tk, as_of: 1.0)
        assert fbt.main(["--forward", "60", "--start", "2099-01"]) == 1
        assert "样本不足" in capsys.readouterr().out

        fbt._print_overlap_warning(n_periods=5, forward=252, rebalance=1)
        w = capsys.readouterr().out
        assert "重叠" in w and "统计上无法得出任何结论" in w


@pytest.mark.unit
class TestFactorBacktestPipeline:
    def test_load_panel_factors_at_main_and_watch_report_persistence(self, tmp_path, capsys, monkeypatch):
        C, V = _synthetic_price_panel(n_days=780, n_tickers=12)
        tickers = list(C.columns)

        # Test load_panel with mocked price_history.load_prices_long
        import quant.price_history as ph

        def _fake_long(tk):
            if tk == "BAD":
                raise RuntimeError("down")
            if tk == "EMPTY":
                return pd.DataFrame()
            return pd.DataFrame({"Date": C.index, "Close": C[tk].values, "Volume": V[tk].values})

        monkeypatch.setattr(ph, "load_prices_long", _fake_long)
        c_df, v_df, dropped = fb.load_panel(["TK00", "BAD", "EMPTY"], "2026-12-01")
        assert "TK00" in c_df.columns and "TK00" in v_df.columns
        assert len(dropped) == 2

        # factors_at produces full metrics when len >= 210, handles empty V
        fac = fb.factors_at(C, V, 300)
        assert {"mom20", "mom60", "rsi", "is_bull", "vol_ratio"} <= set(fac.columns)
        fac_novol = fb.factors_at(C, pd.DataFrame(), 300)
        assert fac_novol["vol_ratio"].isna().all()

        # Full main() with --watch writes CSV and history file
        monkeypatch.setattr(fb, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(fb, "NASDAQ_100", tickers)
        monkeypatch.setattr(fb, "load_panel", lambda tks, d: (C, V, [("DEL", "空")]))
        rc = fb.main(["--forward", "21", "--watch", "--recent", "6"])
        assert rc in (0, 2)
        out = capsys.readouterr().out
        assert "单因子 IC" in out and "监测模式" in out
        hist = tmp_path / "reports" / "_datasets" / fb.HISTORY_NAME
        assert hist.exists()

        # Re-running watch_report merges/deduplicates existing history & triggers strong flip alert
        n_rows = 24
        dates = [f"2024-{(i % 12) + 1:02d}-28" for i in range(n_rows)]
        R_flip = pd.DataFrame({
            "date": dates,
            "IC_mom60": [0.15 + (i % 3) * 0.01 for i in range(18)] + [-0.15 - (i % 3) * 0.01 for i in range(6)],
            "IC_is_bull": [0.05] * n_rows,
            "IC_trend_score": [0.02 + (i % 2) * 0.01 for i in range(18)] + [-0.02] * 6,
        })
        alerts = fb.watch_report(R_flip, recent_n=6, history_path=hist)
        assert alerts >= 1
        assert "显著翻转" in capsys.readouterr().out

        # Short frame skips watch
        assert fb.watch_report(R_flip.iloc[:8], recent_n=6, history_path=hist) == 0


@pytest.mark.unit
class TestSmartScreenerAndScreenerEngineFullPath:
    def _sample_df(self):
        return pd.DataFrame({
            "Ticker": ["NVDA", "AAPL"],
            "Price": [130.0, 220.0],
            "综合量化分": [92.0, 86.0],
            "quality_score": [90.0, 88.0],
            "val_score": [70.0, 75.0],
            "growth_score": [95.0, 80.0],
            "trend_score": [88.0, 82.0],
            "PE": ["35.0", "30.0"],
            "ROE%": ["45.0%", "35.0%"],
            "净利率%": ["30.0%", "25.0%"],
            "营收增速%": ["40.0%", "15.0%"],
            "60日涨幅%": [22.0, 12.0],
        })

    def test_smart_screener_full_agent_flow_and_markdown_report(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "PROJECT_ROOT", tmp_path)
        df = self._sample_df()
        failed = [{"ticker": f"BAD{i}", "reason": "空"} for i in range(10)]
        monkeypatch.setattr(
            ss,
            "run_quant_screening",
            lambda *a, **k: {"top_df": df, "full_df": df, "failed_records": failed},
        )
        monkeypatch.setattr(ss, "export_radar_csv", lambda d, p: p)

        class _FakeGraph:
            def __init__(self, debug=False, config=None):
                self.config = config

            def propagate(self, ticker, trade_date):
                if ticker == "AAPL":
                    raise RuntimeError("llm timeout")
                return (
                    {
                        "final_trade_decision": "Strong Buy on AI moat",
                        "trader_investment_plan": "Scale in 50%",
                        "investment_plan": "Bull wins debate",
                    },
                    "BUY",
                )

        monkeypatch.setattr(ss, "TradingAgentsGraph", _FakeGraph)
        ss.main(["--tickers", "NVDA,AAPL", "--top", "2", "--rounds", "2", "--provider", "deepseek"])

        mds = list((tmp_path / "reports" / "_other").glob("screener_custom_*.md"))
        assert len(mds) == 1
        txt = mds[0].read_text(encoding="utf-8")
        assert "NVDA" in txt and "BUY" in txt and "ERR" in txt and "异常/剔除标的清单" in txt

    def test_smart_screener_empty_tickers_and_empty_screening_exit_cleanly(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ss, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(ss.questionary, "text", lambda *a, **k: SimpleNamespace(ask=lambda: ""))
        ss.main(["--pool", "custom"])

        monkeypatch.setattr(ss, "run_quant_screening", lambda *a, **k: {"top_df": pd.DataFrame(), "full_df": pd.DataFrame()})
        ss.main(["--tickers", "NVDA", "--skip-agent"])

    def test_screener_engine_full_uncached_retry_and_cache_hit_path(self, tmp_path, monkeypatch):
        dates = pd.bdate_range("2025-01-02", periods=260)
        good_df = pd.DataFrame(
            {
                "Date": dates,
                "Open": np.linspace(100, 150, 260),
                "High": np.linspace(102, 152, 260),
                "Low": np.linspace(98, 148, 260),
                "Close": np.linspace(100, 150, 260),
                "Volume": np.full(260, 1_000_000.0),
            }
        )
        short_df = good_df.iloc[:10].copy()

        attempts = {"FLAKY": 0}

        def _fake_price(tk, today):
            if tk == "FLAKY":
                attempts["FLAKY"] += 1
                if attempts["FLAKY"] == 1:
                    return tk, None, "transient 429"
                return tk, good_df, None
            if tk == "SHORT":
                return tk, short_df, None
            if tk == "DEAD":
                return tk, None, "delisted"
            return tk, good_df, None

        def _fake_fund(tk):
            return tk, {"pe": 20.0 if tk != "FLAKY" else -5.0, "roe": 0.25, "margin": 0.20, "rev_growth": 0.18, "debt_to_equity": 40.0}, None

        monkeypatch.setattr(se, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(se, "_fetch_price", _fake_price)
        monkeypatch.setattr(se, "_fetch_fundamental", _fake_fund)

        # Empty input
        assert se.run_quant_screening([]).empty

        # Fresh run exercises retry recovery, short-bars rejection, display formatting, and cache write
        res = se.run_quant_screening(["NVDA", "FLAKY", "SHORT", "DEAD"], top_n=2, pool_name="testpool", return_details=True)
        assert isinstance(res, dict)
        assert set(res["full_df"]["Ticker"]) == {"NVDA", "FLAKY"}
        assert res["metadata"]["cached"] is False
        assert res["metadata"]["failed"] == 2
        assert any(r["ticker"] == "SHORT" for r in res["failed_records"])
        assert "亏损/NA" in set(res["full_df"]["PE"])

        # Second call hits intraday cache and recomputes composite with overridden weights
        res2 = se.run_quant_screening(
            ["NVDA", "FLAKY", "SHORT", "DEAD"],
            top_n=2,
            pool_name="testpool",
            return_details=True,
            weights={"quality": 0.5, "value": 0.5, "growth": 0.0, "trend": 0.0},
        )
        assert res2["metadata"]["cached"] is True
        assert len(res2["top_df"]) == 2
