# created: 2026-12-23
# usage: ./.venv/Scripts/python.exe -m pytest tests/test_wb_derive_etf_pure.py -q
"""`_derive_a_etf.py` 拆分出的纯函数与 build 集成离线回归测试。"""
from __future__ import annotations

import math
import statistics

import pytest

from wb_analysis import _derive_a_etf as de


def _klines_table(rows: list[tuple[str, float]]) -> str:
    lines = ["| date | last | high | low |", "|---|---|---|---|"]
    for date, close in rows:
        lines.append(f"| {date} | {close} | {close + 1} | {close - 1} |")
    return "\n".join(lines)


@pytest.mark.unit
class TestCaliberAndExtraction:
    def test_inherit_caliber_intraday_and_normal(self):
        text = "# x\n- 指标基准日回退至 **2026-12-17**\n**盘中采集**\n"
        calib, warn = de.inherit_caliber(text, "2026-12-18")
        assert "盘中采集" in calib and "2026-12-17" in calib
        assert "不含** 2026-12-18 盘中数据" in warn
        assert de.inherit_caliber("plain", "2026-12-18") == ("基准日 2026-12-18", "")

    def test_extract_kline_series_reverses_to_ascending(self):
        text = _klines_table([("2026-11-28", 102), ("2026-11-27", 101), ("2026-11-26", 100)])
        closes, highs, lows, dates = de.extract_kline_series(de.parse_tables(text))
        assert closes == [100.0, 101.0, 102.0]
        assert highs == [101.0, 102.0, 103.0]
        assert lows == [99.0, 100.0, 101.0]
        assert dates == ["2026-11-26", "2026-11-27", "2026-11-28"]


@pytest.mark.unit
class TestMaAnalysis:
    def test_false_fixed_window_detected_with_all_window(self):
        # len=8 ≥ 窗口 5 且 < 2×窗口，声称值等于全窗口均值、但与最近 5 根均值不符
        closes = [100.0 + i for i in range(8)]
        claim = statistics.fmean(closes)  # 103.5；最近 5 根均值为 105.0
        tech = {"MA_5": f"{claim:.6f}"}
        ma, flagged, lines = de.analyze_ma_windows(tech, closes)
        assert "MA_5" in flagged
        assert "上市以来累加均值冒充固定窗口" in "\n".join(lines)
        assert ma["MA_5"] == claim

    def test_window_larger_than_closes_is_arithmetically_impossible(self):
        tech = {"MA_60": "1.23"}
        ma, flagged, lines = de.analyze_ma_windows(tech, [1.0, 1.1, 1.2])
        assert flagged == ["MA_60"]
        assert "算术上不可能" in "\n".join(lines)
        assert ma["MA_60"] == 1.23

    def test_missing_ma_fields_reported_not_silent(self):
        _, flagged, lines = de.analyze_ma_windows({}, [1.0] * 10)
        assert flagged == []
        assert "MA_5 (5): 证据包未取到该字段" in "\n".join(lines)


@pytest.mark.unit
class TestSectionBuilders:
    def test_position_lines_bollinger_percent_b_and_bandwidth(self):
        tech = {"上轨": "130", "中轨": "110", "下轨": "90"}
        text = "\n".join(de.build_position_lines(110.0, tech, {}, []))
        assert "%B（带内位置, 0=下轨 100=上轨）: 50.000%" in text
        assert "带宽（占中轨）: 36.364%" in text
        assert "距下轨: +22.222%" in text

    def test_volatility_uses_explicit_quote_close_not_last_kline(self):
        closes = [100.0 + i for i in range(20)]
        highs = [c + 1 for c in closes]
        lows = [c - 1 for c in closes]
        lines, hv = de.build_volatility_lines(closes, highs, lows, close=200.0)
        assert hv is None  # 20 根 → 不足 21 根算 HV20
        # ATR 代理=2，分母必须用显式 quote close=200（1.000%），不得用 K 线末根 119
        assert any("现价 1.000%" in line for line in lines)
        assert not any("现价 1.681%" in line for line in lines)

    def test_volatility_hv20_from_21_plus_closes(self):
        closes = [100.0 * (1.01 ** i) for i in range(25)]
        highs = [c + 1 for c in closes]
        lows = [c - 1 for c in closes]
        lines, hv = de.build_volatility_lines(closes, highs, lows, close=closes[-1])
        assert hv is not None
        expected = math.sqrt(252) * statistics.stdev(
            [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))][-20:]
        ) * 100
        assert hv == pytest.approx(expected)
        assert any("HV20:" in line for line in lines)

    def test_returns_drawdown_and_quote_crosscheck(self):
        closes = [10.0, 12.0, 8.0, 11.0, 13.0, 14.0]
        dates = [f"2026-11-{i:02d}" for i in range(22, 28)]
        lines = de.build_returns_lines(closes, dates, {"涨跌幅_5日": "40.0"})
        text = "\n".join(lines)
        assert "近   5 日:  +40.000%" in text
        assert "quote=+40%  一致" in text
        assert "全窗口最大回撤: -33.333%" in text

        mismatch = de.build_returns_lines(closes, dates, {"涨跌幅_5日": "30.0"})
        assert "**不一致**" in "\n".join(mismatch)

    def test_chip_and_key_levels_and_caliber_lines(self):
        chip = {"筹码平均成本": "1.410", "获利盘比例": "68.2%",
                "70% 筹码集中度": "10.0%", "90% 筹码集中度": "20.0%"}
        chip_text = "\n".join(de.build_chip_lines(chip, 1.5))
        assert "68.200%" in chip_text
        assert "70%/90% 集中度: 10.000% / 20.000%" in chip_text

        closes = [100.0 + i for i in range(30)]
        text = "\n".join(de.build_key_levels_lines(
            closes, [c + 1 for c in closes], [c - 1 for c in closes],
            [f"2026-11-{i:02d}" for i in range(1, 31)], closes[-1]))
        assert "⚠ 52 周高低未计算" in text
        assert "近 20 日收盘 低/高" in text

        cal = "\n".join(de.build_caliber_lines(["MA_60"]))
        assert "命中 MA_60（禁用）" in cal
        assert "换手率" in cal


@pytest.mark.unit
class TestBuildWritesBothCopies:
    def test_build_creates_draft_and_evidence_copy(self, tmp_path, monkeypatch):
        wb = tmp_path / "wb_analysis"
        ev = wb / "evidence"
        drafts = wb / "drafts"
        ev.mkdir(parents=True)
        drafts.mkdir(parents=True)
        klines = _klines_table([("2026-11-28", 102), ("2026-11-27", 101), ("2026-11-26", 100)])
        md = (
            f"# 证据包：TETF\n\n## 1\n\n```\n收盘价: 102\n```\n\n"
            "## 2\n\n```\nMA_5: 101\nRSI_6: 75.0\n```\n\n"
            f"## K线\n{klines}\n"
        )
        (ev / "TETF_2026-11-28.md").write_text(md, encoding="utf-8")
        monkeypatch.setattr(de, "ROOT", tmp_path)
        monkeypatch.setattr(de, "EV", ev)
        monkeypatch.setattr(de, "DRAFTS", drafts)
        rc = de.build("TETF", "2026-11-28")
        assert rc == 0
        draft_file = drafts / "TETF_2026-11-28" / "0_derived.md"
        ev_file = ev / "TETF_2026-11-28.derived.md"
        assert draft_file.exists() and ev_file.exists()
        assert draft_file.read_text(encoding="utf-8") == ev_file.read_text(encoding="utf-8")
        content = draft_file.read_text(encoding="utf-8")
        assert "A. K 线基础与解析自检" in content
        assert "B. 铁律 24 自检" in content
        assert "H. 口径与不可用项" in content

    def test_build_missing_evidence_returns_1(self, tmp_path, monkeypatch):
        monkeypatch.setattr(de, "ROOT", tmp_path)
        monkeypatch.setattr(de, "EV", tmp_path)
        assert de.build("NOPE", "2026-11-28") == 1
