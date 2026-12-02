"""角色稿「硬底线 vs 建议区间」篇幅门禁 + 形式主义容错单测（零网络、离线）。

锁定 2026-12-02 规则税/Token 税重构后的全部契约行为：
1. `wb_analysis._length`：分析师/辩论（硬底线 1,800 / 建议 2,400–3,800）与
   决策类（硬底线 1,400 / 建议 1,800–3,000）的唯一定义源。
2. `_lint_drafts._check_length`：3,987 字（曾差 13 字被打回）与宽容缓冲带均零告警；
   低于硬底线的真·空稿与超 5,000 字的偏长稿仍必检出。
3. `_check_role_files`：宽容缓冲带仅打印不阻断提示（rc=0），真·空稿阻断（rc=1）；
   组合标题（`## 二、动量与量能`）与冒号在加粗内/外均不再误报。
4. `_contract.LABEL_PATTERNS` / `_lint_drafts` / `_verify_ratings`：冒号在加粗内外全链路同口径。
5. `_role_prompt.build`：正确区分「分析师/辩论」与「决策类」档位（防旧 `_lo == 3000` 硬编码回归），
   且组合经理提示词无残缺加粗语法。
"""
from __future__ import annotations

import sys

import pytest

from wb_analysis import (
    _check_role_files,
    _contract,
    _length,
    _lint_drafts,
    _role_prompt,
)


@pytest.mark.unit
class TestLengthBands:
    """`wb_analysis._length` 分档常量与辅助函数契约。"""

    def test_thresholds_match_two_band_design(self):
        assert _length.HARD_MIN_ANALYST == 1800
        assert _length.HARD_MIN_DECISION == 1400
        assert _length.MIN_CHARS_ANALYST == 2400
        assert _length.MIN_CHARS_DECISION == 1800
        assert _length.MAX_CHARS == 5000
        assert _length.HARD_MIN_ANALYST < _length.MIN_CHARS_ANALYST < _length.MAX_CHARS
        assert _length.HARD_MIN_DECISION < _length.MIN_CHARS_DECISION < _length.MAX_CHARS

    @pytest.mark.parametrize(
        "fname,expected_decision,expected_hard,expected_bounds",
        [
            ("market.md", False, 1800, (2400, 3800)),
            ("fundamentals.md", False, 1800, (2400, 3800)),
            ("news.md", False, 1800, (2400, 3800)),
            ("sentiment.md", False, 1800, (2400, 3800)),
            ("bull.md", False, 1800, (2400, 3800)),
            ("bear.md", False, 1800, (2400, 3800)),
            ("manager.md", True, 1400, (1800, 3000)),
            ("trader.md", True, 1400, (1800, 3000)),
            ("aggressive.md", True, 1400, (1800, 3000)),
            ("conservative.md", True, 1400, (1800, 3000)),
            ("neutral.md", True, 1400, (1800, 3000)),
            ("portfolio_manager.md", True, 1400, (1800, 3000)),
            ("decision.md", True, 1400, (1800, 3000)),
        ],
    )
    def test_role_tier_helpers(self, fname, expected_decision, expected_hard, expected_bounds):
        assert _length.is_decision_role(fname) is expected_decision
        assert _length.hard_min_for(fname) == expected_hard
        assert _length.bounds_for(fname) == expected_bounds


@pytest.mark.unit
class TestLintLengthAndColonTolerance:
    """`_lint_drafts` 与 `_contract` 的两段式篇幅与冒号位置容错。"""

    @pytest.mark.parametrize(
        "fname,length",
        [
            ("market.md", 3987),   # 曾差 13 字不满 4,000 被打回的场景
            ("bull.md", 2387),     # 分析师宽容缓冲带内
            ("bear.md", 1800),     # 恰好踩分析师硬底线
            ("manager.md", 2987),  # 曾差 13 字不满 3,000 被打回的场景
            ("trader.md", 1400),   # 恰好踩决策类硬底线
            ("neutral.md", 5000),  # 恰好踩偏长上限边界
        ],
    )
    def test_check_length_zero_noise_in_valid_and_grace_bands(self, fname, length):
        assert _lint_drafts._check_length("文" * length, fname) == []

    @pytest.mark.parametrize(
        "fname,length,expect_substr",
        [
            ("market.md", 1799, "硬底线 1,800"),
            ("manager.md", 1399, "硬底线 1,400"),
            ("bull.md", 5001, "篇幅偏长"),
        ],
    )
    def test_check_length_warns_only_below_hard_floor_or_above_max(
        self, fname, length, expect_substr
    ):
        issues = _lint_drafts._check_length("文" * length, fname)
        assert len(issues) == 1
        assert expect_substr in issues[0]

    @pytest.mark.parametrize(
        "key,text,expected",
        [
            ("Recommendation", "**Recommendation**: Hold", "Hold"),
            ("Recommendation", "**Recommendation:** Overweight", "Overweight"),
            ("Recommendation", "**Recommendation：** Underweight", "Underweight"),
            ("Rating", "**Rating**: Sell", "Sell"),
            ("Rating", "**Rating:** Buy", "Buy"),
            ("Action", "**Action**: SELL", "SELL"),
            ("Action", "**Action:** Hold", "Hold"),
        ],
    )
    def test_contract_label_patterns_accept_colon_inside_or_outside_bold(
        self, key, text, expected
    ):
        m = _contract.LABEL_PATTERNS[key].search(text)
        assert m is not None and m.group(1) == expected

    def test_lint_structured_and_bare_rating_accept_colon_inside_bold(self):
        mgr = "# 研究经理\n\n**Recommendation:** Hold\n\n**Rationale:** 证据平衡。\n"
        assert _lint_drafts._check_structured_contract(mgr, "manager.md") == []
        assert _lint_drafts._check_bare_rating_words(mgr, "manager.md", set()) == []

        pm = "# 组合经理\n\n**Rating:** Underweight\n\n**Executive Summary:** 收缩风险。\n"
        assert _lint_drafts._check_structured_contract(pm, "portfolio_manager.md") == []
        assert _lint_drafts._check_bare_rating_words(pm, "portfolio_manager.md", set()) == []


@pytest.mark.unit
class TestCheckRoleFilesGraceAndHeadings:
    """`_check_role_files` 宽容带不阻断、真·空稿必阻断、组合标题与冒号容错。"""

    def test_grace_band_and_relaxed_headings_pass_with_rc_zero(
        self, monkeypatch, tmp_path, capsys
    ):
        run_dir = tmp_path / "DEMO_2026-12-02"
        (run_dir / "1_analysts").mkdir(parents=True)
        (run_dir / "2_research").mkdir(parents=True)

        # market.md：2,000 字（分析师宽容缓冲带）+ 合并标题「动量与量能」
        market_head = (
            "# 技术分析\n\n"
            "## 一、趋势\n均线多头。\n"
            "## 二、动量与量能\n量价温和。\n"
            "## 三、波动率\n带宽收窄。\n"
            "## 四、关键价位\n支撑 100.00，阻力 120.00。\n"
        )
        market_txt = market_head + "核" * (2000 - len(market_head))
        (run_dir / "1_analysts" / "market.md").write_text(market_txt, encoding="utf-8")

        # sentiment.md：2,500 字 + 冒号在加粗外（与 _selftest 风格一致）
        sent_head = (
            "# 情绪分析\n\n"
            "**Overall Sentiment**: Neutral (Score: 5.0/10)\n"
            "**Confidence**: Medium\n\n"
        )
        sent_txt = sent_head + "情" * (2500 - len(sent_head))
        (run_dir / "1_analysts" / "sentiment.md").write_text(sent_txt, encoding="utf-8")

        # manager.md：1,500 字（决策类宽容缓冲带）+ 冒号在加粗内
        mgr_head = (
            "# 研究经理\n\n"
            "**Recommendation:** Hold\n"
            "**Rationale:** 多空均衡。\n"
            "**Strategic Actions:** 等待催化。\n\n"
        )
        mgr_txt = mgr_head + "裁" * (1500 - len(mgr_head))
        (run_dir / "2_research" / "manager.md").write_text(mgr_txt, encoding="utf-8")

        monkeypatch.setattr(_check_role_files, "DRAFTS", tmp_path)
        monkeypatch.setattr(sys, "argv", ["_check_role_files.py", "DEMO_2026-12-02"])

        rc = _check_role_files.main()
        out = capsys.readouterr().out
        assert rc == 0
        assert "总计问题项: 0" in out
        assert "偏精炼" in out
        assert "缺小节" not in out

    def test_stub_below_hard_floor_blocks_with_rc_one(self, monkeypatch, tmp_path, capsys):
        run_dir = tmp_path / "STUB_2026-12-02"
        (run_dir / "2_research").mkdir(parents=True)
        (run_dir / "2_research" / "bull.md").write_text(
            "# 多头\n\n" + "空" * 900, encoding="utf-8"
        )

        monkeypatch.setattr(_check_role_files, "DRAFTS", tmp_path)
        monkeypatch.setattr(sys, "argv", ["_check_role_files.py", "STUB_2026-12-02"])

        rc = _check_role_files.main()
        out = capsys.readouterr().out
        assert rc == 1
        assert "篇幅过短" in out
        assert "硬底线 1800" in out


@pytest.mark.unit
class TestRolePromptLengthAndMarkdown:
    """`_role_prompt.build` 档位标签与提示词契约校验。"""

    def _setup_draft(self, monkeypatch, tmp_path):
        run_dir = tmp_path / "NVDA_2026-12-02"
        run_dir.mkdir(parents=True)
        (run_dir / "0_brief.md").write_text("# 简报\n", encoding="utf-8")
        monkeypatch.setattr(_role_prompt, "DRAFTS", tmp_path)

    def test_build_emits_correct_tier_labels_and_two_band_bounds(self, monkeypatch, tmp_path):
        self._setup_draft(monkeypatch, tmp_path)
        rc_bull, bull_prompt = _role_prompt.build("NVDA", "2026-12-02", "bull")
        assert rc_bull == 0
        assert "2,400–3,800 字符" in bull_prompt
        assert "分析师/辩论" in bull_prompt
        assert "防空稿硬底线 1,800" in bull_prompt
        assert "长度 <1,800" in bull_prompt

        rc_mgr, mgr_prompt = _role_prompt.build("NVDA", "2026-12-02", "manager")
        assert rc_mgr == 0
        assert "1,800–3,000 字符" in mgr_prompt
        assert "决策类" in mgr_prompt
        assert "防空稿硬底线 1,400" in mgr_prompt
        assert "长度 <1,400" in mgr_prompt

    def test_portfolio_manager_prompt_has_well_formed_bold_labels(self, monkeypatch, tmp_path):
        self._setup_draft(monkeypatch, tmp_path)
        rc_pm, pm_prompt = _role_prompt.build("NVDA", "2026-12-02", "portfolio_manager")
        assert rc_pm == 0
        for label in ("**Rating**:", "**Price Target**:", "**Entry Price**:",
                      "**Stop Loss**:", "**Position Sizing**:"):
            assert label in pm_prompt, f"组合经理提示词缺少规范加粗标签 {label}"
        assert "`**Rating`:" not in pm_prompt
