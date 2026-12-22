"""Tests for Iron Law 61 exception narrowing, degradation gap logging, and lockfile invariants."""

from __future__ import annotations

import ast
import logging
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from wb_analysis import _log

ROOT = Path(__file__).resolve().parents[1]


def _find_bare_exception_pass(dirs: tuple[str, ...]) -> list[str]:
    """Return ``path:line`` entries for any broad ``except [Exception|BaseException]: pass``."""
    hits: list[str] = []
    for pkg in dirs:
        base = ROOT / pkg
        if not base.exists():
            continue
        for py_file in sorted(base.rglob("*.py")):
            if "__pycache__" in py_file.parts or "_oneoff" in py_file.parts:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                is_broad = node.type is None or (
                    isinstance(node.type, ast.Name)
                    and node.type.id in ("Exception", "BaseException")
                )
                if is_pass and is_broad:
                    hits.append(f"{py_file.relative_to(ROOT).as_posix()}:{node.lineno}")
    return hits


@pytest.mark.unit
def test_zero_broad_except_pass_in_owned_packages():
    """Iron Law 61: wb_analysis/, quant/, and scripts/ must contain zero broad except-pass."""
    hits = _find_bare_exception_pass(("wb_analysis", "quant", "scripts"))
    assert hits == [], f"Found broad `except Exception: pass` violating Iron Law 61: {hits}"


@pytest.mark.unit
def test_reports_index_evidence_facts_logs_corrupt_run_json(tmp_path, monkeypatch):
    from wb_analysis import _reports_index as ri

    monkeypatch.setattr(ri, "EVID", tmp_path / "missing_evid")
    tree = tmp_path / "NVDA_20261201_120000"
    tree.mkdir()
    (tree / "RUN.json").write_text("{corrupt json", encoding="utf-8")

    _log.reset_gaps()
    facts = ri.evidence_facts("NVDA", "2026-12-01", tree=tree)
    assert facts == {"channels": "—", "last_bar": None, "bars": None}
    assert any(r["section"] == "reports_index.run_json_notes" for r in _log.gap_records())


@pytest.mark.unit
def test_scorecard_read_zip_texts_logs_corrupt_gaps_json(tmp_path):
    from wb_analysis import _scorecard as sc

    tree = tmp_path / "NVDA_20261201_120000"
    tree.mkdir()
    zp = tree / "_source.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("evidence/NVDA_2026-12-01.md", "成功: 40/40\n")
        zf.writestr("evidence/NVDA_2026-12-01.gaps.json", "{not valid json")
        zf.writestr("drafts/0_brief.md", "# 简报")

    _log.reset_gaps()
    blob, key = sc.read_zip_texts(zp)
    assert "成功: 40/40" in blob
    assert key.get("brief") == "# 简报"
    assert "gaps" not in key
    assert any(
        r["section"] == f"scorecard.gaps_json.{tree.name}" for r in _log.gap_records()
    )


@pytest.mark.unit
def test_selftest_chk10_fails_closed_when_contract_cannot_load(tmp_path, monkeypatch):
    from wb_analysis import _selftest as st

    class _MiniCtx:
        def __init__(self) -> None:
            self.results: list[tuple[str, bool, str]] = []

        def check(self, name: str, ok: bool, detail: str = "") -> None:
            self.results.append((name, ok, detail))

    def _boom(name: str, filename: str):
        raise ImportError(f"cannot import {filename}")

    monkeypatch.setattr(st, "load_module", _boom)
    _log.reset_gaps()
    ctx = _MiniCtx()
    st._chk_10(ctx)

    redef_checks = [r for r in ctx.results if "字面量" in r[0]]
    assert len(redef_checks) == 1
    assert redef_checks[0][1] is False
    assert "加载失败" in redef_checks[0][2]
    assert any(r["section"] == "selftest.contract_load" for r in _log.gap_records())


@pytest.mark.unit
def test_price_history_corrupt_cache_warns_and_refetches(tmp_path, monkeypatch, caplog):
    from quant import price_history as ph

    monkeypatch.setattr(ph, "CACHE_DIR", tmp_path)
    bad_csv = tmp_path / "NVDA.csv"
    bad_csv.write_text("", encoding="utf-8")

    sample = pd.DataFrame(
        {"Open": [100.0], "High": [102.0], "Low": [99.0], "Close": [101.0], "Volume": [1000]},
        index=pd.DatetimeIndex(["2026-12-01"], name="Date"),
    )

    class _FakeTicker:
        def history(self, start=None, auto_adjust=True):
            return sample

    monkeypatch.setattr(ph.yf, "Ticker", lambda tk: _FakeTicker())

    with caplog.at_level(logging.WARNING, logger=ph.__name__):
        df = ph.load_prices_long("NVDA")

    assert not df.empty
    assert float(df["Close"].iloc[0]) == pytest.approx(101.0)
    assert any("价格缓存读取失败" in rec.message for rec in caplog.records)


@pytest.mark.unit
def test_prune_cold_reports_logs_corrupt_run_json_and_falls_back(tmp_path, capsys):
    import datetime as dt

    from scripts import _prune_cold_reports as pcr

    tree = tmp_path / "NVDA_20261001_120000"
    tree.mkdir()
    (tree / "RUN.json").write_text("{corrupt", encoding="utf-8")
    (tree / "1_analysts").mkdir()
    (tree / "1_analysts" / "market.md").write_text("hi", encoding="utf-8")

    _log.reset_gaps()
    parsed = pcr.parse_tree_date(tree)
    assert parsed == dt.date(2026, 10, 1)
    assert any(
        r["section"] == f"prune_cold_reports.parse_tree_date.{tree.name}"
        for r in _log.gap_records()
    )

    _log.reset_gaps()
    count = pcr.apply_cold_prune([(tree, dt.date(2026, 10, 1), 60)], mode="slices")
    assert count == 1
    out = capsys.readouterr().out
    assert "回写 RUN.json 评级失败" in out
    assert any(
        r["section"] == f"prune_cold_reports.persist_ratings.{tree.name}"
        for r in _log.gap_records()
    )


@pytest.mark.unit
def test_settlement_parse_and_series_failures_record_gaps(tmp_path, monkeypatch):
    from scripts import _settlement as sm

    tree = tmp_path / "NVDA_20261201_120000"
    tree.mkdir()
    (tree / "RUN.json").write_text("{bad json", encoding="utf-8")

    _log.reset_gaps()
    meta = sm.parse_report_meta(tree)
    assert meta is not None
    assert meta["ticker"] == "NVDA"
    assert meta["date"] == "2026-12-01"
    assert any(
        r["section"] == f"settlement.parse_run_json.{tree.name}"
        for r in _log.gap_records()
    )

    monkeypatch.setattr(sm, "_SERIES_CACHE", {})
    monkeypatch.setattr(
        sm,
        "yf",
        SimpleNamespace(download=lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("net down"))),
    )
    from quant import price_history as ph

    monkeypatch.setattr(
        ph,
        "load_prices_long",
        lambda sym: (_ for _ in ()).throw(OSError("cache broken")),
    )

    _log.reset_gaps()
    series = sm._load_full_series("FAKE_SYM")
    assert series is None
    sections = {r["section"] for r in _log.gap_records()}
    assert "settlement.local_price_cache.FAKE_SYM" in sections
    assert "settlement.yf_download.FAKE_SYM" in sections


@pytest.mark.unit
def test_requirements_lock_includes_tools_and_excludes_self():
    lock_path = ROOT / "requirements.lock.txt"
    lines = [
        ln.strip()
        for ln in lock_path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    names = [ln.split("==", 1)[0].lower() for ln in lines]
    assert len(names) == len(set(names)), "Duplicate entries in requirements.lock.txt"
    for must_have in ("coverage", "pypdf", "pytest-cov", "ruff"):
        assert must_have in names
    for must_exclude in ("pip", "tradingagents"):
        assert must_exclude not in names
