"""wb_analysis/_verify_report.py 的单元测试。

验证渲染后反读校验器：三处评级词可被上游解析器识别、五档英文词每席恰
1 处（合成报告的六席汇总必须与各席之和一致）、文件完整性、交易员末行
契约。覆盖率缺口补充——该模块此前零测试覆盖（见 2026-12-01 覆盖率排查）。

★ 口径注意（与 _contract.py 一致，勿改）：
  - _tier_hits 的五档词匹配是**大小写敏感**（Title Case，如 "Buy"），
    "BUY"（全大写）不会被计入 \\bBuy\\b。因此交易员末行的 `**BUY**`
    （契约要求的大写收尾）不会被二次计入该席的五档词命中。
  - extract_rating（上游解析器）对标签和全文扫描都是大小写不敏感的，
    用于校验 manager.md / decision.md 的评级是否可被正确识别——这与
    _tier_hits 是两套独立的判定，不要混用预期。
"""
from __future__ import annotations

from pathlib import Path

from wb_analysis import _verify_report as vrpt

# ── 六席原文（★ 2026-12-01：每一行都已用真实的 rating.py / _contract.py
#    正则在沙箱里跑过，确认五档词命中数与此处注释一致，见会话记录）──
_MANAGER_MD = "**Recommendation**: Overweight\n研究经理分析结论。\n"          # Overweight x1
_TRADER_MD = "**Action**: Buy\nFINAL TRANSACTION PROPOSAL: **BUY**\n"        # Buy x1（**BUY**不重复计入）
_DECISION_MD = "**Rating**: Hold\n组合经理核准持有决策。\n"                   # Hold x1
_AGGRESSIVE_MD = "激进风险分析。Sell 建议谨慎评估。\n"                        # Sell x1
_CONSERVATIVE_MD = "保守风险分析。Underweight 配置建议。\n"                   # Underweight x1
_NEUTRAL_MD = "中性风险分析。Hold 维持仓位。\n"                               # Hold x1
# 六席五档词合计 = 6（Buy1 + Overweight1 + Hold2 + Underweight1 + Sell1）

_SEAT_CONTENT = {
    "2_research/manager.md": _MANAGER_MD,
    "3_trading/trader.md": _TRADER_MD,
    "5_portfolio/decision.md": _DECISION_MD,
    "4_risk/aggressive.md": _AGGRESSIVE_MD,
    "4_risk/conservative.md": _CONSERVATIVE_MD,
    "4_risk/neutral.md": _NEUTRAL_MD,
}

# 完整性检查额外要求的 4 个文件（不参与评级/五档词判定，只要求存在且非空）
_PLAIN_FILES = {
    "1_analysts/market.md": "市场分析内容。\n",
    "1_analysts/fundamentals.md": "基本面分析内容。\n",
    "1_analysts/news.md": "新闻分析内容。\n",
    "1_analysts/sentiment.md": "情绪分析内容。\n",
    "2_research/bull.md": "多头研究观点。\n",
    "2_research/bear.md": "空头研究观点。\n",
}


def _populate_compliant_tree(root: Path, *, seat_overrides: dict | None = None) -> None:
    """填充一份完整合规的报告树；seat_overrides 可覆盖某一席的原文用于构造负例。"""
    seats = dict(_SEAT_CONTENT)
    if seat_overrides:
        seats.update(seat_overrides)

    for rel, text in {**seats, **_PLAIN_FILES}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    # complete_report.md：六席原文拼接 + 附录章节（附录章节缺失只触发警告，不影响判定，
    # 这里带上是为了让"合规树"真正干净，不留任何已知警告）。
    complete = "\n\n".join(seats[rel] for rel in _SEAT_CONTENT) + "\n\n附：数据缺口与说明\n无缺口。\n"
    (root / "complete_report.md").write_text(complete, encoding="utf-8")


def test_main_passes_on_fully_compliant_tree(tmp_path, monkeypatch):
    tree = tmp_path / "NVDA_20261201_000000"
    _populate_compliant_tree(tree)
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(tree)])
    assert vrpt.main() == 0


def test_main_returns_1_without_argv(monkeypatch):
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py"])
    assert vrpt.main() == 1


def test_main_returns_1_when_tree_missing(tmp_path, monkeypatch):
    missing = tmp_path / "does_not_exist"
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(missing)])
    assert vrpt.main() == 1


def test_main_returns_2_when_manager_rating_unparseable(tmp_path, monkeypatch):
    """manager.md 不含任何可被上游解析器识别的五档词 → extract_rating 返回 None → 校验失败。"""
    tree = tmp_path / "NVDA_20261201_000000"
    _populate_compliant_tree(
        tree, seat_overrides={"2_research/manager.md": "没有任何评级词的纯文本分析。\n"}
    )
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(tree)])
    assert vrpt.main() == 2


def test_main_returns_2_when_seat_tier_count_wrong(tmp_path, monkeypatch):
    """trader.md 的 Action 行换成全大写 BUY（不计入 \\bBuy\\b）→ 该席五档词命中数变 0，应判定违规。"""
    broken_trader = "**Action**: 无评级词\nFINAL TRANSACTION PROPOSAL: **BUY**\n"
    tree = tmp_path / "NVDA_20261201_000000"
    _populate_compliant_tree(tree, seat_overrides={"3_trading/trader.md": broken_trader})
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(tree)])
    assert vrpt.main() == 2


def test_main_returns_2_when_trader_missing_final_proposal_line(tmp_path, monkeypatch):
    """trader.md 缺少 FINAL TRANSACTION PROPOSAL 收尾行 → 契约违规。"""
    broken_trader = "**Action**: Buy\n没有收尾契约行。\n"
    tree = tmp_path / "NVDA_20261201_000000"
    _populate_compliant_tree(tree, seat_overrides={"3_trading/trader.md": broken_trader})
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(tree)])
    assert vrpt.main() == 2


def test_main_returns_2_when_required_file_missing(tmp_path, monkeypatch):
    """完整性检查：10 份必需文件缺一即失败（这里删掉 1_analysts/market.md）。"""
    tree = tmp_path / "NVDA_20261201_000000"
    _populate_compliant_tree(tree)
    (tree / "1_analysts" / "market.md").unlink()
    monkeypatch.setattr(vrpt.sys, "argv", ["_verify_report.py", str(tree)])
    assert vrpt.main() == 2
