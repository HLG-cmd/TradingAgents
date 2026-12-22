"""Offline unit tests for wb_analysis/assemble.py rendering, gates, and RUN.json manifest."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wb_analysis import assemble as asm


def _write_full_draft(draft_dir: Path, *, include_meta: bool = True, intraday: bool = False) -> None:
    files = {
        "1_analysts/market.md": "# 市场\n\n收盘价 120.00，均线多头排列，支撑 115.00。",
        "1_analysts/sentiment.md": "**Overall Sentiment:** **Neutral** (Score: 5.0/10)\n**Confidence:** Medium\n\n中性。",
        "1_analysts/news.md": "# 新闻\n\n季报符合预期。",
        "1_analysts/fundamentals.md": "# 基本面\n\n营收同比增 25%，估值合理。",
        "2_research/bull.md": "# 多头\n\n成长动能延续。",
        "2_research/bear.md": "# 空头\n\n估值隐含高预期。",
        "2_research/manager.md": "**Recommendation**: Hold\n**Rationale**: 证据平衡。\n**Strategic Actions**: 维持仓位。",
        "3_trading/trader.md": (
            "**Action**: Hold\n**Reasoning**: 等待突破。\n**Entry Price**: 118.0\n"
            "**Stop Loss**: 110.0\n\nFINAL TRANSACTION PROPOSAL: **HOLD**\n"
        ),
        "4_risk/aggressive.md": "**Rating**: Overweight\n\n可逢低加仓。",
        "4_risk/conservative.md": "**Rating**: Underweight\n\n控制回撤。",
        "4_risk/neutral.md": "**Rating**: Hold\n\n等待右侧确认。",
        "4_risk/portfolio_manager.md": (
            "**Rating**: Hold\n**Executive Summary**: 维持现有仓位。\n"
            "**Investment Thesis**: 风险收益比均衡。\n"
        ),
    }
    for rel, body in files.items():
        p = draft_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    if include_meta:
        meta = {
            "ticker": "NVDA",
            "as_of": "2026-12-01",
            "indicator_as_of": "2026-11-30" if intraday else "2026-12-01",
            "intraday": intraday,
            "ratings": {
                "research_manager": "Hold",
                "trader_action": "Hold",
                "portfolio_manager": "Hold",
            },
            "notes": "通道 43/43",
        }
        (draft_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )


@pytest.mark.unit
class TestAssembleEndToEnd:
    def test_from_dir_renders_nested_tree_html_and_run_json(self, tmp_path, monkeypatch):
        draft = tmp_path / "drafts" / "NVDA_2026-12-01"
        out_root = tmp_path / "reports"
        _write_full_draft(draft, include_meta=True, intraday=True)
        monkeypatch.setattr(asm, "PROJECT_ROOT", tmp_path)
        (tmp_path / "wb_analysis" / "evidence").mkdir(parents=True)
        monkeypatch.setattr(
            asm,
            "code_revision",
            lambda: {"commit": "abc1234", "dirty": False, "dirty_untracked": 1, "branch": "main"},
        )

        rc = asm.main(
            ["--from-dir", str(draft), "--out", str(out_root), "--stamp", "20261201_120000"]
        )
        assert rc == 0
        tree = out_root / "NVDA" / "NVDA_20261201_120000"
        assert (tree / "complete_report.md").is_file()
        assert (tree / "complete_report.html").is_file()
        assert (tree / "5_portfolio" / "decision.md").is_file()
        run = json.loads((tree / "RUN.json").read_text(encoding="utf-8"))
        assert run["ticker"] == "NVDA"
        assert run["caliber"] == "intraday_rolled_back"
        assert run["layout"] == "nested"
        assert run["indicator_date"] == "2026-11-30"

    def test_from_dir_missing_meta_blocks_unless_override(self, tmp_path, monkeypatch):
        draft = tmp_path / "drafts" / "NVDA_2026-12-01"
        out_root = tmp_path / "reports"
        _write_full_draft(draft, include_meta=False)
        monkeypatch.setattr(asm, "PROJECT_ROOT", tmp_path)
        (tmp_path / "wb_analysis" / "evidence").mkdir(parents=True)

        assert asm.main(["--from-dir", str(draft), "--out", str(out_root)]) == 2
        assert (
            asm.main(
                [
                    "--from-dir",
                    str(draft),
                    "--out",
                    str(out_root),
                    "--flat",
                    "--stamp",
                    "20261201_120001",
                    "--allow-no-meta",
                ]
            )
            == 0
        )

    def test_empty_skeleton_json_blocks_with_exit_2_and_backfills_last_bar_date(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(asm, "PROJECT_ROOT", tmp_path)
        ev_dir = tmp_path / "wb_analysis" / "evidence"
        ev_dir.mkdir(parents=True)
        (ev_dir / "NVDA_2026-12-01.md").write_text(
            "# 证据包：NVDA\n- last_bar_date: 2026-11-28\n", encoding="utf-8"
        )
        skel = tmp_path / "NVDA_2026-12-01.json"
        skel.write_text(
            json.dumps(
                {
                    "ticker": "NVDA",
                    "as_of": "2026-12-01",
                    "ratings": {
                        "research_manager": "Hold",
                        "trader_action": "Hold",
                        "portfolio_manager": "Hold",
                    },
                    "analysts": {"market": "", "sentiment": "", "news": "", "fundamentals": ""},
                    "research": {"bull": "", "bear": "", "manager": ""},
                    "trading": {"trader": ""},
                    "risk": {
                        "aggressive": "",
                        "conservative": "",
                        "neutral": "",
                        "portfolio_manager": "",
                    },
                }
            ),
            encoding="utf-8",
        )
        out_root = tmp_path / "reports"
        assert asm.main([str(skel), "--out", str(out_root)]) == 2
        assert (
            asm.main(
                [str(skel), "--out", str(out_root), "--stamp", "20261201_120002", "--allow-incomplete"]
            )
            == 0
        )
        run = json.loads((out_root / "NVDA" / "NVDA_20261201_120002" / "RUN.json").read_text(encoding="utf-8"))
        assert run["indicator_date"] == "2026-11-28"
        assert run["caliber"] == "non_trading_day"

    def test_error_inputs_and_crosscheck_mismatch(self, tmp_path):
        assert asm.main([]) == 1
        assert asm.main(["--from-dir", str(tmp_path / "no_dir")]) == 1
        assert asm.main([str(tmp_path / "no_file.json")]) == 1

        warns = asm.crosscheck_with_upstream(
            {
                "ratings": {"research_manager": "Hold", "portfolio_manager": "Hold"},
                "research": {"manager": "熊派主张减持（Underweight）。\n**Recommendation**: Hold"},
                "risk": {"portfolio_manager": "**Rating**: Hold"},
            }
        )
        assert any("research_manager" in w for w in warns)

    def test_resolve_caliber_tag_variants(self):
        assert asm._resolve_caliber_tag({"as_of": "2026-12-01"}) == "close"
        assert (
            asm._resolve_caliber_tag(
                {"as_of": "2026-12-01", "indicator_as_of": "2026-11-30", "intraday": True}
            )
            == "intraday_rolled_back"
        )
        assert (
            asm._resolve_caliber_tag(
                {"as_of": "2026-12-01", "indicator_as_of": "2026-11-30", "intraday": False}
            )
            == "non_trading_day"
        )
