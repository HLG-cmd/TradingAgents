# lifecycle: reusable
# created: 2026-12-30
# usage: ./.venv/Scripts/python.exe quant/radar_backtest.py --market both
"""双市场价值雷达机构级 Point-in-Time (PIT) 历史回测引擎（CN 纯沪深300+暴雷池 ｜ US 纯标普500+暴雷池）。

核心纪律（严格满足 7 项机构级回测标准 + 零未来函数成交 + 零技能等权基准拆解）：
1. **严格时点财报（Zero Look-Ahead）**：
   - 美股：SEC EDGAR XBRL 仅正式财报（`10-K/10-Q/20-F/40-F`，剔除 `DEF 14A/8-K`）且 `filed < T`，
     拆股倍数严格锚定股本报告期 `shares_end`（修复 `MKC` 边界），双地上市取稀释股本防低估（`CCL`），
     并拉取时点 `OCF/CapEx/Dividends/OI` 高保真复现 Pro 排雷门控；
   - A 股：东财 44 季 `NOTICE_DATE <= T`，采用 4 季滚动 `np_ttm / avg_equity` 彻底废除 `Q1×4` 季节性扭曲，
     并采用拆股无关的 `PB_pit / (NI_TTM / EndEquity)` 计算真实 PIT PE（杜绝高送转前视打折）；
   - `2016–2018` 三年严格预热 `pb_history`，保证 `2019` 首期即具备有效 5Y PB 分位；
   - 信号在 `T` 日收盘生成，组合在 **`T+1` 收盘成交**，杜绝同收盘信号同收盘成交乐观偏差。
2. **无偏样本池与双基准对照**：
   - A 股仅取纯沪深 300 成分（严禁混入 2026 白马/高息事后预设池与微盘股）+ 12 只暴雷压力样本；
   - 美股仅取纯标普 500 成分（严禁从本地 2026 低 PE EDGAR 缓存反推样本池）+ 13 只标普剔除/腰斩压力样本；
   - 同步输出相对全收益 ETF 基准（`510300.SS` / `SPY`）的 Alpha 及相对 **「零技能样本池等权基准」** 的真实净选股 Alpha。
3. **样本内（IS: 2019–2022）vs 样本外（OOS: 2023–2026）锁参验证 + 右侧时机门控消融对照**。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pandas as pd
import yfinance as yf

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant.edgar_fundamentals import (  # noqa: E402
    _annual_growth as _edgar_annual_growth,
    _annual_growth_n as _edgar_annual_growth_n,
    _latest_annual as _edgar_latest_annual,
    _ttm as _edgar_ttm,
    fetch_facts as _edgar_fetch_facts,
    get_point_in_time,
)
from quant.radar_backtest_html import export_backtest_csvs, render_backtest_html  # noqa: E402
from quant.radar_backtest_metrics import simulate_portfolio  # noqa: E402
from quant.stock_pools import SP_500_CORE, get_latest_sp500  # noqa: E402
from quant.value_radar_core import (  # noqa: E402
    BANK_MAX_NPL_PCT,
    BANK_MIN_CAR_PCT,
    BANK_MIN_PROVISION_PCT,
    MAX_DEBT_ASSETS_PCT,
    MIN_OCF_NI_RATIO,
    NP_CUT_REJECT_RATIO,
    classify_sector_bucket,
)
from quant.value_radar_data import (  # noqa: E402
    _US_POOL_DROP_DUPS,
    CACHE_DIR,
    CN_CORE_FALLBACK,
    _compute_us_roe_med_5y,
    _em_ttm,
    _load_sp500_gics_map,
    _resolve_cn_pool,
    _sync_system_proxy_env,
    normalize_cn_code,
)
from quant.value_radar_models import (  # noqa: E402
    BANK_MAX_PB_TO_FAIR,
    classify_valuation_model,
    compute_bank_fair_pb,
    compute_timing_score,
    normalize_cn_sector_name,
)
from wb_analysis import _clock  # noqa: E402
from wb_analysis._bull_gate import evaluate_bull_gate  # noqa: E402
from wb_analysis._log import log_gap  # noqa: E402

PIT_PRICE_DIR = Path(os.path.expanduser("~")) / ".tradingagents" / "prices_pit"
PIT_CN_FIN_CACHE = CACHE_DIR / "pit_cn_fin_44q.json"
PIT_CN_FIN_VER = 1

US_STRESS_PACK: tuple[str, ...] = (
    "VFC", "WHR", "KHC", "M", "INTC", "DG", "DLTR", "LUMN", "XRX", "NWL", "AAP", "PVH", "AAL",
)
CN_STRESS_PACK: tuple[str, ...] = (
    "000002.SZ", "600340.SS", "601155.SS", "600196.SS", "002271.SZ", "601012.SS",
    "600703.SS", "600588.SS", "000661.SZ", "600048.SS", "002415.SZ", "002027.SZ",
)
_EM_PIT_COLS = (
    "SECUCODE,REPORT_DATE,NOTICE_DATE,EPSJB,BPS,ROEJQ,XSMLL,XSJLL,ZCFZL,"
    "TOTALOPERATEREVE,PARENTNETPROFIT,KCFJCXSYJLR,PARENTNETPROFITTZ,"
    "NETCASH_OPERATE_PK,TOTAL_EQUITY_PK,NONPERLOAN,BLDKBBL,NEWCAPITALADER"
)
SURVIVORSHIP_DISCLOSURE = (
    "本回测严格执行财报发布日时点过滤（美股 SEC EDGAR 仅正式财报且 filed<T、A 股东财 NOTICE_DATE<=T），"
    "全程禁用实时一致预期 PE 与当代新闻，信号收盘生成后按 T+1 收盘成交，采用含分红再投全收益 ETF（510300.SS / SPY）"
    "与「零技能样本池等权」双基准对照并显式扣除交易成本。样本池严格取自纯沪深 300 与纯标普 500（不混入事后选股预设或本地低PE缓存），"
    "并强制注入 13 只美股标普剔除/腰斩股与 12 只 A 股暴雷/退坡股，对期中连续停牌/停止报价标的施加严格因果 -30% 残值折损；"
    "但免费数据源仍无法覆盖历史上已彻底摘牌消失的公司，文献估计残余幸存者偏差约 +1.0%~+2.0%/年，请重点参考「净选股 Alpha（vs 样本池等权）」。"
)


def _sfloat(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        v = float(val)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                log_gap("radar_backtest.tmp_cleanup", exc)


# ── 1. 严格时点财报快照构造器（100% 纯函数，可离线单元测试零未来函数）──────
def _cn_notice_available(row: dict[str, Any], as_of: str) -> bool:
    """判定单条 A 股东财季报在 `as_of` 日是否已真实公开披露（严禁未来财报泄漏）。"""
    rd = str(row.get("REPORT_DATE") or "")[:10]
    if len(rd) != 10 or rd > as_of:
        return False
    nd = str(row.get("NOTICE_DATE") or "")[:10]
    if len(nd) == 10:
        return nd <= as_of
    try:
        lag = 120 if rd.endswith("-12-31") else 45
        eff = (dt.date.fromisoformat(rd) + dt.timedelta(days=lag)).isoformat()
        return eff <= as_of
    except ValueError:
        return False


def cn_pit_snapshot(
    rows: list[dict[str, Any]],
    as_of: str,
    close_split_adj: float,
    fut_split: float,
    pb_hist: list[float],
) -> dict[str, Any] | None:
    """纯函数：严格按 `NOTICE_DATE <= as_of` 重建 A 股时点快照（4季滚动TTM ROE 废除 Q1×4；拆股无关 PB/ROE_end 算真实 PE）。"""
    if close_split_adj <= 0 or fut_split <= 0:
        return None
    by_d: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        if _cn_notice_available(r, as_of):
            by_d[str(r["REPORT_DATE"])[:10]] = r
    if not by_d:
        return None
    d0 = max(by_d)
    r0 = by_d[d0]
    try:
        if (dt.date.fromisoformat(as_of) - dt.date.fromisoformat(d0)).days > 490:
            return None
    except ValueError:
        return None

    np_ttm = _em_ttm(by_d, d0, "PARENTNETPROFIT")
    cut_ttm = _em_ttm(by_d, d0, "KCFJCXSYJLR")
    ocf_ttm = _em_ttm(by_d, d0, "NETCASH_OPERATE_PK")
    eps_ttm = _em_ttm(by_d, d0, "EPSJB")

    np_cut = round(np_ttm / cut_ttm, 2) if (np_ttm is not None and cut_ttm and cut_ttm != 0) else None
    ocf_ni = round(ocf_ttm / np_ttm, 2) if (ocf_ttm is not None and np_ttm and np_ttm > 0) else None

    unadj_px = close_split_adj * fut_split
    bps = _sfloat(r0.get("BPS"))
    pb_pit = round(unadj_px / bps, 3) if (bps and bps > 0) else None

    # 4 季滚动真实 TTM ROE（彻底废除 Q1×4 季节性放大/误杀）
    eq_now = _sfloat(r0.get("TOTAL_EQUITY_PK"))
    prev_yr = str(int(d0[:4]) - 1)
    eq_prev = _sfloat((by_d.get(f"{prev_yr}{d0[4:]}") or by_d.get(f"{prev_yr}-12-31") or {}).get("TOTAL_EQUITY_PK"))
    eq_avg = ((eq_now + eq_prev) / 2.0) if (eq_now and eq_now > 0 and eq_prev and eq_prev > 0) else eq_now
    roe_ttm: float | None = None
    if np_ttm is not None and eq_avg and eq_avg > 0:
        roe_ttm = np_ttm / eq_avg * 100.0
    else:
        roe_ttm = _em_ttm(by_d, d0, "ROEJQ")
        if roe_ttm is None and d0.endswith("-12-31"):
            roe_ttm = _sfloat(r0.get("ROEJQ"))

    # 拆股无关 PE：PB_pit / (NI_TTM / EndEquity) 恒等于 市值 / NI_TTM，彻底免疫东财 EPSJB 跨期回溯送转错位
    roe_end = (np_ttm / eq_now * 100.0) if (np_ttm is not None and eq_now and eq_now > 0) else None
    pe_pit: float | None = None
    if pb_pit and roe_end and roe_end > 0:
        pe_pit = round(pb_pit / (roe_end / 100.0), 2)
    elif pb_pit and roe_ttm and roe_ttm > 0:
        pe_pit = round(pb_pit / (roe_ttm / 100.0), 2)
    elif eps_ttm and eps_ttm > 0:
        pe_pit = round(unadj_px / eps_ttm, 2)
    if pe_pit is not None and not (0.5 <= pe_pit <= 500.0):
        pe_pit = None
    pe_norm = round(pe_pit * np_cut, 2) if (pe_pit and np_cut and np_cut > 1.0) else pe_pit

    ann_dates = sorted((d for d in by_d if d.endswith("-12-31")), reverse=True)
    ann_roes = [v for d in ann_dates[:5] if (v := _sfloat(by_d[d].get("ROEJQ"))) is not None and -100 < v < 200]
    roe_med_5y = round(statistics.median(ann_roes), 1) if len(ann_roes) >= 3 else None

    def _cagr3(key: str) -> float | None:
        if not ann_dates:
            return None
        d_new = ann_dates[0]
        d_old = f"{int(d_new[:4]) - 3}-12-31"
        vn, vo = _sfloat((by_d.get(d_new) or {}).get(key)), _sfloat((by_d.get(d_old) or {}).get(key))
        if vn and vo and vn > 0 and vo > 0:
            return round(((vn / vo) ** (1.0 / 3.0) - 1.0) * 100.0, 2)
        return None

    recent_2 = sorted(by_d, reverse=True)[:2]

    def _recent_pos(col: str) -> float | None:
        for dk in recent_2:
            v = _sfloat(by_d[dk].get(col))
            if v is not None and v > 0:
                return v
        return None

    pb_pct_5y: float | None = None
    if pb_pit is not None and len(pb_hist) >= 6:
        win = pb_hist[-20:]
        pb_pct_5y = round(sum(1 for x in win if x <= pb_pit) / len(win) * 100.0, 1)

    return {
        "report_date": d0,
        "pe_pit": pe_pit, "pe_norm_pit": pe_norm, "pb_pit": pb_pit, "pb_pct_5y": pb_pct_5y,
        "roe_pct": round(roe_ttm, 2) if roe_ttm is not None else None, "roe_med_5y_pct": roe_med_5y,
        "roic_pct": None, "fcf_yield_pct": None, "div_yield_pct": None,
        "f_score_pit": None, "f_score_pit_max": None,
        "net_margin_pct": _sfloat(r0.get("XSJLL")), "gross_margin_pct": _sfloat(r0.get("XSMLL")),
        "debt_assets_pct": _sfloat(r0.get("ZCFZL")), "ocf_ni_ratio": ocf_ni, "np_to_cut_ratio": np_cut,
        "rev_cagr3_pct": _cagr3("TOTALOPERATEREVE"), "ni_cagr3_pct": _cagr3("PARENTNETPROFIT"),
        "ni_yoy_pct": _sfloat(r0.get("PARENTNETPROFITTZ")),
        "npl_ratio_pct": _recent_pos("NONPERLOAN"),
        "provision_coverage_pct": _recent_pos("BLDKBBL"),
        "capital_adequacy_pct": _recent_pos("NEWCAPITALADER"),
    }


def _edgar_flow_val(facts: dict[str, Any], concept: str, cutoff: str) -> float | None:
    """取 EDGAR 流量科目的 TTM 优先值（缺 4 季滚动时降级取最新年报，严禁跨期混用）。"""
    v_ttm, _ = _edgar_ttm(facts, concept, cutoff)
    if v_ttm is not None:
        return v_ttm
    rec, _ = _edgar_latest_annual(facts, concept, cutoff)
    return float(rec["val"]) if (rec and rec.get("val") is not None) else None


def _compute_us_pit_fscore(
    ni: float | None,
    ocf: float | None,
    assets: float | None,
    da_pct: float | None,
    ni_yoy_pct: float | None,
    rev_c3: float | None,
) -> tuple[int | None, int | None]:
    """用严格时点 EDGAR 指标计算 5 项简化 PIT 财务趋势分（盈利、正现金流、低应计、盈利不恶化、控杠杆）。"""
    pts = 0
    mx = 0
    if ni is not None:
        mx += 1
        pts += int(ni > 0)
    if ocf is not None:
        mx += 1
        pts += int(ocf > 0)
    if ocf is not None and ni is not None:
        mx += 1
        pts += int(ocf >= ni)
    if ni_yoy_pct is not None:
        mx += 1
        pts += int(ni_yoy_pct >= -5.0)
    if da_pct is not None:
        mx += 1
        pts += int(da_pct <= 60.0)
    if rev_c3 is not None and assets is not None and assets > 0:
        mx += 1
        pts += int(rev_c3 >= 0.0)
    return (pts, mx) if mx >= 4 else (None, None)


def us_pit_snapshot(
    ticker: str,
    facts: dict[str, Any],
    as_of: str,
    close_split_adj: float,
    fut_split: float,
    pb_hist: list[float],
    *,
    splits_series: pd.Series | None = None,
) -> dict[str, Any] | None:
    """纯函数：严格按 SEC EDGAR `filed < as_of` 重建高保真美股 PIT 快照（含股本锚定拆股、双地上市股本、OCF/FCF/股息/ROIC）。"""
    if close_split_adj <= 0 or fut_split <= 0 or not facts:
        return None
    # 严格 filed < as_of（取前一日截断），杜绝同日盘后申报前视偏差
    try:
        pit_cutoff = (dt.date.fromisoformat(as_of) - dt.timedelta(days=1)).isoformat()
    except ValueError:
        pit_cutoff = as_of

    ed = get_point_in_time(ticker, pit_cutoff, facts=facts)
    ni, sh, eq = ed.get("net_income"), ed.get("shares"), ed.get("equity")
    if not sh or sh <= 0:
        return None
    sh_end, ref_end = str(ed.get("shares_end") or ""), str(ed.get("equity_end") or ed.get("net_income_end") or "")
    if len(sh_end) >= 4 and len(ref_end) >= 4 and abs(int(sh_end[:4]) - int(ref_end[:4])) > 2:
        return None

    # 双重上市股本低估纠偏（如 CCL 的 EntityCommonStockSharesOutstanding 少计 26% 英股股本）
    sh_eff = float(sh)
    dil_rec, _ = _edgar_latest_annual(facts, "diluted_shares", pit_cutoff, unit="shares")
    if dil_rec and dil_rec.get("val") and float(dil_rec["val"]) > sh_eff * 1.15:
        d_end = str(dil_rec.get("end") or "")
        if len(d_end) >= 4 and len(sh_end) >= 4 and abs(int(d_end[:4]) - int(sh_end[:4])) <= 1:
            sh_eff = float(dil_rec["val"])
            sh_end = d_end

    # 拆股倍数锚定在股本报告期 `shares_end` 之后（修复如 MKC 2020-12-01 拆股但最新股本停在 2020-08-31 的漏乘 Bug）
    eff_split = float(fut_split)
    if splits_series is not None and len(sh_end) == 10:
        try:
            anchor_ts = pd.Timestamp(min(sh_end, as_of))
            sp_after = splits_series.loc[splits_series.index > anchor_ts]
            sp_after = sp_after[sp_after > 0]
            eff_split = float(sp_after.prod()) if not sp_after.empty else 1.0
        except (ValueError, TypeError):
            eff_split = float(fut_split)

    mc = close_split_adj * sh_eff * eff_split
    pe_pit = round(mc / float(ni), 2) if (ni and float(ni) > 0) else None
    pb_pit = round(mc / float(eq), 3) if (eq and float(eq) > 0) else None
    if pe_pit is not None and not (0.5 <= pe_pit <= 500.0):
        pe_pit = None
    if pb_pit is not None and not (0.05 <= pb_pit <= 150.0):
        pb_pit = None

    da_pct: float | None = None
    assets_v = _sfloat(ed.get("assets"))
    liab_v = _sfloat(ed.get("liabilities"))
    if assets_v and assets_v > 0 and liab_v is not None:
        if not ed.get("assets_end") or ed.get("liabilities_end") == ed.get("assets_end"):
            da_pct = round(liab_v / assets_v * 100.0, 1)

    ocf_v = _edgar_flow_val(facts, "ocf", pit_cutoff)
    capex_v = _edgar_flow_val(facts, "capex", pit_cutoff)
    div_v = _edgar_flow_val(facts, "dividends", pit_cutoff)
    oi_v = _edgar_flow_val(facts, "operating_income", pit_cutoff)

    ocf_ni = round(ocf_v / float(ni), 2) if (ocf_v is not None and ni and float(ni) > 0) else None
    fcf_v = (ocf_v - abs(capex_v)) if (ocf_v is not None and capex_v is not None) else None
    fcf_y = round(fcf_v / mc * 100.0, 2) if (fcf_v is not None and mc > 0) else None
    div_y = round(abs(div_v) / mc * 100.0, 2) if (div_v is not None and mc > 0) else None
    if div_y is not None and div_y > 20.0:
        div_y = None
    roic_pct: float | None = None
    if oi_v is not None and eq and float(eq) > 0:
        ic_est = max(float(eq), (assets_v * 0.55) if (assets_v and assets_v > 0) else float(eq))
        val_r = oi_v * 0.79 / ic_est * 100.0
        if -100.0 < val_r < 200.0:
            roic_pct = round(val_r, 2)

    rev_c3 = round(float(ed["revenue_cagr_3y"]) * 100.0, 2) if (
        ed.get("revenue_cagr_3y") is not None and not ed.get("revenue_tag_implausible")
    ) else None
    ni_c3_raw, _, _ = _edgar_annual_growth_n(facts, "net_income", pit_cutoff, 3)
    ni_c3 = round(float(ni_c3_raw) * 100.0, 2) if ni_c3_raw is not None else None
    ni_yoy_raw, _ = _edgar_annual_growth(facts, "net_income", pit_cutoff)
    ni_yoy = round(float(ni_yoy_raw) * 100.0, 2) if ni_yoy_raw is not None else None
    roe_pct = round(float(ed["roe"]) * 100.0, 2) if ed.get("roe") is not None else None
    margin_pct = round(float(ed["margin"]) * 100.0, 2) if ed.get("margin") is not None else None
    roe_med_5y = _compute_us_roe_med_5y(pit_cutoff, facts)
    pb_pct_5y = (
        round(sum(1 for x in pb_hist[-20:] if x <= pb_pit) / len(pb_hist[-20:]) * 100.0, 1)
        if (pb_pit is not None and len(pb_hist) >= 6) else None
    )
    f_pts, f_mx = _compute_us_pit_fscore(_sfloat(ni), ocf_v, assets_v, da_pct, ni_yoy, rev_c3)
    return {
        "report_date": ed.get("net_income_end") or ed.get("equity_end") or "",
        "pe_pit": pe_pit, "pe_norm_pit": pe_pit, "pb_pit": pb_pit, "pb_pct_5y": pb_pct_5y,
        "roe_pct": roe_pct, "roe_med_5y_pct": roe_med_5y, "roic_pct": roic_pct,
        "net_margin_pct": margin_pct, "gross_margin_pct": None,
        "debt_assets_pct": da_pct, "ocf_ni_ratio": ocf_ni, "fcf_yield_pct": fcf_y,
        "div_yield_pct": div_y, "f_score_pit": f_pts, "f_score_pit_max": f_mx,
        "np_to_cut_ratio": None, "rev_cagr3_pct": rev_c3, "ni_cagr3_pct": ni_c3,
        "ni_yoy_pct": ni_yoy, "npl_ratio_pct": None, "provision_coverage_pct": None, "capital_adequacy_pct": None,
    }


# ── 2. 高保真锁参 PIT 四层排雷筛选器（纯函数，全样本内外零调参）──────────────
def _pit_sector_medians(snaps: dict[str, dict[str, Any]], meta_map: dict[str, tuple[str, str, str]]) -> dict[str, tuple[float, bool]]:
    by_sec: dict[str, list[float]] = {}
    all_pes: list[float] = []
    for tk, s in snaps.items():
        pe = s.get("pe_norm_pit") or s.get("pe_pit")
        if pe and 0 < pe < 300:
            all_pes.append(pe)
            sec = normalize_cn_sector_name(meta_map.get(tk, ("", "", ""))[0] or "未分类") or "未分类"
            by_sec.setdefault(sec, []).append(pe)
    mkt_med = float(statistics.median(all_pes)) if all_pes else 15.0
    out: dict[str, tuple[float, bool]] = {"__MKT__": (mkt_med, False)}
    for sec, vals in by_sec.items():
        if sec != "未分类" and len(vals) >= 3:
            out[sec] = (float(statistics.median(vals)), True)
        else:
            out[sec] = (mkt_med, False)
    return out


def _score_pit_candidate(
    tk: str,
    s: dict[str, Any],
    sec_med: tuple[float, bool],
    meta: tuple[str, str, str],
    market: str,
    eff_rf: float,
) -> tuple[bool, float, str]:
    """按锁定参数评估单只标的在 T 日是否通过高保真 PIT 价值雷达排雷，返回 `(passed, fund_score, bucket)`。"""
    sec, ind, name = meta
    sec = normalize_cn_sector_name(sec) if market == "CN" else sec
    bucket = classify_sector_bucket(sec, ind, name, tk)
    vmodel = classify_valuation_model(sec, ind, name, bucket, tk)
    if bucket == "reit":
        return False, 0.0, bucket

    pe = max((v for v in (s.get("pe_pit"), s.get("pe_norm_pit")) if v and v > 0), default=None)
    pb = s.get("pb_pit")
    roe = s.get("roe_pct")
    if pe is None or pb is None or pb <= 0 or roe is None:
        return False, 0.0, bucket

    # Layer-2 通用红线（中美同步执行 OCF/净利、FCF>0、负债率、F-Score 与银行资产质量硬门控）
    np_cut = s.get("np_to_cut_ratio")
    if np_cut is not None and (np_cut >= NP_CUT_REJECT_RATIO or np_cut < 0):
        return False, 0.0, bucket
    fcf_y = s.get("fcf_yield_pct")
    div_y = s.get("div_yield_pct")
    roic = s.get("roic_pct")
    if bucket != "financial":
        if s.get("ocf_ni_ratio") is not None and s["ocf_ni_ratio"] < MIN_OCF_NI_RATIO:
            return False, 0.0, bucket
        if fcf_y is not None and fcf_y <= 0.0:
            return False, 0.0, bucket
        if s.get("debt_assets_pct") is not None and s["debt_assets_pct"] > MAX_DEBT_ASSETS_PCT:
            return False, 0.0, bucket
        if s.get("f_score_pit") is not None and s.get("f_score_pit_max"):
            if s["f_score_pit"] / s["f_score_pit_max"] < 0.60:
                return False, 0.0, bucket
    else:
        if s.get("npl_ratio_pct") is not None and s["npl_ratio_pct"] > BANK_MAX_NPL_PCT:
            return False, 0.0, bucket
        if s.get("provision_coverage_pct") is not None and s["provision_coverage_pct"] < BANK_MIN_PROVISION_PCT:
            return False, 0.0, bucket
        if s.get("capital_adequacy_pct") is not None and s["capital_adequacy_pct"] < BANK_MIN_CAR_PCT:
            return False, 0.0, bucket

    # 防萎缩与周期/景气顶点陷阱
    ni_yoy, rev3, ni3 = s.get("ni_yoy_pct"), s.get("rev_cagr3_pct"), s.get("ni_cagr3_pct")
    if ni_yoy is not None and ni_yoy < -15.0:
        return False, 0.0, bucket
    if rev3 is not None and rev3 < -5.0:
        return False, 0.0, bucket
    if ni3 is not None and ni3 < -3.0:
        return False, 0.0, bucket
    pb_pct, roe_med = s.get("pb_pct_5y"), s.get("roe_med_5y_pct")
    pb_peak_pe = 18.0 if bucket == "cyclical" else 12.0
    if pe < pb_peak_pe and pb_pct is not None and pb_pct >= 70.0 and not (bucket == "financial" and pb <= 1.0):
        return False, 0.0, bucket
    if roe_med is not None and roe_med > 0 and roe >= roe_med * 1.50:
        if (bucket == "financial" and pe < 12.0) or (bucket != "financial" and pe < 12.0 and roe >= 20.0):
            return False, 0.0, bucket

    # Layer-3 双轨准入与「质量优先 + 估值安全垫」综合基本面打分（杜绝纯低 PE 线性排名塞满价值陷阱）
    med_pe, is_peer = sec_med
    margin = s.get("net_margin_pct")
    cap_ret = roic if roic is not None else roe
    best_score = 0.0

    # 轨道一：GARP（非金融、非周期）
    if bucket == "core" and pe <= 28.0 and roe >= 14.0 and (roic is None or roic >= 12.0) and (margin is None or margin >= 8.0):
        if (fcf_y is None or fcf_y >= 2.0) and rev3 is not None and rev3 >= 6.0 and (ni3 is None or ni3 >= 0.0):
            g_ref = min(rev3, ni3 if (ni3 and ni3 > 0) else rev3, 30.0)
            peg = pe / g_ref if g_ref > 0 else 9.9
            if peg <= 2.2:
                anchors = (
                    int(is_peer and pe <= med_pe * 0.95)
                    + int(peg <= 1.6)
                    + int(pb_pct is not None and pb_pct <= 45.0)
                    + int(fcf_y is not None and fcf_y >= max(3.5, eff_rf + 0.5))
                )
                if anchors >= 1:
                    q_s = min(40.0, max(0.0, cap_ret * 1.4))
                    g_s = min(35.0, max(0.0, g_ref * 1.3))
                    v_s = min(25.0, max(0.0, (28.0 - pe) * 1.1))
                    best_score = max(best_score, min(100.0, q_s + g_s + v_s))

    # 轨道二：深价值（银行/保险走可持续 PB-ROE，非金融要求 ROIC/现金回报 + 质量权重优先）
    if bucket == "financial":
        fin_pe_cap = 13.0 if market == "US" else 10.5
        if pe <= fin_pe_cap and roe >= 10.5:
            fair_pb = compute_bank_fair_pb(roe, eff_rf, market, roe_med) if vmodel in ("bank", "insurance") else None
            if fair_pb is None or pb <= fair_pb * BANK_MAX_PB_TO_FAIR:
                disc_b = max(0.0, (1.0 - pb / fair_pb) * 35.0) if (fair_pb and fair_pb > 0) else 12.0
                best_score = max(best_score, min(100.0, min(25.0, disc_b) + min(45.0, roe * 2.4) + min(30.0, (fin_pe_cap - pe) * 2.8)))
    elif pe <= 18.0 and roe >= 10.0 and (roic is None or roic >= 8.0) and (margin is None or margin >= 6.0):
        cash_ok = (fcf_y is None and div_y is None) or (
            (fcf_y is not None and fcf_y >= max(4.0, eff_rf + 1.0))
            or (div_y is not None and div_y >= max(2.5, eff_rf - 0.5))
        )
        disc_ok = (pe <= med_pe * 0.90) or (pb_pct is not None and pb_pct <= 40.0) or (pb <= 1.3)
        if cash_ok and disc_ok:
            q_s = min(42.0, max(0.0, cap_ret * 1.7))
            c_s = min(28.0, max(0.0, (fcf_y or 4.5) * 2.5 + (div_y or 0.0) * 1.8))
            v_s = min(30.0, max(0.0, (18.0 - pe) * 1.8 + max(0.0, (55.0 - (pb_pct if pb_pct is not None else 40.0)) * 0.25)))
            best_score = max(best_score, min(100.0, q_s + c_s + v_s))

    return best_score > 0.0, round(best_score, 1), bucket


def select_pit_holdings(
    snaps: dict[str, dict[str, Any]],
    as_of_ts: pd.Timestamp,
    *,
    adj_prices: pd.DataFrame,
    bench_prices: pd.Series,
    meta_map: dict[str, tuple[str, str, str]],
    market: str,
    eff_rf: float,
    apply_timing_gate: bool = False,
    max_holdings: int = 15,
    max_fin: int = 4,
) -> list[str]:
    """纯函数：在信号日 `as_of_ts` 按 PIT 基本面（与可选铁律 62 时机门控）选出持仓列表。"""
    sec_meds = _pit_sector_medians(snaps, meta_map)
    b_hist = bench_prices.loc[:as_of_ts].dropna()
    bench_20d = (
        round((float(b_hist.iloc[-1]) / float(b_hist.iloc[-21]) - 1.0) * 100.0, 2)
        if len(b_hist) >= 21 else None
    )

    cands: list[tuple[str, float, float, str]] = []
    for tk, s in snaps.items():
        meta = meta_map.get(tk, ("未分类", "未分类", tk))
        sec_k = normalize_cn_sector_name(meta[0] or "未分类") if market == "CN" else ((meta[0] or "未分类").strip() or "未分类")
        smed = sec_meds.get(sec_k, sec_meds["__MKT__"])
        ok, f_score, bucket = _score_pit_candidate(tk, s, smed, meta, market, eff_rf)
        if not ok:
            continue
        t_score = 50.0
        if tk in adj_prices.columns:
            p_hist = adj_prices[tk].loc[:as_of_ts].dropna()
            if len(p_hist) >= 21:
                closes = [float(x) for x in p_hist.iloc[-65:].tolist()]
                r20 = round((closes[-1] / closes[-21] - 1.0) * 100.0, 2)
                bg = evaluate_bull_gate(closes, ret_20d_pct=r20, bench_ret_20d_pct=bench_20d)
                t_score = compute_timing_score(closes, bg, ret_20d_pct=r20)
                if apply_timing_gate and (bg.status != "ALLOW_BULL" or t_score < 55.0):
                    continue
            elif apply_timing_gate:
                continue
        cands.append((tk, f_score, t_score, bucket))

    cands.sort(key=lambda x: (-x[1], -x[2], x[0]))
    picked: list[str] = []
    fin_cnt = 0
    for tk, _fs, _ts, bkt in cands:
        if len(picked) >= max_holdings:
            break
        if bkt == "financial":
            if fin_cnt >= max_fin:
                continue
            fin_cnt += 1
        picked.append(tk)
    return picked


# ── 3. 双市场历史数据加载与无偏样本池构造 ────────────────────────────────────
def _normalize_yf_symbol(ticker: str) -> str:
    up = ticker.strip().upper()
    if up.endswith((".SS", ".SZ", ".BJ", ".HK")):
        return up
    return up.replace(".", "-")


def _load_pit_price_one(ticker: str, start: str = "2016-01-01") -> pd.DataFrame:
    """加载单只 CN/US 标的 10 年日线（同存未除息 `Close`、全收益 `Adj Close` 与 `Stock Splits`）。"""
    PIT_PRICE_DIR.mkdir(parents=True, exist_ok=True)
    yf_sym = _normalize_yf_symbol(ticker)
    safe = re.sub(r"[^A-Z0-9._-]", "", yf_sym)
    cpath = PIT_PRICE_DIR / f"{safe}.csv"
    if cpath.is_file() and (time.time() - cpath.stat().st_mtime) < 7 * 86400:
        try:
            df = pd.read_csv(cpath, parse_dates=["Date"]).set_index("Date").sort_index()
            if not df.empty and "Adj Close" in df.columns and "Close" in df.columns:
                return df
        except (OSError, ValueError, KeyError) as exc:
            log_gap(f"radar_backtest.px_read.{ticker}", exc)
    try:
        raw = yf.Ticker(yf_sym).history(start=start, auto_adjust=False, actions=True)
        if raw is None or raw.empty:
            return pd.DataFrame()
        raw = raw.reset_index()
        raw["Date"] = pd.to_datetime(raw["Date"]).dt.tz_localize(None)
        if "Adj Close" not in raw.columns:
            raw["Adj Close"] = raw["Close"]
        if "Stock Splits" not in raw.columns:
            raw["Stock Splits"] = 0.0
        out = raw[["Date", "Close", "Adj Close", "Stock Splits"]].dropna(subset=["Close", "Adj Close"]).sort_values("Date")
        if out.empty:
            return pd.DataFrame()
        out.to_csv(cpath, index=False)
        return out.set_index("Date")
    except Exception as exc:  # noqa: BLE001
        log_gap(f"radar_backtest.px_fetch.{ticker}", exc)
        return pd.DataFrame()


def _fetch_cn_pit_fin_batch(tickers: list[str]) -> dict[str, list[dict[str, Any]]]:
    """批量拉取并永久缓存 A 股 44 季东财全历史财报（含 `NOTICE_DATE`）。"""
    cache: dict[str, list[dict[str, Any]]] = {}
    if PIT_CN_FIN_CACHE.is_file():
        try:
            raw = json.loads(PIT_CN_FIN_CACHE.read_text(encoding="utf-8"))
            if raw.get("ver") == PIT_CN_FIN_VER:
                cache = dict(raw.get("items") or {})
        except (OSError, ValueError, TypeError) as exc:
            log_gap("radar_backtest.cn_fin_read", exc)

    missing = [tk for tk in tickers if tk not in cache]
    if missing:
        print(f"  [CN PIT财报] 拉取 {len(missing)} 只 A 股 44 季历史（含 NOTICE_DATE）...", flush=True)

        def _one(tk: str) -> tuple[str, list[dict[str, Any]]]:
            m = re.fullmatch(r"(\d{6})\.(SS|SH|SZ|BJ)", tk.upper())
            if not m:
                return tk, []
            sc = f"{m.group(1)}.{'SH' if m.group(2) == 'SS' else m.group(2)}"
            url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
                "reportName": "RPT_F10_FINANCE_MAINFINADATA", "columns": _EM_PIT_COLS,
                "filter": f'(SECUCODE="{sc}")', "pageSize": "44",
                "sortColumns": "REPORT_DATE", "sortTypes": "-1",
            })
            for att in range(2):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=14) as resp:
                        rows = ((json.loads(resp.read().decode("utf-8"))).get("result") or {}).get("data") or []
                    return tk, rows
                except (OSError, ValueError, TypeError) as exc:
                    if att == 1:
                        log_gap(f"radar_backtest.cn_pit_fin.{tk}", exc)
                    else:
                        time.sleep(0.4)
            return tk, []

        with ThreadPoolExecutor(max_workers=8) as ex:
            for done_n, fut in enumerate(as_completed({ex.submit(_one, tk): tk for tk in missing}), start=1):
                tk, rows = fut.result()
                if rows:
                    cache[tk] = rows
                if done_n % 40 == 0 or done_n == len(missing):
                    print(f"  [CN PIT财报] {done_n}/{len(missing)}", flush=True)
        try:
            _atomic_write_json(PIT_CN_FIN_CACHE, {"ver": PIT_CN_FIN_VER, "items": cache})
        except OSError as exc:
            log_gap("radar_backtest.cn_fin_save", exc)
    return {tk: cache[tk] for tk in tickers if tk in cache}


def _resolve_cn_bt_universe(limit: int, include_stress: bool) -> tuple[list[str], dict[str, tuple[str, str, str]], int]:
    """严格从纯沪深 300 成分股按行业均衡抽取回测池（绝不读含 2026 白马预设与微盘股的 `hs300_plus`）+ 12 只暴雷压力样本。"""
    prof_map: dict[str, tuple[str, str, str]] = {}
    prof_p = CACHE_DIR / "cn_profiles.json"
    if prof_p.is_file():
        try:
            raw_p = json.loads(prof_p.read_text(encoding="utf-8"))
            for wc, rec in (raw_p.get("map") or raw_p or {}).items():
                if isinstance(rec, dict):
                    try:
                        disp, _ = normalize_cn_code(wc)
                        sec_n = normalize_cn_sector_name(str(rec.get("sector") or "未分类"))
                        ind_n = normalize_cn_sector_name(str(rec.get("industry") or ""))
                        prof_map[disp] = (sec_n, ind_n, str(rec.get("name") or disp))
                    except ValueError:
                        continue
        except (OSError, ValueError, TypeError):
            pass

    pool: list[str] = []
    hs_p = CACHE_DIR / "cn_pool_hs300.json"
    if hs_p.is_file():
        try:
            pairs = json.loads(hs_p.read_text(encoding="utf-8")).get("pairs") or []
            pool = [str(p[0]) for p in pairs if isinstance(p, list) and p]
        except (OSError, ValueError, TypeError):
            pool = []
    if len(pool) < 80:
        live_pairs, _ = _resolve_cn_pool("hs300", None)
        pool = [p[0] for p in live_pairs]
    if not pool:
        pool = [normalize_cn_code(c)[0] for c in CN_CORE_FALLBACK]

    core_set = {normalize_cn_code(c)[0] for c in CN_CORE_FALLBACK}
    by_sec: dict[str, list[str]] = {}
    for tk in pool:
        sec = prof_map.get(tk, ("未分类", "", tk))[0]
        by_sec.setdefault(sec, []).append(tk)
    for sec in by_sec:
        by_sec[sec].sort(key=lambda x: (0 if x in core_set else 1, hashlib.md5(x.encode("utf-8")).hexdigest()[:10]))
    picked: list[str] = []
    while len(picked) < limit and any(by_sec.values()):
        for sec in sorted(by_sec):
            if by_sec[sec] and len(picked) < limit:
                picked.append(by_sec[sec].pop(0))

    stress_added = 0
    if include_stress:
        for stk in CN_STRESS_PACK:
            if stk not in picked:
                picked.append(stk)
                stress_added += 1
    return picked, prof_map, stress_added


def _resolve_us_bt_universe(limit: int, include_stress: bool) -> tuple[list[str], dict[str, tuple[str, str, str]], int]:
    """严格从完整标普 500 成分股按 GICS 11 行业确定性抽样（彻底切断对本地 2026 低 PE EDGAR 缓存的反向前视依赖）。"""
    gics = _load_sp500_gics_map()
    sp500_p = CACHE_DIR / "sp500_gics.json"
    sp500_set: set[str] = set()
    if sp500_p.is_file():
        try:
            sp500_set = {str(k).upper() for k in (json.loads(sp500_p.read_text(encoding="utf-8")) or {})}
        except (OSError, ValueError, TypeError):
            sp500_set = set()
    if len(sp500_set) < 200:
        try:
            sp500_set = {str(t).strip().upper().replace(".", "-") for t in get_latest_sp500()}
        except Exception as exc:  # noqa: BLE001
            log_gap("radar_backtest.us_sp500_pool", exc)
            sp500_set = set(gics)

    meta_map = {tk: (v[0], v[1], tk) for tk, v in gics.items()}
    cand_pool = [
        tk for tk in sp500_set
        if tk in gics and tk not in _US_POOL_DROP_DUPS and tk not in US_STRESS_PACK
    ]
    core_us = [tk.upper() for tk in SP_500_CORE if tk.upper() not in _US_POOL_DROP_DUPS]
    core_rank = {tk: i for i, tk in enumerate(core_us)}

    def _det_order(tk: str) -> tuple[int, str]:
        if tk in core_rank:
            return (0, f"{core_rank[tk]:04d}")
        return (1, hashlib.md5(tk.encode("utf-8")).hexdigest()[:12])

    by_sec: dict[str, list[str]] = {}
    for tk in sorted(cand_pool, key=_det_order):
        by_sec.setdefault(gics[tk][0], []).append(tk)

    picked: list[str] = []
    while len(picked) < limit and any(by_sec.values()):
        for sec in sorted(by_sec):
            if by_sec[sec] and len(picked) < limit:
                picked.append(by_sec[sec].pop(0))
    stress_added = 0
    if include_stress:
        for stk in US_STRESS_PACK:
            if stk not in picked:
                picked.append(stk)
                stress_added += 1
    return picked, meta_map, stress_added


# ── 4. 双市场回测主流程（含 2016–2018 PB 预热、T+1 成交与零技能等权基准）────
def _build_cn_snaps_with_warmup(
    start_year: int,
    end_date: str,
    all_days: pd.Index,
    px_frames: dict[str, pd.DataFrame],
    fin_map: dict[str, list[dict[str, Any]]],
) -> tuple[list[pd.Timestamp], dict[pd.Timestamp, dict[str, dict[str, Any]]]]:
    """先用 `start_year-3 ~ start_year-1` 预热 3 年 PB 历史，再正向推进生成每期 PIT 快照（零冷启动、零未来泄漏）。"""
    all_rebs = [
        pd.Timestamp(f"{yr}-{mo:02d}-01")
        for yr in range(start_year - 3, int(end_date[:4]) + 1)
        for mo in (2, 5, 9, 11)
        if f"{yr}-{mo:02d}-01" <= end_date
    ]
    pb_history: dict[str, list[float]] = {tk: [] for tk in px_frames}
    snaps_by_day: dict[pd.Timestamp, dict[str, dict[str, Any]]] = {}
    trade_rebs: list[pd.Timestamp] = []
    for rd in all_rebs:
        pos = int(all_days.searchsorted(rd))
        if pos >= len(all_days):
            continue
        td = pd.Timestamp(all_days[pos])
        as_of = td.strftime("%Y-%m-%d")
        day_snaps: dict[str, dict[str, Any]] = {}
        for tk, df in px_frames.items():
            sub = df.loc[:td]
            if sub.empty:
                continue
            close_sa = float(sub["Close"].iloc[-1])
            fut_sp = df["Stock Splits"].loc[df.index > sub.index[-1]]
            fut_sp = fut_sp[fut_sp > 0]
            sf = float(fut_sp.prod()) if not fut_sp.empty else 1.0
            snap = cn_pit_snapshot(fin_map[tk], as_of, close_sa, sf, pb_history[tk])
            if snap:
                if snap["pb_pit"] is not None:
                    pb_history[tk].append(snap["pb_pit"])
                if rd.year >= start_year:
                    day_snaps[tk] = snap
        if rd.year >= start_year:
            trade_rebs.append(rd)
            snaps_by_day[td] = day_snaps
    return trade_rebs, snaps_by_day


def _build_us_snaps_with_warmup(
    start_year: int,
    end_date: str,
    all_days: pd.Index,
    px_frames: dict[str, pd.DataFrame],
    facts_map: dict[str, dict[str, Any]],
) -> tuple[list[pd.Timestamp], dict[pd.Timestamp, dict[str, dict[str, Any]]]]:
    """先用 `start_year-3 ~ start_year-1` 预热美股 3 年 PB 历史，再正向推进生成高保真每期 PIT 快照。"""
    all_rebs = [
        pd.Timestamp(f"{yr}-{mo:02d}-{day:02d}")
        for yr in range(start_year - 3, int(end_date[:4]) + 1)
        for mo, day in ((3, 15), (6, 1), (9, 1), (12, 1))
        if f"{yr}-{mo:02d}-{day:02d}" <= end_date
    ]
    pb_history: dict[str, list[float]] = {tk: [] for tk in px_frames}
    snaps_by_day: dict[pd.Timestamp, dict[str, dict[str, Any]]] = {}
    trade_rebs: list[pd.Timestamp] = []
    for rd in all_rebs:
        pos = int(all_days.searchsorted(rd))
        if pos >= len(all_days):
            continue
        td = pd.Timestamp(all_days[pos])
        as_of = td.strftime("%Y-%m-%d")
        day_snaps: dict[str, dict[str, Any]] = {}
        for tk, df in px_frames.items():
            sub = df.loc[:td]
            if sub.empty:
                continue
            close_sa = float(sub["Close"].iloc[-1])
            splits_ser = df["Stock Splits"]
            fut_sp = splits_ser.loc[df.index > sub.index[-1]]
            fut_sp = fut_sp[fut_sp > 0]
            sf = float(fut_sp.prod()) if not fut_sp.empty else 1.0
            snap = us_pit_snapshot(tk, facts_map[tk], as_of, close_sa, sf, pb_history[tk], splits_series=splits_ser)
            if snap:
                if snap["pb_pit"] is not None:
                    pb_history[tk].append(snap["pb_pit"])
                if rd.year >= start_year:
                    day_snaps[tk] = snap
        if rd.year >= start_year:
            trade_rebs.append(rd)
            snaps_by_day[td] = day_snaps
    return trade_rebs, snaps_by_day


def run_cn_backtest(
    *,
    start_year: int = 2019,
    end_date: str = "2026-12-29",
    split_date: str = "2023-01-01",
    limit: int = 120,
    cost_bps: float = 15.0,
    include_stress: bool = True,
) -> dict[str, Any]:
    """运行 A 股严格 PIT 机构回测（纯沪深300+压力样本，2016–2018 预热，T+1 收盘成交）。"""
    _sync_system_proxy_env()
    tks, meta_map, stress_cnt = _resolve_cn_bt_universe(limit, include_stress)
    print(f"[CN回测] 纯沪深300样本池 {len(tks)} 只（含 {stress_cnt} 只暴雷/退坡压力样本），加载 10 年日线与 44 季财报...", flush=True)
    fin_map = _fetch_cn_pit_fin_batch(tks)
    valid_tks = [tk for tk in tks if tk in fin_map]

    bench_df = _load_pit_price_one("510300.SS", start="2016-01-01")
    if bench_df.empty:
        raise RuntimeError("A 股全收益基准 510300.SS 日线拉取失败")
    bench_ser = bench_df["Adj Close"].loc[:end_date].dropna()

    px_frames: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(_load_pit_price_one, tk, "2016-01-01"): tk for tk in valid_tks}
        for done_n, fut in enumerate(as_completed(futs), start=1):
            tk = futs[fut]
            df = fut.result()
            if not df.empty:
                px_frames[tk] = df.loc[:end_date]
            if done_n % 40 == 0 or done_n == len(valid_tks):
                print(f"  [CN 10年日线] {done_n}/{len(valid_tks)} (成功 {len(px_frames)})", flush=True)

    adj_df = pd.DataFrame({tk: df["Adj Close"] for tk, df in px_frames.items()}).sort_index()
    rebs, snaps_by_day = _build_cn_snaps_with_warmup(start_year, end_date, bench_ser.index, px_frames, fin_map)

    sim_kw = {
        "cost_bps_one_way": cost_bps, "rf_annual_pct": 2.0, "cash_annual_yield_pct": 1.5,
        "trading_days_per_year": 242.0, "exec_delay_days": 1, "split_date": split_date,
    }
    fund_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="CN", eff_rf=2.5, apply_timing_gate=False),
        adj_df, bench_ser, **sim_kw,
    )
    time_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="CN", eff_rf=2.5, apply_timing_gate=True),
        adj_df, bench_ser, **sim_kw,
    )
    ew_res = simulate_portfolio(
        rebs,
        lambda t0: sorted(snaps_by_day.get(t0, {})),
        adj_df, bench_ser,
        cost_bps_one_way=0.0, min_slots=1, max_holdings=9999,
        rf_annual_pct=2.0, cash_annual_yield_pct=1.5, trading_days_per_year=242.0,
        exec_delay_days=1, split_date=split_date,
    )
    return {
        "market": "CN", "benchmark_label": "沪深300ETF全收益(510300)",
        "universe_count": len(px_frames), "stress_count": sum(1 for s in CN_STRESS_PACK if s in px_frames),
        "cost_bps_one_way": cost_bps, "split_date": split_date,
        "pit_rule": "纯沪深300 + 东财44季 NOTICE_DATE<=T + 4季滚动TTM ROE + 拆股无关PB/ROE_end PE + 2016–2018预热PB分位 + T+1收盘成交",
        "rebalance_rule": "每年 2/5/9/11 月初信号、T+1 收盘成交（现金按 1.5% 货基计息，242 交易日年化）",
        "fundamental_only": fund_res, "with_timing": time_res, "universe_ew": ew_res,
    }


def run_us_backtest(
    *,
    start_year: int = 2019,
    end_date: str = "2026-12-29",
    split_date: str = "2023-01-01",
    limit: int = 160,
    cost_bps: float = 10.0,
    include_stress: bool = True,
) -> dict[str, Any]:
    """运行美股严格 PIT 机构回测（纯标普500+压力样本，高保真 OCF/FCF/股息/F-Score，2016–2018 预热，T+1 收盘成交）。"""
    _sync_system_proxy_env()
    tks, meta_map, stress_cnt = _resolve_us_bt_universe(limit, include_stress)
    print(f"[US回测] 纯标普500样本池 {len(tks)} 只（含 {stress_cnt} 只标普剔除/腰斩压力样本），加载 SEC EDGAR(含现金流) 与 10 年日线...", flush=True)

    facts_map: dict[str, dict[str, Any]] = {}
    for idx, tk in enumerate(tks, start=1):
        try:
            f = _edgar_fetch_facts(tk, require_cashflow=True)
            if f:
                facts_map[tk] = f
        except Exception as exc:  # noqa: BLE001
            log_gap(f"radar_backtest.us_edgar.{tk}", exc)
        if idx % 40 == 0 or idx == len(tks):
            print(f"  [US EDGAR现金流] {idx}/{len(tks)} (成功 {len(facts_map)})", flush=True)
    valid_tks = list(facts_map)

    spy_df = _load_pit_price_one("SPY", start="2016-01-01")
    if spy_df.empty:
        raise RuntimeError("美股全收益基准 SPY 日线拉取失败")
    bench_ser = spy_df["Adj Close"].loc[:end_date].dropna()

    px_frames: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(_load_pit_price_one, tk, "2016-01-01"): tk for tk in valid_tks}
        for done_n, fut in enumerate(as_completed(futs), start=1):
            tk = futs[fut]
            df = fut.result()
            if not df.empty and len(df) >= 200:
                px_frames[tk] = df.loc[:end_date]
            if done_n % 50 == 0 or done_n == len(valid_tks):
                print(f"  [US 10年日线] {done_n}/{len(valid_tks)} (成功 {len(px_frames)})", flush=True)

    adj_df = pd.DataFrame({tk: df["Adj Close"] for tk, df in px_frames.items()}).sort_index()
    rebs, snaps_by_day = _build_us_snaps_with_warmup(start_year, end_date, bench_ser.index, px_frames, facts_map)

    sim_kw = {
        "cost_bps_one_way": cost_bps, "rf_annual_pct": 3.5, "cash_annual_yield_pct": 3.0,
        "trading_days_per_year": 252.0, "exec_delay_days": 1, "split_date": split_date,
    }
    fund_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="US", eff_rf=3.5, apply_timing_gate=False),
        adj_df, bench_ser, **sim_kw,
    )
    time_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="US", eff_rf=3.5, apply_timing_gate=True),
        adj_df, bench_ser, **sim_kw,
    )
    ew_res = simulate_portfolio(
        rebs,
        lambda t0: sorted(snaps_by_day.get(t0, {})),
        adj_df, bench_ser,
        cost_bps_one_way=0.0, min_slots=1, max_holdings=9999,
        rf_annual_pct=3.5, cash_annual_yield_pct=3.0, trading_days_per_year=252.0,
        exec_delay_days=1, split_date=split_date,
    )
    return {
        "market": "US", "benchmark_label": "标普500ETF全收益(SPY)",
        "universe_count": len(px_frames), "stress_count": sum(1 for s in US_STRESS_PACK if s in px_frames),
        "cost_bps_one_way": cost_bps, "split_date": split_date,
        "pit_rule": "纯标普500 + SEC正式财报 filed<T + 股本锚定拆股 + 时点OCF/FCF/股息/ROIC/F-Score + 2016–2018预热PB分位 + T+1收盘成交",
        "rebalance_rule": "每年 3/6/9/12 月信号、T+1 收盘成交（现金按 3.0% 货基计息，252 交易日年化）",
        "fundamental_only": fund_res, "with_timing": time_res, "universe_ew": ew_res,
    }


def _print_summary(mkt_res: dict[str, Any]) -> None:
    fs = mkt_res["fundamental_only"]["summary"]
    ts = mkt_res["with_timing"]["summary"]
    ew = (mkt_res.get("universe_ew") or {}).get("summary") or {}
    io = mkt_res["fundamental_only"]["is_oos"]
    sel_a = f"{fs['cagr_net_pct'] - ew['cagr_net_pct']:+.2f}%" if ew else "—"
    print(f"\n{'=' * 96}")
    print(f"📊 {mkt_res['market']} 市场 PIT 回测结论（{fs['start_date']} ~ {fs['end_date']} ｜ 基准：{mkt_res['benchmark_label']}）")
    print("=" * 96)
    print(
        f"  纯基本面（费后）: CAGR {fs['cagr_net_pct']:+.2f}% (费前 {fs['cagr_gross_pct']:+.2f}%) | 基准 {fs['bench_cagr_pct']:+.2f}% | "
        f"指数Alpha {fs['annual_alpha_pct']:+.2f}% | 样本池等权 {ew.get('cagr_net_pct', 0.0):+.2f}% (净选股Alpha {sel_a})"
    )
    print(
        f"  风险与交易统计  : Sharpe {fs['sharpe']:.2f} | Sortino {fs['sortino']:.2f} | MDD {fs['mdd']['max_drawdown_pct']:.2f}% "
        f"(恢复 {fs['mdd']['recovery_trading_days'] or '未恢复'}交易日) | 胜率 {fs['period_win_rate_pct']:.1f}% / 盈亏比 {fs['profit_loss_ratio']:.2f} | 换手 {fs['annual_turnover_pct']:.1f}%"
    )
    print(
        f"  +右侧时机门控   : CAGR {ts['cagr_net_pct']:+.2f}% | Alpha {ts['annual_alpha_pct']:+.2f}% | "
        f"Sharpe {ts['sharpe']:.2f} | MDD {ts['mdd']['max_drawdown_pct']:.2f}% | 均现金 {ts['avg_cash_pct']:.1f}%"
    )
    print(
        f"  IS vs OOS 锁参  : IS CAGR {io['in_sample']['cagr_net_pct']:+.2f}% (Alpha {io['in_sample']['annual_alpha_pct']:+.2f}%) → "
        f"OOS CAGR {io['out_of_sample']['cagr_net_pct']:+.2f}% (Alpha {io['out_of_sample']['annual_alpha_pct']:+.2f}%) | [{io.get('verdict_level')}] {io['overfit_note']}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="双市场价值雷达机构级 PIT 回测验证引擎")
    ap.add_argument("--market", choices=["both", "cn", "us"], default="both")
    ap.add_argument("--start-year", type=int, default=2019)
    ap.add_argument("--end-date", default="2026-12-29")
    ap.add_argument("--split-date", default="2023-01-01", help="IS/OOS 样本外切分日（默认 2023-01-01）")
    ap.add_argument("--cn-limit", type=int, default=120)
    ap.add_argument("--us-limit", type=int, default=160)
    ap.add_argument("--cn-cost-bps", type=float, default=15.0)
    ap.add_argument("--us-cost-bps", type=float, default=10.0)
    ap.add_argument("--no-stress", action="store_true", help="不注入退市/暴雷压力样本")
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "_datasets"))
    args = ap.parse_args(argv)

    results: list[dict[str, Any]] = []
    if args.market in ("both", "cn"):
        cn_r = run_cn_backtest(
            start_year=args.start_year, end_date=args.end_date, split_date=args.split_date,
            limit=args.cn_limit, cost_bps=args.cn_cost_bps, include_stress=not args.no_stress,
        )
        _print_summary(cn_r)
        results.append(cn_r)
    if args.market in ("both", "us"):
        us_r = run_us_backtest(
            start_year=args.start_year, end_date=args.end_date, split_date=args.split_date,
            limit=args.us_limit, cost_bps=args.us_cost_bps, include_stress=not args.no_stress,
        )
        _print_summary(us_r)
        results.append(us_r)

    payload = {
        "as_of": args.end_date or _clock.iso_today(),
        "survivorship_disclosure": SURVIVORSHIP_DISCLOSURE,
        "markets": results,
    }
    out_dir = Path(args.out_dir)
    stem = f"radar_backtest_{args.market}_{payload['as_of']}"
    html_p = out_dir / f"{stem}.html"
    html_p.write_text(render_backtest_html(payload), encoding="utf-8", newline="\n")
    csvs = export_backtest_csvs(payload, out_dir, stem)
    print(f"\n📄 交互回测报告：{html_p}")
    print(f"📊 逐年收益 CSV：{csvs['annual_csv']}")
    print(f"📊 逐期明细 CSV：{csvs['periods_csv']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
