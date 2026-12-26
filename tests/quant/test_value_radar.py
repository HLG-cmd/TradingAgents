# created: 2026-12-26
# usage: ./.venv/Scripts/python.exe -m pytest tests/quant/test_value_radar.py -q
"""双引擎·双轨「优质被低估」排雷选股雷达（核心引擎/适配器/HTML看板/CLI）纯离线单测。"""
from __future__ import annotations

import csv

import pytest

from quant import (
    value_radar as vr,
    value_radar_core as core,
    value_radar_data as vdata,
    value_radar_html as vhtml,
)


def _bull_closes(n: int = 30, start: float = 100.0, step: float = 0.2) -> tuple[float, ...]:
    """温和上行、不超买且低波的日收盘序列，稳定通过铁律 62。"""
    return tuple(round(start + i * step, 2) for i in range(n))


def _bear_closes(n: int = 30, start: float = 120.0, step: float = 0.4) -> tuple[float, ...]:
    """持续下行的日收盘序列，稳定触发铁律 62 左侧观察。"""
    return tuple(round(start - i * step, 2) for i in range(n))


def _good_us_garp(**overrides) -> core.StockMetrics:
    base = {
        "ticker": "ACME",
        "market": "US",
        "name": "Acme Tech",
        "sector": "Technology",
        "industry": "Software",
        "price": 105.8,
        "market_cap": 25e9,
        "daily_turnover": 120e6,
        "pe_ttm": 18.0,
        "pe_norm": 18.5,
        "pb": 3.5,
        "roe_pct": 22.0,
        "roic_pct": 16.5,
        "net_margin_pct": 20.0,
        "debt_assets_pct": 32.0,
        "ocf_ni_ratio": 1.18,
        "fcf_yield_pct": 5.2,
        "div_yield_pct": 0.8,
        "rev_cagr3_pct": 14.5,
        "ni_cagr3_pct": 16.0,
        "drawdown_52w_pct": -15.0,
        "ret_20d_pct": 3.5,
        "bench_ret_20d_pct": 1.0,
        "closes": _bull_closes(),
        "eq_ok": True,
        "data_sources": ("yfinance", "earnings_quality", "sec_edgar"),
    }
    base.update(overrides)
    return core.StockMetrics(**base)


def _good_cn_value(**overrides) -> core.StockMetrics:
    base = {
        "ticker": "600036.SS",
        "market": "CN",
        "name": "招商银行",
        "sector": "银行",
        "industry": "股份制银行",
        "price": 44.09,
        "market_cap": 11000e8,
        "daily_turnover": 33e8,
        "pe_ttm": 7.3,
        "pe_norm": 7.4,
        "pb": 0.94,
        "pb_pct_5y": 28.0,
        "roe_pct": 14.2,
        "net_margin_pct": 38.0,
        "div_yield_pct": 4.8,
        "payout_ratio_pct": 35.0,
        "fcf_yield_pct": None,
        "np_to_cut_ratio": 1.01,
        "ret_20d_pct": 2.0,
        "bench_ret_20d_pct": 0.5,
        "closes": _bull_closes(start=40.0, step=0.12),
        "hithink_pe_ttm": 7.27,
        "hithink_pb": 0.94,
        "data_sources": ("westock", "hithink"),
    }
    base.update(overrides)
    return core.StockMetrics(**base)


@pytest.mark.unit
class TestValueRadarCoreFunnel:
    def test_clean_us_garp_passes_with_bull_gate_and_attribution(self):
        # 3 家同行业，ACME 相对同行 PE 折价
        peers = [
            _good_us_garp(ticker="ACME", pe_ttm=16.0, pe_norm=16.5),
            _good_us_garp(ticker="PEER1", pe_ttm=26.0, pe_norm=26.0),
            _good_us_garp(ticker="PEER2", pe_ttm=32.0, pe_norm=32.0),
        ]
        out = core.run_radar_funnel(peers, as_of="2026-12-26", us_rf_yield_pct=4.2)
        acme = next(r for r in out.garp_rows if r.ticker == "ACME")
        assert acme.garp_passed is True
        assert acme.regime_status == "ALLOW_BULL"
        assert acme.regime_label == "右侧确认"
        assert "错杀成长型" in acme.attribution_tags
        assert "行业折价" in acme.attribution_tags
        assert acme.vs_sector_pe_pct is not None and acme.vs_sector_pe_pct < 0
        assert "wb_analysis/collect.py ACME" in acme.deep_dive_cmd

    def test_left_side_downtrend_marks_watch_left_without_dropping_candidate(self):
        m = _good_us_garp(ticker="LEFT", closes=_bear_closes(), ret_20d_pct=-8.0, bench_ret_20d_pct=1.0)
        out = core.run_radar_funnel([m], as_of="2026-12-26")
        assert len(out.garp_rows) == 1
        row = out.garp_rows[0]
        assert row.regime_status == "WATCH_LEFT"
        assert row.regime_label == "左侧观察"
        assert any("TREND_BROKEN" in v for v in row.regime_vetoes)

    def test_cn_financial_isolated_from_garp_but_passes_deep_value(self):
        bank = _good_cn_value()
        out = core.run_radar_funnel([bank], as_of="2026-12-26", cn_rf_yield_pct=1.52)
        assert not out.garp_rows
        assert len(out.value_rows) == 1
        r = out.value_rows[0]
        assert r.sector_bucket == "financial"
        assert r.div_spread_pct == pytest.approx(3.28, abs=0.01)
        assert "破净防御" in r.attribution_tags
        assert "高息奶牛" in r.attribution_tags
        assert "PEG合理" not in r.attribution_tags  # 未过 GARP 的标的不得泄露 GARP 标签
        assert "collect_a_stock.py --ticker 600036.SS" in r.deep_dive_cmd

    def test_red_flags_catch_fake_cheap_traps(self):
        # 1) 美股收益质量 FAIL (DUOL/GOOG 风格)
        bad_eq = _good_us_garp(ticker="DUOLX", eq_ok=False, eq_reasons=("一次性税收收益占净利 56%",))
        # 2) A 股归母/扣非 >= 1.25 剔除
        bad_cut = _good_cn_value(ticker="600111.SS", np_to_cut_ratio=1.35)
        # 3) 缩股假高 ROE (净利率/ROE > 1.8)
        bad_roe = _good_us_garp(ticker="SHRINK", net_margin_pct=45.0, roe_pct=20.0)
        # 4) 周期顶点陷阱 (低 PE + 高 5Y PB 分位)
        bad_cyc = _good_cn_value(
            ticker="601919.SS", sector="航运", industry="航运",
            pe_ttm=6.5, pe_norm=6.5, pb_pct_5y=82.0, ocf_ni_ratio=1.2, fcf_yield_pct=8.0,
        )
        # 5) 现金含金量不足 (非金融 OCF/净利 < 0.8)
        bad_ocf = _good_us_garp(ticker="PAPER", ocf_ni_ratio=0.45)
        # 6) ST 股
        bad_st = _good_cn_value(ticker="000999.SZ", name="*ST测试")

        out = core.run_radar_funnel([bad_eq, bad_cut, bad_roe, bad_cyc, bad_ocf, bad_st], as_of="2026-12-26")
        assert out.garp_rows == [] and out.value_rows == []
        by_tk = {r.ticker: "；".join((*r.garp_reasons, *r.value_reasons)) for r in out.rejected_rows}
        assert "收益质量FAIL" in by_tk["DUOLX"]
        assert "非经常损益占比过高" in by_tk["600111.SS"]
        assert "缩股/杠杆ROE失真" in by_tk["SHRINK"]
        assert "周期顶点低PE陷阱" in by_tk["601919.SS"]
        assert "现金含金量不足" in by_tk["PAPER"]
        assert "ST/退市风险股" in by_tk["000999.SZ"]

    def test_soft_warnings_for_cn_cut_ratio_and_hithink_pe_divergence(self):
        m = _good_cn_value(np_to_cut_ratio=1.15, pe_ttm=7.3, hithink_pe_ttm=10.5)
        out = core.run_radar_funnel([m], as_of="2026-12-26", cn_rf_yield_pct=1.52)
        assert len(out.value_rows) == 1
        ws = "；".join(out.value_rows[0].warnings)
        assert "扣非偏离警示" in ws
        assert "双源PE口径差异" in ws


@pytest.mark.unit
class TestValueRadarDataAdapters:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("600519", ("600519.SS", "sh600519")),
            ("600519.SH", ("600519.SS", "sh600519")),
            ("sh600519", ("600519.SS", "sh600519")),
            ("000651.SZ", ("000651.SZ", "sz000651")),
            ("sz000651", ("000651.SZ", "sz000651")),
            ("430001", ("430001.BJ", "bj430001")),
        ],
    )
    def test_normalize_cn_code(self, raw, expected):
        assert vdata.normalize_cn_code(raw) == expected

    def test_normalize_cn_code_rejects_invalid(self):
        with pytest.raises(ValueError):
            vdata.normalize_cn_code("NVDA")

    def test_us_dividend_yield_avoids_100x_ambiguity(self):
        assert vdata._us_dividend_yield_pct({"dividendRate": 3.0, "dividendYield": 3.0}, 100.0) == 3.0
        assert vdata._us_dividend_yield_pct({"trailingAnnualDividendYield": 0.032}, 100.0) == 3.2
        assert vdata._us_dividend_yield_pct({"dividendYield": 2.85}, 100.0) == 2.85

    def test_parse_westock_finance_tables(self):
        md = (
            "**利润表**\n\n| EndDate | ROIC | ORComGrowRate3Y |\n| --- | --- | --- |\n| 2026-09-30 | 18.5 | 12.1 |\n\n"
            "**资产负债表**\n\n| EndDate | DebtAssetsRatio |\n| --- | --- |\n| 2026-09-30 | 25.4 |\n\n"
            "**现金流量表**\n\n| EndDate | FCFE | NetOperateCashFlowTTM |\n| --- | --- | --- |\n| 2026-09-30 | 500 | 800 |\n"
        )
        inc, bal, cf = vdata.parse_westock_finance_tables(md)
        assert inc["ROIC"] == "18.5" and inc["ORComGrowRate3Y"] == "12.1"
        assert bal["DebtAssetsRatio"] == "25.4"
        assert cf["FCFE"] == "500" and cf["NetOperateCashFlowTTM"] == "800"

    def test_cache_roundtrip_and_stale_purge(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        old = tmp_path / "value_radar_cn_hs300_2026-12-20_aaaaaaaa.json"
        old.write_text("{}", encoding="utf-8")
        new_p = vdata._cache_path("cn", "hs300", "2026-12-26", "seed")
        item = _good_cn_value()
        vdata._save_cached(new_p, [item], {"cn_rf_yield_pct": 1.52})
        assert not old.exists()  # 旧日期缓存被自动清理
        loaded = vdata._load_cached(new_p)
        assert loaded is not None
        items, meta = loaded
        assert len(items) == 1 and items[0].ticker == "600036.SS"
        assert meta["cn_rf_yield_pct"] == 1.52

    def test_empty_items_never_saved_and_system_proxy_sync(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vdata, "CACHE_DIR", tmp_path)
        p = vdata._cache_path("us", "sp500_core", "2026-12-26", "empty")
        vdata._save_cached(p, [], {"universe_size": 99})
        assert not p.exists()

        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        monkeypatch.setattr(vdata.urllib.request, "getproxies", lambda: {"http": "http://127.0.0.1:9999"})
        applied = vdata._sync_system_proxy_env()
        assert applied == {"HTTP_PROXY": "http://127.0.0.1:9999", "HTTPS_PROXY": "http://127.0.0.1:9999"}
        # 已设置环境变量时绝不覆盖
        monkeypatch.setenv("HTTPS_PROXY", "http://custom:8080")
        assert vdata._sync_system_proxy_env() == {}

    def test_batch_hithink_valuations_offline_and_unconfigured(self, monkeypatch):
        monkeypatch.setattr(vdata, "hithink_configured", lambda: False)
        assert vdata._batch_hithink_valuations([("600519.SS", "sh600519")]) == {}

        class _FakeClient:
            daily_limited = False

            def a_share_valuation(self, codes):
                return {"item": [{"thscode": "600519.SH", "pe_ttm": 23.3, "pb_mrq": 7.06, "ps_ttm": 10.9, "pcf_ttm": 17.8}]}

        monkeypatch.setattr(vdata, "hithink_configured", lambda: True)
        monkeypatch.setattr(vdata, "HithinkClient", _FakeClient)
        got = vdata._batch_hithink_valuations([("600519.SS", "sh600519")])
        assert got["600519.SS"]["pe_ttm"] == 23.3 and got["600519.SS"]["pb"] == 7.06

    def test_fetch_one_cn_deep_offline_mock(self, monkeypatch):
        def _fake_westock(cmd):
            if cmd[0] == "quote":
                return "| name | price | total_market_cap | amount | pe_ratio | pb_ratio | dividend_ratio_ttm | high_52week | chg_20d | chg_60d |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n| 测试消费 | 50.0 | 50000000000 | 200000000 | 14.0 | 2.1 | 3.6 | 60.0 | 4.0 | 8.0 |"
            if cmd[0] == "profile":
                return "| sector | industry |\n| --- | --- |\n| 食品饮料 | 食品饮料 |"
            if cmd[0] == "finance":
                return (
                    "**利润表**\n| EndDate | ROETTM | ROIC | NetProfitRatio | ORComGrowRate3Y | NPPCCGrowRate3Y | NPParentCompanyOwners | NPDeductNonRecurringPL | NPParentCompanyOwnersTTM | DividendTTM |\n"
                    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
                    "| 2026-09-30 | 18.0 | 15.0 | 20.0 | 11.0 | 12.0 | 3600000000 | 3500000000 | 3600000000 | 1800000000 |\n"
                    "**资产负债表**\n| EndDate | DebtAssetsRatio |\n| --- | --- |\n| 2026-09-30 | 28.0 |\n"
                    "**现金流量表**\n| EndDate | FCFE | NetOperateCashFlowTTM |\n| --- | --- |\n| 2026-09-30 | 3000000000 | 4000000000 |"
                )
            if cmd[0] == "kline":
                rows = [f"| 2026-12-{25 - i:02d} | {50.0 - i * 0.2:.2f} |" for i in range(25)]
                return "| date | last |\n| --- | --- |\n" + "\n".join(rows)
            return ""

        monkeypatch.setattr(vdata, "run_westock", _fake_westock)
        m = vdata._fetch_one_cn_deep("600888.SS", "sh600888", "2026-12-25", 1.0, 22.0, {"pe_ttm": 14.1, "pb": 2.1})
        assert m is not None
        assert m.ticker == "600888.SS" and m.roic_pct == 15.0
        assert m.ocf_ni_ratio == pytest.approx(40 / 36, abs=0.02)
        assert m.fcf_yield_pct == pytest.approx(6.0, abs=0.01)
        assert m.np_to_cut_ratio == pytest.approx(36 / 35, abs=0.01)
        assert m.closes[0] < m.closes[-1]  # 旧→新升序


@pytest.mark.unit
class TestValueRadarHtmlCsvAndCli:
    def test_html_self_contained_xss_safe_and_csv_utf8_sig(self, tmp_path):
        items = [
            _good_us_garp(ticker="ACME", name="Acme </script><b>X</b>"),
            _good_cn_value(),
            _good_us_garp(ticker="BAD1", eq_ok=False, eq_reasons=("负税50%",)),
        ]
        out = core.run_radar_funnel(items, as_of="2026-12-26", cn_rf_yield_pct=1.5236, us_rf_yield_pct=4.25)
        doc = vhtml.render_radar_html(out)
        assert "<!DOCTYPE html>" in doc
        assert "Content-Security-Policy" in doc
        assert "http://" not in doc and "https://" not in doc
        assert "</script><b>X</b>" not in doc  # 已安全转义
        assert "GARP 稳健成长低估" in doc and "高息深价值现金奶牛" in doc and "排雷淘汰审计" in doc
        assert "wb_analysis/collect.py ACME" in doc

        paths = vhtml.export_radar_csvs(out, tmp_path, "test_radar")
        cand_raw = paths["candidates_csv"].read_bytes()
        rej_raw = paths["rejected_csv"].read_bytes()
        assert cand_raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in cand_raw
        assert rej_raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in rej_raw
        rows = list(csv.reader(paths["candidates_csv"].read_text(encoding="utf-8-sig").splitlines()))
        assert rows[0][0] == "市场" and len(rows) == 3  # header + ACME + 600036.SS

    def test_cli_splits_tickers_and_writes_artifacts(self, tmp_path, monkeypatch):
        cn, us = vr._split_custom_tickers("600519.SS,NVDA,000651,MSFT", "both")
        assert cn == ["600519.SS", "000651"] and us == ["NVDA", "MSFT"]

        monkeypatch.setattr(
            vr, "fetch_cn_metrics",
            lambda **k: ([_good_cn_value()], {"pool": "custom", "universe_size": 1, "cn_rf_yield_pct": 1.52, "bench_20d_pct": 0.5, "hithink_matched": 1}),
        )
        monkeypatch.setattr(
            vr, "fetch_us_metrics",
            lambda **k: ([_good_us_garp()], {"pool": "custom", "universe_size": 1, "deep_audited": 1, "us_rf_yield_pct": 4.2, "bench_20d_pct": 1.0}),
        )
        rc = vr.run_cli(["--market", "both", "--date", "2026-12-26", "--out-dir", str(tmp_path)])
        assert rc == 0
        assert (tmp_path / "value_radar_both_2026-12-26.html").is_file()
        assert (tmp_path / "value_radar_both_2026-12-26_candidates.csv").is_file()
        assert (tmp_path / "value_radar_both_2026-12-26_rejected.csv").is_file()
