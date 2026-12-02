# lifecycle: reusable
# created: 2026-10-24
# usage: from wb_analysis._length import MIN_CHARS_ANALYST, MIN_CHARS_DECISION, MAX_CHARS   （库；不单独运行）
"""角色稿篇幅门禁的**唯一定义源**。

## 为什么单独成模块（2026-10-24）

此前 `_lint_drafts.py`（判据）与 `_role_prompt.py`（给角色的提示词文案）各写一份
「4,000 / 6,000」，改一处必漏另一处 —— 与 `ok_of` 双判据、quant 统计函数重复是同一类漂移。
抽成零依赖模块后，两边都从这里取。

## 为什么再次降档并拆出「硬底线 vs 建议区间」（2026-12-02）

历史演进：
- 2026-10-19：旧下限 6,000 过高，返工 3–4 轮 ⇒ 降到 4,000；
- 2026-10-24：决策类自然产出 3,226 字，为过 4,000 硬补 925 字 ⇒ 决策类单降到 3,000，上限收紧到 5,000；
- 2026-12-02：ANT 与 NVDA 实测显示，高密度中文稿自然落在分析师/辩论 3,400–3,980 字、
  决策/三风控 2,300–2,980 字；4,000/3,000 仍是强 binding 下限，导致「差 13 个字被打回重补」
  与 2–3 轮凑字返工（「规则税」与「Token 税」双高），与铁律 53「篇幅看信息密度」自相矛盾。

⇒ 彻底拆分为两层，杜绝凑字数返工、同时守住防空稿/防截断底线：

| 档 | 角色 | 防空稿硬底线 (`HARD_MIN`) | 建议高密度区间 (`bounds_for`) | 偏长提示上限 (`MAX_CHARS`) |
|---|---|---:|---:|---:|
| 分析师 / 辩论 | market、fundamentals、news、sentiment、bull、bear | **1,800** | 2,400–3,800 | 5,000 |
| 决策类 | manager、trader、三风控、portfolio_manager | **1,400** | 1,800–3,000 | 5,000 |

- `len < HARD_MIN`：真·空稿或严重截断 ⇒ `_check_role_files` 阻断，`_lint_drafts` 告警；
- `HARD_MIN <= len < MIN_CHARS`：宽容缓冲带 ⇒ 不阻断、不打回重补；
- `MIN_CHARS <= len <= MAX_CHARS`：完全 OK，零噪声；
- `len > MAX_CHARS`：仅软提示「自查重复」，不阻断交付。
"""
from __future__ import annotations

__all__ = [
    "DECISION_ROLE_FILES",
    "HARD_MIN_ANALYST",
    "HARD_MIN_DECISION",
    "MAX_CHARS",
    "MIN_CHARS_ANALYST",
    "MIN_CHARS_DECISION",
    "bounds_for",
    "hard_min_for",
    "is_decision_role",
]

#: 分析师 / 辩论席的防空稿硬底线（低于此值才算缺陷并阻断）。
HARD_MIN_ANALYST = 1800

#: 决策类的防空稿硬底线（低于此值才算缺陷并阻断）。
HARD_MIN_DECISION = 1400

#: 分析师 / 辩论席的建议高密度下限（引导目标，低于它但在硬底线之上不阻断）。
MIN_CHARS_ANALYST = 2400

#: 决策类的建议高密度下限（引导目标，低于它但在硬底线之上不阻断）。
MIN_CHARS_DECISION = 1800

#: 建议区间宽度（仅用于提示词文案引导：分析师 2,400–3,800 / 决策类 1,800–3,000）。
_SUGGEST_SPAN_ANALYST = 1400
_SUGGEST_SPAN_DECISION = 1200

#: 统一偏长提示上限，超过判「偏长」提醒自查复述（不阻断）。
MAX_CHARS = 5000

#: 决策类角色文件名（`manager` / `trader` / 三风控 / 组合经理）。
DECISION_ROLE_FILES = frozenset({
    "manager.md",
    "trader.md",
    "aggressive.md",
    "conservative.md",
    "neutral.md",
    "portfolio_manager.md",
    "decision.md",
})


def is_decision_role(filename: str) -> bool:
    """判断角色文件名是否属于决策类（唯一判断入口，避免消费方硬编码数值反推）。"""
    return filename in DECISION_ROLE_FILES


def hard_min_for(filename: str) -> int:
    """返回防空稿/防截断硬底线（只有低于该值才阻断交付）。"""
    return HARD_MIN_DECISION if is_decision_role(filename) else HARD_MIN_ANALYST


def bounds_for(filename: str) -> tuple[int, int]:
    """按角色文件名返回 `(建议下限, 建议上限)`，仅作信息密度区间引导。

    分析师/辩论 `(2400, 3800)`；决策类 `(1800, 3000)`。
    真正的阻断底线见 `hard_min_for()`，偏长提示上限见 `MAX_CHARS`。
    """
    if is_decision_role(filename):
        return MIN_CHARS_DECISION, MIN_CHARS_DECISION + _SUGGEST_SPAN_DECISION
    return MIN_CHARS_ANALYST, MIN_CHARS_ANALYST + _SUGGEST_SPAN_ANALYST
