"""Comprehensive offline unit tests for wb_analysis/_precheck.py delivery gates."""

from __future__ import annotations

import pytest

from wb_analysis import _precheck as pc


@pytest.mark.unit
class TestCaliberAndOverlapPure:
    def test_caliber_conflicts_detects_pe_pb_and_52w_divergence(self, tmp_path):
        ev1 = tmp_path / "NVDA_2026-12-01.md"
        ev2 = tmp_path / "NVDA_2026-12-01.supplement.md"
        ev1.write_text(
            "PE Ratio (TTM): 40.0\nPrice to Book: 25.0\n52 Week High: 200.0\n"
            "ROE*(市值/PB) = 14.9B\n",
            encoding="utf-8",
        )
        ev2.write_text(
            "PE(TTM): 45.0\nPB: 25.1\n52周高: 210.0\n",
            encoding="utf-8",
        )
        conflicts = {c["field"]: c["values"] for c in pc.caliber_conflicts([ev1, ev2])}
        assert conflicts["PE(TTM)"] == ["40", "45"]
        assert conflicts["52周高"] == ["200", "210"]
        # PB 25.0 vs 25.1 is <= 1% and 14.9B must NOT be misread as PB
        assert "PB" not in conflicts

    def test_num_overlap_calculates_jaccard_and_handles_empty(self, tmp_path):
        a = tmp_path / "bull.md"
        b = tmp_path / "bear.md"
        a.write_text("营收 120.50 亿美元，PE 35 倍，毛利率 72.10%。", encoding="utf-8")
        b.write_text("估值 35 倍，目标价 180.00 美元。", encoding="utf-8")
        ov = pc._num_overlap(a, b)
        assert ov == pytest.approx(10.0)

        c = tmp_path / "empty.md"
        c.write_text("无数字文本", encoding="utf-8")
        assert pc._num_overlap(a, c) is None

    def test_resolve_local_check_time_converts_et_to_cn_session(self):
        # 2026-10-26 02:30 ET == 2026-10-26 14:30 CST (before A-share 15:00 close)
        d, hm, z, close_hm = pc._resolve_local_check_time(
            "601899.SS_2026-10-26.md", "2026-10-26", (2, 30), "美东"
        )
        assert d == "2026-10-26"
        assert hm == (14, 30)
        assert z == "CST"
        assert close_hm == (15, 0)

    def test_intraday_caliber_closed_after_hours_with_stale_bar_fails(self, tmp_path):
        p = tmp_path / "512400.SS_2026-10-26.md"
        p.write_text(
            "# 证据包：512400.SS · 基准日 2026-10-26\n"
            "- 采集日期: 2026-10-26\n"
            "- 采集时点: 2026-10-26 16:10 CST\n"
            "关键统计 (2026-10-23 已收盘):\n",
            encoding="utf-8",
        )
        rows = pc.intraday_caliber_check([p])
        assert rows[0]["level"] == "FAIL"
        assert "静默回退" in rows[0]["detail"]

    def test_intraday_caliber_in_session_excluded_bar_passes(self, tmp_path):
        p = tmp_path / "512400.SS_2026-10-26.md"
        p.write_text(
            "# 证据包：512400.SS · 基准日 2026-10-26\n"
            "- 采集日期: 2026-10-26\n"
            "- 采集时点: 2026-10-26 11:00 CST\n"
            "关键统计 (2026-10-23 已收盘):\n",
            encoding="utf-8",
        )
        rows = pc.intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS"
        assert "未收盘 bar 已按设计剔除" in rows[0]["detail"]


@pytest.mark.unit
class TestGateChecksAndOrchestration:
    def test_check_hygiene_branches(self, monkeypatch):
        monkeypatch.setattr(pc, "run", lambda cmd: (0, "报告树 10 棵，无问题\n"))
        assert pc._check_hygiene()[1] == "PASS"

        monkeypatch.setattr(pc, "run", lambda cmd: (1, "- [孤儿] X\n- [重复] Y\n"))
        name, lvl, msg = pc._check_hygiene()
        assert lvl == "WARN" and "2 项" in msg

        monkeypatch.setattr(pc, "run", lambda cmd: (1, "Traceback (most recent call last):\nBoom"))
        assert pc._check_hygiene()[1] == "WARN"

    def test_check_gap_ledger_branches(self, tmp_path, monkeypatch):
        draft = tmp_path / "NVDA_2026-12-01"
        draft.mkdir()
        assert pc._check_gap_ledger(tmp_path / "badname", "", "")[1] == "WARN"

        monkeypatch.setattr(pc, "run", lambda cmd: (0, "[门禁] 决定性缺口 1 条，均已声明\n"))
        assert pc._check_gap_ledger(draft, "NVDA", "2026-12-01")[1] == "PASS"

        monkeypatch.setattr(pc, "run", lambda cmd: (1, "✗ 未声明：期权偏斜\n"))
        _, lvl, msg = pc._check_gap_ledger(draft, "NVDA", "2026-12-01")
        assert lvl == "FAIL" and "1 条" in msg

        monkeypatch.setattr(pc, "run", lambda cmd: (2, "unexpected"))
        assert pc._check_gap_ledger(draft, "NVDA", "2026-12-01")[1] == "WARN"

    def test_check_empty_sections_handles_parent_child_and_true_empty(self, tmp_path):
        assert pc._check_empty_sections(None)[1] == "WARN"

        ev_ok = tmp_path / "NVDA_2026-12-01.md"
        ev_ok.write_text(
            "## 4. 三大财务报表\n\n## 4.1 利润表\n\n营收 100 亿，净利 30 亿。\n\n"
            "通道健康度：成功 10 / 10 通道\n",
            encoding="utf-8",
        )
        assert pc._check_empty_sections(ev_ok)[1] == "PASS"

        ev_empty = tmp_path / "NVDA_2026-12-02.md"
        ev_empty.write_text(
            "## 1. 行情\n\n收盘 120.00。10 / 10 通道\n\n## 2. 空节\n\n---\n",
            encoding="utf-8",
        )
        _, lvl, msg = pc._check_empty_sections(ev_empty)
        assert lvl == "WARN" and "全绿" in msg

    def test_check_earnings_quality_etf_skip_and_brief_override(self, tmp_path, monkeypatch):
        draft = tmp_path / "NVDA_2026-12-01"
        draft.mkdir()
        assert pc._check_earnings_quality(draft, "") is None
        assert pc._check_earnings_quality(draft, "NDX")[1] == "PASS"

        monkeypatch.setattr(pc, "run", lambda cmd: (2, "FAIL: 非经营利得占比 55%\n"))
        assert pc._check_earnings_quality(draft, "GOOG")[1] == "FAIL"

        (draft / "0_brief.md").write_text("本轮采用扣非经营性PE口径。", encoding="utf-8")
        assert pc._check_earnings_quality(draft, "GOOG")[1] == "PASS"

    def test_check_caliber_consistency_declared_vs_undeclared(self, tmp_path):
        draft = tmp_path / "NVDA_2026-12-01"
        draft.mkdir()
        ev1 = tmp_path / "NVDA_2026-12-01.md"
        ev2 = tmp_path / "NVDA_2026-12-01.supplement.md"
        ev1.write_text("PE Ratio (TTM): 30.0\n", encoding="utf-8")
        ev2.write_text("PE(TTM): 36.0\n", encoding="utf-8")

        missing_blk = draft / "_value_blacklist.json"
        _, lvl, msg = pc._check_caliber_consistency(draft, missing_blk, [ev1, ev2])
        assert lvl == "WARN" and "PE(TTM)" in msg

        (draft / "0_brief.md").write_text("PE 存在双口径 30 与 36。", encoding="utf-8")
        assert pc._check_caliber_consistency(draft, missing_blk, [ev1, ev2])[1] == "PASS"

    def test_check_lint_integrity_debate_and_report_branches(self, tmp_path, monkeypatch):
        draft = tmp_path / "NVDA_2026-12-01"
        (draft / "2_research").mkdir(parents=True)
        ev = tmp_path / "NVDA_2026-12-01.md"
        ev.write_text("收盘 100.00\n", encoding="utf-8")
        derived = tmp_path / "NVDA_2026-12-01.derived.md"
        derived.write_text("均线 98.00\n", encoding="utf-8")

        assert pc._expand_evidence_paths([ev]) == [ev, derived]
        assert pc._check_lint(draft, [])[1] == "WARN"

        monkeypatch.setattr(pc, "run", lambda cmd: (2, "✗ manager.md 裸评级词\n"))
        assert pc._check_lint(draft, [ev])[1] == "FAIL"

        monkeypatch.setattr(pc, "run", lambda cmd: (0, "未溯源数字：1 处\n"))
        assert pc._check_lint(draft, [ev])[1] == "WARN"

        monkeypatch.setattr(pc, "_integrity_verify", lambda p: (False, "sha256 不一致"))
        assert pc._check_integrity(ev)[1] == "FAIL"

        monkeypatch.setattr(pc, "_integrity_verify", lambda p: (True, "无完整性清单"))
        assert pc._check_integrity(ev)[1] == "WARN"

        # Debate independence > 35% WARN vs <= 35% PASS
        (draft / "2_research" / "bull.md").write_text("营收 120.50，毛利率 72.10%，估值 35 倍", encoding="utf-8")
        (draft / "2_research" / "bear.md").write_text("营收 120.50，毛利率 72.10%，估值 35 倍", encoding="utf-8")
        assert pc._check_debate_independence(draft)[1] == "WARN"

        (draft / "2_research" / "bear.md").write_text("库存 88.20，负债率 44.30%，增速 12 倍", encoding="utf-8")
        assert pc._check_debate_independence(draft)[1] == "PASS"

        # Report tree missing -> FAIL
        assert pc._check_report_tree(str(tmp_path / "no_such_report"))[1] == "FAIL"

    def test_main_orchestrates_all_gates_and_returns_exit_code(self, tmp_path, monkeypatch, capsys):
        assert pc.main([str(tmp_path / "nonexistent")]) == 1

        draft = tmp_path / "NVDA_2026-12-01"
        (draft / "2_research").mkdir(parents=True)
        (draft / "2_research" / "bull.md").write_text("营收 111.11，增速 22.22", encoding="utf-8")
        (draft / "2_research" / "bear.md").write_text("成本 333.33，回撤 44.44", encoding="utf-8")
        ev = tmp_path / "NVDA_2026-12-01.md"
        ev.write_text(
            "# 证据包：NVDA\n- 采集日期: 2026-12-01\n- last_bar_date: 2026-11-30\n"
            "## 1. 行情\n\n收盘 120.00。\n",
            encoding="utf-8",
        )
        rep = tmp_path / "rep_tree"
        rep.mkdir()

        monkeypatch.setattr(pc, "run", lambda cmd: (0, "✓ 通过\n"))
        monkeypatch.setattr(pc, "_integrity_verify", lambda p: (True, "sha256 一致"))

        rc = pc.main([str(draft), "--evidence", str(ev), "--report", str(rep)])
        assert rc == 0
        out = capsys.readouterr().out
        assert "结论：✓ 无阻断项" in out
        assert "报告树反读" in out
