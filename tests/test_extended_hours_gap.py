# lifecycle: reusable
# created: 2026-11-12
# usage: pytest tests/test_extended_hours_gap.py -q
"""`detect_extended_hours_gap()` 的回归测试（此前**零覆盖**）。

## 为什么必须锁

它是**决定性缺口**的唯一检测器：常规收盘价被扩展时段价格甩开 ≥5% 时，
全部技术指标（MA/MACD/RSI/BOLL/ATR）仍锚在那个收盘价上 ⇒ 以收盘价推导的
触发价 / 止损 / 目标一律不可执行。检测器漏一条，报告就会安静地给出一份
不可执行的价位表。

## 2026-11-12 实测漏检（NVDA）

盘前采集：数据基准日 = 2026-11-12、日线末根 = 2026-11-11（当日 bar 尚未生成）。
当日盘前 **153.50（-11.64%）** 是全场最新、最决定性的一条，却被旧判据
`d != last_bar → continue` 整条跳过；台账里只剩前一日的盘后 158.78。
更糟的是 `<slug>` 句式恒写「{d} 常规收盘」，盘前会把 11-11 的收盘说成 11-12 的。
"""
from __future__ import annotations

import pytest

from wb_analysis._gap_ledger import detect_extended_hours_gap

HEAD = (
    "```\n关键统计:\n  - latest_close: 173.73\n  - last_bar_date: 2026-11-11\n```\n\n"
)

def _row(d: str, sess: str, o: str, h: str, lo: str, last: str, ref: str, chg: str) -> str:
    return f"| {d} | {sess} | {o} | {h} | {lo} | **{last}** | 240 | 0 | {ref} | **{chg}** |\n"


def _evidence(*rows: str, head: str = HEAD) -> str:
    table = (
        "\n| 交易日 | 时段 | 开 | 高 | 低 | 末 | 分钟数 | 成交量 | 参照收盘 | 相对变动 |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
    )
    return head + "## 14. 盘前 / 盘后（扩展时段）\n" + table + "".join(rows) + "\n---\n"


@pytest.mark.unit
class TestDetectExtendedHoursGap:
    def test_premarket_newer_than_last_bar_is_registered(self):
        """盘前读数**晚于**日线末根 —— 旧判据漏检的那一条。"""
        text = _evidence(
            _row("2026-11-12", "盘前", "162.85", "173.30", "153.50", "153.50", "173.73", "-11.64%"),
            _row("2026-11-11", "盘后", "173.87", "175.02", "156.20", "158.78", "173.73", "-8.61%"),
        )
        gaps = detect_extended_hours_gap(text, "NVDA", "2026-11-12")
        channels = [g["channel"] for g in gaps]
        assert "extended_hours_gap:2026-11-12" in channels, "当日盘前的跳空被漏检了"
        assert "extended_hours_gap:2026-11-11" in channels

    def test_premarket_wording_attributes_close_to_previous_session(self):
        """盘前那条不得说成「当日常规收盘」—— 当日根本没有收盘。"""
        text = _evidence(
            _row("2026-11-12", "盘前", "162.85", "173.30", "153.50", "153.50", "173.73", "-11.64%"),
        )
        (gap,) = detect_extended_hours_gap(text, "NVDA", "2026-11-12")
        assert "前一交易日（2026-11-11）常规收盘" in gap["blocks"]
        assert "2026-11-12 常规收盘" not in gap["blocks"]
        assert gap["decisive"] is True and gap["cls"] == "S"

    def test_afterhours_same_day_wording(self):
        text = _evidence(
            _row("2026-11-11", "盘后", "173.87", "175.02", "156.20", "158.78", "173.73", "-8.61%"),
        )
        (gap,) = detect_extended_hours_gap(text, "NVDA", "2026-11-11")
        assert "2026-11-11 常规收盘" in gap["blocks"]

    def test_rows_older_than_last_bar_are_ignored(self):
        """更早的盘后已被次日的日线吸收，不得重复登记。"""
        text = _evidence(
            _row("2026-11-10", "盘后", "168.78", "170.54", "167.05", "150.00", "168.89", "-11.19%"),
            _row("2026-11-11", "盘后", "173.87", "175.02", "156.20", "158.78", "173.73", "-8.61%"),
        )
        gaps = detect_extended_hours_gap(text, "NVDA", "2026-11-11")
        assert [g["channel"] for g in gaps] == ["extended_hours_gap:2026-11-11"]

    def test_move_below_threshold_is_not_a_gap(self):
        text = _evidence(
            _row("2026-11-11", "盘后", "173.87", "175.02", "170.00", "171.00", "173.73", "-1.57%"),
        )
        assert detect_extended_hours_gap(text, "NVDA", "2026-11-11") == []

    def test_same_day_premarket_is_not_a_post_close_gap(self):
        """**时序倒置的假阳性**（2026-11-13 实测）。

        11-12 自己的盘前 151.00 参照的是 11-11 收盘 173.73（-13.08%），
        它发生在 11-12 收盘**之前**。若拿它和 11-12 收盘 166.19 相比，
        会得出「收盘 166.19 之后盘前跌到 151.00（-9.14%）」——一个不存在的缺口。
        """
        head = (
            "```\n关键统计:\n  - latest_close: 166.19\n  - last_bar_date: 2026-11-12\n```\n\n"
        )
        text = _evidence(
            _row("2026-11-12", "盘前", "162.85", "173.30", "150.13", "151.00", "173.73", "-13.08%"),
            head=head,
        )
        assert detect_extended_hours_gap(text, "NVDA", "2026-11-13") == []

    def test_next_day_premarket_gap_is_registered(self):
        """末根次日盘前大跌 ⇒ 必须登记（且引用的是末根收盘）。"""
        head = (
            "```\n关键统计:\n  - latest_close: 166.19\n  - last_bar_date: 2026-11-12\n```\n\n"
        )
        text = _evidence(
            _row("2026-11-12", "盘前", "162.85", "173.30", "150.13", "151.00", "173.73", "-13.08%"),
            _row("2026-11-13", "盘前", "166.83", "171.40", "145.00", "146.00", "166.19", "-12.15%"),
            head=head,
        )
        gaps = detect_extended_hours_gap(text, "NVDA", "2026-11-13")
        assert [g["channel"] for g in gaps] == ["extended_hours_gap:2026-11-13"]
        assert "前一交易日（2026-11-12）常规收盘 **166.19**" in gaps[0]["blocks"]

    def test_overnight_gap_is_registered_and_same_day_skipped(self):
        """次日夜盘（20:00–04:00 ET / BOATS 口径）跳空 ≥5% ⇒ 登记决定性缺口。"""
        head = (
            "```\n关键统计:\n  - latest_close: 131.79\n  - last_bar_date: 2026-11-13\n```\n\n"
        )
        text = _evidence(
            _row("2026-11-16", "夜盘", "124.50", "124.50", "124.50", "124.50", "131.79", "-5.53%"),
            _row("2026-11-13", "夜盘", "124.50", "124.50", "124.50", "124.50", "137.71", "-9.59%"),
            head=head,
        )
        gaps = detect_extended_hours_gap(text, "SKHY", "2026-11-16")
        assert [g["channel"] for g in gaps] == ["extended_hours_gap:2026-11-16"]
        assert "2026-11-16 夜盘价格已到 **124.50**" in gaps[0]["blocks"]

    def test_missing_section_returns_empty(self):
        assert detect_extended_hours_gap(HEAD + "## 1. 行情\n", "NVDA", "2026-11-11") == []
