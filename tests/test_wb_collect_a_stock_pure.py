# created: 2026-12-23
# usage: ./.venv/Scripts/python.exe -m pytest tests/test_wb_collect_a_stock_pure.py -q
"""`collect_a_stock.py` 拆分出的纯解析/JSON/缺口函数离线回归测试。"""
from __future__ import annotations

import json

import pytest

from wb_analysis import collect_a_stock as cs


def _table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


@pytest.mark.unit
class TestTasksAndParsing:
    def test_westock_tasks_propagates_date_and_limits(self):
        tasks = cs._westock_tasks("sh601899", "2026-11-28")
        by_name = dict(tasks)
        assert len(tasks) == 18
        assert "--date" in by_name["quote"]
        assert by_name["quote"][-1] == "2026-11-28"
        assert "--end" in by_name["kline"] and "2026-11-28" in by_name["kline"]
        assert "--date" in by_name["technical"]
        assert "--date" in by_name["chip"]
        assert "--date" in by_name["fund_flow"]
        assert by_name["news"][by_name["news"].index("--limit") + 1] == "40"

    def test_parse_core_tables_reverses_kline_and_builds_bars(self):
        raw = {
            "quote": _table(["price", "name", "chg_5d"],
                            [["1.50", "测试股份", "2.1"]]),
            "technical": _table(["MA_5", "RSI_6"], [["1.48", "65"]]),
            "chip": _table(["chipAvgCost"], [["1.41"]]),
            "fund_flow": _table(["MainNetFlow"], [["100"]]),
            "kline": _table(
                ["date", "open", "last", "high", "low", "volume"],
                [["2026-11-28", "1.490", "1.500", "1.510", "1.470", "500000"],
                 ["2026-11-27", "1.400", "1.490", "1.500", "1.350", "400000"]]),
        }
        quote, technical, chip, flow, kb, bars = cs._parse_core_tables(raw)
        assert quote["price"] == "1.50" and quote["name"] == "测试股份"
        assert technical["MA_5"] == "1.48"
        assert chip["chipAvgCost"] == "1.41"
        assert flow["MainNetFlow"] == "100"
        assert len(kb) == 2
        assert bars == [
            "2026-11-27 1.40 1.50 1.35 1.49 400000",
            "2026-11-28 1.49 1.51 1.47 1.50 500000",
        ]

    def test_parse_core_tables_handles_missing_sections(self):
        quote, technical, chip, flow, kb, bars = cs._parse_core_tables({})
        assert quote == {} and technical == {} and chip == {}
        assert flow == {} and kb == [] and bars == []


@pytest.mark.unit
class Test52wExtrema:
    def test_prefers_quote_fields(self):
        high, low, note = cs._resolve_52w_extrema(
            {"high_52week": "2.00", "low_52week": "1.00"}, [["x"] * 6])
        assert (high, low, note) == (2.0, 1.0, None)

    def test_falls_back_to_kline_and_skips_zero_placeholders(self):
        kb = [
            ["2026-11-28", "1", "1.50", "1.80", "1.40", "10"],
            ["2026-11-27", "1", "1.40", "1.90", "0", "10"],   # low=0 占位行须被跳过
            ["2026-11-26", "1", "1.30", "0", "1.10", "10"],   # high=0 占位行须被跳过
        ]
        high, low, note = cs._resolve_52w_extrema({}, kb)
        assert (high, low) == (1.9, 1.1)
        assert "52周高低由 K 线自算" in note
        assert "有效 2 行 / 共 3 行" in note


@pytest.mark.unit
class TestChannelHealthAndJson:
    def test_channel_health_counts_failures(self):
        keys = ("quote", "kline", "technical", "chip", "fund_flow", "fund_margin",
                "fund_north", "profile", "finance", "shareholder", "dividend",
                "consensus", "score", "news", "notice", "macro_term_spread",
                "macro_premium", "macro_yield")
        raw = dict.fromkeys(keys, "ok")
        raw["news"] = "<westock 查询…返回为空>"
        vendor = {"get_stock_data": "Error: boom", "get_fundamentals": "ok",
                  "get_income_statement": "ok", "get_balance_sheet": "ok",
                  "get_cashflow": "ok"}
        channels, n_ok, n_total, bad_str = cs._compute_channel_health(raw, vendor)
        assert n_total == 23 and n_ok == 21
        assert channels["news"] is False
        assert channels["get_stock_data"] is False
        assert bad_str == "news, get_stock_data"

    def test_build_evidence_json_fields_and_defaults(self):
        quote = {"price": "1.50", "chg_5d": "2.1", "high_52week": "2.00",
                 "low_52week": "1.00", "pe_ratio": "15.0"}
        technical = {"MA_5": "1.48", "BOLL_UPPER": "1.60", "DIF": "0.03",
                     "RSI_6": "65"}
        chip = {"chipAvgCost": "1.41", "chipProfitRate": "80.0"}
        flow = {"MainNetFlow": "1000", "RetailInFlow": "10"}
        data = cs.build_stock_evidence_json(
            ticker="601899.SS", date="2026-11-28", stock_name="测试股份",
            wcode="sh601899", quote=quote, technical=technical, chip=chip,
            fund_flow=flow, all_channels={"quote": True}, n_ok=1, n_total=1,
            price_stats={"latest_close": 1.5, "bars": 2, "ret_5d": 2.1,
                         "ret_10d": None, "ret_20d": None, "ret_60d": None,
                         "high_52w": 2.0, "low_52w": 1.0, "avg_vol_20d": 500000},
        )
        assert data["type"] == "A_SHARE_STOCK"
        assert data["name"] == "测试股份"
        assert data["price_stats"]["latest_close"] == 1.5
        assert data["price_stats"]["turnover_rate"] is None  # 缺失时留 None，不再伪造 0.90
        assert data["price_stats"]["high_52w"] == 2.0
        assert data["technicals"]["close"] == 1.5
        assert data["technicals"]["ma_5"] == 1.48
        assert data["technicals"]["macd_dif"] == 0.03
        assert data["valuation"]["pe_ttm"] == 15.0
        assert data["chip"]["chip_avg_cost"] == 1.41
        assert data["fund_flow"]["main_net_flow_today"] == 1000.0
        assert data["fund_flow"]["retail_net_flow"] is None
        assert data["channel_health"] == {"quote": True}
        assert data["channels_ok"] == 1 and data["channels_total"] == 1
        json.dumps(data, ensure_ascii=False)

    def test_gaps_record_merges_extra_entries_and_counts(self):
        record = cs.build_stock_gaps_record(
            "601899.SS", "2026-11-28", [{"label": "vendor.get_stock_data",
                                         "channel": "vendor.get_stock_data"}])
        assert record["ticker"] == "601899.SS"
        assert [g["label"] for g in record["gaps"]][:2] == [
            "option_structure", "social:StockTwits"]
        assert record["gaps"][-1]["label"] == "vendor.get_stock_data"
        assert record["total_gaps"] == 3
        assert record["decisive_count"] == 0


@pytest.mark.unit
class TestDateCorrectnessRegressions:
    """2026-12-26 修复回归：52 周窗口方向 / 20 日均量 / 硬编码日期。"""

    def test_52w_extrema_takes_newest_250_bars(self):
        # kb 为「新→旧」：最新一根的高点 10.0 必须进入窗口（旧实现 kb[-250:] 会漏掉）。
        kb = [["2026-12-25", "1", "9.0", "10.0", "2.0", "10"]]
        kb += [["2026-01-01", "1", "2.0", "3.0", "1.0", "10"] for _ in range(259)]
        high, low, note = cs._resolve_52w_extrema({}, kb)
        assert (high, low) == (10.0, 1.0)
        assert "有效 250 行 / 共 250 行" in note

    def test_avg_vol_20d_from_kline_uses_first_20_rows(self):
        kb = [["d", "1", "1", "1", "1", "100"] for _ in range(20)]
        kb += [["old", "1", "1", "1", "1", "999"] for _ in range(5)]
        assert cs._avg_vol_20d_from_kline(kb) == 100
        assert cs._avg_vol_20d_from_kline([]) is None
        assert cs._avg_vol_20d_from_kline([["d", "1", "1", "1", "1", "0"]]) is None

    def test_fund_margin_window_is_relative_to_date(self):
        tasks = dict(cs._westock_tasks("sh600519", "2026-12-25"))
        args = tasks["fund_margin"]
        start = args[args.index("--start") + 1]
        end = args[args.index("--end") + 1]
        assert end == "2026-12-25"
        assert start != "2026-10-08"
        from datetime import date as _date
        assert (_date.fromisoformat(end) - _date.fromisoformat(start)).days == 80

    def test_md_flow_news_header_uses_benchmark_date(self):
        ctx = {"date": "2026-12-25", "stock_name": "贵州茅台",
               "raw_westock": {}, "fund_flow": {}, "commodity_data": {}}
        text = "\n".join(cs._md_flow_news(ctx))
        assert "### 5.1 资金流向（2026-12-25 当日及近阶段）" in text
        assert "2026-10-16" not in text

    def test_vendor_channel_dates_follow_benchmark(self, monkeypatch):
        calls = []

        def fake_route(key, *args, **kwargs):
            calls.append((key, kwargs))
            return f"{key}-ok"

        monkeypatch.setattr(cs, "route_to_vendor", fake_route)
        cs._collect_vendor_channels("600519.SS", "2026-12-25")
        from datetime import date as _date
        stock = [kw for key, kw in calls
                 if key == "get_stock_data" and kw.get("symbol") == "600519.SS"]
        assert len(stock) == 1
        assert stock[0]["end_date"] == "2026-12-25"
        assert (_date.fromisoformat(stock[0]["end_date"])
                - _date.fromisoformat(stock[0]["start_date"])).days == 366
        com = [kw for key, kw in calls
               if key == "get_stock_data" and kw.get("symbol") in ("GC=F", "HG=F")]
        assert len(com) == 2
        for kw in com:
            assert kw["end_date"] == "2026-12-25"
            assert (_date.fromisoformat(kw["end_date"])
                    - _date.fromisoformat(kw["start_date"])).days == 30
        assert all(kw.get("end_date") != "2026-10-17" for _, kw in calls)

    def test_macro_health_reads_yield10y_and_marks_missing(self):
        table = _table(["EndDate", "TermSpread", "Yield10Y", "Yield2Y"],
                       [["20261224", "40.6", "1.5236", "1.1176"],
                        ["20261220", "42.0", "1.6100", "1.1900"]])
        ctx = {"n_ok": 23, "n_total": 23, "bad_str": "无",
               "raw_westock": {"macro_term_spread": table, "macro_premium": ""}}
        text = "\n".join(cs._md_macro_health(ctx))
        assert "2.12" not in text
        assert "收益率约 1.5236%" in text
        assert "收益率约 1.61" not in text  # 多行新→旧时必须按 EndDate 取最新行
        assert "该项数据缺失" in text
        ctx_empty = {"n_ok": 0, "n_total": 0, "bad_str": "无", "raw_westock": {}}
        text2 = "\n".join(cs._md_macro_health(ctx_empty))
        assert "**无风险基准利率**: 该项数据缺失" in text2

    def test_price_tech_no_hardcoded_chip_trapped_or_fake_defaults(self):
        ctx = {
            "bars_lines": ["2026-12-25 10.00 10.50 9.80 10.20 1000"],
            "latest_close": 10.20, "bars_count": 1,
            "ret_5d": 1.0, "ret_10d": 2.0, "ret_20d": 3.0, "ret_60d": 4.0,
            "high_52w": 10.50, "low_52w": 9.80, "avg_vol_20d": 1000,
            "tech_series": {}, "technical": {},
            "chip": {"chipProfitRate": "99.85", "chipAvgCost": "9.50"},
            "quote": {},  # turnover_rate / volume_ratio 均缺失
        }
        text = "\n".join(cs._md_price_tech(ctx))
        assert "71.06" not in text
        assert "99.85%（约 0.15% 筹码处于被套或微亏状态）" in text
        assert "- turnover_rate: （未取到）" in text
        assert "- volume_ratio: （未取到）" in text
        assert "完整序列共 1 根" in text
        assert "共 260 根" not in text

    def test_price_tech_missing_chip_profit_rate_omits_trapped_note(self):
        ctx = {
            "bars_lines": [], "latest_close": None, "bars_count": 0,
            "ret_5d": None, "ret_10d": None, "ret_20d": None, "ret_60d": None,
            "high_52w": None, "low_52w": None, "avg_vol_20d": None,
            "tech_series": {}, "technical": {}, "chip": {}, "quote": {},
        }
        text = "\n".join(cs._md_price_tech(ctx))
        assert "- **获利盘比例 (chipProfitRate)**: （未取到）" in text
        assert "被套" not in text
