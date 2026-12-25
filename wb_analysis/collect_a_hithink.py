# lifecycle: reusable
# created: 2026-12-25
# usage: ./.venv/Scripts/python.exe wb_analysis/collect_a_hithink.py 513180 2026-12-23 [--kind auto|etf|stock] [--no-options]
"""A 股个股 / A 股 ETF 同花顺公开 REST API 补充采集器（产 `<TICKER>_<DATE>.ths.md`）。

## 为什么需要它（2026-12-25）
与 `collect_hk_stock.py` 产出 `.hk.md` 补充包同构，本工具以只读证据副档补齐 `westock` 的四大短板：
1. **A 股 / 跨境 ETF 净值交叉核验 + QDII 额度 + 持有人结构 / 同类排名回撤**：
   直击 `westock` 偶发净值涨跌幅口径异常、份额变动恒为 0 与缺失 QDII 限购额度的问题；
2. **A 股宽基期权环境定量代理（`options` 公开域）**：
   采样沪深300 / 上证50 宽基期权近月代表性 Call/Put 合约日线成交量与持仓量（PCR），
   把 §9「宽基期权环境参考」从纯文字升级为定量参考（仍显式声明异口径，不替代 `option_structure` 决定性缺口）；
3. **A 股个股本土交易情绪与博弈（`a-share` 公开域）**：
   涨停封板率/连板梯队温度计、龙虎榜与个股机构席位净额、同花顺近 14 日人气热榜排名走势、
   当日集合竞价与异动解读、公告列表（严格按 `as_of` 截断防前视偏差）；
4. **独立一键连通性自检（`--check-auth`）**与行情/估值灾备对照。

## 退出码
0 = 补充包已写入（或 `--check-auth` 通过）；1 = 非 A 股标的、未配置 Key 或鉴权/写入失败。
"""
from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
EVID = ROOT / "wb_analysis" / "evidence"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wb_analysis import _clock  # noqa: E402
from wb_analysis._hithink import (  # noqa: E402
    ENV_API_KEY,
    HithinkClient,
    HithinkError,
    filter_items_asof,
    infer_asset_kind,
    is_configured,
    shanghai_date_from_ms,
    to_thscode,
)

#: 宽基期权品种优先序（上交所/深交所宽基 ETF 期权 + 中金所股指期权公开品种）
_BROAD_OPTION_VARIETIES = ("510300O", "510050O", "510500O", "588000O", "159915O", "IO", "HO", "MO")
#: 单次采样宽基期权日 K 的最大合约数（严格保护免费日额度与秒频控）
MAX_OPTION_SAMPLE_CONTRACTS = 12
#: QDII 额度默认查询分类
_QDII_TABS = ("remen", "nazhi100")


def _fmt_num(val: Any, digits: int = 2, suffix: str = "") -> str:
    if val is None or val == "":
        return "—"
    try:
        return f"{float(val):.{digits}f}{suffix}"
    except (ValueError, TypeError):
        return str(val)


def _fmt_yi(val: Any, *, signed: bool = False) -> str:
    if val is None or val == "":
        return "—"
    try:
        x = float(val)
    except (ValueError, TypeError):
        return str(val)
    fmt = "+" if signed else ""
    if abs(x) >= 1e8:
        return f"{x / 1e8:{fmt}.2f} 亿元"
    if abs(x) >= 1e4:
        return f"{x / 1e4:{fmt}.1f} 万元"
    return f"{x:{fmt}.0f} 元"


def _call_channel(
    health: dict[str, str],
    key: str,
    fn,
    *args,
    **kwargs,
) -> tuple[Any | None, str]:
    """安全调用单个同花顺公开通道并登记健康度（绝不静默吞错）。"""
    try:
        data = fn(*args, **kwargs)
        health[key] = "ok"
        return data, ""
    except HithinkError as exc:
        tag = "daily_limited" if exc.code == 4001 and "daily" in str(exc).lower() else f"code={exc.code or exc.http_status}"
        health[key] = f"unavailable({tag})"
        return None, f"> ⚠ 通道 `{key}` 不可用：{exc}"
    except Exception as exc:  # noqa: BLE001
        health[key] = f"unavailable({type(exc).__name__})"
        return None, f"> ⚠ 通道 `{key}` 调用失败：{type(exc).__name__}: {exc}"


# ─────────────────────────────────────────────────────────────────────────────
# ETF 专属渲染块（净值交叉核验 / QDII 额度 / 持有人与回撤）
# ─────────────────────────────────────────────────────────────────────────────

def _render_etf_nav_and_market(
    client: HithinkClient, thscode: str, as_of: str, is_today: bool, health: dict[str, str]
) -> list[str]:
    lines = ["## 1. 同花顺场内行情与净值交叉核验", ""]
    start_dt = (dt.date.fromisoformat(as_of) - dt.timedelta(days=45)).isoformat()
    hist, err_h = _call_channel(health, "fund:market_historical", client.fund_market_historical, thscode, start_dt, as_of)
    nav_hist, err_n = _call_channel(health, "fund:nav_history", client.fund_nav_history, thscode, range_="month")
    snap = None
    nav_snap = None
    if is_today:
        snap, _ = _call_channel(health, "fund:market_snapshot", client.fund_market_snapshot, thscode)
        nav_snap, _ = _call_channel(health, "fund:nav_snapshot", client.fund_nav_snapshot, thscode)
    else:
        health["fund:market_snapshot"] = "skipped(historical_asof)"
        health["fund:nav_snapshot"] = "skipped(historical_asof)"

    bars_raw = (hist or {}).get("item") if isinstance(hist, dict) else []
    bars, dropped_b = filter_items_asof(bars_raw or [], as_of, ms_field="date_ms")
    bars.sort(key=lambda x: x.get("date_ms") or 0)
    close_map = {shanghai_date_from_ms(b.get("date_ms")): b.get("close_price") for b in bars}

    nav_raw = (nav_hist or {}).get("item") if isinstance(nav_hist, dict) else []
    navs, dropped_n = filter_items_asof(nav_raw or [], as_of, ms_field="nav_date")
    navs.sort(key=lambda x: x.get("nav_date") or 0)

    if err_h:
        lines.append(err_h)
    if err_n:
        lines.append(err_n)

    if snap and isinstance(snap, dict) and snap.get("item"):
        s0 = snap["item"][0]
        lines += [
            "```",
            f"同花顺场内行情快照 ({thscode}, {shanghai_date_from_ms(snap.get('timestamp')) or as_of}):",
            f"  - 最新价: {_fmt_num(s0.get('last_price'), 4)}  ｜ 昨收: {_fmt_num(s0.get('prev_price'), 4)}  ｜ 涨跌幅: {_fmt_num(s0.get('price_change_ratio_pct'), 2, '%')}",
            f"  - 成交量: {s0.get('volume', '—')}  ｜ 成交额: {_fmt_yi(s0.get('turnover'))}  ｜ 换手率: {_fmt_num(s0.get('turnover_ratio_pct'), 2, '%')}",
            "```",
            "",
        ]

    if nav_snap and isinstance(nav_snap, dict) and nav_snap.get("item"):
        ns = nav_snap["item"][0]
        nd = shanghai_date_from_ms(ns.get("nav_date")) or "—"
        lines += [
            f"- **最新净值快照**（`nav_date={nd}`）：单位净值 `{_fmt_num(ns.get('unit_nav'), 4)}` ｜ "
            f"复权净值 `{_fmt_num(ns.get('adj_nav'), 4)}` ｜ 官方日涨幅 `{_fmt_num(ns.get('chg_pct'), 2, '%')}`",
            "",
        ]

    if navs:
        lines += [
            "| 日期 | 单位净值 | 复权净值 | 场内收盘(前复权) | 估算折溢价 | 复算净值日变动 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        prev_u: float | None = None
        for row in navs[-10:]:
            day = shanghai_date_from_ms(row.get("nav_date")) or "—"
            u = row.get("unit_nav")
            a = row.get("adj_nav")
            c = close_map.get(day)
            disc = (
                f"{(float(c) - float(u)) / float(u) * 100:+.2f}%"
                if (c is not None and u not in (None, 0)) else "—"
            )
            chg = (
                f"{(float(u) - prev_u) / prev_u * 100:+.2f}%"
                if (u is not None and prev_u not in (None, 0)) else "—"
            )
            if u is not None:
                prev_u = float(u)
            lines.append(
                f"| {day} | {_fmt_num(u, 4)} | {_fmt_num(a, 4)} | {_fmt_num(c, 4)} | {disc} | {chg} |"
            )
        if dropped_b or dropped_n:
            lines.append(f"\n> as-of 过滤：剔除晚于 `{as_of}` 的行情 {dropped_b} 条、净值 {dropped_n} 条。")
    elif not err_n:
        lines.append("- 窗口内无可用同花顺净值记录。")
    lines.append("")
    return lines


def _render_etf_qdii_quota(
    client: HithinkClient, thscode: str, is_today: bool, health: dict[str, str]
) -> list[str]:
    lines = ["## 2. QDII 申购额度与限购状态", ""]
    if not is_today:
        health["fund:qdii_quota"] = "skipped(historical_asof)"
        lines += ["> 历史基准日复盘：QDII 额度接口无历史时间参数，为防前视偏差已跳过当日实时限购查询。", ""]
        return lines

    summary, err_s = _call_channel(health, "fund:quota_summary", client.fund_quota_summary, list(_QDII_TABS))
    qlist, err_l = _call_channel(health, "fund:quota_list", client.fund_quota_list, list(_QDII_TABS))
    if err_s:
        lines.append(err_s)
    if err_l:
        lines.append(err_l)

    if isinstance(summary, list) and summary:
        lines += ["| 分类 | 基金总数 | 可购数 | 无限额数 | 限额合计 |", "| --- | --- | --- | --- | --- |"]
        for s in summary:
            lines.append(
                f"| {s.get('name', '—')} | {s.get('total', '—')} | {s.get('buy', '—')} | "
                f"{s.get('unlimited', '—')} | {s.get('total_limit', '—')} |"
            )
        lines.append("")

    code6 = thscode.split(".", 1)[0]
    matched: list[dict[str, Any]] = []
    sample_limited: list[dict[str, Any]] = []
    if isinstance(qlist, list):
        for grp in qlist:
            for sub in (grp.get("sub_tab") or []):
                for fl in (sub.get("fund_list") or []):
                    fc = str(fl.get("thscode") or "")
                    if fc.startswith(code6):
                        matched.append(fl)
                    elif len(sample_limited) < 8:
                        sample_limited.append(fl)

    if matched:
        lines.append(f"**本标的（`{thscode}`）QDII 额度命中**：")
        for m in matched:
            qval = "无限额" if m.get("quota") is None else f"{m.get('quota')} 元"
            lines.append(
                f"- `{m.get('thscode')}` {m.get('fund_name', '')}：限额 **{qval}** ｜ 近一年收益 `{m.get('year', '—')}%`"
            )
    elif sample_limited:
        lines.append(f"- 本标的 `{thscode}` 未出现在默认限购清单（`{', '.join(_QDII_TABS)}`），可能为非 QDII 或未在热门限购池。")
        lines.append("- 同花顺热门 QDII 额度参照样本（前 5 条）：")
        for m in sample_limited[:5]:
            qval = "无限额" if m.get("quota") is None else f"{m.get('quota')} 元"
            lines.append(f"  - `{m.get('thscode')}` {m.get('fund_name', '')}：限额 {qval}")
    lines.append("")
    return lines


def _render_etf_holders_and_perf(
    client: HithinkClient, thscode: str, is_today: bool, health: dict[str, str]
) -> list[str]:
    lines = ["## 3. 持有人结构、同类排名与最大回撤", ""]
    holders, err_h = _call_channel(health, "fund:holders_detail", client.fund_holders_detail, thscode)
    if err_h:
        lines.append(err_h)
    elif isinstance(holders, dict) and holders.get("item"):
        lines += [
            "| 口径 | 报告日 | 机构占比 | 个人占比 | 持有人户数 | 户均份额 | 员工持有 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for it in holders["item"]:
            lines.append(
                f"| {it.get('merge_scope', '—')} | {shanghai_date_from_ms(it.get('report_date_ms')) or '—'} | "
                f"{_fmt_num(it.get('ins_position'), 2, '%')} | {_fmt_num(it.get('psnl_rate'), 2, '%')} | "
                f"{it.get('holder_amount', '—')} | {_fmt_num(it.get('avg_holder_share'), 2)} | "
                f"{_fmt_num(it.get('mgmt_staff_hold_rate'), 4, '%')} |"
            )
        lines.append("")

    if not is_today:
        health["fund:returns"] = "skipped(historical_asof)"
        health["fund:drawdowns"] = "skipped(historical_asof)"
        lines += ["> 历史基准日复盘：基金区间收益/最大回撤为当前滚动快照，已跳过以防前视偏差。", ""]
        return lines

    rets, err_r = _call_channel(health, "fund:returns", client.fund_returns, thscode)
    dds, err_d = _call_channel(health, "fund:drawdowns", client.fund_drawdowns, thscode)
    if err_r:
        lines.append(err_r)
    if err_d:
        lines.append(err_d)

    r_item = (rets or {}).get("item")[0] if (isinstance(rets, dict) and rets.get("item")) else None
    d_item = (dds or {}).get("item")[0] if (isinstance(dds, dict) and dds.get("item")) else None
    if r_item or d_item:
        lines += ["| 区间 | 自身收益 | 同类均值 | 同类排名 | 最大回撤 |", "| --- | --- | --- | --- | --- |"]
        for key, label in (
            ("week", "近1周"), ("month", "近1月"), ("tmonth", "近3月"),
            ("hyear", "近6月"), ("year", "近1年"), ("nowyear", "今年以来"), ("now", "成立以来"),
        ):
            rv = _fmt_num((r_item or {}).get(f"return_{key}"), 2, "%")
            pv = _fmt_num((r_item or {}).get(f"peer_average_{key}"), 2, "%")
            rk = (r_item or {}).get(f"rank_{key}")
            rt = (r_item or {}).get(f"rank_total_{key}")
            rk_str = f"{rk}/{rt}" if (rk is not None and rt is not None) else "—"
            dv = _fmt_num((d_item or {}).get(key), 2, "%")
            lines.append(f"| {label} | {rv} | {pv} | {rk_str} | {dv} |")
        lines.append("")
    return lines


# ─────────────────────────────────────────────────────────────────────────────
# 宽基期权环境定量代理（ETF 默认开启；严格限额采样，标注异口径）
# ─────────────────────────────────────────────────────────────────────────────

def _parse_option_side_and_strike(contract: dict[str, Any] | str) -> tuple[str | None, float | None, bool]:
    """从期权合约对象或代码解析 `(方向 call/put, 行权价, 是否标准非分红调整合约)`。

    兼容三类国内期权编码：
    - 中金所股指期权：`IO2701-C-4000.CFE` → `("call", 4000.0, True)`
    - 上交所/深交所 ETF 期权 `ticker`：`510300C2703M04400` / `159915P2703M003200` → `("call"/"put", 4.4 / 3.2, True)`
    - 兜底中文合约名：`300ETF购3月4400` / `50ETF沽3月2800A` → `("call"/"put", 4.4 / 2.8, False/True)`
    """
    if isinstance(contract, str):
        code, ticker, name = contract, contract, ""
    else:
        code = str(contract.get("thscode") or "")
        ticker = str(contract.get("ticker") or "")
        name = str(contract.get("name") or "")

    # 1) CFFEX 股指期权：IO2701-C-4000.CFE
    for s in (code, ticker):
        m = re.search(r"-(C|P)-(\d+(?:\.\d+)?)", s, re.IGNORECASE)
        if m:
            side = "call" if m.group(1).upper() == "C" else "put"
            return side, float(m.group(2)), True

    # 2) SSE / SZSE ETF 期权：510300C2703M04400 或 159915P2703M003200
    m_etf = re.fullmatch(r"\d{6}(C|P)\d{4}([MA])(\d{5,6})", ticker, re.IGNORECASE)
    if m_etf:
        side = "call" if m_etf.group(1).upper() == "C" else "put"
        is_std = m_etf.group(2).upper() == "M"
        return side, int(m_etf.group(3)) / 1000.0, is_std

    # 3) 中文名兜底：300ETF购3月4400 / 50ETF沽3月2800A
    m_cn = re.search(r"(购|沽)\d{1,2}月(\d{3,5})([A-Z]?)", name)
    if m_cn:
        side = "call" if m_cn.group(1) == "购" else "put"
        return side, int(m_cn.group(2)) / 1000.0, not bool(m_cn.group(3))

    return None, None, True


def _select_near_month_contracts(
    contracts: list[dict[str, Any]],
    as_of: str,
    *,
    preferred_ticker: str = "",
    max_count: int = MAX_OPTION_SAMPLE_CONTRACTS,
) -> tuple[str, str, list[dict[str, Any]]]:
    """纯函数：优先匹配本标的自带期权链，否则选宽基代表品种的近月标准 Call/Put 中段对称合约。"""
    by_var: dict[str, list[dict[str, Any]]] = {}
    for c in contracts:
        vc = str(c.get("variety_code") or "").upper()
        end_d = str(c.get("last_trade_date") or c.get("end_date") or "")
        if not vc or not end_d or end_d < as_of:
            continue
        by_var.setdefault(vc, []).append(c)

    code6 = preferred_ticker.split(".", 1)[0] if preferred_ticker else ""
    order = ((f"{code6}O",) if code6 else ()) + _BROAD_OPTION_VARIETIES
    chosen_var = next((v for v in order if v in by_var), "")
    if not chosen_var and by_var:
        chosen_var = sorted(by_var)[0]
    if not chosen_var:
        return "", "", []

    cands = by_var[chosen_var]
    expiries = sorted({str(c.get("last_trade_date") or c.get("end_date")) for c in cands})
    near_exp = expiries[0]
    near = [c for c in cands if str(c.get("last_trade_date") or c.get("end_date")) == near_exp]

    def _split(pool: list[dict[str, Any]], std_only: bool) -> tuple[list[tuple[float, dict[str, Any]]], list[tuple[float, dict[str, Any]]]]:
        cs, ps = [], []
        for c in pool:
            side, strike, is_std = _parse_option_side_and_strike(c)
            if std_only and not is_std:
                continue
            if side == "call" and strike is not None:
                cs.append((strike, c))
            elif side == "put" and strike is not None:
                ps.append((strike, c))
        return sorted(cs, key=lambda x: x[0]), sorted(ps, key=lambda x: x[0])

    calls, puts = _split(near, std_only=True)
    if not calls or not puts:
        calls, puts = _split(near, std_only=False)

    half = max(1, max_count // 2)

    def _mid_slice(seq: list[tuple[float, dict[str, Any]]], n: int) -> list[dict[str, Any]]:
        if len(seq) <= n:
            return [x[1] for x in seq]
        mid = len(seq) // 2
        lo = max(0, mid - n // 2)
        return [x[1] for x in seq[lo : lo + n]]

    selected = _mid_slice(calls, half) + _mid_slice(puts, half)
    if not selected:
        selected = near[:max_count]
    return chosen_var, near_exp, selected


def _render_broad_options_proxy(
    client: HithinkClient,
    as_of: str,
    health: dict[str, str],
    *,
    thscode: str = "",
    section_no: int = 4,
) -> list[str]:
    lines = [
        f"## {section_no}. A 股宽基期权环境定量代理（异口径参考）",
        "",
        "> ⚠ **口径声明**：本节采样国内宽基 ETF/股指期权近月中段行权价合约（限额采样以保护 API 额度），"
        "反映 A 股大盘期权风险偏好与持仓结构；若本标的本身非宽基期权对应 ETF，**本节属异口径参考，不得替代 `option_structure` 决定性缺口**。",
        "",
    ]
    vars_data, err_v = _call_channel(health, "options:varieties", client.options_varieties)
    cons_data, err_c = _call_channel(health, "options:contracts", client.options_contracts, limit=1000, offset=0)
    if err_v:
        lines.append(err_v)
    if err_c:
        lines.append(err_c)
        lines.append("")
        return lines

    contracts = (cons_data or {}).get("item") if isinstance(cons_data, dict) else []
    variety, expiry, picked = _select_near_month_contracts(contracts or [], as_of, preferred_ticker=thscode)
    if not picked:
        lines += ["- 未在合约列表中匹配到未到期的宽基期权合约。", ""]
        return lines

    var_name = variety
    if isinstance(vars_data, dict):
        for v in (vars_data.get("item") or []):
            if str(v.get("variety_code") or "").upper() == variety:
                var_name = f"{variety} ({v.get('name', '')})"
                break

    start_dt = (dt.date.fromisoformat(as_of) - dt.timedelta(days=10)).isoformat()
    call_vol = put_vol = call_oi = put_oi = 0.0
    rows: list[str] = []
    for c in picked:
        code = str(c.get("thscode") or "")
        cname = str(c.get("name") or "")
        side, strike, _ = _parse_option_side_and_strike(c)
        d, _ = _call_channel(health, f"options:daily:{code}", client.options_daily, code, start_dt, as_of)
        items = (d or {}).get("item") if isinstance(d, dict) else []
        kept, _ = filter_items_asof(items or [], as_of, ms_field="timestamp")
        if not kept:
            continue
        last = max(kept, key=lambda x: x.get("timestamp") or 0)
        vol = float(last.get("volume") or 0.0)
        oi = float(last.get("open_interest") or 0.0)
        if side == "call":
            call_vol += vol
            call_oi += oi
        elif side == "put":
            put_vol += vol
            put_oi += oi
        strike_digits = 3 if (strike is not None and strike < 100) else 2
        rows.append(
            f"| `{code}` | {cname or '—'} | {side or '—'} | {_fmt_num(strike, strike_digits)} | "
            f"{shanghai_date_from_ms(last.get('timestamp')) or '—'} | "
            f"{_fmt_num(last.get('close_price'), 4)} | {int(vol)} | {int(oi)} |"
        )

    pcr_vol = f"{put_vol / call_vol:.3f}" if call_vol > 0 else "—"
    pcr_oi = f"{put_oi / call_oi:.3f}" if call_oi > 0 else "—"
    own_tag = "（本标的自带场内期权链）" if thscode and variety == f"{thscode.split('.', 1)[0]}O" else "（异口径大盘期权代理）"
    lines += [
        f"- **参照宽基品种**：{var_name}{own_tag} ｜ 近月到期日 `{expiry}` ｜ 采样合约 `{len(rows)}/{len(picked)}` 个",
        f"- **采样汇总**：Call 成交 `{int(call_vol)}` / Put 成交 `{int(put_vol)}`（成交量 PCR = `{pcr_vol}`）｜ "
        f"Call 持仓 `{int(call_oi)}` / Put 持仓 `{int(put_oi)}`（持仓量 PCR = `{pcr_oi}`）",
        "",
    ]
    if rows:
        lines += [
            "| 合约代码 | 合约名 | 方向 | 行权价 | 日期 | 收盘价 | 成交量 | 持仓量(OI) |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
            *rows,
            "",
        ]
    return lines


# ─────────────────────────────────────────────────────────────────────────────
# A 股个股专属渲染块（灾备估值 / 涨停温度计 / 龙虎榜机构 / 热榜走势 / 竞价异动 / 公告）
# ─────────────────────────────────────────────────────────────────────────────

def _render_stock_quote_and_val(
    client: HithinkClient, thscode: str, as_of: str, is_today: bool, health: dict[str, str]
) -> list[str]:
    lines = ["## 1. 同花顺行情与估值交叉复核（westock 灾备口径）", ""]
    start_dt = (dt.date.fromisoformat(as_of) - dt.timedelta(days=20)).isoformat()
    hist, err_h = _call_channel(health, "ashare:historical", client.a_share_historical, thscode, start_dt, as_of)
    if err_h:
        lines.append(err_h)
    items = (hist or {}).get("item") if isinstance(hist, dict) else []
    kept, dropped = filter_items_asof(items or [], as_of, ms_field="date_ms")
    kept.sort(key=lambda x: x.get("date_ms") or 0)
    if kept:
        last = kept[-1]
        lines.append(
            f"- **前复权日线末根**（`{shanghai_date_from_ms(last.get('date_ms'))}`）："
            f"收 `{_fmt_num(last.get('close_price'), 3)}` ｜ 开 `{_fmt_num(last.get('open_price'), 3)}` ｜ "
            f"高 `{_fmt_num(last.get('high_price'), 3)}` ｜ 低 `{_fmt_num(last.get('low_price'), 3)}` ｜ "
            f"成交额 `{_fmt_yi(last.get('turnover'))}`"
        )
        if dropped:
            lines.append(f"  （as-of 过滤：已剔除晚于 `{as_of}` 的 {dropped} 根日线）")

    if is_today:
        val, err_v = _call_channel(health, "ashare:valuation", client.a_share_valuation, thscode)
        if err_v:
            lines.append(err_v)
        elif isinstance(val, dict) and val.get("item"):
            v0 = val["item"][0]
            lines += [
                f"- **同花顺估值快照**（`{shanghai_date_from_ms(val.get('timestamp')) or as_of}`）："
                f"PE(TTM) `{_fmt_num(v0.get('pe_ttm'), 4)}` ｜ PE(MRQ) `{_fmt_num(v0.get('pe_mrq'), 4)}` ｜ "
                f"PB(MRQ) `{_fmt_num(v0.get('pb_mrq'), 4)}` ｜ PS(TTM) `{_fmt_num(v0.get('ps_ttm'), 4)}` ｜ "
                f"PCF(TTM) `{_fmt_num(v0.get('pcf_ttm'), 4)}`",
            ]
    else:
        health["ashare:valuation"] = "skipped(historical_asof)"
        lines.append("> 历史基准日复盘：估值快照仅提供最新口径，已跳过防前视偏差。")
    lines.append("")
    return lines


def _render_stock_limit_and_lhb(
    client: HithinkClient, thscode: str, as_of: str, health: dict[str, str]
) -> list[str]:
    lines = ["## 2. A 股市场情绪温度计（涨停强度与连板梯队）", ""]
    lu, err_lu = _call_channel(health, "ashare:limit_up_stats", client.limit_up_statistics, as_of)
    if err_lu:
        lines.append(err_lu)
    elif isinstance(lu, dict):
        sr = lu.get("seal_rate")
        sr_str = f"{float(sr) * 100:.2f}%" if sr is not None else "—"
        exact = ", ".join(f"{b.get('board_num')}板×{b.get('stock_count')}" for b in (lu.get("exact_boards") or [])[:6])
        lines += [
            f"- 交易日 `{lu.get('trade_date', as_of)}`：涨停封板 **{lu.get('limit_up_stock_count', '—')}** 家 ｜ "
            f"炸板 **{lu.get('open_stock_count', '—')}** 家 ｜ 封板率 **{sr_str}**",
            f"- 连板高度分布：{exact or '无二板及以上记录'}",
        ]
    lines += ["", "## 3. 龙虎榜与机构席位博弈", ""]

    lhb, err_lhb = _call_channel(health, "ashare:dragon_tiger_list", client.dragon_tiger_list, as_of, board_type="all")
    inst, err_inst = _call_channel(health, "ashare:dragon_tiger_inst", client.dragon_tiger_institution, thscode, as_of)
    if err_lhb:
        lines.append(err_lhb)
    elif isinstance(lhb, dict):
        s_items = lhb.get("stock_items") or []
        hits = [x for x in s_items if str(x.get("thscode") or "").upper() == thscode]
        lines.append(
            f"- 全市场 `{lhb.get('trade_date', as_of)}` 龙虎榜上榜 **{lhb.get('stock_count', len(s_items))}** 只标的；"
            f"本股 `{thscode}` 上榜记录 **{len(hits)}** 条。"
        )
        for h in hits:
            lines.append(
                f"  - [{h.get('range_days', 1)}日榜] 龙虎榜净买 `{_fmt_yi(h.get('net_value'), signed=True)}` "
                f"（机构净买 `{_fmt_yi(h.get('org_net_value'), signed=True)}`，买/卖机构 {h.get('org_buy_num', 0)}/{h.get('org_sell_num', 0)} 家，"
                f"游资净买 `{_fmt_yi(h.get('hot_money_net_value'), signed=True)}`，原因：{h.get('limit_reason') or '—'}）"
            )
    if err_inst:
        lines.append(err_inst)
    elif isinstance(inst, dict) and inst.get("item"):
        lines += ["", "| 区间 | 起止日 | 机构买入 | 机构卖出 | 机构净买 | 买/卖机构数 | 净买占比 |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for it in inst["item"]:
            rate = f"{float(it['org_net_rate']) * 100:+.2f}%" if it.get("org_net_rate") is not None else "—"
            lines.append(
                f"| {it.get('range_days', '—')}日 | {it.get('start_date', '')}~{it.get('end_date', '')} | "
                f"{_fmt_yi(it.get('org_buy_value'))} | {_fmt_yi(it.get('org_sell_value'))} | "
                f"{_fmt_yi(it.get('org_net_value'), signed=True)} | {it.get('org_buy_num', 0)}/{it.get('org_sell_num', 0)} | {rate} |"
            )
    elif not err_inst:
        lines.append(f"- 个股机构席位详情：`{as_of}` 当日未登龙虎榜或无机构上榜记录。")
    lines.append("")
    return lines


def _render_stock_heat_auction_notice(
    client: HithinkClient, thscode: str, as_of: str, is_today: bool, health: dict[str, str]
) -> list[str]:
    lines = ["## 4. 同花顺人气热榜排名走势（A 股散户关注度量化源）", ""]
    start_dt = (dt.date.fromisoformat(as_of) - dt.timedelta(days=14)).isoformat()
    trend, err_t = _call_channel(health, "ashare:hot_rank_trend", client.hot_stock_rank_trend, thscode, start_dt, as_of)
    if err_t:
        lines.append(err_t)
    elif isinstance(trend, dict) and trend.get("item"):
        pts, _ = filter_items_asof(trend["item"], as_of, date_field="date")
        pts.sort(key=lambda x: str(x.get("date") or ""))
        if pts:
            first, last = pts[0], pts[-1]
            r0, r1 = first.get("rank"), last.get("rank")
            delta = f"上升 {r0 - r1} 位" if (r0 and r1 and r0 > r1) else (f"下降 {r1 - r0} 位" if (r0 and r1 and r1 > r0) else "持平")
            lines.append(
                f"- 窗口 `{first.get('date')} ~ {last.get('date')}`（共 {len(pts)} 日）："
                f"人气排名由 **#{r0}** 变动至 **#{r1}**（{delta}；数值越小关注度越高）"
            )
            lines += ["", "| 日期 | 同花顺人气排名 |", "| --- | --- |"]
            for p in pts[-7:]:
                lines.append(f"| {p.get('date', '—')} | #{p.get('rank', '—')} |")
    else:
        lines.append("- 近 14 日无人气排名走势记录。")

    lines += ["", "## 5. 当日集合竞价与异动解读", ""]
    if is_today:
        auc, err_a = _call_channel(health, "ashare:auction", client.auction_snapshot, thscode, stage="final")
        ano, err_n = _call_channel(health, "ashare:anomaly", client.anomaly_stock, thscode)
        if err_a:
            lines.append(err_a)
        elif isinstance(auc, dict) and auc.get("item"):
            a0 = auc["item"][0]
            lines.append(
                f"- **集合竞价（{auc.get('auction_phase', 'final')}）**：竞价价 `{_fmt_num(a0.get('auction_price'), 3)}` "
                f"（`{_fmt_num(a0.get('auction_pct'), 2, '%')}`）｜ 竞价额 `{_fmt_yi(a0.get('auction_amount'))}` ｜ "
                f"竞价量比 `{_fmt_num(a0.get('auction_volume_ratio'), 2)}` ｜ 竞价换手 `{_fmt_num(a0.get('auction_turnover_pct'), 3, '%')}`"
            )
        if err_n:
            lines.append(err_n)
        elif isinstance(ano, dict) and ano.get("item"):
            for it in ano["item"]:
                kws = "、".join(it.get("keyword_list") or [])
                lines.append(f"- **[{it.get('tag_name', '异动')}]** {it.get('analysis_content', '')}（关键词：{kws or '—'}）")
        elif not err_n:
            lines.append("- 当日无触发同花顺异动解读标签。")
    else:
        health["ashare:auction"] = "skipped(historical_asof)"
        health["ashare:anomaly"] = "skipped(historical_asof)"
        lines.append("> 历史基准日复盘：集合竞价快照与当日异动解读无历史参数，已跳过以防前视偏差。")

    lines += ["", "## 6. 个股公告列表（同花顺 as-of 截断）", ""]
    ntc, err_nt = _call_channel(health, "news:notice_list", client.notice_list, thscode, limit=20)
    if err_nt:
        lines.append(err_nt)
    elif isinstance(ntc, dict) and ntc.get("items"):
        kept_n, dropped_n = filter_items_asof(ntc["items"], as_of, date_field="date")
        lines += ["| 日期 | 公告标题 |", "| --- | --- |"]
        for it in kept_n[:10]:
            title = str(it.get("title") or "").replace("|", "｜")
            lines.append(f"| {it.get('date') or '—'} | {title} |")
        if dropped_n:
            lines.append(f"\n> as-of 过滤：已剔除晚于 `{as_of}` 的公告 {dropped_n} 条。")
    lines.append("")
    return lines


def collect_supplement(
    ticker: str,
    date: str,
    *,
    kind: str = "auto",
    with_options: bool | None = None,
    requested_date: str | None = None,
    client: HithinkClient | None = None,
    evid_dir: Path | None = None,
) -> Path | None:
    """生成 `<TICKER>_<requested_date>.ths.md` 补充证据包并返回落盘路径。"""
    thscode = to_thscode(ticker)
    resolved_kind = infer_asset_kind(thscode) if kind == "auto" else kind
    if resolved_kind not in ("etf", "stock"):
        raise ValueError(f"不支持的 kind: {resolved_kind}")
    include_opt = (resolved_kind == "etf") if with_options is None else with_options
    cli = client or HithinkClient()

    today_cn = _clock.now(_clock.CN_TZ).strftime("%Y-%m-%d")
    is_today = date == today_cn
    out_date = requested_date or date
    health: dict[str, str] = {}

    body: list[str] = []
    if resolved_kind == "etf":
        body += _render_etf_nav_and_market(cli, thscode, date, is_today, health)
        body += _render_etf_qdii_quota(cli, thscode, is_today, health)
        body += _render_etf_holders_and_perf(cli, thscode, is_today, health)
        if include_opt:
            body += _render_broad_options_proxy(cli, date, health, thscode=thscode, section_no=4)
    else:
        body += _render_stock_quote_and_val(cli, thscode, date, is_today, health)
        body += _render_stock_limit_and_lhb(cli, thscode, date, health)
        body += _render_stock_heat_auction_notice(cli, thscode, date, is_today, health)
        if include_opt:
            body += _render_broad_options_proxy(cli, date, health, thscode=thscode, section_no=7)

    ok_cnt = sum(1 for v in health.values() if v == "ok")
    tot_cnt = len(health)
    kind_label = "A股ETF" if resolved_kind == "etf" else "A股个股"
    header = [
        f"# 同花顺补充证据包：{ticker}（{kind_label} · {thscode}）· 基准日 {date}",
        "",
        f"- 采集时点: {_clock.now(_clock.CN_TZ):%Y-%m-%d %H:%M} CST",
        "- 数据来源: 同花顺官方公开 REST API (`https://fuyao.aicubes.cn`，仅调用公开端点)",
        f"- 通道健康度: 成功 {ok_cnt} / {tot_cnt}"
        + ("（含日额熔断）" if cli.daily_limited else ""),
        "- 口径说明: 与主证据包并列，均为合法数字溯源来源；所有时间序列均按基准日严格 as-of 截断。",
        "",
        "---",
        "",
    ]
    footer = [
        "---",
        "",
        "## 附录：同花顺通道健康明细",
        "",
        "```",
        *[f"  - {k}: {v}" for k, v in health.items()],
        "```",
    ]
    out_dir = evid_dir or EVID
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{ticker}_{out_date}.ths.md"
    out_path.write_text("\n".join(header + body + footer) + "\n", encoding="utf-8", newline="\n")
    return out_path


def maybe_collect_supplement(
    ticker: str,
    effective_date: str,
    *,
    requested_date: str | None = None,
    kind: str = "auto",
    with_options: bool | None = None,
    evid_dir: Path | None = None,
) -> Path | None:
    """主采集器便捷钩子：仅当已配置 `HITHINK_FINANCE_API_KEY` 时生成 `.ths.md`，失败不阻断主包。"""
    if not is_configured():
        return None
    try:
        out = collect_supplement(
            ticker,
            effective_date,
            kind=kind,
            with_options=with_options,
            requested_date=requested_date,
            evid_dir=evid_dir,
        )
        if out:
            print(f"  ✓ 同花顺补充包已写入: {out.name}")
        return out
    except Exception as exc:  # noqa: BLE001 — 补充包失败绝不阻断主证据包
        print(f"  ⚠ 同花顺补充包采集跳过（{type(exc).__name__}: {exc}）")
        return None


def check_auth(client: HithinkClient | None = None) -> int:
    """验证 `HITHINK_FINANCE_API_KEY` 是否有效（查 600519.SH 快照，绝不打印密钥）。"""
    try:
        cli = client or HithinkClient()
        data = cli.a_share_snapshot("600519.SH")
    except HithinkError as exc:
        print(f"✗ 同花顺鉴权/连通性校验失败：{exc}")
        return 1
    items = (data or {}).get("item") if isinstance(data, dict) else []
    ts = shanghai_date_from_ms((data or {}).get("timestamp")) if isinstance(data, dict) else None
    price = items[0].get("last_price") if items else None
    print(f"✓ 同花顺公开 REST API 连接正常（600519.SH 最新价={price}，数据日期={ts or '—'}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="同花顺公开 REST API A 股补充证据采集器（.ths.md）")
    ap.add_argument("ticker", nargs="?", help="A 股代码（如 513180 / 512400.SS / 601899.SS）")
    ap.add_argument("date", nargs="?", help="基准日 YYYY-MM-DD（默认取北京时间当日）")
    ap.add_argument("--kind", choices=("auto", "etf", "stock"), default="auto", help="标的类别（默认按代码自动推断）")
    ap.add_argument("--with-options", action="store_true", help="强制附带 A 股宽基期权环境定量代理节")
    ap.add_argument("--no-options", action="store_true", help="跳过宽基期权环境代理节（节省调用额度）")
    ap.add_argument("--check-auth", action="store_true", help="仅验证 HITHINK_FINANCE_API_KEY 连通性")
    args = ap.parse_args(argv)

    if args.check_auth:
        return check_auth()
    if not args.ticker:
        ap.error("请提供标的代码（或使用 --check-auth 验证连接）")
    if not is_configured():
        print(f"✗ 未配置 {ENV_API_KEY}：请先在 https://fuyao.aicubes.cn/admin/ 获取 Key 并写入 .env")
        return 1

    as_of = _clock.as_of_date(args.date, _clock.CN_TZ)
    with_opt = False if args.no_options else (True if args.with_options else None)
    try:
        out = collect_supplement(args.ticker, as_of, kind=args.kind, with_options=with_opt)
    except (ValueError, HithinkError) as exc:
        print(f"✗ 采集失败：{exc}")
        return 1
    print(f"✓ 同花顺补充证据包已生成: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
