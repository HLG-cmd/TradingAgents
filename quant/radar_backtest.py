# lifecycle: reusable
# created: 2026-12-30
# usage: ./.venv/Scripts/python.exe quant/radar_backtest.py --market both
"""双市场价值雷达机构级 Point-in-Time (PIT) 历史回测引擎（CN 沪深300+暴雷池 ｜ US 标普+暴雷池）。

核心纪律（严格满足 7 项机构级回测标准）：
1. **严格时点财报（Zero Look-Ahead）**：
   - 美股：SEC EDGAR XBRL `filed <= T` + 历史拆股还原，严禁使用实时 `yfinance.info`/`pe_fwd`/当代新闻；
   - A 股：东方财富 44 季全历史 `NOTICE_DATE <= T`（缺公告日按年报+120天/季报+45天保守滞后）+ 不复权 PB 拆股还原；
   - 行业中位数与 5Y PB 分位均仅用 `<= T` 的截面与历史数据逐期重算。
2. **全收益公平基准与真实交易成本**：
   - A 股基准：`510300.SS`（沪深 300 ETF 复权全收益，含分红再投，杜绝拿含息组合比不含息价格指数虚增 +2%/年假 Alpha）；
   - 美股基准：`SPY`（标普 500 ETF 复权全收益）；
   - 显式扣除单边交易成本（默认 A 股 15 bps / 美股 10 bps），同步输出费前/费后双曲线。
3. **退市/暴雷压力样本与诚实幸存者披露**：
   - 内置 13 只美股标普剔除/暴雷股（`VFC/WHR/KHC/XRX/NWL/LUMN/AAP/AAL` 等）与 12 只 A 股暴雷/周期腰斩股
     （`000002.SZ 万科A / 600340.SS 华夏幸福 / 601155.SS 新城 / 601012.SS 隆基` 等），并在报告顶部显著披露残余免费数据幸存者偏差。
4. **样本内（IS: 2019–2022）vs 样本外（OOS: 2023–2026）锁参验证 + 右侧时机门控消融对照**。
"""
from __future__ import annotations

import argparse
import datetime as dt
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
    CACHE_DIR as EDGAR_CACHE_DIR,
    _annual_growth_n as _edgar_annual_growth_n,
    fetch_facts as _edgar_fetch_facts,
    get_point_in_time,
)
from quant.radar_backtest_html import export_backtest_csvs, render_backtest_html  # noqa: E402
from quant.radar_backtest_metrics import simulate_portfolio  # noqa: E402
from quant.stock_pools import SP_500_CORE  # noqa: E402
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
    _annualize_ytd,
    _compute_us_roe_med_5y,
    _em_ttm,
    _load_sp500_gics_map,
    _sync_system_proxy_env,
    normalize_cn_code,
)
from quant.value_radar_models import (  # noqa: E402
    BANK_MAX_PB_TO_FAIR,
    classify_valuation_model,
    compute_bank_fair_pb,
    compute_timing_score,
)
from wb_analysis import _clock  # noqa: E402
from wb_analysis._bull_gate import evaluate_bull_gate  # noqa: E402
from wb_analysis._log import log_gap  # noqa: E402

PIT_PRICE_DIR = Path(os.path.expanduser("~")) / ".tradingagents" / "prices_pit"
PIT_CN_FIN_CACHE = CACHE_DIR / "pit_cn_fin_44q.json"
PIT_CN_FIN_VER = 1

# 经实测具备完整 2018–2026 OHLCV 与财报的退市/指数剔除/暴雷压力样本（缓解免费数据幸存者偏差）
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
    "本回测严格执行财报发布日时点过滤（美股 SEC EDGAR filed<=T、A 股东财 NOTICE_DATE<=T），"
    "全程禁用实时一致预期 PE 与当代新闻，采用含分红再投全收益 ETF（510300.SS / SPY）作基准并显式扣除交易成本。"
    "为缓解免费数据缺失完整历年指数进出名单的幸存者偏差，已强制注入 13 只美股标普剔除/腰斩股与 12 只 A 股暴雷/退坡股"
    "并对期中停止报价标的施加 -30% 退市残值折损；但免费数据源仍无法覆盖已彻底摘牌消失的公司，文献估计残余幸存者偏差约 "
    "+1.0%~+2.0%/年，阅读超额 Alpha 时应相应打折看待。"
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
    """纯函数：严格按 `NOTICE_DATE <= as_of` 重建 A 股时点基本面快照（含拆股还原 PB/PE 与扣非）。"""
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
    # 超过 16 个月未披露新财报视为停牌/陈旧失效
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

    roe_ttm = _annualize_ytd(_sfloat(r0.get("ROEJQ")), d0)
    pe_pit: float | None = None
    if eps_ttm and eps_ttm > 0:
        pe_pit = round(close_split_adj / eps_ttm, 2)
    pe_from_pb = round(pb_pit / (roe_ttm / 100.0), 2) if (pb_pit and roe_ttm and roe_ttm > 0) else None
    if pe_pit is None or (pe_from_pb and pe_pit > 0 and not (0.4 <= pe_pit / pe_from_pb <= 2.5)):
        pe_pit = pe_from_pb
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

    pb_pct_5y: float | None = None
    if pb_pit is not None and len(pb_hist) >= 6:
        win = pb_hist[-20:]
        pb_pct_5y = round(sum(1 for x in win if x <= pb_pit) / len(win) * 100.0, 1)

    return {
        "report_date": d0,
        "pe_pit": pe_pit, "pe_norm_pit": pe_norm, "pb_pit": pb_pit, "pb_pct_5y": pb_pct_5y,
        "roe_pct": round(roe_ttm, 2) if roe_ttm is not None else None, "roe_med_5y_pct": roe_med_5y,
        "net_margin_pct": _sfloat(r0.get("XSJLL")), "gross_margin_pct": _sfloat(r0.get("XSMLL")),
        "debt_assets_pct": _sfloat(r0.get("ZCFZL")), "ocf_ni_ratio": ocf_ni, "np_to_cut_ratio": np_cut,
        "rev_cagr3_pct": _cagr3("TOTALOPERATEREVE"), "ni_cagr3_pct": _cagr3("PARENTNETPROFIT"),
        "ni_yoy_pct": _sfloat(r0.get("PARENTNETPROFITTZ")),
        "npl_ratio_pct": _sfloat(r0.get("NONPERLOAN")),
        "provision_coverage_pct": _sfloat(r0.get("BLDKBBL")),
        "capital_adequacy_pct": _sfloat(r0.get("NEWCAPITALADER")),
    }


def us_pit_snapshot(
    ticker: str,
    facts: dict[str, Any],
    as_of: str,
    close_split_adj: float,
    fut_split: float,
    pb_hist: list[float],
) -> dict[str, Any] | None:
    """纯函数：严格按 SEC EDGAR `filed <= as_of` 重建美股时点基本面（用未除息 `Close * fut_split` 算真实 PE/PB，消除分红复权压低 2019 估值）。"""
    if close_split_adj <= 0 or fut_split <= 0 or not facts:
        return None
    ed = get_point_in_time(ticker, as_of, facts=facts)
    ni, sh, eq = ed.get("net_income"), ed.get("shares"), ed.get("equity")
    if not sh or sh <= 0:
        return None
    # 拒绝陈旧股本（如 V/BRK-B 十年前停用的股本标签）
    sh_end, ref_end = str(ed.get("shares_end") or ""), str(ed.get("equity_end") or ed.get("net_income_end") or "")
    if len(sh_end) >= 4 and len(ref_end) >= 4 and abs(int(sh_end[:4]) - int(ref_end[:4])) > 2:
        return None
    mc = close_split_adj * float(sh) * fut_split
    pe_pit = round(mc / float(ni), 2) if (ni and float(ni) > 0) else None
    pb_pit = round(mc / float(eq), 3) if (eq and float(eq) > 0) else None
    if pe_pit is not None and not (0.5 <= pe_pit <= 500.0):
        pe_pit = None
    if pb_pit is not None and not (0.05 <= pb_pit <= 150.0):
        pb_pit = None

    da_pct: float | None = None
    if ed.get("assets") and ed.get("liabilities") is not None:
        if not ed.get("assets_end") or ed.get("liabilities_end") == ed.get("assets_end"):
            if float(ed["assets"]) > 0:
                da_pct = round(float(ed["liabilities"]) / float(ed["assets"]) * 100.0, 1)

    rev_c3 = round(float(ed["revenue_cagr_3y"]) * 100.0, 2) if (
        ed.get("revenue_cagr_3y") is not None and not ed.get("revenue_tag_implausible")
    ) else None
    ni_c3_raw, _, _ = _edgar_annual_growth_n(facts, "net_income", as_of, 3)
    ni_c3 = round(float(ni_c3_raw) * 100.0, 2) if ni_c3_raw is not None else None
    roe_pct = round(float(ed["roe"]) * 100.0, 2) if ed.get("roe") is not None else None
    margin_pct = round(float(ed["margin"]) * 100.0, 2) if ed.get("margin") is not None else None
    roe_med_5y = _compute_us_roe_med_5y(as_of, facts)
    pb_pct_5y = (
        round(sum(1 for x in pb_hist[-20:] if x <= pb_pit) / len(pb_hist[-20:]) * 100.0, 1)
        if (pb_pit is not None and len(pb_hist) >= 6) else None
    )
    return {
        "report_date": ed.get("net_income_end") or ed.get("equity_end") or "",
        "pe_pit": pe_pit, "pe_norm_pit": pe_pit, "pb_pit": pb_pit, "pb_pct_5y": pb_pct_5y,
        "roe_pct": roe_pct, "roe_med_5y_pct": roe_med_5y,
        "net_margin_pct": margin_pct, "gross_margin_pct": None,
        "debt_assets_pct": da_pct, "ocf_ni_ratio": None, "np_to_cut_ratio": None,
        "rev_cagr3_pct": rev_c3, "ni_cagr3_pct": ni_c3,
        "ni_yoy_pct": None, "npl_ratio_pct": None, "provision_coverage_pct": None, "capital_adequacy_pct": None,
    }


# ── 2. 锁参 PIT 四层排雷筛选器（纯函数，全样本内外零调参）────────────────────
def _pit_sector_medians(snaps: dict[str, dict[str, Any]], meta_map: dict[str, tuple[str, str, str]]) -> dict[str, tuple[float, bool]]:
    by_sec: dict[str, list[float]] = {}
    all_pes: list[float] = []
    for tk, s in snaps.items():
        pe = s.get("pe_norm_pit") or s.get("pe_pit")
        if pe and 0 < pe < 300:
            all_pes.append(pe)
            sec = (meta_map.get(tk, ("", "", ""))[0] or "未分类").strip() or "未分类"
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
    """按锁定参数评估单只标的在 T 日是否通过 PIT 价值雷达排雷，返回 `(passed, fund_score, bucket)`。"""
    sec, ind, name = meta
    bucket = classify_sector_bucket(sec, ind, name, tk)
    vmodel = classify_valuation_model(sec, ind, name, bucket, tk)
    if bucket == "reit":
        return False, 0.0, bucket

    pe = max((v for v in (s.get("pe_pit"), s.get("pe_norm_pit")) if v and v > 0), default=None)
    pb = s.get("pb_pit")
    roe = s.get("roe_pct")
    if pe is None or pb is None or pb <= 0 or roe is None:
        return False, 0.0, bucket

    # Layer-2 通用红线
    np_cut = s.get("np_to_cut_ratio")
    if np_cut is not None and (np_cut >= NP_CUT_REJECT_RATIO or np_cut < 0):
        return False, 0.0, bucket
    if bucket != "financial":
        if s.get("ocf_ni_ratio") is not None and s["ocf_ni_ratio"] < MIN_OCF_NI_RATIO:
            return False, 0.0, bucket
        if s.get("debt_assets_pct") is not None and s["debt_assets_pct"] > MAX_DEBT_ASSETS_PCT:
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

    # Layer-3 双轨准入与纯基本面评分
    med_pe, is_peer = sec_med
    margin = s.get("net_margin_pct")
    best_score = 0.0

    # 轨道一：GARP（非金融、非周期）
    if bucket == "core" and pe <= 28.0 and roe >= 14.0 and (margin is None or margin >= 8.0):
        if rev3 is not None and rev3 >= 6.0 and (ni3 is None or ni3 >= 0.0):
            g_ref = min(rev3, ni3 if (ni3 and ni3 > 0) else rev3, 30.0)
            peg = pe / g_ref if g_ref > 0 else 9.9
            if peg <= 2.2:
                anchors = int(is_peer and pe <= med_pe * 0.95) + int(peg <= 1.6) + int(pb_pct is not None and pb_pct <= 45.0)
                if anchors >= 1:
                    best_score = max(best_score, min(100.0, min(35.0, g_ref * 1.2) + min(35.0, roe * 1.2) + min(30.0, (28.0 - pe) * 1.4)))

    # 轨道二：深价值（银行走 PB-ROE，非金融走低PE+ROE+折价）
    if bucket == "financial":
        fin_pe_cap = 13.0 if market == "US" else 10.5
        if pe <= fin_pe_cap and roe >= 10.5:
            fair_pb = compute_bank_fair_pb(roe, eff_rf, market) if vmodel in ("bank", "insurance") else None
            if fair_pb is None or pb <= fair_pb * BANK_MAX_PB_TO_FAIR:
                disc_bonus = max(0.0, (1.0 - pb / fair_pb) * 40.0) if (fair_pb and fair_pb > 0) else 15.0
                best_score = max(best_score, min(100.0, min(35.0, disc_bonus) + min(35.0, roe * 2.0) + min(30.0, (fin_pe_cap - pe) * 3.0)))
    elif pe <= 18.0 and roe >= 10.0 and (margin is None or margin >= 6.0):
        disc_ok = (pe <= med_pe * 0.90) or (pb_pct is not None and pb_pct <= 40.0) or (pb <= 1.3)
        if disc_ok:
            pb_part = min(25.0, max(0.0, (55.0 - (pb_pct if pb_pct is not None else 40.0)) * 0.5))
            best_score = max(best_score, min(100.0, min(35.0, roe * 1.5) + min(40.0, (18.0 - pe) * 3.2) + pb_part))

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
    """纯函数：在调仓日 `as_of_ts` 按 PIT 基本面（与可选铁律 62 时机门控）选出持仓列表。"""
    sec_meds = _pit_sector_medians(snaps, meta_map)
    b_hist = bench_prices.loc[:as_of_ts].dropna()
    bench_20d = (
        round((float(b_hist.iloc[-1]) / float(b_hist.iloc[-21]) - 1.0) * 100.0, 2)
        if len(b_hist) >= 21 else None
    )

    cands: list[tuple[str, float, float, str]] = []
    for tk, s in snaps.items():
        meta = meta_map.get(tk, ("未分类", "未分类", tk))
        sec_k = (meta[0] or "未分类").strip() or "未分类"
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


# ── 3. 双市场历史数据加载与永久缓存（同存 Close 未除息 + Adj Close 全收益 + Stock Splits）──
def _normalize_yf_symbol(ticker: str) -> str:
    up = ticker.strip().upper()
    if up.endswith((".SS", ".SZ", ".BJ", ".HK")):
        return up
    return up.replace(".", "-")


def _load_pit_price_one(ticker: str, start: str = "2016-01-01") -> pd.DataFrame:
    """加载单只 CN/US 标的 10 年日线（同存未除息 `Close`、全收益 `Adj Close` 与 `Stock Splits`，一次请求全拿到）。"""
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
    """按申万行业均衡抽取沪深 300 核心代表股 + 12 只暴雷/腰斩压力样本。"""
    prof_map: dict[str, tuple[str, str, str]] = {}
    prof_p = CACHE_DIR / "cn_profiles.json"
    if prof_p.is_file():
        try:
            raw_p = json.loads(prof_p.read_text(encoding="utf-8"))
            for wc, rec in (raw_p.get("map") or raw_p or {}).items():
                if isinstance(rec, dict):
                    try:
                        disp, _ = normalize_cn_code(wc)
                        prof_map[disp] = (str(rec.get("sector") or "未分类"), str(rec.get("industry") or ""), str(rec.get("name") or disp))
                    except ValueError:
                        continue
        except (OSError, ValueError, TypeError):
            pass

    pool: list[str] = []
    for cname in ("cn_pool_hs300_plus.json", "cn_pool_hs300.json", "cn_pool_csi800_plus.json"):
        hs_p = CACHE_DIR / cname
        if hs_p.is_file():
            try:
                pairs = json.loads(hs_p.read_text(encoding="utf-8")).get("pairs") or []
                pool = [str(p[0]) for p in pairs if isinstance(p, list) and p]
                if len(pool) >= 80:
                    break
            except (OSError, ValueError, TypeError):
                continue
    if not pool:
        pool = [normalize_cn_code(c)[0] for c in CN_CORE_FALLBACK]

    # 按行业轮询抽样（优先纳入 A50 核心权重股，保证行业与市值分布均衡，避免偏科）
    core_set = {normalize_cn_code(c)[0] for c in CN_CORE_FALLBACK}
    by_sec: dict[str, list[str]] = {}
    for tk in pool:
        sec = prof_map.get(tk, ("未分类", "", tk))[0]
        by_sec.setdefault(sec, []).append(tk)
    for sec in by_sec:
        by_sec[sec].sort(key=lambda x: (0 if x in core_set else 1, x))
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
    """从本地已缓存 SEC EDGAR facts 中抽样：优先纳入 SP_500_CORE 权重龙头 + 全字母跨行业均匀抽样（剔除双股本副股 GOOG/FOX），杜绝 A-C 字母偏差。"""
    import hashlib

    gics = _load_sp500_gics_map()
    meta_map = {tk: (v[0], v[1], tk) for tk, v in gics.items()}
    cached_set: set[str] = set()
    if EDGAR_CACHE_DIR.is_dir():
        for p in EDGAR_CACHE_DIR.glob("facts_*.json"):
            parts = p.stem.split("_")
            if len(parts) >= 3:
                tk = parts[1].upper()
                if tk in gics and tk not in _US_POOL_DROP_DUPS and tk not in US_STRESS_PACK:
                    cached_set.add(tk)

    core_us = [tk.upper() for tk in SP_500_CORE if tk.upper() not in _US_POOL_DROP_DUPS]
    core_rank = {tk: i for i, tk in enumerate(core_us)}

    def _det_order(tk: str) -> tuple[int, str]:
        if tk in core_rank:
            return (0, f"{core_rank[tk]:04d}")
        return (1, hashlib.md5(tk.encode("utf-8")).hexdigest()[:12])

    by_sec: dict[str, list[str]] = {}
    for tk in sorted(cached_set, key=_det_order):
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


# ── 4. 双市场回测主流程 ───────────────────────────────────────────────────────
def run_cn_backtest(
    *,
    start_year: int = 2019,
    end_date: str = "2026-12-29",
    split_date: str = "2023-01-01",
    limit: int = 120,
    cost_bps: float = 15.0,
    include_stress: bool = True,
) -> dict[str, Any]:
    """运行 A 股严格 PIT 机构回测（2019–2026，基准 510300.SS 沪深 300 ETF 全收益）。"""
    _sync_system_proxy_env()
    tks, meta_map, stress_cnt = _resolve_cn_bt_universe(limit, include_stress)
    print(f"[CN回测] 样本池 {len(tks)} 只（含 {stress_cnt} 只暴雷/退坡压力样本），加载 10 年日线与 44 季财报...", flush=True)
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
    rebs = [
        pd.Timestamp(f"{yr}-{mo:02d}-01")
        for yr in range(start_year, int(end_date[:4]) + 1)
        for mo in (2, 5, 9, 11)
        if f"{yr}-{mo:02d}-01" <= end_date
    ]
    # 预计算每期 PIT 快照（严格按时间正向推进 PB 历史，零未来 PB 分位泄漏）
    pb_history: dict[str, list[float]] = {tk: [] for tk in px_frames}
    snaps_by_day: dict[pd.Timestamp, dict[str, dict[str, Any]]] = {}
    all_days = bench_ser.index
    for rd in rebs:
        pos = all_days.searchsorted(rd)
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
                day_snaps[tk] = snap
        snaps_by_day[td] = day_snaps

    fund_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="CN", eff_rf=2.5, apply_timing_gate=False),
        adj_df, bench_ser, cost_bps_one_way=cost_bps, rf_annual_pct=2.0, split_date=split_date,
    )
    time_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="CN", eff_rf=2.5, apply_timing_gate=True),
        adj_df, bench_ser, cost_bps_one_way=cost_bps, rf_annual_pct=2.0, split_date=split_date,
    )
    return {
        "market": "CN", "benchmark_label": "沪深300ETF全收益(510300)",
        "universe_count": len(px_frames), "stress_count": sum(1 for s in CN_STRESS_PACK if s in px_frames),
        "cost_bps_one_way": cost_bps, "split_date": split_date,
        "pit_rule": "东财44季 NOTICE_DATE <= T + 拆股还原不复权PB + 归母/扣非<1.25 + 银行不良/拨备门控",
        "rebalance_rule": "每年 2/5/9/11 月初（紧贴年报/中报/三季报法定披露窗口）",
        "fundamental_only": fund_res, "with_timing": time_res,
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
    """运行美股严格 PIT 机构回测（2019–2026，基准 SPY 标普 500 ETF 全收益）。"""
    _sync_system_proxy_env()
    tks, meta_map, stress_cnt = _resolve_us_bt_universe(limit, include_stress)
    print(f"[US回测] 样本池 {len(tks)} 只（含 {stress_cnt} 只标普剔除/腰斩压力样本），加载 SEC EDGAR 与 10 年双口径日线...", flush=True)

    facts_map: dict[str, dict[str, Any]] = {}
    for tk in tks:
        try:
            f = _edgar_fetch_facts(tk)
            if f:
                facts_map[tk] = f
        except Exception as exc:  # noqa: BLE001
            log_gap(f"radar_backtest.us_edgar.{tk}", exc)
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
    rebs = [
        pd.Timestamp(f"{yr}-{mo:02d}-{day:02d}")
        for yr in range(start_year, int(end_date[:4]) + 1)
        for mo, day in ((3, 15), (6, 1), (9, 1), (12, 1))
        if f"{yr}-{mo:02d}-{day:02d}" <= end_date
    ]
    pb_history: dict[str, list[float]] = {tk: [] for tk in px_frames}
    snaps_by_day: dict[pd.Timestamp, dict[str, dict[str, Any]]] = {}
    all_days = bench_ser.index
    for rd in rebs:
        pos = all_days.searchsorted(rd)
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
            snap = us_pit_snapshot(tk, facts_map[tk], as_of, close_sa, sf, pb_history[tk])
            if snap:
                if snap["pb_pit"] is not None:
                    pb_history[tk].append(snap["pb_pit"])
                day_snaps[tk] = snap
        snaps_by_day[td] = day_snaps

    fund_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="US", eff_rf=3.5, apply_timing_gate=False),
        adj_df, bench_ser, cost_bps_one_way=cost_bps, rf_annual_pct=3.5, split_date=split_date,
    )
    time_res = simulate_portfolio(
        rebs,
        lambda t0: select_pit_holdings(snaps_by_day.get(t0, {}), t0, adj_prices=adj_df, bench_prices=bench_ser, meta_map=meta_map, market="US", eff_rf=3.5, apply_timing_gate=True),
        adj_df, bench_ser, cost_bps_one_way=cost_bps, rf_annual_pct=3.5, split_date=split_date,
    )
    return {
        "market": "US", "benchmark_label": "标普500ETF全收益(SPY)",
        "universe_count": len(px_frames), "stress_count": sum(1 for s in US_STRESS_PACK if s in px_frames),
        "cost_bps_one_way": cost_bps, "split_date": split_date,
        "pit_rule": "SEC EDGAR XBRL filed <= T + 未除息Close拆股还原 + 负债资产同报告期对齐",
        "rebalance_rule": "每年 3/6/9/12 月（紧贴 10-K/10-Q 法定申报窗口）",
        "fundamental_only": fund_res, "with_timing": time_res,
    }


def _print_summary(mkt_res: dict[str, Any]) -> None:
    fs = mkt_res["fundamental_only"]["summary"]
    ts = mkt_res["with_timing"]["summary"]
    io = mkt_res["fundamental_only"]["is_oos"]
    print(f"\n{'=' * 92}")
    print(f"📊 {mkt_res['market']} 市场 PIT 回测结论（{fs['start_date']} ~ {fs['end_date']} ｜ 基准：{mkt_res['benchmark_label']}）")
    print("=" * 92)
    print(
        f"  纯基本面（费后）: CAGR {fs['cagr_net_pct']:+.2f}% (费前 {fs['cagr_gross_pct']:+.2f}%) | 基准 {fs['bench_cagr_pct']:+.2f}% | "
        f"年化Alpha {fs['annual_alpha_pct']:+.2f}% | Sharpe {fs['sharpe']:.2f} | MDD {fs['mdd']['max_drawdown_pct']:.2f}% "
        f"(恢复 {fs['mdd']['recovery_trading_days'] or '未恢复'}交易日)"
    )
    print(
        f"  胜率/盈亏/换手  : 期胜率 {fs['period_win_rate_pct']:.1f}% (跑赢基准 {fs['alpha_win_rate_pct']:.1f}%) | "
        f"持仓胜率 {fs['trade_win_rate_pct']:.1f}% | 盈亏比 {fs['profit_loss_ratio']:.2f} | 年化单边换手 {fs['annual_turnover_pct']:.1f}%"
    )
    print(
        f"  +右侧时机门控   : CAGR {ts['cagr_net_pct']:+.2f}% | 年化Alpha {ts['annual_alpha_pct']:+.2f}% | "
        f"Sharpe {ts['sharpe']:.2f} | MDD {ts['mdd']['max_drawdown_pct']:.2f}% | 均现金 {ts['avg_cash_pct']:.1f}%"
    )
    print(
        f"  IS vs OOS 锁参  : IS CAGR {io['in_sample']['cagr_net_pct']:+.2f}% (Alpha {io['in_sample']['annual_alpha_pct']:+.2f}%) → "
        f"OOS CAGR {io['out_of_sample']['cagr_net_pct']:+.2f}% (Alpha {io['out_of_sample']['annual_alpha_pct']:+.2f}%) | {io['overfit_note']}"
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
