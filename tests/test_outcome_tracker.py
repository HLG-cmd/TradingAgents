"""`wb_analysis/_outcome_tracker.py` 离线单测（零网络、零外部 API）。

锁定历史报告后验胜率与回测追踪器的核心金融与工程口径：
1. 标的符号映射：`SKHY` 保留美股美元标的（不误映为韩元 `000660.KS`），A 股/港股/韩股/美股指数按市场配对基准；
2. 结论价位抽取：过滤 `2×ATR`、`≤5 个交易日`、`2026-11-20`、百分比等噪声，按「终审优先、交易员兜底」择取量纲兼容价格；
3. 零前视偏差回测：周末基准日回落至周五收盘，按交易日计算 `+5D/+10D/+20D` 收益与日期对齐基准 Alpha；
4. 同交易日去重：周五与周六锚定同一 `base_date` 的复跑只保留最新一笔计入胜率分母；
5. 止损/目标位路径审计：区分真护盘 vs 扫损洗盘（`stop_whipsaw`），以及拆股/单位换算量纲隔离（`scale_mismatch`）；
6. 端到端离线运行：`extract_tree_signal`（含 `_source.zip` 回退）+ 缓存读写 + Markdown 渲染。
"""
from __future__ import annotations

import json
import zipfile
from datetime import date, timedelta

import pytest

from wb_analysis import _outcome_tracker as ot


def _make_bars(closes: list[float], start: str = "2026-10-05", spread: float = 0.01) -> list[ot.DailyBar]:
    """生成跳过周末的合成交易日日线序列。"""
    bars: list[ot.DailyBar] = []
    cur = date.fromisoformat(start)
    for c in closes:
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        bars.append(
            ot.DailyBar(
                dt=cur.isoformat(),
                open=round(c, 4),
                high=round(c * (1.0 + spread), 4),
                low=round(c * (1.0 - spread), 4),
                close=round(c, 4),
            )
        )
        cur += timedelta(days=1)
    return bars


@pytest.mark.unit
class TestSymbolAndDirectionMapping:
    """标的符号与市场基准配对、评级方向映射。"""

    @pytest.mark.parametrize(
        "ticker,expected",
        [
            ("NVDA", ("NVDA", "US", "SPY")),
            ("SKHY", ("SKHY", "US", "SPY")),
            ("NDX", ("^NDX", "US_INDEX", "SPY")),
            ("SPX", ("^GSPC", "US_INDEX", "SPY")),
            ("000660.KS", ("000660.KS", "KR", "^KS11")),
            ("0700.HK", ("0700.HK", "HK", "^HSI")),
            ("512400.SS", ("512400.SS", "CN", "510300.SS")),
            ("002242.SZ", ("002242.SZ", "CN", "510300.SS")),
            ("512170", ("512170.SS", "CN", "510300.SS")),
            ("300308", ("300308.SZ", "CN", "510300.SS")),
            ("sh518850", ("518850.SS", "CN", "510300.SS")),
            ("sz159915", ("159915.SZ", "CN", "510300.SS")),
        ],
    )
    def test_resolve_yf_symbol_maps_all_markets_accurately(self, ticker, expected):
        assert ot.resolve_yf_symbol(ticker) == expected

    @pytest.mark.parametrize(
        "rating,expected",
        [
            ("Buy", 1),
            ("Overweight", 1),
            ("Hold", 0),
            ("Underweight", -1),
            ("Sell", -1),
            ("", 0),
        ],
    )
    def test_rating_direction(self, rating, expected):
        assert ot.rating_direction(rating) == expected


@pytest.mark.unit
class TestLevelExtractionAndDedup:
    """价位抽取噪声过滤与按交易日去重逻辑。"""

    def test_extract_level_candidates_skips_atr_days_dates_and_pct(self):
        txt = (
            "**Entry Price**: 无触发不开仓（持有期 ≤5 个交易日，锚定 2026-11-23 收盘 124.28，回撤 -8.10%）\n"
            "**Stop Loss**: 试仓场景按 2×ATR 纪律设 63.77（算式：73.09 − 2×4.66 = 63.77）\n"
        )
        entry_cands = ot._extract_level_candidates(txt, "Entry Price")
        stop_cands = ot._extract_level_candidates(txt, "Stop Loss")
        assert 124.28 in entry_cands and 5.0 not in entry_cands and 2026.0 not in entry_cands
        assert stop_cands[0] == pytest.approx(63.77)

    def test_pick_level_prefers_pm_and_checks_scale(self):
        val, src = ot._pick_level([124.28], [120.0], base_close=125.0)
        assert val == pytest.approx(124.28) and src == "pm"

        # PM 字段只有非量纲噪声 2.0，交易员有合理价位 63.77 → 选量纲匹配的 63.77
        val2, src2 = ot._pick_level([2.0], [63.77], base_close=73.09)
        assert val2 == pytest.approx(63.77) and src2 == "trader"

    def test_mark_latest_per_day_dedups_weekend_rerun_on_same_base_date(self):
        rows = [
            {"canonical_symbol": "NVDA", "data_date": "2026-11-06", "base_date": "2026-11-06", "run_stamp": "20261106_200000", "tree": "NVDA_20261106_200000"},
            {"canonical_symbol": "NVDA", "data_date": "2026-11-07", "base_date": "2026-11-06", "run_stamp": "20261107_100000", "tree": "NVDA_20261107_100000"},
            {"canonical_symbol": "NVDA", "data_date": "2026-11-09", "base_date": "2026-11-09", "run_stamp": "20261109_200000", "tree": "NVDA_20261109_200000"},
        ]
        ot.mark_latest_per_day(rows)
        assert [r["is_latest_for_day"] for r in rows] == [False, True, True]


@pytest.mark.unit
class TestEvaluateSignalAndLevelAudit:
    """前瞻收益、相对基准 Alpha、方向命中率与止损路径审计。"""

    def test_bullish_and_bearish_returns_alpha_and_hit_flags(self):
        # 25 个交易日：基准日 idx=0 (2026-10-05) 收 100；+5D=110 (+10%), +10D=120 (+20%), +20D=130 (+30%)
        closes = [100.0] + [102.0, 104.0, 106.0, 108.0, 110.0] + [112.0, 114.0, 116.0, 118.0, 120.0] + [121.0 + i for i in range(10)]
        bars = _make_bars(closes, start="2026-10-05", spread=0.005)
        # 基准全程平盘 +5% (+5D), +10% (+10D), +10% (+20D)
        b_closes = [100.0] + [101.0, 102.0, 103.0, 104.0, 105.0] + [106.0, 107.0, 108.0, 109.0, 110.0] + [110.0] * 10
        bench = _make_bars(b_closes, start="2026-10-05", spread=0.002)

        sig_bull = {
            "ticker": "NVDA", "canonical_symbol": "NVDA", "market": "US", "benchmark": "SPY",
            "data_date": "2026-10-05", "tree": "NVDA_20261005_200000", "run_stamp": "20261005_200000",
            "pm_rating": "Overweight", "manager_rating": "Overweight", "trader_action": "Buy",
            "direction": 1, "entry_price": 100.0, "stop_loss": 92.0, "target_price": 115.0, "price_source": "pm",
        }
        res = ot.evaluate_signal(sig_bull, bars, bench)
        assert res["price_status"] == "ok"
        assert res["ret_5d_pct"] == pytest.approx(10.0)
        assert res["alpha_5d_pct"] == pytest.approx(5.0)
        assert res["hit_5d"] is True and res["alpha_hit_5d"] is True
        assert res["ret_10d_pct"] == pytest.approx(20.0)
        assert res["alpha_10d_pct"] == pytest.approx(10.0)
        assert res["first_hit"] == "target"
        assert res["target_hit"] is True and res["stop_hit"] is False and res["stop_whipsaw"] is False

        # 同一行情下看空（Underweight）必须判为未命中
        sig_bear = dict(sig_bull, pm_rating="Underweight", direction=-1)
        res_b = ot.evaluate_signal(sig_bear, bars, bench)
        assert res_b["hit_5d"] is False and res_b["alpha_hit_10d"] is False

        # Hold 不计入方向胜率（hit 字段保持空）
        sig_hold = dict(sig_bull, pm_rating="Hold", direction=0)
        res_h = ot.evaluate_signal(sig_hold, bars, bench)
        assert res_h["hit_5d"] == "" and res_h["hit_10d"] == ""

    def test_stop_whipsaw_vs_genuine_protection_and_scale_mismatch(self):
        # 场景 A：第 2 天跌破止损 94（low=93），但第 10 天反涨到 112 → stop_whipsaw=True
        bars_whip = _make_bars([100.0, 96.0, 93.5, 98.0, 102.0, 105.0, 108.0, 110.0, 112.0, 112.0], start="2026-10-05", spread=0.01)
        lvl_w = ot._evaluate_levels(bars_whip, base_idx=0, direction=1, stop_loss=94.0, target_price=125.0)
        assert lvl_w["level_status"] == "long_checked"
        assert lvl_w["first_hit"] == "stop" and lvl_w["stop_whipsaw"] is True

        # 场景 B：第 2 天跌破止损 94 后一路阴跌到 80 → 真护盘 stop_whipsaw=False
        bars_prot = _make_bars([100.0, 96.0, 92.0, 89.0, 86.0, 84.0, 82.0, 80.0], start="2026-10-05", spread=0.01)
        lvl_p = ot._evaluate_levels(bars_prot, base_idx=0, direction=1, stop_loss=94.0, target_price=120.0)
        assert lvl_p["first_hit"] == "stop" and lvl_p["stop_whipsaw"] is False

        # 场景 C：8:1 拆股或 USD/oz 换算导致量纲偏离 >2.5x → 隔离为 scale_mismatch，不误判止损
        lvl_m = ot._evaluate_levels(bars_prot, base_idx=0, direction=1, stop_loss=765.0, target_price=985.0)
        assert lvl_m["level_status"] == "scale_mismatch"
        assert lvl_m["stop_hit"] is None and lvl_m["target_hit"] is None


@pytest.mark.unit
class TestEndToEndOfflineAndZipFallback:
    """端到端离线追踪：`_source.zip` 回退、缓存读写与 Markdown 渲染。"""

    def test_run_tracker_offline_with_zip_fallback(self, tmp_path):
        reports = tmp_path / "reports"
        tree = reports / "NVDA" / "NVDA_20261006_200000"
        tree.mkdir(parents=True)
        (tree / "RUN.json").write_text(
            json.dumps({"ticker": "NVDA", "data_date": "2026-10-05"}), encoding="utf-8"
        )
        # 故意不在磁盘放切片 md，而是打包进 _source.zip，验证冷报告回退读取
        with zipfile.ZipFile(tree / "_source.zip", "w") as zf:
            zf.writestr("5_portfolio/decision.md", "**Rating**: Underweight\n**Stop Loss**: 108.00\n**Price Target**: 85.00\n")
            zf.writestr("2_research/manager.md", "**Recommendation**: Underweight\n")
            zf.writestr("3_trading/trader.md", "**Action**: Sell\nFINAL TRANSACTION PROPOSAL: **SELL**\n")

        cache = tmp_path / "outcome_prices.json"
        ot.save_price_cache(
            cache,
            {
                "NVDA": _make_bars([100.0, 98.0, 96.0, 94.0, 92.0, 90.0, 89.0, 88.0, 87.0, 86.0, 85.0], start="2026-10-05"),
                "SPY": _make_bars([100.0] * 11, start="2026-10-05"),
            },
        )
        rows, md = ot.run_tracker(
            reports_dir=reports, cache_path=cache, refresh=False, offline=True, write_outputs=False
        )
        assert len(rows) == 1
        assert rows[0]["pm_rating"] == "Underweight"
        assert rows[0]["ret_10d_pct"] == pytest.approx(-15.0)
        assert rows[0]["hit_10d"] is True
        assert rows[0]["level_status"] == "short_checked"
        assert rows[0]["first_hit"] == "target"
        assert "Outcome Scorecard" in md
        assert "Underweight" in md
