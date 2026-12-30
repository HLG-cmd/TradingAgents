# created: 2026-12-30
# usage: ./.venv/Scripts/python.exe -m pytest tests/quant/test_value_radar_pro.py -q
"""价值雷达 Pro 升级（三轨估值 / 银行保险REIT独立模型 / 事件排雷 / 基本面与时机彻底解耦）纯离线单测。"""
from __future__ import annotations

import re
import shutil
import subprocess

import pandas as pd
import pytest

from quant import (
    value_radar_core as core,
    value_radar_events as vev,
    value_radar_html as vhtml,
    value_radar_models as vmod,
    value_radar_pro_enrich as vpro,
)


def _bull_closes(n: int = 65, start: float = 100.0, step: float = 0.15) -> tuple[float, ...]:
    return tuple(round(start + i * step, 2) for i in range(n))


def _overheat_closes() -> tuple[float, ...]:
    return tuple([100.0] * 58 + [101.0, 102.0, 104.0, 108.0, 114.0, 117.0, 120.0])


def _bear_closes(n: int = 65, start: float = 130.0, step: float = 0.35) -> tuple[float, ...]:
    return tuple(round(start - i * step, 2) for i in range(n))


def _base_us(**overrides) -> core.StockMetrics:
    d = {
        "ticker": "ACME", "market": "US", "name": "Acme Corp",
        "sector": "Technology", "industry": "Software",
        "price": 109.6, "market_cap": 30e9, "daily_turnover": 150e6,
        "pe_ttm": 18.0, "pe_norm": 18.0, "pe_fwd": 15.0, "fwd_eps_growth_pct": 20.0, "analyst_count": 15,
        "pb": 3.2, "pb_pct_5y": 35.0, "roe_pct": 24.0, "roic_pct": 18.0,
        "net_margin_pct": 22.0, "gross_margin_pct": 60.0, "debt_assets_pct": 30.0,
        "ocf_ni_ratio": 1.15, "fcf_yield_pct": 5.8, "fcf_ex_sbc_yield_pct": 5.2,
        "div_yield_pct": 1.0, "rev_cagr3_pct": 15.0, "ni_cagr3_pct": 16.0,
        "ret_20d_pct": 4.0, "bench_ret_20d_pct": 1.0, "closes": _bull_closes(),
        "eq_ok": True, "f_score": 7, "f_score_max": 9, "fcf_pos_years_3y": 3,
        "interest_coverage": 15.0, "data_sources": ("yfinance", "earnings_quality", "sec_edgar"),
    }
    d.update(overrides)
    return core.StockMetrics(**d)


def _base_cn(**overrides) -> core.StockMetrics:
    d = {
        "ticker": "600036.SS", "market": "CN", "name": "招商银行",
        "sector": "银行", "industry": "股份制银行",
        "price": 44.0, "market_cap": 11000e8, "daily_turnover": 30e8,
        "pe_ttm": 7.3, "pe_norm": 7.3, "pe_fwd": 6.8, "fwd_eps_growth_pct": 7.4, "analyst_count": 22,
        "pb": 0.94, "pb_pct_5y": 28.0, "roe_pct": 14.5, "net_margin_pct": 38.0,
        "div_yield_pct": 4.8, "payout_ratio_pct": 35.0, "np_to_cut_ratio": 1.01,
        "npl_ratio_pct": 0.94, "provision_coverage_pct": 389.4, "capital_adequacy_pct": 18.65,
        "f_score": 6, "f_score_max": 7, "ret_20d_pct": 3.0, "bench_ret_20d_pct": 0.5,
        "closes": _bull_closes(start=40.0, step=0.06), "data_sources": ("westock", "eastmoney", "hithink"),
    }
    d.update(overrides)
    return core.StockMetrics(**d)


@pytest.mark.unit
class TestThreeTrackValuationAndProEnrich:
    def test_em_consensus_ntm_interpolation_and_guards(self):
        row = {
            "RATING_ORG_NUM": 30,
            "YEAR1": 2025, "YEAR_MARK1": "A", "EPS1": 5.0,
            "YEAR2": 2026, "YEAR_MARK2": "E", "EPS2": 6.0,
            "YEAR3": 2027, "YEAR_MARK3": "E", "EPS3": 7.2,
        }
        # 年中 2026-07-02：NTM EPS ≈ 0.5*6.0 + 0.5*7.2 = 6.6 -> PE_fwd ≈ 66 / 6.6 = 10.0x
        pe_f, fg, cnt = vpro.parse_em_consensus_row(row, price=66.0, pe_ttm=11.0, as_of="2026-07-02")
        assert cnt == 30 and pe_f == pytest.approx(10.0, abs=0.1) and fg == pytest.approx(20.0, abs=0.1)
        # 机构数 <3 拒绝
        low_org = {**row, "RATING_ORG_NUM": 2}
        assert vpro.parse_em_consensus_row(low_org, 66.0, 11.0, "2026-07-02")[0] is None
        # 10 倍拆股错位保护（隐含 TTM EPS=0.66 vs 预期 EPS=6.6）
        assert vpro.parse_em_consensus_row(row, 66.0, 100.0, "2026-07-02")[0] is None

    def test_forward_earnings_cliff_reject_warn_and_no_pe_dilution(self):
        # 盈利断崖：pe_fwd=28 vs pe_ttm=16 (1.75x >= 1.45x 且 12 家覆盖) -> 硬拦截
        cliff = _base_us(ticker="CLIFF", pe_ttm=16.0, pe_norm=16.0, pe_fwd=28.0, fwd_eps_growth_pct=-42.9, analyst_count=12)
        # 轻度下修：pe_fwd=20.5 vs pe_ttm=16 (1.28x) -> 软警示放行
        mild = _base_us(ticker="MILD", pe_ttm=16.0, pe_norm=16.0, pe_fwd=20.5, fwd_eps_growth_pct=-22.0, analyst_count=10)
        # 乐观前瞻绝不能拉低 effective_pe 让昂贵股(TTM=35x, Fwd=20x)混入 GARP
        expensive = _base_us(ticker="EXP", pe_ttm=35.0, pe_norm=35.0, pe_fwd=20.0, fwd_eps_growth_pct=75.0, analyst_count=20)
        # 真实前瞻消化(18x -> 15x, +20%) 贴标签
        good = _base_us(ticker="GOOD", pe_ttm=18.0, pe_norm=18.0, pe_fwd=15.0, fwd_eps_growth_pct=20.0, analyst_count=15)

        out = core.run_radar_funnel([cliff, mild, expensive, good], as_of="2026-12-30", us_rf_yield_pct=4.5)
        garp = {r.ticker: r for r in out.garp_rows}
        rej = {r.ticker: "；".join(r.garp_reasons) for r in out.rejected_rows}
        assert "CLIFF" not in garp and "前瞻盈利断崖" in rej["CLIFF"]
        assert "EXP" not in garp and "估值偏贵" in rej["EXP"]
        assert "MILD" in garp and any("预测PE高于TTM" in w for w in garp["MILD"].warnings)
        assert "GOOD" in garp and "前瞻估值消化" in garp["GOOD"].attribution_tags

    def test_us_forward_growth_identity_enrichment(self):
        m = _base_us(pe_ttm=20.0, pe_fwd=16.0, fwd_eps_growth_pct=None)
        res = vpro.enrich_us_forward_growth([m])[0]
        assert res.fwd_eps_growth_pct == pytest.approx(25.0, abs=0.1)


@pytest.mark.unit
class TestIndependentSectorModels:
    def test_bank_pb_roe_model_rejects_overvalued_pb_and_scores_discount(self):
        good_bank = _base_cn(ticker="600036.SS", pb=0.94, roe_pct=14.5)
        overvalued_bank = _base_us(
            ticker="OVERBK", sector="Financial Services", industry="Banks - Regional",
            pe_ttm=11.0, pe_norm=11.0, pe_fwd=10.5, pb=3.5, roe_pct=11.5,
            div_yield_pct=2.5, shareholder_yield_pct=7.5,
        )
        out = core.run_radar_funnel([good_bank, overvalued_bank], as_of="2026-12-30", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        val = {r.ticker: r for r in out.value_rows}
        rej = {r.ticker: "；".join(r.value_reasons) for r in out.rejected_rows}
        assert "600036.SS" in val
        b = val["600036.SS"]
        assert b.valuation_model == "bank" and b.fair_pb is not None and 1.1 <= b.fair_pb <= 1.8
        assert b.pb_roe_discount_pct is not None and -40.0 <= b.pb_roe_discount_pct <= -15.0
        assert any("理论PB折价" in t for t in b.attribution_tags)
        assert "OVERBK" not in val and "银行PB高于PB-ROE合理值" in rej["OVERBK"]

    def test_insurance_model_solvency_loss_ratio_and_zero_bank_npl_confusion(self):
        # 东财 Q3 偿付为空、H1 有值 198.1%，必须跨近 4 季提取且算 NBV 同比
        em_ins_rows = [
            {"REPORT_DATE": "2026-09-30", "SOLVENCY_AR": None, "NBV_LIFE": 30e9},
            {"REPORT_DATE": "2026-06-30", "SOLVENCY_AR": 198.1, "NBV_LIFE": 24e9},
            {"REPORT_DATE": "2025-09-30", "SOLVENCY_AR": None, "NBV_LIFE": 25e9},
        ]
        parsed = vpro.parse_cn_insurer_fields(em_ins_rows, "2026-12-30")
        assert parsed["solvency_ratio_pct"] == 198.1 and parsed["nbv_yoy_pct"] == pytest.approx(20.0, abs=0.1)

        assert vmod.classify_valuation_model("非银金融", "非银金融", "中国平安", "financial", "601318.SS") == "insurance"
        assert vmod.classify_valuation_model("非银金融", "非银金融", "中国太保", "financial", "601601.SS") == "insurance"
        assert vmod.classify_valuation_model("银行", "银行", "平安银行", "financial", "000001.SZ") == "bank"
        cn_ins_ok = _base_cn(
            ticker="601318.SS", name="中国平安", sector="保险", industry="保险",
            pe_ttm=10.8, pe_norm=10.8, pe_fwd=9.8, pb=1.05, roe_pct=13.5, roe_med_5y_pct=13.0,
            div_yield_pct=4.5, npl_ratio_pct=None, provision_coverage_pct=None, capital_adequacy_pct=None,
            solvency_ratio_pct=198.1, nbv_yoy_pct=20.0,
        )
        cn_ins_weak = _base_cn(
            ticker="601999.SS", name="弱偿付险企", sector="保险", industry="保险",
            pe_ttm=9.0, pe_norm=9.0, pe_fwd=9.0, pb=0.9, roe_pct=12.0, div_yield_pct=4.5,
            npl_ratio_pct=None, provision_coverage_pct=None, capital_adequacy_pct=None,
            solvency_ratio_pct=128.0,
        )
        us_ins_bad_lr = _base_us(
            ticker="BADINS", sector="Financial Services", industry="Insurance - Property & Casualty",
            pe_ttm=11.0, pe_norm=11.0, pe_fwd=11.0, pb=1.5, roe_pct=14.0,
            div_yield_pct=2.0, shareholder_yield_pct=7.5, ins_loss_ratio_pct=92.5,
        )
        out = core.run_radar_funnel([cn_ins_ok, cn_ins_weak, us_ins_bad_lr], as_of="2026-12-30", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        val = {r.ticker: r for r in out.value_rows}
        rej = {r.ticker: "；".join(r.value_reasons) for r in out.rejected_rows}
        assert "601318.SS" in val and val["601318.SS"].valuation_model == "insurance"
        assert "险企偿付已核" in val["601318.SS"].data_coverage
        assert not any("不良率" in w for w in val["601318.SS"].warnings)  # 保险绝不混出银行不良率警告
        assert "601999.SS" not in val and "综合偿付能力不足" in rej["601999.SS"]
        assert "BADINS" not in val and "赔付率过高" in rej["BADINS"]

    def test_reit_nareit_ffo_sign_convention_and_model_gates(self):
        # 间接法现金流表：出售房产收益为负(-136M)，相加即扣除收益；减值为正(+471M)，相加即加回减值
        cf = pd.DataFrame({
            "2025-12-31": {
                "Net Income From Continuing Operations": 1070.0,
                "Depreciation And Amortization": 2524.0,
                "Asset Impairment Charge": 471.0,
                "Operating Gains Losses": -136.0,
                "Operating Cash Flow": 3995.0,
            }
        })
        ffo, src = vpro.compute_reit_nareit_ffo(None, cf)
        assert src == "NAREIT_FFO_FY" and ffo == pytest.approx(3929.0, abs=0.5)

        # 优质 REIT (O 型)：GAAP PE=41x 但实算 P/FFO=13.3x、FFO收益率=7.5%、股息/FFO=73% -> 过审！
        good_reit = _base_us(
            ticker="O", sector="Real Estate", industry="REIT - Retail",
            pe_ttm=41.0, pe_norm=41.0, pe_fwd=None, pb=1.4, pb_pct_5y=22.0,
            div_yield_pct=5.5, fcf_yield_pct=6.5, interest_coverage=3.8, share_dilution_3y_pct=2.0,
            p_ffo=13.3, ffo_yield_pct=7.52, div_to_ffo_pct=73.1, ffo_source="NAREIT_FFO_TTM",
        )
        # 昂贵且超派 REIT：P/FFO=22x 且股息/FFO=105% -> 硬拦截
        bad_reit = _base_us(
            ticker="EXP_R", sector="Real Estate", industry="REIT - Industrial",
            pe_ttm=35.0, pe_norm=35.0, pe_fwd=None, pb=2.2, pb_pct_5y=55.0,
            div_yield_pct=4.8, fcf_yield_pct=5.0, interest_coverage=3.5, share_dilution_3y_pct=1.0,
            p_ffo=22.0, ffo_yield_pct=4.55, div_to_ffo_pct=105.5, ffo_source="NAREIT_FFO_TTM",
        )
        out = core.run_radar_funnel([good_reit, bad_reit], as_of="2026-12-30", us_rf_yield_pct=5.0)
        val = {r.ticker: r for r in out.value_rows}
        rej = {r.ticker: "；".join(r.value_reasons) for r in out.rejected_rows}
        assert "O" in val and val["O"].valuation_model == "reit" and val["O"].p_ffo == 13.3
        assert "REIT·FFO已核" in val["O"].data_coverage
        assert "EXP_R" not in val and "P/FFO" in rej["EXP_R"] and "派息超FFO覆盖" in rej["EXP_R"]


@pytest.mark.unit
class TestEventRedFlagLayerAndDecoupledScoring:
    def test_cn_and_us_event_classification_and_anti_false_positive_guards(self):
        # 1) A 股良性/否定公告不得误杀（含平安获金融监管总局核准、减持完毕、未受行政处罚）
        benign_cn = [
            {"notice_date": "2026-12-17", "title": "中国平安关于职工董事任职资格获国家金融监督管理总局核准的公告"},
            {"notice_date": "2026-12-10", "title": "关于公司及子公司近三年未受行政处罚的说明公告"},
            {"notice_date": "2026-12-25", "title": "驰宏锌锗关于全资子公司及相关当事人收到撤销行政处罚决定书的公告"},
            {"notice_date": "2026-12-05", "title": "关于部分案件不构成重大诉讼的说明"},
            {"notice_date": "2026-12-01", "title": "关于控股股东减持计划实施完毕暨终止减持的公告"},
            {"notice_date": "2026-01-01", "title": "证监会立案调查公告（超90天旧公告不触发）"},
        ]
        res_clean = vev.classify_cn_announcements(benign_cn, "2026-12-30")
        assert res_clean.status == "CLEAR" and not res_clean.red_flags and not res_clean.yellow_flags

        # 2) A 股真红牌 + 真黄牌
        bad_cn = [
            {"notice_date": "2026-12-20", "title": "关于收到中国证监会立案告知书的公告"},
            {"notice_date": "2026-12-15", "title": "关于收到上交所监管工作问询函的公告"},
        ]
        res_red = vev.classify_cn_announcements(bad_cn, "2026-12-30")
        assert res_red.status == "RED" and len(res_red.red_flags) == 1 and len(res_red.yellow_flags) == 1

        # 3) 美股 SEC 8-K 红/黄牌 + 常规 5.02/2.02 不误报 + 新闻否定词护栏
        us_clean = vev.classify_us_events(
            [("2026-12-15", "2.02,5.02,7.01,9.01"), ("2026-05-01", "4.02")],
            [("2026-12-20", "Company wins lawsuit as class action dismissed by court")],
            "2026-12-30",
        )
        assert us_clean.status == "CLEAR"

        us_yellow = vev.classify_us_events(
            [("2026-12-10", "2.05,2.06")],
            [("2026-12-28", "Intuit CFO sells 97% of shares amid pressure")],
            "2026-12-30",
        )
        assert us_yellow.status == "YELLOW" and len(us_yellow.yellow_flags) >= 2

        us_red = vev.classify_us_events([("2026-12-01", "4.02")], [], "2026-12-30")
        assert us_red.status == "RED" and "4.02" in us_red.red_flags[0]

    def test_event_red_card_demotes_candidate_and_promotes_overflow_bank(self):
        banks = [
            _base_cn(ticker=f"60000{i}.SS", name=f"优质行{i}", roe_pct=15.0 - i * 0.4, market_cap=(2000 + i * 100) * 1e8)
            for i in range(1, 6)
        ]
        ev_map = {
            ("CN", "600001.SS"): vev.EventAudit(status="RED", red_flags=("[2026-12-20] 监管立案调查: 测试",)),
            ("CN", "600002.SS"): vev.EventAudit(status="YELLOW", yellow_flags=("[2026-12-18] 监管问询函: 测试",)),
        }
        out = core.run_radar_funnel(banks, as_of="2026-12-30", cn_rf_yield_pct=1.54, events_map=ev_map)
        val_tks = {r.ticker for r in out.value_rows}
        # 600001 红牌淘汰后，第 5 名 600005 自动递补进前 4 银行席位！
        assert "600001.SS" not in val_tks
        assert {"600002.SS", "600003.SS", "600004.SS", "600005.SS"} == val_tks
        b2 = next(r for r in out.value_rows if r.ticker == "600002.SS")
        assert b2.event_status == "YELLOW" and any("事件警示" in w for w in b2.warnings)
        b1_rej = next(r for r in out.rejected_rows if r.ticker == "600001.SS")
        assert b1_rej.event_status == "RED" and any("事件红牌排雷" in x for x in b1_rej.value_reasons)

    def test_fundamental_and_timing_scores_strictly_decoupled_and_html_dom_renders(self):
        # 相同基本面 + 三种不同价格形态 -> fundamental_score 必须 100% 完全一致，timing_score 严格分层
        s_bull = _base_us(ticker="BULL", closes=_bull_closes(), ret_20d_pct=4.5, bench_ret_20d_pct=1.0, drawdown_52w_pct=-2.0)
        s_hot = _base_us(ticker="HOT", closes=_overheat_closes(), ret_20d_pct=20.0, bench_ret_20d_pct=1.0, drawdown_52w_pct=0.0)
        s_bear = _base_us(ticker="BEAR", closes=_bear_closes(), ret_20d_pct=-12.0, bench_ret_20d_pct=1.0, drawdown_52w_pct=-38.0)
        # 相同价格形态 + 不同基本面 -> timing_score 必须 100% 完全一致
        s_bull_alt = _base_us(ticker="ALT", pe_ttm=24.0, pe_norm=24.0, pe_fwd=22.0, roic_pct=14.5, fcf_yield_pct=4.8, fcf_ex_sbc_yield_pct=4.5, closes=_bull_closes(), ret_20d_pct=4.5, bench_ret_20d_pct=1.0, drawdown_52w_pct=-2.0)
        bank = _base_cn()
        out = core.run_radar_funnel([s_bull, s_hot, s_bear, s_bull_alt, bank], as_of="2026-12-30", cn_rf_yield_pct=1.54, us_rf_yield_pct=4.5)
        gm = {r.ticker: r for r in out.garp_rows}
        assert gm["BULL"].fundamental_score == gm["HOT"].fundamental_score == gm["BEAR"].fundamental_score
        assert gm["BULL"].timing_score == gm["ALT"].timing_score
        assert gm["BULL"].timing_score > gm["HOT"].timing_score > gm["BEAR"].timing_score
        assert gm["BULL"].timing_score >= 75.0 and gm["HOT"].timing_score <= 64.0 and gm["BEAR"].timing_score <= 40.0
        assert gm["BULL"].action_quadrant == "⭐ 优先建仓"
        assert gm["ALT"].action_quadrant == "🟢 右侧观察"
        assert gm["HOT"].action_quadrant == "⏳ 优质等回踩"
        assert gm["BEAR"].action_quadrant == "👀 优质等右侧"
        assert vmod.valuation_model_label("bank") == "银行" and vmod.valuation_model_label("reit") == "REIT"
        assert "基本面分" in vhtml._CSV_HEADERS and "时机分" in vhtml._CSV_HEADERS and "REIT_P/FFO" in vhtml._CSV_HEADERS

        # HTML 语法 + Node.js Mock DOM 渲染全部 tab、排序与行展开零异常
        html_doc = vhtml.render_radar_html(out)
        assert "sortBy('fundamental_score')" in html_doc and "sortBy('timing_score')" in html_doc
        if shutil.which("node"):
            m_js = re.search(r"<script>([\s\S]*)</script>", html_doc)
            assert m_js is not None
            harness = (
                "const els={}; function mk(){return {style:{},innerHTML:'',textContent:'',value:'ALL',dataset:{},classList:{toggle(){}}};}"
                "const document={getElementById(id){return els[id]||(els[id]=mk());},querySelectorAll(){return [];},addEventListener(e,cb){if(e==='DOMContentLoaded') cb();}};"
                "const navigator={clipboard:{writeText(){}}};"
                + m_js.group(1)
                + "\nsetTab('garp'); toggleRow('US:BULL'); sortBy('timing_score'); sortBy('fundamental_score');"
                "setTab('value'); toggleRow('CN:600036.SS'); setTab('rejected'); setTab('pending'); setTab('etf');"
                "if(!els['tbody'].innerHTML) throw new Error('empty tbody');"
            )
            res = subprocess.run(["node"], input=harness, text=True, encoding="utf-8", capture_output=True)
            assert res.returncode == 0, res.stderr

    def test_pro_audit_regressions_nonbank_life_ins_yellow_quad_nbix_neu_adr_and_rounding(self, tmp_path):
        """审计全量回归：非银行金融不误归银行、缺失分析师数降级警示、寿险/财险分轨、YELLOW禁标优先建仓、GARP微跌不归零、ADR跨币种/ADS折算、舍入零矛盾。"""
        from quant import value_radar_data as vdata

        # 1) 「非银行金融」归 fin_other 且行业名归一化为「非银金融」，不再被 "银行" 子串误归 bank
        assert vmod.classify_valuation_model("非银行金融", "证券", "华安证券", "financial", "600909.SS") == "fin_other"
        assert vmod.classify_valuation_model("非银行金融", "多元金融", "江苏金租", "financial", "600901.SS") == "fin_other"
        assert vmod.classify_valuation_model("银行", "股份制银行", "平安银行", "financial", "000001.SZ") == "bank"
        assert vmod.normalize_cn_sector_name("非银行金融") == "非银金融"

        # 2) 前瞻断崖缺失机构覆盖数（如 NEU）降级软警示而非硬拦
        neu = _base_us(ticker="NEU", pe_ttm=14.1, pe_norm=14.1, pe_fwd=26.9, analyst_count=None)
        # 3) GARP 单季净利微跌(-3.9%，如 NBIX) 不发 PEG合理，但按65折保留成长分（不再归零掉到29分）
        nbix = _base_us(ticker="NBIX", pe_ttm=22.0, pe_norm=22.0, pe_fwd=14.0, rev_cagr3_pct=24.3, ni_cagr3_pct=30.0, ni_yoy_pct=-3.9, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0)
        # 4) 寿险 PRI 不因 27% 赔付率吃满 20 分，与财险 HIG 区分建模
        pri = _base_us(ticker="PRI", name="Primerica, Inc.", sector="Financial Services", industry="Insurance - Life", pe_ttm=11.0, pe_norm=11.0, pe_fwd=10.5, pb=2.2, roe_pct=22.0, roe_med_5y_pct=18.0, div_yield_pct=2.0, shareholder_yield_pct=8.0, ins_loss_ratio_pct=27.1)
        # 5) REIT 股息 5.058% vs rf 5.060%（保留2位均为 5.06%）不得出现「5.06%低于5.06%」自相矛盾，且缺 5Y PB 必发警示
        maa = _base_us(ticker="MAA", sector="Real Estate", industry="REIT - Residential", pe_ttm=26.0, pe_norm=26.0, pe_fwd=None, pb=2.1, pb_pct_5y=None, div_yield_pct=5.058, fcf_yield_pct=6.5, interest_coverage=4.0, share_dilution_3y_pct=0.5, p_ffo=14.0, ffo_yield_pct=7.14, div_to_ffo_pct=70.8)
        # 6) YELLOW 事件严禁输出「⭐ 优先建仓」，且 CSV 中文化状态并带来源与条数
        ev_map = {
            ("US", "NBIX"): vev.EventAudit(status="YELLOW", yellow_flags=("[2026-12-29] 高管异动: 测试",), checked_sources=("sec_8k", "yahoo_rss"), checked_count=7),
        }
        out = core.run_radar_funnel([neu, nbix, pri, maa], as_of="2026-12-30", us_rf_yield_pct=5.06, events_map=ev_map)
        garp = {r.ticker: r for r in out.garp_rows}
        val = {r.ticker: r for r in out.value_rows}
        assert "NEU" in garp and any("降级软警示" in w for w in garp["NEU"].warnings)
        assert "NBIX" in garp and "PEG合理" not in garp["NBIX"].attribution_tags and garp["NBIX"].fundamental_score >= 45.0
        assert garp["NBIX"].action_quadrant == "🟡 右侧警示复核" and garp["NBIX"].event_checked_count == 7
        assert "PRI" in val and any("寿险" in t for t in val["PRI"].attribution_tags)
        assert "MAA" in val and not any("5.06%)低于10Y无风险利率(5.06%)" in w for w in val["MAA"].warnings)
        assert any("缺5Y_PB分位" in w for w in val["MAA"].warnings)

        csvs = vhtml.export_radar_csvs(out, tmp_path, "pro_reg")
        txt = csvs["candidates_csv"].read_text(encoding="utf-8-sig")
        assert "事件核验来源" in txt and "警示" in txt and "sec_8k+yahoo_rss(7条)" in txt

        # 7) ADR PB(含 HSBC 1:5 ADS 即使 fin_fx=1.0) 与静态行业兜底表
        hsbc = _base_us(ticker="HSBC", pb=6.18, market_cap=180e9, fin_to_usd_fx=1.0)
        fixed_hsbc = vdata._apply_statement_quality(hsbc, {"latest_equity_raw": 185e9})
        assert fixed_hsbc.pb == pytest.approx(0.97, abs=0.05)
        assert vdata._US_ADR_SECTOR_FALLBACK["HSBC"][0] == "Financial Services"
        assert vdata._US_ADR_SECTOR_FALLBACK["TCOM"][0] == "Consumer Cyclical"
