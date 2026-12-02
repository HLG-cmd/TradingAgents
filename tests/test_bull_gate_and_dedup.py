"""铁律 62 多头评级硬前置门控 (`_bull_gate`) + 短间隔重复报告去重器 (`_dedup_reports`) 离线单测。

零网络、零外部依赖，锁定两项核心改进的全部边界条件：
1. `_bull_gate.evaluate_bull_gate`：健康多头放行；趋势破位 / 相对失血 / 短期追高 / 高波剧震 / K 线不足各自必拦截；
   卖方 EPS 下修出软警示；格式化文本与解析器双向一致且零裸英文评级词泄露；
2. `_lint_drafts` 铁律 62 联锁：`0_derived.md` 为 `BLOCK_BULL_CAP_NEUTRAL` 时，manager / trader / PM 强行给
   Buy/Overweight 必被判契约违规（退出码 2），给 Hold/Underweight 则放行；
3. `_role_prompt.build`：决策三席提示词自动注入铁律 62 门控说明；
4. `_dedup_reports`：有界非链式分桶（绝不跨周链式吞并）、同标的别名目录归并、质量排序优先级、安全路径护栏与实删清理。
"""
from __future__ import annotations

import sys
from datetime import date

import pytest

from wb_analysis import (
    _bull_gate as bg,
    _contract,
    _dedup_reports as dr,
    _lint_drafts,
    _role_prompt,
)


def _uptrend_closes(n: int = 25, start: float = 100.0, step: float = 0.3) -> list[float]:
    """温和健康多头日线：Close > MA20、MA5 > MA20、5日涨幅约 +1.5%、HV20 极低。"""
    return [round(start + i * step, 4) for i in range(n)]


@pytest.mark.unit
class TestBullGateCore:
    """`wb_analysis._bull_gate` 四条硬门控与软警示纯函数校验。"""

    def test_healthy_uptrend_allows_bull(self):
        v = bg.evaluate_bull_gate(
            _uptrend_closes(),
            rs_20d_pct=3.5,
            hv20_pct=28.0,
            eps_rev_net_30d=4,
        )
        assert v.status == bg.BULL_GATE_ALLOW
        assert v.blocked is False
        assert v.vetoes == ()
        assert v.warnings == ()

    def test_trend_broken_below_ma20_or_ma5_below_ma20_blocks(self):
        # 1) 持续下跌：Close < MA20 且 MA5 < MA20
        down = [120.0 - i * 0.8 for i in range(25)]
        v_down = bg.evaluate_bull_gate(down, rs_20d_pct=0.0, hv20_pct=25.0)
        assert v_down.blocked is True
        assert any("TREND_BROKEN" in x for x in v_down.vetoes)

        # 2) 单日反抽略破 MA20 但 MA5 仍低于 MA20（如 MSFT 11-04 死猫跳形态）
        dead_cat = [100.0] * 15 + [90.0, 90.0, 90.0, 90.0, 102.0]
        v_dc = bg.evaluate_bull_gate(dead_cat, ret_5d_pct=4.0, rs_20d_pct=2.0, hv20_pct=30.0)
        assert v_dc.blocked is True
        assert any("TREND_BROKEN" in x for x in v_dc.vetoes)

    def test_rs20_weak_overextended_chase_and_extreme_hv20_each_block(self):
        up = _uptrend_closes()

        v_rs = bg.evaluate_bull_gate(up, rs_20d_pct=-2.5, hv20_pct=25.0)
        assert v_rs.blocked is True and any("RS20_WEAK" in x for x in v_rs.vetoes)

        v_chase = bg.evaluate_bull_gate(up, ret_5d_pct=12.5, rs_20d_pct=5.0, hv20_pct=30.0)
        assert v_chase.blocked is True and any("OVEREXTENDED_CHASE" in x for x in v_chase.vetoes)

        # 现价远离 MA20 > 10% 同样触发追高门控
        spike = [100.0] * 19 + [113.0]
        v_ext = bg.evaluate_bull_gate(spike, ret_5d_pct=5.0, rs_20d_pct=3.0, hv20_pct=30.0)
        assert v_ext.blocked is True and any("OVEREXTENDED_CHASE" in x for x in v_ext.vetoes)

        v_hv = bg.evaluate_bull_gate(up, rs_20d_pct=2.0, hv20_pct=72.0)
        assert v_hv.blocked is True and any("EXTREME_HV20" in x for x in v_hv.vetoes)

    def test_insufficient_bars_blocks_and_eps_down_emits_soft_warning(self):
        v_short = bg.evaluate_bull_gate([100.0] * 10)
        assert v_short.blocked is True
        assert any("INSUFFICIENT_BARS" in x for x in v_short.vetoes)

        v_eps = bg.evaluate_bull_gate(_uptrend_closes(), rs_20d_pct=2.0, hv20_pct=25.0, eps_rev_net_30d=-3)
        assert v_eps.blocked is False
        assert any("EPS_REV_DOWN" in x for x in v_eps.warnings)
        assert bg.parse_eps_revision_net("- eps_rev_up_30d: 1 | eps_rev_down_30d: 4 | eps_rev_net_30d: -3") == -3

    def test_format_and_parse_roundtrip_without_bare_rating_words(self):
        for verdict in (
            bg.evaluate_bull_gate(_uptrend_closes(), rs_20d_pct=2.0, hv20_pct=25.0),
            bg.evaluate_bull_gate([120.0 - i for i in range(25)], rs_20d_pct=-8.0, hv20_pct=80.0),
        ):
            block = bg.format_bull_gate_block(verdict)
            # 派生段落不得泄露裸英文五档评级词，避免触发下游扫描误报
            assert _contract.FIVE_RE.findall(block) == []
            status, reasons = bg.parse_bull_gate_status(block)
            assert status == verdict.status
            assert bool(reasons) == verdict.blocked


@pytest.mark.unit
class TestLintAndPromptIronLaw62:
    """`_lint_drafts` 铁律 62 可执行拦截与 `_role_prompt` 注入校验。"""

    @pytest.mark.parametrize(
        "fname,text,should_block",
        [
            ("manager.md", "**Recommendation**: Overweight\n**Rationale**: 看多。\n", True),
            ("manager.md", "**Recommendation**: Hold\n**Rationale**: 观望。\n", False),
            ("portfolio_manager.md", "**Rating**: Buy\n**Executive Summary**: 建仓。\n", True),
            ("portfolio_manager.md", "**Rating**: Underweight\n**Executive Summary**: 减持。\n", False),
            ("trader.md", "**Action**: Buy\n**Entry Price**: 100.00\n**Stop Loss**: 90.00\n第一目标 125.00\n", True),
            ("trader.md", "**Action**: Hold\n**Reasoning**: 等右侧。\n", False),
        ],
    )
    def test_check_iron_laws_blocks_unconditional_bull_when_gate_blocked(
        self, fname, text, should_block
    ):
        issues = _lint_drafts._check_iron_laws(
            text, fname, bull_gate_blocked=True, bull_gate_reasons=("TREND_BROKEN",)
        )
        has_62 = any("铁律 #62" in it for it in issues)
        assert has_62 is should_block

        # 门控放行时（bull_gate_blocked=False）不触发铁律 62
        issues_allow = _lint_drafts._check_iron_laws(text, fname, bull_gate_blocked=False)
        assert not any("铁律 #62" in it for it in issues_allow)

    def test_lint_main_reads_derived_bull_gate_and_returns_exit_code_2(self, monkeypatch, tmp_path):
        draft = tmp_path / "DEMO_2026-12-02"
        (draft / "4_risk").mkdir(parents=True)
        ev = tmp_path / "ev.md"
        ev.write_text("# 证据\n收盘 100.00\n", encoding="utf-8")
        (draft / "0_derived.md").write_text(
            "A1b. 多头门控\n  判定：[BULL_GATE: BLOCK_BULL_CAP_NEUTRAL]\n  触发否决项：TREND_BROKEN\n",
            encoding="utf-8",
        )
        pm = draft / "4_risk" / "portfolio_manager.md"
        pm.write_text(
            "# 组合经理\n\n**Rating**: Overweight\n\n**Executive Summary**: 维持看多。\n" + "述" * 1600 + "。",
            encoding="utf-8",
        )
        monkeypatch.setattr(sys, "argv", ["_lint_drafts.py", str(draft), str(ev)])
        assert _lint_drafts.main() == 2

        # 改为 Hold 后通过门禁
        pm.write_text(
            "# 组合经理\n\n**Rating**: Hold\n\n**Executive Summary**: 观望等待右侧确认。\n" + "述" * 1600 + "。",
            encoding="utf-8",
        )
        assert _lint_drafts.main() == 0

    def test_role_prompt_injects_iron_law_62_for_decision_makers(self, monkeypatch, tmp_path):
        run_dir = tmp_path / "NVDA_2026-12-02"
        run_dir.mkdir(parents=True)
        (run_dir / "0_brief.md").write_text("# 简报\n", encoding="utf-8")
        monkeypatch.setattr(_role_prompt, "DRAFTS", tmp_path)

        for role in ("manager", "trader", "portfolio_manager"):
            rc, txt = _role_prompt.build("NVDA", "2026-12-02", role)
            assert rc == 0 and "BLOCK_BULL_CAP_NEUTRAL" in txt and "铁律 62" in txt


@pytest.mark.unit
class TestDedupReports:
    """`wb_analysis/_dedup_reports` 有界非链式去重、质量排序与安全护栏。"""

    def _cand(
        self,
        tmp_path,
        ticker_dir: str,
        tree_name: str,
        anchor: str,
        *,
        ch_ok: int = 35,
        ch_tot: int = 35,
        gaps: int | str = 0,
        verif: int = 4,
    ) -> dr.TreeCandidate:
        tr = tmp_path / ticker_dir / tree_name
        tr.mkdir(parents=True, exist_ok=True)
        canon, _, _ = dr.resolve_yf_symbol(ticker_dir)
        return dr.TreeCandidate(
            ticker_dir=ticker_dir,
            canonical_symbol=canon,
            tree_path=tr,
            anchor_date=date.fromisoformat(anchor),
            run_stamp=tree_name.split("_", 1)[1],
            metrics={
                "traceable": "yes",
                "n_files": 17,
                "channels_ok": ch_ok,
                "channels_total": ch_tot,
                "decisive_gaps": gaps,
                "gap_declared": "yes" if gaps else "",
                "conditional": "yes",
                "verif_marks": verif,
                "honest_marks": 2,
            },
        )

    def test_plan_dedup_uses_bounded_non_chaining_window_and_merges_aliases(self, tmp_path):
        # 连续 0/2/4/6 天：有界窗口 <=2d 应拆成 [0,2] 与 [4,6] 两桶，绝不链式吞并成 1 桶
        cands = [
            self._cand(tmp_path, "NVDA", "NVDA_20261101_100000", "2026-11-01", ch_ok=34, ch_tot=35, gaps=1),
            self._cand(tmp_path, "NVDA", "NVDA_20261103_100000", "2026-11-03", ch_ok=36, ch_tot=36, gaps=0),
            self._cand(tmp_path, "NVDA", "NVDA_20261105_100000", "2026-11-05", ch_ok=35, ch_tot=35, gaps=2),
            self._cand(tmp_path, "NVDA", "NVDA_20261107_100000", "2026-11-07", ch_ok=42, ch_tot=42, gaps=0),
            # 别名目录合并：512170 与 512170.SS 同属 512170.SS，有完整缺口台账者胜出
            self._cand(tmp_path, "512170", "512170_20261102_213834", "2026-11-03", ch_ok=14, ch_tot=14, gaps=1, verif=3),
            self._cand(tmp_path, "512170.SS", "512170.SS_20261103_094427", "2026-11-03", ch_ok=14, ch_tot=14, gaps="", verif=2),
        ]
        plan = dr.plan_dedup(cands, window_days=2)
        assert len(plan) == 3  # 512170.SS 1 簇 + NVDA 2 簇
        kept_names = {k.tree_path.name for k, _ in plan}
        assert kept_names == {
            "NVDA_20261103_100000",
            "NVDA_20261107_100000",
            "512170_20261102_213834",
        }

    def test_apply_dedup_deletes_inferior_and_removes_empty_alias_dir_with_safety_guard(self, tmp_path):
        c_keep = self._cand(tmp_path, "512170.SS", "512170.SS_20261103_094427", "2026-11-03", ch_ok=14, ch_tot=14, gaps=0, verif=4)
        c_drop = self._cand(tmp_path, "512170", "512170_20261102_213834", "2026-11-03", ch_ok=13, ch_tot=14, gaps=2, verif=2)
        plan = dr.plan_dedup([c_keep, c_drop], window_days=2)

        rm_trees, rm_dirs = dr.apply_dedup(plan, reports_dir=tmp_path)
        assert rm_trees == 1 and rm_dirs == 1
        assert c_keep.tree_path.exists()
        assert not c_drop.tree_path.exists()
        assert not (tmp_path / "512170").exists()

        # 安全护栏：拒绝删除功能目录 _audit 或非 TREE_RE 路径
        audit_dir = tmp_path / "_audit" / "NVDA_20261103_094427"
        audit_dir.mkdir(parents=True)
        assert dr._is_safe_report_tree(audit_dir, tmp_path) is False
        assert dr._is_safe_report_tree(tmp_path.parent, tmp_path) is False
