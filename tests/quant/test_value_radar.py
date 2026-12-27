# created: 2026-12-26
# usage: ./.venv/Scripts/python.exe -m pytest tests/quant/test_value_radar.py -q
"""双引擎·双轨「优质被低估」排雷选股雷达（核心引擎/适配器/HTML看板/CLI）纯离线单测。"""
from __future__ import annotations

import csv

import pytest

from quant import (
    value_radar as vr,
    value_radar_core as core,
    value_radar_data as vdata,
    value_radar_etf as vetf,
    value_radar_html as vhtml,
)


def _bull_closes(n: int = 30, start: float = 100.0, step: float = 0.2) -> tuple[float, ...]:
    """温和上行、不超买且低波的日收盘序列，稳定通过铁律 62。"""
    return tuple(round(start + i * step, 2) for i in range(n))


def _bear_closes(n: int = 30, start: float = 120.0, step: float = 0.4) -> tuple[float, ...]:
    """持续下行的日收盘序列，稳定触发铁律 62 左侧观察。"""
    return tuple(round(start - i * step, 2) for i in range(n))


def _good_us_garp(**overrides) -> core.StockMetrics:
    base = {
        "ticker": "ACME",
        "market": "US",
        "name": "Acme Tech",
        "sector": "Technology",
        "industry": "Software",
        "price": 105.8,
        "market_cap": 25e9,
        "daily_turnover": 120e6,
        "pe_ttm": 18.0,
        "pe_norm": 18.5,
        "pb": 3.5,
        "roe_pct": 22.0,
        "roic_pct": 16.5,
        "net_margin_pct": 20.0,
        "debt_assets_pct": 32.0,
        "ocf_ni_ratio": 1.18,
        "fcf_yield_pct": 5.2,
        "div_yield_pct": 0.8,
        "rev_cagr3_pct": 14.5,
        "ni_cagr3_pct": 16.0,
        "drawdown_52w_pct": -15.0,
        "ret_20d_pct": 3.5,
        "bench_ret_20d_pct": 1.0,
        "closes": _bull_closes(),
        "eq_ok": True,
        "data_sources": ("yfinance", "earnings_quality", "sec_edgar"),
    }
    base.update(overrides)
    return core.StockMetrics(**base)


def _good_cn_value(**overrides) -> core.StockMetrics:
    base = {
        "ticker": "600036.SS",
        "market": "CN",
        "name": "招商银行",
        "sector": "银行",
        "industry": "股份制银行",
        "price": 44.09,
        "market_cap": 11000e8,
        "daily_turnover": 33e8,
        "pe_ttm": 7.3,
        "pe_norm": 7.4,
        "pb": 0.94,
        "pb_pct_5y": 28.0,
        "roe_pct": 14.2,
        "net_margin_pct": 38.0,
        "div_yield_pct": 4.8,
        "payout_ratio_pct": 35.0,
        "fcf_yield_pct": None,
        "np_to_cut_ratio": 1.01,
        "ret_20d_pct": 2.0,
        "bench_ret_20d_pct": 0.5,
        "closes": _bull_closes(start=40.0, step=0.12),
        "hithink_pe_ttm": 7.27,
        "hithink_pb": 0.94,
        "data_sources": ("westock", "hithink"),
    }
    base.update(overrides)
    return core.StockMetrics(**base)


@pytest.mark.unit
class TestValueRadarCoreFunnel:
    def test_clean_us_garp_passes_with_bull_gate_and_attribution(self):
        # 3 家同行业，ACME 相对同行 PE 折价
        peers = [
            _good_us_garp(ticker="ACME", pe_ttm=16.0, pe_norm=16.5),
            _good_us_garp(ticker="PEER1", pe_ttm=26.0, pe_norm=26.0),
            _good_us_garp(ticker="PEER2", pe_ttm=32.0, pe_norm=32.0),
        ]
        out = core.run_radar_funnel(peers, as_of="2026-12-26", us_rf_yield_pct=4.2)
        acme = next(r for r in out.garp_rows if r.ticker == "ACME")
        assert acme.garp_passed is True
        assert acme.regime_status == "ALLOW_BULL"
        assert acme.regime_label == "右侧确认"
        assert "错杀成长型" in acme.attribution_tags
        assert "行业折价" in acme.attribution_tags
        assert acme.vs_sector_pe_pct is not None and acme.vs_sector_pe_pct < 0
        assert "wb_analysis/collect.py ACME" in acme.deep_dive_cmd

    def test_left_side_downtrend_marks_watch_left_without_dropping_candidate(self):
        m = _good_us_garp(ticker="LEFT", closes=_bear_closes(), ret_20d_pct=-8.0, bench_ret_20d_pct=1.0)
        out = core.run_radar_funnel([m], as_of="2026-12-26")
        assert len(out.garp_rows) == 1
        row = out.garp_rows[0]
        assert row.regime_status == "WATCH_LEFT"
        assert row.regime_label == "左侧观察"
        assert any("TREND_BROKEN" in v for v in row.regime_vetoes)

    def test_cn_financial_isolated_from_garp_but_passes_deep_value(self):
        bank = _good_cn_value()
        out = core.run_radar_funnel([bank], as_of="2026-12-26", cn_rf_yield_pct=1.52)
        assert not out.garp_rows
        assert len(out.value_rows) == 1
        r = out.value_rows[0]
        assert r.sector_bucket == "financial"
        assert r.div_spread_pct == pytest.approx(3.28, abs=0.01)
        assert "破净防御" in r.attribution_tags
        assert "高息奶牛" in r.attribution_tags
        assert "PEG合理" not in r.attribution_tags  # 未过 GARP 的标的不得泄露 GARP 标签
        assert "collect_a_stock.py --ticker 600036.SS" in r.deep_dive_cmd

    def test_red_flags_catch_fake_cheap_traps(self):
        # 1) 美股收益质量 FAIL (DUOL/GOOG 风格)
        bad_eq = _good_us_garp(ticker="DUOLX", eq_ok=False, eq_reasons=("一次性税收收益占净利 56%",))
        # 2) A 股归母/扣非 >= 1.25 剔除
        bad_cut = _good_cn_value(ticker="600111.SS", np_to_cut_ratio=1.35)
        # 3) 低 ROIC + 高负债杠杆放大假高 ROE（绝不误杀高 ROIC 龙头）
        bad_roe = _good_us_garp(ticker="SHRINK", roe_pct=55.0, roic_pct=12.0, debt_assets_pct=68.0)
        # 4) 周期顶点陷阱 (低 PE + 高 5Y PB 分位)
        bad_cyc = _good_cn_value(
            ticker="601919.SS", sector="航运", industry="航运",
            pe_ttm=6.5, pe_norm=6.5, pb_pct_5y=82.0, ocf_ni_ratio=1.2, fcf_yield_pct=8.0,
        )
        # 5) 现金含金量不足 (非金融 OCF/净利 < 0.8)
        bad_ocf = _good_us_garp(ticker="PAPER", ocf_ni_ratio=0.45)
        # 6) ST 股
        bad_st = _good_cn_value(ticker="000999.SZ", name="*ST测试")
        # 7) 负净资产 (PB <= 0) 绝不得贴「破净防御」且必须硬拦截
        bad_neg_eq = _good_us_garp(ticker="NEGEQ", pe_ttm=14.0, pe_norm=14.0, pb=-35.0, div_yield_pct=5.5, fcf_yield_pct=7.0)

        out = core.run_radar_funnel([bad_eq, bad_cut, bad_roe, bad_cyc, bad_ocf, bad_st, bad_neg_eq], as_of="2026-12-26")
        assert out.garp_rows == [] and out.value_rows == []
        by_tk = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}
        assert "收益质量FAIL" in by_tk["DUOLX"]
        assert "非经常损益占比过高" in by_tk["600111.SS"]
        assert "杠杆放大ROE失真" in by_tk["SHRINK"]
        assert "周期顶点低PE陷阱" in by_tk["601919.SS"]
        assert "现金含金量不足" in by_tk["PAPER"]
        assert "ST/退市风险股" in by_tk["000999.SZ"]
        assert "负净资产" in by_tk["NEGEQ"]
        neg_row = next(r for r in out.rejected_rows if r.ticker == "NEGEQ")
        assert "破净防御" not in neg_row.attribution_tags

    def test_soft_warnings_for_cn_cut_ratio_and_hithink_pe_divergence(self):
        m = _good_cn_value(np_to_cut_ratio=1.15, pe_ttm=7.3, hithink_pe_ttm=10.5)
        out = core.run_radar_funnel([m], as_of="2026-12-26", cn_rf_yield_pct=1.52)
        assert len(out.value_rows) == 1
        ws = "；".join(out.value_rows[0].warnings)
        assert "扣非偏离警示" in ws
        assert "双源PE口径差异" in ws

    def test_us_names_containing_st_are_never_killed_while_cn_st_is_rejected(self):
        """P0 #1 回归护栏：Costco/Mastercard/Morgan Stanley/Cisco 等英文名含 ST 绝不得误杀。"""
        us_bluechips = [
            _good_us_garp(ticker="COST", name="Costco Wholesale Corporation"),
            _good_us_garp(ticker="MA", name="Mastercard Incorporated"),
            _good_us_garp(ticker="CSCO", name="Cisco Systems, Inc."),
            _good_us_garp(ticker="CRWD", name="CrowdStrike Holdings, Inc."),
            _good_us_garp(ticker="MS", name="Morgan Stanley", sector="Financial Services", industry="Capital Markets", pe_ttm=9.0, pe_norm=9.0, div_yield_pct=6.5, fcf_yield_pct=6.0),
        ]
        cn_st_cases = [
            _good_cn_value(ticker="600101.SS", name="ST测试"),
            _good_cn_value(ticker="600102.SS", name="*ST华星"),
            _good_cn_value(ticker="600103.SS", name="S*ST测试"),
            _good_cn_value(ticker="600104.SS", name="退市测试"),
        ]
        out = core.run_radar_funnel([*us_bluechips, *cn_st_cases], as_of="2026-12-26", us_rf_yield_pct=4.2)
        garp_tks = {r.ticker for r in out.garp_rows}
        val_tks = {r.ticker for r in out.value_rows}
        assert {"COST", "MA", "CSCO", "CRWD"} <= garp_tks
        assert "MS" in val_tks
        rej_by_tk = {r.ticker: "；".join(r.value_reasons) for r in out.rejected_rows}
        for tk in ("600101.SS", "600102.SS", "600103.SS", "600104.SS"):
            assert "ST/退市风险股" in rej_by_tk[tk]

    def test_unaudited_and_missing_eq_us_stocks_cannot_pass(self):
        """P0 #3 + #1 回归护栏：未深检分流至 pending（不伪造缺ROE淘汰），深检但缺 eq_ok 进淘汰。"""
        fast_cn = _good_cn_value(ticker="600036.SS", deep_audited=False)
        no_eq_us = _good_us_garp(ticker="NOEQ", eq_ok=None, deep_audited=True)
        fast_us = _good_us_garp(ticker="FASTUS", eq_ok=None, deep_audited=False)
        out = core.run_radar_funnel([fast_cn, no_eq_us, fast_us], as_of="2026-12-26")
        assert out.garp_rows == [] and out.value_rows == []
        pend_by_tk = {r.ticker: "；".join(r.garp_reasons) for r in out.pending_rows}
        rej_by_tk = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}
        assert "未进入本轮深检配额" in pend_by_tk["600036.SS"]
        assert "缺ROIC" not in pend_by_tk["600036.SS"]
        assert "未进入本轮深检配额" in pend_by_tk["FASTUS"]
        assert "未完成美股收益质量深检" in rej_by_tk["NOEQ"]

    def test_value_track_enforces_risk_free_spread_and_rescales_missing_pb_pct(self):
        """P1 #1 + P1 #5 回归护栏：股息低于 10Y 无风险利率不可单靠股息过审；缺 PB 分位不静默扣 10 分。"""
        # 股息 3.5% < 美债 5.0% 且 FCF 3.0% < 5% ⇒ 必须淘汰并给出警示
        low_spread_fail = _good_us_garp(
            ticker="LOWDIV", pe_ttm=12.0, pe_norm=12.0, div_yield_pct=3.5, fcf_yield_pct=3.0, pb_pct_5y=None
        )
        # 股息 3.5% < 美债 5.0%，但 FCF 7.5% >= 5% ⇒ 靠高 FCF 过审并附带无风险倒挂软警示，且不吃 -10 分惩罚
        fcf_saved = _good_us_garp(
            ticker="FCFSAV", pe_ttm=12.0, pe_norm=12.0, div_yield_pct=3.5, fcf_yield_pct=7.5, pb_pct_5y=None
        )
        out = core.run_radar_funnel([low_spread_fail, fcf_saved], as_of="2026-12-26", us_rf_yield_pct=5.0)
        val_by_tk = {r.ticker: r for r in out.value_rows}
        assert "LOWDIV" not in val_by_tk
        assert "FCFSAV" in val_by_tk
        assert any("低于10Y无风险利率" in w for w in val_by_tk["FCFSAV"].warnings)
        assert "高FCF收益" in val_by_tk["FCFSAV"].attribution_tags
        assert "高息奶牛" not in val_by_tk["FCFSAV"].attribution_tags
        assert "缺5Y_PB分位" in val_by_tk["FCFSAV"].data_coverage
        # 对比有 pb_pct_5y=50%（p_part=0）与 pb_pct_5y=None（按 90 分等比归一）⇒ 缺分位不应吃系统性折损
        with_mid_pb = _good_us_garp(
            ticker="MIDPB", pe_ttm=12.0, pe_norm=12.0, div_yield_pct=3.5, fcf_yield_pct=7.5, pb_pct_5y=50.0
        )
        out2 = core.run_radar_funnel([fcf_saved, with_mid_pb], as_of="2026-12-26", us_rf_yield_pct=5.0)
        scores = {r.ticker: r.value_priority for r in out2.value_rows}
        assert scores["FCFSAV"] > scores["MIDPB"]

    def test_full_pool_fast_snapshots_drive_sector_medians(self):
        """P0 #4 回归护栏：轻量快照虽不得过审，但参与行业中位数计算，防止小样本截断失真。"""
        base_kw = {"sector": "白酒", "industry": "白酒", "roe_pct": 18.0, "net_margin_pct": 20.0, "ocf_ni_ratio": 1.1, "fcf_yield_pct": 6.0}
        items = [
            _good_cn_value(ticker="600001.SS", pe_ttm=15.0, pe_norm=15.0, deep_audited=True, **base_kw),
            _good_cn_value(ticker="600002.SS", pe_ttm=30.0, pe_norm=None, deep_audited=False, **base_kw),
            _good_cn_value(ticker="600003.SS", pe_ttm=40.0, pe_norm=None, deep_audited=False, **base_kw),
        ]
        out = core.run_radar_funnel(items, as_of="2026-12-26", cn_rf_yield_pct=1.52)
        assert len(out.value_rows) == 1 and out.value_rows[0].ticker == "600001.SS"
        # 行业中位数 = median(15, 30, 40) = 30 ⇒ 15 相对行业折价 -50%
        assert out.value_rows[0].vs_sector_pe_pct == pytest.approx(-50.0, abs=0.1)
        assert out.deep_audited_count == 1 and out.total_scanned == 3

    def test_thick_equity_low_leverage_not_killed_and_garp_anchors_independent(self):
        """金融逻辑 #1/#2/#8 回归：厚权益低杠杆不得误杀；PE<=28 不计锚点；未分类/不足3家不贴行业折价。"""
        # REGN 型厚权益低杠杆（净利率 32% / ROE 15% = 2.13 > 1.8，此前公式反了被误杀）
        regn = _good_us_garp(
            ticker="REGN", sector="Healthcare", industry="Biotechnology",
            pe_ttm=16.0, pe_norm=16.0, pb=2.8, roe_pct=15.0, roic_pct=14.5,
            net_margin_pct=32.0, debt_assets_pct=18.0, debt_equity_pct=8.0,
            fcf_yield_pct=5.5, rev_cagr3_pct=12.0, ni_cagr3_pct=11.0,
        )
        # UNH 型：PE=27 <= 28 但 PEG=2.45 > 1.6、缺 FCF/PB 锚点，仅凭同行折价(1锚)不得过 GARP
        unh = _good_us_garp(
            ticker="UNH", sector="Healthcare", industry="Healthcare Plans",
            pe_ttm=27.0, pe_norm=27.0, rev_cagr3_pct=11.0, ni_cagr3_pct=11.0,
            fcf_yield_pct=2.0, pb_pct_5y=60.0,
        )
        peer_hc = _good_us_garp(ticker="HC3", sector="Healthcare", pe_ttm=34.0, pe_norm=34.0)
        # CI 型：营收涨但当期净利大跌 -21.6% ⇒ 必须拦截
        ci = _good_us_garp(ticker="CI", sector="Healthcare", pe_ttm=14.0, pe_norm=14.0, rev_cagr3_pct=15.0, ni_yoy_pct=-21.6)
        # 5 只 sector 缺失的股票不得抱团成“未分类”假行业
        unclassified = [
            _good_us_garp(ticker=f"UC{i}", sector="", industry="", pe_ttm=12.0 + i * 5.0, pe_norm=12.0 + i * 5.0)
            for i in range(5)
        ]
        out = core.run_radar_funnel([regn, unh, peer_hc, ci, *unclassified], as_of="2026-12-26")
        garp_tks = {r.ticker for r in out.garp_rows}
        assert "REGN" in garp_tks
        assert "UNH" not in garp_tks
        assert "CI" not in garp_tks
        rej = {r.ticker: "；".join(r.garp_reasons) for r in (*out.rejected_rows, *out.value_rows)}
        assert "独立低估锚点不足" in rej["UNH"]
        assert "当期净利大幅下滑" in rej["CI"]
        uc0 = next(r for r in out.garp_rows if r.ticker == "UC0")
        assert "行业折价" not in uc0.attribution_tags

    def test_cyclical_peak_fcf_payout_reit_financial_and_missing_cf_rules(self):
        """金融逻辑 #3/#5/#6/#7 回归：资源周期顶拦截、FCF派息覆写GAAP误杀、REIT单列、金融禁FCF、现金流双缺拦截。"""
        # 1) 强周期单期盈利顶（云铝型：PE 5.1x / ROE 30.6% / FCF 19.1%，尽管 5Y PB 分位仅 14%）
        cyc_peak = _good_cn_value(
            ticker="000807.SZ", sector="有色金属", industry="铝",
            pe_ttm=5.1, pe_norm=5.1, pb=1.72, pb_pct_5y=14.3,
            roe_pct=30.6, net_margin_pct=18.0, ocf_ni_ratio=1.3, fcf_yield_pct=19.1, div_yield_pct=6.5,
        )
        # 2) 5Y ROE 中枢峰值拦截（当前 ROE=35% 远高于 5Y 中枢 15%）
        mid_peak = _good_us_garp(ticker="PEAK", pe_ttm=9.5, pe_norm=9.5, roe_pct=35.0, roe_med_5y_pct=15.0)
        # 3) PFE 型一次性减值：GAAP 派息 246%，但股息 6.4% / FCF 8.5% = 75% <= 95% ⇒ 必须放行并软警示
        pfe = _good_us_garp(
            ticker="PFE", sector="Healthcare", pe_ttm=13.0, pe_norm=13.0,
            div_yield_pct=6.4, fcf_yield_pct=8.5, payout_ratio_pct=246.0,
        )
        # 4) REIT（AMT 型）：法定高派息 + 高杠杆 ⇒ 单列 reit 赛道过审并提示核 AFFO
        amt = _good_us_garp(
            ticker="AMT", sector="Real Estate", industry="REIT - Specialty",
            pe_ttm=16.0, pe_norm=16.0, pb=4.5, debt_assets_pct=None, debt_equity_pct=464.0,
            div_yield_pct=5.5, fcf_yield_pct=6.0, payout_ratio_pct=100.0,
        )
        # 5) 银行股不得靠无意义 FCF 过审；正常过审银行必须带资产质量人工复核警示
        bad_bank = _good_cn_value(ticker="600999.SS", div_yield_pct=1.8, fcf_yield_pct=18.0)
        ok_bank = _good_cn_value(ticker="600036.SS", div_yield_pct=4.8, fcf_yield_pct=18.0)
        # 6) 非金融深检标的 OCF 与 FCF 双缺不得静默过关
        no_cf = _good_us_garp(ticker="NOCF", ocf_ni_ratio=None, fcf_yield_pct=None)

        out = core.run_radar_funnel(
            [cyc_peak, mid_peak, pfe, amt, bad_bank, ok_bank, no_cf],
            as_of="2026-12-26", cn_rf_yield_pct=1.52, us_rf_yield_pct=4.5,
        )
        val_by_tk = {r.ticker: r for r in out.value_rows}
        rej_by_tk = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}
        assert "000807.SZ" not in val_by_tk and "周期盈利顶点陷阱" in rej_by_tk["000807.SZ"]
        assert "PEAK" in rej_by_tk and "盈利高点低PE陷阱" in rej_by_tk["PEAK"]
        assert "PFE" in val_by_tk and any("GAAP派息率偏高" in w for w in val_by_tk["PFE"].warnings)
        assert "AMT" in val_by_tk and val_by_tk["AMT"].sector_bucket == "reit"
        assert any("REIT赛道" in w for w in val_by_tk["AMT"].warnings)
        assert "600999.SS" not in val_by_tk and "金融深价值股息率不足" in rej_by_tk["600999.SS"]
        assert "600036.SS" in val_by_tk and "高FCF收益" not in val_by_tk["600036.SS"].attribution_tags
        assert val_by_tk["600036.SS"].fcf_yield_pct is None  # 金融股展示层置空无意义 FCF%
        assert any("资产质量" in w for w in val_by_tk["600036.SS"].warnings)
        assert "NOCF" in rej_by_tk and "现金流数据双缺" in rej_by_tk["NOCF"]

    def test_high_roic_exempt_shipbuilding_peak_no_fake_peg_and_reit_gaap_pe_exempt(self):
        """最新 6 项修复回归：NVDA/德业高 ROIC 零误杀、中国船舶爆发顶拦截、净利下滑不给假 PEG、REIT 豁免 GAAP PE。"""
        nvda = _good_us_garp(
            ticker="NVDA", pe_ttm=22.0, pe_norm=22.0, pb=28.0, roe_pct=117.0, roic_pct=37.0,
            net_margin_pct=55.0, debt_assets_pct=28.0, fcf_yield_pct=4.5, pb_pct_5y=35.0,
        )
        deye = _good_cn_value(
            ticker="605117.SS", name="德业股份", sector="电力设备", industry="光伏设备",
            pe_ttm=16.0, pe_norm=16.0, pb=4.5, pb_pct_5y=15.0, roe_pct=36.0, roic_pct=31.8,
            net_margin_pct=25.0, debt_assets_pct=60.5, ocf_ni_ratio=1.1, fcf_yield_pct=5.5,
            rev_cagr3_pct=22.0, ni_cagr3_pct=24.0, div_yield_pct=3.5,
        )
        cssc = _good_cn_value(
            ticker="600150.SS", name="中国船舶", sector="国防军工", industry="航海装备",
            pe_ttm=17.6, pe_norm=17.6, pb=1.76, pb_pct_5y=12.8, roe_pct=10.0, roic_pct=7.1,
            net_margin_pct=9.0, debt_assets_pct=58.0, ocf_ni_ratio=1.2, fcf_yield_pct=7.3,
            ni_cagr3_pct=73.8, div_yield_pct=2.3,
        )
        # 净利同比 -10%（未到 -15% 硬杀），但营收 +20% ⇒ 严禁伪造 PEG 锚点
        fake_peg = _good_us_garp(
            ticker="FPEG", pe_ttm=14.0, pe_norm=14.0, rev_cagr3_pct=20.0,
            ni_cagr3_pct=None, ni_yoy_pct=-10.0, fcf_yield_pct=2.0, pb_pct_5y=60.0,
        )
        # AMT 型 REIT：受折旧影响 GAAP PE=28.8 > 18，但股息 4.0% + FCF 5.2% ⇒ 应能进入深价值
        amt_reit = _good_us_garp(
            ticker="AMT", sector="Real Estate", industry="REIT - Specialty",
            pe_ttm=28.8, pe_norm=28.8, pb=14.0, roe_pct=6.0, debt_assets_pct=None, debt_equity_pct=464.0,
            div_yield_pct=4.0, fcf_yield_pct=5.2, payout_ratio_pct=105.0,
        )
        out = core.run_radar_funnel(
            [nvda, deye, cssc, fake_peg, amt_reit],
            as_of="2026-12-26", cn_rf_yield_pct=1.52, us_rf_yield_pct=5.03,
        )
        garp_tks = {r.ticker for r in out.garp_rows}
        val_tks = {r.ticker for r in out.value_rows}
        rej_by_tk = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}
        assert "NVDA" in garp_tks and "605117.SS" in garp_tks
        assert "600150.SS" not in val_tks and "强周期盈利爆发顶" in rej_by_tk["600150.SS"]
        assert "FPEG" not in garp_tks and "PEG合理" not in (next(r for r in out.rejected_rows if r.ticker == "FPEG").attribution_tags)
        assert "AMT" in val_tks


@pytest.mark.unit
class TestValueRadarDataAdapters:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("600519", ("600519.SS", "sh600519")),
            ("600519.SH", ("600519.SS", "sh600519")),
            ("sh600519", ("600519.SS", "sh600519")),
            ("000651.SZ", ("000651.SZ", "sz000651")),
            ("sz000651", ("000651.SZ", "sz000651")),
            ("510300", ("510300.SS", "sh510300")),
            ("588000", ("588000.SS", "sh588000")),
            ("159915", ("159915.SZ", "sz159915")),
            ("430001", ("430001.BJ", "bj430001")),
            ("920001", ("920001.BJ", "bj920001")),
        ],
    )
    def test_normalize_cn_code(self, raw, expected):
        assert vdata.normalize_cn_code(raw) == expected

    def test_normalize_cn_code_rejects_invalid(self):
        with pytest.raises(ValueError):
            vdata.normalize_cn_code("NVDA")

    def test_us_dividend_yield_avoids_100x_ambiguity(self):
        assert vdata._us_dividend_yield_pct({"dividendRate": 3.0, "dividendYield": 3.0}, 100.0) == 3.0
        assert vdata._us_dividend_yield_pct({"trailingAnnualDividendYield": 0.032}, 100.0) == 3.2
        assert vdata._us_dividend_yield_pct({"dividendYield": 2.85}, 100.0) == 2.85

    def test_parse_westock_finance_tables(self):
        md = (
            "**利润表**\n\n| EndDate | ROIC | ORComGrowRate3Y |\n| --- | --- | --- |\n| 2026-09-30 | 18.5 | 12.1 |\n\n"
            "**资产负债表**\n\n| EndDate | DebtAssetsRatio |\n| --- | --- |\n| 2026-09-30 | 25.4 |\n\n"
            "**现金流量表**\n\n| EndDate | FCFE | NetOperateCashFlowTTM |\n| --- | --- | --- |\n| 2026-09-30 | 500 | 800 |\n"
        )
        inc, bal, cf = vdata.parse_westock_finance_tables(md)
        assert inc["ROIC"] == "18.5" and inc["ORComGrowRate3Y"] == "12.1"
        assert bal["DebtAssetsRatio"] == "25.4"
        assert cf["FCFE"] == "500" and cf["NetOperateCashFlowTTM"] == "800"

    def test_cache_roundtrip_and_stale_purge(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        old = tmp_path / "value_radar_cn_hs300_2026-12-20_aaaaaaaa.json"
        old.write_text("{}", encoding="utf-8")
        new_p = vdata._cache_path("cn", "hs300", "2026-12-26", "seed")
        item = _good_cn_value()
        vdata._save_cached(new_p, [item], {"cn_rf_yield_pct": 1.52})
        assert not old.exists()  # 旧日期缓存被自动清理
        loaded = vdata._load_cached(new_p)
        assert loaded is not None
        items, meta = loaded
        assert len(items) == 1 and items[0].ticker == "600036.SS"
        assert meta["cn_rf_yield_pct"] == 1.52

    def test_empty_items_never_saved_and_system_proxy_sync(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        p = vdata._cache_path("us", "sp500_core", "2026-12-26", "empty")
        vdata._save_cached(p, [], {"universe_size": 99})
        assert not p.exists()

        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.setattr(vdata.urllib.request, "getproxies", lambda: {"http": "http://127.0.0.1:9999"})
        applied = vdata._sync_system_proxy_env()
        assert applied == {"HTTP_PROXY": "http://127.0.0.1:9999", "HTTPS_PROXY": "http://127.0.0.1:9999"}
        # 已设置环境变量时绝不覆盖
        monkeypatch.setenv("HTTPS_PROXY", "http://custom:8080")
        assert vdata._sync_system_proxy_env() == {}

    def test_batch_hithink_valuations_offline_and_unconfigured(self, monkeypatch):
        monkeypatch.setattr(vdata, "hithink_configured", lambda: False)
        assert vdata._batch_hithink_valuations([("600519.SS", "sh600519")]) == {}

        class _FakeClient:
            daily_limited = False

            def a_share_valuation(self, codes):
                return {
                    "item": [
                        {"thscode": "600519.SH", "pe_ttm": 23.3, "pb_mrq": 7.06, "ps_ttm": 10.9, "pcf_ttm": 17.8},
                        # 全空值 dict 不得计入命中（P1 #6）
                        {"thscode": "000001.SZ", "pe_ttm": None, "pb_mrq": None, "ps_ttm": None, "pcf_ttm": None},
                    ]
                }

        monkeypatch.setattr(vdata, "hithink_configured", lambda: True)
        monkeypatch.setattr(vdata, "HithinkClient", _FakeClient)
        got = vdata._batch_hithink_valuations([("600519.SS", "sh600519"), ("000001.SZ", "sz000001")])
        assert got["600519.SS"]["pe_ttm"] == 23.3 and got["600519.SS"]["pb"] == 7.06
        assert "000001.SZ" not in got

    def test_us_cache_key_includes_deep_limit_and_pe_norm_never_uses_forward_pe(self, tmp_path, monkeypatch):
        """P0 #2 + P0 #3：美股缓存键必须含 deep_limit；快速层 pe_norm 必须留空且 deep_audited=False。"""
        assert vdata.RADAR_CACHE_SCHEMA >= 2
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(vdata, "_sync_system_proxy_env", lambda: {})
        monkeypatch.setattr(vdata, "_fetch_us_benchmark", lambda as_of: (1.0, 4.3))
        monkeypatch.setattr(vdata, "load_ohlcv", lambda tk, as_of: None)

        class _FakeTicker:
            def __init__(self, tk):
                self.info = {
                    "shortName": "Costco Wholesale",
                    "sector": "Consumer Defensive",
                    "industry": "Discount Stores",
                    "currentPrice": 900.0,
                    "marketCap": 400e9,
                    "averageVolume": 2_000_000,
                    "trailingPE": 50.0,
                    "forwardPE": 42.0,
                    "priceToBook": 14.0,
                }

        monkeypatch.setattr(vdata.yf, "Ticker", _FakeTicker)
        m, _dcs, err = vdata._fetch_one_us_fast("COST", "2026-12-26", 1.0)
        assert err is None and m is not None
        assert m.pe_ttm == 50.0 and m.pe_norm is None and m.pe_fwd == 42.0
        assert m.deep_audited is False

        # 不同 deep_limit 必须命中不同缓存文件，不能互相静默覆盖
        seen_paths: list[str] = []
        orig_cp = vdata._cache_path

        def _spy_cp(market, pool, as_of, seed):
            p = orig_cp(market, pool, as_of, seed)
            seen_paths.append(p.name)
            return p

        monkeypatch.setattr(vdata, "_cache_path", _spy_cp)
        monkeypatch.setattr(vdata, "_resolve_us_pool", lambda pool, tickers: ["COST"])
        vdata.fetch_us_metrics(pool="sp500_core", as_of="2026-12-26", deep_limit=50)
        vdata.fetch_us_metrics(pool="sp500_core", as_of="2026-12-26", deep_limit=100)
        assert len(seen_paths) == 2 and seen_paths[0] != seen_paths[1]

    def test_us_pb_pct_5y_computed_from_edgar_facts_offline(self, monkeypatch):
        """P1 #1：美股基于 EDGAR 时点净资产/股本与 5 年收盘序列计算真实 5Y PB 分位。"""
        monkeypatch.setattr(vdata, "_edgar_split_factor", lambda tk, d: 1.0)
        # 2022~2026 年净资产恒定 100、股本恒定 10（BVPS=10）；股价从 10 涨到 30，当前跌回 15 ⇒ 约 25%~30% 分位
        facts = {
            "facts": {
                "us-gaap": {
                    "StockholdersEquity": {
                        "units": {"USD": [{"end": "2021-12-31", "filed": "2022-02-01", "val": 100.0}]}
                    },
                    "CommonStockSharesOutstanding": {
                        "units": {"shares": [{"end": "2021-12-31", "filed": "2022-02-01", "val": 10.0}]}
                    },
                }
            }
        }
        import datetime as dt

        start = dt.date(2022, 3, 1)
        dcs = []
        for i in range(400):
            d = (start + dt.timedelta(days=i * 3)).isoformat()
            px = 10.0 + (i / 399.0) * 20.0
            dcs.append((d, px))
        dcs[-1] = ("2026-12-26", 15.0)
        pct = vdata._compute_us_pb_pct_5y("ACME", "2026-12-26", dcs, facts)
        assert pct is not None and 20.0 <= pct <= 40.0

    def test_cn_pool_resolution_falls_back_cleanly_on_westock_outage(self, tmp_path, monkeypatch):
        """westock 选股服务遇夜间维护返回 service error 时，绝不得静默产出 0 只，须走本地池缓存或 A50 兜底。"""
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(vdata, "run_westock", lambda cmd: "高级选股失败：[code=1620053001] msg=service error")
        monkeypatch.setattr(vdata.time, "sleep", lambda _: None)
        pairs, fb_note = vdata._resolve_cn_pool("market_presets", None)
        assert len(pairs) == len(vdata.CN_CORE_FALLBACK)
        assert fb_note is not None and "兜底" in fb_note

        # 有单文件池缓存时优先使用池缓存
        cp = vdata._cn_pool_cache_path("hs300")
        cp.write_text('{"pairs":[["600519.SS","sh600519"],["600036.SS","sh600036"]]}', encoding="utf-8")
        pairs2, fb_note2 = vdata._resolve_cn_pool("hs300", None)
        assert pairs2 == [("600519.SS", "sh600519"), ("600036.SS", "sh600036")]
        assert fb_note2 is not None and "缓存池" in fb_note2

    def test_us_deep_overwrites_yfinance_fcf_with_eq_and_cn_prefers_fcff_with_retry(self, monkeypatch):
        """金融逻辑 #4/#6：美股深检须用 EQ 真实 FCF/OCF 覆写 yfinance 失真值并补净利 CAGR/ROIC；A 股三表重试并优先 FCFF。"""
        base = _good_us_garp(ticker="MSFT", market_cap=3000e9, fcf_yield_pct=0.09, ocf_ni_ratio=None, roic_pct=None, ni_cagr3_pct=None, deep_audited=False, eq_ok=None)
        monkeypatch.setattr(
            vdata, "verify_us_earnings_quality",
            lambda tk: {"ok": True, "mc": 3000e9, "fcf": 66e9, "ocf": 110e9, "ni": 90e9, "oi": 105e9, "med_etr": 0.18, "pe_norm": 26.0},
        )
        monkeypatch.setattr(vdata, "_edgar_fetch_facts", lambda tk: {"facts": {}})
        monkeypatch.setattr(vdata, "get_point_in_time", lambda tk, as_of, facts=None: {"revenue_cagr_3y": 0.14, "equity": 260e9, "assets": 500e9, "liabilities": 240e9})
        monkeypatch.setattr(vdata, "_edgar_annual_growth_n", lambda facts, concept, as_of, n: (0.15, "NetIncomeLoss", 3))
        monkeypatch.setattr(vdata, "_compute_us_roe_med_5y", lambda as_of, facts: 34.0)
        enriched = vdata._enrich_one_us_deep(base, "2026-12-26")
        assert enriched.fcf_yield_pct == pytest.approx(2.2, abs=0.05)  # 66B / 3000B = 2.2%，不再是 0.09%
        assert enriched.ocf_ni_ratio == pytest.approx(110 / 90, abs=0.02)
        assert enriched.ni_cagr3_pct == 15.0
        assert enriched.roic_pct is not None and enriched.roic_pct > 20.0
        assert enriched.roe_med_5y_pct == 34.0

        # A 股 finance 首次空表触发重试并在第二次恢复，且优先取 FCFF 而非含净借款的 FCFE
        calls = {"n": 0}

        def _flaky_finance(cmd):
            calls["n"] += 1
            if calls["n"] == 1:
                return ""
            return (
                "**利润表**\n| EndDate | ROETTM |\n| --- | --- |\n| 2026-09-30 | 15.0 |\n"
                "**现金流量表**\n| EndDate | FCFF | FCFE |\n| --- | --- |\n| 2026-09-30 | 2000000000 | 9000000000 |"
            )

        monkeypatch.setattr(vdata, "run_westock", _flaky_finance)
        monkeypatch.setattr(vdata.time, "sleep", lambda _: None)
        inc, _bal, cf, _roe_med = vdata._westock_finance_with_retry("sh600000", retries=2)
        assert calls["n"] == 2 and inc["ROETTM"] == "15.0"
        monkeypatch.setattr(vdata, "_westock_table", lambda cmd, **k: ([], []))
        cn_m = _good_cn_value(ticker="600000.SS", market_cap=100e9, fcf_yield_pct=None, deep_audited=False)
        calls["n"] = 1  # 使下一次立即成功返回
        cn_enr = vdata._enrich_one_cn_deep(cn_m, "sh600000", "2026-12-26")
        assert cn_enr.fcf_yield_pct == pytest.approx(2.0, abs=0.05)  # 2B/100B=2% (FCFF), 非 9B/100B=9% (FCFE)

    def test_cn_5y_roe_median_high_failure_cache_guard_and_high_div_quota_priority(self, tmp_path, monkeypatch):
        """A 股 5Y ROE 中枢提取、失败率>20% 拒绝固化缓存、高股息低 PE（格力型）优先进入深检配额。"""
        rows_md = "\n".join(f"| 202{y}-12-31 | {12.0 + y:.1f} |" for y in range(1, 7))
        md = f"**利润表**\n| EndDate | ROETTM |\n| --- | --- |\n{rows_md}\n**资产负债表**\n| EndDate | DebtAssetsRatio |\n| --- | --- |\n| 2026-09-30 | 40.0 |"
        inc, bal, _cf, roe_med = vdata.parse_westock_finance_with_history(md)
        assert inc and bal and roe_med == 16.0

        # 失败率 > 20% 绝不固化残缺缓存
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        cp = vdata._cache_path("cn", "market_presets", "2026-12-26", "bad")
        vdata._save_cached(cp, [_good_cn_value()], {"universe_size": 100, "failed_count": 30})
        assert not cp.exists()

        # 格力型（高股息 7.57% + 低 PE 8.93 + 缺 pb_pct_5y）必须在配额受限时排进深检队列
        gree = _good_cn_value(ticker="000651.SZ", name="格力电器", sector="家电", pe_ttm=8.93, div_yield_pct=7.57, pb_pct_5y=None)
        others = [
            _good_cn_value(ticker=f"6000{i:02d}.SS", sector="银行", pe_ttm=9.0, div_yield_pct=3.5, pb_pct_5y=10.0)
            for i in range(10)
        ]
        picked = vdata._select_cn_deep_subset([*others, gree], deep_limit=4)
        assert any(m.ticker == "000651.SZ" for m in picked)

    def test_fetch_one_cn_deep_offline_mock(self, monkeypatch):
        def _fake_westock(cmd):
            if cmd[0] == "quote":
                return "| name | price | total_market_cap | amount | pe_ratio | pb_ratio | dividend_ratio_ttm | high_52week | chg_20d | chg_60d |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n| 测试消费 | 50.0 | 50000000000 | 200000000 | 14.0 | 2.1 | 3.6 | 60.0 | 4.0 | 8.0 |"
            if cmd[0] == "profile":
                return "| sector | industry |\n| --- | --- |\n| 食品饮料 | 食品饮料 |"
            if cmd[0] == "finance":
                return (
                    "**利润表**\n| EndDate | ROETTM | ROIC | NetProfitRatio | ORComGrowRate3Y | NPPCCGrowRate3Y | NPParentCompanyOwners | NPDeductNonRecurringPL | NPParentCompanyOwnersTTM | DividendTTM |\n"
                    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
                    "| 2026-09-30 | 18.0 | 15.0 | 20.0 | 11.0 | 12.0 | 3600000000 | 3500000000 | 3600000000 | 1800000000 |\n"
                    "**资产负债表**\n| EndDate | DebtAssetsRatio |\n| --- | --- |\n| 2026-09-30 | 28.0 |\n"
                    "**现金流量表**\n| EndDate | FCFE | NetOperateCashFlowTTM |\n| --- | --- |\n| 2026-09-30 | 3000000000 | 4000000000 |"
                )
            if cmd[0] == "kline":
                rows = [f"| 2026-12-{25 - i:02d} | {50.0 - i * 0.2:.2f} |" for i in range(25)]
                return "| date | last |\n| --- | --- |\n" + "\n".join(rows)
            return ""

        monkeypatch.setattr(vdata, "run_westock", _fake_westock)
        m = vdata._fetch_one_cn_deep("600888.SS", "sh600888", "2026-12-25", 1.0, 22.0, {"pe_ttm": 14.1, "pb": 2.1})
        assert m is not None
        assert m.ticker == "600888.SS" and m.roic_pct == 15.0
        assert m.ocf_ni_ratio == pytest.approx(40 / 36, abs=0.02)
        assert m.fcf_yield_pct == pytest.approx(6.0, abs=0.01)
        assert m.np_to_cut_ratio == pytest.approx(36 / 35, abs=0.01)
        assert m.closes[0] < m.closes[-1]  # 旧→新升序


@pytest.mark.unit
class TestValueRadarHtmlCsvAndCli:
    def test_html_self_contained_xss_safe_and_csv_utf8_sig(self, tmp_path):
        items = [
            _good_us_garp(ticker="ACME", name="Acme </script><b>X</b>"),
            _good_cn_value(),
            _good_us_garp(ticker="BAD1", eq_ok=False, eq_reasons=("负税50%",)),
        ]
        out = core.run_radar_funnel(
            items,
            as_of="2026-12-26",
            cn_rf_yield_pct=1.5236,
            us_rf_yield_pct=4.25,
            universe_size=5,
            failed_records=[{"market": "US", "ticker": "FAIL1", "reason": "timeout"}],
        )
        doc = vhtml.render_radar_html(out)
        assert "<!DOCTYPE html>" in doc
        assert "Content-Security-Policy" in doc
        assert "http://" not in doc and "https://" not in doc
        assert "</script><b>X</b>" not in doc  # 已安全转义
        assert "GARP 稳健成长低估" in doc and "高息深价值现金奶牛" in doc and "排雷淘汰审计" in doc
        assert "wb_analysis/collect.py ACME" in doc
        assert "取数失败未入池" in doc and "FAIL1" in doc
        assert "无分位" in doc

        paths = vhtml.export_radar_csvs(out, tmp_path, "test_radar")
        cand_raw = paths["candidates_csv"].read_bytes()
        rej_raw = paths["rejected_csv"].read_bytes()
        assert cand_raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in cand_raw
        assert rej_raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in rej_raw
        rows = list(csv.reader(paths["candidates_csv"].read_text(encoding="utf-8-sig").splitlines()))
        assert rows[0][0] == "市场" and "是否深检" in rows[0] and "数据覆盖度" in rows[0]
        assert len(rows) == 3  # header + ACME + 600036.SS

    def test_cli_splits_tickers_and_writes_artifacts(self, tmp_path, monkeypatch):
        cn, us = vr._split_custom_tickers("600519.SS,NVDA,000651,MSFT", "both")
        assert cn == ["600519.SS", "000651"] and us == ["NVDA", "MSFT"]

        monkeypatch.setattr(
            vr, "fetch_cn_metrics",
            lambda **k: ([_good_cn_value()], {"pool": "custom", "universe_size": 1, "cn_rf_yield_pct": 1.52, "bench_20d_pct": 0.5, "hithink_matched": 1}),
        )
        monkeypatch.setattr(
            vr, "fetch_us_metrics",
            lambda **k: ([_good_us_garp()], {"pool": "custom", "universe_size": 1, "deep_audited": 1, "us_rf_yield_pct": 4.2, "bench_20d_pct": 1.0}),
        )
        monkeypatch.setattr(
            vr, "fetch_cn_etf_metrics",
            lambda **k: ([_good_cn_etf()], {"pool": "cn_core48", "universe_size": 1, "scanned": 1, "hithink_matched": 1, "failed_count": 0, "failed_records": []}),
        )
        monkeypatch.setattr(
            vr, "fetch_us_etf_metrics",
            lambda **k: ([_good_us_etf()], {"pool": "us_core36", "universe_size": 1, "scanned": 1, "failed_count": 0, "failed_records": []}),
        )
        rc = vr.run_cli(["--market", "both", "--date", "2026-12-26", "--out-dir", str(tmp_path)])
        assert rc == 0
        assert (tmp_path / "value_radar_both_2026-12-26.html").is_file()
        assert (tmp_path / "value_radar_both_2026-12-26_candidates.csv").is_file()
        assert (tmp_path / "value_radar_both_2026-12-26_rejected.csv").is_file()
        assert (tmp_path / "value_radar_both_2026-12-26_etfs.csv").is_file()


def _good_cn_etf(**overrides) -> vetf.EtfMetrics:
    base = {
        "ticker": "513180.SS",
        "name": "恒生科技ETF华夏",
        "category": "crossborder",
        "track_index": "恒生科技指数",
        "is_t0": True,
        "price": 0.72,
        "unit_nav": 0.722,
        "aum_cny": 350e8,
        "avg_turnover_cny": 45e8,
        "premium_ws_pct": -0.22,
        "premium_ht_pct": -0.28,
        "total_fee_pct": 0.25,
        "pe_ttm": 17.2,
        "pe_pct": 5.0,
        "pb": 2.1,
        "pb_pct": 4.2,
        "div_yield_pct": 1.3,
        "max_dd_3y_pct": -32.0,
        "drawdown_52w_pct": -18.0,
        "ret_20d_pct": 3.5,
        "bench_ret_20d_pct": 0.5,
        "closes": _bull_closes(start=0.65, step=0.002),
        "data_sources": ("westock", "hithink"),
    }
    base.update(overrides)
    return vetf.EtfMetrics(**base)


def _good_us_etf(**overrides) -> vetf.EtfMetrics:
    base = {
        "ticker": "SCHD",
        "market": "US",
        "name": "Schwab US Dividend Equity ETF",
        "category": "dividend",
        "track_index": "Large Value",
        "is_t0": True,
        "price": 34.82,
        "unit_nav": 34.85,
        "aum_cny": 120e9,
        "avg_turnover_cny": 800e6,
        "premium_ws_pct": -0.09,
        "total_fee_pct": 0.06,
        "pe_ttm": 18.5,
        "pb": 2.9,
        "div_yield_pct": 3.1,
        "max_dd_3y_pct": -14.0,
        "drawdown_52w_pct": -6.0,
        "ret_20d_pct": 2.5,
        "bench_ret_20d_pct": 1.0,
        "closes": _bull_closes(start=31.0, step=0.12),
        "data_sources": ("yfinance",),
    }
    base.update(overrides)
    return vetf.EtfMetrics(**base)


@pytest.mark.unit
class TestValueRadarEtfTrack:
    def test_etf_funnel_passes_undervalued_crossborder_and_blocks_overheat_qdii_premium_and_small_aum(self):
        good = _good_cn_etf()
        # 估值双高拥挤（PE 分位 99.8% & PB 分位 81.3%）⇒ 必须拦截
        overheat = _good_cn_etf(ticker="515100.SS", name="红利低波100ETF", category="dividend", pe_ttm=10.0, pe_pct=99.8, pb_pct=81.3, div_yield_pct=4.5)
        # QDII 高溢价踩踏（同花顺复算溢价 +4.5% > 3%）⇒ 即使 westock 显示 0.5% 也必须按保守值拦截
        hi_prem = _good_cn_etf(ticker="513100.SS", name="纳指ETF", premium_ws_pct=0.5, premium_ht_pct=4.5)
        # 清盘风险小规模 ETF（0.8 亿 < 2 亿）⇒ 硬拦截
        tiny = _good_cn_etf(ticker="519999.SS", name="迷你ETF", aum_cny=0.8e8)
        # 黄金 ETF（pe=0, pb=0）：不得因无股票 PE 被杀，凭右侧趋势/折价过审
        gold = _good_cn_etf(ticker="518880.SS", name="黄金ETF华安", category="commodity_bond", pe_ttm=0.0, pe_pct=0.0, pb=0.0, pb_pct=0.0, div_yield_pct=0.0)

        res = vetf.run_etf_funnel([good, overheat, hi_prem, tiny, gold], cn_rf_yield_pct=1.52)
        passed = {r.ticker: r for r in res.passed_rows}
        rejected = {r.ticker: "；".join(r.reasons) for r in res.rejected_rows}
        assert "513180.SS" in passed and "历史低估分位" in passed["513180.SS"].tags
        assert "collect_a_etf.py --ticker 513180.SS" in passed["513180.SS"].deep_dive_cmd
        assert "518880.SS" in passed and "黄金/商品避险" in passed["518880.SS"].tags
        assert "估值双高拥挤" in rejected["515100.SS"]
        assert "高溢价踩踏风险" in rejected["513100.SS"]
        assert "规模偏小" in rejected["519999.SS"]

    def test_parse_multi_etf_tables_ignores_subtables_and_extracts_all_codes(self):
        md = (
            "| date | code | name | peTtm | etfDisc |\n| --- | --- | --- | --- | --- |\n"
            "| 2026-12-25 | sh510300 | 沪深300ETF | 13.15 | -0.11 |\n\n"
            "| name | ratio |\n| --- | --- |\n| 股票 | 97.0 |\n\n"
            "| date | code | name | peTtm | etfDisc |\n| --- | --- | --- | --- | --- |\n"
            "| 2026-12-25 | sh513180 | 恒生科技ETF | 17.25 | -0.22 |\n"
        )
        parsed = vetf.parse_multi_etf_tables(md)
        assert set(parsed) == {"sh510300", "sh513180"}
        assert parsed["sh513180"]["peTtm"] == "17.25"
        assert vetf.infer_etf_category("518880.SS", "黄金ETF", "", False) == "commodity_bond"
        assert vetf.infer_etf_category("513180.SS", "恒生科技ETF", "", True) == "crossborder"

    def test_etf_html_tab_and_csv_export(self, tmp_path):
        etf_res = vetf.run_etf_funnel([_good_cn_etf()], cn_rf_yield_pct=1.52)
        out = core.run_radar_funnel([], as_of="2026-12-26", cn_rf_yield_pct=1.52)
        out.etf_rows = etf_res.passed_rows
        doc = vhtml.render_radar_html(out)
        assert "中美 ETF" in doc and "513180.SS" in doc
        paths = vhtml.export_radar_csvs(out, tmp_path, "etf_only")
        raw = paths["etfs_csv"].read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw
        assert "恒生科技ETF华夏" in raw.decode("utf-8-sig")

    def test_us_etf_funnel_covers_equity_bond_reit_and_blocks_small_or_overpriced(self):
        schd = _good_us_etf()
        tlt = _good_us_etf(ticker="TLT", name="iShares 20+ Year Treasury Bond ETF", category="commodity_bond", pe_ttm=None, div_yield_pct=4.8, drawdown_52w_pct=-12.0)
        vnq = _good_us_etf(ticker="VNQ", name="Vanguard Real Estate ETF", category="reit", pe_ttm=29.8, div_yield_pct=3.6, total_fee_pct=0.13)
        tiny_us = _good_us_etf(ticker="TINY", aum_cny=1e8)
        pricey_us = _good_us_etf(ticker="PRICEY", category="sector", pe_ttm=45.0, div_yield_pct=0.2, drawdown_52w_pct=-2.0)

        res = vetf.run_etf_funnel([schd, tlt, vnq, tiny_us, pricey_us], us_rf_yield_pct=4.8)
        passed = {r.ticker: r for r in res.passed_rows}
        rejected = {r.ticker: "；".join(r.reasons) for r in res.rejected_rows}
        assert {"SCHD", "TLT", "VNQ"} <= set(passed)
        assert "wb_analysis/collect.py SCHD" in passed["SCHD"].deep_dive_cmd
        assert passed["SCHD"].market == "US" and passed["TLT"].category == "commodity_bond"
        assert "规模偏小" in rejected["TINY"]
        assert "美股ETF估值偏高" in rejected["PRICEY"]

    def test_cn_finance_quarterly_cache_circuit_breaker_and_yfinance_fallback(self, tmp_path, monkeypatch):
        """无损赛道 PE 预筛 + westock 限频 2 次熔断 + yfinance A股三表兜底 + 季度财报缓存清理。"""
        import pandas as pd

        # 1) 无损赛道 PE/股息初筛边界：core>28 / cyclical>18 / financial>10 或 股息<3% 直接跳过
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=8.0, div_yield_pct=4.5)) is True
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=12.0, div_yield_pct=4.5)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=8.0, div_yield_pct=2.0)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="煤炭", industry="煤炭", pe_ttm=19.0, div_yield_pct=5.0)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="消费", industry="食品饮料", name="测试消费", pe_ttm=25.0, div_yield_pct=1.0)) is True
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="消费", industry="食品饮料", name="测试消费", pe_ttm=30.0, div_yield_pct=1.0)) is False

        # 2) westock 限频熔断：连续 2 批 SERVER_RATE_LIMITED 立即停止（绝不空转 20 批）
        rl_calls = {"n": 0}

        def _always_rl(cmd):
            rl_calls["n"] += 1
            return "查询财务失败：[SERVER_RATE_LIMITED] [code=1620053006] msg=服务限频"

        monkeypatch.setattr(vdata, "run_westock", _always_rl)
        monkeypatch.setattr(vdata.time, "sleep", lambda _: None)
        got = vdata._batch_westock_finance([f"sh6000{i:02d}" for i in range(50)])
        assert got == {} and rl_calls["n"] == 4  # 2 批 × (首次+重试1次) 即熔断

        # 3) yfinance A股三表兜底解析与季度缓存落盘/清理
        class _FakeYfCn:
            def __init__(self, tk):
                cols = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]
                self.income_stmt = pd.DataFrame(
                    {
                        c: {
                            "Operating Revenue": v * 1e9,
                            "Gross Profit": v * 0.4e9,
                            "EBIT": v * 0.25e9,
                            "Net Income Common Stockholders": v * 0.2e9,
                            "Net Income": v * 0.2e9,
                            "Tax Provision": v * 0.05e9,
                            "Pretax Income": v * 0.25e9,
                        }
                        for c, v in zip(cols, (133.1, 121.0, 110.0, 100.0))
                    }
                )
                self.balance_sheet = pd.DataFrame(
                    {
                        c: {
                            "Total Assets": 200e9,
                            "Total Liabilities Net Minority Interest": 80e9,
                            "Common Stock Equity": 120e9,
                            "Total Debt": 20e9,
                            "Invested Capital": 140e9,
                        }
                        for c in cols
                    }
                )
                self.cashflow = pd.DataFrame(
                    {
                        c: {
                            "Operating Cash Flow": 30e9,
                            "Capital Expenditure": -5e9,
                            "Free Cash Flow": 25e9,
                            "Cash Dividends Paid": -12e9,
                        }
                        for c in cols
                    }
                )

        monkeypatch.setattr(vdata.yf, "Ticker", _FakeYfCn)
        rec = vdata._extract_cn_yf_finance("000651.SZ")
        assert rec is not None and rec["src"] == "yfinance"
        assert rec["rev_cagr3_pct"] == pytest.approx(10.0, abs=0.1)
        assert rec["debt_assets_pct"] == pytest.approx(40.0, abs=0.1)
        assert rec["roic_pct"] is not None and rec["roic_pct"] > 15.0
        assert rec["roe_med_5y_pct"] is not None

        # 动态用当日市值算 FCF 收益率并打 yfinance_cn_fallback 来源标记
        m = _good_cn_value(ticker="000651.SZ", market_cap=250e9, fcf_yield_pct=None, deep_audited=False)
        merged = vdata._apply_cn_fin_record(m, rec, (40.0, 41.0))
        assert merged.deep_audited is True and merged.fcf_yield_pct == pytest.approx(10.0, abs=0.05)
        assert "yfinance_cn_fallback" in merged.data_sources

        # 季度缓存写入并自动清理旧季度文件
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        old_q = tmp_path / "cn_finance_2026Q3.json"
        old_q.write_text("{}", encoding="utf-8")
        vdata._save_cn_finance_cache("2026-12-26", {"sz000651": rec})
        assert not old_q.exists()
        assert "sz000651" in vdata._load_cn_finance_cache("2026-12-26")

    def test_memory_airlines_homebuilders_solar_classified_cyclical_and_spinoff_peak_blocked(self):
        """存储(SNDK/MU)、航空(UAL/DAL)、美股建商(DHI)、光伏(FSLR)与航运铜业须划入强周期；分拆次新暴利顶须拦截。"""
        assert core.classify_sector_bucket("Technology", "Computer Hardware", "Sandisk Corporation", "SNDK") == "cyclical"
        assert core.classify_sector_bucket("", "", "United Airlines Holdings, Inc.", "UAL") == "cyclical"
        assert core.classify_sector_bucket("Industrials", "Airlines", "Delta Air Lines", "DAL") == "cyclical"
        assert core.classify_sector_bucket("Consumer Cyclical", "Residential Construction", "D.R. Horton", "DHI") == "cyclical"
        assert core.classify_sector_bucket("Technology", "Solar", "First Solar", "FSLR") == "cyclical"
        assert core.classify_sector_bucket("交通运输", "交通运输", "中远海控", "601919.SS") == "cyclical"
        assert core.classify_sector_bucket("", "", "北方铜业", "000737.SZ") == "cyclical"
        assert core.classify_sector_bucket("", "", "鄂尔多斯", "600295.SS") == "cyclical"
        # 军工/芯片非存储不得误伤
        assert core.classify_sector_bucket("Industrials", "Aerospace & Defense", "General Dynamics", "GD") == "core"
        assert core.classify_sector_bucket("Technology", "Semiconductors", "NVIDIA Corporation", "NVDA") == "core"

        # SNDK（存储周期顶：PE 9.3x / ROE 141% / 缺5Y中枢 / 回撤-70%）必须彻底拦截，不进 GARP 也不进深价值
        sndk = _good_us_garp(
            ticker="SNDK", name="Sandisk Corporation", sector="Technology", industry="Computer Hardware",
            pe_ttm=5.59, pe_norm=9.30, pb=5.56, pb_pct_5y=28.6,
            roe_pct=141.2, roe_med_5y_pct=None, roic_pct=59.7, net_margin_pct=67.0,
            fcf_yield_pct=11.55, drawdown_52w_pct=-70.0,
        )
        # 任意未收录分拆次新股（缺 5Y ROE 中枢 + PE<10 + ROE>=50% + 回撤<=-40%）同样触发极端暴利顶拦截
        spinoff = _good_us_garp(
            ticker="NEWCO", name="New SpinCo", sector="Technology", industry="Electronic Components",
            pe_ttm=8.0, pe_norm=8.0, roe_pct=65.0, roe_med_5y_pct=None, drawdown_52w_pct=-48.0,
        )
        out = core.run_radar_funnel([sndk, spinoff], as_of="2026-12-26")
        assert not out.garp_rows and not out.value_rows
        rej = {r.ticker: "；".join(r.garp_reasons) for r in out.rejected_rows}
        assert "周期盈利顶点陷阱" in rej["SNDK"]
        assert "极端单期暴利低PE陷阱" in rej["NEWCO"]

    def test_six_institutional_metrics_fscore_3y_fcf_sbc_shareholder_yield_interest_and_fin_cap(self):
        """新增 6 项硬指标单测：F-Score、3Y FCF 连续性、扣 SBC FCF、防稀释、利息覆盖、防萎缩、风险溢价、股东回报与金融限额。"""
        # 1) 非金融 Piotroski F-Score < 6/9 ⇒ 必须拦截；银行豁免 F-Score
        weak_f = _good_us_garp(ticker="WEAKF", f_score=4, f_score_max=9)
        ok_bank = _good_cn_value(ticker="600036.SS", f_score=3, f_score_max=7, roe_pct=13.0, div_yield_pct=4.5)
        # 2) 近 3 年 FCF 不稳定 / 扣 SBC 真实 FCF<=0 / 股本年稀释 >3% / 利息覆盖 <4x ⇒ 全部拦截
        bad_fcf3 = _good_us_garp(ticker="BADFCF3", fcf_pos_years_3y=1)
        bad_sbc = _good_us_garp(ticker="BADSBC", fcf_yield_pct=4.5, fcf_ex_sbc_yield_pct=-0.5)
        bad_dil = _good_us_garp(ticker="BADDIL", share_dilution_3y_pct=4.2)
        bad_int = _good_us_garp(ticker="BADINT", interest_coverage=2.5)
        # 3) 占款型高总负债龙头（总负债率 70%>65%，但利息覆盖 18x>=10x 且 D/E=55%<=80%）⇒ 不得误杀
        supplier_king = _good_us_garp(ticker="SUPK", debt_assets_pct=70.0, debt_equity_pct=55.0, interest_coverage=18.0)
        # 4) GARP 毛利率护城河偏薄（<22% 且净利率 <10%）⇒ 必须拦截
        thin_moat = _good_us_garp(ticker="THIN", gross_margin_pct=15.0, net_margin_pct=6.5)
        # 5) 深价值防萎缩：营收与净利双降被拦；仅营收微降(-3.5%)而净利正增长(+5.8%)的格力型放行
        shrink = _good_cn_value(ticker="601919.SS", name="萎缩股", sector="消费", industry="家电", pe_ttm=10.0, pe_norm=10.0, roe_pct=15.0, net_margin_pct=12.0, ocf_ni_ratio=1.2, fcf_yield_pct=9.0, div_yield_pct=5.0, rev_cagr3_pct=-12.0, ni_cagr3_pct=-15.0)
        gree = _good_cn_value(ticker="000651.SZ", name="格力电器", sector="家电", industry="家电", pe_ttm=9.0, pe_norm=9.0, roe_pct=20.0, net_margin_pct=16.0, ocf_ni_ratio=1.5, fcf_yield_pct=18.0, div_yield_pct=7.5, rev_cagr3_pct=-3.5, ni_cagr3_pct=5.8)
        # 6) 美股 10Y=5.0% 时，FCF=6.0% (<7.5%) 且低息被拦；靠股东总回报(息+回购)=11% 且 FCF 覆盖放行
        us_low_rp = _good_us_garp(ticker="LOWRP", pe_ttm=13.0, pe_norm=13.0, rev_cagr3_pct=2.0, ni_cagr3_pct=2.0, div_yield_pct=1.5, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0)
        us_buyback = _good_us_garp(ticker="BUYBK", pe_ttm=11.0, pe_norm=11.0, rev_cagr3_pct=2.0, ni_cagr3_pct=4.0, div_yield_pct=2.0, fcf_yield_pct=10.0, fcf_ex_sbc_yield_pct=9.0, shareholder_yield_pct=11.0)
        # 7) 金融赛道限额（6 只同行业 A 股银行仅保留前 4 龙头，其余移入淘汰审计）
        extra_banks = [
            _good_cn_value(ticker=f"6000{i:02d}.SS", name=f"银行{i}", roe_pct=11.5 + i * 0.4, div_yield_pct=4.2 + i * 0.2)
            for i in range(1, 6)
        ]

        out = core.run_radar_funnel(
            [weak_f, ok_bank, bad_fcf3, bad_sbc, bad_dil, bad_int, supplier_king, thin_moat, shrink, gree, us_low_rp, us_buyback, *extra_banks],
            as_of="2026-12-26",
            cn_rf_yield_pct=1.54,
            us_rf_yield_pct=5.0,
        )
        garp_tks = {r.ticker for r in out.garp_rows}
        val_tks = {r.ticker for r in out.value_rows}
        rej_map = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}

        assert "SUPK" in garp_tks
        assert "000651.SZ" in val_tks
        assert "BUYBK" in val_tks and "股东高回报(息+回购)" in next(r for r in out.value_rows if r.ticker == "BUYBK").attribution_tags
        assert "财务趋势偏弱" in rej_map["WEAKF"]
        assert "自由现金流不稳定" in rej_map["BADFCF3"]
        assert "扣SBC真实自由现金流为负" in rej_map["BADSBC"]
        assert "股本持续稀释" in rej_map["BADDIL"]
        assert "利息覆盖不足" in rej_map["BADINT"]
        assert "护城河偏薄" in rej_map["THIN"]
        assert "基本面持续萎缩" in rej_map["601919.SS"]
        assert "股东现金回报不足" in rej_map["LOWRP"]
        # 6 只 A 股银行中最多留 4 只，其余 2 只在淘汰表标明“同金融板块已满额”
        cn_banks_kept = [r for r in out.value_rows if r.sector == "银行"]
        assert len(cn_banks_kept) == core.MAX_FIN_PER_SECTOR
        assert sum(1 for r in out.rejected_rows if "同金融板块已满额" in "；".join(r.value_reasons)) == 2

    def test_etf_merged_valuation_anchors_and_same_theme_deduplication(self):
        """ETF 收紧校验：低分位+深度回调合并仅计 1 锚；同类黄金 ETF 自动去重只留费率最低龙头。"""
        # 左侧跌势行业基（仅有低分位 + 深度回调，缺 ERP/高息/折价/右侧）⇒ 必须拦截
        plunge = _good_cn_etf(
            ticker="512480.SS", name="半导体ETF", category="sector", track_index="半导体",
            pe_ttm=55.0, pe_pct=15.0, pb_pct=65.0, div_yield_pct=0.2, premium_ws_pct=0.05, premium_ht_pct=0.05,
            drawdown_52w_pct=-45.0, closes=_bear_closes(start=1.2, step=0.01), ret_20d_pct=-5.0,
        )
        # 3 只同类 A 股黄金 ETF ⇒ 自动去重只留综合费率最低的 518850.SS (0.20% < 0.60%)
        g1 = _good_cn_etf(ticker="518880.SS", name="黄金ETF华安", category="commodity_bond", track_index="Au99.99", total_fee_pct=0.60, pe_ttm=0.0, pe_pct=0.0, pb_pct=0.0, div_yield_pct=0.0)
        g2 = _good_cn_etf(ticker="518850.SS", name="黄金ETF华夏", category="commodity_bond", track_index="Au99.99", total_fee_pct=0.20, pe_ttm=0.0, pe_pct=0.0, pb_pct=0.0, div_yield_pct=0.0)
        g3 = _good_cn_etf(ticker="159934.SZ", name="黄金ETF易方达", category="commodity_bond", track_index="Au99.99", total_fee_pct=0.60, pe_ttm=0.0, pe_pct=0.0, pb_pct=0.0, div_yield_pct=0.0)

        res = vetf.run_etf_funnel([plunge, g1, g2, g3], cn_rf_yield_pct=1.54)
        passed = {r.ticker for r in res.passed_rows}
        rej = {r.ticker: "；".join(r.reasons) for r in res.rejected_rows}
        assert "512480.SS" not in passed and "ETF独立配置锚点不足" in rej["512480.SS"]
        assert passed == {"518850.SS"}
        assert "同类ETF去重" in rej["518880.SS"] and "同类ETF去重" in rej["159934.SZ"]

    def test_compute_statement_quality_offline_piotroski_sbc_buyback_interest(self):
        """离线验证多期三表 Piotroski F-Score、3Y FCF、扣 SBC、净回购与利息覆盖计算。"""
        import pandas as pd

        cols = ["2025-12-31", "2024-12-31", "2023-12-31", "2022-12-31"]
        inc = pd.DataFrame(
            {
                c: {
                    "Operating Revenue": r,
                    "Gross Profit": gp,
                    "EBIT": ebit,
                    "Interest Expense": 100.0,
                    "Net Income": ni,
                }
                for c, r, gp, ebit, ni in zip(cols, (1200, 1000, 900, 800), (660, 500, 440, 380), (300, 240, 200, 180), (220, 170, 140, 120))
            }
        )
        bal = pd.DataFrame(
            {
                c: {
                    "Total Assets": a,
                    "Current Assets": ca,
                    "Current Liabilities": 200.0,
                    "Total Debt": d,
                    "Ordinary Shares Number": sh,
                }
                for c, a, ca, d, sh in zip(cols, (1000, 1000, 950, 900), (450, 400, 360, 320), (180, 220, 240, 260), (94, 96, 98, 100))
            }
        )
        cf = pd.DataFrame(
            {
                c: {
                    "Operating Cash Flow": 260.0,
                    "Free Cash Flow": 210.0,
                    "Stock Based Compensation": 30.0,
                    "Repurchase Of Capital Stock": -80.0,
                    "Issuance Of Capital Stock": 10.0,
                }
                for c in cols
            }
        )
        q = vdata.compute_statement_quality(inc, bal, cf)
        assert q["f_score"] == 9 and q["f_score_max"] == 9
        assert q["fcf_pos_years_3y"] == 3
        assert q["fcf_ex_sbc_raw"] == pytest.approx(180.0)
        assert q["net_buyback_raw"] == pytest.approx(70.0)
        assert q["share_dilution_3y_pct"] is not None and q["share_dilution_3y_pct"] < 0
        assert q["interest_coverage"] == pytest.approx(3.0)
        assert q["gross_margin_pct"] == pytest.approx(55.0)
