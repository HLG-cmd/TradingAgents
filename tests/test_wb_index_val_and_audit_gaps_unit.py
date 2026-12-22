"""Offline unit tests for wb_analysis/index_valuation.py and wb_analysis/_audit_gaps.py."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from wb_analysis import _audit_gaps as ag, index_valuation as iv


@pytest.mark.unit
class TestIndexValuationFetchersAndHelpers:
    def test_select_index_switches_and_falls_back_to_default(self):
        orig = dict(iv._CURRENT)
        try:
            cfg = iv._select_index("SPX")
            assert cfg["index_ticker"] == "^GSPC"
            assert iv.ETF_PROXY == "SPY"
            # Unknown key falls back to NDX default
            cfg_fb = iv._select_index("UNKNOWN")
            assert cfg_fb["index_ticker"] == "^NDX"
            assert iv.ETF_PROXY == "QQQ"
            # _clean_universe uses current dedup_classes when dedup=None
            assert iv._clean_universe(["GOOGL", "GOOG", "AAPL"]) == ["GOOGL", "AAPL"]
        finally:
            iv._select_index("NDX")
            iv._CURRENT.update(orig)

    def test_fetch_universe_infos_and_top_holdings(self, monkeypatch):
        import yfinance as yf

        class _FakeTicker:
            def __init__(self, sym):
                self.sym = sym

            @property
            def info(self):
                if self.sym == "BAD":
                    raise RuntimeError("http 500")
                return {
                    "shortName": f"{self.sym} Corp",
                    "marketCap": 100e9,
                    "trailingPE": 20.0,
                    "revenueGrowth": 0.15,
                    "beta": 1.2,
                }

            @property
            def funds_data(self):
                if self.sym == "ERR":
                    raise RuntimeError("no funds")
                if self.sym == "EMPTY":
                    return SimpleNamespace(top_holdings=pd.DataFrame())
                df = pd.DataFrame(
                    {"Name": ["Apple", "Microsoft"], "Holding Percent": [0.095, 0.088]},
                    index=["AAPL", "MSFT"],
                )
                return SimpleNamespace(top_holdings=df)

        monkeypatch.setattr(yf, "Ticker", lambda sym: _FakeTicker(sym))
        infos = iv.fetch_universe_infos(["AAPL", "BAD"])
        assert infos["AAPL"]["_name"] == "AAPL Corp"
        assert infos["AAPL"]["marketCap"] == 100e9
        assert "RuntimeError" in infos["BAD"]["_error"]

        holdings = iv.fetch_top_holdings("QQQ")
        assert holdings == [
            {"symbol": "AAPL", "name": "Apple", "weight_pct": 9.5},
            {"symbol": "MSFT", "name": "Microsoft", "weight_pct": 8.8},
        ]
        assert iv.fetch_top_holdings("EMPTY") == []
        assert iv.fetch_top_holdings("ERR") == []

    def test_fetch_insiders_parses_purchases_sales_and_errors(self, monkeypatch):
        sample_csv = (
            "0,1000,150000.0,x,Purchase at price 150.00,CEO,Direct,,2026-11-01\n"
            "1,2000,320000.0,x,Sale at price 160.00,CFO,Direct,,2026-11-05\n"
            "malformed line ignored\n"
        )

        def _fake_safe(name, router, method, ticker):
            if ticker == "AAPL":
                return "ok", sample_csv
            if ticker == "BOOM":
                raise RuntimeError("boom")
            return "error", "rate limit"

        monkeypatch.setattr(iv, "_safe_call", _fake_safe)
        res = iv.fetch_insiders(["AAPL", "MSFT", "BOOM"], router=None, workers=2)
        by_tk = {r["ticker"]: r for r in res}
        assert by_tk["AAPL"]["buy_shares"] == 1000
        assert by_tk["AAPL"]["buy_value"] == 150000.0
        assert by_tk["AAPL"]["sell_shares"] == 2000
        assert by_tk["AAPL"]["sell_value"] == 320000.0
        assert by_tk["MSFT"]["status"] == "error"
        assert "BOOM" not in by_tk

    def test_weighted_avg_and_median_with_non_empty_growth_and_zero_weight(self):
        rows = [
            {"marketCap": 0.0, "rev_growth": 0.10, "beta": 1.1},
        ]
        assert iv._weighted_avg(rows, "rev_growth") is None
        assert iv._median_metric(rows, "rev_growth") == 10.0
        assert iv._median_metric(rows, "beta", as_pct=False) == 1.1
        rows2 = [
            {"marketCap": 200.0, "rev_growth": 0.20, "beta": 1.2},
            {"marketCap": 100.0, "rev_growth": 0.05, "beta": 0.9},
        ]
        assert iv._weighted_avg(rows2, "rev_growth") == 15.0
        assert iv._weighted_avg(rows2, "beta", as_pct=False) == 1.1


@pytest.mark.unit
class TestAuditGapsOptionsAndCli:
    def _chain(self, age_days: float, bid: float = 2.0, ask: float = 2.2, iv_val: float = 0.24):
        ts = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=age_days)
        calls = pd.DataFrame([{"strike": 100.0, "bid": bid, "ask": ask, "impliedVolatility": iv_val, "lastTradeDate": ts}])
        puts = pd.DataFrame([{"strike": 90.0, "bid": bid, "ask": ask, "impliedVolatility": iv_val, "lastTradeDate": ts}])
        return SimpleNamespace(calls=calls, puts=puts)

    def test_audit_options_covers_fresh_ok_blocked_stale_noquote_and_exception(self, monkeypatch):
        import yfinance as yf

        # 1. Fresh + evidence has value -> OK
        class _FreshTicker:
            def __init__(self, sym):
                self.sym = sym
                self.options = ["2026-12-31"]

            def history(self, period="3d"):
                if self.sym == "^VXN":
                    return pd.DataFrame({"Close": [18.0, 22.0, 26.0]})
                return pd.DataFrame({"Close": [100.0]})

            def option_chain(self, exp):
                return self._chain_obj

        t_fresh = _FreshTicker("QQQ")
        t_fresh._chain_obj = self._chain(age_days=0.2)
        monkeypatch.setattr(yf, "Ticker", lambda sym: _FreshTicker("^VXN") if sym == "^VXN" else t_fresh)

        md_ok = "## 13. 期权结构\nP/C(OI): 1.2\nATM IV: 24%\n"
        res_ok = ag.audit_options(md_ok)
        assert len(res_ok) == 1
        assert res_ok[0]["verdict"] == "OK"
        assert "VXN" in res_ok[0]["note"]

        # 2. Fresh + evidence blocked + OI flagged -> B + OI A
        md_blocked = "## 13. 期权结构\nIV 与偏斜本次不可用\nOI 口径不可信\n"
        res_b = ag.audit_options(md_blocked)
        assert res_b[0]["verdict"] == "B"
        assert res_b[1]["channel"] == "etf:option_oi" and res_b[1]["verdict"] == "A"

        # 3. Stale quotes -> A (stale timestamp trumps numeric IV)
        t_fresh._chain_obj = self._chain(age_days=14.0)
        res_stale = ag.audit_options(md_blocked)
        assert res_stale[0]["verdict"] == "A"
        assert "最新成交距今" in res_stale[0]["note"]

        # 4. Zero bid/ask -> A (no live two-sided quotes)
        t_fresh._chain_obj = self._chain(age_days=0.2, bid=0.0, ask=0.0)
        res_noq = ag.audit_options(md_blocked)
        assert res_noq[0]["verdict"] == "A"
        assert "bid/ask 为 0" in res_noq[0]["note"]

        # 5. Chain fetch exception -> graceful A
        monkeypatch.setattr(yf, "Ticker", lambda sym: (_ for _ in ()).throw(RuntimeError("yf down")))
        res_err = ag.audit_options(md_ok)
        assert res_err[0]["verdict"] == "A" and "RuntimeError" in res_err[0]["note"]

    def test_main_outputs_json_and_human_summary(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(ag, "EV_DIR", tmp_path)
        (tmp_path / "NDX_2026-12-01.md").write_text(
            "### close_50_sma\n2026-12-01: 20000\n### rsi\n2026-12-01: 55\n### macd\n2026-12-01: 10\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            ag,
            "audit_macro",
            lambda md, d: [{"channel": "macro:vix", "evidence_latest": "18 (2026-12-01)", "upstream_now": "18 (2026-12-01)", "verdict": "OK", "note": "一致。"}],
        )
        monkeypatch.setattr(
            ag,
            "audit_options",
            lambda md: [{"channel": "etf:option_iv", "evidence": "有值", "upstream_now": "20%", "verdict": "B", "note": "阈值过严。"}],
        )

        assert ag.main(["NDX", "2026-12-01", "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert any(r["channel"] == "etf:option_iv" and r["verdict"] == "B" for r in payload)

        assert ag.main(["NDX", "2026-12-01"]) == 0
        txt = capsys.readouterr().out
        assert "数据缺口审计" in txt
        assert "【B】" in txt and "【OK】" in txt

        with pytest.raises(SystemExit):
            ag._load_evidence("MISSING", "2026-12-01")
