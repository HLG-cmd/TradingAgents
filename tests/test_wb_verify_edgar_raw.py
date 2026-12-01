"""SEC 全量 companyfacts 复核器 `_verify_edgar_raw.py` —— 离线契约测试。

为什么测它：此前 208 条语句零覆盖，而它是 P1 里体量最大的「财务原始数据核对」闸门。
一旦 `annual_value` 的取值口径或 `main` 的状态判定漂移，报告里会出现
**看着通过、实则比了错误期间**的静默失效（与铁律 7/31 同类）。

全部离线：`requests` 与 `cik_for` 均被 monkeypatch，不联网、不读写真实缓存目录。
模式沿用 `tests/quant/test_edgar_fundamentals.py`（合成 facts）
与 `tests/quant/test_price_history.py`（monkeypatch 模块级路径常量）。
"""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

from wb_analysis import _verify_edgar_raw as vr

# ── 夹具 ────────────────────────────────────────────────────────────────

def _row(val, end="2025-12-31", start="2025-01-01", form="10-K", fp="FY",
         filed="2026-02-01", unit="USD"):
    return {"start": start, "end": end, "val": val, "form": form, "fp": fp,
            "filed": filed, "unit": unit}


def _facts(mapping: dict[str, list[dict]], unit: str = "USD") -> dict:
    return {"facts": {"us-gaap": {tag: {"units": {unit: rows}} for tag, rows in mapping.items()}}}


def _full_facts(override: dict[str, float] | None = None) -> dict:
    """按模块自身的 ITEMS 生成「全部科目齐备」的 companyfacts，避免测试与实现漂移。"""
    override = override or {}
    g: dict[str, list[dict]] = {}
    for label, tags, _end in vr.ITEMS:
        if tags[0] == "__DERIVED_LTD_PLUS_CURRENT__":
            g["LongTermDebtNoncurrent"] = [_row(100.0)]
            g["LongTermDebtCurrent"] = [_row(50.0)]
            continue
        tag = tags[0]
        unit = "USD/shares" if label == "Diluted EPS" else "USD"
        g.setdefault(tag, [_row(override.get(label, 100.0), unit=unit)])
    out = {"facts": {"us-gaap": {}}}
    for tag, rows in g.items():
        unit = rows[0]["unit"]
        out["facts"]["us-gaap"][tag] = {"units": {unit: rows}}
    return out


def _evidence_text(values: dict[str, float]) -> str:
    """生成证据包片段。

    ⚠️ 不要在这里塞「代码块里的示例行」——`parse_evidence` 只跳过**以反引号开头**
    的行，并不识别 ``` 围栏；围栏内的 `Label, 值` 会被当成真实数据，
    且 `setdefault` 使先出现者生效，从而静默覆盖后面的真值（本人踩过）。
    """
    return "\n".join(f"{label}, {val}" for label, val in values.items()) + "\n"


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """把 ROOT 指到临时目录，并造出 evidence 目录，隔离真实仓库。"""
    root = tmp_path / "proj"
    (root / "wb_analysis" / "evidence").mkdir(parents=True)
    monkeypatch.setattr(vr, "ROOT", root)
    return root


# ── annual_value：取值口径 ──────────────────────────────────────────────

@pytest.mark.unit
def test_annual_value_picks_fy_10k_row():
    data = _facts({"Revenues": [_row(1000.0)]})
    val, unit, filed = vr.annual_value(data, "Revenues", "2025-12-31")
    assert (val, unit, filed) == (1000.0, "USD", "2026-02-01")


@pytest.mark.unit
def test_annual_value_ignores_10q_rows_with_same_end():
    """同一 end 的 10-Q 不得被当成年度值（否则会拿季度数当全年）。"""
    data = _facts({"Revenues": [
        _row(250.0, form="10-Q", fp="Q3", filed="2025-11-01"),
        _row(1000.0, form="10-K", fp="FY"),
    ]})
    val, _, filed = vr.annual_value(data, "Revenues", "2025-12-31")
    assert val == 1000.0 and filed == "2026-02-01"


@pytest.mark.unit
def test_annual_value_respects_unit_preference():
    """单位不在 unit_pref 内时不得返回（防止把 EUR 当 USD）。"""
    data = {"facts": {"us-gaap": {"Revenues": {"units": {"EUR": [_row(900.0, unit="EUR")]}}}}}
    assert vr.annual_value(data, "Revenues", "2025-12-31") == (None, None, None)


@pytest.mark.unit
def test_annual_value_falls_back_when_eps_has_no_start():
    """EPS 这类时点值没有 start，应走「仅按 end + 10-K」的回退分支。"""
    data = _facts({"EarningsPerShareDiluted": [_row(6.5, start=None, unit="USD/shares")]},
                  unit="USD/shares")
    val, unit, _ = vr.annual_value(data, "EarningsPerShareDiluted", "2025-12-31")
    assert (val, unit) == (6.5, "USD/shares")


@pytest.mark.unit
def test_annual_value_prefers_latest_filed_when_restated():
    """同一期末有原始申报与后续重述时，取 filed 最新的那条。"""
    data = _facts({"NetIncomeLoss": [
        _row(100.0, filed="2026-02-01"),
        _row(120.0, filed="2026-08-15"),
    ]})
    val, _, filed = vr.annual_value(data, "NetIncomeLoss", "2025-12-31")
    assert (val, filed) == (120.0, "2026-08-15")


@pytest.mark.unit
def test_annual_value_missing_tag_returns_triple_none():
    assert vr.annual_value(_facts({}), "OperatingIncomeLoss", "2025-12-31") == (None, None, None)


# ── 缓存维护 ────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_purge_expired_removes_only_stale_files(tmp_path):
    old = tmp_path / "AAA_companyfacts.json"
    fresh = tmp_path / "BBB_companyfacts.json"
    other = tmp_path / "note.txt"
    for p in (old, fresh, other):
        p.write_text("{}", encoding="utf-8")
    stale = time.time() - vr.TTL_SECONDS - 60
    os.utime(old, (stale, stale))

    removed = vr._purge_expired(tmp_path)

    assert removed == 1
    assert not old.exists(), "过期缓存必须被删除"
    assert fresh.exists() and other.exists(), "未过期文件与非缓存文件不得误删"


@pytest.mark.unit
def test_get_facts_uses_cache_without_network(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "CACHE", tmp_path)
    payload = {"facts": {"us-gaap": {}}}
    (tmp_path / "TEST_companyfacts.json").write_text(json.dumps(payload), encoding="utf-8")

    def _boom(*a, **k):
        raise AssertionError("缓存命中时不得发起网络请求")

    monkeypatch.setattr(vr.requests, "get", _boom)
    assert vr.get_facts("TEST") == payload


@pytest.mark.unit
def test_get_facts_downloads_and_caches_on_miss(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "CACHE", tmp_path)
    monkeypatch.setattr(vr.ef, "cik_for", lambda t: 320193)
    monkeypatch.setattr(vr.ef, "SEC_USER_AGENT", "test-agent", raising=False)

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"facts": {"us-gaap": {"Assets": {}}}}

    called = {}

    def _get(url, headers=None, timeout=None):
        called["url"] = url
        return _Resp()

    monkeypatch.setattr(vr.requests, "get", _get)
    data = vr.get_facts("TEST")

    assert data["facts"]["us-gaap"] == {"Assets": {}}
    assert called["url"].endswith("CIK0000320193.json")
    cached = tmp_path / "TEST_companyfacts.json"
    assert cached.exists(), "下载后必须落盘缓存"


@pytest.mark.unit
def test_get_facts_raises_when_cik_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "CACHE", tmp_path)
    monkeypatch.setattr(vr.ef, "cik_for", lambda t: None)
    with pytest.raises(SystemExit):
        vr.get_facts("NOPE")


# ── 基准日与证据包 ──────────────────────────────────────────────────────

@pytest.mark.unit
def test_resolve_as_of_prefers_explicit(sandbox):
    assert vr.resolve_as_of("TEST", "2026-01-05") == "2026-01-05"


@pytest.mark.unit
def test_resolve_as_of_picks_latest_evidence(sandbox):
    ev = sandbox / "wb_analysis" / "evidence"
    for d in ("2026-11-01", "2026-11-30", "2026-10-15"):
        (ev / f"TEST_{d}.md").write_text("x\n", encoding="utf-8")
    (ev / "OTHER_2026-12-31.md").write_text("x\n", encoding="utf-8")

    assert vr.resolve_as_of("TEST", None) == "2026-11-30", "必须按标的过滤并取最新"


@pytest.mark.unit
def test_resolve_as_of_exits_when_no_evidence(sandbox):
    with pytest.raises(SystemExit):
        vr.resolve_as_of("TEST", None)


@pytest.mark.unit
def test_parse_evidence_reads_label_value_pairs(sandbox):
    ev = sandbox / "wb_analysis" / "evidence" / "TEST_2026-11-30.md"
    ev.write_text("# 标题\n`代码行, 1`\nTotal Revenue, 123.45\nOperating Income, -6.7\n",
                  encoding="utf-8")

    out = vr.parse_evidence("TEST", "2026-11-30")

    assert out == {"Total Revenue": 123.45, "Operating Income": -6.7}


@pytest.mark.unit
def test_parse_evidence_exits_when_file_missing(sandbox):
    with pytest.raises(SystemExit):
        vr.parse_evidence("TEST", "2026-11-30")


# ── 税种判定与期末自动识别 ──────────────────────────────────────────────

@pytest.mark.unit
def test_missing_tag_verdict_separates_three_causes():
    """采集失败 / 无该标签 / 整类税种缺失，必须三套措辞（铁律 30）。"""
    assert vr.missing_tag_verdict("boom", {"us-gaap": 10}, True) == "未核验（采集失败）"
    assert vr.missing_tag_verdict(None, {"us-gaap": 10}, True) == "SEC 无该标签"
    assert vr.missing_tag_verdict(None, {"ffd": 5}, False) == "结构性缺失（发行人无 us-gaap XBRL）"
    assert vr.missing_tag_verdict(None, {}, False) == "未核验（采集失败）"


@pytest.mark.unit
def test_taxonomy_inventory_counts_concepts():
    data = {"facts": {"us-gaap": {"A": {}, "B": {}}, "dei": {"C": {}}}}
    assert vr.taxonomy_inventory(data) == {"us-gaap": 2, "dei": 1}


@pytest.mark.unit
def test_resolve_target_end_auto_detects_non_calendar_fiscal_year():
    """非自然年财年（如 1 月底）不得被写死的 2025-12-31 顶掉。"""
    data = _facts({"Assets": [_row(1.0, end="2026-01-31", filed="2026-03-01")]})
    assert vr.resolve_target_end(data, "2026-11-30", None) == "2026-01-31"


@pytest.mark.unit
def test_resolve_target_end_ignores_filings_after_as_of():
    """`filed > as_of` 的申报不能被当作基准日已知信息（时点纪律）。"""
    data = _facts({"Assets": [_row(1.0, end="2026-01-31", filed="2026-12-01")]})
    assert vr.resolve_target_end(data, "2026-11-30", None) == "2025-12-31"


@pytest.mark.unit
def test_resolve_target_end_respects_explicit():
    assert vr.resolve_target_end({}, "2026-11-30", "2024-12-31") == "2024-12-31"
    assert vr.resolve_target_end({}, "2026-11-30", "auto") == "2025-12-31"


# ── main：端到端（喂 argv，断言退出码与副档） ────────────────────────────

def _run_main(monkeypatch, facts, evidence, argv):
    monkeypatch.setattr(vr, "get_facts", lambda ticker: facts)
    monkeypatch.setattr(sys, "argv", argv)
    return vr.main()


@pytest.mark.unit
def test_main_marks_verified_and_writes_sidecar(sandbox, monkeypatch):
    facts = _full_facts()
    values = {label: (150.0 if tags[0] == "__DERIVED_LTD_PLUS_CURRENT__" else 100.0)
              for label, tags, _ in vr.ITEMS}
    ev = sandbox / "wb_analysis" / "evidence"
    (ev / "TEST_2026-11-30.md").write_text(_evidence_text(values), encoding="utf-8")

    rc = _run_main(monkeypatch, facts, values, ["prog", "TEST", "2025-12-31", "2026-11-30"])

    assert rc == 0
    sidecar = json.loads((ev / "TEST_2026-11-30.edgar.json").read_text(encoding="utf-8"))
    assert sidecar["status"] == "verified"
    assert sidecar["ok"] == len(vr.ITEMS)
    assert sidecar["ticker"] == "TEST" and sidecar["as_of"] == "2026-11-30"


@pytest.mark.unit
def test_main_flags_mismatch_when_evidence_off(sandbox, monkeypatch):
    facts = _full_facts()
    values = {label: (150.0 if tags[0] == "__DERIVED_LTD_PLUS_CURRENT__" else 100.0)
              for label, tags, _ in vr.ITEMS}
    values["Total Revenue"] = 110.0          # 差 10%，远超 0.5% 阈值
    ev = sandbox / "wb_analysis" / "evidence"
    (ev / "TEST_2026-11-30.md").write_text(_evidence_text(values), encoding="utf-8")

    rc = _run_main(monkeypatch, facts, values, ["prog", "TEST", "2025-12-31", "2026-11-30"])

    assert rc == 0, "不一致不改变退出码，只体现为副档 status"
    sidecar = json.loads((ev / "TEST_2026-11-30.edgar.json").read_text(encoding="utf-8"))
    assert sidecar["status"] == "mismatch" and sidecar["diff"] == 1


@pytest.mark.unit
def test_main_records_fetch_failed_status(sandbox, monkeypatch):
    """采集失败必须落 `fetch_failed`，**不得**与「SEC 无该标签」混为一谈。"""
    ev = sandbox / "wb_analysis" / "evidence"
    (ev / "TEST_2026-11-30.md").write_text(_evidence_text({"Total Revenue": 100.0}),
                                           encoding="utf-8")

    def _raise(_ticker):
        raise RuntimeError("network down")

    monkeypatch.setattr(vr, "get_facts", _raise)
    monkeypatch.setattr(sys, "argv", ["prog", "TEST", "2025-12-31", "2026-11-30"])
    assert vr.main() == 0

    sidecar = json.loads((ev / "TEST_2026-11-30.edgar.json").read_text(encoding="utf-8"))
    assert sidecar["status"] == "fetch_failed"
    assert "network down" in sidecar["detail"]
