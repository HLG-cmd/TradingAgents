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
    "source,freshness,expected",
    [
        # yfinance 源 + freshness 为空 ⇒ 真缺口：判不出来
        ("yfinance", {}, "unknown"),
        ("yfinance", None, "unknown"),
        # CBOE 源（收盘后走这条）+ freshness 为空 ⇒ 按设计不适用，**不是缺口**
        ("cboe", {}, "not_applicable"),
        ("cboe", None, "not_applicable"),
        # 两个源都认的正常态
        ("yfinance", {"stale": True}, "stale"),
        ("cboe", {"stale": True}, "stale"),
        ("yfinance", {"n_fresh": 12}, "ok"),
        ("cboe", {"n_fresh": 12}, "ok"),
    ],
)
def test_freshness_channel_is_always_registered(source, freshness, expected):
    opts = dict(_BASE, source=source)
    if freshness is not None:
        opts["freshness"] = freshness

    health, _ = _render_index_options_section("QQQ", opts)

    assert _KEY in health, f"缺键会把「判不出来」伪装成「通过」：{health}"
    assert health[_KEY] == expected


def test_channel_count_is_stable_across_freshness_states():
    """无论 freshness 是什么状态，通道数都必须一致（只剩值的差别）。"""
    counts = {
        len(_render_index_options_section("QQQ", dict(_BASE, source=s, freshness=f))[0])
        for s, f in (("yfinance", {}), ("cboe", {}), ("yfinance", {"stale": True}),
                     ("cboe", {"n_fresh": 3}))
    }
    assert len(counts) == 1, f"通道集合随 freshness 变化 ⇒ 门禁统计会失真：{counts}"


# ── 跨轮引用检查不得误伤会计表述 ────────────────────────────────────────
#
# ★ 2026-12-05（NVDA 轮）：bull.md 写「管理层与审计师此前报告「不应再被依赖」」，
#   这是 8-K 的标准会计表述（公司先前财报不可再依赖），与「引用本项目历史报告」
#   无关，却因裸关键词「此前报告」被判跨轮引用。

@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "管理层与审计师此前报告「不应再被依赖」",
    "公司此前报告不应再被依赖",
    "历史报告期内的重述",
])
def test_accounting_idiom_is_not_cross_round(text):
    from wb_analysis._lint_drafts import _check_cross_round

    assert _check_cross_round(text) == [], "会计固定搭配被误判为跨轮引用"


@pytest.mark.unit
@pytest.mark.parametrize("text", [
    "上轮我们给的是买入",
    "上一轮报告的结论",
    "此前报告里我们判断过",
])
def test_real_cross_round_still_caught(text):
    from wb_analysis._lint_drafts import _check_cross_round

    assert _check_cross_round(text), "真跨轮引用被漏放"
