# created: 2026-12-23
# usage: ./.venv/Scripts/python.exe -m pytest tests/test_wb_collect_a_etf_pure.py -q
"""`collect_a_etf.py` 拆分出的纯渲染/解析函数与离线主流程回归。"""
from __future__ import annotations

import json
import types

import pytest

from wb_analysis import collect_a_etf as ce


def _table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


@pytest.mark.unit
class TestArgParserAndParsing:
    def test_arg_parser_defaults_and_modes(self):
        ap = ce._build_arg_parser()
        args = ap.parse_args([])
        assert args.ticker == "512400.SS"
        assert args.mode is None
        args2 = ap.parse_args(["--ticker", "515100", "--mode", "strategy"])
        assert args2.ticker == "515100" and args2.mode == "strategy"

    def test_parse_etf_tables_handles_missing_channels(self):
        raw = {
            "quote": _table(["price", "chg_ytd"], [["1.50", "4.0"]]),
            "technical": _table(["MA_5", "RSI_6"], [["1.48", "72.5"]]),
            "chip": _table(["chipAvgCost"], [["1.41"]]),
        }
        quote, overview, technical, chip, fund_flow, profile = ce._parse_etf_tables(raw)
        assert quote["price"] == "1.50"
        assert technical["MA_5"] == "1.48"
        assert chip["chipAvgCost"] == "1.41"
        assert overview == {} and fund_flow == {} and profile == {}


@pytest.mark.unit
class Test52wAndYtdResolution:
    def test_fallback_from_kline_and_previous_year_close(self):
        quote = {"price": "1.50"}  # 无 high_52week / low_52week / chg_ytd
        kline = _table(["date", "open", "last", "high", "low", "volume"], [
            ["2026-11-28", "1.49", "1.50", "1.52", "1.47", "100"],
            ["2026-11-27", "1.47", "1.49", "1.51", "1.46", "100"],
            ["2025-12-31", "1.20", "1.25", "1.26", "1.19", "80"],
        ])
        raw = {"kline": kline}
        high52, low52, ytd, kl_src, ytd_src = ce._resolve_etf_52w_ytd(
            quote, raw, "2026-11-28", 1.50)
        assert high52 == 1.52 and low52 == 1.19
        assert "自 K 线 250 根复算" in kl_src
        # YTD 基准 = 2025-12-31 收盘 1.25（不是当年第一根）
        assert ytd == pytest.approx(20.0)
        assert "基准 2025-12-31 收盘 1.25" in ytd_src

    def test_quote_fields_win_when_present(self):
        quote = {"price": "1.50", "high_52week": "1.60", "low_52week": "1.10",
                 "chg_ytd": "7.5"}
        high52, low52, ytd, kl_src, ytd_src = ce._resolve_etf_52w_ytd(
            quote, {}, "2026-11-28", 1.50)
        assert (high52, low52, ytd, kl_src, ytd_src) == (1.60, 1.10, 7.5, "", "")


@pytest.mark.unit
class TestHealthAndRendering:
    def test_channel_health_counts_and_structural_gaps(self):
        raw = {"quote": "x", "kline": "x", "news": "<westock error>"}
        n_ok, n_total, bad_str = ce._etf_channel_health(raw, "2026-11-28", "industry")
        assert n_ok == 2 and n_total == 3
        assert "news=unavailable" in bad_str
        assert "option_structure=A股行业/策略ETF无场内期权" in bad_str
        assert "social:StockTwits=海外社媒对A股标的不适用" in bad_str

    def test_intro_by_mode(self):
        meta = {"sector_name": "有色金属", "track_name": "中证红利低波动100"}
        commodity = "\n".join(ce._render_etf_intro(
            "518880", "2026-11-28", "sh518880", "黄金ETF华安", 10, 10, "无",
            "commodity", meta, {}, None))
        assert "商品型 ETF 不适用" in commodity
        assert "不输出**这些字段" in commodity
        strategy = "\n".join(ce._render_etf_intro(
            "515100", "2026-11-28", "sh515100", "红利低波", 10, 10, "无",
            "strategy", meta, {}, "cs930955"))
        assert "不套用申万行业财务通道" in strategy
        assert "中证红利低波动100" in strategy

    def test_quote_section_marks_t_minus_1_size_and_ytd(self):
        quote = {"price": "1.50", "chg_5d": "2.0", "chg_60d": "5.0"}
        overview = {"etfSize": "123.75", "etfDisc": "0.10", "totalAsset": "150"}
        raw = {"kline": _table(["date", "last", "high", "low"], [
            ["2026-11-28", "1.50", "1.52", "1.47"],
            ["2026-11-27", "1.49", "1.51", "1.46"],
        ])}
        lines = ce._render_etf_quote_section(
            quote, overview, raw, "2026-11-28", 1.50, 1.52, 1.47, 3.5,
            "（**自 K 线 250 根复算**）", "（基准 2025-12-31 收盘 1.34）")
        text = "\n".join(lines)
        assert "`etfSize` 为 **T−1（上一交易日结算后）规模**" in text
        assert "ETF折溢价率: 0.10% (溢价)" in text
        assert "年初至今(YTD): +3.50%（基准 2025-12-31 收盘 1.34）" in text
        assert "### 日K线历史序列 (2 根，含 2026-11-28 收盘)" in text

    def test_technical_chip_section_notes_are_data_driven(self):
        quote = {"price": "1.50"}
        technical = {"MA_5": "1.48", "BOLL_UPPER": "1.60", "BOLL_MID": "1.45",
                     "BOLL_LOWER": "1.30", "RSI_6": "72.5", "KDJ_J": "105",
                     "DIF": "0.03", "DEA": "0.02", "MACD": "0.01"}
        chip = {"chipAvgCost": "1.41", "chipProfitRate": "80.0",
                "chipConcentration70": "11.0", "chipConcentration90": "22.0"}
        text = "\n".join(ce._render_etf_technical_chip(quote, technical, chip, "2026-11-28", 1.50))
        assert "RSI_6:  72.5 (> 70 超买区间)" in text
        assert "J: 105 (> 100 极度超买区间)" in text
        assert "80.00% 的持仓处于浮盈状态" in text
        assert "现价距下轨: +15.38%" in text

    def test_summary_json_retail_flow_and_health(self):
        quote = {"price": "1.50", "chg_5d": "2.1"}
        technical = {"closePrice": "1.50", "MA_5": "1.48"}
        overview = {"peTtm": "12.0", "etfSize": "123.75"}
        chip = {"chipAvgCost": "1.41"}
        fund_flow = {"MainNetFlow": "100", "RetailInFlow": "30", "RetailOutFlow": "12"}
        raw = {"quote": "ok", "kline": "<westock error>"}
        data = ce.build_etf_summary_json(
            "512400.SS", "2026-11-28", "industry", "有色ETF", {},
            quote, overview, technical, chip, fund_flow, raw, 1, 2)
        assert data["fund_flow"]["retail_net_flow"] == 18.0
        assert data["price_stats"]["latest_close"] == 1.5
        assert data["valuation"]["pe_ttm"] == 12.0
        assert data["channel_health"] == {"quote": "ok", "kline": "unavailable"}
        json.dumps(data, ensure_ascii=False)


@pytest.mark.unit
class TestMainOfflineFixture:
    def test_main_industry_writes_md_and_json(self, tmp_path, monkeypatch, capsys):
        fake_westock = tmp_path / "westock.exe"
        fake_westock.write_text("x", encoding="utf-8")
        out = tmp_path / "out"
        out.mkdir()
        fixtures = {
            "quote": _table(
                ["price", "prev_close", "open", "high", "low", "change_percent",
                 "change", "volume", "amount", "turnover_rate", "volume_ratio",
                 "chg_5d", "chg_10d", "chg_20d", "chg_60d"],
                [["1.010", "1.000", "1.002", "1.020", "0.990", "1.00", "0.010",
                  "1000", "1010", "1.5", "1.1", "2.0", "3.0", "4.0", "5.0"]]),
            "kline": _table(
                ["date", "open", "last", "high", "low", "volume", "exchange"],
                [["2026-11-28", "1.000", "1.010", "1.020", "0.990", "1000", "1.5%"],
                 ["2025-12-31", "0.900", "0.950", "0.960", "0.940", "700", "1.2%"]]),
            "technical": _table(
                ["closePrice", "MA_5", "BOLL_UPPER", "BOLL_MID", "BOLL_LOWER",
                 "DIF", "DEA", "MACD", "KDJ_K", "KDJ_D", "KDJ_J", "RSI_6"],
                [["1.010", "1.000", "1.050", "0.980", "0.910", "0.01", "0.02",
                  "-0.01", "55", "52", "61", "72.5"]]),
            "chip": _table(["chipAvgCost", "chipProfitRate"],
                           [["0.980", "80.0"]]),
            "fund_flow": _table(["MainNetFlow", "RetailInFlow", "RetailOutFlow"],
                                [["100", "10", "30"]]),
            "etf_overview": _table(
                ["etfSize", "etfDisc", "totalAsset", "peTtm", "peTtmPct", "pb"],
                [["123.75", "0.12", "150.0", "12.0", "40.0", "1.5"]]),
            "etf_holdings": _table(["rank", "name", "weight"], [["1", "甲", "10.0"]]),
            "sector_val": _table(["name", "pe"], [["有色金属", "15.0"]]),
            "sector_fin": _table(["stockCnt", "swLevel", "grossProfitRatioTTM",
                                  "netProfitYoY"], [["120", "sw1", "20.0", "10.0"]]),
            "sector_fore": _table(["name"], [["有色金属"]]),
            "macro_term_spread": _table(
                ["EndDate", "Yield10Y", "Yield2Y", "TermSpread"],
                [["2026-11-28", "2.10", "1.50", "60"]]),
            "macro_premium": _table(["EquityPremium"], [["4.85"]]),
            "macro_yield": _table(["YTM_END_DATE", "YTM_YIELD_10Y"],
                                  [["2026-11-28", "2.10"]]),
            "news": _table(["title", "date"], [["行业新闻", "2026-11-28"]]),
        }

        def fake_run(cmd):
            if cmd[0] == "macro":
                return fixtures[{"cn_term_spread": "macro_term_spread",
                                 "cn_premium_value": "macro_premium",
                                 "cn_yield_curve": "macro_yield"}[cmd[2]]]
            if cmd[0] == "etf":
                return fixtures.get("etf_" + cmd[1], "")
            if cmd[0] == "sector":
                return fixtures[{"valuation": "sector_val", "finance": "sector_fin",
                                 "forecast": "sector_fore"}[cmd[1]]]
            return fixtures.get(cmd[0], "")

        dec = types.SimpleNamespace(requested_date="2026-11-28",
                                    effective_date="2026-11-28",
                                    is_intraday=False, now_local=None)
        monkeypatch.setattr(ce, "ROOT", tmp_path)
        monkeypatch.setattr(ce, "EVID_DIR", out)
        monkeypatch.setattr(ce, "WESTOCK", fake_westock)
        monkeypatch.setattr(ce, "run_westock", fake_run)
        monkeypatch.setattr(ce, "fetch_eastmoney_nav", lambda *a, **k: None)
        monkeypatch.setattr(ce, "_clock", types.SimpleNamespace(
            as_of_date=lambda x, tz: x, CN_TZ=None))
        monkeypatch.setattr(ce, "_caliber_gate", types.SimpleNamespace(
            resolve=lambda date, market="A": dec,
            news_asof=lambda d: "2026-11-28",
            rewrite_header=lambda text, **kw: text,
            append_intraday_section=lambda text, **kw: text,
        ))
        rc = ce.main(["--ticker", "512400.SS", "--date", "2026-11-28"])
        assert rc == 0
        md_path = out / "512400.SS_2026-11-28.md"
        js_path = out / "512400.SS_2026-11-28.json"
        assert md_path.exists() and js_path.exists()
        md_text = md_path.read_text(encoding="utf-8")
        assert "# 证据包：512400.SS（A股ETF）· 基准日 2026-11-28" in md_text
        assert "## 1. 行情与价格结构" in md_text
        data = json.loads(js_path.read_text(encoding="utf-8"))
        assert data["type"] == "A_SHARE_ETF"
        assert data["mode"] == "industry"
        assert "证据包生成完毕" in capsys.readouterr().out
