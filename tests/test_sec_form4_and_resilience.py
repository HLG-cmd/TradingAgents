"""缺口修复回归：快照补全、实时收盘降级、扩展时段空归因与 SEC Form 4 兜底。

对应 2026-12-24 两轮实测缺口：
- NVDA `snapshot:forward_pe`：yfinance info 部分响应缺 EPS，TTM 核验误判为 suspect；
- ANT `realtime_close`：info 抛 SSL 错误时整节直接不可用，未走 1m bar 降级；
- ANT `extended_hours`：1m prepost 返回空被误报成「窗口内无盘前/盘后成交」；
- ANT `insider_transactions`：yfinance 空表，但 SEC EDGAR 有 5 份 Form 4。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
from types import SimpleNamespace

import pandas as pd
import pytest

from tradingagents.dataflows import date_window, y_finance
from wb_analysis import _sec_form4 as fm, collect as col

_FORM4_XML = """<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <periodOfReport>2026-11-27</periodOfReport>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerName>Rao Krishna</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>false</isDirector>
      <isOfficer>true</isOfficer>
      <isTenPercentOwner>false</isTenPercentOwner>
      <isOther>false</isOther>
      <officerTitle>Chief Financial Officer</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <securityTitle><value>Class A Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-27</value></transactionDate>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>564000</value></transactionShares>
        <transactionPricePerShare><value>90.0016</value></transactionPricePerShare>
      </transactionAmounts>
      <ownershipNature>
        <directOrIndirectOwnership><value>D</value></directOrIndirectOwnership>
      </ownershipNature>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Class A Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-23</value></transactionDate>
      <transactionCoding><transactionCode>A</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>120000</value></transactionShares>
        <transactionPricePerShare><value></value></transactionPricePerShare>
      </transactionAmounts>
      <ownershipNature>
        <directOrIndirectOwnership><value>D</value></directOrIndirectOwnership>
      </ownershipNature>
    </nonDerivativeTransaction>
    <nonDerivativeTransaction>
      <securityTitle><value>Class A Common Stock</value></securityTitle>
      <transactionDate><value>2026-11-20</value></transactionDate>
      <transactionCoding><transactionCode>G</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>100</value></transactionShares>
      </transactionAmounts>
      <ownershipNature>
        <directOrIndirectOwnership><value>I</value></directOrIndirectOwnership>
      </ownershipNature>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
  <derivativeTable>
    <derivativeTransaction>
      <transactionDate><value>2026-11-27</value></transactionDate>
      <transactionCoding><transactionCode>M</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>830000</value></transactionShares>
        <transactionPricePerShare><value>1.299</value></transactionPricePerShare>
      </transactionAmounts>
      <ownershipNature>
        <directOrIndirectOwnership><value>D</value></directOrIndirectOwnership>
      </ownershipNature>
    </derivativeTransaction>
  </derivativeTable>
</ownershipDocument>
"""


# ── 1. yfinance 快照部分响应补全 ─────────────────────────────────────────

@pytest.mark.unit
class TestFundamentalsPartialSnapshot:
    def _run(self, monkeypatch, info_sequence):
        calls: list[str] = []

        def _ticker(tk):
            calls.append(tk)
            idx = min(len(calls) - 1, len(info_sequence) - 1)
            return SimpleNamespace(info=info_sequence[idx])

        monkeypatch.setattr(date_window, "get_current_date", lambda: "2026-12-25")
        monkeypatch.setattr(y_finance, "yf_retry", lambda fn: fn())
        monkeypatch.setattr(y_finance.yf, "Ticker", _ticker)
        out = y_finance.get_fundamentals("NVDA", "2026-12-25")
        return out, calls

    def test_partial_info_is_refetched_and_merged(self, monkeypatch):
        partial = {
            "longName": "NVIDIA Corporation", "marketCap": 3_431_282_245_632,
            "trailingPE": 15.3566, "forwardPE": 8.5916,
        }
        full = dict(partial, trailingEps=9.31, forwardEps=16.64063, pegRatio=0.42)
        out, calls = self._run(monkeypatch, [partial, full])
        assert "EPS (TTM): 9.31" in out
        assert "Forward EPS: 16.64063" in out
        assert "Forward PE: 8.5916" in out
        assert len(calls) == 2

    def test_still_partial_returns_without_crashing(self, monkeypatch):
        partial = {"longName": "NVIDIA Corporation", "marketCap": 1, "trailingPE": 10.0, "forwardPE": 8.0}
        out, calls = self._run(monkeypatch, [partial])
        assert "PE Ratio (TTM): 10.0" in out
        assert "Forward EPS:" not in out
        assert len(calls) == 3  # initial + 2 refetches


# ── 2. 实时收盘：info 失败后走 1m bar 降级 ──────────────────────────────

@pytest.mark.unit
class TestRealtimeCloseDegrade:
    def _ticker(self, info_raises: bool, intraday_rows: int = 10):
        et = col._clock.MARKET_TZ
        m_idx = pd.date_range("2026-12-04 09:30", periods=intraday_rows, freq="1min", tz=et)

        class _FakeTicker:
            @property
            def info(self):
                if info_raises:
                    raise ConnectionError("SSLError: Connection closed abruptly")
                return {}

            def history(self, period="30d", interval="1d"):
                if interval == "1m":
                    return pd.DataFrame(
                        {"Open": 103.0, "High": 106.0, "Low": 102.5, "Close": 105.0, "Volume": 5000},
                        index=m_idx,
                    )
                return pd.DataFrame()

        return _FakeTicker

    def test_info_error_degrades_to_intraday_close(self, monkeypatch):
        import yfinance as yf

        et = col._clock.MARKET_TZ
        monkeypatch.setattr(yf, "Ticker", lambda tk: self._ticker(True, 10)())
        monkeypatch.setattr(col._clock, "now", lambda tz=None: dt.datetime(2026, 12, 4, 14, 0, tzinfo=et))
        monkeypatch.setattr(col, "_session_in_progress", lambda d, c="": d == "2026-12-04")
        monkeypatch.setattr(
            col, "_fetch_daily_and_vol_ratio",
            lambda t, tk, d: ("2026-12-03", 102.0, [], 50.0),
        )
        md, stats = col._realtime_close_block("ANT", "2026-12-04")
        assert stats["realtime_price"] is None
        assert stats["realtime_price_effective"] == 105.0
        assert "info_error" in stats and "SSLError" in stats["info_error"]
        assert "1 分钟 bar 末根" in md
        assert "实时快照接口本次异常" in md

    def test_info_error_without_intraday_returns_unavailable(self, monkeypatch):
        import yfinance as yf

        monkeypatch.setattr(yf, "Ticker", lambda tk: self._ticker(True, 0)())
        monkeypatch.setattr(col, "_session_in_progress", lambda d, c="": False)
        monkeypatch.setattr(
            col, "_fetch_daily_and_vol_ratio",
            lambda t, tk, d: ("2026-12-03", 102.0, [], None),
        )
        md, stats = col._realtime_close_block("ANT", "2026-12-04")
        assert md.startswith("(不可用: ConnectionError")
        assert "info_error" in stats


# ── 3. 扩展时段：取数为空 vs 确实无扩展成交 ────────────────────────────

@pytest.mark.unit
class TestExtendedHoursEmptyAttribution:
    def test_empty_1m_history_raises_for_retry(self, monkeypatch):
        import yfinance as yf

        class _EmptyTicker:
            def history(self, **kw):
                return pd.DataFrame()

        monkeypatch.setattr(yf, "Ticker", lambda tk: _EmptyTicker())
        monkeypatch.setattr(col, "_fetch_us_live_extended_quote", lambda *a, **k: None)
        with pytest.raises(RuntimeError, match="1m prepost history 返回空"):
            col._extended_hours_block("ANT", "2026-12-24")

    def test_regular_bars_only_is_genuinely_no_extended_trades(self, monkeypatch):
        import yfinance as yf

        et = col._clock.MARKET_TZ
        idx = pd.DatetimeIndex([dt.datetime(2026, 12, 24, 10, 0, tzinfo=et)])
        df = pd.DataFrame({"Open": [100.0], "High": [101.0], "Low": [99.0], "Close": [100.5], "Volume": [10]},
                          index=idx)

        class _RegularOnlyTicker:
            def history(self, **kw):
                return df if kw.get("interval") == "1m" else pd.DataFrame()

        monkeypatch.setattr(yf, "Ticker", lambda tk: _RegularOnlyTicker())
        monkeypatch.setattr(col, "_fetch_us_live_extended_quote", lambda *a, **k: None)
        md, stats = col._extended_hours_block("ANT", "2026-12-24")
        assert stats["sessions"] == 0
        assert "窗口内无盘前/盘后/夜盘成交" in md


# ── 4. SEC Form 4 解析与兜底 ───────────────────────────────────────────

@pytest.mark.unit
class TestSecForm4:
    def test_parse_form4_xml_rows(self):
        rows = fm.parse_form4_xml(_FORM4_XML)
        assert len(rows) == 4
        sale = next(r for r in rows if r["transaction"] == "S")
        assert sale["shares"] == 564000
        assert sale["value"] == int(round(564000 * 90.0016))
        assert sale["text"] == "Sale at price 90.0016 per share."
        assert sale["insider"] == "Rao Krishna"
        assert sale["position"] == "Chief Financial Officer"
        assert sale["start_date"] == "2026-11-27"
        assert sale["ownership"] == "D"
        award = next(r for r in rows if r["transaction"] == "A")
        assert award["value"] == 0
        assert award["text"] == "Stock Award(Grant) at price 0.00 per share."
        gift = next(r for r in rows if r["transaction"] == "G")
        assert gift["text"] == "Stock Gift at price 0.00 per share."
        opt = next(r for r in rows if r["transaction"] == "M")
        assert opt["value"] == 0 and opt["text"].startswith("Option Exercise")

    def test_format_csv_matches_yfinance_columns(self):
        rows = fm._dedupe_and_sort(fm.parse_form4_xml(_FORM4_XML))
        text = fm.format_insider_transactions("ANT", rows)
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        reader = csv.DictReader(io.StringIO("\n".join(lines)))
        assert reader.fieldnames == fm.CSV_HEADER
        parsed = list(reader)
        assert len(parsed) == 4
        assert parsed[0][""] == "0"
        assert parsed[0]["Shares"] == "564000"
        assert parsed[0]["Text"].startswith("Sale")
        assert "SEC EDGAR Form 4" in text

    def test_fetch_form4_csv_uses_submissions_and_filters_as_of(self, monkeypatch):
        calls: list[str] = []

        def _fake_sec_get(url, timeout=20, as_json=False):
            calls.append(url)
            if "submissions" in url:
                return {"filings": {"recent": {
                    "form": ["4", "8-K", "4"],
                    "filingDate": ["2026-12-01", "2026-12-02", "2026-12-30"],
                    "accessionNumber": ["0001-26-000001", "0002-26-000001", "0003-26-000001"],
                    "primaryDocument": ["xslF345X06/form4-a.xml", "doc.htm", "form4-future.xml"],
                }}}
            if url.endswith("form4-a.xml"):
                return _FORM4_XML
            raise AssertionError(f"unexpected url {url}")

        monkeypatch.setattr(fm.ef, "cik_for", lambda tk: "0002130357")
        monkeypatch.setattr(fm, "_sec_get", _fake_sec_get)
        status, text = fm.fetch_form4_csv("ANT", as_of="2026-12-24")
        assert status == "ok"
        assert "Rao Krishna" in text
        assert all("form4-future.xml" not in u for u in calls)

    def test_collect_insider_uses_fallback_only_when_missing(self, monkeypatch):
        monkeypatch.setattr(
            col, "_safe_call",
            lambda *a, **k: ("unavailable", "INSIDER_DATA_MISSING for symbol 'ANT' (vendor empty)"),
        )
        monkeypatch.setattr(fm, "fetch_form4_csv", lambda tk, as_of=None: ("ok", "# SEC CSV\n..."))
        st, txt = col._collect_insider_section(lambda *a: "", "ANT", "2026-12-24")
        assert st == "ok" and txt.startswith("# SEC CSV")

        monkeypatch.setattr(col, "_safe_call", lambda *a, **k: ("ok", "# Insider Transactions data for ANT\n,Shares\n"))
        monkeypatch.setattr(fm, "fetch_form4_csv", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call")))
        st2, txt2 = col._collect_insider_section(lambda *a: "", "ANT", "2026-12-24")
        assert st2 == "ok" and "Shares" in txt2
