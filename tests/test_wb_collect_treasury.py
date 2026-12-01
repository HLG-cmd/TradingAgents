"""`collect_treasury.fetch` —— 离线测试。

一个 series 取数有四种结局，**每种都对应不同的下游处置**：
`ok` / `unavailable`（FRED 明确说没有）/ `parse_failed`（拿到文本但解析不出）/
`error`（请求本身炸了）。后两者最容易混同——一个是数据源格式变了，
一个是网络抖动，混起来排查方向就会错。本文件把这四条路径分别钉住。
"""
from __future__ import annotations

import json

import pytest

from wb_analysis import collect_treasury as ct


def _stub(monkeypatch, ret):
    def _fake(sid, date, lookback):
        if isinstance(ret, Exception):
            raise ret
        return ret

    monkeypatch.setattr(ct.fred, "get_macro_data", _fake)


@pytest.mark.unit
def test_ok_with_change_fields(monkeypatch):
    _stub(monkeypatch, "**Latest:** 4.98 (2026-09-25)\n"
                       "**Change over window:** +0.49 (+10.91%) from 4.49\n")
    rec = ct.fetch("DGS10", "2026-09-26", 40)

    assert rec["status"] == "ok"
    assert rec["latest"] == pytest.approx(4.98)
    assert rec["latest_date"] == "2026-09-25"
    assert rec["change"] == pytest.approx(0.49)
    assert rec["change_pct"] == pytest.approx(10.91)
    assert rec["from_val"] == pytest.approx(4.49)


@pytest.mark.unit
def test_ok_without_change_section(monkeypatch):
    _stub(monkeypatch, "**Latest:** 4.10 (2026-09-16)\n")
    rec = ct.fetch("DGS2", "2026-09-17", 40)

    assert rec["status"] == "ok" and rec["latest"] == pytest.approx(4.10)
    assert "change" not in rec, "没有区间变化就不该凭空补字段"


@pytest.mark.unit
def test_upstream_unavailable_is_its_own_status(monkeypatch):
    """FRED 明确回报不可用 ⇒ `unavailable`，不能算 parse_failed。"""
    _stub(monkeypatch, "DGS10 <unavailable>：series 不存在或已停更")
    assert ct.fetch("DGS10", "2026-09-26", 40)["status"] == "unavailable"


@pytest.mark.unit
def test_unparseable_text_is_parse_failed_with_raw_head(monkeypatch):
    """有文本但没有 Latest 行 ⇒ parse_failed，并保留原文头部供排查。"""
    _stub(monkeypatch, "FRED 返回了一段格式变化的内容，没有 Latest 字段。")
    rec = ct.fetch("DGS10", "2026-09-26", 40)

    assert rec["status"] == "parse_failed"
    assert rec["raw_head"].startswith("FRED 返回了一段")


@pytest.mark.unit
def test_exception_becomes_error_not_raise(monkeypatch):
    """单个 series 失败不得中断整批采集 —— 必须返回 error 记录。"""
    _stub(monkeypatch, TimeoutError("read timeout"))
    rec = ct.fetch("DGS10", "2026-09-26", 40)

    assert rec["status"] == "error"
    assert "TimeoutError" in rec["error"] and "read timeout" in rec["error"]
    assert rec["series"] == "DGS10"


@pytest.mark.unit
def test_negative_values_parse(monkeypatch):
    """利差类 series 可为负（如 T10Y2Y 倒挂），正则必须放行负号。"""
    _stub(monkeypatch, "**Latest:** -0.42 (2026-09-25)\n")
    rec = ct.fetch("T10Y2Y", "2026-09-26", 40)

    assert rec["status"] == "ok"
    assert rec["latest"] == pytest.approx(-0.42)


# ── main：编排、口径纪律与产物 ──────────────────────────────────────────

def _stub_fetch(monkeypatch, values: dict[str, float], dates: dict[str, str] | None = None,
                failed: set[str] | None = None):
    """按 series 造 fetch 结果；未指定的返回 unavailable。"""
    dates = dates or {}
    failed = failed or set()

    def _fake(sid, date, lookback):
        if sid in failed:
            return {"series": sid, "status": "unavailable"}
        if sid not in values:
            return {"series": sid, "status": "unavailable"}
        return {"series": sid, "status": "ok", "latest": values[sid],
                "latest_date": dates.get(sid, "2026-09-25")}

    monkeypatch.setattr(ct, "fetch", _fake)


@pytest.mark.unit
def test_main_writes_products_and_reports_full_health(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "OUT_DIR", tmp_path)
    all_ok = {sid: 4.0 for sid, _name, _cat in ct.SERIES}
    all_ok.update({"DGS10": 4.50, "DGS2": 4.00})
    _stub_fetch(monkeypatch, all_ok)
    assert ct.main(["--date", "2026-09-26"]) == 0

    md = (tmp_path / "TREASURY_2026-09-26.md").read_text(encoding="utf-8")
    js = json.loads((tmp_path / "TREASURY_2026-09-26.json").read_text(encoding="utf-8"))

    assert f"**{len(ct.SERIES)}/{len(ct.SERIES)}**" in md, "全部成功时健康度应为 n/n"
    assert js["ok"] == len(ct.SERIES) and js["total"] == len(ct.SERIES)
    assert js["shape"]["10y_minus_2y_manual"] == pytest.approx(0.5)


@pytest.mark.unit
def test_main_flags_multiple_latest_dates(tmp_path, monkeypatch):
    """口径纪律①：跨序列最新日不一致时必须在正文显式警告。"""
    monkeypatch.setattr(ct, "OUT_DIR", tmp_path)
    _stub_fetch(monkeypatch, {"DGS10": 4.50, "DGS2": 4.00},
                dates={"DGS10": "2026-09-25", "DGS2": "2026-09-24"})
    ct.main(["--date", "2026-09-26"])

    md = (tmp_path / "TREASURY_2026-09-26.md").read_text(encoding="utf-8")
    js = json.loads((tmp_path / "TREASURY_2026-09-26.json").read_text(encoding="utf-8"))

    assert "存在 2 个不同的最新日" in md
    assert len(set(js["latest_dates"].values())) == 2


@pytest.mark.unit
def test_main_counts_partial_failures_without_aborting(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "OUT_DIR", tmp_path)
    _stub_fetch(monkeypatch, {"DGS10": 4.50}, failed={"DGS2"})
    assert ct.main(["--date", "2026-09-26"]) == 0

    js = json.loads((tmp_path / "TREASURY_2026-09-26.json").read_text(encoding="utf-8"))
    assert js["ok"] == 1 and js["total"] == len(ct.SERIES)
    assert "10y_minus_2y_manual" not in js["shape"], "缺 DGS2 时不得硬算利差"
