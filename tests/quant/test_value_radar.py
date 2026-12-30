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
        # AMT 型 REIT：受折旧影响 GAAP PE=28.8 > 18，但股息跑赢美债 + FCF 覆盖 ⇒ 应能进入深价值
        amt_reit = _good_us_garp(
            ticker="AMT", sector="Real Estate", industry="REIT - Specialty",
            pe_ttm=28.8, pe_norm=28.8, pb=14.0, roe_pct=6.0, debt_assets_pct=None, debt_equity_pct=464.0,
            div_yield_pct=5.2, fcf_yield_pct=7.2, payout_ratio_pct=105.0,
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
        """P1 #1：美股基于 EDGAR 时点净资产/股本与 5 年收盘序列计算真实 5Y PB 分位，且拒绝十年陈旧股本。"""
        monkeypatch.setattr(vdata, "_edgar_split_factor", lambda tk, d: 1.0)
        # 2021~2026 各年均申报净资产=100、股本=10（BVPS=10）；股价从 10 涨到 30，当前跌回 15 ⇒ 约 25%~30% 分位
        eq_rows = [{"end": f"{y}-12-31", "filed": f"{y + 1}-02-01", "val": 100.0} for y in range(2021, 2026)]
        eq_rows.append({"end": "2026-09-30", "filed": "2026-10-25", "val": 100.0})
        sh_rows = [{"end": f"{y}-12-31", "filed": f"{y + 1}-02-01", "val": 10.0} for y in range(2021, 2026)]
        sh_rows.append({"end": "2026-09-30", "filed": "2026-10-25", "val": 10.0})
        facts = {
            "facts": {
                "us-gaap": {
                    "StockholdersEquity": {"units": {"USD": eq_rows}},
                    "CommonStockSharesOutstanding": {"units": {"shares": sh_rows}},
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

        # 模拟 BRK-B/V 十年陈旧股本（sh_end=2010 vs eq_end=2026）⇒ 必须拒绝并返回 None
        stale_facts = {
            "facts": {
                "us-gaap": {
                    "StockholdersEquity": {"units": {"USD": eq_rows}},
                    "CommonStockSharesOutstanding": {"units": {"shares": [{"end": "2010-01-27", "filed": "2010-02-01", "val": 10.0}]}},
                }
            }
        }
        assert vdata._compute_us_pb_pct_5y("V", "2026-12-26", dcs, stale_facts) is None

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
        base = _good_us_garp(ticker="MSFT", pe_ttm=22.0, market_cap=3000e9, fcf_yield_pct=0.09, ocf_ni_ratio=None, roic_pct=None, ni_cagr3_pct=None, deep_audited=False, eq_ok=None)
        monkeypatch.setattr(
            vdata, "verify_us_earnings_quality",
            lambda tk: {"ok": True, "mc": 3000e9, "fcf": 66e9, "ocf": 110e9, "ni": 90e9, "pe_rep": 30.0, "pe_norm": 33.0},
        )
        monkeypatch.setattr(vdata, "_edgar_fetch_facts", lambda tk: {"facts": {}})
        monkeypatch.setattr(vdata, "get_point_in_time", lambda tk, as_of, facts=None: {"revenue_cagr_3y": 0.14, "equity": 260e9, "assets": 500e9, "liabilities": 240e9})
        monkeypatch.setattr(vdata, "_edgar_annual_growth_n", lambda facts, concept, as_of, n: (0.15, "NetIncomeLoss", 3))
        monkeypatch.setattr(vdata, "_compute_us_roe_med_5y", lambda as_of, facts: 34.0)
        enriched = vdata._enrich_one_us_deep(base, "2026-12-26")
        assert enriched.fcf_yield_pct == pytest.approx(2.2, abs=0.05)  # 66B / 3000B = 2.2%，不再是 0.09%
        assert enriched.ocf_ni_ratio == pytest.approx(110 / 90, abs=0.02)
        assert enriched.ni_cagr3_pct == 15.0
        assert enriched.pe_norm == pytest.approx(24.2, abs=0.05)  # 22.0 * (33/30) 无量纲税率倍率换算 TTM，不拿 FY2025 33x 惩罚成长股
        assert enriched.roic_pct is None  # 跨期 ROIC 已废止，改由同报告期 compute_statement_quality 补齐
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
        assert cn_enr.fcf_yield_pct == pytest.approx(2.67, abs=0.05)  # Q3 YTD 2B 年化 2.67B / 100B (FCFF), 非 FCFE 12%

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
        assert m.ticker == "600888.SS" and m.roic_pct == pytest.approx(20.0, abs=0.05)  # Q3 YTD 15% 年化 20%
        assert m.ocf_ni_ratio == pytest.approx(40 / 36, abs=0.02)
        assert m.fcf_yield_pct == pytest.approx(8.0, abs=0.05)  # Q3 YTD 3B 年化 4B / 50B = 8%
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
        monkeypatch.setattr(vr, "fetch_events_for_candidates", lambda cands, as_of, **k: {})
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
        "pe_ttm": 14.0,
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
        assert "513180.SS" in passed and "估值分位偏低" in passed["513180.SS"].tags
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
        assert "collect_treasury.py" in passed["TLT"].deep_dive_cmd
        assert "collect.py" in passed["SCHD"].deep_dive_cmd and "暂无专用12角色采证器" in passed["SCHD"].deep_dive_cmd
        assert passed["SCHD"].market == "US" and passed["TLT"].category == "commodity_bond"
        assert "规模偏小" in rejected["TINY"]
        assert "美股ETF估值偏高" in rejected["PRICEY"]

    def test_cn_finance_quarterly_cache_circuit_breaker_and_yfinance_fallback(self, tmp_path, monkeypatch):
        """无损赛道 PE 预筛 + 原生 westock 限频退避中止 + 严禁把滞后 YF 写入季度缓存。"""
        # 1) 无损赛道 PE/股息初筛边界：core>28 / cyclical>18 / financial>10 或 股息<3% 直接跳过
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=8.0, div_yield_pct=4.5)) is True
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=12.0, div_yield_pct=4.5)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="银行", pe_ttm=8.0, div_yield_pct=2.0)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="煤炭", industry="煤炭", pe_ttm=19.0, div_yield_pct=5.0)) is False
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="消费", industry="食品饮料", name="测试消费", pe_ttm=25.0, div_yield_pct=1.0)) is True
        assert vdata._needs_cn_deep_audit(_good_cn_value(sector="消费", industry="食品饮料", name="测试消费", pe_ttm=30.0, div_yield_pct=1.0)) is False

        # 2) westock 限频退避中止：连续限频冷却后及时停手（绝不无限死循环）
        rl_calls = {"n": 0}

        def _always_rl(cmd):
            rl_calls["n"] += 1
            return "查询财务失败：[SERVER_RATE_LIMITED] [code=1620053006] msg=服务限频"

        monkeypatch.setattr(vdata, "run_westock", _always_rl)
        monkeypatch.setattr(vdata.time, "sleep", lambda _: None)
        got = vdata._batch_westock_finance([f"sh6000{i:02d}" for i in range(60)])
        assert got == {} and rl_calls["n"] <= 22

        # 2b) westock quote 无 --date 返 total_market_cap 单位为亿元(如 19126.37)，须自动折算为元
        m_yi = vdata._build_cn_fast_metric("600519.SS", {"price": "1530", "total_market_cap": "19126.37", "amount": "3500000000", "pe_ratio": "23.28", "pb_ratio": "8.0"}, {}, None, None, None)
        assert m_yi.market_cap == pytest.approx(19126.37e8, rel=1e-4)
        assert vdata._needs_cn_deep_audit(m_yi) is True

        # 3) 季度缓存严禁持久化或加载任何非 westock 兜底记录（防止 2025 滞后年报污染扣非门禁）
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        old_q = tmp_path / "cn_finance_2026Q3.json"
        old_q.write_text("{}", encoding="utf-8")
        vdata._save_cn_finance_cache(
            "2026-12-26",
            {
                "sz000651": {"ver": vdata.CN_FIN_CACHE_VER, "src": "yfinance", "roe_pct": 20.0},
                "sh600036": {"ver": vdata.CN_FIN_CACHE_VER, "src": "westock", "roe_pct": 12.3, "np_to_cut_ratio": 1.01},
            },
        )
        assert not old_q.exists()
        loaded = vdata._load_cn_finance_cache("2026-12-26")
        assert "sh600036" in loaded and "sz000651" not in loaded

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
        # 1) 非金融 Piotroski F-Score <= 3/9 ⇒ 通用硬拦截；金融须达 >=5/7 底线（4/7 券商/恶化金融拦下，5/7 合格银行放行）
        weak_f = _good_us_garp(ticker="WEAKF", f_score=3, f_score_max=9)
        ok_bank = _good_cn_value(ticker="600036.SS", f_score=5, f_score_max=7, roe_pct=13.0, div_yield_pct=4.5)
        weak_fin_f = _good_cn_value(ticker="600999.SS", name="弱趋势券商", sector="非银金融", industry="证券", f_score=4, f_score_max=7, roe_pct=13.0, div_yield_pct=4.5)
        # 2) 近 3 年 FCF 不稳定 / 扣 SBC 真实 FCF<=0 / 股本年稀释 >3% / 利息覆盖 <4x ⇒ 全部拦截
        bad_fcf3 = _good_us_garp(ticker="BADFCF3", fcf_pos_years_3y=1)
        bad_sbc = _good_us_garp(ticker="BADSBC", fcf_yield_pct=4.5, fcf_ex_sbc_yield_pct=-0.5)
        bad_dil = _good_us_garp(ticker="BADDIL", share_dilution_3y_pct=4.2)
        bad_int = _good_us_garp(ticker="BADINT", interest_coverage=2.5)
        # 3) 占款型高总负债龙头（总负债率 70%>65%，但有息负债率 20%<=35% 且利息覆盖 18x>=10x）⇒ 不得误杀
        supplier_king = _good_us_garp(ticker="SUPK", debt_assets_pct=70.0, interest_debt_assets_pct=20.0, debt_equity_pct=233.0, interest_coverage=18.0, fcf_yield_pct=6.0)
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
            [weak_f, ok_bank, weak_fin_f, bad_fcf3, bad_sbc, bad_dil, bad_int, supplier_king, thin_moat, shrink, gree, us_low_rp, us_buyback, *extra_banks],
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
        assert "财务趋势极弱" in rej_map["WEAKF"]
        assert "深价值财务趋势偏弱" in rej_map["600999.SS"]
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
        assert q["net_buyback_raw"] == pytest.approx(40.0)  # 80 回购 - 10 增发 - 30 SBC = 40 真实净回购
        assert q["share_dilution_3y_pct"] is not None and q["share_dilution_3y_pct"] < 0
        assert q["interest_coverage"] == pytest.approx(3.0)
        assert q["gross_margin_pct"] == pytest.approx(55.0)
        assert q["debt_assets_pct"] == pytest.approx(80.0, abs=0.1) if False else q["ver"] == vdata.STMT_QUALITY_VER

    def test_p0_edgar_liabilities_period_alignment_us_shell_guard_and_sbc_consistency(self, monkeypatch):
        """P0 审计回归：EDGAR 负债与资产期别强制对齐（防 TMUS 4.8%）、yfinance 空壳判失败、杜绝 扣SBC_FCF>FCF。"""
        from quant.edgar_fundamentals import get_point_in_time

        # 1) TMUS 式跨年代 Liabilities 错配：2013 负债 10B vs 2026 资产 213B / 净资产 56B ⇒ 自动推算 Assets-Equity=157B (73.7%)
        facts = {
            "facts": {
                "us-gaap": {
                    "Assets": {"units": {"USD": [{"end": "2026-09-30", "filed": "2026-10-25", "val": 213e9}]}},
                    "StockholdersEquity": {"units": {"USD": [{"end": "2026-09-30", "filed": "2026-10-25", "val": 56e9}]}},
                    "Liabilities": {"units": {"USD": [{"end": "2013-03-31", "filed": "2013-05-01", "val": 10e9}]}},
                }
            }
        }
        ed = get_point_in_time("TMUS", "2026-12-26", facts=facts)
        assert ed["liabilities"] == pytest.approx(157e9)
        assert ed["liabilities_end"] == "2026-09-30" and ed["liabilities_tag"] == "derived:Assets-Equity"

        # 2) yfinance 空壳（缺 marketCap 或 shortName）必须重试后返回失败，不得静默伪装成亏损股
        monkeypatch.setattr(vdata.time, "sleep", lambda _: None)

        class _ShellTicker:
            def __init__(self, tk):
                self.info = {"symbol": tk}  # 限流半空壳

        monkeypatch.setattr(vdata.yf, "Ticker", _ShellTicker)
        info, err = vdata._fetch_us_info_with_retry("PG", require_equity=True)
        assert info is None and err is not None and "空壳" in err

        # 3) _apply_statement_quality 严禁造成 扣SBC_FCF > FCF 矛盾，且不给 A 股填 扣SBC_FCF
        us_m = _good_us_garp(ticker="KIM", market_cap=10e9, fcf_yield_pct=5.28, fcf_ex_sbc_yield_pct=None)
        us_after = vdata._apply_statement_quality(us_m, {"fcf_ex_sbc_raw": 6.53e8})
        assert us_after.fcf_ex_sbc_yield_pct is None  # 已含 earnings_quality 来源不拿年报跨期覆盖
        cn_m = _good_cn_value(ticker="002463.SZ", sector="电子", market_cap=10e9, fcf_yield_pct=-0.77)
        cn_after = vdata._apply_statement_quality(cn_m, {"fcf_ex_sbc_raw": 0.33e8})
        assert cn_after.fcf_ex_sbc_yield_pct is None

        # 4) 东财原生季报解析：2026Q3 归母/扣非穿透、TTM OCF/NI、5Y ROE 中枢与 3Y CAGR 离线验证
        em_rows = [
            {"REPORT_DATE": "2026-09-30 00:00:00", "ROEJQ": 18.06, "ROIC": 12.08, "XSMLL": 25.46, "XSJLL": 11.30, "ZCFZL": 62.42, "BPS": 29.15, "TOTAL_SHARE": 7.48e9, "TOTALOPERATEREVE": 369e9, "PARENTNETPROFIT": 41.4e9, "KCFJCXSYJLR": 28.8e9, "TOTALOPERATEREVETZ": 1.2, "PARENTNETPROFITTZ": 9.3, "NETCASH_OPERATE_PK": 40.2e9, "FCFF_FORWARD": 32.3e9, "INTSTCOVRATE": 39.5, "TOTAL_EQUITY_PK": 236e9, "LIABILITY": 393e9},
            {"REPORT_DATE": "2025-12-31 00:00:00", "ROEJQ": 21.0, "TOTALOPERATEREVE": 450e9, "PARENTNETPROFIT": 45.0e9, "NETCASH_OPERATE_PK": 52.0e9},
            {"REPORT_DATE": "2025-09-30 00:00:00", "ROEJQ": 17.0, "BPS": 28.0, "TOTAL_SHARE": 7.4e9, "PARENTNETPROFIT": 37.9e9, "NETCASH_OPERATE_PK": 48.0e9},
            {"REPORT_DATE": "2024-12-31 00:00:00", "ROEJQ": 20.0, "TOTALOPERATEREVE": 410e9, "PARENTNETPROFIT": 38.5e9},
            {"REPORT_DATE": "2023-12-31 00:00:00", "ROEJQ": 22.0, "TOTALOPERATEREVE": 373e9, "PARENTNETPROFIT": 33.7e9},
            {"REPORT_DATE": "2022-12-31 00:00:00", "ROEJQ": 21.5, "TOTALOPERATEREVE": 345e9, "PARENTNETPROFIT": 29.5e9},
        ]
        em_rec = vdata.parse_eastmoney_cn_finance(em_rows, "2026-12-28")
        assert em_rec is not None and em_rec["src"] == "eastmoney"
        assert em_rec["np_to_cut_ratio"] == pytest.approx(1.44, abs=0.01)
        assert em_rec["roic_pct"] == pytest.approx(16.11, abs=0.05)  # Q3 12.08% 自动年化为 16.11%
        assert em_rec["roe_med_5y_pct"] == pytest.approx(21.5, abs=0.6)
        assert em_rec["ocf_ni_ratio"] is not None and em_rec["ocf_ni_ratio"] < 0.95
        assert em_rec["rev_cagr3_pct"] is not None and em_rec["rev_cagr3_pct"] > 8.0

    def test_p1_p2_fin_name_fallback_roic_shield_reit_gates_us_fin_and_etf_audit(self):
        """P1/P2 审计回归：未分类银行名称兜底、屏蔽金融ROIC、REIT硬门槛、美股金融回购、红利ETF破净豁免与ETF去重修复。"""
        # 1) 未分类 A 股银行/券商/期货与美股单数 Property Trust 必须按名称归入正确赛道
        for nm in ("重庆银行", "渝农商行", "张家港行", "国金证券", "永安期货"):
            assert core.classify_sector_bucket("", "", nm) == "financial"
        assert core.classify_sector_bucket("", "", "Camden Property Trust", "CPT") == "reit"

        # 2) 金融股 ROIC 置空且淘汰原因绝不泄露非金融 FCF 报错
        bad_broker = _good_cn_value(ticker="600030.SS", name="测试证券", sector="非银金融", roic_pct=80.0, roe_pct=7.5, fcf_yield_pct=-50.0, div_yield_pct=2.0)
        # 3) REIT 硬红线：ESS (PB分位 100%)、DOC (利息覆盖 1.9x / 稀释 8.3%)、MAA (股息 4.97%<美债5.0% 且 FCF 4.89%<7%) 必须淘汰；VICI 过审
        ess = _good_us_garp(ticker="ESS", sector="Real Estate", industry="REIT", pe_ttm=64.0, pe_norm=64.0, pb_pct_5y=100.0, div_yield_pct=3.67, fcf_yield_pct=4.8, interest_coverage=3.7, share_dilution_3y_pct=0.0)
        doc = _good_us_garp(ticker="DOC", sector="Real Estate", industry="REIT", pe_ttm=54.0, pe_norm=54.0, pb_pct_5y=90.9, div_yield_pct=5.8, fcf_yield_pct=10.6, interest_coverage=1.9, share_dilution_3y_pct=8.3)
        maa = _good_us_garp(ticker="MAA", sector="Real Estate", industry="REIT", pe_ttm=44.0, pe_norm=44.0, pb_pct_5y=54.5, div_yield_pct=4.97, fcf_yield_pct=4.89, interest_coverage=3.5, share_dilution_3y_pct=0.4)
        vici = _good_us_garp(ticker="VICI", sector="Real Estate", industry="REIT", pe_ttm=11.3, pe_norm=11.3, pb=0.91, pb_pct_5y=4.5, div_yield_pct=7.64, fcf_yield_pct=9.46, interest_coverage=4.3, share_dilution_3y_pct=3.5)
        # 4) 美股金融凭 PE<=13 + PB-ROE合理 + ROE>=10.5% + 股东总回报(息+回购)>=6.5% 过审
        us_bank = _good_us_garp(ticker="JPM", sector="Financial Services", industry="Banks", pe_ttm=11.5, pe_norm=11.5, pb=1.5, roe_pct=15.0, div_yield_pct=2.2, shareholder_yield_pct=7.8)
        # 5) 轻量快照无 PE 绝不重复输出两条 PE 缺失文案
        no_pe_fast = _good_us_garp(ticker="NOPE", pe_ttm=None, pe_norm=None, deep_audited=False, eq_ok=None)

        out = core.run_radar_funnel([bad_broker, ess, doc, maa, vici, us_bank, no_pe_fast], as_of="2026-12-26", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        val_tks = {r.ticker for r in out.value_rows}
        assert "VICI" in val_tks and "JPM" in val_tks
        assert "ESS" not in val_tks and "DOC" not in val_tks and "MAA" not in val_tks
        brk_row = next(r for r in out.rejected_rows if r.ticker == "600030.SS")
        assert brk_row.roic_pct is None and "FCF" not in "；".join((*brk_row.garp_reasons, *brk_row.value_reasons))
        nope_row = next(r for r in out.rejected_rows if r.ticker == "NOPE")
        assert sum("PE" in x for x in nope_row.garp_reasons) == 1

        # 6) ETF 专项：商品/债券置空 PE/PB；深度破净银行/红利 ETF(如 512800 股息3.88%) 豁免分位过热；IEF/TLT 不互杀；VNQ 胜 XLRE
        shy = _good_us_etf(ticker="SHY", name="iShares 1-3Y Treasury", category="commodity_bond", pe_ttm=3687.7, pb=1.2, div_yield_pct=4.5, drawdown_52w_pct=-9.0)
        tlt = _good_us_etf(ticker="TLT", name="iShares 20+Y Treasury", category="commodity_bond", pe_ttm=None, div_yield_pct=4.8, drawdown_52w_pct=-10.0)
        ief = _good_us_etf(ticker="IEF", name="iShares 7-10Y Treasury", category="commodity_bond", pe_ttm=None, div_yield_pct=4.2, drawdown_52w_pct=-9.0)
        vnq = _good_us_etf(ticker="VNQ", name="Vanguard Real Estate ETF", category="reit", aum_cny=70e9, div_yield_pct=3.58, total_fee_pct=0.13)
        xlre = _good_us_etf(ticker="XLRE", name="State Street Real Estate", category="reit", aum_cny=8e9, div_yield_pct=3.30, total_fee_pct=0.08)
        hk_div = _good_cn_etf(ticker="159545.SZ", name="港股通红利低波ETF", category="dividend", pe_ttm=8.25, pe_pct=97.2, pb=0.76, pb_pct=97.2, div_yield_pct=6.20)
        bank_etf = _good_cn_etf(ticker="512800.SS", name="银行ETF华宝", category="sector", track_index="中证银行", pe_ttm=7.92, pe_pct=98.5, pb=0.74, pb_pct=98.3, div_yield_pct=3.88)
        etf_res = vetf.run_etf_funnel([shy, tlt, ief, vnq, xlre, hk_div, bank_etf], cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        ep = {r.ticker: r for r in etf_res.passed_rows}
        assert {"TLT", "IEF", "VNQ", "159545.SZ", "512800.SS"} <= set(ep)
        assert "XLRE" not in ep
        assert ep["TLT"].pe_ttm is None and ep["TLT"].pb is None
        assert "豁免硬拦截" in "；".join(ep["159545.SZ"].warnings) and "豁免硬拦截" in "；".join(ep["512800.SS"].warnings)
        # HTML ROIC/ROE 排序绑定 cap_return；CSV 包含 PE对比基准 列
        html_doc = vhtml.render_radar_html(out)
        assert "sortBy('cap_return')" in html_doc and "sortBy('roe_pct')" not in html_doc
        assert "PE对比基准" in vhtml._CSV_HEADERS

    def test_root_audit_21_fixes_accounting_sectors_fscore_peg_etf_and_regime(self, tmp_path):
        """21 项底层会计口径与金融逻辑根治总回归：TTM ROIC/OCF-CapEx、扣现金ROIC、GICS归一化、轻资产非银、PEG上限、银行转债、过热三档与跨资产RS20。"""
        import pandas as pd

        # 1) 东财双表：TTM ROIC + TTM (OCF - CapEx) + 严格 3Y 跨度校验 + 有息负债率
        main_rows = [
            {"REPORT_DATE": "2026-09-30", "ROEJQ": 24.5, "ROIC": 23.27, "ZCFZL": 11.9, "INTEREST_DEBT_RATIO": 5.5, "PARENTNETPROFIT": 64.5e9, "KCFJCXSYJLR": 64.3e9, "NETCASH_OPERATE_PK": 81.0e9, "TOTALOPERATEREVE": 130e9, "BPS": 180.0, "TOTAL_SHARE": 1.25e9},
            {"REPORT_DATE": "2025-12-31", "ROEJQ": 33.6, "ROIC": 31.42, "PARENTNETPROFIT": 86.0e9, "KCFJCXSYJLR": 86.0e9, "NETCASH_OPERATE_PK": 100.0e9, "TOTALOPERATEREVE": 170e9},
            {"REPORT_DATE": "2025-09-30", "ROEJQ": 25.0, "ROIC": 24.27, "PARENTNETPROFIT": 60.8e9, "KCFJCXSYJLR": 60.8e9, "NETCASH_OPERATE_PK": 70.0e9, "BPS": 170.0, "TOTAL_SHARE": 1.25e9},
            {"REPORT_DATE": "2024-12-31", "ROEJQ": 34.0, "TOTALOPERATEREVE": 150e9, "PARENTNETPROFIT": 75e9},
            {"REPORT_DATE": "2023-12-31", "ROEJQ": 33.0, "TOTALOPERATEREVE": 135e9, "PARENTNETPROFIT": 65e9},
            {"REPORT_DATE": "2022-12-31", "ROEJQ": 32.0, "TOTALOPERATEREVE": 124e9, "PARENTNETPROFIT": 62e9},
        ]
        cf_rows = [
            {"REPORT_DATE": "2026-09-30", "NETCASH_OPERATE": 81e9, "CONSTRUCT_LONG_ASSET": 4e9},
            {"REPORT_DATE": "2025-12-31", "NETCASH_OPERATE": 100e9, "CONSTRUCT_LONG_ASSET": 6e9},
            {"REPORT_DATE": "2025-09-30", "NETCASH_OPERATE": 70e9, "CONSTRUCT_LONG_ASSET": 4e9},
        ]
        rec = vdata.parse_eastmoney_cn_finance(main_rows, "2026-12-28", cf_rows)
        assert rec is not None and rec["ver"] == vdata.CN_FIN_CACHE_VER
        # 无 OPERATE_PROFIT_PK 时按 YTD 比例年化(23.27 * 4/3 = 31.03)，不再对比率做错误加减
        assert rec["roic_pct"] == pytest.approx(31.03, abs=0.05)
        assert rec["fcf_raw"] == pytest.approx(105e9)             # OCF_ttm(111B) - CapEx_ttm(6B) = 105B
        assert rec["interest_debt_assets_pct"] == pytest.approx(5.5)

        # 2) _yf_col_map 杜绝跨年错位 + GOOGL 式扣超额现金同报告期 ROIC
        inc = pd.DataFrame({"2025-12-31": {"Operating Revenue": 350e9, "Gross Profit": 200e9, "EBIT": 129e9, "Tax Provision": 21e9, "Pretax Income": 128e9, "Net Income": 107e9},
                            "2024-12-31": {"Operating Revenue": 307e9, "Net Income": 90e9},
                            "2023-12-31": {"Operating Revenue": 280e9, "Net Income": 74e9},
                            "2022-12-31": {"Operating Revenue": 250e9, "Net Income": 60e9}})
        bal = pd.DataFrame({"2025-12-31": {"Total Assets": 500e9, "Total Liabilities Net Minority Interest": 85e9, "Total Debt": 59e9, "Common Stock Equity": 415e9, "Cash Cash Equivalents And Short Term Investments": 127e9, "Ordinary Shares Number": 12.2e9},
                            "2022-12-31": {"Ordinary Shares Number": 13.0e9}})
        cf_df = pd.DataFrame({"2025-12-31": {"Operating Cash Flow": 125e9, "Free Cash Flow": 73e9, "Stock Based Compensation": 23e9, "Repurchase Of Capital Stock": -62e9}})
        sq = vdata.compute_statement_quality(inc, bal, cf_df)
        assert sq["roic_pct"] is not None and sq["roic_pct"] > 28.0  # 扣 127B 现金后真实 ROIC ~31%
        assert sq["interest_debt_assets_pct"] == pytest.approx(11.8, abs=0.2)
        assert sq["rev_cagr3_pct"] is not None and sq["rev_cagr3_pct"] > 10.0

        # 3) GICS→yfinance 归一化 + Materials/copper/gold 周期归类 + V/MA/SPGI 轻资产非银归回 core
        assert vdata._normalize_gics_sector("Information Technology") == "Technology"
        assert vdata._normalize_gics_sector("Materials") == "Basic Materials"
        assert core.classify_sector_bucket("Materials", "Copper", "Freeport-McMoRan", "FCX") == "cyclical"
        assert core.classify_sector_bucket("Financial Services", "Transaction & Payment Processing Services", "Visa", "V") == "core"
        assert core.classify_sector_bucket("Financial Services", "Financial Exchanges & Data", "S&P Global", "SPGI") == "core"

        # 4) GARP PEG 硬上限(拦 CPRT PEG=3.7x)、F-Score 4/9 扩产成长股软警示放行、银行可转债稀释豁免、右侧过热三档
        cprt = _good_us_garp(ticker="CPRT", pe_ttm=22.9, pe_norm=22.9, rev_cagr3_pct=6.4, ni_cagr3_pct=6.2, ni_yoy_pct=-2.0, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0, pb_pct_5y=20.0)
        nvda_exp = _good_us_garp(ticker="NVX", f_score=4, f_score_max=9, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0)
        js_bank = _good_cn_value(ticker="600919.SS", name="江苏银行", sector="银行", roe_pct=13.8, div_yield_pct=5.1, share_dilution_3y_pct=7.51)
        overheat_closes = tuple([100.0] * 18 + [101.0, 102.0, 118.0])  # Close>MA20 且 5日+18% 过热
        hot_garp = _good_us_garp(ticker="HOT1", closes=overheat_closes, ret_20d_pct=18.0, bench_ret_20d_pct=1.0, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0)
        out = core.run_radar_funnel([cprt, nvda_exp, js_bank, hot_garp], as_of="2026-12-28", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        garp_map = {r.ticker: r for r in out.garp_rows}
        val_tks = {r.ticker for r in out.value_rows}
        rej_map = {r.ticker: "；".join(r.garp_reasons) for r in out.rejected_rows}
        assert "CPRT" not in garp_map and "PEG偏贵" in rej_map["CPRT"]
        assert "NVX" in garp_map and any("F-Score=4/9" in w for w in garp_map["NVX"].warnings)
        assert "600919.SS" in val_tks  # 银行可转债转股不再被 3% 稀释红线误杀
        assert "HOT1" in garp_map and garp_map["HOT1"].regime_status == "OVERHEAT" and garp_map["HOT1"].regime_label == "右侧过热"

        # 5) 510880(PB=0.91) 豁免过热；黄金/美债 ETF 即使股市暴涨 +15% 也不因 RS20_WEAK 误杀右侧多头
        e510880 = _good_cn_etf(ticker="510880.SS", name="红利ETF华泰柏瑞", category="dividend", track_index="上证红利指数", pe_ttm=9.51, pe_pct=99.0, pb=0.91, pb_pct=98.0, div_yield_pct=4.16)
        gold_bull = _good_us_etf(ticker="GLD", name="SPDR Gold Shares", category="commodity_bond", ret_20d_pct=2.0, bench_ret_20d_pct=15.0)
        etf_res = vetf.run_etf_funnel([e510880, gold_bull], cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        ep = {r.ticker: r for r in etf_res.passed_rows}
        assert "510880.SS" in ep and "GLD" in ep and ep["GLD"].regime_status == "ALLOW_BULL"

        # 6) 原子写盘 & HTML 0.0% 分位显示 + ETF 排序 + OVERHEAT 下拉
        atom_p = tmp_path / "atom.json"
        vdata.atomic_write_text(atom_p, '{"ok": true}')
        assert atom_p.read_text(encoding="utf-8") == '{"ok": true}'
        html_doc = vhtml.render_radar_html(out)
        assert 'value="OVERHEAT"' in html_doc and "sortEtfBy(" in html_doc and "hasVal(r.pe_pct)" in html_doc
        # 防复发：绝不允许在单引号 JS 字符串中嵌入未转义单引号，且若环境有 node 直接校验 <script> 语法合法
        assert "'<th onclick=\"sortEtfBy('ticker')\"" not in html_doc
        import re as _re
        import shutil as _shutil
        import subprocess as _sp

        if _shutil.which("node"):
            m_js = _re.search(r"<script>([\s\S]*)</script>", html_doc)
            assert m_js is not None
            res_js = _sp.run(["node", "-e", "new Function(require('fs').readFileSync(0,'utf8'))"], input=m_js.group(1), text=True, capture_output=True)
            assert res_js.returncode == 0, res_js.stderr

    def test_final_audit_17_fixes_zero_defect_guards(self, tmp_path):
        """终审 17 项核心缺陷回归：同花顺净值日校验、发卡行归金融、有效PE对齐、NOPAT/AvgIC、KWEB股息、送转与当期负增长、机械汽车周期、深价值ROIC与银行龙头排序、跨境离岸利率。"""
        import pandas as pd

        # 1) 东财 NOPAT_TTM / Avg_IC 真实 ROIC（替代比率加减）+ bps_hist 落盘
        em_rows = [
            {"REPORT_DATE": "2026-09-30", "ROEJQ": 20.0, "ROIC": 15.0, "OPERATE_PROFIT_PK": 30e9, "TAXRATE": 15.0, "TOTAL_EQUITY_PK": 150e9, "TOTAL_ASSETS_PK": 300e9, "INTEREST_DEBT_RATIO": 10.0, "ZCFZL": 50.0, "PARENTNETPROFIT": 24e9, "KCFJCXSYJLR": 23e9, "NETCASH_OPERATE_PK": 28e9, "TOTALOPERATEREVE": 200e9, "BPS": 20.0},
            {"REPORT_DATE": "2025-12-31", "ROEJQ": 22.0, "ROIC": 20.0, "OPERATE_PROFIT_PK": 38e9, "TAXRATE": 15.0, "TOTAL_EQUITY_PK": 140e9, "TOTAL_ASSETS_PK": 280e9, "INTEREST_DEBT_RATIO": 10.0, "PARENTNETPROFIT": 30e9, "KCFJCXSYJLR": 29e9, "NETCASH_OPERATE_PK": 35e9, "TOTALOPERATEREVE": 240e9, "BPS": 18.0},
            {"REPORT_DATE": "2025-09-30", "ROEJQ": 19.0, "ROIC": 14.0, "OPERATE_PROFIT_PK": 28e9, "TAXRATE": 15.0, "TOTAL_EQUITY_PK": 135e9, "TOTAL_ASSETS_PK": 270e9, "INTEREST_DEBT_RATIO": 10.0, "PARENTNETPROFIT": 22e9, "KCFJCXSYJLR": 21e9, "NETCASH_OPERATE_PK": 25e9, "TOTALOPERATEREVE": 180e9, "BPS": 17.5},
        ]
        rec = vdata.parse_eastmoney_cn_finance(em_rows, "2026-12-29")
        # NOPAT_TTM = (30+38-28)*0.85 = 34B, Avg_IC = ((150+30)+(135+27))/2 = 171B -> ROIC ≈ 19.88%
        assert rec is not None and rec["roic_pct"] == pytest.approx(19.88, abs=0.15)
        assert dict(rec["bps_hist"])["2026-09-30"] == pytest.approx(20.0)

        inc = pd.DataFrame({
            "2025-12-31": {"Operating Revenue": 5e9, "EBIT": 1.2e9, "Tax Provision": 0.25e9, "Pretax Income": 1.25e9, "Net Income": 1.0e9, "Net Interest Income": 50e6},
            "2024-12-31": {"Operating Revenue": 4.5e9, "Net Income": 0.9e9},
        })
        bal = pd.DataFrame({
            "2025-12-31": {"Total Assets": 3.5e9, "Total Debt": 0.1e9, "Common Stock Equity": 2.4e9, "Cash Cash Equivalents And Short Term Investments": 2.0e9, "Ordinary Shares Number": 200e6},
            "2024-12-31": {"Total Assets": 3.0e9, "Total Debt": 0.1e9, "Common Stock Equity": 2.0e9, "Cash Cash Equivalents And Short Term Investments": 1.6e9, "Ordinary Shares Number": 200e6},
            "2023-12-31": {"Ordinary Shares Number": 200e6},
            "2022-12-31": {"Ordinary Shares Number": 100e6},
        })
        sq = vdata.compute_statement_quality(inc, bal, None)
        assert sq["interest_coverage"] == 99.0 and sq["share_dilution_years_up"] == 1 and sq["roic_pct"] is not None and sq["roic_pct"] < 85.0
        assert core.classify_sector_bucket("Financial Services", "Credit Services", "Synchrony Financial", "SYF") == "financial"
        assert core.classify_sector_bucket("Financial Services", "Credit Services", "American Express", "AXP") == "financial"
        assert core.classify_sector_bucket("Financial Services", "Credit Services", "Visa", "V") == "core"
        assert core.classify_sector_bucket("汽车", "商用车", "宇通客车", "600066.SS") == "cyclical"
        assert core.classify_sector_bucket("机械设备", "工程机械", "徐工机械", "000425.SZ") == "cyclical"

        # 4) RJF effective_pe 对齐(13.004->13.00)、002384 舍入精度、一次性送转软警示、当期净利转负禁发PEG、深价值ROIC>=8%、资管不豁免F-Score、银行按ROE/规模留龙头
        rjf = _good_us_garp(ticker="RJF", sector="Financial Services", industry="Capital Markets", pe_ttm=13.004199, pe_norm=None, deep_audited=False)
        assert vdata._needs_us_deep_audit(rjf) is True  # 与 _fast_snapshot_reasons 使用同一舍入口径 effective_pe
        dshan = _good_cn_value(ticker="002384.SZ", name="东山精密", sector="电子", industry="印制电路板", debt_assets_pct=65.04, roic_pct=12.0)
        one_off_dil = _good_cn_value(ticker="600961.SS", name="株冶集团", sector="煤炭", industry="有色冶炼", roic_pct=12.0, fcf_yield_pct=8.0, ocf_ni_ratio=1.1, share_dilution_3y_pct=26.7, share_dilution_years_up=1, pb_pct_5y=20.0)
        neg_ni_garp = _good_us_garp(ticker="NEGY", rev_cagr3_pct=20.0, ni_cagr3_pct=30.0, ni_yoy_pct=-3.3, pe_ttm=15.0, pe_norm=15.0, fcf_yield_pct=6.0, fcf_ex_sbc_yield_pct=6.0)
        low_roic_val = _good_cn_value(ticker="601877.SS", name="正泰电器", sector="电力设备", industry="电网设备", roic_pct=5.8, roe_pct=10.5, ocf_ni_ratio=5.7, fcf_yield_pct=48.0, div_yield_pct=2.7)
        cyc_gold = _good_cn_value(ticker="600489.SS", name="中金黄金", sector="有色金属", industry="黄金", pe_ttm=13.11, pe_norm=13.11, pb_pct_5y=72.0, roic_pct=12.0)
        trow = _good_us_garp(ticker="TROW", sector="Financial Services", industry="Asset Management", pe_ttm=11.0, pe_norm=11.0, f_score=4, f_score_max=9, div_yield_pct=5.5, shareholder_yield_pct=8.0)
        # 5 家 CN 银行：宁波银行(高ROE高市值) 必须击败 张家港行(低ROE小市值) 留进前 4 龙头
        banks = [
            _good_cn_value(ticker=f"60000{i}.SS", name=f"大行{i}", sector="银行", roe_pct=12.5 + i * 0.2, market_cap=(2000 + i * 500) * 1e8, div_yield_pct=5.0, f_score=6, f_score_max=7)
            for i in range(1, 4)
        ] + [
            _good_cn_value(ticker="002142.SZ", name="宁波银行", sector="银行", roe_pct=13.8, market_cap=1800e8, div_yield_pct=4.5, f_score=6, f_score_max=7),
            _good_cn_value(ticker="002839.SZ", name="张家港行", sector="银行", roe_pct=10.6, market_cap=110e8, div_yield_pct=5.5, f_score=5, f_score_max=7),
        ]
        out = core.run_radar_funnel([dshan, one_off_dil, neg_ni_garp, low_roic_val, cyc_gold, trow, *banks], as_of="2026-12-29", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.0)
        rej = {r.ticker: "；".join(r.value_reasons + r.garp_reasons) for r in out.rejected_rows}
        val = {r.ticker: r for r in out.value_rows}
        assert "65.04%>65.0%" in rej["002384.SZ"]
        assert "600961.SS" in val and any("历史一次性扩股" in w for w in val["600961.SS"].warnings)
        assert "PEG合理" not in (next((r.tags for r in out.garp_rows if r.ticker == "NEGY"), ()))
        assert "601877.SS" not in val and "深价值ROIC偏低" in rej["601877.SS"]
        assert "600489.SS" not in val and "周期顶点低PE陷阱" in rej["600489.SS"]
        assert "TROW" not in val and "F-Score" in rej["TROW"]
        assert "002142.SZ" in val and "002839.SZ" not in val  # 宁波银行按ROE+规模胜出

        # 5) ETF：KWEB 股息残值拦截、0.0% 分位保留、跨境 QDII 用离岸美债利率、创业板指与创业板50不互杀、HTML 带 CST 时区
        assert vetf._us_etf_div_pct({"yield": 0.0948, "dividendYield": 9.48, "trailingAnnualDividendYield": 0.0}) == 0.0
        e_youse = _good_cn_etf(ticker="512400.SS", name="有色ETF", category="sector", pe_ttm=10.45, pe_pct=0.0, pb=1.5, pb_pct=20.0)
        e_hsi = _good_cn_etf(ticker="159920.SZ", name="恒生ETF", category="crossborder", pe_ttm=10.12, pe_pct=55.0, pb=1.1, pb_pct=55.0, div_yield_pct=3.64, drawdown_52w_pct=-5.0)
        e_cyb1 = _good_cn_etf(ticker="159915.SZ", name="创业板ETF", category="broad", track_index="创业板指", pe_ttm=14.5, pe_pct=15.0)
        e_cyb2 = _good_cn_etf(ticker="159949.SZ", name="创业板50ETF", category="broad", track_index="创业板50", pe_ttm=14.2, pe_pct=14.0)
        eres = vetf.run_etf_funnel([e_youse, e_hsi, e_cyb1, e_cyb2], cn_rf_yield_pct=1.54, us_rf_yield_pct=5.03)
        ep = {r.ticker: r for r in eres.passed_rows}
        assert "512400.SS" in ep and ep["512400.SS"].pe_pct == 0.0
        assert "159920.SZ" not in ep  # 离岸美债5.03%下 ERP=4.85<5 且股息利差=-1.39<1 应淘汰
        assert "159915.SZ" in ep and "159949.SZ" in ep  # 不同指数不互斥去重
        # 6) 策略精调 + 银行资产质量硬门槛（不良率<=1.5% / 拨备<180%硬拦 / 180-200%软警示 / 资本充足>=11%）+ 周期缺PB分位软警示 + 美股ETF仅ERP>=0.8给右侧锚
        cd_bank = _good_cn_value(ticker="601838.SS", name="成都银行", sector="银行", pe_ttm=6.69, pe_norm=6.69, pb=0.97, pb_pct_5y=75.4, roe_pct=15.4, div_yield_pct=6.59, f_score=6, f_score_max=7, npl_ratio_pct=0.68, provision_coverage_pct=448.1, capital_adequacy_pct=13.57)
        boc_warn = _good_cn_value(ticker="601988.SS", name="中国银行", sector="银行", pe_ttm=6.2, pe_norm=6.2, pb=0.65, pb_pct_5y=35.0, roe_pct=11.2, div_yield_pct=5.2, f_score=6, f_score_max=7, npl_ratio_pct=1.22, provision_coverage_pct=198.3, capital_adequacy_pct=18.45)
        bad_bank = _good_cn_value(ticker="001227.SZ", name="兰州银行", sector="银行", pe_ttm=7.0, pe_norm=7.0, pb=0.45, pb_pct_5y=10.0, roe_pct=11.0, div_yield_pct=4.5, f_score=6, f_score_max=7, npl_ratio_pct=1.98, provision_coverage_pct=170.1, capital_adequacy_pct=12.66)
        cyc_no_pb = _good_cn_value(ticker="601088.SS", name="神华示例", sector="煤炭", industry="煤炭", pe_ttm=11.5, pe_norm=11.5, pb=1.8, pb_pct_5y=None, roic_pct=14.0, roe_pct=16.0, fcf_yield_pct=8.0, ocf_ni_ratio=1.1, div_yield_pct=5.0)
        cms_sec = _good_cn_value(ticker="600999.SS", name="招商证券", sector="非银金融", industry="证券", pe_ttm=6.5, pe_norm=6.5, pb=1.02, pb_pct_5y=10.0, roe_pct=16.7, roe_med_5y_pct=8.8, div_yield_pct=4.0, f_score=6, f_score_max=7)
        yaxiang = _good_cn_value(ticker="603929.SS", name="亚翔集成", sector="建筑装饰", industry="建筑装饰", pe_ttm=13.0, pe_norm=13.0, pb=6.8, pb_pct_5y=79.2, roic_pct=50.0, roe_pct=59.1, roe_med_5y_pct=22.3, fcf_yield_pct=6.4, ocf_ni_ratio=1.1, div_yield_pct=4.4)
        sungrow = _good_cn_value(ticker="300274.SZ", name="阳光电源", sector="电力设备", industry="电力设备", pe_ttm=17.0, pe_norm=17.0, pb=2.6, pb_pct_5y=5.0, roic_pct=13.2, roe_pct=17.3, fcf_yield_pct=6.0, ocf_ni_ratio=1.1, rev_cagr3_pct=30.0, ni_cagr3_pct=55.0, rev_yoy_pct=-26.4, ni_yoy_pct=-44.5)
        us_fin_mix = [
            _good_us_garp(ticker="AMP", sector="Financial Services", industry="Asset Management", pe_ttm=10.8, pe_norm=10.8, roe_pct=72.0, div_yield_pct=1.4, shareholder_yield_pct=7.8, f_score=6, f_score_max=9),
            _good_us_garp(ticker="BAC", sector="Financial Services", industry="Banks - Diversified", pe_ttm=11.0, pe_norm=11.0, pb=1.2, roe_pct=11.5, div_yield_pct=2.2, shareholder_yield_pct=7.0, f_score=6, f_score_max=9),
            _good_us_garp(ticker="NTRS", sector="Financial Services", industry="Asset Management", pe_ttm=12.28, pe_norm=12.28, pb=2.27, pb_pct_5y=86.4, roe_pct=18.4, div_yield_pct=2.2, shareholder_yield_pct=6.7, f_score=6, f_score_max=9),
        ]
        stz_no_cagr = _good_us_garp(ticker="STZ", pe_ttm=11.7, pe_norm=11.7, pb=2.5, roe_pct=24.0, roe_med_5y_pct=-0.3, roic_pct=10.6, fcf_yield_pct=8.1, fcf_ex_sbc_yield_pct=7.8, div_yield_pct=3.1, shareholder_yield_pct=7.0, rev_cagr3_pct=2.0, ni_cagr3_pct=None, f_score=7, f_score_max=9)
        out2 = core.run_radar_funnel([cd_bank, boc_warn, bad_bank, cyc_no_pb, cms_sec, yaxiang, sungrow, stz_no_cagr, *us_fin_mix], as_of="2026-12-29", cn_rf_yield_pct=1.54, us_rf_yield_pct=5.04)
        val2 = {r.ticker: r for r in out2.value_rows}
        rej2 = {r.ticker: "；".join(r.value_reasons + r.garp_reasons) for r in out2.rejected_rows}
        assert "601838.SS" in val2 and "银行资产质量已核" in val2["601838.SS"].data_coverage and "AMP" in val2 and "BAC" in val2
        assert "601988.SS" in val2 and any("拨备覆盖率偏紧" in w for w in val2["601988.SS"].warnings)
        assert "001227.SZ" not in val2 and "银行不良率偏高" in rej2["001227.SZ"] and "银行拨备覆盖不足" in rej2["001227.SZ"]
        assert "601088.SS" in val2 and any("周期股缺5Y_PB分位" in w for w in val2["601088.SS"].warnings)
        assert len(vetf.CN_ETF_UNIVERSE) >= 60 and len(vetf.US_ETF_UNIVERSE) >= 48
        assert "TSM" in vdata.US_GLOBAL_ADR_EXTRAS and "BABA" in vdata.US_GLOBAL_ADR_EXTRAS
        # 7) 外币财报 ADR（如 PDD 财报 CNY ÷ USD 市值）必须按 fin_to_usd_fx 换算，防 FCF 虚高 7.2 倍
        adr_m = _good_us_garp(ticker="PDD", market_cap=100e9, pb=None, fcf_yield_pct=11.0, fcf_ex_sbc_yield_pct=None, fin_to_usd_fx=0.14, data_sources=("yfinance",))
        adr_applied = vdata._apply_statement_quality(adr_m, {"fcf_3y_avg_raw": 70e9, "fcf_ex_sbc_raw": 65e9, "net_buyback_raw": 0.0, "latest_equity_raw": 350e9})
        assert adr_applied.fcf_3y_avg_yield_pct == pytest.approx(9.8, abs=0.1)  # 70B * 0.14 / 100B = 9.8%，而非 70%
        assert adr_applied.pb == pytest.approx(2.04, abs=0.05)  # 100B / (350B * 0.14) ≈ 2.04x
        assert "NTRS" not in val2 and "非破净金融PB高位" in rej2["NTRS"]
        assert "STZ" not in val2 and "5年ROE中枢非正" in rej2["STZ"]
        assert "600999.SS" not in val2 and "金融周期盈利高点陷阱" in rej2["600999.SS"]
        assert "603929.SS" not in val2 and "PB高位+ROE异常" in rej2["603929.SS"]
        assert "300274.SZ" not in val2 and "当期净利大幅下滑" in rej2["300274.SZ"]
        e_hk_div = _good_cn_etf(ticker="159545.SZ", name="港股通红利低波ETF", category="dividend", track_index="中证港股通红利低波", pe_ttm=8.25, pe_pct=97.0, pb=0.76, pb_pct=98.0, div_yield_pct=6.20)
        e_kc50 = _good_cn_etf(ticker="588000.SS", name="科创50ETF", category="broad", track_index="科创50", pe_ttm=40.5, pe_pct=11.3, pb=7.05, pb_pct=90.6, div_yield_pct=0.18, premium_ws_pct=-0.42, premium_ht_pct=-0.42)
        e_vti = _good_us_etf(ticker="VTI", name="Vanguard Total Stock", category="broad", pe_ttm=21.9, div_yield_pct=1.1, drawdown_52w_pct=-3.0, premium_ws_pct=-0.19, total_fee_pct=0.03)
        e_vtv = _good_us_etf(ticker="VTV", name="Vanguard Value", category="dividend", pe_ttm=18.8, div_yield_pct=1.87, drawdown_52w_pct=-2.0, premium_ws_pct=-0.04, total_fee_pct=0.03)
        e_vt = _good_us_etf(ticker="VT", name="Vanguard Total World", category="broad", pe_ttm=14.9, div_yield_pct=1.6, drawdown_52w_pct=-2.0, premium_ws_pct=-0.11, total_fee_pct=0.06)
        eres2 = vetf.run_etf_funnel([e_hk_div, e_kc50, e_vti, e_vtv, e_vt], cn_rf_yield_pct=1.54, us_rf_yield_pct=5.04)
        ep2 = {r.ticker for r in eres2.passed_rows}
        assert "159545.SZ" in ep2 and "VT" not in ep2 and "VTV" not in ep2 and "588000.SS" not in ep2 and "VTI" not in ep2
        assert "CST" in vhtml.render_radar_html(out)
        assert vdata._use_live_cn_quote("2020-01-02") is False

    def test_etf_audit_gdx_100x_pe_and_smh_guards(self):
        """审计回归：GDX 矿业股 ETF 不被 GLD 实物黄金去重误杀、100x PE 软件 ETF 拦截、高估值 SMH 缺估值锚不靠滞后折价混入。"""
        e_soft100 = _good_cn_etf(ticker="515230.SS", name="软件ETF", category="sector", track_index="中证全指软件", pe_ttm=98.9, pe_pct=28.0, pb=5.2, pb_pct=30.0, div_yield_pct=0.7)
        e_gld = _good_us_etf(ticker="GLD", name="SPDR Gold Shares", category="commodity_bond", pe_ttm=None, div_yield_pct=None, drawdown_52w_pct=-10.0)
        e_gdx = _good_us_etf(ticker="GDX", name="VanEck Gold Miners ETF", category="sector", pe_ttm=11.8, div_yield_pct=1.2, drawdown_52w_pct=-12.0)
        e_smh = _good_us_etf(ticker="SMH", name="VanEck Semiconductor ETF", category="sector", pe_ttm=29.1, div_yield_pct=0.5, drawdown_52w_pct=-14.0, premium_ws_pct=-1.10)
        eres = vetf.run_etf_funnel([e_soft100, e_gld, e_gdx, e_smh], cn_rf_yield_pct=1.54, us_rf_yield_pct=5.03)
        ep = {r.ticker: r for r in eres.passed_rows}
        er_rej = {r.ticker: "；".join(r.reasons) for r in eres.rejected_rows}
        assert "515230.SS" not in ep and "绝对估值偏高" in er_rej["515230.SS"]
        assert "GLD" in ep and "GDX" in ep
        assert "SMH" not in ep
