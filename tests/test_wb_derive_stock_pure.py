# created: 2026-12-23
# usage: ./.venv/Scripts/python.exe -m pytest tests/test_wb_derive_stock_pure.py -q
"""`_derive_stock.py` 拆分出的纯解析/渲染函数离线回归测试。"""
from __future__ import annotations

import pytest

from wb_analysis import _derive_stock as ds


def _s(name: str, pairs: list[tuple[str, float]]) -> str:
    body = "\n".join(f"{d}: {v}" for d, v in pairs)
    return f"### {name}\n```\n{body}\n```\n"


@pytest.mark.unit
class TestParsingPureHelpers:
    def test_parse_stat_and_series(self):
        md = (
            "关键统计:\n  - latest_close: 123.45\n  - bars: 21\n\n"
            + _s("rsi", [("2026-12-18", 83.2), ("2026-12-17", 76.9)])
        )
        assert ds.parse_stat(md, "latest_close") == 123.45
        assert ds.parse_stat(md, "bars") == 21
        assert ds.parse_stat(md, "missing") is None
        assert ds.parse_series(md, "rsi") == [
            ("2026-12-18", 83.2),
            ("2026-12-17", 76.9),
        ]

    def test_parse_statement_skips_header_and_reads_rows(self):
        md = (
            "## 4.1 利润表（年度）\n\n```\n,2025-12-31,2024-12-31\n"
            "Total Revenue,10000000000,8000000000\n"
            "Note,n/a,2\n```\n"
        )
        rows = ds.parse_statement(md, 1)
        assert rows["Total Revenue"] == [1e10, 8e9]
        assert rows["Note"] == [None, 2.0]


@pytest.mark.unit
class TestFormatters:
    def test_format_hv_summary_partial_and_none(self):
        assert ds.format_hv_summary(None) is None
        assert ds.format_hv_summary(45.0) == "20日年化历史波动率(HV20) 45.00%"
        text = ds.format_hv_summary(45.0, 40.0, 70.0, 20.0, 90.0)
        assert "60日年化(HV60) 40.00%" in text
        assert "一年历史分位 70.0%" in text

    def test_format_kdj_golden_cross_and_extreme_j(self):
        ks = [("2026-12-18", 65.0), ("2026-12-17", 50.0)]
        ds_ = [("2026-12-18", 60.0), ("2026-12-17", 55.0)]
        js = [("2026-12-18", 101.5), ("2026-12-17", 40.0)]
        lines = ds.format_kdj_summary(ks, ds_, js)
        assert "今日金叉（K 上穿 D）" in lines[1]
        assert "超买区(J>100)" in lines[1]
        assert ds.format_kdj_summary([], [], []) == []

    def test_format_kdj_dead_cross(self):
        ks = [("2026-12-18", 40.0), ("2026-12-17", 60.0)]
        d_ = [("2026-12-18", 50.0), ("2026-12-17", 55.0)]
        j = [("2026-12-18", -3.0), ("2026-12-17", 70.0)]
        lines = ds.format_kdj_summary(ks, d_, j)
        assert "今日死叉（K 下穿 D）" in lines[1]
        assert "超卖区(J<0)" in lines[1]


@pytest.mark.unit
class TestIronLaw24:
    def test_resolve_bar_count_three_states(self):
        rows = [tuple(range(6)) for _ in range(20)]
        assert ds.resolve_bar_count("", rows, 21) == (21, "§1 `- bars:` 字段")
        n, src = ds.resolve_bar_count("最近 20 根 K 线", rows, None)
        assert n is None and "不可判定" in src
        n, src = ds.resolve_bar_count("", rows, None)
        assert n == 20 and "K 线表行数 20" in src

    def test_expanding_mean_detected_as_false_fixed_window(self):
        rows = [
            ("2026-12-16", 100.0, 101.0, 99.0, 100.0, 1000),
            ("2026-12-17", 101.0, 102.0, 100.0, 102.0, 1000),
            ("2026-12-18", 102.0, 103.0, 101.0, 103.0, 1000),
        ]
        # expanding mean: 100.0 → 101.0 → (100+102+103)/3 = 101.6667
        md = (
            _s("close_50_sma", [("2026-12-18", 101.6667), ("2026-12-17", 101.0)])
            + _s("close_200_sma", [("2026-12-18", 101.6667), ("2026-12-17", 101.0)])
        )
        md += "\n".join(
            f"{d} {o:.2f} {h:.2f} {lo:.2f} {c:.2f} {v}" for d, o, h, lo, c, v in rows
        )
        md += "\n### close_10_ema\n```\n2026-12-18: 103.0\n```\n"
        lines = ds.build_iron_law_lines(md, rows, {"close_50_sma": 101.6667}, 3)
        text = "\n".join(lines)
        assert "真阳性" in text
        assert "全部与 K 线表吻合" in text
        assert "禁止**把它当作「50 日线」" in text

    def test_insufficient_bars_skip_is_explicit(self):
        rows = [("2026-12-18", 1, 2, 0.5, 1.5, 10)] * 5
        lines = ds.build_iron_law_lines("最近 5 根 K 线\n", rows, {}, None)
        text = "\n".join(lines)
        assert "跳过：可用 K 线根数不可判定" in text
        assert "真阳性" not in text


@pytest.mark.unit
class TestSectionBuilders:
    def test_recent_bars_and_volume_ratio(self):
        rows = [
            ("2026-12-16", 1, 2, 1, 2, 1_000_000),
            ("2026-12-17", 1, 2, 1, 2, 2_000_000),
            ("2026-12-18", 1, 2, 1, 2, 3_000_000),
        ]
        lines = ds.build_recent_bars_lines(rows, 4_000_000)
        text = "\n".join(lines)
        assert "B. 最近 3 根 K 线" in text
        assert "20 日均量 4.00M" in text
        assert "最新日量占 20 日均量 75.0%" in text

    def test_momentum_detects_no_bottom_divergence(self):
        rows = [
            ("2026-12-17", 1, 2, 1, 110.0, 10),
            ("2026-12-18", 1, 2, 1, 100.0, 10),
        ]
        md = (
            _s("macd", [("2026-12-18", -1.0), ("2026-12-17", -0.5)])
            + _s("macds", [("2026-12-18", -0.5), ("2026-12-17", -0.4)])
            + _s("macdh", [("2026-12-18", -0.5), ("2026-12-17", -0.1)])
            + _s("rsi", [("2026-12-18", 30.0), ("2026-12-17", 32.0)])
        )
        lines = ds.build_momentum_lines(rows, md)
        text = "\n".join(lines)
        assert "无底背离，属顺势下挫" in text
        assert "位于零轴下方" in text

    def test_valuation_erp_and_missing_treasury(self):
        base = (
            "## 3. 基本面快照\n```\nMarket Cap: 1000\n"
            "PE Ratio (TTM): 20.0\nEPS (TTM): 5.0\nForward PE: 18.0\n```\n"
            "（30天）ATM IV 55.00%\n"
        )
        lines = ds.build_valuation_lines(base, 100.0, 40.0)
        text = "\n".join(lines)
        assert "ERP 不计算" in text
        assert "VRP = ATM IV − HV20): 55.00% − 40.00% = +15.00pp" in text

        with_ust = base + (
            "### 10y_treasury\n```\n**Latest:** 2.50 (2026-12-17) | x\n```\n"
        )
        lines2 = ds.build_valuation_lines(with_ust, 100.0, 40.0)
        text2 = "\n".join(lines2)
        assert "股权风险溢价 (ERP): 5.00% − 2.50% = +2.50pp" in text2

    def test_financial_lines_negative_net_income_ratios_na(self):
        md = (
            "## 4.1 利润表（年度）\n\n```\n,2025,2024\n"
            "Total Revenue,100,80\nNet Income,-42,-10\n```\n\n"
            "## 4.3 现金流量表（年度）\n\n```\n,2025,2024\n"
            "Operating Cash Flow,-2.6,-5\nCapital Expenditure,-0.2,-0.1\n"
            "Free Cash Flow,-2.8,-5.1\n```\n"
        )
        text = "\n".join(ds.build_financial_lines(md))
        assert "OCF/净利 = N/A" in text
        assert "FCF/净利 = N/A" in text
        assert "资本开支/OCF = N/A" in text
        assert "利润未完全转化为现金" not in text

    def test_financial_balance_sheet_self_check(self):
        md = (
            "## 4.2 资产负债表（年度）\n\n```\n,2025,2024\n"
            "Total Assets,100000000000,80000000000\n"
            "Current Liabilities,20000000000,15000000000\n"
            "Total Non Current Liabilities Net Minority Interest,30000000000,25000000000\n"
            "Stockholders Equity,50000000000,40000000000\n```\n"
        )
        text = "\n".join(ds.build_financial_lines(md))
        assert "总负债 50.0B" in text
        assert "L+E = 100.0B vs 总资产 100.0B" in text
        assert "报表自洽" in text

    def test_insider_truncation_declared(self):
        body = "\n".join(f"row-{i}" for i in range(25))
        md = f"## 8. 内部人交易\n{body}\n"
        text = "\n".join(ds.build_insider_lines(md, "TST_2026-12-18.md"))
        assert "仅显示前 22 行，本节共 25 行" in text
        assert "不要据本截断视图下结论" in text
        assert "TST_2026-12-18.md" in text

    def test_price_section_dual_date_intraday_warning(self):
        md = (
            "关键统计:\n  - latest_close: 123.62\n\n"
            + _s("close_10_ema", [("2026-12-14", 134.56)])
            + "\n`regularMarketPrice` = 120.775\n"
            "实时字段所属常规交易时段：2026-12-15\n"
            "盘中价（**非收盘**）\n"
        )
        lines, ctx = ds.build_price_section(md, "2026-12-15")
        text = "\n".join(lines)
        assert ctx["ind_latest_date"] == "2026-12-14"
        assert "比最新交易日（2026-12-15）**旧 1 个交易日**" in text
        assert "不得用作止损 / 目标 / 估值锚点" in text
        assert "唯一**可用于收盘级判断的价格" in text
