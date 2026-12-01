"""`erp_context.py`（标普 500 股权风险溢价）—— 离线测试。

锁两件最容易静默出错的事：

1. **HTML 实体导致的假 PE**（2026-09-16 实测）：值单元格含 `&#x2002;`（en-space）时，
   若先去标签/提数字而**不先 `html.unescape`**，会从实体里抠出 **2002** 当成 PE，
   实测污染了 8 个月读数、整条 ERP 分布失真。
2. **按日期去重的累积序列**：纳指 100 前瞻 PE 历史不可重建，只能自建；
   同一日期重复写入必须返回 False 且不落行，否则序列会被同一期反复稀释。

全部离线：`_get` 被 monkeypatch，不发起任何网络请求。
"""
from __future__ import annotations

import datetime as dt

import pytest

from wb_analysis import erp_context as ec


@pytest.fixture()
def fake_get(monkeypatch):
    """把 _get 换成可编排的桩：返回预设文本，并记录调用。"""
    calls: list[str] = []

    def _install(text: str):
        def _get(url: str, timeout: int = 30) -> str:
            calls.append(url)
            return text
        monkeypatch.setattr(ec, "_get", _get)
        return calls

    return _install


# ── fetch_sp500_pe：实体与区间两道防线 ──────────────────────────────────

@pytest.mark.unit
def test_entity_placeholder_is_not_read_as_2002(fake_get):
    """`&#x2002;26.04` 必须解析为 26.04，绝不能变成 2002。"""
    fake_get(
        "<table>"
        "<tr><td>Nov 14, 2026</td><td>&#x2002;26.04</td></tr>"
        "<tr><td>Oct 14, 2026</td><td><abbr title=\"Estimate\">†</abbr>\n25.10</td></tr>"
        "</table>"
    )
    out = dict(ec.fetch_sp500_pe())
    assert out[dt.date(2026, 11, 14)] == pytest.approx(26.04)
    assert out[dt.date(2026, 10, 14)] == pytest.approx(25.10)
    assert 2002.0 not in out.values(), "实体被误读成 2002 —— 历史 bug 回归"


@pytest.mark.unit
def test_out_of_range_pe_is_dropped(fake_get):
    """超出 5~150 合理区间的读数按解析异常剔除，不得进入序列。"""
    fake_get(
        "<table>"
        "<tr><td>Sep 14, 2026</td><td>999</td></tr>"
        "<tr><td>Aug 14, 2026</td><td>24.50</td></tr>"
        "</table>"
    )
    out = ec.fetch_sp500_pe()
    assert out == [(dt.date(2026, 8, 14), 24.5)]


@pytest.mark.unit
def test_duplicate_dates_keep_last_and_sorted(fake_get):
    fake_get(
        "<table>"
        "<tr><td>Jul 14, 2026</td><td>20.00</td></tr>"
        "<tr><td>Jun 14, 2026</td><td>22.00</td></tr>"
        "<tr><td>Jul 14, 2026</td><td>21.00</td></tr>"
        "</table>"
    )
    out = ec.fetch_sp500_pe()
    assert [d for d, _ in out] == [dt.date(2026, 6, 14), dt.date(2026, 7, 14)]
    assert dict(out)[dt.date(2026, 7, 14)] == 21.0


# ── fetch_dgs10：月度均值与缺失值 ───────────────────────────────────────

@pytest.mark.unit
def test_dgs10_monthly_mean_skips_missing(monkeypatch, fake_get):
    monkeypatch.setenv("FRED_API_KEY", "k")
    fake_get(
        '{"observations": ['
        '{"date": "2026-01-02", "value": "4.00"},'
        '{"date": "2026-01-30", "value": "4.40"},'
        '{"date": "2026-01-31", "value": "."},'
        '{"date": "2026-02-02", "value": "4.20"},'
        '{"date": "2026-02-03", "value": ""}'
        "]}"
    )
    assert ec.fetch_dgs10("2026-01-01") == {"2026-01": pytest.approx(4.20),
                                            "2026-02": pytest.approx(4.20)}


@pytest.mark.unit
def test_dgs10_requires_api_key(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="FRED_API_KEY"):
        ec.fetch_dgs10("2026-01-01")


# ── build_erp：月份对齐与 ERP 计算 ──────────────────────────────────────

@pytest.mark.unit
def test_build_erp_aligns_by_month_and_computes_spread(monkeypatch):
    monkeypatch.setattr(ec, "fetch_sp500_pe", lambda: [
        (dt.date(2025, 12, 31), 30.0),   # 早于 start，应被丢弃
        (dt.date(2026, 1, 31), 25.0),
        (dt.date(2026, 2, 28), 20.0),
        (dt.date(2026, 3, 31), 22.0),    # 缺 3 月无风险利率，应被跳过
    ])
    monkeypatch.setattr(ec, "fetch_dgs10", lambda start: {"2026-01": 4.00, "2026-02": 4.50})

    rows = ec.build_erp("2026-01-01")

    assert [r["date"] for r in rows] == ["2026-01-31", "2026-02-28"]
    jan, feb = rows
    assert jan["earnings_yield_pct"] == pytest.approx(4.00)   # 100/25
    assert jan["erp_pp"] == pytest.approx(0.00)
    assert feb["earnings_yield_pct"] == pytest.approx(5.00)   # 100/20
    assert feb["erp_pp"] == pytest.approx(0.50), "ERP = 盈利收益率 − 10Y，单位 pp"


@pytest.mark.unit
def test_build_erp_drops_non_positive_pe(monkeypatch):
    monkeypatch.setattr(ec, "fetch_sp500_pe", lambda: [(dt.date(2026, 1, 31), 0.0)])
    monkeypatch.setattr(ec, "fetch_dgs10", lambda start: {"2026-01": 4.0})
    assert ec.build_erp("2026-01-01") == []


# ── percentile_of ───────────────────────────────────────────────────────

@pytest.mark.unit
def test_percentile_of_counts_strictly_below():
    rows = [{"erp_pp": v} for v in (1.0, 2.0, 3.0, 4.0)]
    assert ec.percentile_of(rows, 3.0) == 50.0, "严格小于才计数，等值不计"
    assert ec.percentile_of(rows, 0.5) == 0.0
    assert ec.percentile_of(rows, 99.0) == 100.0


@pytest.mark.unit
def test_percentile_of_empty_is_nan():
    import math

    assert math.isnan(ec.percentile_of([], 1.0))


# ── _append_series：自建累积序列的去重语义 ──────────────────────────────

def _row(date: str, pe: float = 25.0) -> dict:
    return {"date": date, "pe": pe, "earnings_yield_pct": round(100 / pe, 2),
            "dgs10_pct": 4.0, "erp_pp": round(100 / pe - 4.0, 2)}


@pytest.mark.unit
def test_append_series_writes_header_once(tmp_path):
    p = tmp_path / "erp.csv"
    assert ec._append_series(p, _row("2026-01-31")) is True
    assert ec._append_series(p, _row("2026-02-28")) is True

    lines = p.read_text(encoding="utf-8-sig").strip().splitlines()
    assert lines[0] == "date,sp500_pe_ttm,earnings_yield_pct,dgs10_pct,erp_pp"
    assert len(lines) == 3, "表头只写一次，数据两行"


@pytest.mark.unit
def test_append_series_same_date_returns_false_and_does_not_append(tmp_path):
    """同一日期重复写入必须返回 False 且不落行 —— 否则序列会被复读稀释。"""
    p = tmp_path / "erp.csv"
    ec._append_series(p, _row("2026-01-31", pe=25.0))

    assert ec._append_series(p, _row("2026-01-31", pe=30.0)) is False

    lines = p.read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(lines) == 2, "重复日期不得追加"
    assert "25.0" in lines[1], "已存在的那条不得被新值覆盖"


@pytest.mark.unit
def test_append_series_creates_parent_dir(tmp_path):
    p = tmp_path / "nested" / "deeper" / "erp.csv"
    assert ec._append_series(p, _row("2026-03-31")) is True
    assert p.exists()


# ── main：CLI 契约与落盘产物 ────────────────────────────────────────────

def _rows(n: int = 13) -> list[dict]:
    return [{"date": f"2026-{m:02d}-28", "pe": 20.0 + m, "earnings_yield_pct": 5.0,
             "dgs10_pct": 4.0, "erp_pp": 1.0 - 0.1 * m} for m in range(1, n + 1)]


@pytest.mark.unit
def test_main_returns_1_when_build_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(ec, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(ec, "build_erp", lambda start: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(ec.sys, "argv", ["prog"])
    assert ec.main() == 1


@pytest.mark.unit
def test_main_returns_1_when_no_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(ec, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(ec, "build_erp", lambda start: [])
    monkeypatch.setattr(ec.sys, "argv", ["prog"])
    assert ec.main() == 1


@pytest.mark.unit
def test_main_writes_history_and_appends_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ec, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(ec, "build_erp", lambda start: _rows())
    monkeypatch.setattr(ec.sys, "argv", ["prog", "--append"])

    assert ec.main() == 0

    hist = tmp_path / "wb_analysis" / "_cache" / "erp_history_sp500.json"
    series = tmp_path / "wb_analysis" / "_cache" / "erp_series.csv"
    assert hist.exists(), "历史序列必须落盘"
    assert series.exists(), "--append 必须写累积序列"
    assert "历史分位" in capsys.readouterr().out

    # 同一天再跑一次：去重逻辑应让它跳过追加，而不是写重复行
    assert ec.main() == 0
    assert "跳过追加" in capsys.readouterr().out
    assert len(series.read_text(encoding="utf-8-sig").strip().splitlines()) == 2
