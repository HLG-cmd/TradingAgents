"""Comprehensive offline unit tests for wb_analysis/_seal_run.py."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from wb_analysis import _seal_run as sr


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """Isolated workspace pointing all _seal_run path constants to tmp_path."""
    monkeypatch.setattr(sr, "ROOT", tmp_path)
    monkeypatch.setattr(sr, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(sr, "EVID", tmp_path / "wb_analysis" / "evidence")
    monkeypatch.setattr(sr, "DRAFTS", tmp_path / "wb_analysis" / "drafts")
    monkeypatch.setattr(sr, "ANALYSIS", tmp_path / "wb_analysis" / "analysis")
    monkeypatch.setattr(sr, "ONEOFF", tmp_path / "scripts" / "_oneoff")
    monkeypatch.setattr(sr, "BACKUP_DIR", tmp_path / "_backups")
    for sub in (
        "reports",
        "wb_analysis/evidence",
        "wb_analysis/drafts",
        "wb_analysis/analysis",
        "scripts/_oneoff",
    ):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _mk_tree(root: Path, ticker: str, stamp: str, data_date: str | None = None, code: dict | None = None) -> Path:
    tree = root / "reports" / ticker / f"{ticker}_{stamp}"
    tree.mkdir(parents=True, exist_ok=True)
    if data_date is not None or code is not None:
        payload = {}
        if data_date is not None:
            payload["data_date"] = data_date
        if code is not None:
            payload["code"] = code
        (tree / "RUN.json").write_text(json.dumps(payload), encoding="utf-8")
    return tree


def _seed_artifacts(root: Path, ticker: str, date: str, *, with_oneoff: bool = False) -> None:
    (root / "wb_analysis" / "evidence" / f"{ticker}_{date}.md").write_text("# ev\n", encoding="utf-8")
    d = root / "wb_analysis" / "drafts" / f"{ticker}_{date}" / "1_analysts"
    d.mkdir(parents=True, exist_ok=True)
    (d / "market.md").write_text("# market\n", encoding="utf-8")
    (root / "wb_analysis" / "analysis" / f"{ticker}_{date}.json").write_text('{"ok": true}\n', encoding="utf-8")
    if with_oneoff:
        (root / "scripts" / "_oneoff" / f"_probe_{ticker.lower()}.py").write_text(
            f"# lifecycle: oneoff\n# serves: {ticker} {date}\nprint('hi')\n",
            encoding="utf-8",
        )


@pytest.mark.unit
class TestRunsAndArtifactsDiscovery:
    def test_runs_in_reports_prefers_run_json_and_falls_back_on_corrupt_or_missing(self, env):
        _mk_tree(env, "NVDA", "20261215_110000", data_date="2026-12-14")
        t_corrupt = _mk_tree(env, "AAPL", "20261210_090000")
        (t_corrupt / "RUN.json").write_text("{bad json", encoding="utf-8")
        _mk_tree(env, "MSFT", "20261205_080000")
        (env / "reports" / "_audit" / "X_20261201_000000").mkdir(parents=True)

        runs = sr.runs_in_reports()
        assert ("NVDA", "2026-12-14") in runs
        assert ("AAPL", "2026-12-10") in runs
        assert ("MSFT", "2026-12-05") in runs
        assert not any(tk == "_audit" for tk, _ in runs)

    def test_artifacts_for_matches_wb_oneoff_and_scripts_oneoff(self, env):
        _seed_artifacts(env, "NVDA", "2026-12-14", with_oneoff=True)
        wb_oneoff = env / "wb_analysis" / "_oneoff"
        wb_oneoff.mkdir(parents=True)
        (wb_oneoff / "_extra.py").write_text("# serves: NVDA 2026.12.14\n", encoding="utf-8")

        g = sr.artifacts_for("NVDA", "2026-12-14")
        assert len(g["evidence"]) == 1
        assert len(g["drafts"]) == 1
        assert len(g["analysis"]) == 1
        assert len(g["oneoff"]) == 2


@pytest.mark.unit
class TestSealUnsealRebuildAndMerge:
    def test_seal_full_lifecycle_manifest_dirty_warning_and_unseal_roundtrip(self, env, capsys, monkeypatch):
        tree = _mk_tree(env, "NVDA", "20261215_110000", data_date="2026-12-14", code={"commit": "abc123", "dirty": True})
        _seed_artifacts(env, "NVDA", "2026-12-14", with_oneoff=True)
        monkeypatch.setattr(sr, "_post_seal_selfcheck", lambda zp: None)

        rc = sr.seal("NVDA", "2026-12-14", tree, apply=True, force=True)
        assert rc == 0
        out = capsys.readouterr().out
        assert "dirty 工作区" in out
        assert (tree / "_source.zip").exists()
        assert (tree / "SOURCE_MANIFEST.json").exists()
        manifest = json.loads((tree / "SOURCE_MANIFEST.json").read_text(encoding="utf-8"))
        assert manifest["ticker"] == "NVDA"
        assert "evidence/NVDA_2026-12-14.md" in manifest["contents"]
        assert not (env / "wb_analysis" / "evidence" / "NVDA_2026-12-14.md").exists()
        assert not (env / "wb_analysis" / "drafts" / "NVDA_2026-12-14").exists()

        # Re-running seal when no artifacts remain is a no-op returning 0
        assert sr.seal("NVDA", "2026-12-14", tree, apply=True, force=True) == 0

        # Unseal dry-run does not restore files; apply restores all 4 groups
        assert sr.unseal("NVDA", "2026-12-14", apply=False) == 0
        assert not (env / "wb_analysis" / "evidence" / "NVDA_2026-12-14.md").exists()
        assert sr.unseal("NVDA", "2026-12-14", apply=True) == 0
        assert (env / "wb_analysis" / "evidence" / "NVDA_2026-12-14.md").read_text(encoding="utf-8") == "# ev\n"
        assert (env / "wb_analysis" / "drafts" / "NVDA_2026-12-14" / "1_analysts" / "market.md").exists()
        assert (env / "wb_analysis" / "analysis" / "NVDA_2026-12-14.json").exists()
        assert (env / "scripts" / "_oneoff" / "_probe_nvda.py").exists()

    def test_existing_archive_identical_deletes_loose_oneoff_merges_and_modified_refuses(self, env, monkeypatch):
        tree = _mk_tree(env, "AAPL", "20261215_110000", data_date="2026-12-14")
        _seed_artifacts(env, "AAPL", "2026-12-14", with_oneoff=False)
        monkeypatch.setattr(sr, "_post_seal_selfcheck", lambda zp: None)
        assert sr.seal("AAPL", "2026-12-14", tree, apply=True, force=True) == 0

        # 1. Identical loose copy -> cleaned safely
        (env / "wb_analysis" / "evidence" / "AAPL_2026-12-14.md").write_text("# ev\n", encoding="utf-8")
        assert sr.seal("AAPL", "2026-12-14", tree, apply=True, force=True) == 0
        assert not (env / "wb_analysis" / "evidence" / "AAPL_2026-12-14.md").exists()

        # 2. Only late oneoff probe missing -> dry-run returns count, apply merges & backs up
        probe = env / "scripts" / "_oneoff" / "_late_aapl.py"
        probe.write_text("# serves: AAPL 2026-12-14\nx = 1\n", encoding="utf-8")
        assert sr.seal("AAPL", "2026-12-14", tree, apply=False, force=True) == 1
        assert sr.seal("AAPL", "2026-12-14", tree, apply=True, force=True) == 0
        assert not probe.exists()
        with zipfile.ZipFile(tree / "_source.zip") as z:
            assert "oneoff/_late_aapl.py" in z.namelist()
        assert list((env / "_backups").glob("source_AAPL_*.zip"))

        # 3. Modified loose file -> refuses (rc=1) and preserves loose file
        ev = env / "wb_analysis" / "evidence" / "AAPL_2026-12-14.md"
        ev.write_text("# updated evidence\n", encoding="utf-8", newline="\n")
        assert sr.seal("AAPL", "2026-12-14", tree, apply=True, force=True) == 1
        assert ev.exists()

        # 4. Rebuild replaces updated file AND carries forward untouched archive entries
        assert sr.seal("AAPL", "2026-12-14", tree, apply=True, force=True, rebuild=True) == 0
        assert not ev.exists()
        with zipfile.ZipFile(tree / "_source.zip") as z:
            assert z.read("evidence/AAPL_2026-12-14.md") == b"# updated evidence\n"
            assert "analysis/AAPL_2026-12-14.json" in z.namelist()

    def test_existing_archive_read_error_fails_closed(self, env, monkeypatch):
        tree = _mk_tree(env, "AMD", "20261215_110000", data_date="2026-12-14")
        _seed_artifacts(env, "AMD", "2026-12-14")
        monkeypatch.setattr(sr, "_post_seal_selfcheck", lambda zp: None)
        assert sr.seal("AMD", "2026-12-14", tree, apply=True, force=True) == 0

        ev = env / "wb_analysis" / "evidence" / "AMD_2026-12-14.md"
        ev.write_text("# ev\n", encoding="utf-8")
        orig_read_bytes = Path.read_bytes

        def _boom(self):
            if self == ev:
                raise PermissionError("locked")
            return orig_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", _boom)
        rc = sr.seal("AMD", "2026-12-14", tree, apply=True, force=True)
        assert rc == 1
        assert ev.exists()

    def test_unseal_blocks_zip_slip_traversal(self, env):
        tree = _mk_tree(env, "BAD", "20261215_110000", data_date="2026-12-14")
        zp = tree / "_source.zip"
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("drafts/../../pwned.txt", b"escape")
        rc = sr.unseal("BAD", "2026-12-14", apply=True)
        assert rc == 1
        assert not (env / "pwned.txt").exists()


@pytest.mark.unit
class TestOrphansSelfcheckAndCli:
    def test_orphans_exempts_non_tree_artifacts_and_cleans_real_orphans(self, env):
        # Non-tree artifact (TREASURY) must NEVER be deleted
        treasury = env / "wb_analysis" / "evidence" / "TREASURY_2026-12-14.md"
        treasury.write_text("# macro\n", encoding="utf-8")
        # Real orphans across evidence, drafts, and analysis
        _seed_artifacts(env, "ORPH", "2026-12-14")
        (env / "wb_analysis" / "drafts" / "DRONLY_2026-12-13").mkdir(parents=True)
        (env / "wb_analysis" / "drafts" / "DRONLY_2026-12-13" / "a.md").write_text("x", encoding="utf-8")
        (env / "wb_analysis" / "analysis" / "ANONLY_2026-12-12.json").write_text("{}", encoding="utf-8")

        assert sr.orphans(apply=False) == 0
        assert (env / "wb_analysis" / "evidence" / "ORPH_2026-12-14.md").exists()

        assert sr.orphans(apply=True) == 0
        assert treasury.exists(), "TREASURY non-tree artifact must be exempt"
        assert not (env / "wb_analysis" / "evidence" / "ORPH_2026-12-14.md").exists()
        assert not (env / "wb_analysis" / "drafts" / "DRONLY_2026-12-13").exists()
        assert not (env / "wb_analysis" / "analysis" / "ANONLY_2026-12-12.json").exists()
        baks = list((env / "_backups").glob("orphans_*.zip"))
        assert len(baks) == 1

    def test_post_seal_selfcheck_handles_pass_warn_fail_and_bad_zip(self, env, capsys, monkeypatch):
        import wb_analysis._precheck as pc

        zp = env / "ok.zip"
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("evidence/NVDA_2026-12-14.md", b"# ev\n")

        for level, needle in (("PASS", "自检通过"), ("WARN", "无法判定"), ("FAIL", "未通过")):
            monkeypatch.setattr(pc, "intraday_caliber_check", lambda paths, lv=level: [{"file": "f", "level": lv, "detail": "d"}])
            sr._post_seal_selfcheck(zp)
            assert needle in capsys.readouterr().out

        bad_zp = env / "corrupt.zip"
        bad_zp.write_bytes(b"not a zip")
        sr._post_seal_selfcheck(bad_zp)  # must not raise

    def test_main_plan_run_all_and_refresh_helpers(self, env, capsys, monkeypatch):
        tree = _mk_tree(env, "TSLA", "20261215_110000", data_date="2026-12-14")
        _seed_artifacts(env, "TSLA", "2026-12-14")
        monkeypatch.setattr(sr, "_post_seal_selfcheck", lambda zp: None)
        refreshed = []
        monkeypatch.setattr(sr, "_refresh_scorecard", lambda: refreshed.append("sc"))
        monkeypatch.setattr(sr, "_refresh_reports_index", lambda: refreshed.append("idx"))

        assert sr.main(["--plan"]) == 0
        assert "待封存" in capsys.readouterr().out

        # Missing run returns 1
        assert sr.main(["--run", "NOPE", "2026-01-01"]) == 1

        # --all --apply seals and triggers both refreshes
        assert sr.main(["--all", "--force", "--apply"]) == 0
        assert refreshed == ["sc", "idx"]
        assert (tree / "_source.zip").exists()

        # Plan with corrupt archive reports 审计包损坏 rather than crashing
        (tree / "_source.zip").write_bytes(b"corrupt")
        (env / "wb_analysis" / "evidence" / "TSLA_2026-12-14.md").write_text("# ev\n", encoding="utf-8")
        assert sr.main(["--plan"]) == 0
        assert "审计包损坏" in capsys.readouterr().out

    def test_refresh_subprocess_helpers_handle_ok_nonzero_and_exception(self, env, capsys, monkeypatch):
        (env / "wb_analysis" / "_scorecard.py").write_text("pass\n", encoding="utf-8")
        (env / "wb_analysis" / "_reports_index.py").write_text("pass\n", encoding="utf-8")

        monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
        sr._refresh_scorecard()
        sr._refresh_reports_index()
        out = capsys.readouterr().out
        assert "QUALITY.csv" in out and "INDEX.md" in out

        monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=2, stdout="boom", stderr=""))
        sr._refresh_scorecard()
        sr._refresh_reports_index()
        out2 = capsys.readouterr().out
        assert "rc=2" in out2

        def _err(*a, **k):
            raise OSError("spawn failed")

        monkeypatch.setattr(subprocess, "run", _err)
        sr._refresh_scorecard()
        sr._refresh_reports_index()
        assert "OSError" in capsys.readouterr().out
