# lifecycle: reusable
# created: 2026-12-30
# usage: from quant.value_radar_pro_enrich import enrich_cn_consensus_batch, enrich_us_forward_growth, enrich_sector_special_batch   （库；由 quant/value_radar_data.py 调用）
"""价值雷达 Pro 专项数据增强（CN 一致预期 NTM PE ｜ REIT NAREIT FFO ｜ 中美保险偿付/赔付率）。

设计原则：
1. **靶向增补、绝不拖慢全池**：
   - A 股一致预期走东财 `RPT_WEB_RESPREDICT` 批量查询（每批 40 只，900 股约 3 秒），按日缓存；
   - 专项行业指标仅针对已深检的 REIT / 中美保险股（约 50–70 只，约 6 秒），按季缓存；
   - 全部核心计算均为纯函数（`parse_em_consensus_row`、`compute_reit_nareit_ffo`、
     `compute_us_insurer_loss_ratio`、`parse_cn_insurer_fields`），支持 100% 离线单测。
2. **口径护栏**：
   - 东财一致预期要求 `RATING_ORG_NUM >= 3` 且校验 `eps_ntm` 与 `price/pe_ttm` 无拆股数量级错位；
   - yfinance 间接法现金流表里 `Operating Gains Losses` 收益为负、损失为正，故 NAREIT FFO 公式为
     `NI + D&A + Impairment + OperatingGainsLosses`（已对 `O`/`SPG`/`KIM`/`VICI` 实测校验）；
   - 中国险企 `SOLVENCY_AR` 常在中报/年报披露而三季报为空，故扫描近 4 个报告期取最新有效值。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pandas as pd
import yfinance as yf

from quant.value_radar_core import StockMetrics, classify_sector_bucket
from quant.value_radar_models import classify_valuation_model
from wb_analysis._log import log_gap

CACHE_DIR = Path(os.path.expanduser("~")) / ".tradingagents" / "cache"
SECTOR_SPECIAL_VER = 1
CN_CONSENSUS_VER = 1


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
                log_gap("value_radar_pro.tmp_cleanup", exc)


def _quarter_key(as_of: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})", as_of or "")
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        return f"{yr}Q{(mo - 1) // 3 + 1}"
    return "latest"


# ── 1. A 股一致预期前瞻 PE (NTM) 与预期 EPS 增速 ─────────────────────────────
def parse_em_consensus_row(
    row: dict[str, Any],
    price: float | None,
    pe_ttm: float | None,
    as_of: str,
) -> tuple[float | None, float | None, int | None]:
    """纯函数：解析东财 `RPT_WEB_RESPREDICT` 为平滑 NTM 前瞻 PE、预期 EPS 增速与覆盖机构数。"""
    if not row or price is None or price <= 0:
        return None, None, None
    org_raw = _sfloat(row.get("RATING_ORG_NUM"))
    analysts = int(org_raw) if (org_raw is not None and org_raw > 0) else None
    if analysts is None or analysts < 3:
        return None, None, analysts

    try:
        ref = dt.date.fromisoformat(as_of[:10])
    except ValueError:
        return None, None, analysts

    est_by_yr: dict[int, tuple[str, float]] = {}
    for idx in (1, 2, 3, 4):
        yr = _sfloat(row.get(f"YEAR{idx}"))
        eps = _sfloat(row.get(f"EPS{idx}"))
        mark = str(row.get(f"YEAR_MARK{idx}") or "").upper()
        if yr is not None and eps is not None and eps > 0:
            est_by_yr[int(yr)] = (mark, eps)
    if not est_by_yr:
        return None, None, analysts

    y_cur = ref.year
    w_cur = max(0.0, min(1.0, (dt.date(y_cur, 12, 31) - ref).days / 365.0))
    eps_cur = est_by_yr.get(y_cur, ("", 0.0))[1]
    eps_next = est_by_yr.get(y_cur + 1, ("", 0.0))[1]
    eps_prev = est_by_yr.get(y_cur - 1, ("", 0.0))[1]

    eps_ntm: float | None = None
    if eps_cur > 0 and eps_next > 0:
        eps_ntm = w_cur * eps_cur + (1.0 - w_cur) * eps_next
    elif eps_next > 0:
        eps_ntm = eps_next
    elif eps_cur > 0:
        eps_ntm = eps_cur
    if not eps_ntm or eps_ntm <= 0:
        return None, None, analysts

    # 拆股/单位错位保护：若 pe_ttm 有效，一致预期 EPS 与隐含 TTM EPS 不应相差超 4 倍
    if pe_ttm is not None and pe_ttm > 0:
        implied_ttm_eps = price / pe_ttm
        if implied_ttm_eps > 0:
            ratio = eps_ntm / implied_ttm_eps
            if ratio < 0.25 or ratio > 4.0:
                return None, None, analysts

    pe_fwd = round(price / eps_ntm, 2)
    if not (0.5 <= pe_fwd <= 500.0):
        return None, None, analysts

    fwd_g: float | None = None
    if eps_cur > 0 and eps_next > 0:
        fwd_g = round(max(-95.0, min(300.0, (eps_next / eps_cur - 1.0) * 100.0)), 1)
    elif eps_prev > 0 and eps_cur > 0:
        fwd_g = round(max(-95.0, min(300.0, (eps_cur / eps_prev - 1.0) * 100.0)), 1)
    return pe_fwd, fwd_g, analysts


def _to_em_secucode(ticker: str) -> str | None:
    m = re.fullmatch(r"(\d{6})\.(SS|SH|SZ|BJ)", (ticker or "").strip().upper())
    if not m:
        return None
    num, ex = m.group(1), m.group(2)
    return f"{num}.{'SH' if ex == 'SS' else ex}"


def _fetch_em_consensus_chunk(secucodes: list[str]) -> dict[str, dict[str, Any]]:
    filt = "(" + "SECUCODE in (" + ",".join(f'"{c}"' for c in secucodes) + "))"
    url = "https://datacenter.eastmoney.com/securities/api/data/get?" + urllib.parse.urlencode({
        "type": "RPT_WEB_RESPREDICT", "sty": "ALL", "p": "1",
        "ps": str(max(len(secucodes) + 5, 50)), "filter": filt,
    })
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            rows = (data.get("result") or {}).get("data") or []
            return {str(r["SECUCODE"]).upper(): r for r in rows if r.get("SECUCODE")}
        except (OSError, ValueError, TypeError) as exc:
            if attempt == 1:
                log_gap("value_radar_pro.cn_consensus_chunk", exc)
            else:
                time.sleep(0.4)
    return {}


def enrich_cn_consensus_batch(
    items: list[StockMetrics], as_of: str, *, refresh: bool = False
) -> list[StockMetrics]:
    """为 A 股池批量补齐一致预期前瞻 PE (NTM) 与覆盖机构数（按日缓存，900 股约 3 秒）。"""
    cn_items = [m for m in items if m.market == "CN"]
    if not cn_items:
        return items
    cpath = CACHE_DIR / f"cn_consensus_{as_of}.json"
    raw_cache: dict[str, dict[str, Any]] = {}
    if not refresh and cpath.is_file():
        try:
            d = json.loads(cpath.read_text(encoding="utf-8"))
            if d.get("ver") == CN_CONSENSUS_VER and d.get("as_of") == as_of:
                raw_cache = dict(d.get("rows") or {})
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar_pro.cn_consensus_read", exc)

    need_sc = sorted({
        sc for m in cn_items
        if m.pe_fwd is None and (sc := _to_em_secucode(m.ticker)) and sc not in raw_cache
    })
    if need_sc:
        chunks = [need_sc[i:i + 40] for i in range(0, len(need_sc), 40)]
        with ThreadPoolExecutor(max_workers=6) as ex:
            for chunk_res in ex.map(_fetch_em_consensus_chunk, chunks):
                raw_cache.update(chunk_res)
        # 为无机构覆盖标的记空对象，避免同日重跑反复请求
        for sc in need_sc:
            raw_cache.setdefault(sc, {})
        try:
            cutoff = time.time() - 7 * 86400
            removed = 0
            for old in sorted(CACHE_DIR.glob("cn_consensus_*.json")):
                if old.name != cpath.name and removed < 15 and old.stat().st_mtime < cutoff:
                    old.unlink(missing_ok=True)
                    removed += 1
            _atomic_write_json(cpath, {"ver": CN_CONSENSUS_VER, "as_of": as_of, "rows": raw_cache})
        except OSError as exc:
            log_gap("value_radar_pro.cn_consensus_save", exc)

    out: list[StockMetrics] = []
    for m in items:
        if m.market != "CN" or m.pe_fwd is not None:
            out.append(m)
            continue
        sc = _to_em_secucode(m.ticker)
        row = raw_cache.get(sc or "")
        if not row:
            out.append(m)
            continue
        pe_fwd, fwd_g, analysts = parse_em_consensus_row(row, m.price, m.pe_ttm, as_of)
        if pe_fwd is None and analysts is None:
            out.append(m)
            continue
        d = asdict(m)
        d.update({
            "pe_fwd": pe_fwd,
            "fwd_eps_growth_pct": fwd_g,
            "analyst_count": analysts,
            "closes": m.closes,
            "eq_reasons": m.eq_reasons,
            "eq_warns": m.eq_warns,
            "data_sources": m.data_sources,
        })
        out.append(StockMetrics(**d))
    return out


def enrich_us_forward_growth(items: list[StockMetrics]) -> list[StockMetrics]:
    """纯函数：对已有 `pe_ttm` 与 `pe_fwd` 但缺 `fwd_eps_growth_pct` 的美股，按恒等式 `pe_ttm/pe_fwd - 1` 精确补齐。"""
    out: list[StockMetrics] = []
    for m in items:
        if (
            m.market != "US"
            or m.fwd_eps_growth_pct is not None
            or not (m.pe_ttm and m.pe_ttm > 0 and m.pe_fwd and 0.5 <= m.pe_fwd <= 500.0)
        ):
            out.append(m)
            continue
        fg = round(max(-95.0, min(300.0, (m.pe_ttm / m.pe_fwd - 1.0) * 100.0)), 1)
        d = asdict(m)
        d.update({
            "fwd_eps_growth_pct": fg,
            "closes": m.closes,
            "eq_reasons": m.eq_reasons,
            "eq_warns": m.eq_warns,
            "data_sources": m.data_sources,
        })
        out.append(StockMetrics(**d))
    return out


# ── 2. REIT NAREIT FFO + 中美保险专项指标（偿付能力 / NBV / 赔付率）─────────
def _pick_aligned_series(df: Any, names: tuple[str, ...]) -> dict[str, float]:
    if df is None or getattr(df, "empty", True):
        return {}
    for n in names:
        if n in df.index:
            s = pd.to_numeric(df.loc[n], errors="coerce").dropna()
            if not s.empty:
                return {str(c)[:10]: float(v) for c, v in s.items() if math.isfinite(float(v))}
    return {}


def compute_reit_nareit_ffo(
    inc: Any, cf: Any, qinc: Any = None, qcf: Any = None
) -> tuple[float | None, str]:
    """纯函数：按 NAREIT 定义计算 REIT FFO（`NI + D&A + Impairment + OperatingGainsLosses(CF符号)`）。"""
    def _calc(inc_df: Any, cf_df: Any, n_periods: int) -> float | None:
        ni_m = _pick_aligned_series(cf_df, ("Net Income From Continuing Operations",))
        if not ni_m:
            ni_m = _pick_aligned_series(inc_df, ("Net Income Common Stockholders", "Net Income"))
        da_m = _pick_aligned_series(cf_df, ("Depreciation And Amortization", "Depreciation Amortization Depletion", "Depreciation"))
        imp_m = _pick_aligned_series(cf_df, ("Asset Impairment Charge", "Impairment Of Capital Assets"))
        gain_m = _pick_aligned_series(cf_df, ("Operating Gains Losses",))
        ocf_m = _pick_aligned_series(cf_df, ("Operating Cash Flow",))
        common = sorted(set(ni_m) & set(da_m), reverse=True)
        if len(common) < n_periods:
            return None
        used = common[:n_periods]
        ni_s = sum(ni_m[d] for d in used)
        da_s = sum(max(0.0, da_m[d]) for d in used)
        imp_s = sum(max(0.0, imp_m.get(d, 0.0)) for d in used)
        gain_s = sum(gain_m.get(d, 0.0) for d in used)
        ffo = ni_s + da_s + imp_s + gain_s
        if ffo <= 0:
            return None
        ocf_s = sum(ocf_m[d] for d in used) if all(d in ocf_m for d in used) else None
        if ocf_s is not None and ocf_s > 0:
            if not (0.35 * ocf_s <= ffo <= 2.2 * ocf_s):
                return None
        return ffo

    ttm = _calc(qinc, qcf, 4)
    if ttm is not None:
        return ttm, "NAREIT_FFO_TTM"
    fy = _calc(inc, cf, 1)
    if fy is not None:
        return fy, "NAREIT_FFO_FY"
    return None, ""


def compute_us_insurer_loss_ratio(inc: Any) -> float | None:
    """纯函数：计算美股险企承保赔付率（`Net Policyholder Benefits And Claims / Operating Revenue * 100`）。"""
    rev_m = _pick_aligned_series(inc, ("Operating Revenue", "Total Revenue"))
    claim_m = _pick_aligned_series(inc, ("Net Policyholder Benefits And Claims", "Loss Adjustment Expense"))
    common = sorted(set(rev_m) & set(claim_m), reverse=True)
    if not common:
        return None
    d0 = common[0]
    rev, clm = rev_m[d0], abs(claim_m[d0])
    if rev <= 0:
        return None
    ratio = round(clm / rev * 100.0, 1)
    return ratio if 10.0 <= ratio <= 150.0 else None


def parse_cn_insurer_fields(rows: list[dict[str, Any]], as_of: str) -> dict[str, float | None]:
    """纯函数：从东财主指标多季行中提取险企综合偿付能力充足率（跨近4季找非空）与寿险 NBV 同比。"""
    by_d: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        rd = str(r.get("REPORT_DATE") or "")[:10]
        if len(rd) == 10 and (not as_of or rd <= as_of):
            by_d[rd] = r
    if not by_d:
        return {}
    ds = sorted(by_d, reverse=True)
    solv: float | None = None
    for d in ds[:4]:
        v = _sfloat(by_d[d].get("SOLVENCY_AR"))
        if v is not None and 30.0 <= v <= 1000.0:
            solv = round(v, 1)
            break
    nbv_yoy: float | None = None
    for d in ds[:3]:
        v_now = _sfloat(by_d[d].get("NBV_LIFE"))
        prev_d = f"{int(d[:4]) - 1}{d[4:]}"
        v_prev = _sfloat((by_d.get(prev_d) or {}).get("NBV_LIFE"))
        if v_now is not None and v_prev is not None and v_now > 0 and v_prev > 0:
            nbv_yoy = round((v_now / v_prev - 1.0) * 100.0, 1)
            break
    return {"solvency_ratio_pct": solv, "nbv_yoy_pct": nbv_yoy}


def _fetch_one_special(market: str, ticker: str, vmodel: str, as_of: str) -> dict[str, Any]:
    if market == "CN" and vmodel == "insurance":
        sc = _to_em_secucode(ticker)
        if not sc:
            return {}
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode({
            "reportName": "RPT_F10_FINANCE_MAINFINADATA",
            "columns": "SECUCODE,REPORT_DATE,SOLVENCY_AR,NBV_LIFE,NBV_RATE,SURRENDER_RATE_LIFE",
            "filter": f'(SECUCODE="{sc}")', "pageSize": "8",
            "sortColumns": "REPORT_DATE", "sortTypes": "-1",
        })
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                rows = ((json.loads(resp.read().decode("utf-8"))).get("result") or {}).get("data") or []
            return {"ver": SECTOR_SPECIAL_VER, **parse_cn_insurer_fields(rows, as_of)}
        except (OSError, ValueError, TypeError) as exc:
            log_gap(f"value_radar_pro.cn_ins.{ticker}", exc)
            return {}

    if market == "US" and vmodel == "reit":
        try:
            t = yf.Ticker(ticker)
            ffo_raw, ffo_src = compute_reit_nareit_ffo(
                t.income_stmt, t.cashflow, t.quarterly_income_stmt, t.quarterly_cashflow
            )
            return {"ver": SECTOR_SPECIAL_VER, "ffo_raw": ffo_raw, "ffo_source": ffo_src}
        except Exception as exc:  # noqa: BLE001
            log_gap(f"value_radar_pro.us_reit_ffo.{ticker}", exc)
            return {}

    if market == "US" and vmodel == "insurance":
        try:
            t = yf.Ticker(ticker)
            lr = compute_us_insurer_loss_ratio(t.income_stmt)
            return {"ver": SECTOR_SPECIAL_VER, "ins_loss_ratio_pct": lr}
        except Exception as exc:  # noqa: BLE001
            log_gap(f"value_radar_pro.us_ins.{ticker}", exc)
            return {}
    return {}


def enrich_sector_special_batch(
    items: list[StockMetrics], as_of: str, *, refresh: bool = False
) -> list[StockMetrics]:
    """为已深检的 REIT / 中美保险股靶向补齐 NAREIT FFO、偿付能力、NBV 与赔付率（按季缓存）。"""
    qkey = _quarter_key(as_of)
    cpath = CACHE_DIR / f"sector_special_{qkey}.json"
    cache: dict[str, dict[str, Any]] = {}
    if not refresh and cpath.is_file():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cache = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("ver") == SECTOR_SPECIAL_VER}
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar_pro.special_read", exc)

    targets: list[tuple[str, str, str]] = []
    for m in items:
        if not m.deep_audited:
            continue
        bkt = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
        vm = classify_valuation_model(m.sector, m.industry, m.name, bkt, m.ticker)
        if vm in ("reit", "insurance"):
            ck = f"{m.market}:{m.ticker}"
            if refresh or ck not in cache:
                targets.append((m.market, m.ticker, vm))

    if targets:
        print(f"  [行业专项增强] 补齐 {len(targets)} 只 REIT/险企的 NAREIT_FFO/偿付能力/赔付率...", flush=True)
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_fetch_one_special, mkt, tk, vm, as_of): f"{mkt}:{tk}" for mkt, tk, vm in targets}
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    cache[futs[fut]] = res
        try:
            for old in CACHE_DIR.glob("sector_special_*.json"):
                if old.name != cpath.name:
                    old.unlink(missing_ok=True)
            _atomic_write_json(cpath, cache)
        except OSError as exc:
            log_gap("value_radar_pro.special_save", exc)

    out: list[StockMetrics] = []
    for m in items:
        rec = cache.get(f"{m.market}:{m.ticker}")
        if not rec:
            out.append(m)
            continue
        d = asdict(m)
        changed = False
        if rec.get("solvency_ratio_pct") is not None and m.solvency_ratio_pct is None:
            d["solvency_ratio_pct"] = rec["solvency_ratio_pct"]
            changed = True
        if rec.get("nbv_yoy_pct") is not None and m.nbv_yoy_pct is None:
            d["nbv_yoy_pct"] = rec["nbv_yoy_pct"]
            changed = True
        if rec.get("ins_loss_ratio_pct") is not None and m.ins_loss_ratio_pct is None:
            d["ins_loss_ratio_pct"] = rec["ins_loss_ratio_pct"]
            changed = True
        ffo_raw = _sfloat(rec.get("ffo_raw"))
        if ffo_raw and ffo_raw > 0 and m.market_cap and m.market_cap > 0 and m.p_ffo is None:
            fx = m.fin_to_usd_fx if (m.market == "US" and m.fin_to_usd_fx > 0) else 1.0
            ffo_usd = ffo_raw * fx
            p_ffo = round(m.market_cap / ffo_usd, 2)
            ffo_y = round(ffo_usd / m.market_cap * 100.0, 2)
            if 1.0 <= p_ffo <= 100.0 and 0.5 <= ffo_y <= 50.0:
                d["p_ffo"] = p_ffo
                d["ffo_yield_pct"] = ffo_y
                d["ffo_source"] = str(rec.get("ffo_source") or "NAREIT_FFO")
                if m.div_yield_pct is not None and ffo_y > 0:
                    d["div_to_ffo_pct"] = round(m.div_yield_pct / ffo_y * 100.0, 1)
                changed = True
        if changed:
            d.update({"closes": m.closes, "eq_reasons": m.eq_reasons, "eq_warns": m.eq_warns, "data_sources": m.data_sources})
            out.append(StockMetrics(**d))
        else:
            out.append(m)
    return out
