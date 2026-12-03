"""双时区时间展示（美东 / 北京）与采集器最新日期默认值的离线单元测试。"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pytest

from wb_analysis import _clock, _report_html, assemble

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.unit
class TestFormatDualTime:
    """验证 `_clock.format_dual_time` 跨冬夏令时、多输入形态与无时区回退。"""

    def test_winter_est_iso_adds_13h_beijing(self):
        out = _clock.format_dual_time("2026-12-02T13:35:01-05:00")
        assert out == "2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京"

    def test_summer_edt_iso_adds_12h_beijing(self):
        out = _clock.format_dual_time("2026-07-15T10:00:00-04:00")
        assert out == "2026-07-15 10:00:00 美东 / 2026-07-15 22:00:00 北京"

    def test_beijing_datetime_converts_back_to_et(self):
        cn_dt = dt.datetime(2026, 12, 3, 2, 35, 1, tzinfo=_clock.CN_TZ)
        assert _clock.format_dual_time(cn_dt) == "2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京"

    def test_utc_z_suffix_supported(self):
        out = _clock.format_dual_time("2026-12-02T18:35:01Z")
        assert out == "2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京"

    def test_naive_iso_marks_unlabeled_instead_of_guessing(self):
        out = _clock.format_dual_time("2026-10-03T15:39:57")
        assert out == "2026-10-03 15:39:57（未标注时区）"

    def test_none_uses_clock_now(self, monkeypatch):
        fixed = dt.datetime(2026, 12, 2, 13, 35, 1, tzinfo=_clock.MARKET_TZ)
        monkeypatch.setattr(_clock, "now", lambda tz=_clock.MARKET_TZ: fixed.astimezone(tz))
        assert _clock.format_dual_time() == "2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京"


@pytest.mark.unit
class TestReportDualTimestampRendering:
    """验证 Markdown 与 HTML 报告头均输出双时区时间，不再输出裸时间。"""

    def test_html_report_renders_dual_time_from_rendered_at(self):
        sample = {
            "ticker": "NDX",
            "as_of": "2026-12-02",
            "rendered_at": "2026-12-02T13:35:01-05:00",
            "ratings": {"portfolio_manager": "Hold", "trader_action": "Hold", "research_manager": "Hold"},
            "analysts": {"market": "M", "sentiment": "S", "news": "N", "fundamentals": "F"},
            "research": {"bull": "Bu", "bear": "Be", "manager": "RM"},
            "trading": {"trader": "Tr"},
            "risk": {"aggressive": "Ag", "conservative": "Co", "neutral": "Ne", "portfolio_manager": "PM"},
        }
        doc = _report_html.render_html_report(sample)
        assert "2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京" in doc

    def test_markdown_complete_report_renders_dual_time(self, tmp_path, monkeypatch):
        fixed = dt.datetime(2026, 12, 2, 13, 35, 1, tzinfo=_clock.MARKET_TZ)
        monkeypatch.setattr(_clock, "now", lambda tz=_clock.MARKET_TZ: fixed.astimezone(tz))
        sample = {
            "ticker": "NDX",
            "as_of": "2026-12-02",
            "ratings": {"portfolio_manager": "Hold", "trader_action": "Hold", "research_manager": "Hold"},
            "analysts": {"market": "M", "sentiment": "S", "news": "N", "fundamentals": "F"},
            "research": {"bull": "Bu", "bear": "Be", "manager": "RM"},
            "trading": {"trader": "Tr"},
            "risk": {"aggressive": "Ag", "conservative": "Co", "neutral": "Ne", "portfolio_manager": "PM"},
        }
        out = assemble.render_report_tree(sample, tmp_path)
        text = out.read_text(encoding="utf-8")
        assert "Generated: 2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京" in text


@pytest.mark.unit
class TestCollectorsNoHardcodedStaleDate:
    """采集器的 `--date` 禁止硬编码历史静态日期，缺省必须取当前最新市场日。"""

    @pytest.mark.parametrize("filename", ["collect.py", "collect_index.py", "collect_a_etf.py", "collect_a_stock.py"])
    def test_no_hardcoded_default_date(self, filename):
        src = (ROOT / "wb_analysis" / filename).read_text(encoding="utf-8")
        m = re.search(r'add_argument\("--date"[^\n]*default="20\d{2}-\d{2}-\d{2}"', src)
        assert m is None, f"{filename} 仍硬编码静态默认日期: {m.group(0)}"
