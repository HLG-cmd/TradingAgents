"""Offline unit tests for _reports_index, _scorecard, _sec_filings, and _verify_adr_fundamentals."""

from __future__ import annotations

import io
import json
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from quant import edgar_fundamentals as ef
from wb_analysis import (
    _reports_index as ri,
    _scorecard as sc,
    _sec_filings as sf,
    _verify_adr_fundamentals as adr,
)


def _seed_tree(
    root: Path,
    ticker: str,
    stamp: str,
    *,
    data_date: str = "2026-12-10",
    with_run: bool = True,
    with_zip: bool = True,
    with_manifest: bool = False,
    with_decisive_gap: bool = False,
    brief_declares: bool = True,
) -> Path:
    tree = root / "reports" / ticker / f"{ticker}_{stamp}"
    (tree / "2_research").mkdir(parents=True, exist_ok=True)
    (tree / "3_trading").mkdir(parents=True, exist_ok=True)
    (tree / "5_portfolio").mkdir(parents=True, exist_ok=True)
    (tree / "2_research" / "manager.md").write_text("**Recommendation**: Buy\n", encoding="utf-8")
    (tree / "3_trading" / "trader.md").write_text("FINAL TRANSACTION PROPOSAL: **BUY**\n", encoding="utf-8")
    (tree / "5_portfolio" / "decision.md").write_text("**Rating**: Hold\n", encoding="utf-8")
    (tree / "complete_report.md").write_text(
        "SEC EDGAR Nasdaq 官方 自算 FRED Yahoo 独立核验 数据缺失 若涨则买 如果跌则卖\n",
        encoding="utf-8",
    )
    if with_run:
        (tree / "RUN.json").write_text(
            json.dumps({
                "data_date": data_date,
                "ratings": {"research_manager": "Buy", "trader_action": "Buy", "portfolio_manager": "Hold"},
                "notes": "通道 40/43",
            }),
            encoding="utf-8",
        )
    if with_zip:
        gaps_payload = {
            "decisive_count": 1 if with_decisive_gap else 0,
            "gaps": [{"label": "edgar", "kw": ["EDGAR_MISSING"], "decisive": True}] if with_decisive_gap else [],
        }
        brief_txt = "本轮存在 EDGAR_MISSING 缺口" if brief_declares else "一切正常"
        with zipfile.ZipFile(tree / "_source.zip", "w") as z:
            z.writestr(
                f"evidence/{ticker}_{data_date}.md",
                "## 通道健康度\n- 成功: 42 / 43\n  - bars: 250\n2026-12-09 100 105 99 104 1000\n2026-12-10 104 108 103 107 1200\n",
            )
            z.writestr(f"evidence/{ticker}_{data_date}.gaps.json", json.dumps(gaps_payload))
            z.writestr(f"drafts/{ticker}_{data_date}/0_brief.md", brief_txt)
            z.writestr(f"analysis/{ticker}_{data_date}.json", "{}")
    elif with_manifest:
        (tree / "SOURCE_MANIFEST.json").write_text(
            json.dumps({"contents": [f"drafts/{ticker}_{data_date}/0_brief.md", f"analysis/{ticker}_{data_date}.json"]}),
            encoding="utf-8",
        )
    return tree


@pytest.mark.unit
class TestReportsIndexAndScorecard:
    def test_reports_index_scan_write_and_check_cli(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ri, "ROOT", tmp_path)
        monkeypatch.setattr(ri, "REPORTS", tmp_path / "reports")
        monkeypatch.setattr(ri, "EVID", tmp_path / "wb_analysis" / "evidence")
        monkeypatch.setattr(ri, "DRAFTS", tmp_path / "wb_analysis" / "drafts")
        monkeypatch.setattr(ri, "ANALYSIS", tmp_path / "wb_analysis" / "analysis")
        for sub in ("reports", "wb_analysis/evidence", "wb_analysis/drafts", "wb_analysis/analysis"):
            (tmp_path / sub).mkdir(parents=True, exist_ok=True)

        # Clean tree + lightweight manifest tree
        t1 = _seed_tree(tmp_path, "NVDA", "20261210_100000", with_zip=True)
        t2 = _seed_tree(tmp_path, "AAPL", "20261211_100000", with_zip=False, with_manifest=True)
        assert ri.evidence_channels("NVDA", "2026-12-10", t1) == "42/43"
        assert ri.evidence_channels("AAPL", "2026-12-10", t2) == "40/43"

        # Verify read_ratings falls back to _source.zip when sliced files are removed
        (t1 / "5_portfolio" / "decision.md").unlink()
        assert ri.read_ratings(t1)["manager"] == "Buy"

        # Clean check returns 0 and writes INDEX.md
        assert ri.main([]) == 0
        assert (tmp_path / "reports" / "INDEX.md").exists()
        assert ri.main(["--check"]) == 0

        # Inject all hygiene issue types (plus exempt TREASURY non-tree file)
        (tmp_path / "reports" / "stray.txt").write_text("x", encoding="utf-8")
        (tmp_path / "reports" / "NVDA" / "loose.txt").write_text("x", encoding="utf-8")
        (tmp_path / "reports" / "NVDA" / "bad_subdir").mkdir()
        _seed_tree(tmp_path, "OLD", "20261201_090000", with_run=False, with_zip=False)
        (tmp_path / "wb_analysis" / "evidence" / "ORPH_2026-12-09.md").write_text("# o\n", encoding="utf-8")
        (tmp_path / "wb_analysis" / "evidence" / "TREASURY_2026-12-09.md").write_text("# t\n", encoding="utf-8")
        (tmp_path / "wb_analysis" / "evidence" / "NVDA_2026-12-10.pre_fix.md").write_text("# p\n", encoding="utf-8")
        (tmp_path / "wb_analysis" / "drafts" / "DRORPH_2026-12-08").mkdir()

        rows, issues = ri.scan()
        joined = "\n".join(issues)
        assert "[顶层散落]" in joined and "[二级目录散落]" in joined and "[二级非标准目录]" in joined
        assert "[缺草稿]" in joined and "[孤儿证据]" in joined and "[孤儿草稿]" in joined
        assert "[修复前快照]" in joined and "[无运行清单]" in joined
        assert "TREASURY" not in joined
        assert ri.main(["--check"]) == 1

    def test_scorecard_collect_csv_fallback_trend_and_cli(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(sc, "ROOT", tmp_path)
        monkeypatch.setattr(sc, "REPORTS", tmp_path / "reports")
        monkeypatch.setattr(sc, "CSV", tmp_path / "reports" / "QUALITY.csv")
        (tmp_path / "reports").mkdir(parents=True, exist_ok=True)

        assert sc.main([]) == 0
        assert "没有已交付" in capsys.readouterr().out

        _seed_tree(tmp_path, "NVDA", "20261201_100000", data_date="2026-12-01", with_decisive_gap=True, brief_declares=True)
        t2 = _seed_tree(tmp_path, "NVDA", "20261210_100000", data_date="2026-12-10", with_decisive_gap=False)
        assert sc.main([]) == 0
        assert (tmp_path / "reports" / "QUALITY.csv").exists()
        out = capsys.readouterr().out
        assert "同标的逐轮变化" in out and "报告质量记分卡" in out

        # Delete _source.zip on t2 and verify prev_cache backfill in --trend mode
        (t2 / "_source.zip").unlink()
        (t2 / "SOURCE_MANIFEST.json").write_text('{"contents": []}', encoding="utf-8")
        assert sc.main(["--trend"]) == 0
        rows = sc.collect()
        r2 = next(r for r in rows if r["tree"] == "NVDA_20261210_100000")
        assert r2["channels_ok"] == 42 and r2["traceable"] == "yes"


@pytest.mark.unit
class TestSecFilingsAndAdrFundamentals:
    def test_sec_filings_full_collect_retry_and_cli(self, capsys, monkeypatch):
        import requests

        # 1. _sec_get retries on 429 and raises after 3 failures
        monkeypatch.setattr(sf.time, "sleep", lambda s: None)
        monkeypatch.setattr(ef, "SEC_USER_AGENT", "TestAgent test@example.com")
        calls = {"n": 0}

        def _flaky_get(url, headers=None, timeout=20):
            calls["n"] += 1
            if calls["n"] == 1:
                return SimpleNamespace(status_code=429, text="", raise_for_status=lambda: None)
            return SimpleNamespace(status_code=200, text="ok", json=lambda: {"ok": True}, raise_for_status=lambda: None)

        monkeypatch.setattr(requests, "get", _flaky_get)
        assert sf._sec_get("https://sec.example/a", as_json=True) == {"ok": True}

        monkeypatch.setattr(requests, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
        with pytest.raises(RuntimeError, match="SEC fetch failed"):
            sf._sec_get("https://sec.example/fail")

        # 2. Not applicable ticker
        monkeypatch.setattr(ef, "cik_for", lambda tk: None)
        md_na, meta_na = sf.collect_sec_filings_block("0700.HK", "2026-12-10")
        assert md_na == "" and meta_na["status"] == "not_applicable"

        # 3. Full collect with 8-K 2.02 + 8-K 5.02 + 10-K periodic + truncation + CLI
        monkeypatch.setattr(ef, "cik_for", lambda tk: "1045810")
        submissions = {
            "filings": {
                "recent": {
                    "form": ["8-K", "8-K", "10-K", "10-Q"],
                    "filingDate": ["2026-12-08", "2026-12-02", "2026-11-20", "2026-08-20"],
                    "reportDate": ["2026-12-08", "2026-12-02", "2026-10-31", "2026-07-31"],
                    "items": ["2.02", "5.02", "", ""],
                    "accessionNumber": ["0001-26-0001", "0001-26-0002", "0001-26-0003", "0001-26-0004"],
                    "primaryDocument": ["d8k.htm", "d502.htm", "d10k.htm", "d10q.htm"],
                    "primaryDocDescription": ["8-K", "8-K", "10-K", "10-Q"],
                }
            }
        }
        index_html = "<table><tr><td>Seq</td><td>Desc</td><td>Doc</td><td>Type</td></tr><tr><td>1</td><td>PR</td><td>ex991.htm</td><td>EX-99.1</td></tr></table>"
        summary_xml = "<FilingSummary><MyReports><Report><MenuCategory>Statements</MenuCategory><ShortName>Income Statement</ShortName><HtmlFileName>R2.htm</HtmlFileName></Report></MyReports></FilingSummary>"

        def _fake_sec_get(url, timeout=20, as_json=False):
            if as_json:
                return submissions
            if url.endswith("0001-26-0001-index.html"):
                return index_html
            if url.endswith("0001-26-0002-index.html"):
                raise RuntimeError("no index")
            if url.endswith("FilingSummary.xml"):
                return summary_xml
            return "<html><body><table><tr><td>Revenue</td><td>$</td><td>35,000</td><td>%</td></tr></table></body></html>"

        monkeypatch.setattr(sf, "_sec_get", _fake_sec_get)
        assert sf._cap_text("abcdef", 3).startswith("abc")
        assert sf.main(["NVDA", "2026-12-10"]) == 0
        out = capsys.readouterr().out
        assert '"has_unfiled_10q": true' in out
        assert '"latest_periodic_form": "10-K"' in out
        assert sf.main([]) == 2

    def test_verify_adr_fundamentals_end_to_end_and_yahoo_chart(self, tmp_path, capsys, monkeypatch):
        # 1. Unsupported & missing file
        assert adr.verify_adr_fundamentals("UNKNOWN", "2026-11-16")["status"] == "unsupported"
        assert adr.verify_adr_fundamentals("SKHY", "2026-11-16", ev_path=tmp_path / "nope.md")["status"] == "error"

        # 2. _yahoo_daily_close parses chart v8 and retries on error
        chart_json = json.dumps({
            "chart": {
                "result": [{
                    "timestamp": [1794614400],  # 2026-11-14 UTC
                    "indicators": {"quote": [{"close": [1350.0]}]},
                }]
            }
        }).encode()
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=20: io.BytesIO(chart_json))
        px, src = adr._yahoo_daily_close("KRW=X", "2026-11-16", retries=0)
        assert px == 1350.0 and "Yahoo chart KRW=X" in src

        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=20: (_ for _ in ()).throw(OSError("net")))
        px_none, err_msg = adr._yahoo_daily_close("KRW=X", "2026-11-16", retries=0)
        assert px_none is None and "OSError" in err_msg

        # 3. Verified & calibrated end-to-end writing .currency.json and .ttm.json
        ttm_rev = 32_826_653e6 + 52_576_287e6 + 79_318_746e6 + 104.6e12
        ev = tmp_path / "SKHY_2026-11-16.md"
        ev.write_text(
            f"latest_close: 120.0\nlast_bar_date: 2026-11-13\nCurrency: USD\nFinancial Currency: KRW\n"
            f"Market Cap: 800000000000\nRevenue (TTM): {ttm_rev:.0f}\nNet Income: 200000000000000\n"
            f"EPS (TTM): 20.0\nForward EPS: 25.0\nPE Ratio (TTM): 6.0\nForward PE: 4.8\n"
            f"Total Revenue,180000000000000\nNet Income,150000000000000\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(adr, "EVID", tmp_path)
        monkeypatch.setattr(adr, "_live_fx", lambda cur, d: (1350.0, "live KRW=X", False))
        monkeypatch.setattr(adr, "_local_close", lambda tk, d: (1_100_000.0, "live 000660.KS"))

        assert adr.main(["SKHY", "2026-11-16"]) == 0
        assert (tmp_path / "SKHY_2026-11-16.currency.json").exists()
        assert (tmp_path / "SKHY_2026-11-16.ttm.json").exists()
        assert "verified" in capsys.readouterr().out

        # Fallback FX -> status=calibrated -> exit code 2
        monkeypatch.setattr(adr, "_live_fx", lambda cur, d: (1335.0, "fallback", True))
        assert adr.main(["SKHY", "2026-11-16"]) == 2
