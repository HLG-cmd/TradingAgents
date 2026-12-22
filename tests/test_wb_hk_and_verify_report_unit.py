"""Offline unit tests for wb_analysis/collect_hk_index.py and extra branches of _verify_report.py."""

from __future__ import annotations

import json

import pytest

from wb_analysis import _verify_report as vrpt, collect_hk_index as hk


@pytest.mark.unit
class TestCollectHkIndex:
    def test_harmonic_pe_pb_and_negative_pe_exclusion(self):
        cons = [
            {"code": "hk00700", "name": "腾讯控股", "price": "400", "pe_ratio": "20", "pb_ratio": "4.0", "total_market_cap": "4000", "change_percent": "1.2", "chg_ytd": "15", "chg_5d": "2", "chg_20d": "5"},
            {"code": "hk09988", "name": "阿里巴巴", "price": "100", "pe_ratio": "10", "pb_ratio": "2.0", "total_market_cap": "2000", "change_percent": "-0.5", "chg_ytd": "8", "chg_5d": "-1", "chg_20d": "3"},
            {"code": "hk03690", "name": "美团", "price": "120", "pe_ratio": "-10", "pb_ratio": "3.0", "total_market_cap": "1000", "change_percent": "-2.0", "chg_ytd": "-5", "chg_5d": "-3", "chg_20d": "-4"},
        ]
        rows = hk.parse_component_rows(cons)
        agg = hk.aggregate_hk_valuation(rows)
        # Sum MV valid = 6000; Sum earn = 4000/20 + 2000/10 = 200 + 200 = 400 -> harmonic PE = 15.0 (NOT arithmetic mean 15.0 coincidence check: 4000+2000=6000/400=15.0)
        assert agg["pe_aggregate"] == pytest.approx(15.0)
        assert agg["components_total"] == 3
        assert agg["components_with_positive_pe"] == 2
        assert len(agg["dropped"]) == 1
        assert agg["dropped"][0]["code"] == "hk03690"
        assert agg["dropped_mktcap_share_pct"] == pytest.approx(14.286, abs=0.01)

    def test_is_fund_flow_usable_rejects_all_zeros(self):
        all_zero = "| main_in | retail_in |\n| --- | --- |\n| 0 | 0.0 |\n"
        nonzero = "| main_in | retail_in |\n| --- | --- |\n| 12.5 | 0 |\n"
        assert hk.is_fund_flow_usable(all_zero) is False
        assert hk.is_fund_flow_usable(nonzero) is True
        assert hk.is_fund_flow_usable("") is False

    def test_main_missing_westock_returns_1_and_mocked_full_run_succeeds(self, tmp_path, monkeypatch):
        missing = tmp_path / "no_westock.exe"
        monkeypatch.setattr(hk, "WESTOCK", missing)
        assert hk.main(["--index", "hkHSTECH", "--date", "2026-12-01"]) == 1

        fake_bin = tmp_path / "westock.exe"
        fake_bin.write_text("bin", encoding="utf-8")
        out_dir = tmp_path / "ev"
        monkeypatch.setattr(hk, "WESTOCK", fake_bin)
        monkeypatch.setattr(hk, "OUT_DIR", out_dir)

        def _fake_ws(cmd):
            if cmd[0] == "quote" and cmd[1] == "hkHSTECH":
                return "| code | name | price | low_52week | high_52week |\n| --- | --- | --- | --- | --- |\n| hkHSTECH | 恒生科技 | 5000 | 4000 | 6000 |\n"
            if cmd[0] == "quote":
                return "| code | name | price | pe_ratio | pb_ratio | total_market_cap | change_percent |\n| --- | --- | --- | --- | --- | --- | --- |\n| hk00700 | 腾讯 | 400 | 20 | 4 | 4000 | 1.0 |\n"
            if cmd[0] == "index":
                return "| code |\n| --- |\n| hk00700 |\n"
            if cmd[0] == "news":
                return "| title |\n| --- |\n| 恒生科技走强 |\n"
            if cmd[0] == "fund":
                return "| main_in |\n| --- |\n| 0 |\n"
            return "MA5: 4950\n"

        monkeypatch.setattr(hk, "run_westock", _fake_ws)
        rc = hk.main(["--index", "hkHSTECH", "--date", "2026-12-01"])
        assert rc == 0
        md_p = out_dir / "HKHSTECH_2026-12-01.md"
        js_p = out_dir / "HKHSTECH_2026-12-01.json"
        assert md_p.is_file() and js_p.is_file()
        assert (out_dir / "HKHSTECH_2026-12-01.md.integrity.json").is_file()
        data = json.loads(js_p.read_text(encoding="utf-8"))
        assert data["fund_flow_usable"] is False
        assert data["aggregate"]["pe_aggregate"] == pytest.approx(20.0)
        assert "恒生科技走强" in md_p.read_text(encoding="utf-8")


@pytest.mark.unit
class TestVerifyReportExtraBranches:
    def test_detect_report_spam_catches_loop_and_ignores_tables(self):
        spam_text = "持续监控盘中实时动态变化情况。持续监控盘中实时动态变化情况。持续监控盘中实时动态变化情况。"
        hits = vrpt._detect_report_spam(spam_text)
        assert len(hits) == 1
        assert "重复 3 次" in hits[0]

        table_text = "| 指标 | 数值 |\n| --- | --- |\n| 指标 | 数值 |\n| 指标 | 数值 |"
        assert vrpt._detect_report_spam(table_text) == []

    def test_tier_hits_excludes_authorized_decision_card(self):
        txt = (
            "## 决策卡\n\n研究经理 Buy / 交易员 Buy / 组合经理 Hold\n\n"
            "## 正文\n\n最终结论 **Rating**: Hold。\n"
        )
        assert vrpt._tier_hits(txt) == 1
