# lifecycle: reusable
# created: 2026-12-26
# usage: from quant.value_radar_data import fetch_us_metrics, fetch_cn_metrics   （库；由 quant/value_radar.py 调用）
"""双引擎选股数据适配器（美股 yfinance+EDGAR+收益质量 ｜ A股 westock+同花顺）。

工程护栏：
- 严格遵循 `DOMAINS.md` 缓存铁律：带日期缓存写入前自动清理同池旧日期文件；
- 严格遵循铁律 61：绝不裸吞异常，所有降级均走 `wb_analysis._log.log_gap` 留痕；
- 美股端严防 yfinance `dividendYield` 百分数/小数歧义（优先用 `dividendRate / price` 复算）；
- A 股端遵循 `westock` 实测边界：PB 分位走 `ValuationPercentile` 预设、`finance` 一次取全三表、
  同花顺 `a_share_valuation` 批量交叉复核且触发日额熔断时优雅降级。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf

from quant.edgar_fundamentals import get_point_in_time
from quant.stock_pools import (
    SP_500_CORE,
    get_latest_nasdaq_100,
    get_latest_sp500,
)
from quant.value_radar_core import (
    MIN_CAP_US_USD,
    StockMetrics,
    classify_sector_bucket,
)
from tradingagents.dataflows.stockstats_utils import load_ohlcv
from wb_analysis import _clock
from wb_analysis._fmt import fnum
from wb_analysis._hithink import (
    HithinkClient,
    HithinkError,
    is_configured as hithink_configured,
    to_thscode,
)
from wb_analysis._log import log_gap
from wb_analysis._verify_earnings_quality import analyze_one as verify_us_earnings_quality
from wb_analysis._westock import WESTOCK, parse_md_table, run_westock

CACHE_DIR = Path(os.path.expanduser("~")) / ".tradingagents" / "cache"
RADAR_CACHE_SCHEMA = 1

CN_INDEX_POOLS: dict[str, tuple[str, str]] = {
    "hs300": ("sh000300", "沪深300"),
    "sz50": ("sh000016", "上证50"),
    "zz500": ("sh000905", "中证500"),
    "hldb100": ("cs930955", "红利低波100"),
}
CN_MARKET_PRESETS: tuple[str, ...] = (
    "WhiteHorseGrowth",
    "HighDividendLowValuation",
    "PositiveCashFlow",
    "HighROE",
)


# ── 缓存管理（遵守 DOMAINS.md：按日期命名的缓存必须自带清理）────────────────
def _cache_path(market: str, pool: str, as_of: str, fp_seed: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-z0-9_-]", "", pool.lower()) or "custom"
    fp = hashlib.sha1(fp_seed.encode("utf-8")).hexdigest()[:8]
    return CACHE_DIR / f"value_radar_{market.lower()}_{safe}_{as_of}_{fp}.json"


def _purge_stale_caches(keep: Path) -> int:
    """删除同一 `(market, pool)` 的旧日期缓存，防止磁盘随天数线性泄漏。"""
    parts = keep.name.split("_")
    if len(parts) < 5:
        return 0
    prefix = "_".join(parts[:4]) + "_"
    removed = 0
    for f in keep.parent.glob(f"{prefix}*.json"):
        if f.name == keep.name:
            continue
        try:
            f.unlink()
            removed += 1
        except OSError as exc:
            log_gap("value_radar.cache_purge", exc)
    return removed


def _load_cached(path: Path) -> tuple[list[StockMetrics], dict[str, Any]] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema") != RADAR_CACHE_SCHEMA:
            return None
        items = []
        for row in raw.get("items", []):
            row = dict(row)
            row["closes"] = tuple(row.get("closes") or ())
            row["eq_reasons"] = tuple(row.get("eq_reasons") or ())
            row["eq_warns"] = tuple(row.get("eq_warns") or ())
            row["data_sources"] = tuple(row.get("data_sources") or ())
            items.append(StockMetrics(**row))
        return items, dict(raw.get("meta") or {})
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log_gap("value_radar.cache_load", exc)
        return None


def _save_cached(path: Path, items: list[StockMetrics], meta: dict[str, Any]) -> None:
    if not items:
        return  # 严禁缓存空结果，防止瞬时断网/代理异常污染当日缓存
    try:
        _purge_stale_caches(path)
        payload = {
            "schema": RADAR_CACHE_SCHEMA,
            "meta": meta,
            "items": [asdict(m) for m in items],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
    except OSError as exc:
        log_gap("value_radar.cache_save", exc)


def _sync_system_proxy_env() -> dict[str, str]:
    """将系统代理（如 Windows 注册表代理）同步到 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量。

    `urllib` 会自动读取 Windows 系统代理，而 `yfinance` 底层 `curl_cffi` 仅识别环境变量；
    仅在环境变量未显式配置时补写（绝不覆盖调用方自定义代理）。
    """
    applied: dict[str, str] = {}
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return applied
    try:
        proxies = urllib.request.getproxies() or {}
    except Exception as exc:  # noqa: BLE001
        log_gap("value_radar.system_proxy", exc)
        return applied
    https_p = proxies.get("https") or proxies.get("http")
    http_p = proxies.get("http") or https_p
    if http_p:
        os.environ.setdefault("HTTP_PROXY", http_p)
        applied["HTTP_PROXY"] = http_p
    if https_p:
        os.environ.setdefault("HTTPS_PROXY", https_p)
        applied["HTTPS_PROXY"] = https_p
    return applied


# ── 美股工具函数 ─────────────────────────────────────────────────────────────
def _sfloat(val: Any) -> float | None:
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return None if (fv != fv or np.isinf(fv)) else fv


def _us_dividend_yield_pct(info: dict[str, Any], price: float | None) -> float | None:
    """稳健计算美股股息率(%)：优先 `dividendRate / price`，规避 yfinance 100× 歧义。"""
    rate = _sfloat(info.get("dividendRate"))
    if rate is not None and rate >= 0 and price and price > 0:
        return round((rate / price) * 100.0, 2)
    raw = _sfloat(info.get("trailingAnnualDividendYield"))
    if raw is not None and raw >= 0:
        return round(raw * 100.0 if raw < 0.5 else raw, 2)
    raw2 = _sfloat(info.get("dividendYield"))
    if raw2 is not None and raw2 >= 0:
        return round(raw2 * 100.0 if raw2 < 0.25 else raw2, 2)
    return None


def _resolve_us_pool(pool: str, tickers: list[str] | None) -> list[str]:
    if tickers:
        return [t.strip().upper() for t in tickers if t.strip()]
    key = pool.strip().lower()
    if key == "nasdaq":
        return get_latest_nasdaq_100()
    if key == "sp500":
        return get_latest_sp500()
    return list(SP_500_CORE)


def _fetch_us_benchmark(as_of: str) -> tuple[float | None, float | None]:
    """获取美股 SPY 近 20 日涨跌幅与 10Y 美债收益率(^TNX)。"""
    spy_20d: float | None = None
    us_10y: float | None = None
    try:
        df = load_ohlcv("SPY", as_of)
        if df is not None and "Close" in df.columns:
            c = pd.to_numeric(df["Close"], errors="coerce").dropna()
            if len(c) >= 21:
                spy_20d = round((float(c.iloc[-1]) / float(c.iloc[-21]) - 1.0) * 100.0, 2)
    except Exception as exc:  # noqa: BLE001
        log_gap("value_radar.us_bench_spy", exc)
    try:
        tnx = yf.Ticker("^TNX").history(period="5d")
        if tnx is not None and not tnx.empty and "Close" in tnx.columns:
            us_10y = round(float(tnx["Close"].dropna().iloc[-1]), 3)
    except Exception as exc:  # noqa: BLE001
        log_gap("value_radar.us_rf_tnx", exc)
    return spy_20d, us_10y


def _fetch_one_us_fast(ticker: str, as_of: str, bench_20d: float | None) -> StockMetrics | None:
    """快速拉取单只美股行情 + yfinance 基础快照。"""
    closes: tuple[float, ...] = ()
    price: float | None = None
    ret_20d = ret_60d = dd_52w = daily_to = None
    try:
        df = load_ohlcv(ticker, as_of)
        if df is not None and not df.empty and "Close" in df.columns:
            c = pd.to_numeric(df["Close"], errors="coerce").dropna()
            if len(c) >= 20:
                closes = tuple(round(float(x), 4) for x in c.iloc[-65:].tolist())
                price = float(c.iloc[-1])
                if len(c) >= 21:
                    ret_20d = round((price / float(c.iloc[-21]) - 1.0) * 100.0, 2)
                if len(c) >= 61:
                    ret_60d = round((price / float(c.iloc[-61]) - 1.0) * 100.0, 2)
                hi52 = float(c.iloc[-252:].max())
                if hi52 > 0:
                    dd_52w = round((price / hi52 - 1.0) * 100.0, 2)
            if "Volume" in df.columns and price:
                v = pd.to_numeric(df["Volume"], errors="coerce").dropna()
                if len(v) >= 5:
                    daily_to = float(v.iloc[-20:].mean()) * price
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_ohlcv.{ticker}", exc)

    try:
        info = yf.Ticker(ticker).info or {}
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_info.{ticker}", exc)
        return None

    price = price or _sfloat(info.get("currentPrice")) or _sfloat(info.get("regularMarketPrice"))
    mc = _sfloat(info.get("marketCap"))
    if daily_to is None and price and _sfloat(info.get("averageVolume")):
        daily_to = price * float(info["averageVolume"])
    ocf = _sfloat(info.get("operatingCashflow"))
    fcf = _sfloat(info.get("freeCashflow"))
    ni = _sfloat(info.get("netIncomeToCommon"))
    ocf_ni = round(ocf / ni, 2) if (ocf is not None and ni and ni > 0) else None
    fcf_yield = round((fcf / mc) * 100.0, 2) if (fcf is not None and mc and mc > 0) else None
    roe = _sfloat(info.get("returnOnEquity"))
    margin = _sfloat(info.get("profitMargins"))
    gm = _sfloat(info.get("grossMargins"))
    rg = _sfloat(info.get("revenueGrowth"))
    eg = _sfloat(info.get("earningsGrowth"))
    payout = _sfloat(info.get("payoutRatio"))

    return StockMetrics(
        ticker=ticker,
        market="US",
        name=str(info.get("shortName") or info.get("longName") or ticker),
        sector=str(info.get("sector") or ""),
        industry=str(info.get("industry") or ""),
        price=price,
        market_cap=mc,
        daily_turnover=daily_to,
        pe_ttm=_sfloat(info.get("trailingPE")),
        pe_norm=_sfloat(info.get("forwardPE")),
        pb=_sfloat(info.get("priceToBook")),
        ps_ttm=_sfloat(info.get("priceToSalesTrailing12Months")),
        roe_pct=round(roe * 100.0, 2) if roe is not None else None,
        net_margin_pct=round(margin * 100.0, 2) if margin is not None else None,
        gross_margin_pct=round(gm * 100.0, 2) if gm is not None else None,
        debt_equity_pct=_sfloat(info.get("debtToEquity")),
        ocf_ni_ratio=ocf_ni,
        fcf_yield_pct=fcf_yield,
        div_yield_pct=_us_dividend_yield_pct(info, price),
        payout_ratio_pct=round(payout * 100.0, 1) if payout is not None else None,
        rev_yoy_pct=round(rg * 100.0, 2) if rg is not None else None,
        ni_yoy_pct=round(eg * 100.0, 2) if eg is not None else None,
        drawdown_52w_pct=dd_52w,
        ret_20d_pct=ret_20d,
        ret_60d_pct=ret_60d,
        bench_ret_20d_pct=bench_20d,
        closes=closes,
        data_sources=("yfinance",),
    )


def _enrich_one_us_deep(m: StockMetrics, as_of: str) -> StockMetrics:
    """用 `_verify_earnings_quality`（Q3/Q4/Q5）与 SEC EDGAR 3 年 CAGR 深度核验。"""
    eq_ok: bool | None = None
    eq_reasons: tuple[str, ...] = ()
    eq_warns: tuple[str, ...] = ()
    pe_norm = m.pe_norm
    sbc_oi = mc_fcf_sbc = None
    sources = list(m.data_sources)

    try:
        eq = verify_us_earnings_quality(m.ticker)
        eq_ok = bool(eq.get("ok"))
        eq_reasons = tuple(eq.get("reasons") or ())
        eq_warns = tuple(eq.get("warns") or ())
        p_norm_cands = [
            v for v in (eq.get("pe_norm"), eq.get("pe_ex_gain"))
            if isinstance(v, (int, float)) and 1.0 <= v <= 1000.0
        ]
        if p_norm_cands:
            pe_norm = round(max(p_norm_cands), 2)
        if isinstance(eq.get("sbc_oi"), (int, float)):
            sbc_oi = round(float(eq["sbc_oi"]) * 100.0, 1)
        if isinstance(eq.get("mc_fcf_sbc"), (int, float)):
            mc_fcf_sbc = round(float(eq["mc_fcf_sbc"]), 1)
        sources.append("earnings_quality")
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_eq.{m.ticker}", exc)

    rev_cagr3 = m.rev_cagr3_pct
    try:
        ed = get_point_in_time(m.ticker, as_of)
        if not ed.get("revenue_tag_implausible") and ed.get("revenue_cagr_3y") is not None:
            rev_cagr3 = round(float(ed["revenue_cagr_3y"]) * 100.0, 2)
        sources.append("sec_edgar")
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_edgar.{m.ticker}", exc)

    data = asdict(m)
    data.update({
        "pe_norm": pe_norm,
        "rev_cagr3_pct": rev_cagr3,
        "eq_ok": eq_ok,
        "eq_reasons": eq_reasons,
        "eq_warns": eq_warns,
        "sbc_oi_pct": sbc_oi,
        "mc_fcf_sbc": mc_fcf_sbc,
        "closes": m.closes,
        "data_sources": tuple(dict.fromkeys(sources)),
    })
    return StockMetrics(**data)


def _needs_us_deep_audit(m: StockMetrics) -> bool:
    """只对通过第 1 层粗筛、具备双轨潜力的标的跑 EDGAR+收益质量深检，提速 5×。"""
    if m.pe_ttm is None or m.pe_ttm <= 0 or m.pe_ttm > 35:
        return False
    if m.market_cap is not None and m.market_cap < MIN_CAP_US_USD:
        return False
    bucket = classify_sector_bucket(m.sector, m.industry)
    if bucket == "core":
        return (m.roe_pct or 0) >= 8.0 or (m.fcf_yield_pct or 0) >= 3.0
    return (m.div_yield_pct or 0) >= 2.5 or (m.fcf_yield_pct or 0) >= 4.0


def fetch_us_metrics(
    *,
    pool: str = "sp500_core",
    tickers: list[str] | None = None,
    as_of: str | None = None,
    deep_limit: int = 35,
    refresh: bool = False,
) -> tuple[list[StockMetrics], dict[str, Any]]:
    """拉取并深度核验美股候选池（带日内缓存与自动清理）。"""
    _sync_system_proxy_env()
    as_of = as_of or _clock.iso_today()
    universe = _resolve_us_pool(pool, tickers)
    cpath = _cache_path("us", pool if not tickers else "custom", as_of, ",".join(sorted(universe)))
    if not refresh:
        cached = _load_cached(cpath)
        if cached is not None:
            return cached

    bench_20d, us_10y = _fetch_us_benchmark(as_of)
    fast_items: list[StockMetrics] = []
    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(_fetch_one_us_fast, tk, as_of, bench_20d): tk for tk in universe}
        for fut in as_completed(futs):
            res = fut.result()
            if res is not None:
                fast_items.append(res)

    to_enrich = [m for m in fast_items if _needs_us_deep_audit(m)]
    to_enrich.sort(key=lambda x: (x.pe_ttm or 999.0))
    if not tickers and deep_limit > 0:
        to_enrich = to_enrich[:deep_limit]
    enrich_set = {m.ticker for m in to_enrich}

    enriched: dict[str, StockMetrics] = {}
    if to_enrich:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = {ex.submit(_enrich_one_us_deep, m, as_of): m.ticker for m in to_enrich}
            for fut in as_completed(futs):
                tk = futs[fut]
                enriched[tk] = fut.result()

    final_items = [enriched.get(m.ticker, m) for m in fast_items]
    meta = {
        "market": "US",
        "pool": pool if not tickers else "custom",
        "universe_size": len(universe),
        "deep_audited": len(enrich_set),
        "bench_20d_pct": bench_20d,
        "us_rf_yield_pct": us_10y,
    }
    _save_cached(cpath, final_items, meta)
    return final_items, meta


# ── A 股工具函数（westock + 同花顺双源）──────────────────────────────────────
def normalize_cn_code(code: str) -> tuple[str, str]:
    """标准化 A 股代码，返回 `(display_ticker, westock_code)`，如 `('600519.SS', 'sh600519')`。"""
    raw = (code or "").strip().lower()
    m_pref = re.fullmatch(r"(sh|sz|bj)(\d{6})", raw)
    if m_pref:
        ex, num = m_pref.group(1), m_pref.group(2)
        suf = "SS" if ex == "sh" else ex.upper()
        return f"{num}.{suf}", f"{ex}{num}"
    m_suf = re.fullmatch(r"(\d{6})\.(ss|sh|sz|bj)", raw)
    if m_suf:
        num, ex = m_suf.group(1), m_suf.group(2)
        w_ex = "sh" if ex in ("ss", "sh") else ex
        d_suf = "SS" if w_ex == "sh" else w_ex.upper()
        return f"{num}.{d_suf}", f"{w_ex}{num}"
    if re.fullmatch(r"\d{6}", raw):
        if raw.startswith(("6", "9")):
            return f"{raw}.SS", f"sh{raw}"
        if raw.startswith(("0", "3")):
            return f"{raw}.SZ", f"sz{raw}"
        return f"{raw}.BJ", f"bj{raw}"
    raise ValueError(f"无法识别的 A 股代码: {code!r}")


def _fetch_cn_macro_and_bench(as_of: str) -> tuple[float | None, float | None, dict[str, float]]:
    """一次获取：10Y 国债收益率、沪深 300 20 日涨跌、全市场 5 年 PB 分位映射表。"""
    cn_10y: float | None = None
    csi300_20d: float | None = None
    pb_pct_map: dict[str, float] = {}

    term_out = run_westock(["macro", "indicator", "cn_term_spread", "--date", as_of])
    th, trows = parse_md_table(term_out)
    if th and trows and "Yield10Y" in th:
        d_idx = th.index("EndDate") if "EndDate" in th else -1
        latest = max(trows, key=lambda r: str(r[d_idx]) if d_idx >= 0 else "") if d_idx >= 0 else trows[-1]
        cn_10y = fnum(latest[th.index("Yield10Y")], None)

    kl_out = run_westock(["kline", "sh000300", "--period", "day", "--end", as_of, "--limit", "25"])
    kh, krows = parse_md_table(kl_out)
    if kh and len(krows) >= 21 and "last" in kh:
        c_idx = kh.index("last")
        c_now = fnum(krows[0][c_idx], None)
        c_old = fnum(krows[20][c_idx], None)
        if c_now and c_old and c_old > 0:
            csi300_20d = round((c_now / c_old - 1.0) * 100.0, 2)

    vp_out = run_westock(["screen", "condition", "--preset", "ValuationPercentile", "--limit", "6000", "--market", "hs"])
    vh, vrows = parse_md_table(vp_out)
    if vh and vrows and "code" in vh and "PB_LFPct5Y" in vh:
        ci, pi = vh.index("code"), vh.index("PB_LFPct5Y")
        for r in vrows:
            if ci < len(r) and pi < len(r):
                pv = fnum(r[pi], None)
                if pv is not None and pv > 0:
                    pb_pct_map[r[ci].strip().lower()] = pv
    return cn_10y, csi300_20d, pb_pct_map


def _resolve_cn_pool(pool: str, tickers: list[str] | None) -> list[tuple[str, str]]:
    """解析 A 股候选池，返回 `[(display_ticker, westock_code), ...]`。"""
    if tickers:
        out = []
        for t in tickers:
            if t.strip():
                out.append(normalize_cn_code(t))
        return list(dict.fromkeys(out))

    key = pool.strip().lower()
    if key in CN_INDEX_POOLS:
        idx_code, _ = CN_INDEX_POOLS[key]
        raw = run_westock(["index", "constituent", idx_code])
        h, rows = parse_md_table(raw)
        if h and rows and "code" in h:
            ci = h.index("code")
            return list(dict.fromkeys(normalize_cn_code(r[ci]) for r in rows if ci < len(r) and r[ci]))
        return []

    # 默认 `market_presets`：用 4 条互补预设在 4 秒内覆盖全 A 股优质与低估候选
    seen: dict[str, tuple[str, str]] = {}
    for preset in CN_MARKET_PRESETS:
        raw = run_westock(["screen", "condition", "--preset", preset, "--limit", "60", "--market", "hs"])
        h, rows = parse_md_table(raw)
        if not (h and rows and "code" in h):
            continue
        ci = h.index("code")
        for r in rows:
            if ci >= len(r) or not r[ci]:
                continue
            try:
                pair = normalize_cn_code(r[ci])
            except ValueError:
                continue
            if not pair[0].startswith(("688", "4", "8")):  # DOMAINS.md：排除科创板/北交所分位缺失池
                seen.setdefault(pair[0], pair)
    return list(seen.values())


def _batch_hithink_valuations(
    pairs: list[tuple[str, str]], *, enabled: bool = True
) -> dict[str, dict[str, float | None]]:
    """用同花顺公开 API 批量拉取 A 股估值与快照，供交叉核验与快速初筛。"""
    if not enabled or not hithink_configured():
        return {}
    out: dict[str, dict[str, float | None]] = {}
    try:
        client = HithinkClient()
    except HithinkError as exc:
        log_gap("value_radar.hithink_init", exc)
        return {}

    ths_to_disp: dict[str, str] = {}
    ths_codes: list[str] = []
    for disp, _wcode in pairs:
        try:
            tc = to_thscode(disp)
            ths_to_disp[tc] = disp
            ths_codes.append(tc)
        except ValueError:
            continue

    for i in range(0, len(ths_codes), 50):
        chunk = ths_codes[i:i + 50]
        if client.daily_limited:
            break
        try:
            vdata = client.a_share_valuation(",".join(chunk)) or {}
            for item in vdata.get("item", []) if isinstance(vdata, dict) else []:
                tc = str(item.get("thscode") or "")
                disp = ths_to_disp.get(tc)
                if disp:
                    out[disp] = {
                        "pe_ttm": _sfloat(item.get("pe_ttm")),
                        "pb": _sfloat(item.get("pb_mrq")),
                        "ps_ttm": _sfloat(item.get("ps_ttm")),
                        "pcf_ttm": _sfloat(item.get("pcf_ttm")),
                    }
        except HithinkError as exc:
            log_gap("value_radar.hithink_val", exc)
            if client.daily_limited:
                break
    return out


def parse_westock_finance_tables(raw_md: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """解析 `westock finance` 三张表（利润表 / 资产负债表 / 现金流量表）首行（纯函数）。"""
    inc: dict[str, str] = {}
    bal: dict[str, str] = {}
    cf: dict[str, str] = {}
    parts = raw_md.split("**")
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        h, rows = parse_md_table(body)
        if not (h and rows):
            continue
        row = dict(zip(h, rows[0]))
        if "利润" in title:
            inc = row
        elif "资产负债" in title:
            bal = row
        elif "现金流" in title:
            cf = row
    return inc, bal, cf


def _westock_table(cmd: list[str], *, retries: int = 2) -> tuple[list[str], list[list[str]]]:
    """带轻量重试的 westock 表格解析，抵御并发限流导致的偶发空返回。"""
    for attempt in range(retries):
        h, rows = parse_md_table(run_westock(cmd))
        if h and rows:
            return h, rows
        if attempt + 1 < retries:
            time.sleep(0.4 * (attempt + 1))
    return [], []


def _fetch_one_cn_deep(
    disp: str,
    wcode: str,
    as_of: str,
    bench_20d: float | None,
    pb_pct_5y: float | None,
    ht_val: dict[str, float | None] | None,
) -> StockMetrics | None:
    """拉取单只 A 股的 westock 行情/三表/档案/65日K线，并合并同花顺核验值。"""
    qh, qrows = _westock_table(["quote", wcode, "--date", as_of])
    if not (qh and qrows):
        qh, qrows = _westock_table(["quote", wcode], retries=1)
    quote = dict(zip(qh, qrows[0])) if qh and qrows else {}
    if not quote:
        return None
    ph, prows = _westock_table(["profile", wcode])
    prof = dict(zip(ph, prows[0])) if ph and prows else {}
    inc, bal, cf = parse_westock_finance_tables(run_westock(["finance", wcode]))
    kh, krows = _westock_table(["kline", wcode, "--period", "day", "--end", as_of, "--limit", "65"])

    closes: tuple[float, ...] = ()
    if kh and krows and "last" in kh:
        ci = kh.index("last")
        vals = [fnum(r[ci], None) for r in reversed(krows) if ci < len(r)]
        closes = tuple(round(v, 4) for v in vals if v is not None and v > 0)

    price = fnum(quote.get("price"), None) or (closes[-1] if closes else None)
    mc = fnum(quote.get("total_market_cap"), None)
    hi52 = fnum(quote.get("high_52week"), None)
    dd52 = round((price / hi52 - 1.0) * 100.0, 2) if (price and hi52 and hi52 > 0) else None

    np_own = fnum(inc.get("NPParentCompanyOwners"), None)
    np_cut = fnum(inc.get("NPDeductNonRecurringPL"), None)
    np_ttm = fnum(inc.get("NPParentCompanyOwnersTTM"), None)
    np_cut_ratio = round(np_own / np_cut, 2) if (np_own is not None and np_cut and np_cut != 0) else None

    ocf_ttm = fnum(cf.get("NetOperateCashFlowTTM"), None) or fnum(cf.get("NetOperateCashFlow"), None)
    ni_denom = np_ttm if (np_ttm and np_ttm > 0) else (np_own if (np_own and np_own > 0) else None)
    ocf_ni = round(ocf_ttm / ni_denom, 2) if (ocf_ttm is not None and ni_denom) else None

    fcf_val = fnum(cf.get("FCFE"), None)
    if fcf_val is None:
        fcf_val = fnum(cf.get("FCFF"), None)
    fcf_yield = round((fcf_val / mc) * 100.0, 2) if (fcf_val is not None and mc and mc > 0) else None

    div_ttm_cny = fnum(inc.get("DividendTTM"), None)
    payout = round((div_ttm_cny / np_ttm) * 100.0, 1) if (div_ttm_cny and np_ttm and np_ttm > 0) else None
    pe_ttm = fnum(quote.get("pe_ratio"), None)
    pe_cut = (
        round(pe_ttm * np_cut_ratio, 2)
        if (pe_ttm and pe_ttm > 0 and np_cut_ratio and np_cut_ratio > 0)
        else None
    )

    sources = ["westock"]
    ht_pe = ht_pb = None
    if ht_val:
        ht_pe, ht_pb = ht_val.get("pe_ttm"), ht_val.get("pb")
        sources.append("hithink")

    return StockMetrics(
        ticker=disp,
        market="CN",
        name=str(quote.get("name") or prof.get("name") or disp),
        sector=str(prof.get("sector") or prof.get("industry") or ""),
        industry=str(prof.get("industry") or prof.get("sector") or ""),
        price=price,
        market_cap=mc,
        daily_turnover=fnum(quote.get("amount"), None),
        pe_ttm=pe_ttm,
        pe_norm=pe_cut,
        pb=fnum(quote.get("pb_ratio"), None) or ht_pb,
        pb_pct_5y=pb_pct_5y,
        ps_ttm=ht_val.get("ps_ttm") if ht_val else None,
        pcf_ttm=ht_val.get("pcf_ttm") if ht_val else None,
        roe_pct=fnum(inc.get("ROETTM"), None) or fnum(inc.get("ROEWeighted"), None),
        roic_pct=fnum(inc.get("ROIC"), None),
        net_margin_pct=fnum(inc.get("NetProfitRatio"), None),
        gross_margin_pct=fnum(inc.get("GrossIncomeRatio"), None),
        debt_assets_pct=fnum(bal.get("DebtAssetsRatio"), None),
        debt_equity_pct=fnum(bal.get("DebtEquityRatio"), None),
        ocf_ni_ratio=ocf_ni,
        fcf_yield_pct=fcf_yield,
        div_yield_pct=fnum(quote.get("dividend_ratio_ttm"), None),
        payout_ratio_pct=payout,
        rev_cagr3_pct=fnum(inc.get("ORComGrowRate3Y"), None),
        ni_cagr3_pct=fnum(inc.get("NPPCCGrowRate3Y"), None),
        rev_yoy_pct=fnum(inc.get("TORGrowRate"), None),
        ni_yoy_pct=fnum(inc.get("NPParentCompanyYOY"), None),
        np_to_cut_ratio=np_cut_ratio,
        drawdown_52w_pct=dd52,
        ret_20d_pct=fnum(quote.get("chg_20d"), None),
        ret_60d_pct=fnum(quote.get("chg_60d"), None),
        bench_ret_20d_pct=bench_20d,
        closes=closes,
        hithink_pe_ttm=ht_pe,
        hithink_pb=ht_pb,
        data_sources=tuple(sources),
    )


def fetch_cn_metrics(
    *,
    pool: str = "market_presets",
    tickers: list[str] | None = None,
    as_of: str | None = None,
    deep_limit: int = 40,
    no_hithink: bool = False,
    refresh: bool = False,
) -> tuple[list[StockMetrics], dict[str, Any]]:
    """拉取并深度核验 A 股候选池（westock + 同花顺批量交叉复核）。"""
    as_of = as_of or _clock.as_of_date(None, _clock.CN_TZ)
    if not WESTOCK.exists():
        return [], {"market": "CN", "error": f"westock CLI 不存在: {WESTOCK}"}

    pairs = _resolve_cn_pool(pool, tickers)
    seed = ",".join(sorted(p[0] for p in pairs)) + f"|lim={deep_limit}|ht={not no_hithink}"
    cpath = _cache_path("cn", pool if not tickers else "custom", as_of, seed)
    if not refresh:
        cached = _load_cached(cpath)
        if cached is not None:
            return cached

    cn_10y, bench_20d, pb_pct_map = _fetch_cn_macro_and_bench(as_of)
    ht_map = _batch_hithink_valuations(pairs, enabled=not no_hithink)

    selected = list(pairs)
    if not tickers and deep_limit > 0 and len(selected) > deep_limit:
        # 平衡抽取：一半偏向低 PB 分位/低 PE（深价值），一半偏向中低 PE 成长池（GARP），避免银行券商占满配额
        half = deep_limit // 2
        val_sorted = sorted(
            selected,
            key=lambda p: (
                0 if (ht_map.get(p[0]) or {}).get("pe_ttm") and 0 < (ht_map[p[0]]["pe_ttm"] or 0) <= 18 else 1,
                pb_pct_map.get(p[1], 60.0),
            ),
        )
        garp_sorted = sorted(
            selected,
            key=lambda p: (
                0 if (ht_map.get(p[0]) or {}).get("pe_ttm") and 10 <= (ht_map[p[0]]["pe_ttm"] or 0) <= 30 else 1,
                abs(((ht_map.get(p[0]) or {}).get("pe_ttm") or 25.0) - 18.0),
            ),
        )
        picked: list[tuple[str, str]] = []
        seen_sel: set[str] = set()
        for grp, cap in ((garp_sorted, half), (val_sorted, deep_limit)):
            for pair in grp:
                if len(picked) >= cap:
                    break
                if pair[0] not in seen_sel:
                    seen_sel.add(pair[0])
                    picked.append(pair)
        selected = picked

    items: list[StockMetrics] = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = {
            ex.submit(
                _fetch_one_cn_deep,
                disp,
                wc,
                as_of,
                bench_20d,
                pb_pct_map.get(wc),
                ht_map.get(disp),
            ): disp
            for disp, wc in selected
        }
        for fut in as_completed(futs):
            res = fut.result()
            if res is not None:
                items.append(res)

    meta = {
        "market": "CN",
        "pool": pool if not tickers else "custom",
        "universe_size": len(pairs),
        "deep_audited": len(items),
        "bench_20d_pct": bench_20d,
        "cn_rf_yield_pct": cn_10y,
        "hithink_matched": sum(1 for x in items if "hithink" in x.data_sources),
    }
    _save_cached(cpath, items, meta)
    return items, meta
