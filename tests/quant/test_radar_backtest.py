# created: 2026-12-30
# usage: ./.venv/Scripts/python.exe -m pytest tests/quant/test_radar_backtest.py -q
"""机构级双市场 PIT 回测引擎（零未来函数 / 精确成本换手 / 最大回撤恢复 / 退市折损 / IS-OOS / HTML）纯离线单测。"""
from __future__ import annotations

import pandas as pd
import pytest

from quant import (
    radar_backtest as rb,
    radar_backtest_html as rb_html,
    radar_backtest_metrics as rbm,
)


@pytest.mark.unit
class TestPitZeroLookAheadAndValuationMath:
    def test_cn_pit_snapshot_strictly_blocks_future_notice_date_and_restores_splits(self):
        # 模拟 300750.SZ：2022 年报在 2023-03-10 披露，2023 年报在 2024-03-16 披露，且 2023-04 发生 1.8 倍拆股
        rows = [
            {
                "REPORT_DATE": "2023-12-31 00:00:00", "NOTICE_DATE": "2024-03-16 00:00:00",
                "BPS": 44.94, "EPSJB": 10.06, "ROEJQ": 22.0, "XSJLL": 11.0, "ZCFZL": 60.0,
                "TOTALOPERATEREVE": 400e9, "PARENTNETPROFIT": 44e9, "KCFJCXSYJLR": 40e9, "NETCASH_OPERATE_PK": 90e9, "TOTAL_EQUITY_PK": 220e9,
            },
            {
                "REPORT_DATE": "2022-12-31 00:00:00", "NOTICE_DATE": "2023-03-10 00:00:00",
                "BPS": 67.34, "EPSJB": 7.18, "ROEJQ": 24.7, "XSJLL": 10.5, "ZCFZL": 62.0,
                "TOTALOPERATEREVE": 328e9, "PARENTNETPROFIT": 30.7e9, "KCFJCXSYJLR": 28.2e9, "NETCASH_OPERATE_PK": 61e9, "TOTAL_EQUITY_PK": 176.9e9,
            },
            {
                "REPORT_DATE": "2021-12-31 00:00:00", "NOTICE_DATE": "2022-04-22 00:00:00",
                "BPS": 36.26, "EPSJB": 3.82, "ROEJQ": 21.0, "XSJLL": 12.0, "ZCFZL": 60.0,
                "TOTALOPERATEREVE": 130e9, "PARENTNETPROFIT": 15.9e9, "KCFJCXSYJLR": 13.4e9, "NETCASH_OPERATE_PK": 42e9, "TOTAL_EQUITY_PK": 92.6e9,
            },
        ]
        # 在 2023-02-01（2022 年报尚未披露！NOTICE_DATE=2023-03-10）只能看到 2021 年报，绝不能泄漏 2022 年报！
        snap_before = rb.cn_pit_snapshot(rows, "2023-02-01", close_split_adj=218.57, fut_split=1.8, pb_hist=[])
        assert snap_before is not None and snap_before["report_date"] == "2021-12-31"
        # 在 2023-03-15（2022 年报已披露）：PB = 218.57*1.8 / 67.34 ≈ 5.84x，PE = PB / (NI_TTM/EndEquity) ≈ 33.66x（100% 拆股无关）
        snap_after = rb.cn_pit_snapshot(rows, "2023-03-15", close_split_adj=218.57, fut_split=1.8, pb_hist=[4.0, 4.5, 5.0, 5.5, 6.0, 6.5])
        assert snap_after is not None and snap_after["report_date"] == "2022-12-31"
        assert snap_after["pb_pit"] == pytest.approx(5.84, abs=0.05)
        assert snap_after["pe_pit"] == pytest.approx(33.66, abs=0.4)
        assert snap_after["np_to_cut_ratio"] == pytest.approx(1.09, abs=0.02)
        assert snap_after["pb_pct_5y"] == pytest.approx(66.7, abs=1.0)

        # 验证 5 月 Q1 调仓用 4 季滚动 TTM ROE，绝不出现白酒 Q1×4=80% 扭曲
        q1_rows = [
            {"REPORT_DATE": "2024-03-31", "NOTICE_DATE": "2024-04-28", "BPS": 20.0, "ROEJQ": 20.0, "PARENTNETPROFIT": 6e9, "KCFJCXSYJLR": 6e9, "TOTAL_EQUITY_PK": 30e9},
            {"REPORT_DATE": "2023-12-31", "NOTICE_DATE": "2024-04-20", "BPS": 18.0, "ROEJQ": 34.0, "PARENTNETPROFIT": 10e9, "KCFJCXSYJLR": 10e9, "TOTAL_EQUITY_PK": 28e9},
            {"REPORT_DATE": "2023-03-31", "NOTICE_DATE": "2023-04-28", "BPS": 17.0, "ROEJQ": 19.0, "PARENTNETPROFIT": 5e9, "KCFJCXSYJLR": 5e9, "TOTAL_EQUITY_PK": 26e9},
        ]
        # NI_TTM = 6 + 10 - 5 = 11B; avg_eq = (30+26)/2 = 28B -> ROE_TTM = 39.29% (绝非 Q1×4 = 80%)
        snap_q1 = rb.cn_pit_snapshot(q1_rows, "2024-05-02", close_split_adj=100.0, fut_split=1.0, pb_hist=[])
        assert snap_q1 is not None and 35.0 <= snap_q1["roe_pct"] <= 42.0

    def test_us_pit_snapshot_blocks_future_filed_and_stale_shares(self):
        facts = {
            "facts": {
                "us-gaap": {
                    "Revenues": {"units": {"USD": [
                        {"start": "2021-01-01", "end": "2021-12-31", "filed": "2022-02-15", "form": "10-K", "val": 100e9},
                        {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-02-15", "form": "10-K", "val": 120e9},
                    ]}},
                    "NetIncomeLoss": {"units": {"USD": [
                        {"start": "2021-01-01", "end": "2021-12-31", "filed": "2022-02-15", "form": "10-K", "val": 20e9},
                        {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-02-15", "form": "10-K", "val": 25e9},
                    ]}},
                    "StockholdersEquity": {"units": {"USD": [
                        {"end": "2021-12-31", "filed": "2022-02-15", "val": 100e9},
                        {"end": "2022-12-31", "filed": "2023-02-15", "val": 110e9},
                    ]}},
                    "Assets": {"units": {"USD": [
                        {"end": "2021-12-31", "filed": "2022-02-15", "val": 200e9},
                        {"end": "2022-12-31", "filed": "2023-02-15", "val": 220e9},
                    ]}},
                    "Liabilities": {"units": {"USD": [
                        {"end": "2021-12-31", "filed": "2022-02-15", "val": 100e9},
                        {"end": "2022-12-31", "filed": "2023-02-15", "val": 110e9},
                    ]}},
                    "CommonStockSharesOutstanding": {"units": {"shares": [
                        {"end": "2021-12-31", "filed": "2022-02-15", "form": "10-K", "val": 1e9},
                        {"end": "2022-12-31", "filed": "2023-02-15", "form": "10-K", "val": 1e9},
                    ]}},
                    "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                        {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-02-15", "form": "10-K", "val": 30e9},
                    ]}},
                    "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
                        {"start": "2022-01-01", "end": "2022-12-31", "filed": "2023-02-15", "form": "10-K", "val": 5e9},
                    ]}},
                }
            }
        }
        # 2023-02-15 当日盘后申报也不得提前看到（严格 filed < as_of）
        s_same = rb.us_pit_snapshot("TEST", facts, "2023-02-15", close_split_adj=300.0, fut_split=1.0, pb_hist=[])
        assert s_same is not None and s_same["report_date"] == "2021-12-31" and s_same["pe_pit"] == pytest.approx(15.0, abs=0.1)
        # 2023-03-01 已申报，PE = 300B / 25B = 12.0x，且同步算出 OCF/NI=1.20x、FCF收益率=8.33%
        s_post = rb.us_pit_snapshot("TEST", facts, "2023-03-01", close_split_adj=300.0, fut_split=1.0, pb_hist=[])
        assert s_post is not None and s_post["report_date"] == "2022-12-31" and s_post["pe_pit"] == pytest.approx(12.0, abs=0.1)
        assert s_post["ocf_ni_ratio"] == pytest.approx(1.2, abs=0.02) and s_post["fcf_yield_pct"] == pytest.approx(8.33, abs=0.05)

        # 拆股锚定 shares_end：若 2023-03-01 当日 2:1 拆股但最新股本是 2022-12-31（拆前），必须乘 2 得 PE=24.0x
        splits = pd.Series([2.0], index=pd.to_datetime(["2023-03-01"]))
        s_mkc = rb.us_pit_snapshot("MKC", facts, "2023-03-01", close_split_adj=300.0, fut_split=1.0, pb_hist=[], splits_series=splits)
        assert s_mkc is not None and s_mkc["pe_pit"] == pytest.approx(24.0, abs=0.1)


@pytest.mark.unit
class TestBacktestMetricsSimulationAndHtml:
    def test_mdd_recovery_exact_days_and_unrecovered_case(self):
        idx = pd.date_range("2022-01-03", periods=10, freq="B")
        # 峰=1.20 (day 2), 谷=0.90 (day 5, -25%), 创新高恢复=1.25 (day 8 -> 峰到恢复 6 交易日, 谷到恢复 3 交易日)
        eq = pd.Series([1.0, 1.1, 1.2, 1.0, 0.95, 0.90, 1.05, 1.15, 1.25, 1.30], index=idx)
        m = rbm.compute_mdd_and_recovery(eq)
        assert m["max_drawdown_pct"] == pytest.approx(-25.0, abs=0.01)
        assert m["peak_date"] == idx[2].strftime("%Y-%m-%d")
        assert m["trough_date"] == idx[5].strftime("%Y-%m-%d")
        assert m["recovery_date"] == idx[8].strftime("%Y-%m-%d")
        assert m["recovery_trading_days"] == 6 and m["trough_to_recovery_days"] == 3

        # 尚未恢复场景
        eq_unrec = pd.Series([1.0, 1.2, 0.8, 0.9, 1.0], index=idx[:5])
        m2 = rbm.compute_mdd_and_recovery(eq_unrec)
        assert m2["recovery_date"] is None and m2["recovery_trading_days"] is None

    def test_simulate_portfolio_exact_costs_turnover_delisting_haircut_and_is_oos_html(self, tmp_path):
        days = pd.date_range("2019-01-02", "2024-12-31", freq="B")
        # A 稳定上涨；B 中途在 2022-06 退市停止报价；Bench 温和上涨
        a_px = pd.Series([100.0 * (1.0005 ** i) for i in range(len(days))], index=days)
        b_vals = [100.0 * (0.9997 ** i) if d <= pd.Timestamp("2022-06-01") else float("nan") for i, d in enumerate(days)]
        b_px = pd.Series(b_vals, index=days)
        bench = pd.Series([100.0 * (1.0002 ** i) for i in range(len(days))], index=days)
        adj_df = pd.DataFrame({"A": a_px, "B": b_px})

        rebs = [pd.Timestamp(f"{yr}-{mo:02d}-01") for yr in range(2019, 2025) for mo in (3, 9)]

        def _sel(t0: pd.Timestamp) -> list[str]:
            # 2022-03 持有 A+B（触发 B 在期中 2022-06 退市并吃 -30% 残值折损），其余持有 A
            return ["A", "B"] if t0.year == 2022 and t0.month == 3 else ["A"]

        res = rbm.simulate_portfolio(
            rebs, _sel, adj_df, bench,
            cost_bps_one_way=50.0, min_slots=1, max_holdings=5, delist_haircut_pct=30.0, split_date="2023-01-01",
        )
        s = res["summary"]
        # 1) 初始建仓与调仓成本必须拉低费后净值（Gross > Net）
        assert s["total_gross_ret_pct"] > s["total_net_ret_pct"]
        assert s["annual_cost_drag_pct"] > 0.0
        # 2) 必须捕捉到 B 的期中退市并施加 -30% 残值惩罚
        assert len(res["delist_events"]) == 1 and res["delist_events"][0]["ticker"] == "B"
        # 3) 分自然年收益表覆盖 2019..2024
        yrs = [r["year"] for r in res["annual"]]
        assert yrs == [2019, 2020, 2021, 2022, 2023, 2024]
        # 4) IS & OOS 拆分均非空
        assert res["is_oos"]["in_sample"]["period_count"] >= 4
        assert res["is_oos"]["out_of_sample"]["period_count"] >= 3
        # 5) HTML 与 CSV 完整渲染无异常
        payload = {
            "as_of": "2024-12-31",
            "survivorship_disclosure": rb.SURVIVORSHIP_DISCLOSURE,
            "markets": [{
                "market": "US", "benchmark_label": "SPY", "universe_count": 2, "stress_count": 1,
                "cost_bps_one_way": 50.0, "split_date": "2023-01-01",
                "pit_rule": "SEC filed<=T", "rebalance_rule": "半年度",
                "fundamental_only": res, "with_timing": res,
            }],
        }
        html_doc = rb_html.render_backtest_html(payload)
        assert "<svg" in html_doc and "样本外 OOS" in html_doc and "幸存者偏差" in html_doc
        csvs = rb_html.export_backtest_csvs(payload, tmp_path, "bt_test")
        assert csvs["annual_csv"].is_file() and csvs["periods_csv"].is_file()

    def test_select_pit_holdings_enforces_red_flags_bank_cap_and_timing_gate_ablation(self):
        days = pd.date_range("2022-01-03", periods=70, freq="B")
        t0 = days[-1]
        bench = pd.Series([100.0 + i * 0.05 for i in range(70)], index=days)
        bull_s = pd.Series([100.0 + i * 0.20 for i in range(70)], index=days)
        bear_s = pd.Series([130.0 - i * 0.40 for i in range(70)], index=days)
        adj_df = pd.DataFrame({
            "GOOD_BULL": bull_s, "GOOD_BEAR": bear_s, "BAD_CUT": bull_s,
            "BAD_BANK": bull_s, "BK1": bull_s, "BK2": bull_s,
        })
        base_core = {"pe_pit": 14.0, "pe_norm_pit": 14.0, "pb_pit": 2.0, "pb_pct_5y": 30.0, "roe_pct": 18.0, "roe_med_5y_pct": 17.0, "net_margin_pct": 15.0, "debt_assets_pct": 35.0, "ocf_ni_ratio": 1.1, "np_to_cut_ratio": 1.02, "rev_cagr3_pct": 12.0, "ni_cagr3_pct": 14.0, "ni_yoy_pct": 10.0}
        snaps = {
            "GOOD_BULL": dict(base_core),
            "GOOD_BEAR": dict(base_core),
            "BAD_CUT": {**base_core, "np_to_cut_ratio": 1.45},
            "BAD_BANK": {"pe_pit": 6.5, "pe_norm_pit": 6.5, "pb_pit": 0.6, "roe_pct": 12.0, "npl_ratio_pct": 2.1, "provision_coverage_pct": 160.0},
            "BK1": {"pe_pit": 6.5, "pe_norm_pit": 6.5, "pb_pit": 0.85, "roe_pct": 14.5, "npl_ratio_pct": 0.8, "provision_coverage_pct": 350.0, "capital_adequacy_pct": 15.0},
            "BK2": {"pe_pit": 7.0, "pe_norm_pit": 7.0, "pb_pit": 0.90, "roe_pct": 13.5, "npl_ratio_pct": 0.9, "provision_coverage_pct": 320.0, "capital_adequacy_pct": 14.0},
        }
        meta = {
            "GOOD_BULL": ("电子", "消费电子", "好股牛"),
            "GOOD_BEAR": ("电子", "消费电子", "好股熊"),
            "BAD_CUT": ("电子", "消费电子", "扣非雷"),
            "BAD_BANK": ("银行", "银行", "坏银行"),
            "BK1": ("银行", "银行", "好行一"),
            "BK2": ("银行", "银行", "好行二"),
        }
        fund_only = rb.select_pit_holdings(snaps, t0, adj_prices=adj_df, bench_prices=bench, meta_map=meta, market="CN", eff_rf=2.5, apply_timing_gate=False, max_fin=1)
        with_time = rb.select_pit_holdings(snaps, t0, adj_prices=adj_df, bench_prices=bench, meta_map=meta, market="CN", eff_rf=2.5, apply_timing_gate=True, max_fin=1)
        assert "BAD_CUT" not in fund_only and "BAD_BANK" not in fund_only
        assert sum(1 for x in fund_only if x.startswith("BK")) == 1  # max_fin=1 生效
        assert "GOOD_BULL" in fund_only and "GOOD_BEAR" in fund_only
        assert "GOOD_BULL" in with_time and "GOOD_BEAR" not in with_time  # 时机门控剔除下行趋势股

    def test_us_bt_universe_excludes_dual_class_dups_and_alphabetical_bias(self, tmp_path, monkeypatch):
        fake_gics = {
            "GOOGL": ("Communication Services", "Interactive Media"),
            "GOOG": ("Communication Services", "Interactive Media"),
            "FOXA": ("Communication Services", "Broadcasting"),
            "FOX": ("Communication Services", "Broadcasting"),
            "MSFT": ("Technology", "Software"),
            "NVDA": ("Technology", "Semiconductors"),
            "AAPL": ("Technology", "Hardware"),
            "A_MID": ("Technology", "Hardware"),
            "B_MID": ("Technology", "Hardware"),
        }
        (tmp_path / "sp500_gics.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(rb, "CACHE_DIR", tmp_path)
        monkeypatch.setattr(rb, "get_latest_sp500", lambda: list(fake_gics))
        monkeypatch.setattr(rb, "_load_sp500_gics_map", lambda: fake_gics)
        picked, _, _ = rb._resolve_us_bt_universe(limit=4, include_stress=False)
        assert "GOOG" not in picked and "FOX" not in picked
        # SP_500_CORE 龙头 MSFT/NVDA/AAPL 必须优先入选，且不依赖本地 EDGAR 缓存
        assert {"AAPL", "MSFT", "NVDA"} & set(picked)

    def test_metrics_sortino_cash_turnover_oos_anchor_and_honest_red_verdict(self):
        """审计回归：目标下行偏差 Sortino、含现金腿换手 100%、OOS 跨年首日锚定、跑输且深回撤标 red 绝不挂绿框。"""
        days = pd.date_range("2022-01-03", "2023-12-29", freq="B")
        # 策略一路走弱(-30%)，基准上涨(+20%) -> 必须 verdict_level == "red"（绝不是误导绿框）
        strat_a = pd.Series([100.0 * (0.9992 ** i) for i in range(len(days))], index=days)
        bench = pd.Series([100.0 * (1.0004 ** i) for i in range(len(days))], index=days)
        adj_df = pd.DataFrame({"A": strat_a})
        rebs = [pd.Timestamp("2022-03-01"), pd.Timestamp("2022-09-01"), pd.Timestamp("2023-03-01"), pd.Timestamp("2023-09-01")]
        # 第1期满仓 A，第2期清仓转 100% 现金（验证单边换手=100%而非50%），第3期重新满仓 A
        res = rbm.simulate_portfolio(
            rebs, lambda t0: [] if (t0.year == 2022 and t0.month == 9) else ["A"],
            adj_df, bench, min_slots=1, cost_bps_one_way=10.0, split_date="2023-01-01",
        )
        assert res["periods"][1]["turnover_one_way"] == pytest.approx(1.0, abs=0.01)
        assert res["is_oos"]["verdict_level"] == "red"
        # OOS 起点必须锚定到 2022-12-30（不丢 2023 首个交易日收益）
        assert res["is_oos"]["out_of_sample"]["start_date"] == "2022-12-30"
        # 水下回撤分桶下采样必须保留精确最小回撤
        _, dd_ys = rb_html._downsample_series(res["net_equity"].index, res["net_equity"], step=10, is_dd=True)
        assert min(dd_ys) == pytest.approx(res["summary"]["mdd"]["max_drawdown_pct"], abs=0.05)


