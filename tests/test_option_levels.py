"""`wb_analysis/_option_levels.py` 离线单测（零网络、手算可复核）。

锁定全部数学公式与工程护栏：
1. 标准 Max Pain 解析解与平局就近现价规则；
2. Call OI 阻力墙（`>= spot*0.99`）与 Put OI 支撑墙（`<= spot*1.01`）选取、占比及突破/跌破标记；
3. 峰值 Gamma 磁吸位与净 Gamma 符号（正磁吸 vs 负放大）；
4. 低流动性（`< MIN_EXPIRY_OI`）与上游 `oi_unreliable=True` 严格屏蔽（铁律 3/41）；
5. 多到期日汇总：区分近月、7–60 天最大 OI 主力到期日与 45 天聚合（剔除 90 天远月），并自动清理临时 map；
6. Markdown 渲染 ↔ `parse_oi_walls_summary` 往返解析、零裸英文五档评级词泄露、`_derive_stock._print_option_oi_walls` 输出。
"""
from __future__ import annotations

import pandas as pd
import pytest

from wb_analysis import _contract, _derive_stock, _option_levels as ol


@pytest.mark.unit
class TestOptionLevelsMath:
    """单到期日 Max Pain、OI 墙、Gamma 磁吸与边界护栏。"""

    def test_max_pain_and_call_put_walls_exact_math(self):
        # 手算验证：行权价 90 / 100 / 110，spot = 100
        # Call OI: 90→100, 100→500, 110→1200  (总 1800)
        # Put  OI: 90→1500, 100→400, 110→100  (总 2000)
        # Payout/100:
        #   S=90 : Call=0, Put=(100-90)*400 + (110-90)*100 = 6000
        #   S=100: Call=(100-90)*100=1000, Put=(110-100)*100=1000 → 总 2000 (最小！)
        #   S=110: Call=(110-90)*100 + (110-100)*500 = 7000, Put=0 → 总 7000
        call_oi = {90.0: 100, 100.0: 500, 110.0: 1200}
        put_oi = {90.0: 1500, 100.0: 400, 110.0: 100}
        call_g = {90.0: 0.01, 100.0: 0.05, 110.0: 0.02}
        put_g = {90.0: 0.02, 100.0: 0.04, 110.0: 0.01}

        res = ol.compute_expiry_oi_levels(call_oi, put_oi, spot=100.0, call_gamma=call_g, put_gamma=put_g)
        assert res is not None
        assert res["max_pain"] == pytest.approx(100.0)
        assert res["max_pain_payout"] == pytest.approx(200_000.0)
        assert res["call_wall"] == pytest.approx(110.0)
        assert res["call_wall_oi"] == 1200
        assert res["call_wall_share_pct"] == pytest.approx(66.7)
        assert res["call_wall_dist_pct"] == pytest.approx(10.0)
        assert res["call_wall_below_spot"] is False
        assert res["put_wall"] == pytest.approx(90.0)
        assert res["put_wall_oi"] == 1500
        assert res["put_wall_share_pct"] == pytest.approx(75.0)
        assert res["put_wall_dist_pct"] == pytest.approx(-10.0)
        assert res["put_wall_above_spot"] is False
        # Gross gamma: 90→31, 100→41 (最大！), 110→25
        assert res["gamma_pin_strike"] == pytest.approx(100.0)
        # Net gamma: (100*0.01+500*0.05+1200*0.02)=50 vs (1500*0.02+400*0.04+100*0.01)=47 → positive_pinning
        assert res["net_gex_sign"] == "positive_pinning"

    def test_breached_wall_flags_and_illiquid_guard(self):
        # 全部 Call OI 在现价下方（已突破阻力墙），全部 Put OI 在现价上方（已跌破支撑墙）
        res = ol.compute_expiry_oi_levels(
            call_oi={80.0: 300, 85.0: 200},
            put_oi={115.0: 400, 120.0: 100},
            spot=100.0,
        )
        assert res is not None
        assert res["call_wall"] == pytest.approx(80.0) and res["call_wall_below_spot"] is True
        assert res["put_wall"] == pytest.approx(115.0) and res["put_wall_above_spot"] is True

        # 总 OI < 100 时返回 None，拒绝伪造墙位
        assert ol.compute_expiry_oi_levels({100.0: 20}, {95.0: 30}, spot=100.0) is None
        assert ol.compute_expiry_oi_levels({100.0: 500}, {}, spot=100.0) is None  # 仅 1 个行权价

    def test_active_wall_filters_deep_otm_lottery_strikes(self):
        # 现价 156.67：深虚值 $80 Put (-49%) 与 $220 Call (+40%) 虽然张数最大，但属于尾部廉价彩票，
        # 活跃支撑/阻力墙必须锁定 ±25% 带内的真实主力墙 $150 Put 与 $170 Call（全链 Top-3 仍保留 $80/$220）
        res = ol.compute_expiry_oi_levels(
            call_oi={170.0: 160_000, 220.0: 400_000},
            put_oi={80.0: 250_000, 150.0: 170_000},
            spot=156.67,
        )
        assert res is not None
        assert res["put_wall"] == pytest.approx(150.0)
        assert res["call_wall"] == pytest.approx(170.0)
        assert res["top_puts"][0][0] == pytest.approx(80.0)
        assert res["top_calls"][0][0] == pytest.approx(220.0)

    def test_extract_oi_and_gamma_maps_cleans_nan_and_aggregates_duplicates(self):
        df = pd.DataFrame({
            "strike": [100.0, 100.0, 105.0, 110.0, None],
            "openInterest": [200, 50, float("nan"), 0, 100],
            "gamma": [0.03, 0.035, 0.02, 0.01, 0.01],
        })
        oi_m, g_m = ol.extract_oi_and_gamma_maps(df)
        assert oi_m == {100.0: 250.0}
        assert g_m == {100.0: 0.035}


@pytest.mark.unit
class TestAggregateMarkdownAndDeriveIntegration:
    """多到期日汇总、OI 不可信屏蔽、Markdown 往返解析与 `_derive_stock` 集成。"""

    def _prof(self, expiry: str, days: int, call_oi: dict[float, float], put_oi: dict[float, float], spot: float):
        return {
            "expiry": expiry,
            "days": days,
            "oi_levels": ol.compute_expiry_oi_levels(call_oi, put_oi, spot),
            "_call_oi_map": dict(call_oi),
            "_put_oi_map": dict(put_oi),
            "_call_gamma_map": {},
            "_put_gamma_map": {},
        }

    def test_summarize_picks_primary_monthly_aggregates_45d_and_cleans_temp_maps(self):
        spot = 150.0
        profs = [
            # 近月周权（4天，小 OI）
            self._prof("2026-12-06", 4, {150.0: 100, 155.0: 200}, {145.0: 200, 150.0: 100}, spot),
            # 主力月权（18天，大 OI）
            self._prof("2026-12-20", 18, {150.0: 1000, 160.0: 5000}, {140.0: 4000, 150.0: 1000}, spot),
            # 远月（90天，超 45 天聚合窗，不入 agg_45d）
            self._prof("2027-03-02", 90, {200.0: 99999}, {100.0: 99999}, spot),
        ]
        summary = ol.summarize_option_oi_walls(profs, spot, oi_unreliable=False, agg_max_days=45)
        assert summary is not None
        assert summary["near_expiry"]["expiry"] == "2026-12-06"
        assert summary["primary_expiry"]["expiry"] == "2026-12-20"
        assert summary["primary_expiry"]["call_wall"] == pytest.approx(160.0)
        assert summary["primary_expiry"]["put_wall"] == pytest.approx(140.0)
        assert summary["agg_45d"]["n_expiries"] == 2
        assert summary["agg_45d"]["call_wall"] == pytest.approx(160.0)  # 90天 200 墙未渗入
        # 临时 map 必须被弹出，避免写进 JSON
        assert all("_call_oi_map" not in p and "_put_oi_map" not in p for p in profs)

    def test_oi_unreliable_suppresses_walls_and_clears_profile_levels(self):
        profs = [self._prof("2026-12-20", 18, {150.0: 1000, 160.0: 5000}, {140.0: 4000}, 150.0)]
        assert ol.summarize_option_oi_walls(profs, 150.0, oi_unreliable=True) is None
        assert "oi_levels" not in profs[0]
        md_lines = ol.format_oi_walls_markdown(None, oi_unreliable=True)
        assert any("已屏蔽" in ln for ln in md_lines)

    def test_markdown_roundtrip_zero_bare_ratings_and_derive_print(self, capsys):
        spot = 150.0
        profs = [self._prof("2026-12-20", 18, {150.0: 1000, 160.0: 5000}, {140.0: 4000, 150.0: 1000}, spot)]
        summary = ol.summarize_option_oi_walls(profs, spot)
        md_text = "\n".join(ol.format_oi_walls_markdown(summary))

        # 严禁泄露五档英文评级词
        assert _contract.FIVE_RE.findall(md_text) == []

        parsed = ol.parse_oi_walls_summary(md_text)
        assert parsed is not None
        assert parsed["primary_expiry"] == "2026-12-20"
        assert parsed["put_wall"] == pytest.approx(140.0)
        assert parsed["max_pain"] == pytest.approx(150.0)
        assert parsed["call_wall"] == pytest.approx(160.0)

        _derive_stock._print_option_oi_walls(md_text, close=155.0)
        out = capsys.readouterr().out
        assert "2026-12-20" in out
        assert "140.00" in out and "150.00" in out and "160.00" in out
