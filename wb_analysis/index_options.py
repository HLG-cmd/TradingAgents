# lifecycle: reusable
# created: 2026-10-21
# usage: from wb_analysis.index_options import fetch_option_structure
"""指数与宽基 ETF 期权结构、波动率曲面与代理通道计算模块。

覆盖：
- ETF 期权链抓取、盘前盘后 CBOE 延迟报价自动适配
- ATM 隐含波动率、25-delta 偏斜（Skew）、期限结构（Term Structure & 局部驼峰事件定价）
- 报价新鲜度探针（`probe_option_freshness`）与持仓/成交量比（P/C Ratio）
- 决议日波动率与债券代理（VIX, VXN, TLT, IEF, SHY, ^TNX）
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from concurrent.futures import ThreadPoolExecutor

from wb_analysis import _clock
from wb_analysis._clock import market_date
from wb_analysis._log import get_logger
from wb_analysis._option_levels import (
    compute_expiry_oi_levels,
    extract_oi_and_gamma_maps,
    summarize_option_oi_walls,
)
from wb_analysis._thresholds import (
    HUMP_MIN_PP,
    MAX_QUOTE_AGE_DAYS,
    market_session_phase,
    option_source_decision,
)
from wb_analysis.index_math import _bs_delta, _implied_vol

_LOG = get_logger()

__all__ = [
    "VOL_PROXIES",
    "BOND_PROXIES",
    "CROSS_ASSET_TICKERS",
    "CROSS_ASSET_GROUPS",
    "probe_option_freshness",
    "_source_label",
    "_iv_method_label",
    "_should_use_cboe_source",
    "_resolve_source_note",
    "fetch_option_structure",
    "fetch_volatility_proxies",
    "fetch_cross_asset_proxies",
]

VOL_PROXIES = ("^VIX", "^VXN", "VIXY", "VXX", "UVXY")
BOND_PROXIES = ("TLT", "IEF", "SHY", "^TNX")

ETF_PROXY_DEFAULT = "QQQ"


def probe_option_freshness(etf: str = ETF_PROXY_DEFAULT) -> dict:
    """扫描该标的**全部**到期日的报价成交日，判断快照是否整体陈旧。"""
    import pandas as pd
    import yfinance as yf

    out = {"etf": etf, "expiries_checked": 0, "min_age_days": None,
           "n_fresh": 0, "n_quoted": 0, "stale": True, "ages_days": [],
           "in_session": None, "session_note": ""}

    try:
        _now_ny = _clock.now()
        _phase = market_session_phase(_now_ny)
        out["session_phase"] = _phase
        out["in_session"] = (_phase == "in_session")
        if out["in_session"]:
            out["session_note"] = (f"采集时点 {_now_ny:%Y-%m-%d %H:%M} 美东，"
                                   f"处于常规交易时段，期权链应实时刷新")
        else:
            _label = {"pre_market": "盘前", "after_hours": "盘后",
                      "closed_day": "非交易日"}[_phase]
            out["session_note"] = (
                f"采集时点 {_now_ny:%Y-%m-%d %H:%M} 美东，处于**{_label}**——"
                f"yfinance 此时只返回上一交易日的残留快照（lastTradeDate 可能过时数周），"
                f"故**期权自动改走 CBOE 官方延迟报价**（上一时段收盘快照，非实时报价）。")
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("probe_option_freshness session phase failed: %s", exc)

    try:
        t = yf.Ticker(etf)
        exps = list(getattr(t, "options", None) or [])
        now = pd.Timestamp.now(tz="UTC")
        for exp in exps:
            if (dt.date.fromisoformat(exp) - market_date()).days <= 0:
                continue
            try:
                ch = t.option_chain(exp)
            except Exception as exc:  # noqa: BLE001
                _LOG.debug("probe_option_freshness chain failed %s %s: %s", etf, exp, exc)
                continue
            out["expiries_checked"] += 1
            for df in (ch.calls, ch.puts):
                d = df.copy()
                if "bid" not in d.columns or "ask" not in d.columns:
                    continue
                d["bid"] = pd.to_numeric(d["bid"], errors="coerce")
                d["ask"] = pd.to_numeric(d["ask"], errors="coerce")
                d = d[(d["bid"] > 0) & (d["ask"] > 0)]
                if d.empty or "lastTradeDate" not in d.columns:
                    continue
                ltd = pd.to_datetime(d["lastTradeDate"], errors="coerce", utc=True)
                ages = ((now - ltd).dt.total_seconds() / 86400.0).dropna()
                if ages.empty:
                    continue
                out["n_quoted"] += int(len(ages))
                out["ages_days"].extend([round(float(a), 1) for a in ages])
                mn = float(ages.min())
                if out["min_age_days"] is None or mn < out["min_age_days"]:
                    out["min_age_days"] = round(mn, 1)
        out["n_fresh"] = sum(1 for a in out["ages_days"] if a <= MAX_QUOTE_AGE_DAYS)
        out["stale"] = out["n_fresh"] == 0
        if out["ages_days"]:
            out["ages_days"] = sorted(out["ages_days"])[:60]
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def _source_label(src: str | None) -> str:
    """期权来源标签（供证据包声明用）。未知来源如实标注，不美化。"""
    return {
        "yfinance": "yfinance（第三方聚合器，盘中实时刷新）",
        "cboe_delayed": "CBOE 官方延迟报价（`cdn.cboe.com/api/global/delayed_quotes/options/`，"
                        "免密钥，**15 分钟延迟**；非盘中时段提供**上一时段收盘快照**）",
    }.get((src or "").strip(), f"未标注（{src or '缺失'}）")


def _iv_method_label(src: str | None) -> str:
    """IV 计算方法标签（随来源变化）。"""
    return ("自建 Black-Scholes-Merton 反解"
            if (src or "").startswith("yfinance")
            else "交易所模型直出（CBOE 官方，无需反解）")


def _should_use_cboe_source() -> tuple[bool, str]:
    """判定是否该切到 CBOE（非盘中时段），返回 (是否切换, 说明)。"""
    try:
        return option_source_decision()
    except Exception:  # noqa: BLE001
        return False, "时点判定失败 ⇒ 保守用 yfinance 主源"


def _resolve_source_note(use_cboe: bool, cboe_ok: bool, session_note: str) -> str:
    """拼出「本次实际用了哪个源」的人读说明。"""
    if not use_cboe or cboe_ok:
        return session_note
    return (session_note
            + "｜⚠️ **但 CBOE 取数未成功，本轮回退 yfinance 主源**"
              "（该标的可能无可用期权，如指数符号 / A 股 ETF）")


def _resolve_option_ticker_spot_rate(etf: str):
    """解析期权数据源 Ticker、现货价与无风险利率。"""
    import yfinance as yf

    use_cboe, session_note = _should_use_cboe_source()
    t = None
    cboe_ok = False
    if use_cboe:
        try:
            from wb_analysis._option_source import fetch_chain

            t = fetch_chain(etf)
            if list(t.options or []):
                cboe_ok = True
            else:
                t = None
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("CBOE option source failed for %s, falling back to yfinance: %s", etf, exc)
            t = None
    if t is None:
        t = yf.Ticker(etf)
    exps = list(getattr(t, "options", None) or [])
    if not exps:
        return None, {"error": "无期权链数据"}

    spot = float(getattr(t, "spot", 0) or 0) or None
    if not spot:
        try:
            spot = t.fast_info["lastPrice"]
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("option fast_info spot failed for %s: %s", etf, exc)
    if not spot:
        try:
            hist = t.history(period="5d")
            spot = float(hist["Close"].iloc[-1]) if len(hist) else None
        except Exception as exc:  # noqa: BLE001
            _LOG.debug("option history spot failed for %s: %s", etf, exc)
    if not spot:
        return None, {"error": "无法取得标的价格"}

    rate = 0.045
    try:
        tnx = yf.Ticker("^TNX").history(period="5d")
        if len(tnx):
            rate = float(tnx["Close"].iloc[-1]) / 100.0
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("option risk-free rate (^TNX) fetch failed, using default 4.5%%: %s", exc)
    rate = max(0.0, min(rate, 0.15))
    return (t, exps, float(spot), rate, use_cboe, cboe_ok, session_note), None


def _estimate_div_yield(t, future: list[str], today: dt.date, spot: float, rate: float, known_div_yield: float | None) -> tuple[float, str]:
    import pandas as pd

    if known_div_yield is not None and float(known_div_yield) > 0:
        div_yield = round(float(known_div_yield), 4)
        return div_yield, (
            f"股息率采用**成分股聚合加权已知真值**（{div_yield * 100.0:.2f}%），"
            "避免 put-call parity 求解器把 spot/价差误差吸收进股息率导致 ATM/偏斜失真。"
        )
    try:
        probe = max(future, key=lambda e: (dt.date.fromisoformat(e) - today).days)
        ttm_p = (dt.date.fromisoformat(probe) - today).days / 365.0
        chp = t.option_chain(probe)
        cm, pm = chp.calls.copy(), chp.puts.copy()
        for d in (cm, pm):
            for c in ("bid", "ask", "strike"):
                d[c] = pd.to_numeric(d[c], errors="coerce")
        cm = cm[(cm["bid"] > 0) & (cm["ask"] > 0)].copy()
        pm = pm[(pm["bid"] > 0) & (pm["ask"] > 0)].copy()
        for _df in (cm, pm):
            if "lastTradeDate" in _df.columns:
                _ltd = pd.to_datetime(_df["lastTradeDate"], errors="coerce", utc=True)
                _age = (pd.Timestamp.now(tz="UTC") - _ltd).dt.total_seconds() / 86400.0
                _df.drop(_df.index[~(_age <= MAX_QUOTE_AGE_DAYS).fillna(False)], inplace=True)
        if cm.empty or pm.empty:
            raise ValueError("平价反解无新鲜报价")
        cm["_cm"] = (cm["bid"] + cm["ask"]) / 2
        pm["_pm"] = (pm["bid"] + pm["ask"]) / 2
        j = cm.merge(pm, on="strike", suffixes=("_c", "_p"))
        qs = []
        for _, rr in j.iterrows():
            if abs(rr["strike"] / spot - 1) > 0.35:
                continue
            fwd = rr["_cm"] - rr["_pm"] + rr["strike"] * math.exp(-rate * ttm_p)
            if fwd <= 0:
                continue
            q = -math.log(fwd / spot) / ttm_p
            if -0.05 < q < 0.10:
                qs.append(q)
        if qs:
            div_yield = round(float(statistics.median(qs)), 4)
            return div_yield, (
                f"股息率由 **put-call parity 实测反解**（在 {probe} 到期日的 {len(qs)} 个同价配对样本上取中位数），"
                "**未使用 yfinance 的 dividendYield 字段** —— 该字段口径自相矛盾（`dividendYield`=0.42、"
                "`trailingAnnualDividendYield`=0.0025、`trailingAnnualDividendRate`=1.77，三者最大相差约 168 倍）。"
            )
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("put-call parity div_yield estimation failed, using fallback 0.60%%: %s", exc)
    return 0.006, (
        "⚠️ put-call parity 反解股息率失败，**采用兜底值 0.60%**。"
        "该假设对近月 IV 影响可忽略，对 2 年期 LEAPS 有约 1~2pp 影响。"
    )


def _prep_option_side(df, exp: str, today: dt.date, spot: float, rate: float, div_yield: float, is_call: bool):
    import pandas as pd

    if df is None or df.empty:
        return pd.DataFrame(), []
    d = df.copy()
    for col in ("bid", "ask", "strike"):
        if col not in d.columns:
            return pd.DataFrame(), []
        d[col] = pd.to_numeric(d[col], errors="coerce")
    quoted = d[(d["bid"] > 0) & (d["ask"] > 0)]
    is_cboe = "_source" in d.columns and (d["_source"] == "cboe_delayed").any()
    use_cboe_model = False
    if quoted.empty and is_cboe and "impliedVolatility" in d.columns and "delta" in d.columns:
        d["impliedVolatility"] = pd.to_numeric(d["impliedVolatility"], errors="coerce")
        d["delta"] = pd.to_numeric(d["delta"], errors="coerce")
        theo_s = pd.to_numeric(d["theo"], errors="coerce") if "theo" in d.columns else pd.Series(1.0, index=d.index)
        quoted = d[
            (d["impliedVolatility"] >= 0.02)
            & (d["impliedVolatility"] <= 1.20)
            & d["delta"].notna()
            & (theo_s > 0)
        ]
        use_cboe_model = not quoted.empty
    ages_list: list[float] = []
    if not quoted.empty and "lastTradeDate" in quoted.columns:
        ltd_q = pd.to_datetime(quoted["lastTradeDate"], errors="coerce", utc=True)
        ages_q = ((pd.Timestamp.now(tz="UTC") - ltd_q).dt.total_seconds() / 86400.0).dropna()
        ages_list = [round(float(a), 1) for a in ages_q]

    if use_cboe_model:
        d = quoted.copy()
        if "lastTradeDate" in d.columns:
            ltd = pd.to_datetime(d["lastTradeDate"], errors="coerce", utc=True)
            age_days = (pd.Timestamp.now(tz="UTC") - ltd).dt.total_seconds() / 86400.0
            d = d[(age_days <= MAX_QUOTE_AGE_DAYS).fillna(False)].copy()
            if d.empty:
                return d, ages_list
        d["_mn"] = (d["strike"] / spot - 1) * 100
        d["_iv"] = d["impliedVolatility"]
        d["_adelta"] = d["delta"].abs()
        return d, ages_list

    d = d[(d["bid"] > 0) & (d["ask"] > 0) & (d["ask"] >= d["bid"])].copy()
    if d.empty:
        return d, ages_list
    if "lastTradeDate" in d.columns:
        ltd = pd.to_datetime(d["lastTradeDate"], errors="coerce", utc=True)
        age_days = (pd.Timestamp.now(tz="UTC") - ltd).dt.total_seconds() / 86400.0
        d = d[(age_days <= MAX_QUOTE_AGE_DAYS).fillna(False)].copy()
        if d.empty:
            return d, ages_list
    d["_mid"] = (d["bid"] + d["ask"]) / 2.0
    d["_spread"] = (d["ask"] - d["bid"]) / d["_mid"]
    d = d[d["_spread"] <= 0.30].copy()
    if d.empty:
        return d, ages_list
    ttm = max((dt.date.fromisoformat(exp) - today).days, 1) / 365.0
    d["_mn"] = (d["strike"] / spot - 1) * 100
    d["_iv"] = [_implied_vol(m, spot, k, ttm, rate, div_yield, is_call) for m, k in zip(d["_mid"], d["strike"])]
    d = d[d["_iv"].notna()].copy()
    if d.empty:
        return d, ages_list
    d["_adelta"] = [abs(_bs_delta(spot, k, ttm, v, rate, div_yield, is_call)) for k, v in zip(d["strike"], d["_iv"])]
    return d, ages_list


def _build_chain_profile(t, exp: str, today: dt.date, spot: float, rate: float, div_yield: float) -> tuple[dict, list[float]]:
    import pandas as pd

    ch = t.option_chain(exp)
    c_raw, p_raw = ch.calls, ch.puts
    c, ages_c = _prep_option_side(c_raw, exp, today, spot, rate, div_yield, True)
    p, ages_p = _prep_option_side(p_raw, exp, today, spot, rate, div_yield, False)
    days = (dt.date.fromisoformat(exp) - today).days

    def _sum(df, col):
        return float(pd.to_numeric(df[col], errors="coerce").fillna(0).sum()) if col in df.columns else 0.0

    def _pick_delta(d, lo: float, hi: float):
        if d is None or d.empty:
            return None, 0, None
        s = d[(d["_adelta"] >= lo) & (d["_adelta"] <= hi)]
        if s.empty:
            return None, 0, None
        return round(float(s["_iv"].median()) * 100, 2), len(s), round(float(s["_mn"].median()), 1)

    def _pick_mn(d, lo: float, hi: float):
        if d is None or d.empty:
            return None, 0
        s = d[(d["_mn"] >= lo) & (d["_mn"] <= hi)]
        if s.empty:
            return None, 0
        return round(float(s["_iv"].median()) * 100, 2), len(s)

    c_oi, p_oi = _sum(c_raw, "openInterest"), _sum(p_raw, "openInterest")
    c_vol, p_vol = _sum(c_raw, "volume"), _sum(p_raw, "volume")
    c_oi_map, c_g_map = extract_oi_and_gamma_maps(c_raw)
    p_oi_map, p_g_map = extract_oi_and_gamma_maps(p_raw)
    oi_levels = compute_expiry_oi_levels(c_oi_map, p_oi_map, spot, call_gamma=c_g_map or None, put_gamma=p_g_map or None)
    skew_25d, skew_n, skew_mn, skew_band = None, (0, 0), (None, None), None
    for lo, hi in ((0.20, 0.30), (0.15, 0.35), (0.10, 0.45)):
        pv, pn, pmn = _pick_delta(p, lo, hi)
        cv, cn, cmn = _pick_delta(c, lo, hi)
        if pv is not None and cv is not None:
            skew_25d, skew_n, skew_mn, skew_band = round(pv - cv, 2), (pn, cn), (pmn, cmn), f"|Δ|∈[{lo},{hi}]"
            break

    otm_p, n_p = _pick_mn(p, -12.0, -8.0)
    otm_c, n_c = _pick_mn(c, 8.0, 12.0)
    skew_10pct = round(otm_p - otm_c, 2) if (otm_p is not None and otm_c is not None) else None
    atm_c, n_atm_c, _ = _pick_delta(c, 0.40, 0.60)
    atm_p, n_atm_p, _ = _pick_delta(p, 0.40, 0.60)
    atm_basis = "delta" if (atm_c is not None or atm_p is not None) else None
    if atm_c is None:
        atm_c, n_atm_c = _pick_mn(c, -3.0, 3.0)
        atm_basis = atm_basis or "moneyness"
    if atm_p is None:
        atm_p, n_atm_p = _pick_mn(p, -3.0, 3.0)
        atm_basis = atm_basis or "moneyness"

    return {
        "expiry": exp, "days": days,
        "call_oi": int(c_oi), "put_oi": int(p_oi), "pc_oi": round(p_oi / c_oi, 3) if c_oi else None,
        "call_volume": int(c_vol), "put_volume": int(p_vol), "pc_volume": round(p_vol / c_vol, 3) if c_vol else None,
        "n_quoted_call": int(len(c)), "n_quoted_put": int(len(p)),
        "n_raw_call": int(len(c_raw)), "n_raw_put": int(len(p_raw)),
        "atm_call_iv": atm_c, "atm_put_iv": atm_p, "n_atm_call": n_atm_c, "n_atm_put": n_atm_p,
        "atm_basis": atm_basis, "otm_put_iv": otm_p, "otm_call_iv": otm_c,
        "n_otm_put": n_p, "n_otm_call": n_c,
        "skew_25d_pp": skew_25d, "skew_25d_band": skew_band,
        "n_skew_put": skew_n[0], "n_skew_call": skew_n[1],
        "skew_25d_mn": skew_mn[0], "skew_25d_call_mn": skew_mn[1],
        "skew_10pct_pp": skew_10pct,
        "skew_pp": skew_25d if skew_25d is not None else skew_10pct,
        "skew_basis": "25delta" if skew_25d is not None else ("10pct" if skew_10pct is not None else None),
        "oi_levels": oi_levels,
        "_call_oi_map": c_oi_map, "_put_oi_map": p_oi_map,
        "_call_gamma_map": c_g_map, "_put_gamma_map": p_g_map,
    }, ages_c + ages_p


def _grade_profile(r: dict) -> str | None:
    has_atm = r["atm_call_iv"] is not None and r["atm_put_iv"] is not None
    has_skew = r["skew_25d_pp"] is not None
    if has_atm and has_skew:
        return "FULL"
    if has_skew:
        return "SKEW_ONLY"
    if has_atm:
        return "ATM_ONLY"
    if r["n_quoted_put"] >= 3 and r["n_quoted_call"] >= 3:
        return "PARTIAL_2SIDE"
    if r["n_quoted_put"] >= 3 or r["n_quoted_call"] >= 3:
        return "PARTIAL"
    return None


def _compute_skew_term_structure(profiles: list[dict]) -> dict | None:
    """在全链可配对到期日上统计 25Δ 偏斜的横截面分布。"""
    skew_rows = sorted(
        [r for r in profiles if r.get("skew_25d_pp") is not None],
        key=lambda r: r["days"],
    )
    if len(skew_rows) < 2:
        return None
    vals = [float(r["skew_25d_pp"]) for r in skew_rows]
    near, far = skew_rows[0], skew_rows[-1]
    near_val = float(near["skew_25d_pp"])
    return {
        "n_expiries": len(skew_rows),
        "near_expiry": near["expiry"],
        "near_days": near["days"],
        "near_skew_pp": near["skew_25d_pp"],
        "far_expiry": far["expiry"],
        "far_days": far["days"],
        "far_skew_pp": far["skew_25d_pp"],
        "median_skew_pp": round(float(statistics.median(vals)), 2),
        "min_skew_pp": round(float(min(vals)), 2),
        "max_skew_pp": round(float(max(vals)), 2),
        "near_skew_term_pct": round(sum(1 for v in vals if v <= near_val) / len(vals) * 100.0, 1),
    }


def _build_term_structure(profiles: list[dict]) -> dict | None:
    atm_rows = [r for r in profiles if r["atm_put_iv"] is not None and r["atm_call_iv"] is not None]
    if len(atm_rows) < 2:
        return None
    atm_rows.sort(key=lambda r: r["days"])
    near, far = atm_rows[0], atm_rows[-1]
    near_iv = round((near["atm_put_iv"] + near["atm_call_iv"]) / 2, 2)
    far_iv = round((far["atm_put_iv"] + far["atm_call_iv"]) / 2, 2)
    _series = [
        {"expiry": r["expiry"], "days": r["days"], "atm_iv": round((r["atm_put_iv"] + r["atm_call_iv"]) / 2, 2)}
        for r in atm_rows
    ]
    hump = None
    for i in range(1, len(_series) - 1):
        cur, lo_, hi_ = _series[i], _series[i - 1], _series[i + 1]
        if cur["atm_iv"] - lo_["atm_iv"] >= HUMP_MIN_PP and cur["atm_iv"] - hi_["atm_iv"] >= HUMP_MIN_PP:
            hump = {
                "expiry": cur["expiry"], "days": cur["days"], "atm_iv": cur["atm_iv"],
                "excess_pp": round(min(cur["atm_iv"] - lo_["atm_iv"], cur["atm_iv"] - hi_["atm_iv"]), 2),
                "window_from": lo_["expiry"], "window_to": hi_["expiry"],
            }
            break
    return {
        "near_expiry": near["expiry"], "near_days": near["days"], "near_atm_iv": near_iv,
        "far_expiry": far["expiry"], "far_days": far["days"], "far_atm_iv": far_iv,
        "slope_pp": round(near_iv - far_iv, 2), "contango": near_iv < far_iv,
        "atm_series": _series, "hump": hump,
        "skew_term_structure": _compute_skew_term_structure(profiles),
    }


def _build_freshness_from_scan(
    etf: str, n_checked: int, all_ages: list[float], use_cboe: bool, cboe_ok: bool, session_note: str
) -> tuple[dict, str | None]:
    if cboe_ok:
        return {
            "etf": etf, "expiries_checked": n_checked, "min_age_days": None,
            "n_fresh": None, "n_quoted": None, "stale": False,
            "ages_days": [], "in_session": False, "session_note": session_note,
            "source": "cboe_delayed", "skipped_reason": "已切 CBOE 源，跳过 yfinance 口径的新鲜度探测",
        }, None

    n_fresh = sum(1 for a in all_ages if a <= MAX_QUOTE_AGE_DAYS)
    min_age = round(min(all_ages), 1) if all_ages else None
    freshness: dict = {
        "etf": etf, "expiries_checked": n_checked, "min_age_days": min_age,
        "n_fresh": n_fresh, "n_quoted": len(all_ages), "stale": n_fresh == 0,
        "ages_days": sorted(all_ages)[:60], "in_session": None, "session_note": session_note,
    }
    try:
        _phase = market_session_phase(_clock.now())
        freshness["session_phase"] = _phase
        freshness["in_session"] = (_phase == "in_session")
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("option freshness phase check failed: %s", exc)
    if use_cboe:
        freshness["cboe_fallback_failed"] = True
        freshness["session_note"] = (
            f"{session_note}｜⚠️ **但 CBOE 取数未成功，本轮回退 yfinance 主源**"
            "（该标的可能无可用期权，如指数符号 / A 股 ETF）"
        )
    stale_note = None
    if freshness["stale"]:
        stale_note = (
            f"**本次期权快照整体陈旧 ⇒ 全部 IV / 偏斜 / P-C 结论不可引用。**"
            f"扫描 {freshness['expiries_checked']} 个未来到期日，共 {freshness['n_quoted']} 个有双边报价的合约，"
            f"其中**最新一笔成交距今仍有 {freshness['min_age_days']} 天**，合格（≤{MAX_QUOTE_AGE_DAYS} 天）样本数 = 0。"
            f"**根因是采集时点，不是数据源缺陷**：{freshness['session_note'] or ''}"
            " 期权链只在美东 09:30–16:00 实时刷新，盘前/盘后/休市拿到的是上一交易日的残留挂单。"
            "**解决办法是改到美东盘中重采，而不是把「该源不可用」写成结论。**"
            "本次 IV / 偏斜 / P/C 维度客观上不可得，报告须显式声明缺口。"
        )
    return freshness, stale_note


def fetch_option_structure(etf: str = ETF_PROXY_DEFAULT, known_div_yield: float | None = None) -> dict:
    """取 ETF 期权链，构建机构资金面指标（并发扫描全部到期日并单遍统计新鲜度，零重复请求）。"""
    try:
        resolved, err = _resolve_option_ticker_spot_rate(etf)
        if err:
            return err
        t, exps, spot, rate, use_cboe, cboe_ok, session_note = resolved
        today = market_date()
        future = [e for e in exps if (dt.date.fromisoformat(e) - today).days > 0]
        if not future:
            return {"error": "无未到期期权"}

        div_yield, div_note = _estimate_div_yield(t, future, today, spot, rate, known_div_yield)

        def _scan_one(exp: str):
            try:
                return _build_chain_profile(t, exp, today, spot, rate, div_yield)
            except Exception as exc:  # noqa: BLE001
                _LOG.debug("option expiry scan failed %s %s: %s", etf, exp, exc)
                return None

        with ThreadPoolExecutor(max_workers=min(len(future), 4)) as ex:
            scan_results = list(ex.map(_scan_one, future))

        profiles: list[dict] = []
        all_ages: list[float] = []
        for item in scan_results:
            if item is not None:
                prof, ages = item
                profiles.append(prof)
                all_ages.extend(ages)
        if not profiles:
            return {"error": "全部到期日均无法读取期权链"}

        targets = (14, 35, 95)
        picked_rows: list[dict] = []
        grade = "NONE"
        for want in ("FULL", "SKEW_ONLY", "ATM_ONLY", "PARTIAL_2SIDE", "PARTIAL"):
            cands = [r for r in profiles if _grade_profile(r) == want]
            if cands:
                grade = want
                cands.sort(key=lambda r: min(abs(r["days"] - tg) for tg in targets))
                picked_rows = cands[:3]
                break
        if not picked_rows:
            picked_rows = sorted(profiles, key=lambda r: -(r["n_quoted_call"] + r["n_quoted_put"]))[:1]

        used_fallback = False
        fallback_note = None
        if grade not in (None, "NONE") and not any(r["days"] <= 120 for r in picked_rows):
            used_fallback = True
            fallback_note = (
                "目标近月（14/35/95 天）**均无足够有效报价**，已回退到 "
                + "、".join(f"{r['expiry']}（{r['days']} 天）" for r in picked_rows)
                + f"。以上是全部 {len(future)} 个未来到期日中质量最高的。"
                "⚠️ **长天期读数不能代表近月情绪** —— 期限越长，尾部定价占比越高、对短期事件敏感度越低。"
            )

        ivs = [r[k] for r in picked_rows for k in ("atm_call_iv", "atm_put_iv", "otm_put_iv", "otm_call_iv") if r.get(k) is not None]
        iv_sane = len(ivs) >= 2 and min(ivs) >= 5.0
        if not iv_sane:
            for r in picked_rows:
                for k in ("atm_call_iv", "atm_put_iv", "otm_put_iv", "otm_call_iv", "skew_pp", "skew_25d_pp", "skew_10pct_pp"):
                    r[k] = None
            grade = "NONE"

        oi_note = None
        if picked_rows:
            tot_call_oi = sum(r["call_oi"] for r in picked_rows)
            tot_call_vol = sum(r["call_volume"] for r in picked_rows)
            if tot_call_vol > 0 and tot_call_oi * 100 < tot_call_vol:
                oi_note = (
                    f"OI 与成交量量级严重不符（CallOI 合计 {tot_call_oi:,} vs CallVol 合计 {tot_call_vol:,}，"
                    f"成交量是 OI 的 {tot_call_vol / max(tot_call_oi, 1):.0f} 倍）。疑似 yfinance 在不同调用间返回不同口径的 OI。"
                    "**P/C(OI) 与任何持仓结构结论不可引用**；P/C(Vol) 口径不受影响。"
                )
                for r in picked_rows:
                    r["pc_oi"] = None
                    r["oi_unreliable"] = True

        put_skew_ratio = next(
            (round(r["otm_put_iv"] / r["atm_put_iv"], 3) for r in picked_rows if r["otm_put_iv"] is not None and r["atm_put_iv"]),
            None,
        )
        freshness, stale_note = _build_freshness_from_scan(etf, len(profiles), all_ages, use_cboe, cboe_ok, session_note)
        oi_walls = summarize_option_oi_walls(profiles, spot, oi_unreliable=bool(oi_note))
        return {
            "etf": etf, "spot": round(spot, 2),
            "source": "cboe_delayed" if cboe_ok else "yfinance",
            "source_note": _resolve_source_note(use_cboe, cboe_ok, session_note),
            "rate_used": round(rate, 4), "div_yield_used": div_yield, "div_note": div_note,
            "freshness": freshness, "stale_note": stale_note, "by_expiry": picked_rows,
            "n_expiries_scanned": len(profiles), "n_expiries_total": len(future),
            "iv_available": bool(iv_sane and grade != "NONE"), "iv_grade": grade,
            "atm_available": bool(iv_sane and any(r["atm_call_iv"] is not None and r["atm_put_iv"] is not None for r in picked_rows)),
            "skew_available": bool(iv_sane and any(r["skew_25d_pp"] is not None for r in picked_rows)),
            "skew_basis": next((r["skew_basis"] for r in picked_rows if r["skew_basis"]), None),
            "one_sided_put_iv": next((r["otm_put_iv"] for r in picked_rows if r["otm_put_iv"] is not None), None),
            "put_skew_ratio": put_skew_ratio,
            "term_structure": _build_term_structure(profiles),
            "oi_walls": oi_walls,
            "oi_note": oi_note, "used_fallback": used_fallback, "fallback_note": fallback_note,
            "iv_note": None if (iv_sane and grade != "NONE") else "无有效双边报价，或自解 IV 落在垃圾区间，已屏蔽全部 IV/偏斜字段。",
            "quote_age_filter_days": MAX_QUOTE_AGE_DAYS,
            "all_expiry_scan": [
                {"expiry": r["expiry"], "days": r["days"], "n_quoted_call": r["n_quoted_call"],
                 "n_quoted_put": r["n_quoted_put"], "grade": _grade_profile(r)}
                for r in sorted(profiles, key=lambda x: x["days"])
            ],
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def _attach_1y_vol_percentile(entry: dict, h_df, ref: str) -> None:
    """用过去 1 年日线收盘计算 VIX/VXN 当期点位的 1 年历史分位数与区间。"""
    bars = entry.get("bars") or []
    completed = [b for b in bars if b.get("date") and b["date"] <= ref and b.get("close") is not None]
    if not completed:
        return
    pairs: list[tuple[str, float]] = []
    for idx, r in h_df.iterrows():
        d_str = idx.strftime("%Y-%m-%d")
        val = r.get("Close")
        if d_str <= ref and val == val:
            pairs.append((d_str, float(val)))
    cur_date, cur_close = completed[-1]["date"], float(completed[-1]["close"])
    if pairs and pairs[-1][0] < cur_date:
        pairs.append((cur_date, cur_close))
    closes_1y = [v for _, v in pairs[-252:]]
    if len(closes_1y) < 20:
        return
    entry["pct_1y"] = round(sum(1 for v in closes_1y if v <= cur_close) / len(closes_1y) * 100.0, 1)
    entry["min_1y"] = round(min(closes_1y), 2)
    entry["max_1y"] = round(max(closes_1y), 2)
    entry["n_1y"] = len(closes_1y)


def fetch_volatility_proxies(as_of: str, days: int = 8,
                             ref_date: str | None = None) -> dict:
    """取 VIX/VXN 及其 ETF 代理、以及债券 ETF 的**日线 OHLC 区间**。

    ★ 2026-10-22：yfinance 日线对**指数类代码**（^VIX/^VXN/^TNX）不是返回 NaN 行，
    而是**整行缺失**最新已完成交易日（普通代码是 NaN 行，`patch_nan_ohlcv` 可补）。
    故对 `last_date < ref_date` 的代码按跨资产通道同范式补行：同日 1 分钟 bar
    聚合计入（口径进 notes）；补不进则保持现状，由新鲜度提示暴露，不编造。
    `ref_date` 默认 as_of；调用方应传指数自身最后一根已收盘 bar 的日期。
    """
    import yfinance as yf

    ref = ref_date or as_of
    out: dict = {"proxies": [], "notes": []}
    tickers = list(VOL_PROXIES) + list(BOND_PROXIES)
    for tkr in tickers:
        try:
            period = "1y" if (tkr in ("^VIX", "^VXN") and days < 252) else f"{days}d"
            h = yf.Ticker(tkr).history(period=period)
            if h.empty:
                out["notes"].append(f"{tkr}: 无数据")
                continue
            # ★ 2026-10-22：yfinance 日线聚合曾对最新已完成交易日全天 NaN
            #   （^VIX/^TNX 等指数同样中招）⇒ 1 分钟 bar 聚合计齐，口径进 notes。
            from tradingagents.dataflows.nan_daily_fix import (
                agg_1m_daily,
                patch_nan_ohlcv,
            )

            h, _nan_notes = patch_nan_ohlcv(h, tkr)
            out["notes"].extend(_nan_notes)
            rows = []
            for idx, r in h.tail(days).iterrows():
                rows.append({
                    "date": idx.strftime("%Y-%m-%d"),
                    "open": round(float(r["Open"]), 2) if r["Open"] == r["Open"] else None,
                    "high": round(float(r["High"]), 2) if r["High"] == r["High"] else None,
                    "low": round(float(r["Low"]), 2) if r["Low"] == r["Low"] else None,
                    "close": round(float(r["Close"]), 2) if r["Close"] == r["Close"] else None,
                    "volume": int(r["Volume"]) if r["Volume"] == r["Volume"] else None,
                })
            # 整行缺失补齐：指数类代码（^VIX/^VXN/^TNX）偶发缺最新已完成交易日整行。
            # 只补 ref 一个日期（更早的缺行不追——上游通常只丢最新日）。
            if ref < as_of and rows and not any(b["date"] == ref for b in rows):
                fill = agg_1m_daily(tkr, ref)
                if fill:
                    rows.append({
                        "date": ref,
                        "open": round(fill["Open"], 2) if fill.get("Open") is not None else None,
                        "high": round(fill["High"], 2) if fill.get("High") is not None else None,
                        "low": round(fill["Low"], 2) if fill.get("Low") is not None else None,
                        "close": round(fill["Close"], 2) if fill.get("Close") is not None else None,
                        "volume": fill.get("Volume"),
                    })
                    rows.sort(key=lambda b: b["date"])
                    out["notes"].append(
                        f"{tkr} 缺 {ref} 整行日线，已用同日 1 分钟 bar 聚合补入"
                        f"（口径：{'当日全部 1 分钟 bar' if tkr.endswith('=F') else '常规时段 09:30–16:00 美东'}）")
            entry = {"ticker": tkr, "bars": rows,
                     "last_date": rows[-1]["date"] if rows else None}
            if tkr in ("^VIX", "^VXN"):
                _attach_1y_vol_percentile(entry, h, ref)
            out["proxies"].append(entry)
        except Exception as exc:  # noqa: BLE001
            out["notes"].append(f"{tkr}: {type(exc).__name__}: {exc}")

    for p in out["proxies"]:
        for b in p["bars"]:
            if b.get("high") and b.get("low") and b.get("low") > 0:
                b["intraday_range_pct"] = round((b["high"] - b["low"]) / b["low"] * 100, 2)
                if p["ticker"] == "^TNX":
                    b["range_bp"] = round((b["high"] - b["low"]) * 100, 1)
            if b.get("high") and b.get("close"):
                b["close_vs_high_pct"] = round((b["close"] - b["high"]) / b["high"] * 100, 2)

    out["as_of_bar"] = as_of
    return out


# ---------------------------------------------------------------------------
# 跨资产基准通道（2026-10-22 新增）
# ---------------------------------------------------------------------------
# 为什么必须单列：指数报告此前只有「权益内部」证据（价格/期权/广度）与 FRED 宏观，
# 缺三样跨资产基准——**纳斯达克100期货**（同一标的的衍生品定价，含隔夜信息与
# 展期成本）、**原油**（通胀与风险偏好代理）、**美债收益率曲线**（无风险利率与
# 衰退定价）。三者是用户点名要求的基础数据，故从 §12 的代理通道独立出来，
# 单独成节、单独登记健康度，任一缺失即进台账，**不允许静默降级**。

#: 代码 → 中文名。^TNX/^FVX/^TYX 单位为百分数（如 41.50 = 4.150%）。
CROSS_ASSET_TICKERS: dict[str, str] = {
    "NQ=F": "纳斯达克100 E-mini 期货（主力连续）",
    "CL=F": "WTI 原油期货（主力连续）",
    "BZ=F": "布伦特原油期货（主力连续）",
    "^TNX": "美债 10 年期收益率（CBOE）",
    "^FVX": "美债 5 年期收益率（CBOE）",
    "^TYX": "美债 30 年期收益率（CBOE）",
}

#: 健康度登记分组。键名同时是 `_gap_ledger.py` RULES 的通道名（两边必须一致）。
CROSS_ASSET_GROUPS: dict[str, tuple[str, ...]] = {
    "cross_asset:nq_futures": ("NQ=F",),
    "cross_asset:crude": ("CL=F", "BZ=F"),
    "cross_asset:treasury": ("^TNX", "^FVX", "^TYX"),
}


def fetch_cross_asset_proxies(as_of: str, ref_date: str | None = None,
                              days: int = 8) -> dict:
    """取纳指100期货 / 原油 / 美债收益率曲线的日线 OHLC 与新鲜度。

    「最新不能有缺口」的判定口径：**每个代码最后一个已收盘日线 bar 的日期
    必须等于 ref_date**（默认取 as_of；调用方应传入指数自身最后一根已收盘
    bar 的日期，因为盘中/盘前采集时 as_of 当日尚未收盘）。早于 ref_date ⇒
    该代码记 stale 并单独返回，由调用方登记健康度、进缺口台账。

    ⚠️ 未收盘 bar 处理（与 `collect.py::_price_summary` 同一纪律）：期货
    （NQ/CL/BZ）近乎 24 小时交易，as_of 当日会有一根**只覆盖隔夜时段**的
    未收盘 bar。它保留在 bars 里供展示，但 `last_completed_*` 字段与一切
    派生计算**只用到 ≤ ref_date 的 bar**，不用当日未收盘价。
    """
    import yfinance as yf

    ref = ref_date or as_of
    out: dict = {"proxies": [], "notes": [], "as_of": as_of, "ref_date": ref}
    for tkr, label in CROSS_ASSET_TICKERS.items():
        try:
            h = yf.Ticker(tkr).history(period=f"{days}d")
            if h.empty:
                out["notes"].append(f"{tkr}: 无数据")
                continue
            # ★ 2026-10-22：yfinance 日线聚合曾对最新已完成交易日全天 NaN
            #   ⇒ 1 分钟 bar 聚合计齐（口径随 notes 进证据包）。
            from tradingagents.dataflows.nan_daily_fix import (
                agg_1m_daily,
                patch_nan_ohlcv,
            )

            h, _nan_notes = patch_nan_ohlcv(h, tkr)
            out["notes"].extend(_nan_notes)
            rows = []
            for idx, r in h.tail(days).iterrows():
                rows.append({
                    "date": idx.strftime("%Y-%m-%d"),
                    "open": round(float(r["Open"]), 3) if r["Open"] == r["Open"] else None,
                    "high": round(float(r["High"]), 3) if r["High"] == r["High"] else None,
                    "low": round(float(r["Low"]), 3) if r["Low"] == r["Low"] else None,
                    "close": round(float(r["Close"]), 3) if r["Close"] == r["Close"] else None,
                    "volume": int(r["Volume"]) if r["Volume"] == r["Volume"] else None,
                })
            # 整行缺失补齐：收益率指数（^TNX/^FVX/^TYX）偶发缺最新已完成交易日
            # **整行**（不是 NaN 而是没有该日期）。同一上游的 1 分钟 bar 仍在，
            # 聚合补入并声明口径；补不进则留给新鲜度自检报 stale，不编造。
            if ref < as_of and not any(b["date"] == ref for b in rows):
                fill = agg_1m_daily(tkr, ref)
                if fill:
                    rows.append({
                        "date": ref,
                        "open": round(fill["Open"], 3) if fill.get("Open") is not None else None,
                        "high": round(fill["High"], 3) if fill.get("High") is not None else None,
                        "low": round(fill["Low"], 3) if fill.get("Low") is not None else None,
                        "close": round(fill["Close"], 3) if fill.get("Close") is not None else None,
                        "volume": fill.get("Volume"),
                    })
                    rows.sort(key=lambda b: b["date"])
                    out["notes"].append(
                        f"{tkr} 缺 {ref} 整行日线，已用同日 1 分钟 bar 聚合补入"
                        f"（口径：{'当日全部 1 分钟 bar' if tkr.endswith('=F') else '常规时段 09:30–16:00 美东'}）")
            completed = [b for b in rows if b["date"] <= ref and b["close"] is not None]
            last_c = completed[-1] if completed else None
            partial = [b for b in rows if b["date"] > ref]
            out["proxies"].append({
                "ticker": tkr, "label": label, "bars": rows,
                "last_date": last_c["date"] if last_c else None,
                "last_close": last_c["close"] if last_c else None,
                "age_days": ((dt.date.fromisoformat(ref)
                              - dt.date.fromisoformat(last_c["date"])).days
                             if last_c else None),
                "fresh": bool(last_c and last_c["date"] == ref),
                "partial_bars": partial,
            })
        except Exception as exc:  # noqa: BLE001
            out["notes"].append(f"{tkr}: {type(exc).__name__}: {exc}")

    for p in out["proxies"]:
        for b in p["bars"]:
            if b.get("high") and b.get("low") and b.get("low") > 0:
                b["intraday_range_pct"] = round((b["high"] - b["low"]) / b["low"] * 100, 3)

    # 组级汇总：供健康度登记与缺口台账使用（missing 优先于 stale 报告）
    out["group_status"] = {}
    for grp, tkrs in CROSS_ASSET_GROUPS.items():
        got = {p["ticker"]: p for p in out["proxies"] if p["ticker"] in tkrs}
        missing = [t for t in tkrs if t not in got or not got[t]["last_date"]]
        stale = [t for t, p in got.items() if t not in missing and not p["fresh"]]
        status = "unavailable" if missing else ("stale" if stale else "ok")
        out["group_status"][grp] = {"status": status, "missing": missing, "stale": stale}
    return out
