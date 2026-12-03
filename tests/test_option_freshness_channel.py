# lifecycle: test
"""`channel_health` 不得静默丢键 —— 缺键不是通过。

## 触发本测试的真实事故（2026-12-03）

收盘后在 NDX 上重跑采集，通道数从 41 变成 **40**，但每个通道的值都是 `ok`，
于是门禁报「40/40 全绿」、缺口台账报「未解决 0 条」。

实际丢掉的是 `etf:option_quote_freshness` —— 一个 **S 类决定性**通道
（它挡的是「无法确认期权报价是否为当日快照 ⇒ 任何 IV 读数都不可用」）。

根因是这套三分支写成了两分支：

    if fresh.get("stale"):      "stale"
    elif fresh.get("n_fresh"):  "ok"
    # 收盘后 freshness == {} ⇒ 两支都不命中 ⇒ 键根本不写

**缺键 ≠ 通过。** 通道集合本身必须稳定，判不出来就显式写 `unknown`，
让门禁和台账都看得见。
"""

from __future__ import annotations

import pytest

from wb_analysis.collect_index import _render_index_options_section

pytestmark = pytest.mark.unit

#: 该函数必填的最小上下文（与线上调用一致的那几个键）
_BASE = {
    "iv_grade": "FULL",
    "by_expiry": [],
    "spot": 27367.55,
    "rate_used": 0.0507,
    "div_yield_used": 0.006,
}

_KEY = "etf:option_quote_freshness"


@pytest.mark.parametrize(
    "freshness,expected",
    [
        ({}, "unknown"),          # ← 事故场景：收盘后 fresh 为空字典
        (None, "unknown"),
        ({"stale": True}, "stale"),
        ({"n_fresh": 12}, "ok"),
    ],
)
def test_freshness_channel_is_always_registered(freshness, expected):
    opts = dict(_BASE)
    if freshness is not None:
        opts["freshness"] = freshness

    health, _ = _render_index_options_section("QQQ", opts)

    assert _KEY in health, f"缺键会把「判不出来」伪装成「通过」：{health}"
    assert health[_KEY] == expected


def test_channel_count_is_stable_across_freshness_states():
    """无论 freshness 是什么状态，通道数都必须一致（只剩值的差别）。"""
    counts = {
        len(_render_index_options_section("QQQ", dict(_BASE, freshness=f))[0])
        for f in ({}, {"stale": True}, {"n_fresh": 3})
    }
    assert len(counts) == 1, f"通道集合随 freshness 变化 ⇒ 门禁统计会失真：{counts}"
