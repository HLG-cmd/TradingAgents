"""Unit tests for wb_analysis/_gap_ledger.py stages, fail-closed sidecars, and CLI gate."""

from __future__ import annotations

import json

import pytest

from wb_analysis import _gap_ledger as gl, _log


def _setup_ev_env(tmp_path, monkeypatch):
    ev = tmp_path / "wb_analysis" / "evidence"
    ev.mkdir(parents=True)
    monkeypatch.setattr(gl, "ROOT", tmp_path)
    monkeypatch.setattr(gl, "EVID", ev)
    return ev


@pytest.mark.unit
class TestGapLedgerFailClosedSidecars:
    def test_corrupt_edgar_and_earnings_sidecars_emit_decisive_corrupt_gaps(
        self, tmp_path, monkeypatch
    ):
        ev = _setup_ev_env(tmp_path, monkeypatch)
        (ev / "NVDA_2026-12-01.md").write_text(
            "# 证据包：NVDA\n成功: 40/40\n失败或不可用: 无\n", encoding="utf-8"
        )
        (ev / "NVDA_2026-12-01.edgar.json").write_text("{broken json", encoding="utf-8")
        (ev / "NVDA_2026-12-01.earnings.json").write_text("[1, 2, 3]", encoding="utf-8")

        _log.reset_gaps()
        led = gl.build("NVDA", "2026-12-01")
        by_ch = {g["channel"]: g for g in led["gaps"]}

        assert by_ch["edgar_raw"]["status"] == "corrupt"
        assert by_ch["edgar_raw"]["cls"] == "C"
        assert by_ch["edgar_raw"]["decisive"] is True

        assert by_ch["earnings_quality"]["status"] == "corrupt"
        assert by_ch["earnings_quality"]["cls"] == "C"
        assert by_ch["earnings_quality"]["decisive"] is True
        assert led["decisive_count"] == 2

        logged = {r["section"] for r in _log.gap_records()}
        assert "gap_ledger.edgar_sidecar.NVDA_2026-12-01.edgar.json" in logged
        assert "gap_ledger.earnings_sidecar.NVDA_2026-12-01.earnings.json" in logged

    def test_valid_sidecars_verified_mismatch_and_earnings_fail_warn(
        self, tmp_path, monkeypatch
    ):
        ev = _setup_ev_env(tmp_path, monkeypatch)
        (ev / "NVDA_2026-12-01.md").write_text(
            "# 证据包：NVDA\n成功: 40/40\n失败或不可用: 无\n", encoding="utf-8"
        )
        (ev / "NVDA_2026-12-01.edgar.json").write_text(
            json.dumps({"status": "verified", "detail": "SEC 核验一致"}), encoding="utf-8"
        )
        (ev / "NVDA_2026-12-01.earnings.json").write_text(
            json.dumps({"status": "FAIL", "detail": "浮盈占比 55%"}), encoding="utf-8"
        )
        led = gl.build("NVDA", "2026-12-01")
        by_ch = {g["channel"]: g for g in led["gaps"]}
        assert by_ch["edgar_raw"]["status"] == "resolved"
        assert by_ch["edgar_raw"]["decisive"] is False
        assert by_ch["earnings_quality"]["status"] == "FAIL"
        assert by_ch["earnings_quality"]["decisive"] is True

        # Switch to edgar mismatch + earnings WARN
        (ev / "NVDA_2026-12-01.edgar.json").write_text(
            json.dumps({"status": "mismatch", "detail": "营收差 12%"}), encoding="utf-8"
        )
        (ev / "NVDA_2026-12-01.earnings.json").write_text(
            json.dumps({"status": "WARN", "detail": "非经常占 15%"}), encoding="utf-8"
        )
        led2 = gl.build("NVDA", "2026-12-01")
        by_ch2 = {g["channel"]: g for g in led2["gaps"]}
        assert by_ch2["edgar_raw"]["decisive"] is True and by_ch2["edgar_raw"]["cls"] == "C"
        assert by_ch2["earnings_quality"]["decisive"] is False


@pytest.mark.unit
class TestGapLedgerChannelsParityAndCli:
    def test_option_parity_mismatch_and_corrupt_json_logging(self, tmp_path, monkeypatch):
        ev = _setup_ev_env(tmp_path, monkeypatch)
        (ev / "NDX_2026-12-01.md").write_text(
            "# 证据包：NDX\n成功: 41/41\n失败或不可用: 无\n", encoding="utf-8"
        )
        (ev / "NDX_2026-12-01.json").write_text(
            json.dumps({
                "option_structure": {"div_yield_used": 0.016},
                "valuation": {"agg_div_yield_pct": 0.50},
            }),
            encoding="utf-8",
        )
        led = gl.build("NDX", "2026-12-01")
        assert any(g["channel"] == "option_chain_parity_mismatch" for g in led["gaps"])

        (ev / "NDX_2026-12-01.json").write_text("{bad json", encoding="utf-8")
        _log.reset_gaps()
        led2 = gl.build("NDX", "2026-12-01")
        assert not any(g["channel"] == "option_chain_parity_mismatch" for g in led2["gaps"])
        assert any(
            r["section"] == "gap_ledger.option_parity.NDX_2026-12-01.json"
            for r in _log.gap_records()
        )

    def test_profile_withheld_and_supplement_resolution_plus_cli_check(
        self, tmp_path, monkeypatch, capsys
    ):
        ev = _setup_ev_env(tmp_path, monkeypatch)
        (ev / "GOOG_2026-12-01.md").write_text(
            "# 证据包：GOOG\n成功: 34/35\n失败或不可用: unknown_chan=unavailable\n"
            "Profile fundamentals are withheld for historical date.\n"
            "2026-12-01 20:30 美东（盘后）⇒ 切 CBOE 官方延迟报价\n",
            encoding="utf-8",
        )
        draft = tmp_path / "drafts" / "GOOG_2026-12-01"
        draft.mkdir(parents=True)

        # Missing brief -> exit 2
        assert gl.main(["GOOG", "2026-12-01", "--check", str(draft), "--no-write"]) == 2
        assert not (ev / "GOOG_2026-12-01.gaps.json").exists()

        # Brief without decisive keywords -> exit 1
        (draft / "0_brief.md").write_text("# 简报\n仅写了价格。\n", encoding="utf-8")
        assert gl.main(["GOOG", "2026-12-01", "--check", str(draft), "--no-write"]) == 1
        assert "未声明" in capsys.readouterr().out

        # Add valid supplement + options calibration + declare unclassified channel -> exit 0
        (ev / "GOOG_2026-12-01.supplement.md").write_text("# 补充快照\nPE: 25.0\n", encoding="utf-8")
        (ev / "GOOG_2026-12-01.options.json").write_text(
            json.dumps({"status": "calibrated"}), encoding="utf-8"
        )
        (draft / "0_brief.md").write_text("# 简报\n已说明 unknown_chan 缺口。\n", encoding="utf-8")
        assert gl.main(["GOOG", "2026-12-01", "--check", str(draft)]) == 0
        assert (ev / "GOOG_2026-12-01.gaps.json").exists()

    def test_missing_evidence_returns_error_exit_1(self, tmp_path, monkeypatch):
        _setup_ev_env(tmp_path, monkeypatch)
        assert gl.main(["NOPE", "2026-12-01", "--no-write"]) == 1
