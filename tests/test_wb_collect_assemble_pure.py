"""wb_analysis 核心模块（collect / assemble / _derive_stock）纯函数的离线单元测试。

针对无需联网的核心数据清洗、快照自洽校验、未收盘 bar 判定与报告树组装逻辑建立回归覆盖。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from wb_analysis import _clock, _derive_stock, assemble, collect


@pytest.mark.unit
class TestCollectPureFunctions:
    """wb_analysis/collect.py 纯函数测试（零网络）。"""

    def test_compact_series_sorts_descending_and_keeps_top_n(self, monkeypatch):
        # 固定时钟为已收盘时点，验证无论输入升序还是降序，均按日期降序保留最新 keep 条
        monkeypatch.setattr(
            _clock,
            "now",
            lambda tz=_clock.MARKET_TZ: dt.datetime(2026, 10, 22, 18, 0, tzinfo=_clock.MARKET_TZ),
        )
        raw = (
            "## close_50_sma values\n"
            "2026-10-18: 100.0\n"
            "2026-10-22: 104.0\n"
            "2026-10-20: 102.0\n"
            "2026-10-21: 103.0\n"
            "Tail explanation line\n"
        )
        out = collect._compact_series(raw, keep=3)
        lines = out.splitlines()
        assert lines == [
            "2026-10-22: 104.0",
            "2026-10-21: 103.0",
            "2026-10-20: 102.0",
        ]

    def test_compact_series_drops_unclosed_intraday_bar(self, monkeypatch):
        # 盘中 11:00 ET：末根日期 == 美东今日 ⇒ 自动剔除并附带提示
        monkeypatch.setattr(
            _clock,
            "now",
            lambda tz=_clock.MARKET_TZ: dt.datetime(2026, 10, 22, 11, 0, tzinfo=_clock.MARKET_TZ),
        )
        raw = "2026-10-22: 52.30\n2026-10-21: 44.02\n2026-10-20: 43.10\n"
        out = collect._compact_series(raw, keep=2)
        assert "2026-10-22: 52.30" not in out
        assert "2026-10-21: 44.02" in out
        assert "已剔除未收盘 bar（2026-10-22" in out

    def test_session_in_progress_respects_1600_boundary(self, monkeypatch):
        monkeypatch.setattr(
            _clock,
            "now",
            lambda tz=_clock.MARKET_TZ: dt.datetime(2026, 10, 22, 15, 59, tzinfo=_clock.MARKET_TZ),
        )
        assert collect._session_in_progress("2026-10-22") is True
        assert collect._session_in_progress("2026-10-21") is False

        monkeypatch.setattr(
            _clock,
            "now",
            lambda tz=_clock.MARKET_TZ: dt.datetime(2026, 10, 22, 16, 0, tzinfo=_clock.MARKET_TZ),
        )
        assert collect._session_in_progress("2026-10-22") is False

    def test_trading_day_lag_counts_sessions_not_calendar_days(self):
        """周五→周一 是 1 个交易日，不是 3 个日历日（2026-11-16 事故）。"""
        idx = [
            dt.datetime(2026, 11, 12),
            dt.datetime(2026, 11, 13),
            dt.datetime(2026, 11, 16),   # 当日未收盘 bar 仍在原始索引里
        ]
        assert collect._trading_day_lag(idx, "2026-11-13", "2026-11-16") == 1
        assert collect._trading_day_lag(idx, "2026-11-12", "2026-11-16") == 2

    def test_trading_day_lag_counts_holiday_gap_from_actual_index(self):
        # 11-16 有交易、11-17 是目标日 ⇒ 从 11-13 起算隔 2 个交易日
        idx = [dt.datetime(2026, 11, 13), dt.datetime(2026, 11, 16), dt.datetime(2026, 11, 17)]
        assert collect._trading_day_lag(idx, "2026-11-13", "2026-11-17") == 2
        # 目标日与日线末日相同/更早 ⇒ 0（§13 的 newer 文案此时不会出现）
        assert collect._trading_day_lag(idx, "2026-11-13", "2026-11-13") == 0
        assert collect._trading_day_lag(idx, "2026-11-16", "2026-11-13") == 0

    def test_trading_day_lag_tolerates_string_index(self):
        idx = ["2026-11-12", "2026-11-13", "2026-11-16"]
        assert collect._trading_day_lag(idx, "2026-11-12", "2026-11-16") == 2

    def test_fundamentals_sanity_flags_currency_mismatch_and_de_unit(self):
        snap = (
            "Currency: USD\n"
            "Financial Currency: KRW\n"
            "Debt to Equity: 18.859\n"
            "PE Ratio (TTM): 20.0\n"
            "EPS (TTM): 5.0\n"
        )
        warn = collect._fundamentals_sanity(snap)
        assert "币种不一致" in warn
        assert "单位陷阱" in warn
        assert "隐含股价校验：PE(TTM) 20.0 × EPS(TTM) 5.0 = 100.00" in warn

    def test_compact_statement_prioritizes_key_rows_and_declares_truncation(self):
        rows = ["# Income Statement", ""] + [f"Row_{i},100,90" for i in range(15)]
        raw = "\n".join(rows)
        out = collect._compact_statement(raw, "income", max_rows=5)
        assert "[TRUNCATED: 本节另有 10 行未显示" in out

    def test_compact_macro_keeps_most_recent_observations(self):
        header = "# CPI\n**Latest:** 300.5\n| Date | Value |\n|---|---|\n"
        body = "\n".join(f"| 2026-01-{i:02d} | {100 + i} |" for i in range(1, 11))
        out = collect._compact_macro(header + body, keep_obs=3)
        assert "2026-01-10" in out
        assert "2026-01-01" not in out
        assert "省略较早的 7 行" in out


@pytest.mark.unit
class TestAssembleAndDeriveStockPure:
    """wb_analysis/assemble.py 与 _derive_stock.py 纯函数测试。"""

    def test_safe_component_sanitizes_ticker(self):
        assert assemble._safe_component("BRK/B") == "BRK_B"
        assert assemble._safe_component("   ") == "UNKNOWN"

    def test_load_from_dir_strict_requires_meta_json(self, tmp_path):
        with pytest.raises(assemble.MetaMissingError, match=r"缺少 meta\.json"):
            assemble.load_from_dir(tmp_path, strict=True)

    def test_load_from_dir_reads_valid_draft_dir(self, tmp_path):
        (tmp_path / "1_analysts").mkdir()
        (tmp_path / "1_analysts" / "market.md").write_text("# Market\nOK", encoding="utf-8")
        meta = {
            "ticker": "NVDA",
            "as_of": "2026-10-22",
            "ratings": {
                "research_manager": "Buy",
                "trader_action": "Buy",
                "portfolio_manager": "Buy",
            },
        }
        (tmp_path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        data = assemble.load_from_dir(tmp_path, strict=True)
        assert data["ticker"] == "NVDA"
        assert data["analysts"]["market"] == "# Market\nOK"

    def test_derive_stock_parse_bars_extracts_ohlcv_tuples(self):
        md = (
            "Header text\n"
            "2026-10-21  100.00  105.00   99.50  104.25  1234567\n"
            "2026-10-22  104.50  108.00  103.00  107.50  2345678\n"
        )
        bars = _derive_stock.parse_bars(md)
        assert len(bars) == 2
        assert bars[1] == ("2026-10-22", 104.5, 108.0, 103.0, 107.5, 2345678)


class TestSnapshotConsistencyLayout:
    """§3 版式双边回归（2026-10-24）：标题与围栏之间的引用块不得令检测静默失效。

    旧正则要求围栏紧跟标题；collect.py 加入「口径提示」引用块后，快照解析返回空，
    币种/forward 两项检测全部静默失效（铁律 32：「检测器看着在工作，其实什么也没检」）。
    """

    @staticmethod
    def _write_evidence(tmp_path, snapshot_body, with_blockquote=True):
        ev = tmp_path / "TST_2026-10-24.md"
        note = "\n> **口径提示**：引用块版式回归。\n" if with_blockquote else ""
        ev.write_text(
            "## 1. 行情与价格结构\n\n```\nlatest_close: 100.0\n```\n\n"
            "## 3. 基本面快照\n" + note + "\n```\n" + snapshot_body + "\n```\n",
            encoding="utf-8",
        )
        return ev

    def test_currency_and_forward_flagged_with_blockquote_layout(self, tmp_path):
        from wb_analysis import _verify_snapshot_consistency as vsc

        ev = self._write_evidence(
            tmp_path,
            "Currency: USD\nFinancial Currency: KRW\nEPS (TTM): 10.0\nForward EPS: 20.0\n",
        )
        labels = {f["label"] for f in vsc.check("TST", "2026-10-24", ev_path=ev)}
        assert "currency_mismatch" in labels
        assert "forward_eps" in labels

    def test_clean_snapshot_not_flagged_with_blockquote_layout(self, tmp_path):
        from wb_analysis import _verify_snapshot_consistency as vsc

        ev = self._write_evidence(
            tmp_path,
            "Currency: USD\nFinancial Currency: USD\nEPS (TTM): 10.0\nForward EPS: 11.0\n",
        )
        assert vsc.check("TST", "2026-10-24", ev_path=ev) == []

    def test_legacy_layout_without_blockquote_still_parses(self, tmp_path):
        from wb_analysis import _verify_snapshot_consistency as vsc

        ev = self._write_evidence(
            tmp_path,
            "Currency: USD\nFinancial Currency: KRW\n",
            with_blockquote=False,
        )
        labels = {f["label"] for f in vsc.check("TST", "2026-10-24", ev_path=ev)}
        assert "currency_mismatch" in labels


@pytest.mark.unit
class TestCodeRevision:
    """渲染时把代码版本写进 RUN.json（2026-10-24 新增）。

    动机：`_source.zip` 存了草稿与证据但**不存代码**，而代码行为直接决定报告里的数字
    （`_price` 用 `re.match` 还是 `re.search`，决定决策卡目标价是 1.5272 还是「—」）。
    没有这条绑定，「这棵树是哪版代码跑的」只能靠时间戳猜。
    """

    def test_shape_and_types(self):
        from wb_analysis.assemble import code_revision

        rev = code_revision()
        # ★ 2026-10-30：新增 `dirty_untracked`。原实现把未跟踪文件也算进 dirty，
        #   于是根目录一个与本流水线无关的脚本（实测 deploy_cloud.sh）就让每份报告
        #   标成 dirty=True，而 dirty 的本意是「代码改了一半」。现在两者分开：
        #   `dirty` 只反映**已跟踪文件**的改动，`dirty_untracked` 是未跟踪文件计数。
        assert set(rev) == {"commit", "dirty", "branch", "dirty_untracked"}
        if rev["commit"] is not None:          # 非 git 环境（如源码包）允许全 None
            assert 7 <= len(rev["commit"]) <= 40
            assert isinstance(rev["dirty"], bool)
            assert isinstance(rev["dirty_untracked"], int)

    def test_non_git_dir_returns_none_not_raise(self, tmp_path, monkeypatch):
        from wb_analysis import assemble

        monkeypatch.setattr(assemble, "PROJECT_ROOT", tmp_path)
        assert assemble.code_revision() == {"commit": None, "dirty": None, "branch": None}

    def test_dirty_flag_reflects_worktree(self, tmp_path, monkeypatch):
        """未提交改动必须被标成 dirty —— 否则「改了一半的代码跑出正式报告」无法识别。"""
        from wb_analysis import assemble

        repo = tmp_path / "r"
        (repo / ".git").mkdir(parents=True)
        # 用真实 git 初始化，避免伪造 .git 造成误判
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=str(repo), check=False)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=str(repo), check=False)
        subprocess.run(["git", "config", "user.name", "t"], cwd=str(repo), check=False)
        (repo / "a.txt").write_text("1", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=False)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(repo), check=False)
        monkeypatch.setattr(assemble, "PROJECT_ROOT", repo)
        clean = assemble.code_revision()
        if clean["commit"] is None:            # git 不可用则跳过
            pytest.skip("git 不可用")
        assert clean["dirty"] is False
        (repo / "a.txt").write_text("2", encoding="utf-8")
        assert assemble.code_revision()["dirty"] is True


@pytest.mark.unit
class TestSealReadsCodeRevision:
    """封存环节要能读出 RUN.json 里的代码版本（dirty 时出声）。"""

    def test_reads_code_block(self, tmp_path):
        from wb_analysis._seal_run import _run_code

        (tmp_path / "RUN.json").write_text(
            '{"code": {"commit": "abc1234", "dirty": true, "branch": "main"}}', encoding="utf-8"
        )
        assert _run_code(tmp_path)["commit"] == "abc1234"

    def test_missing_or_broken_returns_none(self, tmp_path):
        from wb_analysis._seal_run import _run_code

        assert _run_code(tmp_path) is None                    # 文件不存在
        (tmp_path / "RUN.json").write_text("{not json", encoding="utf-8")
        assert _run_code(tmp_path) is None                    # 损坏
        (tmp_path / "RUN.json").write_text('{"ticker": "X"}', encoding="utf-8")
        assert _run_code(tmp_path) is None                    # 旧树没有 code 字段


@pytest.mark.unit
class TestReportHtmlNavigation:
    """HTML 报告渲染器的锚点一致性与吸顶侧栏/定位防退化回归。"""

    def test_nav_anchors_match_unique_targets_and_sticky_sidebar(self):
        import re

        from wb_analysis._report_html import render_html_report

        sample = {
            "ticker": "NFLX",
            "as_of": "2026-11-12",
            "ratings": {"portfolio_manager": "Hold", "trader_action": "Hold", "research_manager": "Hold"},
            "analysts": {"market": "# M\nbody", "sentiment": "S", "news": "N", "fundamentals": "F"},
            "research": {"bull": "Bu", "bear": "Be", "manager": "RM"},
            "trading": {"trader": "Tr"},
            "risk": {"aggressive": "Ag", "conservative": "Co", "neutral": "Ne", "portfolio_manager": "PM"},
        }
        doc = render_html_report(sample)
        hrefs = re.findall(r'href="#([^"]+)"', doc)
        ids = re.findall(r'\bid="([^"]+)"', doc)
        assert len(ids) == len(set(ids))
        missing = [h for h in hrefs if h not in ids]
        assert missing == []
        for expected in ("top", "group-1", "group-4", "sec-1-1", "sec-1-4", "sec-4-4"):
            assert expected in ids
        assert "position: sticky;" in doc
        assert "scroll-margin-top:" in doc
        assert ":target" in doc
        assert "default-src 'none'" in doc


@pytest.mark.unit
class TestSecFilingsAndFullStatements:
    """§4 全量报表（无静默截断）与 SEC EDGAR 8-K/10-Q 解析纯函数测试（零网络）。"""

    def test_compact_statement_full_mode_keeps_all_rows_without_truncation(self):
        rows = ["# Income Statement", ""] + [f"Row_{i},{i}" for i in range(50)]
        raw = "\n".join(rows)
        out = collect._compact_statement(raw, "income", max_rows=None)
        assert "Row_49,49" in out
        assert "TRUNCATED" not in out

    def test_html_to_clean_markdown_preserves_words_and_merges_currency_pct(self):
        from wb_analysis._sec_filings import html_to_clean_markdown

        raw = (
            "<style>.x{color:red}</style>"
            "<div><span>CORP</span><span>ORATION</span></div>"
            "<table><tr><td>Revenue</td><td>$</td><td>115.8</td><td>74.8</td><td>%</td></tr></table>"
        )
        out = html_to_clean_markdown(raw)
        assert "color:red" not in out
        assert "CORPORATION" in out
        assert "| Revenue | $115.8 | 74.8% |" in out

    def test_select_recent_filings_respects_as_of_and_detects_unfiled_10q(self):
        from wb_analysis._sec_filings import select_recent_filings

        sub = {
            "filings": {
                "recent": {
                    "form": ["8-K", "8-K", "10-Q", "8-K"],
                    "filingDate": ["2026-11-25", "2026-11-17", "2026-08-26", "2026-11-12"],
                    "reportDate": ["2026-11-25", "2026-11-17", "2026-07-26", "2026-11-11"],
                    "items": ["8.01", "2.02,9.01", "", "5.02,9.01"],
                    "accessionNumber": ["acc-fut", "acc-202", "acc-10q", "acc-502"],
                    "primaryDocument": ["fut.htm", "pr.htm", "q2.htm", "ceo.htm"],
                    "primaryDocDescription": ["8-K", "8-K", "10-Q", "8-K"],
                }
            }
        }
        sel = select_recent_filings(sub, "2026-11-17")
        accs = [r["accessionNumber"] for r in sel["recent_list"]]
        assert "acc-fut" not in accs
        assert sel["latest_8k_202"]["accessionNumber"] == "acc-202"
        assert sel["recent_8k_502"]["accessionNumber"] == "acc-502"
        assert sel["has_unfiled_10q"] is True

    def test_parse_index_exhibits_filters_to_8k_and_ex99(self):
        from wb_analysis._sec_filings import parse_index_exhibits

        idx = (
            "<table>"
            "<tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th></tr>"
            "<tr><td>1</td><td>8-K</td><td>nvda.htm iXBRL</td><td>8-K</td></tr>"
            "<tr><td>2</td><td>EX-99.1</td><td>q3pr.htm</td><td>EX-99.1</td></tr>"
            "<tr><td>3</td><td>LOGO</td><td>logo.jpg</td><td>GRAPHIC</td></tr>"
            "<tr><td>4</td><td>XBRL</td><td>nvda.xsd</td><td>EX-101.SCH</td></tr>"
            "</table>"
        )
        ex = parse_index_exhibits(idx)
        assert [x["doc"] for x in ex] == ["nvda.htm", "q3pr.htm"]

    def test_parse_filing_summary_reports_picks_statements_only(self):
        from wb_analysis._sec_filings import parse_filing_summary_reports

        xml = (
            "<FilingSummary><MyReports>"
            "<Report><MenuCategory>Cover</MenuCategory><ShortName>Cover</ShortName><HtmlFileName>R1.htm</HtmlFileName></Report>"
            "<Report><MenuCategory>Statements</MenuCategory><ShortName>Statements of Income</ShortName><HtmlFileName>R2.htm</HtmlFileName></Report>"
            "<Report><MenuCategory>Statements</MenuCategory><ShortName>Equity (Parenthetical)</ShortName><HtmlFileName>R6.htm</HtmlFileName></Report>"
            "<Report><MenuCategory>Notes</MenuCategory><ShortName>Policies</ShortName><HtmlFileName>R8.htm</HtmlFileName></Report>"
            "</MyReports></FilingSummary>"
        )
        assert parse_filing_summary_reports(xml) == [("Statements of Income", "R2.htm")]


@pytest.mark.unit
class TestShortIpoUnclosedBarDrop:
    """新股 K 线不足 21 根时仍须按「时点优先」剔除盘中未收盘 bar（2026-12-01 ANT 事故）。"""

    def test_drops_in_session_bar_when_len_below_21(self, monkeypatch):
        import pandas as pd

        from wb_analysis import collect

        df = pd.DataFrame({
            "Date": [f"2026-11-{d:02d}" for d in (19, 20, 23, 24, 25, 27, 30)] + ["2026-12-01"],
            "Open": [100.0] * 8,
            "High": [110.0] * 8,
            "Low": [90.0] * 8,
            "Close": [97.17, 88.91, 87.64, 81.91, 82.79, 91.88, 106.45, 110.33],
            "Volume": [8e8, 4e8, 2.5e8, 3.1e8, 2.9e8, 1.4e8, 3.8e8, 1.2e8],
        })
        monkeypatch.setattr(collect, "_session_in_progress", lambda d, t: str(d) == "2026-12-01")
        cleaned, note, info = collect._drop_unclosed_bar_if_needed(df, "ANT")
        assert len(cleaned) == 7
        assert cleaned["Date"].iloc[-1] == "2026-11-30"
        assert info["unclosed_bar_dropped"] is True
        assert info["unclosed_bar_date"] == "2026-12-01"
        assert "前 7 日均量" in note

    def test_negative_net_income_does_not_emit_sign_flipped_ocf_ratio(self, tmp_path, capsys):
        from wb_analysis import _derive_stock as ds

        md = (
            "# 证据包：ANT\n\n## 1. 行情与价格结构\n\n```\n关键统计:\n"
            "  - latest_close: 106.45\n  - bars: 7\n  - last_bar_date: 2026-11-30\n```\n\n"
            "## 4.1 利润表（年度）\n\n```\n,2025-12-31,2024-12-31\n"
            "Net Income,-42000000000,-10000000000\n```\n\n"
            "## 4.3 现金流量表（年度）\n\n```\n,2025-12-31,2024-12-31\n"
            "Operating Cash Flow,-2600000000,-5000000000\n"
            "Capital Expenditure,-200000000,-100000000\n"
            "Free Cash Flow,-2800000000,-5100000000\n```\n"
        )
        ev = tmp_path / "ANT_2026-12-01.md"
        ev.write_text(md, encoding="utf-8")
        orig = ds.EV
        ds.EV = tmp_path
        try:
            ds.report("ANT", "2026-12-01")
        finally:
            ds.EV = orig
        out = capsys.readouterr().out
        assert "OCF/净利 = N/A" in out
        assert "资本开支/OCF = N/A" in out
        assert "利润未完全转化为现金" not in out
