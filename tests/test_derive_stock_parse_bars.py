# lifecycle: test
"""`_derive_stock.parse_bars` 解析层回归测试。

## 为什么测这一层
`parse_bars` 的输出直接喂给**铁律 62 多头评级前置门控**
（`_print_bull_gate` → `evaluate_bull_gate(closes=...)`）。它一空，门控就判
`INSUFFICIENT_BARS(有效日线<20根)` —— 结论仍会阻断（不会假绿），但：

  · 否决理由**是错的**（实际 251 根日线可用）；
  · 核心读数丢失 `Close / MA5 / MA20`，报告质量静默降级。

## 踩坑记录
2026-12-09 盘中采集（美东周三 11:07）产出的 §1 表格带时间戳：

    `2026-12-09 09:30:00 129.97 134.39 129.71 133.48 12345678`

旧正则 `^(\\d{4}-\\d{2}-\\d{2})\\s+([\\d.]+)...` 只认纯日期，遇到 `09:30:00`
里的冒号就失配 ⇒ **0 根解析出来**，门控误报 `INSUFFICIENT_BARS`。
`2a93322` 修过指数派生（`_derive_a_etf`）的同款问题，**股票这条路径漏了**。

本文件锁定两条契约：带时间戳能解析、纯日期仍然兼容（向后兼容）。
"""

from __future__ import annotations

import pytest

from wb_analysis._derive_stock import parse_bars


TS_LINE = "2026-12-09 09:30:00 129.97 134.39 129.71 133.48 12345678"
PLAIN_LINE = "2026-12-09 129.97 134.39 129.71 133.48 12345678"


@pytest.mark.unit
def test_timestamped_bar_line_is_parsed():
    """盘中采集的带时间戳行必须解析成 (date, o, h, l, c, v)。"""
    rows = parse_bars(TS_LINE)

    assert rows == [("2026-12-09", 129.97, 134.39, 129.71, 133.48, 12345678.0)]


@pytest.mark.unit
def test_plain_date_line_still_parsed():
    """纯日期行（收盘后采集的格式）不能被改坏。"""
    rows = parse_bars(PLAIN_LINE)

    assert rows == [("2026-12-09", 129.97, 134.39, 129.71, 133.48, 12345678.0)]


@pytest.mark.unit
def test_both_formats_coexist_and_keep_order():
    """同一份证据包里两种格式并存时，顺序与条数都必须正确。"""
    md = f"{PLAIN_LINE}\n{TS_LINE}\n无关行 不要解析\n"

    rows = parse_bars(md)

    assert len(rows) == 2
    assert [r[0] for r in rows] == ["2026-12-09", "2026-12-09"]


@pytest.mark.unit
def test_bull_gate_gets_20_closes_not_empty():
    """守卫真实缺陷：解析为空会让门控误报 INSUFFICIENT_BARS。"""
    from wb_analysis._bull_gate import evaluate_bull_gate

    lines = []
    for i in range(20):
        px = 200.0 - i * 2.0                      # 单调下行，必然 TREND_BROKEN
        lines.append(f"2026-12-{i + 1:02d} 09:30:00 {px:.2f} {px:.2f} {px:.2f} {px:.2f} 1000000")
    closes = [r[4] for r in parse_bars("\n".join(lines))]

    verdict = evaluate_bull_gate(closes)

    assert len(closes) == 20, "带时间戳的 20 根日线没解出来"
    assert not any("INSUFFICIENT_BARS" in v for v in verdict.vetoes), (
        f"仍有假 INSUFFICIENT_BARS：{verdict.vetoes}"
    )
    assert verdict.ma20 is not None
