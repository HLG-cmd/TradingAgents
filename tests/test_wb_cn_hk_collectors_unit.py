"""Comprehensive offline unit tests for collect_a_stock, collect_a_etf, and collect_hk_stock."""

from __future__ import annotations

import datetime as dt
import io
import json
import urllib.request

import pytest

from wb_analysis import (
    _caliber_gate,
    collect_a_etf as cae,
    collect_a_stock as cas,
    collect_hk_stock as chk,
)


def _md_tbl(headers: list[str], rows: list[list[str]]) -> str:
    head = "| " + " | ".join(headers) + " |"
    sep = "| " + " | ".join(["---"] * len(headers)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join([head, sep, *body])


@pytest.mark.unit
class TestCollectAStockEndToEnd:
    def _sample_westock_map(self, *, name: str = "紫金矿业", n_bars: int = 25):
        kline_rows = [
            [f"2026-10-{26 - i:02d}", "18.0", f"{18.5 + i * 0.05:.2f}", "19.0", "17.8", "1000000"]
            for i in range(n_bars)
        ]
        return {
            "quote": _md_tbl(
                ["name", "price", "chg_5d", "chg_10d", "chg_20d", "chg_60d", "turnover_rate", "volume_ratio", "volume", "total_market_cap", "circulating_market_cap", "pe_ratio", "pb_ratio"],
                [[name, "18.5", "2.1", "3.2", "5.0", "12.0", "1.5", "1.2", "50000000", "500000000000", "450000000000", "15.2", "3.1"]],
            ),
            "kline": _md_tbl(["date", "open", "last", "high", "low", "volume"], kline_rows),
            "technical": _md_tbl(["MA_5", "MA_10", "MA_20", "MA_60", "MA_120", "MA_250", "BOLL_UPPER", "BOLL_MID", "BOLL_LOWER", "DIF", "DEA", "MACD", "KDJ_K", "KDJ_D", "KDJ_J", "RSI_6", "RSI_12", "RSI_24"], [["18.1", "18.0", "17.9", "17.5", "17.0", "16.0", "19.5", "18.0", "16.5", "0.2", "0.1", "0.2", "60", "55", "70", "58", "54", "52"]]),
            "chip": _md_tbl(["chipAvgCost", "chipProfitRate", "chipConcentration70", "chipConcentration90"], [["17.2", "65.0", "12.0", "18.0"]]),
            "fund_flow": _md_tbl(["MainNetFlow", "MainNetFlow5D", "MainNetFlow20D", "JumboNetFlow", "BlockNetFlow", "MidNetFlow", "SmallNetFlow"], [["100000000", "250000000", "500000000", "80000000", "20000000", "-30000000", "-70000000"]]),
            "fund_margin": "| date | margin |\n| --- | --- |\n| 2026-10-16 | 10e8 |",
            "fund_north": "| date | hold |\n| --- | --- |\n| 2026-10-16 | 5% |",
            "profile": "公司档案：矿业龙头",
            "finance": "境内财务摘要：营收 3000 亿",
            "shareholder": "前十大股东表",
            "dividend": "分红历史表",
            "consensus": "一致目标价 22 元",
            "score": "量化分 85",
            "news": "| time | title |\n| --- | --- |\n| 2026-10-16 09:00 | 紫金矿业公告 |\n| 2026-10-20 09:00 | 未来消息应被剔除 |",
            "notice": "重大公告：产销量增长",
            "macro_term_spread": "75 bps",
            "macro_premium": "4.5%",
            "macro_yield": "2.1%",
        }

    def test_collect_a_stock_full_mining_and_non_mining_intraday(self, tmp_path, monkeypatch):
        fake_bin = tmp_path / "westock.exe"
        fake_bin.write_text("bin", encoding="utf-8")
        monkeypatch.setattr(cas, "EVID_DIR", tmp_path)
        monkeypatch.setattr(cas, "WESTOCK", fake_bin)

        wmap = self._sample_westock_map(name="紫金矿业", n_bars=20)
        cmd_lookup = {" ".join(c): k for k, c in cas._westock_tasks("sh601899", "2026-10-16")}

        def _fake_westock(cmd):
            if cmd == ["quote", "sh601899"]:
                return "| price |\n| --- |\n| 18.8 |"
            return wmap.get(cmd_lookup.get(" ".join(cmd), ""), "")

        monkeypatch.setattr(cas, "run_westock", _fake_westock)

        def _fake_vendor(method, **kwargs):
            if method == "get_fundamentals":
                return "NO_DATA_AVAILABLE"
            if method in ("get_income_statement", "get_balance_sheet", "get_cashflow"):
                return "NO_DATA_AVAILABLE"
            if method == "get_indicators":
                if kwargs.get("indicator") == "rsi":
                    raise RuntimeError("ind err")
                return "2026-10-15: 18.1\n2026-10-16: 18.5"
            if kwargs.get("symbol") == "HG=F":
                raise RuntimeError("hg err")
            return "2026-10-16,18.0,19.0,17.8,18.5,1000000"

        monkeypatch.setattr(cas, "route_to_vendor", _fake_vendor)
        dec = _caliber_gate.CaliberDecision(
            requested_date="2026-10-17",
            effective_date="2026-10-16",
            is_intraday=True,
            note="盘中测试",
            now_local=dt.datetime(2026, 10, 17, 10, 30),
        )
        monkeypatch.setattr(_caliber_gate, "resolve", lambda d, market="A": dec)

        assert cas.main(["--ticker", "601899.SS", "--date", "2026-10-17"]) == 0
        md_p = tmp_path / "601899.SS_2026-10-17.md"
        js_p = tmp_path / "601899.SS_2026-10-17.json"
        gp_p = tmp_path / "601899.SS_2026-10-17.gaps.json"
        assert md_p.exists() and js_p.exists() and gp_p.exists()
        assert b"\r\n" not in md_p.read_bytes()
        md = md_p.read_text(encoding="utf-8")
        assert "次新股口径提示" in md
        assert "关联大宗商品定价联动（黄金与铜）" in md
        assert "westock 官方口径" in md
        assert json.loads(js_p.read_text(encoding="utf-8"))["ticker"] == "601899.SS"

        # Non-mining ticker + vendor exceptions + missing westock binary
        monkeypatch.setattr(cas, "WESTOCK", tmp_path / "nope.exe")
        assert cas.collect_a_stock("600519.SS", "2026-10-16") == 1

        # Exercise non-mining branch directly via _render_evidence_md
        ctx_non_mining = {
            "high_52w": None, "low_52w": None, "ticker": "600519.SS", "date": "2026-10-16",
            "wcode": "sh600519", "stock_name": "贵州茅台", "n_ok": 10, "n_total": 20, "bad_str": "无",
            "kb": [], "bars_lines": [], "latest_close": 1500.0, "bars_count": 260,
            "ret_5d": 1.0, "ret_10d": 2.0, "ret_20d": 3.0, "ret_60d": 4.0, "avg_vol_20d": None,
            "tech_series": {}, "technical": {}, "chip": {}, "quote": {}, "raw_westock": wmap,
            "raw_vendor": {"get_fundamentals": "ok"}, "fund_flow": {}, "commodity_data": {},
        }
        rendered = "\n".join(cas._render_evidence_md(ctx_non_mining))
        assert "52周高低未取到" in rendered and "非大宗商品上游生产商" in rendered


@pytest.mark.unit
class TestCollectAEtfHelpersAndStrategyRenderer:
    def test_note_helpers_yield_parser_eastmoney_nav_and_freshness_gaps(self, monkeypatch):
        assert cae.note_rsi6(None) == ""
        assert "超卖" in cae.note_rsi6(20) and "超买" in cae.note_rsi6(80) and cae.note_rsi6(50) == ""
        assert "超卖" in cae.note_j(10) and "超买" in cae.note_j(110) and cae.note_j(50) == ""
        assert "偏低" in cae.note_pe_pct(15) and "偏高" in cae.note_pe_pct(85) and "中位" in cae.note_pe_pct(50)
        assert "性价比" in cae.note_peg(0.8) and "偏紧" in cae.note_peg(1.5) and cae.note_peg(-1) == ""
        assert "顶峰" in cae.note_roe_pct(95) and "底部" in cae.note_roe_pct(5) and cae.note_roe_pct(50) == ""
        assert "紧贴" in cae.note_gap_lower(101, 100) and "远离" in cae.note_gap_lower(120, 100) and cae.note_gap_lower(105, 100) == ""
        assert "浮亏" in cae.note_chip(30) and "浮盈" in cae.note_chip(70)
        assert "厚实" in cae.note_erp(4.0) and "消失" in cae.note_erp(-0.5) and cae.note_erp(1.5) == ""
        assert cae.note_flow(1) == "净流入" and cae.note_flow(-1) == "净流出" and cae.note_flow(0) == "持平"
        assert "翻倍" in cae.note_np_yoy(120) and "高速" in cae.note_np_yoy(60) and "温和" in cae.note_np_yoy(10) and "下滑" in cae.note_np_yoy(-5)
        assert "健康" in cae.note_debt(30) and "偏高" in cae.note_debt(65)

        # parse_yield falls back from cn_term_spread to cn_yield_curve
        curve_md = _md_tbl(["YTM_END_DATE", "YTM_YIELD_10Y"], [["20260901", "2.15"], ["20260910", "2.18"]])
        assert cae.parse_yield("", curve_md) == (2.18, "20260910")
        assert cae.parse_yield("", "") == (None, None)

        # _freshness_gaps detects stale yield >30d and unchanged NAV with changed closePrice
        raw_stale = {
            "macro_term_spread": _md_tbl(["EndDate", "Yield10Y"], [["2026-08-01", "2.10"]]),
            "etf_nav": _md_tbl(["date", "nav", "closePrice"], [["2026-10-15", "1.500", "1.500"], ["2026-10-16", "1.500", "1.520"]]),
        }
        gaps = cae._freshness_gaps(raw_stale, "2026-10-16", "strategy")
        assert any(g[0] == "macro_yield_stale" for g in gaps)
        assert ("etf_nav_unupdated", "stale") in gaps

        # fetch_eastmoney_nav success and error
        payload = json.dumps({"Data": {"LSJZList": [{"FSRQ": "2026-10-16", "DWJZ": "1.456", "LJJZ": "2.100", "JZZZL": "0.52"}]}}).encode()
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=5: io.BytesIO(payload))
        em = cae.fetch_eastmoney_nav("515100.SS", "2026-10-16")
        assert em == {"nav": 1.456, "acc_nav": 2.1, "chg_pct": 0.52}

        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=5: (_ for _ in ()).throw(OSError("timeout")))
        assert cae.fetch_eastmoney_nav("515100.SS", "2026-10-16") is None

    def test_render_strategy_and_commodity_modes_with_hv20_and_flow_news(self):
        kline_rows = [[f"2026-10-{26 - i:02d}", f"{1.40 + (i % 5) * 0.01:.3f}"] for i in range(24)]
        raw = {
            "etf_profile": "档案原文",
            "macro_term_spread": _md_tbl(["EndDate", "Yield10Y", "TermSpread", "CurveFormD"], [["2026-10-16", "2.10", "60", "正向"]]),
            "macro_premium": _md_tbl(["DividendPremium", "DprPct10Y", "EquityPremium", "EprPct10Y"], [["3.5", "85", "4.8", "80"]]),
            "etf_holdings": "前十大持仓",
            "index_constituent": "指数成分表",
            "etf_nav": "净值表",
            "kline": _md_tbl(["date", "last"], kline_rows),
            "technical": _md_tbl(["BOLL_UPPER", "BOLL_MID", "BOLL_LOWER"], [["1.50", "1.42", "1.34"]]),
            "news": "| time | title |\n| --- | --- |\n| 2026-10-16 09:00 | 宏观利好 |\n| 2026-10-18 09:00 | 未来消息 |",
        }
        overview = {
            "peTtm": "7.5", "peTtmPct": "25", "pb": "0.8", "pbPct": "20", "divTtm": "5.2",
            "etfSize": "100e8", "etfSizeWChg": "0", "etfSizeMChg": "0",
        }
        profile = {"advisorCompany": "景顺", "managementFee": "0.50", "custodyFee": "0.10", "serviceFee": "0.00", "totalAsset": "20000000000"}
        fund_flow = {"MainNetFlow": "10000000", "MainNetFlow5D": "-5000000", "MainNetFlow10D": "0", "MainNetFlow20D": "20000000", "JumboNetFlow": "8000000", "RetailInFlow": "3000000", "RetailOutFlow": "5000000"}

        lines_strat: list[str] = []
        cae._render_strategy(lines_strat, raw, overview, profile, fund_flow, "515100.SS", "2026-10-16", {}, "000922", news_asof="2026-10-17", mode="strategy")
        txt_s = "\n".join(lines_strat)
        assert "股息率溢价" in txt_s and "正Carry" in txt_s and "etfSizeWChg" in txt_s and "前视信息" in txt_s and "HV20" in txt_s

        lines_comm: list[str] = []
        cae._render_strategy(lines_comm, raw, overview, profile, fund_flow, "518880.SS", "2026-10-16", {}, "AU9999", news_asof="2026-10-16", mode="commodity")
        txt_c = "\n".join(lines_comm)
        assert "商品型 ETF" in txt_c and "运作费合计" in txt_c and "机会成本" in txt_c


@pytest.mark.unit
class TestCollectHkStock:
    def test_wcode_and_collect_and_main_cli(self, tmp_path, monkeypatch):
        assert chk.wcode("0700.HK") == "hk00700"
        assert chk.wcode("hk09988") == "hk09988"
        with pytest.raises(ValueError):
            chk.wcode("NVDA")

        monkeypatch.setattr(chk, "EVID", tmp_path)
        assert chk.collect("NVDA", "2026-10-16") == 1

        def _fake_westock(argv):
            if argv[0] == "buyback":
                raise RuntimeError("timeout")
            if argv[0] == "news":
                return "| time | title |\n| --- | --- |\n| 2026-10-16 10:00 | 腾讯回购 |\n| 2026-10-19 10:00 | 未来新闻 |"
            return "| col |\n| --- |\n| 123 |"

        monkeypatch.setattr(chk, "run_westock", _fake_westock)
        assert chk.main(["0700.HK", "2026-10-16"]) == 0
        out = tmp_path / "0700.HK_2026-10-16.hk.md"
        assert out.exists()
        txt = out.read_text(encoding="utf-8")
        assert "as-of 过滤" in txt and "命令失败: RuntimeError" in txt
