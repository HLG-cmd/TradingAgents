"""`_verify_growth_edgar.select_candidates` —— 纯 DataFrame 过滤的契约测试。

为什么测它：成长雷达的候选池直接决定后面逐只核 EDGAR 的工作量。
这里的每条护栏都是一次真实误报/漏报换来的（PB>10、margin/roe<0.5、营收增速>100%），
一旦过滤条件写松或写反，会**静默放进明显异常的标的**，而候选池本身看着仍然正常。

不需要 mock 网络：只构造合成雷达表。
"""
from __future__ import annotations

import pandas as pd
import pytest

from wb_analysis import _verify_growth_edgar as vg


def _radar(rows: list[dict]) -> pd.DataFrame:
    """按行构造雷达表，缺省列补成「三项分数都过线、无护栏命中」。"""
    base = {
        "Ticker": "X", "pe_missing": False,
        "growth_score": 80.0, "val_score": 80.0, "quality_score": 80.0,
        "pe": 20.0, "roe": 0.10, "margin": 0.10, "rev_growth": 0.10,
    }
    return pd.DataFrame([{**base, **r} for r in rows])


def _pick(radar, exclude_guards=False, limit=None, g=60.0, v=60.0, q=50.0):
    return vg.select_candidates(radar, g, v, q, exclude_guards, limit)


# ── 三项阈值 ────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_three_thresholds_are_conjunctive():
    radar = _radar([
        {"Ticker": "PASS"},
        {"Ticker": "LOW_G", "growth_score": 59.9},
        {"Ticker": "LOW_V", "val_score": 59.9},
        {"Ticker": "LOW_Q", "quality_score": 49.9},
    ])
    assert _pick(radar) == ["PASS"], "三项必须同时达标，任一不足即淘汰"


@pytest.mark.unit
def test_threshold_is_inclusive_at_boundary():
    radar = _radar([{"Ticker": "EDGE", "growth_score": 60.0, "val_score": 60.0,
                     "quality_score": 50.0}])
    assert _pick(radar) == ["EDGE"], "等于阈值应当入选（>=，非 >）"


# ── pe_missing：无论分数多高先出局 ──────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("flag", [True, "True", "true", 1, "1", "1.0"])
def test_pe_missing_rows_never_enter_pool(flag):
    radar = _radar([
        {"Ticker": "GOOD"},
        {"Ticker": "NOPE", "pe_missing": flag, "growth_score": 100.0,
         "val_score": 100.0, "quality_score": 100.0},
    ])
    assert _pick(radar) == ["GOOD"], f"pe_missing={flag!r} 必须被剔除"


@pytest.mark.unit
@pytest.mark.parametrize("flag", [False, "False", 0, "0"])
def test_pe_missing_falsey_values_are_kept(flag):
    radar = _radar([{"Ticker": "OK", "pe_missing": flag}])
    assert _pick(radar) == ["OK"]


# ── 三条质检护栏 ────────────────────────────────────────────────────────

@pytest.mark.unit
def test_guard_rejects_implied_pb_above_ten():
    """隐含 PB = PE × ROE > 10 视为估值异常。"""
    radar = _radar([
        # margin/roe = 0.75，确保只命中 PB 这条护栏，不被 ratio 护栏先淘汰
        {"Ticker": "OK_PB", "pe": 20.0, "roe": 0.40, "margin": 0.30},     # PB 8.0 ≤ 10
        {"Ticker": "HIGH_PB", "pe": 20.0, "roe": 0.60, "margin": 0.50},   # PB 12.0 > 10
    ])
    assert _pick(radar, exclude_guards=True) == ["OK_PB"]


@pytest.mark.unit
def test_guard_rejects_margin_to_roe_ratio_below_half():
    """净利率 / ROE < 0.5：净利占净资产的比重异常高，多为一次性收益。"""
    radar = _radar([
        {"Ticker": "OK_RATIO", "pe": 20.0, "roe": 0.20, "margin": 0.15},   # 0.75
        {"Ticker": "LOW_RATIO", "pe": 20.0, "roe": 0.20, "margin": 0.05},  # 0.25
    ])
    assert _pick(radar, exclude_guards=True) == ["OK_RATIO"]


@pytest.mark.unit
def test_guard_rejects_revenue_growth_above_100pct():
    radar = _radar([
        {"Ticker": "NORMAL", "rev_growth": 0.50},
        {"Ticker": "SPIKE", "rev_growth": 1.50},
    ])
    assert _pick(radar, exclude_guards=True) == ["NORMAL"]


@pytest.mark.unit
def test_guards_off_keeps_flagged_names():
    """`--no-guards` 时必须原样保留，否则无法复核护栏命中了什么。"""
    radar = _radar([
        {"Ticker": "HIGH_PB", "pe": 20.0, "roe": 0.60, "margin": 0.50},
        {"Ticker": "SPIKE", "rev_growth": 1.50},
    ])
    assert _pick(radar, exclude_guards=False) == ["HIGH_PB", "SPIKE"]


@pytest.mark.unit
def test_missing_metric_fields_do_not_crash_or_over_filter():
    """字段缺失（NaN）时护栏应跳过判断，而不是把整行判死。"""
    radar = _radar([{"Ticker": "SPARSE", "pe": None, "roe": None,
                     "margin": None, "rev_growth": None}])
    assert _pick(radar, exclude_guards=True) == ["SPARSE"]


# ── 去重与截断 ──────────────────────────────────────────────────────────

@pytest.mark.unit
def test_duplicate_tickers_deduped_preserving_order():
    radar = _radar([
        {"Ticker": "BBB", "growth_score": 95.0},
        {"Ticker": "AAA", "growth_score": 70.0},
        {"Ticker": "BBB", "growth_score": 90.0},
    ])
    assert _pick(radar) == ["BBB", "AAA"], "保序去重，且不得重排原始顺序"


@pytest.mark.unit
def test_limit_truncates_after_dedup():
    radar = _radar([{"Ticker": f"T{i}"} for i in range(5)])
    assert _pick(radar, limit=2) == ["T0", "T1"]


@pytest.mark.unit
def test_empty_pool_when_nothing_qualifies():
    radar = _radar([{"Ticker": "LOW", "growth_score": 10.0}])
    assert _pick(radar) == []
