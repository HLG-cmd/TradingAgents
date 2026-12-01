"""指数估值聚合 `index_valuation.aggregate_valuation` —— 离线纯逻辑测试。

为什么测它：聚合 PE/PB/PS 用的是**按市值加权的调和口径**（Σ市值 ÷ Σ(市值/倍数)），
不是各家倍数的算术平均。两者在成分股倍数离散时差别巨大（示例中 16.0 vs 25.0），
一旦实现漂移，指数估值会系统性偏移而**外观完全正常**。此前该模块 166 条语句仅 11% 覆盖。

全部离线：只喂合成 dict，不触碰 yfinance / 网络。
"""
from __future__ import annotations

import pytest

from wb_analysis import index_valuation as iv


def _info(mc=None, pe=None, fpe=None, pb=None, ps=None, sector="Tech",
          error=None, div=None, roe=None, margin=None) -> dict:
    return {
        "_name": "X", "_error": error, "marketCap": mc, "trailingPE": pe, "forwardPE": fpe,
        "priceToBook": pb, "priceToSalesTrailing12Months": ps, "sector": sector,
        "dividendYield": div, "returnOnEquity": roe, "profitMargins": margin,
    }


# 两家市值相同、PE 分别为 10 / 40 ⇒ 净利 10 + 2.5 = 12.5，加权 PE = 200/12.5 = 16.0
TWO = {"A": _info(mc=100e9, pe=10, fpe=8, pb=5.0, ps=2.0),
       "B": _info(mc=100e9, pe=40, fpe=20, pb=10.0, ps=4.0)}


@pytest.mark.unit
def test_agg_pe_is_market_cap_weighted_not_arithmetic_mean():
    out = iv.aggregate_valuation(TWO, ["A", "B"])
    assert out["agg_pe"] == 16.0
    assert out["agg_pe"] != pytest.approx(25.0), "算术平均是 25.0，加权调和口径才是 16.0"


@pytest.mark.unit
def test_agg_forward_pe_uses_same_weighting():
    out = iv.aggregate_valuation(TWO, ["A", "B"])
    # 200 / (100/8 + 100/20) = 200 / 17.5 = 11.43
    assert out["agg_forward_pe"] == pytest.approx(11.43, abs=0.01)


@pytest.mark.unit
def test_pb_and_ps_are_harmonic_too():
    out = iv.aggregate_valuation(TWO, ["A", "B"])
    assert out["agg_pb"] == pytest.approx(6.67, abs=0.01)   # 200 / (20+10)
    assert out["agg_ps"] == pytest.approx(2.67, abs=0.01)   # 200 / (50+25)


@pytest.mark.unit
def test_earnings_yield_is_inverse_of_agg_pe():
    out = iv.aggregate_valuation(TWO, ["A", "B"])
    assert out["earnings_yield_pct"] == pytest.approx(100 / out["agg_pe"], abs=0.01)


@pytest.mark.unit
def test_roe_and_net_margin_derived_from_weighted_income():
    out = iv.aggregate_valuation(TWO, ["A", "B"])
    # 净利 12.5 / 账面 30 = 41.67%；净利 12.5 / 营收 75 = 16.67%
    assert out["agg_roe_pct"] == pytest.approx(41.67, abs=0.01)
    assert out["agg_net_margin_pct"] == pytest.approx(16.67, abs=0.01)


@pytest.mark.unit
def test_negative_pe_excluded_and_named():
    infos = dict(TWO)
    infos["C"] = _info(mc=50e9, pe=-5.0, pb=2.0, ps=1.0)
    out = iv.aggregate_valuation(infos, ["A", "B", "C"])
    assert "C" in out["excluded_pe_tickers"]
    assert out["n_pe_used"] == 2, "亏损公司不得进入盈利型聚合"
    assert out["n_total"] == 3, "但仍计入总市值与集中度"


@pytest.mark.unit
def test_missing_marketcap_or_error_is_counted_not_silently_dropped():
    infos = dict(TWO)
    infos["D"] = _info(mc=None, pe=20)
    infos["E"] = _info(mc=30e9, error="KeyError: x")
    out = iv.aggregate_valuation(infos, ["A", "B", "D", "E"])
    assert out["n_missing"] == 2
    assert set(out["missing"]) == {"D", "E"}
    assert out["n_total"] == 2


@pytest.mark.unit
def test_empty_universe_returns_error_instead_of_zero_division():
    out = iv.aggregate_valuation({}, [])
    assert out == {"error": "无有效成分股基本面数据"}


@pytest.mark.unit
def test_pb_out_of_range_excluded_and_reported():
    infos = {"F": _info(mc=10e9, pe=20, pb=0.1, ps=1.0),
             "G": _info(mc=10e9, pe=20, pb=4.0, ps=1.0)}
    out = iv.aggregate_valuation(infos, ["F", "G"])
    assert any(s.startswith("F(") for s in out["excluded_pb_range"])
    assert out["agg_pb"] == pytest.approx(4.0, abs=0.01), "只剩 G 参与 PB 聚合"


@pytest.mark.unit
def test_sector_weights_sum_to_100_and_are_sorted_desc():
    infos = {"A": _info(mc=70e9, pe=10, pb=5, ps=2, sector="Tech"),
             "B": _info(mc=30e9, pe=10, pb=5, ps=2, sector="Health")}
    out = iv.aggregate_valuation(infos, ["A", "B"])
    weights = out["sector_weights"]
    assert weights[0] == ("Tech", 70.0)
    assert sum(w for _, w in weights) == pytest.approx(100.0, abs=0.01)


@pytest.mark.unit
def test_concentration_metrics_for_single_name():
    infos = {"A": _info(mc=100e9, pe=10, pb=5, ps=2)}
    out = iv.aggregate_valuation(infos, ["A"])
    assert out["hhi"] == pytest.approx(10000.0, abs=0.1), "单一成分股 HHI 必为 10000"
    assert out["top10_weight_pct"] == pytest.approx(100.0, abs=0.01)


@pytest.mark.unit
def test_top10_sorted_by_market_cap():
    infos = {"A": _info(mc=10e9, pe=10, pb=5, ps=2),
             "B": _info(mc=90e9, pe=10, pb=5, ps=2)}
    out = iv.aggregate_valuation(infos, ["A", "B"])
    assert [r["ticker"] for r in out["top10_by_weight"]] == ["B", "A"]
    assert out["top10_by_weight"][0]["weight_pct"] == pytest.approx(90.0, abs=0.01)


@pytest.mark.unit
def test_clean_universe_drops_duplicate_classes_and_keeps_order():
    tickers = ["GOOGL", "GOOG", "AAPL", "GOOGL", "MSFT"]
    dedup = {"GOOG": "GOOGL"}          # GOOG 作为 GOOGL 的重复股份类别被剔除
    assert iv._clean_universe(tickers, dedup) == ["GOOGL", "AAPL", "MSFT"]


@pytest.mark.unit
def test_aggregate_ignores_universe_entries_absent_from_infos():
    """universe 里列了但 infos 没有的代码，按缺失计入，不得抛 KeyError。"""
    out = iv.aggregate_valuation(TWO, ["A", "B", "ZZZ"])
    assert out["n_missing"] == 1 and out["missing"] == ["ZZZ"]
