"""wb_analysis/_audit_gaps.py 的单元测试(纯文本解析部分)。

覆盖率缺口补充(P2)——该模块此前零测试覆盖。只测试不依赖网络的部分：
``_blk``/``_latest_in_block``(纯正则)、``audit_series``(纯正则扫描证据包文本)、
``audit_macro`` 在未配置 ``FRED_API_KEY`` 时的降级路径(跳过网络调用,走"C类"
分支)。``audit_macro`` 的网络对照分支与 ``audit_options``(调用 yfinance
实时期权链)需要 mock 网络/第三方库调用，未在本文件覆盖——见会话记录中
交给 DeepSeek 的任务说明。

★ 每一条测试数据的预期值都已用转录自源码的真实正则逻辑在沙箱里跑过，
  确认命中结果，而不是凭读代码猜测（2026-12-01）。
"""
from __future__ import annotations

from wb_analysis import _audit_gaps as ag

# ── _blk：段落提取 ──────────────────────────────────────────────

def test_blk_extracts_until_next_same_level_heading():
    md = (
        "### fed_funds_rate\n"
        "**Latest:** 4.33 (2026-09-15)\n"
        "## FRED: FEDFUNDS additional subtitle\n"
        "more content\n"
        "\n"
        "### 10y_treasury\n"
        "**Latest:** 4.10 (2026-09-16)\n"
    )
    blk = ag._blk(md, "fed_funds_rate")
    # ★ 关键契约：段内出现的 `## FRED: ...` 二级标题不能被误判为段落结尾
    #   （FRED 正文自带 `## FRED: ...` 标题，必须只认同级 `###` 收尾）。
    assert "FRED: FEDFUNDS" in blk
    assert "10y_treasury" not in blk


def test_blk_missing_heading_returns_empty():
    md = "### something_else\n内容\n"
    assert ag._blk(md, "fed_funds_rate") == ""


def test_latest_in_block_extracts_value_and_date():
    blk = "**Latest:** 4.33 (2026-09-15)\n"
    assert ag._latest_in_block(blk) == ("4.33", "2026-09-15")


def test_latest_in_block_missing_returns_none_none():
    assert ag._latest_in_block("没有Latest标签的段落") == (None, None)


# ── audit_series：未来日期泄漏检测（_compact_series 排序 bug 回归锁）──

def test_audit_series_unsorted_block_still_finds_true_max_date():
    """块内日期乱序时，必须用 max() 找到真正最新日期，不能取"最后出现的行"。

    这正是 `_compact_series` 排序 bug 的回归检测点——若退化成"取最后一行"，
    乱序块会读出错误（更旧）的日期。
    """
    md = (
        "### close_50_sma\n"
        "2026-09-15: 148.5\n"
        "2026-09-17: 150.2\n"
        "2026-09-16: 149.8\n"
    )
    out = ag.audit_series(md, "2026-09-17")
    row = out[0]
    assert row["evidence_last_date"] == "2026-09-17"
    assert row["verdict"] == "OK"


def test_audit_series_future_leak_is_flagged():
    """证据包最新日期晚于基准日（未来信息泄漏）必须判 C，不能放过。"""
    md = "### close_50_sma\n2026-09-17: 150.2\n2026-09-18: 151.0\n"
    out = ag.audit_series(md, "2026-09-17")
    assert out[0]["evidence_last_date"] == "2026-09-18"
    assert out[0]["verdict"] == "C"


def test_audit_series_missing_block_is_c():
    """三个技术指标段落都缺失时，三条都应判 C（证据包里找不到该指标段落）。"""
    md = "没有任何技术指标段落的证据包正文。\n"
    out = ag.audit_series(md, "2026-09-17")
    assert len(out) == 3
    assert all(row["verdict"] == "C" for row in out)
    assert {row["channel"] for row in out} == {
        "indicator:close_50_sma", "indicator:rsi", "indicator:macd",
    }


# ── audit_macro：未配置 FRED_API_KEY 时的降级路径（无网络调用）────

def test_audit_macro_without_api_key_degrades_to_c(monkeypatch):
    """未设置 FRED_API_KEY 时不应发起任何网络请求，应直接判 C（人工核对解析逻辑）。

    ★ 这条测试本身不会触网——`key` 为空时函数内 `if key:` 分支整体跳过。
    ★ 用 setenv(..., "") 而不是 delenv：函数内部会调用 `load_dotenv()`，
      若本机存在真实 `.env`（项目约定其 gitignore、不入库，但本机常见）
      且其中配置了真实 FRED_API_KEY，delenv 后 load_dotenv 的默认
      `override=False` 行为会把那个真实 key 重新填回来，让这条测试在
      本机和 CI 上行为不一致（本机可能意外触发真实网络请求）。
      setenv 成空字符串则该变量始终"已存在"，load_dotenv 不会覆盖，
      且 `if key:` 对空字符串同样为假，两种环境下行为一致。
    """
    monkeypatch.setenv("FRED_API_KEY", "")
    md = (
        "### fed_funds_rate\n**Latest:** 4.33 (2026-09-15)\n"
        "### 10y_treasury\n**Latest:** 4.10 (2026-09-15)\n"
        "### cpi\n**Latest:** 320.5 (2026-09-15)\n"
        "### unemployment\n**Latest:** 4.1 (2026-09-15)\n"
        "### vix\n**Latest:** 15.2 (2026-09-15)\n"
    )
    out = ag.audit_macro(md, "2026-09-17")
    assert len(out) == 5
    assert all(row["verdict"] == "C" for row in out)
