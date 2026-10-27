"""`build_decision_card` 的赔率口径测试。

## 为什么需要（2026-10-27 实测 NFLX）

卡片首屏显示「入场 64.37 / 止损 60.63 / 目标 67.93 / 盈亏比 **0.95:1**」，
但这三个数来自**两份不同稿件**：入场与止损取自 `trader.md`，目标取自
`portfolio_manager.md`。而 PM 的裁定**明确删除了 64.37 这一档**，并按自己的口径
算出 1.23（以现价 63.90 为起点）。于是那个 0.95:1 **不属于任何一份方案** ——
比交易员的 2.75 低、比 PM 的 1.23 更低，是「已删除的入场价 ÷ 另一个目标」的产物。

卡片是读者第一眼看到的东西，宁可写「不可相除」也不能给假赔率。本文件锁住：
  ① 三者同源 ⇒ 正常算赔率；
  ② 跨稿混用 ⇒ 赔率不给数字 + 标签标注来源；
  ③ 目标低于入场（减持方案）⇒ 走既有的「下行目标」分支，不伪造多头赔率。
"""
from __future__ import annotations

import pytest

from wb_analysis.assemble import build_decision_card


def _data(*, trader: str, pm: str, ratings: dict | None = None) -> dict:
    return {
        "as_of": "2026-10-26",
        "ratings": ratings or {"research_manager": "Hold", "trader_action": "Hold",
                               "portfolio_manager": "Hold"},
        "trading": {"trader": trader},
        "risk": {"portfolio_manager": pm},
    }


PM_FULL = """**Rating**: Buy
**Executive Summary**: 测试
**Investment Thesis**: 测试
**Price Target**: 80.00
**Time Horizon**: 3 个月
**Position Sizing**: 3%
**Entry Price**: 64.00
**Stop Loss**: 60.00
"""


@pytest.mark.unit
class TestRiskRewardCaliber:
    def test_same_source_computes_ratio(self):
        """入场/止损/目标都来自 PM ⇒ 正常相除。"""
        card = build_decision_card(_data(trader="**Action**: Hold\n", pm=PM_FULL))
        # (80 − 64) / (64 − 60) = 4.00
        assert "4.00:1" in card
        assert "口径混合" not in card

    def test_mixed_source_suppresses_ratio(self):
        """入场/止损来自交易员、目标来自 PM ⇒ 不给数字，并标注来源。"""
        trader = "**Action**: Hold\n**Entry Price**: 64.37\n**Stop Loss**: 60.63\n"
        pm = ("**Rating**: Hold\n**Executive Summary**: 测试\n**Investment Thesis**: 测试\n"
              "**Price Target**: 67.93\n**Time Horizon**: 3-6 个月\n**Position Sizing**: 50%\n")
        card = build_decision_card(_data(trader=trader, pm=pm))
        assert "0.95:1" not in card            # 这个数不属于任何方案
        assert "口径混合" in card
        assert "64.37（交易员口径）" in card
        assert "60.63（交易员口径）" in card
        assert "67.93" in card

    def test_short_plan_computes_ratio(self):
        """空头方案（止损高于入场、目标低于入场）⇒ 按空头方向算赔率。

        (64 − 55) / (68 − 64) = 2.25。旧逻辑两个分支都不满足（`e > s` 为假），
        赔率直接落到「—」，读者会误以为数据缺失。
        """
        pm = ("**Rating**: Underweight\n**Executive Summary**: 测试\n**Investment Thesis**: 测试\n"
              "**Price Target**: 55.00\n**Time Horizon**: 3 个月\n**Position Sizing**: 1%\n"
              "**Entry Price**: 64.00\n**Stop Loss**: 68.00\n")
        card = build_decision_card(_data(trader="**Action**: Sell\n", pm=pm))
        assert "2.25:1" in card
        assert "空头方向" in card

    def test_downside_target_not_faked(self):
        """减持方案：入场在目标之上但止损在下方 ⇒ 显式标注下行，不伪造多头赔率。"""
        pm = ("**Rating**: Underweight\n**Executive Summary**: 测试\n**Investment Thesis**: 测试\n"
              "**Price Target**: 55.00\n**Time Horizon**: 3 个月\n**Position Sizing**: 1%\n"
              "**Entry Price**: 64.00\n**Stop Loss**: 61.00\n")
        card = build_decision_card(_data(trader="**Action**: Sell\n", pm=pm))
        assert "下行目标" in card
        assert "不适用" in card

    def test_missing_fields_render_dash(self):
        """取不到就写「—」，绝不推算。"""
        card = build_decision_card(_data(trader="**Action**: Hold\n",
                                         pm="**Rating**: Hold\n**Price Target**: —\n"))
        assert "| 入场价 | — |" in card
        assert "| 盈亏比 | — |" in card
