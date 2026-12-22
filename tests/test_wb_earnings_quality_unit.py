"""Offline unit tests for wb_analysis/_verify_earnings_quality.py (metrics, verdicts, CLI, sidecars)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from wb_analysis import _verify_earnings_quality as veq


def _mk_inc(
    rev: float = 1000.0,
    oi: float = 300.0,
    pre: float = 300.0,
    tax: float = 60.0,
    ni: float = 240.0,
    gain: float = 0.0,
    prev_pre: float = 250.0,
    prev_tax: float = 50.0,
) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "2025-12-31": [rev, oi, pre, tax, ni, gain],
            "2024-12-31": [900.0, 250.0, prev_pre, prev_tax, prev_pre - prev_tax, 0.0],
        },
        index=[
            "Total Revenue",
            "Operating Income",
            "Pretax Income",
            "Tax Provision",
            "Net Income",
            "Gain On Sale Of Security",
        ],
    )


def _mk_cf(sbc: float = 20.0, ocf: float = 260.0, capex: float = -40.0) -> pd.DataFrame:
    return pd.DataFrame(
        {"2025-12-31": [sbc, ocf, capex]},
        index=["Stock Based Compensation", "Operating Cash Flow", "Capital Expenditure"],
    )


def _mk_q(rev_q=250.0, ni_q=60.0, gain_q=0.0) -> pd.DataFrame:
    cols = ["2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"]
    return pd.DataFrame(
        {c: [rev_q, ni_q, gain_q] for c in cols},
        index=["Total Revenue", "Net Income", "Gain On Sale Of Security"],
    )


@pytest.mark.unit
class TestAnalyzeOneAndVerdicts:
    def test_clean_company_passes_all_gates(self, monkeypatch):
        fake = SimpleNamespace(
            income_stmt=_mk_inc(),
            cashflow=_mk_cf(),
            info={"marketCap": 4800.0},
            quarterly_income_stmt=_mk_q(rev_q=250.0, ni_q=60.0, gain_q=1.0),
        )
        monkeypatch.setattr(veq.yf, "Ticker", lambda tk: fake)
        rec = veq.analyze_one("CLEAN")
        assert rec["ok"] is True
        assert rec["reasons"] == []
        assert rec["warns"] == []
        assert rec["pe_rep"] == pytest.approx(20.0)
        assert rec["pe_ttm"] == pytest.approx(20.0)
        assert rec["gain_src"] == "TTM(4Q)"

    def test_negative_tax_and_pe_divergence_fail_q3_q4(self, monkeypatch):
        # DUOL-like: pretax 100, tax -127, ni 227; prior years normal ~20% ETR
        inc = pd.DataFrame(
            {
                "2025-12-31": [500.0, 90.0, 100.0, -127.0, 227.0, 0.0],
                "2024-12-31": [400.0, 80.0, 100.0, 20.0, 80.0, 0.0],
                "2023-12-31": [300.0, 60.0, 100.0, 22.0, 78.0, 0.0],
            },
            index=[
                "Total Revenue",
                "Operating Income",
                "Pretax Income",
                "Tax Provision",
                "Net Income",
                "Gain On Sale Of Security",
            ],
        )
        fake = SimpleNamespace(
            income_stmt=inc,
            cashflow=_mk_cf(),
            info={"marketCap": 3600.0},
            quarterly_income_stmt=_mk_q(rev_q=125.0, ni_q=55.0, gain_q=0.0),
        )
        monkeypatch.setattr(veq.yf, "Ticker", lambda tk: fake)
        rec = veq.analyze_one("DUOLX")
        assert rec["ok"] is False
        assert any("一次性税收收益" in r for r in rec["reasons"])
        assert any("正常化PE偏离" in r for r in rec["reasons"])

    def test_goog_like_ttm_unrealized_gain_fails_q5(self, monkeypatch):
        fake = SimpleNamespace(
            income_stmt=_mk_inc(gain=10.0),
            cashflow=_mk_cf(),
            info={"marketCap": 4800.0},
            quarterly_income_stmt=_mk_q(rev_q=250.0, ni_q=60.0, gain_q=35.0),
        )
        monkeypatch.setattr(veq.yf, "Ticker", lambda tk: fake)
        rec = veq.analyze_one("GOOGX")
        assert rec["ok"] is False
        assert any("非经营/非常规收益" in r for r in rec["reasons"])
        assert rec["pe_ex_gain"] == pytest.approx(4800.0 / (240.0 - 140.0))

    def test_unreconciled_quarterly_falls_back_to_fy_and_soft_warns(self, monkeypatch):
        # Quarterly single-quarter rev 800 > 50% of annual 1000 -> unreliable -> fallback to FY gain 15% (WARN)
        fake = SimpleNamespace(
            income_stmt=_mk_inc(rev=1000.0, oi=100.0, ni=240.0, gain=36.0),
            cashflow=_mk_cf(sbc=120.0, ocf=180.0, capex=-40.0),
            info={"marketCap": 4800.0},
            quarterly_income_stmt=_mk_q(rev_q=800.0, ni_q=60.0, gain_q=40.0),
        )
        monkeypatch.setattr(veq.yf, "Ticker", lambda tk: fake)
        rec = veq.analyze_one("SKHYX")
        assert rec["ok"] is True
        assert rec["gain_src"] == "FY"
        assert any("经营利润率" in w for w in rec["warns"])
        assert any("SBC/经营利润" in w for w in rec["warns"])
        assert any("市值/(FCF−SBC)" in w for w in rec["warns"])
        assert any("非经营/非常规收益" in w for w in rec["warns"])

    def test_fetch_error_returns_ok_false_without_raising(self, monkeypatch):
        monkeypatch.setattr(veq.yf, "Ticker", lambda tk: (_ for _ in ()).throw(RuntimeError("boom")))
        rec = veq.analyze_one("FAILX")
        assert rec["ok"] is False
        assert "RuntimeError" in rec["note"]

    def test_fmt_pe_flags_cross_currency_caliber_mismatch(self):
        assert veq._fmt_pe(None) == "—"
        assert veq._fmt_pe(25.4) == "25.4x"
        assert veq._fmt_pe(0.0074) == "⚠口径异常"
        assert veq._fmt_pe(2000.0) == "⚠口径异常"
        assert veq._pe_bad(20.0, 0.0074) is True
        assert veq._pe_bad(20.0, 45.0, None) is False


@pytest.mark.unit
class TestCliAndSidecars:
    def test_main_from_radar_writes_sidecar_and_exits_2_on_fail(
        self, tmp_path, monkeypatch, capsys
    ):
        ev = tmp_path / "wb_analysis" / "evidence"
        ev.mkdir(parents=True)
        monkeypatch.setattr(veq, "ROOT", tmp_path)

        radar = tmp_path / "radar.csv"
        radar.write_text("Ticker,综合量化分\nBAD,90\nGOOD,80\nSKIP,70\n", encoding="utf-8")

        def _fake_analyze(tk, tol=veq.PE_TOLERANCE):
            if tk == "BAD":
                return {
                    "ticker": "BAD",
                    "ok": False,
                    "reasons": ["一次性税收收益占净利 56%"],
                    "warns": [],
                    "etr": -1.2,
                    "tax_share": 0.56,
                    "gain_ni_share": 0.0,
                    "gain_src": "FY",
                    "pe_rep": 0.008,  # triggers cross-currency caliber warning
                    "pe_ttm": None,
                    "pe_ex_gain": None,
                    "pe_norm": None,
                    "oi_margin": 0.2,
                    "sbc_oi": 0.1,
                    "mc_fcf_sbc": 25.0,
                }
            return {
                "ticker": tk,
                "ok": True,
                "reasons": [],
                "warns": ["经营利润率 10.0%"],
                "etr": 0.2,
                "tax_share": None,
                "gain_ni_share": 0.02,
                "gain_src": "TTM(4Q)",
                "pe_rep": 22.0,
                "pe_ttm": 21.0,
                "pe_ex_gain": 21.5,
                "pe_norm": 22.5,
                "oi_margin": 0.10,
                "sbc_oi": 0.1,
                "mc_fcf_sbc": 30.0,
            }

        monkeypatch.setattr(veq, "analyze_one", _fake_analyze)
        rc = veq.main(
            ["--from-radar", str(radar), "--top", "2", "--as-of", "2026-12-01", "--exit-on-fail"]
        )
        assert rc == 2
        out = capsys.readouterr().out
        assert "FAIL 清单" in out
        assert "不同币种" in out

        bad_sc = json.loads((ev / "BAD_2026-12-01.earnings.json").read_text(encoding="utf-8"))
        assert bad_sc["status"] == "FAIL"
        assert bad_sc["pe_caliber_warn"] is True
        good_sc = json.loads((ev / "GOOD_2026-12-01.earnings.json").read_text(encoding="utf-8"))
        assert good_sc["status"] == "WARN"
        assert not (ev / "SKIP_2026-12-01.earnings.json").exists()

    def test_main_error_paths_return_1(self, tmp_path):
        assert veq.main([]) == 1
        assert veq.main(["--from-radar", str(tmp_path / "missing.csv")]) == 1
