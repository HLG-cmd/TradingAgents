# lifecycle: reusable
# created: 2026-12-02
# usage: from wb_analysis._option_levels import compute_expiry_oi_levels, summarize_option_oi_walls, format_oi_walls_markdown   （库；不单独运行）
"""期权 OI 墙（Call Wall / Put Wall）与 Max Pain 机算模块（唯一定义源）。

## 解决什么（2026-12-02）
此前 `index_options.py` 已经拉回了完整的期权链（含全行权价 `openInterest` 与 CBOE `gamma`），
却只聚合了总 `P/C(OI)`，没有机算**关键持仓墙与到期磁吸位** ⇒ 技术面分析师与交易员定止损/目标位时
看不到「上方最大 Call OI 阻力墙」「下方最大 Put OI 支撑墙」与「Max Pain 磁吸中枢」。

本模块在**零额外网络请求**下，复算：
1. **Max Pain**：使全市场未平仓 Call + Put 到期总赔付金额最小的行权价；
2. **Call OI Wall（阻力墙）**：`strike >= spot * 0.99` 区间内 Call OI 最大的行权价（若全在现价下方则标示已突破）；
3. **Put OI Wall（支撑墙）**：`strike <= spot * 1.01` 区间内 Put OI 最大的行权价（若全在现价上方则标示已跌破）；
4. **Top-3 Call/Put OI 集中位** 与 **峰值 Gamma 磁吸位**（当期权链提供 `gamma` 时，如 CBOE 延迟链）；
5. **近月主力到期日（7–60 天内总 OI 最大）+ 45 天多到期日汇总结构**。

## 纪律（铁律 3 / 41）
- 当上游 `oi_unreliable=True`（如 yfinance OI 与成交量严重背离）或总 OI < `MIN_EXPIRY_OI` 时，
  **严禁**产出伪造墙位，必须返回 `None` 并显式声明屏蔽原因。
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

__all__ = [
    "MIN_EXPIRY_OI",
    "compute_expiry_oi_levels",
    "extract_oi_and_gamma_maps",
    "format_oi_walls_markdown",
    "parse_oi_walls_summary",
    "summarize_option_oi_walls",
]

#: 单到期日最低总 OI 门槛（张），低于此值视为流动性不足、不算 OI 墙。
MIN_EXPIRY_OI = 100
#: 活跃交易墙距现价最大半径（过滤 ±25% 之外的深虚值「彩票/尾部黑天鹅」大张数廉价合约，如 $80 Put）。
ACTIVE_WALL_MAX_DIST = 0.25

_WALL_SUMMARY_RE = re.compile(
    r"\[OPTION_OI_WALLS:\s*"
    r"primary=(?P<p_exp>[^\s(]+)\((?P<p_days>\d+)d\)\s+"
    r"put_wall=(?P<p_put>[\d.]+|-)\s+max_pain=(?P<p_mp>[\d.]+|-)\s+call_wall=(?P<p_call>[\d.]+|-)"
    r"(?:\s*\|\s*agg45d\s+put_wall=(?P<a_put>[\d.]+|-)\s+max_pain=(?P<a_mp>[\d.]+|-)\s+call_wall=(?P<a_call>[\d.]+|-))?"
    r"\]"
)


def _safe_pos_float(val: Any) -> float | None:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x) or x <= 0:
        return None
    return x


def extract_oi_and_gamma_maps(df: Any) -> tuple[dict[float, float], dict[float, float]]:
    """从期权单边 DataFrame 抽取 `{strike: openInterest}` 与 `{strike: gamma}`（跳过 NaN/非正值）。"""
    oi_map: dict[float, float] = {}
    gamma_map: dict[float, float] = {}
    if df is None or getattr(df, "empty", True):
        return oi_map, gamma_map
    cols = set(getattr(df, "columns", ()))
    if "strike" not in cols or "openInterest" not in cols:
        return oi_map, gamma_map
    has_gamma = "gamma" in cols
    strikes = df["strike"].tolist()
    ois = df["openInterest"].tolist()
    gammas = df["gamma"].tolist() if has_gamma else [None] * len(strikes)
    for k_raw, oi_raw, g_raw in zip(strikes, ois, gammas):
        k = _safe_pos_float(k_raw)
        oi = _safe_pos_float(oi_raw)
        if k is None or oi is None:
            continue
        k = round(k, 4)
        oi_map[k] = oi_map.get(k, 0.0) + oi
        g = _safe_pos_float(g_raw)
        if g is not None:
            gamma_map[k] = g
    return oi_map, gamma_map


def _calc_max_pain(
    call_oi: Mapping[float, float],
    put_oi: Mapping[float, float],
    spot: float,
) -> tuple[float | None, float | None]:
    """计算标准 Max Pain 行权价及其对应总名义赔付（按每张 100 股计）。"""
    strikes = sorted(set(call_oi) | set(put_oi))
    if len(strikes) < 2:
        return None, None
    best_strike: float | None = None
    best_payout: float | None = None
    for settle in strikes:
        c_pay = sum((settle - k) * oi for k, oi in call_oi.items() if settle > k)
        p_pay = sum((k - settle) * oi for k, oi in put_oi.items() if k > settle)
        payout = (c_pay + p_pay) * 100.0
        if best_payout is None or payout < best_payout - 1e-6 or (
            abs(payout - best_payout) <= 1e-6
            and best_strike is not None
            and abs(settle - spot) < abs(best_strike - spot)
        ):
            best_payout = payout
            best_strike = settle
    return best_strike, (round(best_payout, 2) if best_payout is not None else None)


def _pick_wall(
    oi_map: Mapping[float, float],
    spot: float,
    *,
    is_call: bool,
) -> tuple[float | None, int, float | None, bool, list[tuple[float, int]]]:
    """挑选主 OI 墙与全链 Top-3 持仓行权价。

    Call Wall 优先在活跃阻力带 `[spot*0.99, spot*(1+0.25)]` 选取（过滤深虚值廉价彩票合约）；
    Put Wall 优先在活跃支撑带 `[spot*(1-0.25), spot*1.01]` 选取；
    若活跃带为空则依次回退至同侧全区间、全链最大 OI（仅全链同侧为空时置 `breached=True`）。
    """
    if not oi_map:
        return None, 0, None, False, []
    total = sum(oi_map.values())
    ranked_all = sorted(oi_map.items(), key=lambda kv: (-kv[1], abs(kv[0] - spot)))
    top3 = [(round(k, 2), int(round(v))) for k, v in ranked_all[:3]]

    active = (
        [(k, v) for k, v in ranked_all if spot * 0.99 <= k <= spot * (1.0 + ACTIVE_WALL_MAX_DIST)]
        if is_call
        else [(k, v) for k, v in ranked_all if spot * (1.0 - ACTIVE_WALL_MAX_DIST) <= k <= spot * 1.01]
    )
    wide = (
        [(k, v) for k, v in ranked_all if k >= spot * 0.99]
        if is_call
        else [(k, v) for k, v in ranked_all if k <= spot * 1.01]
    )
    breached = not wide
    chosen_k, chosen_oi = active[0] if active else (wide[0] if wide else ranked_all[0])
    share = round(chosen_oi / total * 100.0, 1) if total > 0 else None
    return round(chosen_k, 2), int(round(chosen_oi)), share, breached, top3


def compute_expiry_oi_levels(
    call_oi: Mapping[float, float],
    put_oi: Mapping[float, float],
    spot: float,
    *,
    call_gamma: Mapping[float, float] | None = None,
    put_gamma: Mapping[float, float] | None = None,
    min_total_oi: int = MIN_EXPIRY_OI,
) -> dict[str, Any] | None:
    """纯函数：计算单个到期日（或聚合池）的 Call/Put OI 墙、Max Pain 与 Gamma 磁吸位。"""
    if spot is None or spot <= 0:
        return None
    c_clean = {round(float(k), 4): float(v) for k, v in call_oi.items() if float(k) > 0 and float(v) > 0}
    p_clean = {round(float(k), 4): float(v) for k, v in put_oi.items() if float(k) > 0 and float(v) > 0}
    tot_c = sum(c_clean.values())
    tot_p = sum(p_clean.values())
    tot_oi = tot_c + tot_p
    if tot_oi < min_total_oi or len(set(c_clean) | set(p_clean)) < 2:
        return None

    mp, mp_payout = _calc_max_pain(c_clean, p_clean, spot)
    cw, cw_oi, cw_share, cw_below, top_calls = _pick_wall(c_clean, spot, is_call=True)
    pw, pw_oi, pw_share, pw_above, top_puts = _pick_wall(p_clean, spot, is_call=False)

    combined: dict[float, float] = defaultdict(float)
    for k, v in c_clean.items():
        combined[k] += v
    for k, v in p_clean.items():
        combined[k] += v
    top_total_k, top_total_v = max(combined.items(), key=lambda kv: (kv[1], -abs(kv[0] - spot)))

    gamma_pin: float | None = None
    net_gex_sign: str | None = None
    if call_gamma or put_gamma:
        cg = call_gamma or {}
        pg = put_gamma or {}
        gross_g: dict[float, float] = {}
        net_g_sum = 0.0
        for k in set(c_clean) | set(p_clean):
            c_exp = c_clean.get(k, 0.0) * float(cg.get(k, 0.0))
            p_exp = p_clean.get(k, 0.0) * float(pg.get(k, 0.0))
            if c_exp + p_exp > 0:
                gross_g[k] = c_exp + p_exp
                net_g_sum += c_exp - p_exp
        if gross_g:
            gamma_pin = round(max(gross_g.items(), key=lambda kv: (kv[1], -abs(kv[0] - spot)))[0], 2)
            net_gex_sign = "positive_pinning" if net_g_sum >= 0 else "negative_amplifying"

    def _dist(lvl: float | None) -> float | None:
        return round((lvl / spot - 1.0) * 100.0, 2) if lvl is not None else None

    return {
        "spot": round(spot, 2),
        "total_call_oi": int(round(tot_c)),
        "total_put_oi": int(round(tot_p)),
        "total_oi": int(round(tot_oi)),
        "pc_oi": round(tot_p / tot_c, 3) if tot_c > 0 else None,
        "max_pain": round(mp, 2) if mp is not None else None,
        "max_pain_dist_pct": _dist(mp),
        "max_pain_payout": mp_payout,
        "call_wall": cw,
        "call_wall_oi": cw_oi,
        "call_wall_share_pct": cw_share,
        "call_wall_dist_pct": _dist(cw),
        "call_wall_below_spot": cw_below,
        "put_wall": pw,
        "put_wall_oi": pw_oi,
        "put_wall_share_pct": pw_share,
        "put_wall_dist_pct": _dist(pw),
        "put_wall_above_spot": pw_above,
        "top_calls": top_calls,
        "top_puts": top_puts,
        "top_total_oi_strike": round(top_total_k, 2),
        "top_total_oi": int(round(top_total_v)),
        "gamma_pin_strike": gamma_pin,
        "net_gex_sign": net_gex_sign,
    }


def summarize_option_oi_walls(
    profiles: list[dict[str, Any]],
    spot: float,
    *,
    oi_unreliable: bool = False,
    agg_max_days: int = 45,
) -> dict[str, Any] | None:
    """跨全部已扫到期日汇总近月、主力到期日（7–60 天最大 OI）与 45 天聚合 OI 墙。

    顺带弹出各 profile 上的临时 `_call_oi_map` / `_put_oi_map` / `_gamma` 字典，避免撑大 JSON。
    """
    agg_c: dict[float, float] = defaultdict(float)
    agg_p: dict[float, float] = defaultdict(float)
    agg_cg: dict[float, float] = {}
    agg_pg: dict[float, float] = {}
    agg_expiries: list[str] = []
    valid_profiles: list[dict[str, Any]] = []

    for prof in profiles:
        c_map = prof.pop("_call_oi_map", None) or {}
        p_map = prof.pop("_put_oi_map", None) or {}
        cg_map = prof.pop("_call_gamma_map", None) or {}
        pg_map = prof.pop("_put_gamma_map", None) or {}
        if oi_unreliable:
            prof.pop("oi_levels", None)
            continue
        lvl = prof.get("oi_levels")
        days = int(prof.get("days") or 0)
        if lvl and days >= 1:
            valid_profiles.append(prof)
        if 1 <= days <= agg_max_days and (c_map or p_map):
            agg_expiries.append(str(prof.get("expiry") or ""))
            for k, v in c_map.items():
                agg_c[k] += v
            for k, v in p_map.items():
                agg_p[k] += v
            agg_cg.update(cg_map)
            agg_pg.update(pg_map)

    if oi_unreliable or not valid_profiles:
        return None

    near_prof = min(valid_profiles, key=lambda r: int(r["days"]))
    mid_band = [r for r in valid_profiles if 7 <= int(r["days"]) <= 60]
    primary_prof = max(mid_band or valid_profiles, key=lambda r: int(r["oi_levels"]["total_oi"]))
    agg_levels = compute_expiry_oi_levels(agg_c, agg_p, spot, call_gamma=agg_cg or None, put_gamma=agg_pg or None)

    return {
        "spot": round(spot, 2),
        "near_expiry": {
            "expiry": near_prof["expiry"],
            "days": int(near_prof["days"]),
            **near_prof["oi_levels"],
        },
        "primary_expiry": {
            "expiry": primary_prof["expiry"],
            "days": int(primary_prof["days"]),
            **primary_prof["oi_levels"],
        },
        "agg_45d": (
            {"n_expiries": len(agg_expiries), "max_days": agg_max_days, **agg_levels}
            if agg_levels
            else None
        ),
    }


def _fmt_lvl_line(title: str, d: Mapping[str, Any]) -> list[str]:
    def _fp(val: Any) -> str:
        return f"{float(val):.2f}" if val is not None else "—"

    def _fd(val: Any) -> str:
        return f"({float(val):+.2f}%)" if val is not None else ""

    pw_flag = " [已跌破原支撑墙]" if d.get("put_wall_above_spot") else ""
    cw_flag = " [已突破原阻力墙]" if d.get("call_wall_below_spot") else ""
    out = [
        f"  {title}（总OI {d['total_oi']:,} = C {d['total_call_oi']:,} / P {d['total_put_oi']:,}，P/C(OI) {d.get('pc_oi')}）",
        f"    Put OI 支撑墙: {_fp(d.get('put_wall'))} {_fd(d.get('put_wall_dist_pct'))} "
        f"[OI={d.get('put_wall_oi', 0):,}，占Put {d.get('put_wall_share_pct')}%]{pw_flag}",
        f"    Max Pain 中枢: {_fp(d.get('max_pain'))} {_fd(d.get('max_pain_dist_pct'))}",
        f"    Call OI 阻力墙: {_fp(d.get('call_wall'))} {_fd(d.get('call_wall_dist_pct'))} "
        f"[OI={d.get('call_wall_oi', 0):,}，占Call {d.get('call_wall_share_pct')}%]{cw_flag}",
    ]
    top_c = ", ".join(f"{k:.2f}({v:,})" for k, v in (d.get("top_calls") or []))
    top_p = ", ".join(f"{k:.2f}({v:,})" for k, v in (d.get("top_puts") or []))
    if top_c or top_p:
        out.append(f"    Top-3 OI 行权价: Call [{top_c or '—'}] | Put [{top_p or '—'}]")
    if d.get("gamma_pin_strike") is not None:
        regime = "正Gamma均值回归/磁吸" if d.get("net_gex_sign") == "positive_pinning" else "负Gamma放大波动"
        out.append(
            f"    Gamma 峰值磁吸位: {d['gamma_pin_strike']:.2f}（Call−Put 净Gamma代理倾向：{regime}；"
            f"注：做市商持仓方向由常规惯例推断，非交易所披露）"
        )
    return out


def format_oi_walls_markdown(oi_walls: dict[str, Any] | None, *, oi_unreliable: bool = False) -> list[str]:
    """将 `summarize_option_oi_walls` 结果渲染为证据包 §11 子块（含机读摘要行）。"""
    if oi_unreliable:
        return [
            "",
            "**期权 OI 墙与 Max Pain（已屏蔽）**：上游 OI 与成交量口径严重背离，已禁用 OI 墙与 Max Pain 推算。",
        ]
    if not oi_walls or not oi_walls.get("primary_expiry"):
        return []

    prim = oi_walls["primary_expiry"]
    near = oi_walls.get("near_expiry")
    agg = oi_walls.get("agg_45d")

    def _tok(val: Any) -> str:
        return f"{float(val):.2f}" if val is not None else "-"

    summary = (
        f"  [OPTION_OI_WALLS: primary={prim['expiry']}({prim['days']}d) "
        f"put_wall={_tok(prim.get('put_wall'))} max_pain={_tok(prim.get('max_pain'))} call_wall={_tok(prim.get('call_wall'))}"
    )
    if agg:
        summary += (
            f" | agg45d put_wall={_tok(agg.get('put_wall'))} "
            f"max_pain={_tok(agg.get('max_pain'))} call_wall={_tok(agg.get('call_wall'))}"
        )
    summary += "]"

    lines = ["", "**期权 OI 墙与 Max Pain（机算，零猜测）**", "```", summary]
    lines.extend(_fmt_lvl_line(f"主力到期日 {prim['expiry']}（{prim['days']}天）", prim))
    if near and near.get("expiry") != prim.get("expiry"):
        lines.extend(_fmt_lvl_line(f"最近到期日 {near['expiry']}（{near['days']}天）", near))
    if agg:
        lines.extend(_fmt_lvl_line(f"45天内聚合（{agg['n_expiries']}个到期日）", agg))
    lines.append("```")
    return lines


def parse_oi_walls_summary(md: str) -> dict[str, Any] | None:
    """从证据包 §11 解析机读摘要行 `[OPTION_OI_WALLS: ...]`，供 `_derive_stock` 使用。"""
    m = _WALL_SUMMARY_RE.search(md or "")
    if not m:
        return None

    def _f(key: str) -> float | None:
        v = m.group(key)
        return None if not v or v == "-" else float(v)

    return {
        "primary_expiry": m.group("p_exp"),
        "primary_days": int(m.group("p_days")),
        "put_wall": _f("p_put"),
        "max_pain": _f("p_mp"),
        "call_wall": _f("p_call"),
        "agg_put_wall": _f("a_put"),
        "agg_max_pain": _f("a_mp"),
        "agg_call_wall": _f("a_call"),
    }
