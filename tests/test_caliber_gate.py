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


class TestCaliberPropagation:
    """回退口径必须**传到报告层**，不能停在证据包。

    ★ 为什么补这一组（2026-10-26 实测）：采集侧已把指标基准日回退到 10-23，
      但 `_gen_meta` 的 `as_of` 取自草稿目录名（请求日 10-26）⇒ 512400.SS 的报告
      决策卡首行写着「数据基准日 2026-10-26」，而全部 MA/MACD/BOLL 都是 10-23 收盘值。
      读者只看决策卡必然误判口径 —— 与派生层那处已修的断层同源，只是高了一层。
    """

    def test_meta_inherits_rolled_back_date(self, tmp_path, monkeypatch):
        """证据包声明回退 ⇒ meta 的 indicator_as_of 必须等于回退目标。"""
        from wb_analysis import _gen_meta

        monkeypatch.setattr(_gen_meta, "ROOT", tmp_path)
        evdir = tmp_path / "wb_analysis" / "evidence"
        evdir.mkdir(parents=True)
        (evdir / "TEST_2026-10-26.md").write_text(
            "# 证据包：TEST · 基准日 2026-10-26（**盘中采集**）\n\n"
            "- 市场状态: A股市场 2026-10-26 **尚未收盘**（采集时点 09:55 CST）⇒ "
            "指标基准日自动回退至 **2026-10-23**（最后一个已收盘交易日）\n",
            encoding="utf-8")

        got = _gen_meta._caliber_from_evidence("TEST", "2026-10-26")
        assert got == {"indicator_as_of": "2026-10-23", "intraday": True}

    def test_meta_without_rollback_keeps_as_of(self, tmp_path, monkeypatch):
        """收盘后采集（无回退声明）⇒ indicator_as_of 与 as_of 相同。"""
        from wb_analysis import _gen_meta

        monkeypatch.setattr(_gen_meta, "ROOT", tmp_path)
        evdir = tmp_path / "wb_analysis" / "evidence"
        evdir.mkdir(parents=True)
        (evdir / "TEST_2026-10-23.md").write_text(
            "# 证据包：TEST · 基准日 2026-10-23\n\n"
            "- 市场状态: A股市场 2026-10-23 15:00 CST **已正常收盘**\n",
            encoding="utf-8")

        got = _gen_meta._caliber_from_evidence("TEST", "2026-10-23")
        assert got == {"indicator_as_of": "2026-10-23", "intraday": False}

    def test_meta_without_evidence_falls_back(self, tmp_path, monkeypatch):
        """没有证据包 ⇒ 不得报错，按 as_of 处理（历史草稿可能已封存）。"""
        from wb_analysis import _gen_meta

        monkeypatch.setattr(_gen_meta, "ROOT", tmp_path)
        got = _gen_meta._caliber_from_evidence("NOPE", "2026-10-26")
        assert got == {"indicator_as_of": "2026-10-26", "intraday": False}

    def test_decision_card_shows_both_dates(self):
        """请求日与指标基准日不同 ⇒ 决策卡必须同时显示，且点明盘中采集。"""
        from wb_analysis.assemble import _base_date_label

        label = _base_date_label({"as_of": "2026-10-26", "indicator_as_of": "2026-10-23"})
        assert "2026-10-26" in label
        assert "2026-10-23" in label
        assert "盘中采集" in label

    def test_decision_card_single_date_when_equal(self):
        from wb_analysis.assemble import _base_date_label

        assert _base_date_label(
            {"as_of": "2026-10-23", "indicator_as_of": "2026-10-23"}) == "2026-10-23"
        # 老草稿没有 indicator_as_of 字段时保持旧显示
        assert _base_date_label({"as_of": "2026-10-23"}) == "2026-10-23"
        assert _base_date_label({}) == "—"


class TestSteadyStateGate:
    """门禁在**稳态**下必须能给出 PASS，而不是永远 WARN。

    ★ 为什么补这一组（2026-10-26 用 100 个已封存审计包全量实测）：
      首版门禁只在**盘中**才有「采集时刻」可查，收盘后正常采集的包没有任何时刻字段
      ⇒ 69/100 个包只能 WARN。一条稳态下永远 WARN 的门禁等于没有门禁。
      另外发现 2 个 FAIL 是误判：`*.brief.md`（统一简报）被当成证据包解析，
      把正文日期读成了「日线末根」。
    """

    def test_collection_stamp_always_written(self):
        """非盘中路径也必须写入 `- 采集时点:`，否则门禁无从验证。"""
        from wb_analysis import _caliber_gate as g

        dec = g.CaliberDecision(
            requested_date="2026-10-26", effective_date="2026-10-26",
            is_intraday=False, note="", now_local=dt.datetime(2026, 10, 26, 15, 52))
        out = g.rewrite_header("# 证据包：X（A股ETF）· 基准日 2026-10-26\n\n"
                              "- 采集日期: 2026-10-26\n- 标的代码: X\n",
                              ticker="X", kind="A股ETF", dec=dec)
        assert "- 采集时点: 2026-10-26 15:52 CST" in out
        # 插在「采集日期」下一行，而不是文件末尾
        lines = out.split("\n")
        i = next(k for k, ln in enumerate(lines) if ln.startswith("- 采集日期:"))
        assert lines[i + 1].startswith("- 采集时点:")

    def test_collection_stamp_is_idempotent(self):
        from wb_analysis import _caliber_gate as g

        dec = g.CaliberDecision(
            requested_date="2026-10-26", effective_date="2026-10-26",
            is_intraday=False, note="", now_local=dt.datetime(2026, 10, 26, 15, 52))
        once = g.rewrite_header("- 采集日期: 2026-10-26\n", ticker="X", kind="A股ETF", dec=dec)
        twice = g.rewrite_header(once, ticker="X", kind="A股ETF", dec=dec)
        assert once == twice
        assert twice.count("- 采集时点:") == 1

    def test_post_close_with_stamp_passes(self, tmp_path):
        """收盘后采集（有时刻、末根==基准日）⇒ PASS，不得退化为 WARN。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26",
            lines=["- 采集日期: 2026-10-26", "- 采集时点: 2026-10-26 15:52 CST",
                   "- 市场状态: A股市场 2026-10-26 15:00 CST **已正常收盘**"],
            kline=[("2026-10-26", 2930389), ("2026-10-23", 4036819)])
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS"
        assert "已收盘" in rows[0]["detail"]

    def test_backfill_historical_date_is_not_failure(self, tmp_path):
        """补采历史日：今天 14:00 采三天前的 `--date` 合法，15:00 规则不适用。"""
        p = _write_evidence(
            tmp_path,
            title="# 证据包：512400.SS（A股ETF）· 基准日 2026-10-23",
            lines=["- 采集日期: 2026-10-23", "- 采集时点: 2026-10-26 14:00 CST",
                   "- 市场状态: A股市场 2026-10-23 15:00 CST **已正常收盘**"],
            kline=[("2026-10-23", 4036819), ("2026-10-22", 3741699)])
        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS", rows[0]
        assert "补采" in rows[0]["detail"]

    def test_brief_is_not_parsed_as_evidence(self, tmp_path):
        """`*.brief.md` 是统一简报，没有 kline 表，不得被当成证据包判定。"""
        p = _write_evidence(
            tmp_path,
            title="# 统一简报 · AVGO（Broadcom Inc.）· 基准日 2026-09-25",
            lines=["- 采集日期: 2026-09-25"],
            kline=None, name="AVGO_2026-09-25.brief.md")
        p.write_text(p.read_text(encoding="utf-8")
                     + "\n| 2026-09-23 | 1 | 2 | 3 | 4 | 5 |\n", encoding="utf-8")
        assert intraday_caliber_check([p]) == []

    def test_pick_main_evidence_excludes_derivatives(self):
        from wb_analysis._precheck import pick_main_evidence

        names = [
            "evidence/0700.HK_2026-10-16.hk.md",
            "evidence/0700.HK_2026-10-16.supplement.md",
            "evidence/0700.HK_2026-10-16.md",
            "evidence/0700.HK_2026-10-16.derived.md",
            "evidence/0700.HK_2026-10-16.gaps.json",
            "evidence/AVGO_2026-09-25.brief.md",
        ]
        assert pick_main_evidence(names) == ["evidence/0700.HK_2026-10-16.md"]


class TestRoundTrip:
    """采集侧写出的头部，必须能被交付侧的门禁读懂（两侧格式不能各自演化）。

    这两层是分开实现的（`_caliber_gate` 写、`_precheck` 读），最容易发生的漂移是
    「写的人改了措辞、读的人正则没跟上」——而症状是门禁**静默降级成 WARN**，
    不是报错。故用一次真实往返把它钉住。
    """

    def test_intraday_header_passes_gate(self, tmp_path):
        from wb_analysis import _caliber_gate as g

        dec = g.CaliberDecision(
            requested_date="2026-10-26", effective_date="2026-10-23",
            is_intraday=True,
            note="A股市场 2026-10-26 **尚未收盘**（采集时点 09:53 CST）⇒ "
                 "指标基准日自动回退至 **2026-10-23**（最后一个已收盘交易日）",
            now_local=dt.datetime(2026, 10, 26, 9, 53))
        rendered = (
            "# 证据包：512400.SS（A股ETF）· 基准日 2026-10-23\n\n"
            "- 采集日期: 2026-10-23\n"
            "- 市场状态: A股市场 2026-10-23 15:00 CST **已正常收盘**（所有指标均基于当日收盘价）\n"
            "\n## 1. 行情与价格结构\n\n```\n"
            "关键统计 (2026-10-23 已收盘):\n  - 收盘价: 1.487\n```\n\n"
            "| Date | Open | Close | High | Low | Volume |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| 2026-10-23 | 1.424 | 1.487 | 1.492 | 1.406 | 4036819 |\n"
            "| 2026-10-22 | 1.500 | 1.456 | 1.505 | 1.450 | 3741699 |\n"
        )
        out = g.rewrite_header(rendered, ticker="512400.SS", kind="A股ETF", dec=dec)
        p = tmp_path / "512400.SS_2026-10-26.md"
        p.write_text(out, encoding="utf-8")

        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS", rows[0]
        assert "指标基准 2026-10-23" in rows[0]["detail"]

    def test_post_close_header_passes_gate(self, tmp_path):
        from wb_analysis import _caliber_gate as g

        dec = g.CaliberDecision(
            requested_date="2026-10-26", effective_date="2026-10-26",
            is_intraday=False, note="",
            now_local=dt.datetime(2026, 10, 26, 15, 52))
        rendered = (
            "# 证据包：512400.SS（A股ETF）· 基准日 2026-10-26\n\n"
            "- 采集日期: 2026-10-26\n"
            "- 市场状态: A股市场 2026-10-26 15:00 CST **已正常收盘**（所有指标均基于当日收盘价）\n"
            "\n## 1. 行情与价格结构\n\n```\n"
            "关键统计 (2026-10-26 已收盘):\n  - 收盘价: 1.45\n```\n\n"
            "| Date | Open | Close | High | Low | Volume |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            "| 2026-10-26 | 1.478 | 1.45 | 1.478 | 1.433 | 2930389 |\n"
            "| 2026-10-23 | 1.424 | 1.487 | 1.492 | 1.406 | 4036819 |\n"
        )
        out = g.rewrite_header(rendered, ticker="512400.SS", kind="A股ETF", dec=dec)
        p = tmp_path / "512400.SS_2026-10-26.md"
        p.write_text(out, encoding="utf-8")

        rows = intraday_caliber_check([p])
        assert rows[0]["level"] == "PASS", rows[0]
