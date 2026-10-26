# lifecycle: test
"""`_caliber_gate` 与 `_precheck.intraday_caliber_check` 回归测试。

## 为什么测它

2026-10-26 在 A 股 ETF 上实测到一次**贯穿全部门禁的静默失败**：09:53 CST（开盘
23 分钟）以当日为基准日采集，`kline --end <当日>` 返回未收盘 bar（成交量仅为前一日的
20%），头部却硬写「15:00 CST **已正常收盘**」。于是 MA / MACD / RSI / BOLL / ATR
全部基于半根 bar 计算，而当时 **10 道交付门禁一道都没拦住**，全靠人工读头部发现。

修复分两层：`_caliber_gate`（采集侧回退基准日）+ `_precheck` 第 11 项（交付侧拦截）。
**这两层此前零测试覆盖** —— 与本次事故同构：防线存在，但没人发现它会失效。

本文件锁住三件事：
  ① `resolve()` 只在「基准日 == 当地今天 且 尚未收盘」时回退，且回退**跳周末**；
  ② `intraday_caliber_check()` 能识别事故原貌 —— 关键在于它**不能只查日期**：
     未收盘 bar 被当成当日 bar 后，「末根 == 基准日」照样成立，必须靠**量能**兜底；
  ③ 美股双口径（指标止于 T−1、现价用 T）是**设计**而非缺陷，不得误判为 FAIL。

## 反面用例是重点

`test_incident_reproduction_fails` 用事故当天的真实数字（末根 820,000 手 vs 前一日
4,036,819 手 = 20%）构造证据包，断言它必须 FAIL。若哪天有人把量能判据删掉，
这条测试会红 —— 这正是它存在的意义。
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wb_analysis import _caliber_gate  # noqa: E402
from wb_analysis._precheck import intraday_caliber_check  # noqa: E402


# ---------------------------------------------------------------------------
# 构造最小证据包
# ---------------------------------------------------------------------------

def _write_evidence(tmp_path: Path, *, title: str, lines: list[str],
                    kline: list[tuple[str, int]] | None = None,
                    name: str = "ev.md") -> Path:
    """写一个可被 `intraday_caliber_check` 解析的最小证据包。

    Args:
        title: 首行（含 `· 基准日 X` 或仅 `# 证据包：T`）
        lines: 头部字段行（`- 采集日期: ...` / `- 市场状态: ...` 等）
        kline: [(日期, 成交量)]，按**从新到旧**排列；会渲染成 §1 的 markdown 表
    """
    body = [title, ""] + lines + ["", "## 1. 行情与价格结构", "", "```"]
    if kline:
        body.append(f"关键统计 ({kline[0][0]} 已收盘):")
        body.append("  - 收盘价: 1.487")
    body.append("```")
    if kline:
        body += ["", "| Date | Open | Close | High | Low | Volume |",
                 "| --- | --- | --- | --- | --- | --- |"]
        for d, v in kline:
            body.append(f"| {d} | 1.424 | 1.487 | 1.492 | 1.406 | {v} |")
    p = tmp_path / name
    p.write_text("\n".join(body) + "\n", encoding="utf-8")
    return p


def _a_share_intraday(tmp_path: Path) -> Path:
    """A 股盘中采集的**正确**格式（基准日回退已生效）。"""
    return _write_evidence(
        tmp_path,
        title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26（**盘中采集**）",
        lines=[
            "- 采集日期: 2026-10-26（盘中 09:53 CST 采集；指标基准日回退至 2026-10-23）",
            "- 市场状态: A股市场 2026-10-26 **尚未收盘**（采集时点 09:53 CST）⇒ "
            "指标基准日自动回退至 **2026-10-23**（最后一个已收盘交易日）",
        ],
        kline=[("2026-10-23", 4036819), ("2026-10-22", 3741699)],
    )


# ---------------------------------------------------------------------------
# ① resolve()：回退判据
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestResolveRollback:
    """`resolve()` 只在「基准日 == 今天 且 未收盘」时回退，并跳周末。"""

    def _freeze(self, monkeypatch, when: dt.datetime):
        monkeypatch.setattr(_caliber_gate._clock, "now", lambda tz=None: when)

    def test_historical_date_never_rolls_back(self, monkeypatch):
        """复盘历史日期时不回退 —— 那天的 bar 早已收盘。"""
        self._freeze(monkeypatch, dt.datetime(2026, 10, 26, 9, 53, tzinfo=_caliber_gate._clock.CN_TZ))
        dec = _caliber_gate.resolve("2026-10-20", market="A")
        assert dec.is_intraday is False
        assert dec.effective_date == dec.requested_date == "2026-10-20"
        assert dec.note == ""

    def test_intraday_rolls_back_to_previous_session(self, monkeypatch):
        """周一盘中 ⇒ 回退到上周五（必须跳周末）。"""
        self._freeze(monkeypatch, dt.datetime(2026, 10, 26, 9, 53, tzinfo=_caliber_gate._clock.CN_TZ))
        dec = _caliber_gate.resolve("2026-10-26", market="A")
        assert dec.is_intraday is True
        assert dec.requested_date == "2026-10-26"
        assert dec.effective_date == "2026-10-23"      # 周五，不是周日
        assert dec.rolled_back is True
        assert "尚未收盘" in dec.note and "回退" in dec.note

    def test_after_close_does_not_roll_back(self, monkeypatch):
        """15:00 之后采集当日 ⇒ 已收盘，不回退。"""
        self._freeze(monkeypatch, dt.datetime(2026, 10, 26, 15, 30, tzinfo=_caliber_gate._clock.CN_TZ))
        dec = _caliber_gate.resolve("2026-10-26", market="A")
        assert dec.is_intraday is False
        assert dec.effective_date == "2026-10-26"

    def test_boundary_at_close_hour_is_not_intraday(self, monkeypatch):
        """恰好 15:00 ⇒ 视为已收盘（边界取「不早于」）。"""
        self._freeze(monkeypatch, dt.datetime(2026, 10, 26, 15, 0, tzinfo=_caliber_gate._clock.CN_TZ))
        dec = _caliber_gate.resolve("2026-10-26", market="A")
        assert dec.is_intraday is False

    def test_news_asof_uses_requested_date_when_intraday(self, monkeypatch):
        """盘中新闻截断日必须是**请求日**，否则 40 条会被 as-of 全剔光。"""
        self._freeze(monkeypatch, dt.datetime(2026, 10, 26, 9, 53, tzinfo=_caliber_gate._clock.CN_TZ))
        dec = _caliber_gate.resolve("2026-10-26", market="A")
        assert _caliber_gate.news_asof(dec) == "2026-10-26"
        # 非盘中返回 None ⇒ 调用方沿用基准日
        assert _caliber_gate.news_asof(
            _caliber_gate.resolve("2026-10-20", market="A")) is None


# ---------------------------------------------------------------------------
# ② intraday_caliber_check()：第 11 项门禁
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestIntradayCaliberCheck:
    """门禁必须能识别事故原貌，且不得误伤正常格式。"""

    def test_correct_intraday_format_passes(self, tmp_path):
        rows = intraday_caliber_check([_a_share_intraday(tmp_path)])
        assert len(rows) == 1
        assert rows[0]["level"] == "PASS"

    def test_incident_reproduction_fails(self, tmp_path):
        """**核心反面用例**：复刻 2026-10-26 事故原貌，必须 FAIL。

        事故特征：头部声明「已正常收盘」、无采集时刻、末根 bar == 基准日
        （未收盘 bar 被当成当日 bar，日期上完全自洽）⇒ 只能靠量能抓。
        真实数字：末根 820,000 手，前一日 4,036,819 手 = 20%。
        """
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26",
            lines=[
                "- 采集日期: 2026-10-26",
                "- 市场状态: A股市场 2026-10-26 15:00 CST **已正常收盘**"
                "（所有指标均基于当日收盘价）",
            ],
            kline=[("2026-10-26", 820000), ("2026-10-23", 4036819)],
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "FAIL"
        assert "20%" in rows[0]["detail"] or "成交量" in rows[0]["detail"]

    def test_claims_closed_but_collected_before_close_fails(self, tmp_path):
        """声明「已收盘」但采集时刻 09:55 ⇒ 自相矛盾，FAIL。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26",
            lines=[
                "- 采集日期: 2026-10-26（09:55 CST 采集）",
                "- 市场状态: A股市场 2026-10-26 15:00 CST **已正常收盘**"
                "（所有指标均基于当日收盘价）",
            ],
            kline=[("2026-10-26", 4036819), ("2026-10-23", 3741699)],
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "FAIL"
        assert "09:55" in rows[0]["detail"]

    def test_intraday_without_rollback_statement_fails(self, tmp_path):
        """声明盘中采集却无「指标基准日回退至 Y」⇒ 回退没生效，FAIL。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26（**盘中采集**）",
            lines=["- 采集日期: 2026-10-26（盘中 09:53 CST 采集）"],
            kline=[("2026-10-23", 4036819), ("2026-10-22", 3741699)],
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "FAIL"
        assert "回退" in rows[0]["detail"]

    def test_last_bar_mismatch_with_declared_rollback_fails(self, tmp_path):
        """声明回退到 Y，但日线末根不是 Y ⇒ 指标基准与实际数据不一致，FAIL。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26（**盘中采集**）",
            lines=[
                "- 采集日期: 2026-10-26（盘中 09:53 CST 采集；指标基准日回退至 2026-10-23）",
                "- 市场状态: A股市场 2026-10-26 **尚未收盘** ⇒ 指标基准日自动回退至 "
                "**2026-10-23**（最后一个已收盘交易日）",
            ],
            kline=[("2026-10-22", 3741699), ("2026-10-21", 3000000)],   # 末根不是 10-23
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "FAIL"
        assert "2026-10-22" in rows[0]["detail"]

    def test_us_dual_caliber_is_not_a_failure(self, tmp_path):
        """美股双口径（指标止于 T−1、现价用 T）是**设计**，不得判 FAIL。

        判据用格式特征 `last_bar_date:`（只在美股采集器输出里出现），
        而不是「双口径 / T−1」这类词 —— 那些词写在**简报**里，证据包头部通常没有。
        """
        p = _write_evidence(
            tmp_path,
            title="# 证据包：SOFI",
            lines=[
                "- 采集日期: 2026-10-25",
                "- 说明: 本文件不含任何 LLM 输出，纯原始证据。",
                "  - last_bar_date: 2026-10-23",
            ],
            kline=None,
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS"
        assert "双口径" in rows[0]["detail"]

    def test_missing_collection_time_is_warn_not_pass(self, tmp_path):
        """无法判定时必须报 WARN —— 「不知道」不等于「通过」。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-23",
            lines=[
                "- 采集日期: 2026-10-23",     # 无时刻
                "- 市场状态: A股市场 2026-10-23 15:00 CST **已正常收盘**"
                "（所有指标均基于当日收盘价）",
            ],
            kline=[("2026-10-23", 4036819), ("2026-10-22", 3741699)],
        )
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "WARN"
        assert "未记录采集时刻" in rows[0]["detail"]

    def test_unparseable_evidence_is_warn(self, tmp_path):
        """解析不出基准日 ⇒ WARN，不得静默当作通过。"""
        p = tmp_path / "garbage.md"
        p.write_text("# 无关内容\n\n随便写点什么\n", encoding="utf-8")
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "WARN"
