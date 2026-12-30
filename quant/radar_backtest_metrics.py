# lifecycle: reusable
# created: 2026-12-30
# usage: from quant.radar_backtest_metrics import simulate_portfolio, summarize_backtest, compute_is_oos_split   （库；由 quant/radar_backtest.py 调用）
"""机构级双市场回测统计与每日净值模拟引擎（纯函数，零网络 IO）。

严格实现 7 项机构回测标准：
1. 逐日盯市净值（含费前 Gross 与扣费 Net 双曲线）；
2. 分自然年收益表（策略费前/费后、基准收益、年化超额 Alpha、年度最大回撤、平均持股数）；
3. 相对沪深 300 / 标普 500 的超额收益（CAGR Alpha、IR、Sharpe、Sortino、Calmar）；
4. 最大回撤与精确恢复时间（峰值日、谷底日、创新高恢复日、交易日/自然日恢复天数或「未恢复」）；
5. 调仓期胜率、超额胜率、个股持仓胜率、盈亏比（均盈/均亏）、年化单边换手率与真实交易成本拖累；
6. 退市/价格中断强制残值折损（默认 `-30%` 惩罚，绝不静默丢弃持仓）；
7. 样本内（IS）vs 样本外（OOS）锁参拆分与自动过拟合衰减告警（OOS 衰减 >40% 亮红灯）。
"""
from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd


def compute_mdd_and_recovery(equity: pd.Series) -> dict[str, Any]:
    """计算最大回撤、峰谷日期及创新高恢复时间（纯函数）。"""
    s = equity.dropna()
    if len(s) < 2:
        return {
            "max_drawdown_pct": 0.0, "peak_date": "", "trough_date": "",
            "recovery_date": None, "recovery_trading_days": None,
            "recovery_calendar_days": None, "trough_to_recovery_days": None,
        }
    vals = s.to_numpy(dtype=float)
    dates = list(s.index)
    run_max = np.maximum.accumulate(vals)
    dd = vals / run_max - 1.0
    trough_i = int(np.argmin(dd))
    mdd = float(dd[trough_i])
    peak_i = int(np.argmax(vals[: trough_i + 1])) if trough_i > 0 else 0
    peak_val = float(vals[peak_i])

    rec_i: int | None = None
    if mdd < 0:
        for j in range(trough_i + 1, len(vals)):
            if vals[j] >= peak_val * (1.0 - 1e-9):
                rec_i = j
                break
    else:
        rec_i = trough_i

    peak_d = pd.Timestamp(dates[peak_i])
    trough_d = pd.Timestamp(dates[trough_i])
    if rec_i is not None:
        rec_d = pd.Timestamp(dates[rec_i])
        rec_str: str | None = rec_d.strftime("%Y-%m-%d")
        rec_td = int(rec_i - peak_i)
        rec_cd = int((rec_d - peak_d).days)
        t2r_td = int(rec_i - trough_i)
    else:
        rec_str = None
        rec_td = rec_cd = t2r_td = None

    return {
        "max_drawdown_pct": round(mdd * 100.0, 2),
        "peak_date": peak_d.strftime("%Y-%m-%d"),
        "trough_date": trough_d.strftime("%Y-%m-%d"),
        "recovery_date": rec_str,
        "recovery_trading_days": rec_td,
        "recovery_calendar_days": rec_cd,
        "trough_to_recovery_days": t2r_td,
    }


def _annualized_return_pct(s: pd.Series) -> float:
    s = s.dropna()
    if len(s) < 2 or float(s.iloc[0]) <= 0:
        return 0.0
    days = max((pd.Timestamp(s.index[-1]) - pd.Timestamp(s.index[0])).days, 1)
    years = days / 365.25
    tot = float(s.iloc[-1]) / float(s.iloc[0])
    if tot <= 0:
        return -100.0
    return round((tot ** (1.0 / years) - 1.0) * 100.0, 2)


def _risk_ratios(
    net_eq: pd.Series, bench_eq: pd.Series, rf_annual_pct: float = 2.0
) -> dict[str, float]:
    n_ret = net_eq.pct_change().dropna()
    b_ret = bench_eq.reindex(net_eq.index).ffill().pct_change().dropna()
    common = n_ret.index.intersection(b_ret.index)
    if len(common) < 20:
        return {"sharpe": 0.0, "sortino": 0.0, "info_ratio": 0.0, "vol_pct": 0.0}
    nr = n_ret.loc[common]
    br = b_ret.loc[common]
    rf_d = (rf_annual_pct / 100.0) / 252.0
    ex = nr - rf_d
    vol = float(nr.std(ddof=1)) * math.sqrt(252.0)
    sharpe = (float(ex.mean()) * 252.0 / vol) if vol > 1e-9 else 0.0
    down = ex[ex < 0]
    d_vol = float(down.std(ddof=1)) * math.sqrt(252.0) if len(down) >= 5 else vol
    sortino = (float(ex.mean()) * 252.0 / d_vol) if d_vol > 1e-9 else 0.0
    active = nr - br
    te = float(active.std(ddof=1)) * math.sqrt(252.0)
    ir = (float(active.mean()) * 252.0 / te) if te > 1e-9 else 0.0
    return {
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "info_ratio": round(ir, 2),
        "vol_pct": round(vol * 100.0, 2),
    }


def compute_calendar_year_table(
    gross_eq: pd.Series,
    net_eq: pd.Series,
    bench_eq: pd.Series,
    period_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """逐自然年拆解收益、基准、净超额 Alpha、年度最大回撤与平均持股数（纯函数）。"""
    if net_eq.empty:
        return []
    b_aligned = bench_eq.reindex(net_eq.index).ffill()
    years = sorted({pd.Timestamp(d).year for d in net_eq.index})
    rows: list[dict[str, Any]] = []
    for yr in years:
        mask = [pd.Timestamp(d).year == yr for d in net_eq.index]
        sub_n = net_eq.loc[mask]
        sub_g = gross_eq.loc[mask]
        sub_b = b_aligned.loc[mask]
        if len(sub_n) < 5:
            continue
        # 以年初前最后一个交易日收盘作年度起点，保证年度收益连乘等于总收益
        prev_idx = net_eq.index[net_eq.index < sub_n.index[0]]
        g0 = float(gross_eq.loc[prev_idx[-1]]) if len(prev_idx) else float(sub_g.iloc[0])
        n0 = float(net_eq.loc[prev_idx[-1]]) if len(prev_idx) else float(sub_n.iloc[0])
        b0 = float(b_aligned.loc[prev_idx[-1]]) if len(prev_idx) else float(sub_b.iloc[0])
        g_ret = (float(sub_g.iloc[-1]) / g0 - 1.0) * 100.0 if g0 > 0 else 0.0
        n_ret = (float(sub_n.iloc[-1]) / n0 - 1.0) * 100.0 if n0 > 0 else 0.0
        b_ret = (float(sub_b.iloc[-1]) / b0 - 1.0) * 100.0 if b0 > 0 else 0.0
        yr_mdd = compute_mdd_and_recovery(sub_n)["max_drawdown_pct"]
        yr_periods = [p for p in period_records if str(p.get("start_date", ""))[:4] == str(yr)]
        avg_h = round(sum(p["n_holdings"] for p in yr_periods) / len(yr_periods), 1) if yr_periods else 0.0
        rows.append({
            "year": yr,
            "gross_ret_pct": round(g_ret, 2),
            "net_ret_pct": round(n_ret, 2),
            "bench_ret_pct": round(b_ret, 2),
            "alpha_pct": round(n_ret - b_ret, 2),
            "mdd_pct": yr_mdd,
            "avg_holdings": avg_h,
        })
    return rows


def summarize_backtest(
    gross_eq: pd.Series,
    net_eq: pd.Series,
    bench_eq: pd.Series,
    period_records: list[dict[str, Any]],
    trade_returns: list[float],
    *,
    rf_annual_pct: float = 2.0,
) -> dict[str, Any]:
    """汇总全部机构级绩效指标（收益/Alpha/回撤恢复/胜率/盈亏比/换手率/成本拖累）。"""
    if len(net_eq) < 2:
        return {}
    b_al = bench_eq.reindex(net_eq.index).ffill()
    tot_g = round((float(gross_eq.iloc[-1]) / float(gross_eq.iloc[0]) - 1.0) * 100.0, 2)
    tot_n = round((float(net_eq.iloc[-1]) / float(net_eq.iloc[0]) - 1.0) * 100.0, 2)
    tot_b = round((float(b_al.iloc[-1]) / float(b_al.iloc[0]) - 1.0) * 100.0, 2)
    cagr_g = _annualized_return_pct(gross_eq)
    cagr_n = _annualized_return_pct(net_eq)
    cagr_b = _annualized_return_pct(b_al)
    mdd_n = compute_mdd_and_recovery(net_eq)
    mdd_b = compute_mdd_and_recovery(b_al)
    ratios = _risk_ratios(net_eq, b_al, rf_annual_pct=rf_annual_pct)
    calmar = round(cagr_n / abs(mdd_n["max_drawdown_pct"]), 2) if mdd_n["max_drawdown_pct"] < -0.1 else 0.0

    days = max((pd.Timestamp(net_eq.index[-1]) - pd.Timestamp(net_eq.index[0])).days, 1)
    years = max(days / 365.25, 0.25)
    n_per = len(period_records)
    per_win = round(sum(1 for p in period_records if p["net_ret_pct"] > 0) / n_per * 100.0, 1) if n_per else 0.0
    alp_win = round(sum(1 for p in period_records if p["net_ret_pct"] > p["bench_ret_pct"]) / n_per * 100.0, 1) if n_per else 0.0
    ann_turn = round(sum(p["turnover_one_way"] for p in period_records) / years * 100.0, 1) if n_per else 0.0
    avg_hold = round(sum(p["n_holdings"] for p in period_records) / n_per, 1) if n_per else 0.0
    avg_cash = round(sum(p["cash_weight_pct"] for p in period_records) / n_per, 1) if n_per else 0.0

    wins = [r for r in trade_returns if r > 0]
    losses = [r for r in trade_returns if r <= 0]
    trade_win = round(len(wins) / len(trade_returns) * 100.0, 1) if trade_returns else 0.0
    avg_w = (sum(wins) / len(wins)) if wins else 0.0
    avg_l = abs(sum(losses) / len(losses)) if losses else 0.0
    pl_ratio = round(avg_w / avg_l, 2) if avg_l > 1e-9 else (9.99 if avg_w > 0 else 0.0)

    return {
        "start_date": pd.Timestamp(net_eq.index[0]).strftime("%Y-%m-%d"),
        "end_date": pd.Timestamp(net_eq.index[-1]).strftime("%Y-%m-%d"),
        "years": round(years, 2),
        "total_gross_ret_pct": tot_g,
        "total_net_ret_pct": tot_n,
        "bench_total_ret_pct": tot_b,
        "total_alpha_pct": round(tot_n - tot_b, 2),
        "cagr_gross_pct": cagr_g,
        "cagr_net_pct": cagr_n,
        "bench_cagr_pct": cagr_b,
        "annual_alpha_pct": round(cagr_n - cagr_b, 2),
        "annual_cost_drag_pct": round(cagr_g - cagr_n, 2),
        "sharpe": ratios["sharpe"],
        "sortino": ratios["sortino"],
        "info_ratio": ratios["info_ratio"],
        "calmar": calmar,
        "vol_pct": ratios["vol_pct"],
        "mdd": mdd_n,
        "bench_mdd": mdd_b,
        "period_count": n_per,
        "period_win_rate_pct": per_win,
        "alpha_win_rate_pct": alp_win,
        "trade_count": len(trade_returns),
        "trade_win_rate_pct": trade_win,
        "profit_loss_ratio": pl_ratio,
        "annual_turnover_pct": ann_turn,
        "avg_holdings": avg_hold,
        "avg_cash_pct": avg_cash,
    }


def compute_is_oos_split(
    gross_eq: pd.Series,
    net_eq: pd.Series,
    bench_eq: pd.Series,
    period_records: list[dict[str, Any]],
    trade_records: list[dict[str, Any]],
    *,
    split_date: str = "2023-01-01",
    rf_annual_pct: float = 2.0,
) -> dict[str, Any]:
    """样本内（IS < split_date）vs 样本外（OOS >= split_date）锁参检验与过拟合衰减告警。"""
    sp = pd.Timestamp(split_date)
    g_is, n_is = gross_eq[gross_eq.index < sp], net_eq[net_eq.index < sp]
    g_oos, n_oos = gross_eq[gross_eq.index >= sp], net_eq[net_eq.index >= sp]
    p_is = [p for p in period_records if pd.Timestamp(p["start_date"]) < sp]
    p_oos = [p for p in period_records if pd.Timestamp(p["start_date"]) >= sp]
    t_is = [t["ret_pct"] for t in trade_records if pd.Timestamp(t["start_date"]) < sp]
    t_oos = [t["ret_pct"] for t in trade_records if pd.Timestamp(t["start_date"]) >= sp]

    is_sum = summarize_backtest(g_is, n_is, bench_eq, p_is, t_is, rf_annual_pct=rf_annual_pct)
    oos_sum = summarize_backtest(g_oos, n_oos, bench_eq, p_oos, t_oos, rf_annual_pct=rf_annual_pct)

    is_sh, oos_sh = is_sum.get("sharpe", 0.0), oos_sum.get("sharpe", 0.0)
    is_al, oos_al = is_sum.get("annual_alpha_pct", 0.0), oos_sum.get("annual_alpha_pct", 0.0)
    sh_ret = round(oos_sh / is_sh, 2) if is_sh > 0.1 else None
    overfit = False
    note = "样本外表现稳健（锁参未见显著衰减）"
    if is_sh > 0.2 and oos_sh < is_sh * 0.60:
        overfit = True
        note = f"样本外夏普衰减超 40%（IS {is_sh:.2f} → OOS {oos_sh:.2f}），存在过拟合或风格切换风险"
    elif is_al > 1.0 and oos_al < 0.0:
        overfit = True
        note = f"样本外年化超额转负（IS {is_al:+.2f}% → OOS {oos_al:+.2f}%），须警惕风格周期失效"
    elif oos_al < 0.0 and is_al <= 0.0:
        note = f"样本内外均未稳定跑赢基准（IS {is_al:+.2f}% / OOS {oos_al:+.2f}%），策略核心价值在回撤控制与排雷"
    return {
        "split_date": split_date,
        "in_sample": is_sum,
        "out_of_sample": oos_sum,
        "oos_sharpe_retention": sh_ret,
        "overfit_warning": overfit,
        "overfit_note": note,
    }


def _compute_drifted_weights(
    prev_weights: dict[str, float],
    prev_cash: float,
    period_mults: dict[str, float],
    cash_mult: float,
) -> tuple[dict[str, float], float]:
    """计算调仓前真实漂移权重（含复利漂移与退市残值折损）。"""
    raw_eq = {tk: w * period_mults.get(tk, 1.0) for tk, w in prev_weights.items()}
    raw_cash = prev_cash * cash_mult
    tot = sum(raw_eq.values()) + raw_cash
    if tot <= 1e-12:
        return {}, 1.0
    return {tk: v / tot for tk, v in raw_eq.items()}, raw_cash / tot


def _step_holding_period(
    t0: pd.Timestamp,
    sub_days: pd.Index,
    final_end: pd.Timestamp,
    target_w: dict[str, float],
    target_cash: float,
    p0_map: dict[str, float],
    adj_prices: pd.DataFrame,
    start_g: float,
    start_n: float,
    daily_cash_r: float,
    delist_haircut_pct: float,
    daily_g: dict[pd.Timestamp, float],
    daily_n: dict[pd.Timestamp, float],
    delist_events: list[dict[str, Any]],
) -> dict[str, float]:
    """逐日盯市一个调仓持有期，检测期中退市并施以保守残值折损（纯函数）。"""
    period_mults: dict[str, float] = {}
    valid_chosen = list(target_w)
    last_price_date = {
        tk: adj_prices[tk].dropna().index[-1]
        for tk in valid_chosen
        if not adj_prices[tk].dropna().empty
    }
    tk_series = {tk: adj_prices[tk].reindex(sub_days).ffill() for tk in valid_chosen}
    delisted_in_p: set[str] = set()

    for step_i, day in enumerate(sub_days[1:], start=1):
        eq_val = 0.0
        for tk, w in target_w.items():
            px = float(tk_series[tk].loc[day]) if pd.notna(tk_series[tk].loc[day]) else p0_map[tk]
            mult = px / p0_map[tk]
            lp = last_price_date.get(tk)
            if lp is not None and day > lp and (final_end - lp).days > 20:
                mult *= (1.0 - delist_haircut_pct / 100.0)
                if tk not in delisted_in_p:
                    delisted_in_p.add(tk)
                    delist_events.append({
                        "ticker": tk, "period": t0.strftime("%Y-%m-%d"),
                        "last_trade": lp.strftime("%Y-%m-%d"), "haircut_pct": delist_haircut_pct,
                    })
            eq_val += w * mult
            if step_i == len(sub_days) - 1:
                period_mults[tk] = mult
        cash_mult = (1.0 + daily_cash_r) ** step_i
        port_mult = eq_val + target_cash * cash_mult
        daily_g[day] = start_g * port_mult
        daily_n[day] = start_n * port_mult
    return period_mults


def _align_rebalance_days(
    rebalance_dates: list[pd.Timestamp], all_days: pd.Index
) -> list[pd.Timestamp]:
    valid: list[pd.Timestamp] = []
    for rd in sorted(rebalance_dates):
        pos = all_days.searchsorted(rd)
        if pos < len(all_days):
            td = pd.Timestamp(all_days[pos])
            if not valid or td > valid[-1]:
                valid.append(td)
    return valid


def _resolve_target_weights(
    chosen: list[str], adj_prices: pd.DataFrame, t0: pd.Timestamp, min_slots: int
) -> tuple[list[str], dict[str, float], dict[str, float], float]:
    valid_chosen: list[str] = []
    p0_map: dict[str, float] = {}
    for tk in chosen:
        if tk not in adj_prices.columns:
            continue
        s_tk = adj_prices[tk].loc[:t0].dropna()
        if not s_tk.empty and float(s_tk.iloc[-1]) > 0:
            valid_chosen.append(tk)
            p0_map[tk] = float(s_tk.iloc[-1])
    denom = max(min_slots, len(valid_chosen))
    target_w = dict.fromkeys(valid_chosen, 1.0 / denom) if valid_chosen else {}
    target_cash = max(0.0, 1.0 - sum(target_w.values()))
    return valid_chosen, p0_map, target_w, target_cash


def simulate_portfolio(
    rebalance_dates: list[pd.Timestamp],
    select_fn: Callable[[pd.Timestamp], list[str]],
    adj_prices: pd.DataFrame,
    bench_prices: pd.Series,
    *,
    cost_bps_one_way: float = 15.0,
    min_slots: int = 5,
    max_holdings: int = 15,
    delist_haircut_pct: float = 30.0,
    cash_annual_yield_pct: float = 0.0,
    rf_annual_pct: float = 2.0,
    split_date: str = "2023-01-01",
) -> dict[str, Any]:
    """纯函数：逐日盯市多期组合回测（支持费前/费后双曲线、真实漂移换手、退市残值折损、IS/OOS 拆分）。"""
    b_clean = bench_prices.dropna().sort_index()
    if b_clean.empty or len(rebalance_dates) < 2:
        return {"error": "价格序列或调仓日不足"}
    all_days = b_clean.index
    valid_rebs = _align_rebalance_days(rebalance_dates, all_days)
    if len(valid_rebs) < 2:
        return {"error": "有效交易调仓日不足"}

    daily_g: dict[pd.Timestamp, float] = {valid_rebs[0]: 1.0}
    daily_n: dict[pd.Timestamp, float] = {valid_rebs[0]: 1.0}
    nav_g, nav_n, prev_cash = 1.0, 1.0, 1.0
    prev_w: dict[str, float] = {}
    period_records: list[dict[str, Any]] = []
    trade_records: list[dict[str, Any]] = []
    delist_events: list[dict[str, Any]] = []

    cost_rate = cost_bps_one_way / 10000.0
    daily_cash_r = (cash_annual_yield_pct / 100.0) / 252.0
    final_end = pd.Timestamp(all_days[-1])
    bounds = [*valid_rebs, final_end]

    for idx in range(len(valid_rebs)):
        t0, t1 = bounds[idx], bounds[idx + 1]
        if t1 <= t0:
            continue
        sub_days = all_days[(all_days >= t0) & (all_days <= t1)]
        if len(sub_days) < 2:
            continue

        valid_chosen, p0_map, target_w, target_cash = _resolve_target_weights(
            select_fn(t0)[:max_holdings], adj_prices, t0, min_slots
        )
        traded_notional = sum(abs(target_w.get(tk, 0.0) - prev_w.get(tk, 0.0)) for tk in (set(prev_w) | set(target_w)))
        one_way_turn = traded_notional / 2.0
        cost_drag = traded_notional * cost_rate
        prev_nav_n = nav_n
        start_g, start_n = nav_g, prev_nav_n * (1.0 - cost_drag)
        b0, b1 = float(b_clean.loc[t0]), float(b_clean.loc[sub_days[-1]])

        period_mults = _step_holding_period(
            t0, sub_days, final_end, target_w, target_cash, p0_map, adj_prices,
            start_g, start_n, daily_cash_r, delist_haircut_pct, daily_g, daily_n, delist_events,
        )
        nav_g, nav_n = daily_g[sub_days[-1]], daily_n[sub_days[-1]]
        prev_w, prev_cash = _compute_drifted_weights(
            target_w, target_cash, period_mults, (1.0 + daily_cash_r) ** (len(sub_days) - 1)
        )
        end_s = sub_days[-1].strftime("%Y-%m-%d")
        t0_s = t0.strftime("%Y-%m-%d")
        for tk, mult in period_mults.items():
            trade_records.append({"start_date": t0_s, "end_date": end_s, "ticker": tk, "ret_pct": round((mult - 1.0) * 100.0, 2)})
        period_records.append({
            "start_date": t0_s, "end_date": end_s, "n_holdings": len(valid_chosen),
            "tickers": valid_chosen, "cash_weight_pct": round(target_cash * 100.0, 1),
            "turnover_one_way": round(one_way_turn, 4), "cost_drag_pct": round(cost_drag * 100.0, 3),
            "gross_ret_pct": round((nav_g / start_g - 1.0) * 100.0, 2),
            "net_ret_pct": round((nav_n / prev_nav_n - 1.0) * 100.0, 2),
            "bench_ret_pct": round((b1 / b0 - 1.0) * 100.0, 2) if b0 > 0 else 0.0,
        })

    g_ser, n_ser = pd.Series(daily_g).sort_index(), pd.Series(daily_n).sort_index()
    b_sub = b_clean.reindex(n_ser.index).ffill()
    b_norm = b_sub / float(b_sub.iloc[0])
    return {
        "gross_equity": g_ser, "net_equity": n_ser, "bench_equity": b_norm,
        "summary": summarize_backtest(g_ser, n_ser, b_norm, period_records, [t["ret_pct"] for t in trade_records], rf_annual_pct=rf_annual_pct),
        "annual": compute_calendar_year_table(g_ser, n_ser, b_norm, period_records),
        "is_oos": compute_is_oos_split(g_ser, n_ser, b_norm, period_records, trade_records, split_date=split_date, rf_annual_pct=rf_annual_pct),
        "periods": period_records, "trades": trade_records, "delist_events": delist_events,
    }
