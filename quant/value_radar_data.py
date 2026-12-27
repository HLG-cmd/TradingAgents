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

from quant.edgar_fundamentals import (
    _annual_chain as _edgar_annual_chain,
    _annual_growth_n as _edgar_annual_growth_n,
    _latest_instant as _edgar_latest_instant,
    cumulative_split_factor as _edgar_split_factor,
    fetch_facts as _edgar_fetch_facts,
    get_point_in_time,
)
from quant.stock_pools import (
    SP_500_CORE,
    get_latest_nasdaq_100,
    get_latest_sp500,
    get_latest_sp1500,
)
from quant.value_radar_core import (
    CYCLICAL_PEAK_PB_PCT,
    CYCLICAL_PEAK_PE,
    GARP_MAX_PE,
    MIN_CAP_CN_CNY,
    MIN_CAP_US_USD,
    MIN_TURNOVER_CN_CNY,
    REIT_MIN_DIV_PCT,
    VALUE_MAX_PE_CORE,
    VALUE_MAX_PE_FIN,
    VALUE_MIN_DIV_PCT,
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
RADAR_CACHE_SCHEMA = 5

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
# 当 westock screen/index 遇夜间维护（code=1620053001）且本地尚无池缓存时的 A50 核心兜底池
CN_CORE_FALLBACK: tuple[str, ...] = (
    "600519", "000858", "000568", "600809", "600887",
    "600036", "601398", "601939", "601288", "601166", "000001", "601318", "601601",
    "000333", "000651", "600690", "600900", "601985", "600025", "600941", "601728",
    "601857", "600028", "601088", "601225", "601899", "600309", "600585", "601006",
    "601919", "601668", "601390", "600031", "002594", "600104", "600660", "300750",
    "600276", "300760", "000538", "600436", "002415", "002475", "601138", "002371",
    "603288", "600009", "601888", "000625", "600019",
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


def _load_cached_with_schema(
    path: Path, valid_schemas: set[int]
) -> tuple[list[StockMetrics], dict[str, Any], int] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        sch = raw.get("schema")
        if sch not in valid_schemas:
            return None
        items = []
        for row in raw.get("items", []):
            row = dict(row)
            row["closes"] = tuple(row.get("closes") or ())
            row["eq_reasons"] = tuple(row.get("eq_reasons") or ())
            row["eq_warns"] = tuple(row.get("eq_warns") or ())
            row["data_sources"] = tuple(row.get("data_sources") or ())
            items.append(StockMetrics(**row))
        return items, dict(raw.get("meta") or {}), int(sch)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log_gap("value_radar.cache_load", exc)
        return None


def _load_cached(path: Path) -> tuple[list[StockMetrics], dict[str, Any]] | None:
    res = _load_cached_with_schema(path, {RADAR_CACHE_SCHEMA})
    return (res[0], res[1]) if res is not None else None


def _save_cached(path: Path, items: list[StockMetrics], meta: dict[str, Any]) -> None:
    if not items:
        return  # 严禁缓存空结果，防止瞬时断网/代理异常污染当日缓存
    univ = max(int(meta.get("universe_size") or len(items)), 1)
    fail_cnt = int(meta.get("failed_count") or 0)
    if fail_cnt / univ > 0.20:
        # 失败率超 20% 拒绝落盘缓存，防止瞬时限流/接口故障把残缺状态固化一整天
        log_gap("value_radar.cache_skip_high_failure", RuntimeError(f"失败率过高({fail_cnt}/{univ})，不固化残缺缓存"))
        return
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
    if key == "sp1500":
        return get_latest_sp1500()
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


def _extract_date_closes(df: pd.DataFrame) -> list[tuple[str, float]]:
    """从 OHLCV 表提取 `(YYYY-MM-DD, close)` 序列（旧→新，最多近 5 年 1260 根）。"""
    if df is None or df.empty or "Close" not in df.columns:
        return []
    sub = df.tail(1260)
    dates = sub["Date"].astype(str).str.slice(0, 10).tolist() if "Date" in sub.columns else [str(i)[:10] for i in sub.index]
    closes = pd.to_numeric(sub["Close"], errors="coerce").tolist()
    return [
        (d, float(c))
        for d, c in zip(dates, closes)
        if d and len(d) == 10 and c == c and c > 0
    ]


def _compute_us_pb_pct_5y(
    ticker: str,
    as_of: str,
    date_closes: list[tuple[str, float]],
    facts: dict[str, Any],
) -> float | None:
    """用 SEC EDGAR 时点净资产/股本 + 拆股复权因子计算美股真实 5 年 PB 分位（零额外 SEC 请求）。"""
    if len(date_closes) < 200 or not facts:
        return None
    step = max(1, len(date_closes) // 20)
    samples = date_closes[::step]
    if samples[-1] != date_closes[-1]:
        samples.append(date_closes[-1])

    def _pb_on(d_str: str, close_px: float) -> float | None:
        eq_rec, _ = _edgar_latest_instant(facts, "equity", d_str, unit="USD")
        sh_rec, _ = _edgar_latest_instant(facts, "shares", d_str, unit="shares")
        if not eq_rec or not sh_rec:
            return None
        eq_v, sh_v = _sfloat(eq_rec.get("val")), _sfloat(sh_rec.get("val"))
        if not (eq_v and eq_v > 0 and sh_v and sh_v > 0):
            return None
        split_f = _edgar_split_factor(ticker, d_str)
        pb_val = (close_px * sh_v * split_f) / eq_v
        return pb_val if 0 < pb_val < 200 else None

    hist_pbs: list[float] = []
    for d_str, px in samples:
        v = _pb_on(d_str, px)
        if v is not None:
            hist_pbs.append(v)
    cur_pb = _pb_on(as_of, date_closes[-1][1])
    if cur_pb is None or len(hist_pbs) < 8:
        return None
    return round(sum(1 for x in hist_pbs if x <= cur_pb) / len(hist_pbs) * 100.0, 1)


def _compute_us_roe_med_5y(as_of: str, facts: dict[str, Any]) -> float | None:
    """用 EDGAR 连续年度净利与同期净资产计算美股 5 年 ROE 中位数（%），用于识别单期盈利顶点。"""
    if not facts:
        return None
    _tag, by_end, chain = _edgar_annual_chain(facts, "net_income", as_of, 5)
    if len(chain) < 3:
        return None
    roes: list[float] = []
    for end_d in chain[:5]:
        ni_v = _sfloat((by_end.get(end_d) or {}).get("val"))
        eq_rec, _ = _edgar_latest_instant(facts, "equity", end_d, unit="USD")
        eq_v = _sfloat((eq_rec or {}).get("val"))
        if ni_v is not None and eq_v and eq_v > 0:
            r = (ni_v / eq_v) * 100.0
            if -100.0 < r < 300.0:
                roes.append(r)
    if len(roes) < 3:
        return None
    roes.sort()
    return round(roes[len(roes) // 2], 1)


def _fetch_us_info_with_retry(ticker: str) -> tuple[dict[str, Any] | None, str | None]:
    """拉取 yfinance `.info`（带 1 次轻量重试，避免瞬时限流静默丢行）。"""
    last_err = "yfinance.info返回空"
    for attempt in range(2):
        try:
            info = yf.Ticker(ticker).info or {}
            if info:
                return info, None
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {str(exc)[:60]}"
            log_gap(f"value_radar.us_info.{ticker}", exc)
        if attempt == 0:
            time.sleep(0.4)
    return None, last_err


def _fetch_one_us_fast(
    ticker: str, as_of: str, bench_20d: float | None
) -> tuple[StockMetrics | None, list[tuple[str, float]], str | None]:
    """快速拉取单只美股行情 + yfinance 基础快照（`pe_norm` 留空，严禁混入 Forward PE）。"""
    closes: tuple[float, ...] = ()
    date_closes: list[tuple[str, float]] = []
    price: float | None = None
    ret_20d = ret_60d = dd_52w = daily_to = None
    try:
        df = load_ohlcv(ticker, as_of)
        if df is not None and not df.empty and "Close" in df.columns:
            date_closes = _extract_date_closes(df)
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

    info, err = _fetch_us_info_with_retry(ticker)
    if not info:
        return None, date_closes, err or "基本面快照缺失"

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
        pe_norm=None,
        pe_fwd=_sfloat(info.get("forwardPE")),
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
        deep_audited=False,
        data_sources=("yfinance",),
    ), date_closes, None


def _enrich_one_us_deep(
    m: StockMetrics, as_of: str, date_closes: list[tuple[str, float]] | None = None
) -> StockMetrics:
    """用 `_verify_earnings_quality`（SEC/报表 FCF+OCF+Q3/Q4/Q5）与 EDGAR（3Y营收/净利CAGR+5Y PB/ROE中枢+ROIC）深度核验。"""
    eq_ok: bool | None = None
    eq_reasons: tuple[str, ...] = ()
    eq_warns: tuple[str, ...] = ()
    pe_norm: float | None = None
    sbc_oi = mc_fcf_sbc = None
    fcf_yield = m.fcf_yield_pct
    ocf_ni = m.ocf_ni_ratio
    roic_pct = m.roic_pct
    eq_oi: float | None = None
    eq_etr: float | None = None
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
        # 优先使用三表核验的 FCF / OCF 覆写失真严重的 yfinance.info['freeCashflow']（如 MSFT 差 21x）
        mc_ref = _sfloat(eq.get("mc")) or m.market_cap
        eq_fcf = _sfloat(eq.get("fcf"))
        eq_ocf = _sfloat(eq.get("ocf"))
        eq_ni = _sfloat(eq.get("ni"))
        if eq_fcf is not None and mc_ref and mc_ref > 0:
            fcf_yield = round((eq_fcf / mc_ref) * 100.0, 2)
        if eq_ocf is not None and eq_ni and eq_ni > 0:
            ocf_ni = round(eq_ocf / eq_ni, 2)
        eq_oi = _sfloat(eq.get("oi"))
        eq_etr = _sfloat(eq.get("med_etr"))
        if eq_etr is None:
            eq_etr = _sfloat(eq.get("etr"))
        sources.append("earnings_quality")
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_eq.{m.ticker}", exc)

    rev_cagr3 = m.rev_cagr3_pct
    ni_cagr3 = m.ni_cagr3_pct
    debt_assets = m.debt_assets_pct
    pb_pct_5y = m.pb_pct_5y
    roe_med_5y = m.roe_med_5y_pct
    try:
        facts = _edgar_fetch_facts(m.ticker)
        ed = get_point_in_time(m.ticker, as_of, facts=facts)
        if not ed.get("revenue_tag_implausible") and ed.get("revenue_cagr_3y") is not None:
            rev_cagr3 = round(float(ed["revenue_cagr_3y"]) * 100.0, 2)
        ni_cagr_raw, _ntag, _nlev = _edgar_annual_growth_n(facts, "net_income", as_of, 3)
        if ni_cagr_raw is not None:
            ni_cagr3 = round(float(ni_cagr_raw) * 100.0, 2)
        if debt_assets is None and ed.get("assets") and ed.get("liabilities") is not None:
            assets_v = float(ed["assets"])
            if assets_v > 0:
                debt_assets = round(float(ed["liabilities"]) / assets_v * 100.0, 1)
        if roic_pct is None and eq_oi and eq_oi > 0 and ed.get("equity") and float(ed["equity"]) > 0:
            eq_v = float(ed["equity"])
            liab_v = float(ed.get("liabilities") or 0.0)
            de_ratio = (m.debt_equity_pct / 100.0) if (m.debt_equity_pct is not None and m.debt_equity_pct >= 0) else None
            ic = eq_v * (1.0 + de_ratio) if de_ratio is not None else (eq_v + liab_v * 0.5)
            eff_tax = min(max(eq_etr if eq_etr is not None else 0.21, 0.0), 0.35)
            if ic > 0:
                roic_pct = round((eq_oi * (1.0 - eff_tax) / ic) * 100.0, 1)
        if pb_pct_5y is None and date_closes:
            pb_pct_5y = _compute_us_pb_pct_5y(m.ticker, as_of, date_closes, facts)
        if roe_med_5y is None:
            roe_med_5y = _compute_us_roe_med_5y(as_of, facts)
        sources.append("sec_edgar")
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_edgar.{m.ticker}", exc)

    data = asdict(m)
    data.update({
        "pe_norm": pe_norm,
        "pb_pct_5y": pb_pct_5y,
        "roe_med_5y_pct": roe_med_5y,
        "roic_pct": roic_pct,
        "debt_assets_pct": debt_assets,
        "ocf_ni_ratio": ocf_ni,
        "fcf_yield_pct": fcf_yield,
        "rev_cagr3_pct": rev_cagr3,
        "ni_cagr3_pct": ni_cagr3,
        "eq_ok": eq_ok,
        "eq_reasons": eq_reasons,
        "eq_warns": eq_warns,
        "sbc_oi_pct": sbc_oi,
        "mc_fcf_sbc": mc_fcf_sbc,
        "deep_audited": eq_ok is not None,
        "closes": m.closes,
        "data_sources": tuple(dict.fromkeys(sources)),
    })
    return StockMetrics(**data)


def _bucket_max_pe(bucket: str) -> float | None:
    """各赛道数学无损 PE 上限（`effective_pe = max(pe_ttm, pe_norm) >= pe_ttm`，超上限必落选）。"""
    if bucket == "reit":
        return None
    if bucket == "financial":
        return VALUE_MAX_PE_FIN
    if bucket == "cyclical":
        return VALUE_MAX_PE_CORE
    return GARP_MAX_PE


def _needs_us_deep_audit(m: StockMetrics) -> bool:
    """数学无损初筛：仅跳过必败于 Layer-1 或双轨硬上限的标的，确保零漏选且深检提速。"""
    bucket = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
    if m.market_cap is not None and m.market_cap < MIN_CAP_US_USD:
        return False
    if (m.pb is not None and m.pb <= 0) or (m.debt_equity_pct is not None and m.debt_equity_pct < 0):
        return False
    if bucket == "reit":
        return (m.div_yield_pct or 0.0) >= REIT_MIN_DIV_PCT
    max_pe = _bucket_max_pe(bucket)
    if m.pe_ttm is None or m.pe_ttm <= 0 or (max_pe is not None and m.pe_ttm > max_pe):
        return False
    if bucket == "financial":
        return (m.div_yield_pct or 0.0) >= VALUE_MIN_DIV_PCT
    return True


def fetch_us_metrics(
    *,
    pool: str = "sp500",
    tickers: list[str] | None = None,
    as_of: str | None = None,
    deep_limit: int = 0,
    refresh: bool = False,
) -> tuple[list[StockMetrics], dict[str, Any]]:
    """拉取并深度核验美股候选池（带日内缓存与自动清理；默认标普 500 全量且不截断深检）。"""
    _sync_system_proxy_env()
    as_of = as_of or _clock.iso_today()
    universe = _resolve_us_pool(pool, tickers)
    eff_lim = 0 if tickers else deep_limit
    seed = ",".join(sorted(universe)) + f"|lim={eff_lim}"
    cpath = _cache_path("us", pool if not tickers else "custom", as_of, seed)
    if not refresh:
        cached = _load_cached_with_schema(cpath, {RADAR_CACHE_SCHEMA, RADAR_CACHE_SCHEMA - 1})
        if cached is not None:
            c_items, c_meta, c_sch = cached
            if c_sch == RADAR_CACHE_SCHEMA:
                return c_items, c_meta
            upgraded = _enrich_statement_quality_batch(c_items, as_of)
            _save_cached(cpath, upgraded, c_meta)
            return upgraded, c_meta

    bench_20d, us_10y = _fetch_us_benchmark(as_of)
    fast_items: list[StockMetrics] = []
    dc_map: dict[str, list[tuple[str, float]]] = {}
    failed_records: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_fetch_one_us_fast, tk, as_of, bench_20d): tk for tk in universe}
        for done_n, fut in enumerate(as_completed(futs), start=1):
            tk = futs[fut]
            res, dcs, err = fut.result()
            if res is not None:
                fast_items.append(res)
                dc_map[tk] = dcs
            else:
                failed_records.append({"market": "US", "ticker": tk, "reason": err or "拉取失败"})
            if done_n % 100 == 0 or done_n == len(universe):
                print(f"  [美股快照] {done_n}/{len(universe)} (成功 {len(fast_items)} / 失败 {len(failed_records)})", flush=True)

    to_enrich = [m for m in fast_items if _needs_us_deep_audit(m)]
    to_enrich.sort(key=lambda x: (x.pe_ttm or 999.0))
    if not tickers and deep_limit > 0:
        to_enrich = to_enrich[:deep_limit]

    enriched: dict[str, StockMetrics] = {}
    if to_enrich:
        print(f"  [美股深检] 准备 EDGAR+收益质量核验 {len(to_enrich)} 只...", flush=True)
        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = {
                ex.submit(_enrich_one_us_deep, m, as_of, dc_map.get(m.ticker)): m.ticker
                for m in to_enrich
            }
            for done_d, fut in enumerate(as_completed(futs), start=1):
                tk = futs[fut]
                enriched[tk] = fut.result()
                if done_d % 50 == 0 or done_d == len(to_enrich):
                    print(f"  [美股深检] {done_d}/{len(to_enrich)}", flush=True)

    final_items = _enrich_statement_quality_batch([enriched.get(m.ticker, m) for m in fast_items], as_of, refresh=refresh)
    meta = {
        "market": "US",
        "pool": pool if not tickers else "custom",
        "universe_size": len(universe),
        "snapshot_count": len(final_items),
        "deep_audited": sum(1 for x in final_items if x.deep_audited),
        "pb_pct_5y_matched": sum(1 for x in final_items if x.pb_pct_5y is not None),
        "failed_count": len(failed_records),
        "failed_records": failed_records,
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
        if raw.startswith("92"):
            return f"{raw}.BJ", f"bj{raw}"
        if raw.startswith(("5", "6", "9")):
            return f"{raw}.SS", f"sh{raw}"
        if raw.startswith(("0", "1", "2", "3")):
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
    pb_cache_p = CACHE_DIR / "cn_pb_pct_5y.json"
    if vh and vrows and "code" in vh and "PB_LFPct5Y" in vh:
        ci, pi = vh.index("code"), vh.index("PB_LFPct5Y")
        for r in vrows:
            if ci < len(r) and pi < len(r):
                pv = fnum(r[pi], None)
                if pv is not None and pv > 0:
                    pb_pct_map[r[ci].strip().lower()] = pv
        if pb_pct_map:
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                pb_cache_p.write_text(json.dumps({"as_of": as_of, "map": pb_pct_map}), encoding="utf-8", newline="\n")
            except OSError as exc:
                log_gap("value_radar.cn_pb_cache_save", exc)
    elif pb_cache_p.is_file():
        try:
            raw_pb = json.loads(pb_cache_p.read_text(encoding="utf-8"))
            pb_pct_map = {str(k): float(v) for k, v in (raw_pb.get("map") or {}).items()}
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar.cn_pb_cache_load", exc)
    return cn_10y, csi300_20d, pb_pct_map


def _cn_pool_cache_path(pool: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-z0-9_-]", "", pool.lower()) or "custom"
    return CACHE_DIR / f"cn_pool_{safe}.json"


def _fetch_cn_index_members(idx_code: str) -> list[tuple[str, str]]:
    h, rows = _westock_table(["index", "constituent", idx_code], retries=2)
    if not (h and rows and "code" in h):
        return []
    ci = h.index("code")
    out: list[tuple[str, str]] = []
    for r in rows:
        if ci < len(r) and r[ci]:
            try:
                out.append(normalize_cn_code(r[ci]))
            except ValueError:
                continue
    return list(dict.fromkeys(out))


def _fetch_cn_preset_members(limit_per_preset: int = 80) -> list[tuple[str, str]]:
    seen: dict[str, tuple[str, str]] = {}
    for preset in CN_MARKET_PRESETS:
        h, rows = _westock_table(
            ["screen", "condition", "--preset", preset, "--limit", str(limit_per_preset), "--market", "hs"],
            retries=2,
        )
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
            if not pair[0].startswith(("688", "4", "8")):
                seen.setdefault(pair[0], pair)
    return list(seen.values())


def _resolve_cn_pool(pool: str, tickers: list[str] | None) -> tuple[list[tuple[str, str]], str | None]:
    """解析 A 股候选池，支持 `hs300_plus`（沪深300+四预设合并）/ `csi800` / `hs300` / `market_presets`。"""
    if tickers:
        out = [normalize_cn_code(t) for t in tickers if t.strip()]
        return list(dict.fromkeys(out)), None

    key = pool.strip().lower()
    live_pairs: list[tuple[str, str]] = []
    if key in CN_INDEX_POOLS:
        live_pairs = _fetch_cn_index_members(CN_INDEX_POOLS[key][0])
    elif key == "csi800":
        merged = {p[0]: p for p in (*_fetch_cn_index_members("sh000300"), *_fetch_cn_index_members("sh000905"))}
        live_pairs = list(merged.values())
    elif key == "hs300_plus":
        merged = {p[0]: p for p in (*_fetch_cn_index_members("sh000300"), *_fetch_cn_preset_members(80))}
        live_pairs = list(merged.values())
    else:
        live_pairs = _fetch_cn_preset_members(60)

    cp = _cn_pool_cache_path(key)
    if live_pairs:
        try:
            cp.write_text(json.dumps({"pairs": live_pairs}, ensure_ascii=False), encoding="utf-8", newline="\n")
        except OSError as exc:
            log_gap("value_radar.cn_pool_cache_save", exc)
        return live_pairs, None

    log_gap(f"value_radar.cn_pool_live.{key}", RuntimeError("westock 池解析无返回，启用降级兜底"))
    if cp.is_file():
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            cached_pairs = [(str(a), str(b)) for a, b in (raw.get("pairs") or [])]
            if cached_pairs:
                return cached_pairs, f"westock选股服务异常，使用本地缓存池({len(cached_pairs)}只)"
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar.cn_pool_cache_load", exc)

    fb = [normalize_cn_code(c) for c in CN_CORE_FALLBACK]
    return fb, f"westock选股服务异常且无池缓存，降级至A50核心兜底池({len(fb)}只)"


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
                    pe_v = _sfloat(item.get("pe_ttm"))
                    pb_v = _sfloat(item.get("pb_mrq"))
                    if pe_v is not None or pb_v is not None:
                        out[disp] = {
                            "pe_ttm": pe_v,
                            "pb": pb_v,
                            "ps_ttm": _sfloat(item.get("ps_ttm")),
                            "pcf_ttm": _sfloat(item.get("pcf_ttm")),
                        }
        except HithinkError as exc:
            log_gap("value_radar.hithink_val", exc)
            if client.daily_limited:
                break
    return out


def parse_westock_finance_tables(
    raw_md: str,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """解析 `westock finance` 三张表（利润表 / 资产负债表 / 现金流量表）最新一期首行（纯函数）。"""
    inc, bal, cf, _ = parse_westock_finance_with_history(raw_md)
    return inc, bal, cf


def parse_westock_finance_with_history(
    raw_md: str,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], float | None]:
    """解析 `westock finance [--limit 20]` 三表首行，并从多期利润表计算 5 年 ROE 中位数（纯函数）。"""
    inc: dict[str, str] = {}
    bal: dict[str, str] = {}
    cf: dict[str, str] = {}
    roe_hist: list[float] = []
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
            col = "ROETTM" if "ROETTM" in h else ("ROEWeighted" if "ROEWeighted" in h else None)
            if col:
                ci = h.index(col)
                for r in rows[:20]:
                    if ci < len(r):
                        rv = fnum(r[ci], None)
                        if rv is not None and -100.0 < rv < 300.0:
                            roe_hist.append(rv)
        elif "资产负债" in title:
            bal = row
        elif "现金流" in title:
            cf = row
    roe_med: float | None = None
    if len(roe_hist) >= 6:
        roe_hist.sort()
        roe_med = round(roe_hist[len(roe_hist) // 2], 1)
    return inc, bal, cf, roe_med


def _westock_table(cmd: list[str], *, retries: int = 2) -> tuple[list[str], list[list[str]]]:
    """带轻量重试的 westock 表格解析，抵御并发限流导致的偶发空返回。"""
    for attempt in range(retries):
        h, rows = parse_md_table(run_westock(cmd))
        if h and rows:
            return h, rows
        if attempt + 1 < retries:
            time.sleep(0.4 * (attempt + 1))
    return [], []


def _batch_westock_quotes(pairs: list[tuple[str, str]], as_of: str) -> dict[str, dict[str, str]]:
    """批量拉取全池 A 股行情快照（含节奏退避与缺失补拉，避开 westock 服务端 QPS 限流）。"""
    out: dict[str, dict[str, str]] = {}
    all_codes = [wc for _, wc in pairs]

    def _run_pass(codes: list[str], chunk_size: int, use_date: bool, pause_s: float) -> None:
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            cmd = ["quote", ",".join(chunk), "--date", as_of] if use_date else ["quote", ",".join(chunk)]
            h, rows = parse_md_table(run_westock(cmd))
            if h and rows and "code" in h:
                ci = h.index("code")
                for r in rows:
                    if ci < len(r) and r[ci]:
                        out[r[ci].strip().lower()] = dict(zip(h, r))
            if i + chunk_size < len(codes):
                time.sleep(pause_s)

    _run_pass(all_codes, chunk_size=25, use_date=True, pause_s=0.9)
    for rnd, (csz, use_dt, wait_s) in enumerate(((15, True, 1.5), (10, False, 2.0)), start=1):
        missing = [wc for wc in all_codes if wc not in out]
        if not missing:
            break
        time.sleep(wait_s)
        _run_pass(missing, chunk_size=csz, use_date=use_dt, pause_s=1.0 + 0.2 * rnd)
    # 少量剩余失败项走逐票兜底，避免整批漏掉茅台/神华/长电等权重蓝筹
    still_missing = [wc for wc in all_codes if wc not in out]
    for wc in still_missing[:20]:
        time.sleep(0.5)
        h, rows = parse_md_table(run_westock(["quote", wc]))
        if h and rows:
            rec = dict(zip(h, rows[0]))
            out[wc] = rec
    return out


def _batch_westock_profiles(pairs: list[tuple[str, str]]) -> dict[str, dict[str, str]]:
    """批量拉取全池 A 股行业档案（带单文件静态缓存 `cn_profiles.json` + 限流退避补拉）。"""
    cache_p = CACHE_DIR / "cn_profiles.json"
    cached: dict[str, dict[str, str]] = {}
    if cache_p.is_file():
        try:
            raw = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cached = {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar.cn_profiles_load", exc)

    out: dict[str, dict[str, str]] = {wc: cached[wc] for _, wc in pairs if wc in cached}
    to_fetch = [wc for _, wc in pairs if wc not in out]
    updated = False

    def _run_pass(codes: list[str], chunk_size: int, pause_s: float) -> None:
        nonlocal updated
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            h, rows = parse_md_table(run_westock(["profile", ",".join(chunk)]))
            if h and rows and "code" in h:
                ci = h.index("code")
                for r in rows:
                    if ci < len(r) and r[ci]:
                        wc = r[ci].strip().lower()
                        rec = dict(zip(h, r))
                        slim = {
                            "name": rec.get("name", ""),
                            "sector": rec.get("sector", ""),
                            "industry": rec.get("industry", ""),
                        }
                        out[wc] = slim
                        cached[wc] = slim
                        updated = True
            if i + chunk_size < len(codes):
                time.sleep(pause_s)

    if to_fetch:
        _run_pass(to_fetch, chunk_size=15, pause_s=1.0)
        for csz, wait_s in ((10, 1.5), (5, 2.0)):
            missing = [wc for wc in to_fetch if wc not in out]
            if not missing:
                break
            time.sleep(wait_s)
            _run_pass(missing, chunk_size=csz, pause_s=1.1)

    if updated:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_p.write_text(json.dumps(cached, ensure_ascii=False), encoding="utf-8", newline="\n")
        except OSError as exc:
            log_gap("value_radar.cn_profiles_save", exc)
    return out


def _build_cn_fast_metric(
    disp: str,
    quote: dict[str, str],
    prof: dict[str, str],
    bench_20d: float | None,
    pb_pct_5y: float | None,
    ht_val: dict[str, float | None] | None,
) -> StockMetrics:
    """由全池轻量快照组装 A 股 `StockMetrics`（`deep_audited=False`）。"""
    price = fnum(quote.get("price"), None)
    hi52 = fnum(quote.get("high_52week"), None)
    dd52 = round((price / hi52 - 1.0) * 100.0, 2) if (price and hi52 and hi52 > 0) else None
    sources = ["westock"]
    ht_pe = ht_pb = None
    if ht_val and (ht_val.get("pe_ttm") is not None or ht_val.get("pb") is not None):
        ht_pe, ht_pb = ht_val.get("pe_ttm"), ht_val.get("pb")
        sources.append("hithink")
    return StockMetrics(
        ticker=disp,
        market="CN",
        name=str(quote.get("name") or prof.get("name") or disp),
        sector=str(prof.get("sector") or prof.get("industry") or ""),
        industry=str(prof.get("industry") or prof.get("sector") or ""),
        price=price,
        market_cap=fnum(quote.get("total_market_cap"), None),
        daily_turnover=fnum(quote.get("amount"), None),
        pe_ttm=fnum(quote.get("pe_ratio"), None),
        pb=fnum(quote.get("pb_ratio"), None) or ht_pb,
        pb_pct_5y=pb_pct_5y,
        ps_ttm=ht_val.get("ps_ttm") if ht_val else None,
        pcf_ttm=ht_val.get("pcf_ttm") if ht_val else None,
        div_yield_pct=fnum(quote.get("dividend_ratio_ttm"), None),
        drawdown_52w_pct=dd52,
        ret_20d_pct=fnum(quote.get("chg_20d"), None),
        ret_60d_pct=fnum(quote.get("chg_60d"), None),
        bench_ret_20d_pct=bench_20d,
        hithink_pe_ttm=ht_pe,
        hithink_pb=ht_pb,
        deep_audited=False,
        data_sources=tuple(sources),
    )


def parse_batch_westock_finance(
    raw_md: str,
) -> dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]]:
    """解析批量 `westock finance <codes> --limit 16` 三表，按 code 返回 `(inc, bal, cf, roe_med_5y)`（纯函数）。"""
    by_code: dict[str, dict[str, list[dict[str, str]]]] = {}
    parts = (raw_md or "").split("**")
    for i in range(1, len(parts), 2):
        title = parts[i].strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        sec_key = "inc" if "利润" in title else ("bal" if "资产负债" in title else ("cf" if "现金流" in title else None))
        if not sec_key:
            continue
        h, rows = parse_md_table(body)
        if not (h and rows and "code" in h):
            continue
        ci = h.index("code")
        for r in rows:
            if ci >= len(r) or not r[ci]:
                continue
            wc = r[ci].strip().lower()
            by_code.setdefault(wc, {"inc": [], "bal": [], "cf": []})[sec_key].append(dict(zip(h, r)))

    out: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]] = {}
    for wc, sec in by_code.items():
        for k in ("inc", "bal", "cf"):
            sec[k].sort(key=lambda d: str(d.get("EndDate") or ""), reverse=True)
        inc = sec["inc"][0] if sec["inc"] else {}
        bal = sec["bal"][0] if sec["bal"] else {}
        cf = sec["cf"][0] if sec["cf"] else {}
        roes: list[float] = []
        for r in sec["inc"][:20]:
            rv = fnum(r.get("ROETTM"), None) or fnum(r.get("ROEWeighted"), None)
            if rv is not None and -100.0 < rv < 300.0:
                roes.append(rv)
        roe_med = round(sorted(roes)[len(roes) // 2], 1) if len(roes) >= 6 else None
        out[wc] = (inc, bal, cf, roe_med)
    return out


def _is_westock_rate_limited(raw: str) -> bool:
    """检测 westock 服务端限频响应（覆盖中英文错误码）。"""
    txt = raw or ""
    return "SERVER_RATE_LIMITED" in txt or "服务限频" in txt or "1620053006" in txt


def _cn_finance_cache_path(as_of: str) -> Path:
    """季度永久 A 股三表缓存路径（如 `cn_finance_2026Q4.json`；财报按季更新，跨日免重拉）。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    m = re.match(r"(\d{4})-(\d{2})", as_of or "")
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        q = (mo - 1) // 3 + 1
        return CACHE_DIR / f"cn_finance_{yr}Q{q}.json"
    return CACHE_DIR / "cn_finance_latest.json"


def _load_cn_finance_cache(as_of: str) -> dict[str, dict[str, Any]]:
    path = _cn_finance_cache_path(as_of)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError) as exc:
        log_gap("value_radar.cn_fin_cache_load", exc)
    return {}


def _save_cn_finance_cache(as_of: str, data: dict[str, dict[str, Any]]) -> None:
    if not data:
        return
    path = _cn_finance_cache_path(as_of)
    try:
        for old in path.parent.glob("cn_finance_*.json"):
            if old.name != path.name:
                try:
                    old.unlink()
                except OSError as exc:
                    log_gap("value_radar.cn_fin_cache_purge", exc)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")
    except OSError as exc:
        log_gap("value_radar.cn_fin_cache_save", exc)


def _batch_westock_finance(
    wcodes: list[str], *, limit: int = 12
) -> dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]]:
    """分批调用 `westock finance`，连续 2 次触发限频立即熔断交由 yfinance 三表兜底。"""
    out: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]] = {}
    consec_rl = 0
    for i in range(0, len(wcodes), 5):
        chunk = wcodes[i:i + 5]
        raw = run_westock(["finance", ",".join(chunk), "--limit", str(limit)])
        if _is_westock_rate_limited(raw):
            time.sleep(2.5)
            raw = run_westock(["finance", ",".join(chunk), "--limit", str(limit)])
        if _is_westock_rate_limited(raw):
            consec_rl += 1
            if consec_rl >= 2:
                log_gap("value_radar.cn_finance_ratelimit", RuntimeError(f"westock.finance 连续限频熔断(已完成 {len(out)}/{len(wcodes)})，剩余切换 yfinance 兜底"))
                break
            continue
        consec_rl = 0
        got = parse_batch_westock_finance(raw)
        for wc, rec in got.items():
            if rec[0] and (rec[1] or rec[2]):
                out[wc] = rec
        if i + 5 < len(wcodes):
            time.sleep(1.5)
    return out


def _batch_westock_klines(
    wcodes: list[str], as_of: str, *, limit: int = 65
) -> dict[str, tuple[float, ...]]:
    """分批调用 `westock kline <10 codes>`，含限频熔断（未命中标的由 `load_ohlcv` 兜底）。"""
    out: dict[str, tuple[float, ...]] = {}

    def _parse(raw_md: str) -> None:
        h, rows = parse_md_table(raw_md)
        if not (h and rows and "code" in h and "last" in h):
            return
        ci, li = h.index("code"), h.index("last")
        di = h.index("date") if "date" in h else -1
        grouped: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            if ci >= len(r) or li >= len(r):
                continue
            wc = r[ci].strip().lower()
            v = fnum(r[li], None)
            if wc and v is not None and v > 0:
                grouped.setdefault(wc, []).append((r[di] if (0 <= di < len(r)) else "", round(v, 4)))
        for wc, pts in grouped.items():
            if di >= 0:
                pts.sort(key=lambda x: x[0])
            else:
                pts.reverse()
            out[wc] = tuple(p[1] for p in pts)

    consec_rl = 0
    for i in range(0, len(wcodes), 10):
        chunk = wcodes[i:i + 10]
        raw = run_westock(["kline", ",".join(chunk), "--period", "day", "--end", as_of, "--limit", str(limit)])
        if _is_westock_rate_limited(raw):
            time.sleep(2.5)
            raw = run_westock(["kline", ",".join(chunk), "--period", "day", "--end", as_of, "--limit", str(limit)])
        if _is_westock_rate_limited(raw):
            consec_rl += 1
            if consec_rl >= 2:
                log_gap("value_radar.cn_kline_ratelimit", RuntimeError(f"westock.kline 限频熔断(已完成 {len(out)}/{len(wcodes)})，剩余切换 load_ohlcv"))
                break
            continue
        consec_rl = 0
        _parse(raw)
        if i + 10 < len(wcodes):
            time.sleep(1.2)
    return out


def _fill_cn_missing_klines(
    missing_pairs: list[tuple[str, str]], as_of: str
) -> dict[str, tuple[float, ...]]:
    """用 `load_ohlcv` 并发补齐 westock 未返回的 A 股日线收盘序列。"""
    if not missing_pairs:
        return {}
    _sync_system_proxy_env()
    out: dict[str, tuple[float, ...]] = {}

    def _one(disp: str) -> tuple[float, ...]:
        try:
            df = load_ohlcv(disp, as_of)
            if df is None or df.empty or "Close" not in df.columns:
                return ()
            s = pd.to_numeric(df["Close"], errors="coerce").dropna().tail(65)
            return tuple(round(float(x), 4) for x in s.tolist() if x > 0)
        except Exception as exc:  # noqa: BLE001
            log_gap(f"value_radar.cn_kline_yf.{disp}", exc)
            return ()

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_one, disp): wc for disp, wc in missing_pairs}
        for fut in as_completed(futs):
            cs = fut.result()
            if cs:
                out[futs[fut]] = cs
    return out


def _yf_row_vals(df: Any, names: tuple[str, ...]) -> list[float]:
    """从 yfinance 财报 DataFrame 按优先级提取首条命中行的多期数值（由新到旧）。"""
    if df is None or getattr(df, "empty", True):
        return []
    for k in names:
        if k in df.index:
            s = pd.to_numeric(df.loc[k], errors="coerce").dropna()
            vals = [float(v) for v in s.tolist() if np.isfinite(v)]
            if vals:
                return vals
    return []


def _stmt_quality_cache_path(as_of: str) -> Path:
    """跨市场季度三表增强指标缓存（F-Score / 3Y FCF / SBC / 净回购 / 利息覆盖）。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    m = re.match(r"(\d{4})-(\d{2})", as_of or "")
    if m:
        yr, mo = int(m.group(1)), int(m.group(2))
        return CACHE_DIR / f"stmt_quality_{yr}Q{(mo - 1) // 3 + 1}.json"
    return CACHE_DIR / "stmt_quality_latest.json"


def _load_stmt_quality_cache(as_of: str) -> dict[str, dict[str, Any]]:
    path = _stmt_quality_cache_path(as_of)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError) as exc:
        log_gap("value_radar.stmt_q_load", exc)
    return {}


def _save_stmt_quality_cache(as_of: str, data: dict[str, dict[str, Any]]) -> None:
    if not data:
        return
    path = _stmt_quality_cache_path(as_of)
    try:
        for old in path.parent.glob("stmt_quality_*.json"):
            if old.name != path.name:
                try:
                    old.unlink()
                except OSError as exc:
                    log_gap("value_radar.stmt_q_purge", exc)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")
    except OSError as exc:
        log_gap("value_radar.stmt_q_save", exc)


def compute_piotroski_f_score(inc: Any, bal: Any, cf: Any) -> tuple[int | None, int | None]:
    """基于多期年报三表计算 Piotroski F-Score（纯函数，返回 `(score, computable_max)`）。"""
    revs = _yf_row_vals(inc, ("Operating Revenue", "Total Revenue"))
    nis = _yf_row_vals(inc, ("Net Income Common Stockholders", "Net Income"))
    gp = _yf_row_vals(inc, ("Gross Profit",))
    assets = _yf_row_vals(bal, ("Total Assets",))
    liabs = _yf_row_vals(bal, ("Total Liabilities Net Minority Interest",))
    debts = _yf_row_vals(bal, ("Total Debt", "Long Term Debt"))
    ca = _yf_row_vals(bal, ("Current Assets",))
    cl = _yf_row_vals(bal, ("Current Liabilities",))
    shs = _yf_row_vals(bal, ("Ordinary Shares Number", "Share Issued"))
    ocfs = _yf_row_vals(cf, ("Operating Cash Flow",))

    score = max_n = 0
    if nis and assets and assets[0] > 0:
        max_n += 1
        score += int(nis[0] / assets[0] > 0)
    if ocfs:
        max_n += 1
        score += int(ocfs[0] > 0)
    if len(nis) >= 2 and len(assets) >= 2 and assets[0] > 0 and assets[1] > 0:
        max_n += 1
        score += int((nis[0] / assets[0]) > (nis[1] / assets[1]))
    if ocfs and nis:
        max_n += 1
        score += int(ocfs[0] > nis[0])
    lev_num = debts if len(debts) >= 2 else liabs
    if len(lev_num) >= 2 and len(assets) >= 2 and assets[0] > 0 and assets[1] > 0:
        max_n += 1
        score += int((lev_num[0] / assets[0]) <= (lev_num[1] / assets[1]) + 0.005)
    if len(ca) >= 2 and len(cl) >= 2 and cl[0] > 0 and cl[1] > 0:
        max_n += 1
        score += int((ca[0] / cl[0]) >= (ca[1] / cl[1]) - 0.02)
    if len(shs) >= 2 and shs[1] > 0:
        max_n += 1
        score += int(shs[0] <= shs[1] * 1.01)
    if len(gp) >= 2 and len(revs) >= 2 and revs[0] > 0 and revs[1] > 0:
        max_n += 1
        score += int((gp[0] / revs[0]) >= (gp[1] / revs[1]) - 0.002)
    if len(revs) >= 2 and len(assets) >= 2 and assets[0] > 0 and assets[1] > 0:
        max_n += 1
        score += int((revs[0] / assets[0]) >= (revs[1] / assets[1]) - 0.005)
    return (score, max_n) if max_n >= 4 else (None, None)


def compute_statement_quality(inc: Any, bal: Any, cf: Any) -> dict[str, Any]:
    """从三表统一计算 6 项制度级质量指标（纯函数，US/CN 通用，不依赖当日市值）。"""
    f_score, f_max = compute_piotroski_f_score(inc, bal, cf)
    revs = _yf_row_vals(inc, ("Operating Revenue", "Total Revenue"))
    gp = _yf_row_vals(inc, ("Gross Profit",))
    ebit = _yf_row_vals(inc, ("EBIT", "Operating Income"))
    int_exp = _yf_row_vals(inc, ("Interest Expense", "Interest Expense Non Operating"))
    debts = _yf_row_vals(bal, ("Total Debt",))
    eqs = _yf_row_vals(bal, ("Common Stock Equity", "Stockholders Equity"))
    shs = _yf_row_vals(bal, ("Ordinary Shares Number", "Share Issued"))
    ocfs = _yf_row_vals(cf, ("Operating Cash Flow",))
    capex = _yf_row_vals(cf, ("Capital Expenditure",))
    fcfs = _yf_row_vals(cf, ("Free Cash Flow",))
    if not fcfs and ocfs and capex:
        fcfs = [o + c for o, c in zip(ocfs, capex)]
    sbcs = _yf_row_vals(cf, ("Stock Based Compensation",))
    reps = _yf_row_vals(cf, ("Repurchase Of Capital Stock", "Common Stock Payments"))
    isss = _yf_row_vals(cf, ("Issuance Of Capital Stock",))

    fcf_3y = fcfs[:3]
    fcf_pos_3y = sum(1 for v in fcf_3y if v > 0) if len(fcf_3y) >= 3 else None
    fcf_3y_avg_raw = (sum(fcf_3y) / len(fcf_3y)) if len(fcf_3y) >= 2 else None
    fcf_ex_sbc_raw = (fcfs[0] - max(sbcs[0], 0.0)) if (fcfs and sbcs and sbcs[0] > 0) else None

    net_bb_raw = None
    if reps:
        rep_pos = -reps[0] if reps[0] < 0 else reps[0]
        iss_pos = isss[0] if (isss and isss[0] > 0) else 0.0
        net_bb_raw = rep_pos - iss_pos

    dil_3y = None
    if len(shs) >= 2 and shs[0] > 0:
        n_yrs = min(len(shs) - 1, 3)
        if shs[n_yrs] > 0:
            dil_3y = round(((shs[0] / shs[n_yrs]) ** (1.0 / n_yrs) - 1.0) * 100.0, 2)

    int_cov = None
    if ebit:
        if int_exp and abs(int_exp[0]) > 0:
            int_cov = round(ebit[0] / abs(int_exp[0]), 1)
        elif ebit[0] > 0 and (
            (int_exp and int_exp[0] == 0)
            or (debts and debts[0] == 0)
            or (debts and eqs and eqs[0] > 0 and debts[0] / eqs[0] < 0.02)
        ):
            int_cov = 99.0

    gm_pct = round(gp[0] / revs[0] * 100.0, 2) if (gp and revs and revs[0] > 0) else None
    return {
        "f_score": f_score,
        "f_score_max": f_max,
        "fcf_pos_years_3y": fcf_pos_3y,
        "fcf_3y_avg_raw": fcf_3y_avg_raw,
        "fcf_ex_sbc_raw": fcf_ex_sbc_raw,
        "net_buyback_raw": net_bb_raw,
        "share_dilution_3y_pct": dil_3y,
        "interest_coverage": int_cov,
        "gross_margin_pct": gm_pct,
    }


def _fetch_one_stmt_quality(ticker: str) -> dict[str, Any] | None:
    """单票拉取 yfinance 年报三表并计算 6 项质量指标（供并发补全）。"""
    try:
        t = yf.Ticker(ticker)
        inc, bal, cf = t.income_stmt, t.balance_sheet, t.cashflow
        if inc is None or getattr(inc, "empty", True):
            return None
        return compute_statement_quality(inc, bal, cf)
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.stmt_q.{ticker}", exc)
        return None


def _apply_statement_quality(m: StockMetrics, q: dict[str, Any] | None) -> StockMetrics:
    """将季度三表质量字典与当日市值/股息率动态合并进 `StockMetrics`（纯函数）。"""
    if not q:
        return m
    mc = m.market_cap
    fcf_3y_avg_y = (
        round(float(q["fcf_3y_avg_raw"]) / mc * 100.0, 2)
        if (q.get("fcf_3y_avg_raw") is not None and mc and mc > 0)
        else m.fcf_3y_avg_yield_pct
    )
    fcf_ex_sbc_y = (
        round(float(q["fcf_ex_sbc_raw"]) / mc * 100.0, 2)
        if (q.get("fcf_ex_sbc_raw") is not None and mc and mc > 0)
        else m.fcf_ex_sbc_yield_pct
    )
    sh_yield = m.shareholder_yield_pct
    if q.get("net_buyback_raw") is not None and mc and mc > 0:
        bb_y = max(-15.0, min(20.0, float(q["net_buyback_raw"]) / mc * 100.0))
        sh_yield = round((m.div_yield_pct or 0.0) + bb_y, 2)
    data = asdict(m)
    data.update({
        "f_score": q.get("f_score") if q.get("f_score") is not None else m.f_score,
        "f_score_max": q.get("f_score_max") if q.get("f_score_max") is not None else m.f_score_max,
        "fcf_pos_years_3y": q.get("fcf_pos_years_3y") if q.get("fcf_pos_years_3y") is not None else m.fcf_pos_years_3y,
        "fcf_3y_avg_yield_pct": fcf_3y_avg_y,
        "fcf_ex_sbc_yield_pct": fcf_ex_sbc_y,
        "shareholder_yield_pct": sh_yield,
        "share_dilution_3y_pct": q.get("share_dilution_3y_pct") if q.get("share_dilution_3y_pct") is not None else m.share_dilution_3y_pct,
        "interest_coverage": q.get("interest_coverage") if q.get("interest_coverage") is not None else m.interest_coverage,
        "gross_margin_pct": m.gross_margin_pct if m.gross_margin_pct is not None else q.get("gross_margin_pct"),
        "closes": m.closes,
        "eq_reasons": m.eq_reasons,
        "eq_warns": m.eq_warns,
        "data_sources": m.data_sources,
    })
    return StockMetrics(**data)


def _enrich_statement_quality_batch(
    items: list[StockMetrics], as_of: str, *, refresh: bool = False
) -> list[StockMetrics]:
    """为所有已深检标的并发补全 F-Score / 3Y FCF / 扣SBC / 股东回报 / 利息覆盖（带季度缓存）。"""
    q_cache = _load_stmt_quality_cache(as_of)
    need = [
        m.ticker for m in items
        if m.deep_audited and (refresh or m.ticker not in q_cache) and m.f_score is None
    ]
    if need:
        _sync_system_proxy_env()
        print(f"  [三表增强] 补全 {len(need)} 只标的 F-Score/3Y-FCF/SBC/回购/利息覆盖...", flush=True)
        updated = False
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(_fetch_one_stmt_quality, tk): tk for tk in need}
            for done_n, fut in enumerate(as_completed(futs), start=1):
                res = fut.result()
                if res:
                    q_cache[futs[fut]] = res
                    updated = True
                if done_n % 60 == 0 or done_n == len(need):
                    print(f"  [三表增强] {done_n}/{len(need)}", flush=True)
        if updated:
            _save_stmt_quality_cache(as_of, q_cache)
    return [_apply_statement_quality(m, q_cache.get(m.ticker)) if m.deep_audited else m for m in items]


def _extract_cn_yf_finance(disp: str) -> dict[str, Any] | None:
    """用 yfinance 拉取 A 股年报三表作为 westock 限频时的零限流兜底（返回标准化财务字典）。"""
    try:
        t = yf.Ticker(disp)
        inc, bal, cf = t.income_stmt, t.balance_sheet, t.cashflow
        if inc is None or getattr(inc, "empty", True) or (
            (bal is None or getattr(bal, "empty", True)) and (cf is None or getattr(cf, "empty", True))
        ):
            return None
        revs = _yf_row_vals(inc, ("Operating Revenue", "Total Revenue"))
        nis = _yf_row_vals(inc, ("Net Income Common Stockholders", "Net Income"))
        ni_tot = _yf_row_vals(inc, ("Net Income Including Noncontrolling Interests", "Net Income"))
        gp = _yf_row_vals(inc, ("Gross Profit",))
        ebit = _yf_row_vals(inc, ("EBIT", "Operating Income"))
        tax = _yf_row_vals(inc, ("Tax Provision",))
        pretax = _yf_row_vals(inc, ("Pretax Income",))
        assets = _yf_row_vals(bal, ("Total Assets",))
        liabs = _yf_row_vals(bal, ("Total Liabilities Net Minority Interest",))
        eqs = _yf_row_vals(bal, ("Common Stock Equity", "Stockholders Equity"))
        debts = _yf_row_vals(bal, ("Total Debt",))
        ics = _yf_row_vals(bal, ("Invested Capital",))
        ocfs = _yf_row_vals(cf, ("Operating Cash Flow",))
        capex = _yf_row_vals(cf, ("Capital Expenditure",))
        fcfs = _yf_row_vals(cf, ("Free Cash Flow",))
        divs = _yf_row_vals(cf, ("Cash Dividends Paid",))

        roe_hist: list[float] = []
        for i in range(min(len(nis), len(eqs))):
            eq_denom = (eqs[i] + eqs[i + 1]) / 2.0 if i + 1 < len(eqs) and eqs[i + 1] > 0 else eqs[i]
            if eq_denom > 0:
                rv = nis[i] / eq_denom * 100.0
                if -100.0 < rv < 300.0:
                    roe_hist.append(round(rv, 2))
        roe_pct = roe_hist[0] if roe_hist else None
        roe_med = round(sorted(roe_hist)[len(roe_hist) // 2], 1) if len(roe_hist) >= 3 else None

        roic_pct = None
        if ebit:
            ic_v = ics[0] if (ics and ics[0] > 0) else ((eqs[0] + (debts[0] if debts else 0.0)) if eqs else None)
            etr = (tax[0] / pretax[0]) if (tax and pretax and pretax[0] > 0) else 0.20
            etr = min(max(etr, 0.0), 0.35)
            if ic_v and ic_v > 0:
                roic_pct = round(ebit[0] * (1.0 - etr) / ic_v * 100.0, 2)

        fcf_raw = fcfs[0] if fcfs else ((ocfs[0] + capex[0]) if (ocfs and capex) else None)
        ocf_ni = round(ocfs[0] / ni_tot[0], 2) if (ocfs and ni_tot and ni_tot[0] > 0) else None
        rev_yoy = round((revs[0] / revs[1] - 1.0) * 100.0, 2) if (len(revs) >= 2 and revs[1] > 0) else None
        ni_yoy = round((nis[0] / nis[1] - 1.0) * 100.0, 2) if (len(nis) >= 2 and nis[1] > 0) else None
        rev_cagr3 = round(((revs[0] / revs[3]) ** (1.0 / 3.0) - 1.0) * 100.0, 2) if (len(revs) >= 4 and revs[0] > 0 and revs[3] > 0) else rev_yoy
        ni_cagr3 = round(((nis[0] / nis[3]) ** (1.0 / 3.0) - 1.0) * 100.0, 2) if (len(nis) >= 4 and nis[0] > 0 and nis[3] > 0) else ni_yoy
        stmt_q = compute_statement_quality(inc, bal, cf)
        return {
            "src": "yfinance",
            "roe_pct": roe_pct,
            "roe_med_5y_pct": roe_med,
            "roic_pct": roic_pct,
            "net_margin_pct": round(nis[0] / revs[0] * 100.0, 2) if (nis and revs and revs[0] > 0) else None,
            "gross_margin_pct": round(gp[0] / revs[0] * 100.0, 2) if (gp and revs and revs[0] > 0) else None,
            "debt_assets_pct": round(liabs[0] / assets[0] * 100.0, 2) if (liabs and assets and assets[0] > 0) else None,
            "debt_equity_pct": round(debts[0] / eqs[0] * 100.0, 2) if (debts and eqs and eqs[0] > 0) else None,
            "ocf_ni_ratio": ocf_ni,
            "fcf_raw": fcf_raw,
            "payout_ratio_pct": round(abs(divs[0]) / nis[0] * 100.0, 1) if (divs and nis and nis[0] > 0) else None,
            "rev_cagr3_pct": rev_cagr3,
            "ni_cagr3_pct": ni_cagr3,
            "rev_yoy_pct": rev_yoy,
            "ni_yoy_pct": ni_yoy,
            "np_to_cut_ratio": None,
            **{k: v for k, v in stmt_q.items() if k != "gross_margin_pct"},
        }
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.cn_fin_yf.{disp}", exc)
        return None


def _cn_fin_record_from_westock(
    inc: dict[str, str], bal: dict[str, str], cf: dict[str, str], roe_med_5y: float | None
) -> dict[str, Any] | None:
    """将 westock 解析出的三表行标准化为可季度缓存的财务字典（纯函数）。"""
    if not (inc and (bal or cf)):
        return None
    np_own = fnum(inc.get("NPParentCompanyOwners"), None)
    np_cut = fnum(inc.get("NPDeductNonRecurringPL"), None)
    np_ttm = fnum(inc.get("NPParentCompanyOwnersTTM"), None)
    np_cut_ratio = round(np_own / np_cut, 2) if (np_own is not None and np_cut and np_cut != 0) else None
    ocf_ttm = fnum(cf.get("NetOperateCashFlowTTM"), None) or fnum(cf.get("NetOperateCashFlow"), None)
    ni_denom = np_ttm if (np_ttm and np_ttm > 0) else (np_own if (np_own and np_own > 0) else None)
    ocf_ni = round(ocf_ttm / ni_denom, 2) if (ocf_ttm is not None and ni_denom) else None
    fcf_val = fnum(cf.get("FCFF"), None)
    if fcf_val is None:
        fcf_val = fnum(cf.get("FCFE"), None)
    div_ttm_cny = fnum(inc.get("DividendTTM"), None)
    payout = round((div_ttm_cny / np_ttm) * 100.0, 1) if (div_ttm_cny and np_ttm and np_ttm > 0) else None
    return {
        "src": "westock",
        "roe_pct": fnum(inc.get("ROETTM"), None) or fnum(inc.get("ROEWeighted"), None),
        "roe_med_5y_pct": roe_med_5y,
        "roic_pct": fnum(inc.get("ROIC"), None),
        "net_margin_pct": fnum(inc.get("NetProfitRatio"), None),
        "gross_margin_pct": fnum(inc.get("GrossIncomeRatio"), None),
        "debt_assets_pct": fnum(bal.get("DebtAssetsRatio"), None),
        "debt_equity_pct": fnum(bal.get("DebtEquityRatio"), None),
        "ocf_ni_ratio": ocf_ni,
        "fcf_raw": fcf_val,
        "payout_ratio_pct": payout,
        "rev_cagr3_pct": fnum(inc.get("ORComGrowRate3Y"), None),
        "ni_cagr3_pct": fnum(inc.get("NPPCCGrowRate3Y"), None),
        "rev_yoy_pct": fnum(inc.get("TORGrowRate"), None),
        "ni_yoy_pct": fnum(inc.get("NPParentCompanyYOY"), None),
        "np_to_cut_ratio": np_cut_ratio,
    }


def _apply_cn_fin_record(
    m: StockMetrics, rec: dict[str, Any] | None, closes: tuple[float, ...]
) -> StockMetrics:
    """将标准化财务字典与当日价格/市值动态合并进 `StockMetrics`（纯函数）。"""
    price = m.price or (closes[-1] if closes else None)
    if not rec:
        data = asdict(m)
        data.update({"price": price, "closes": closes, "deep_audited": False, "data_sources": m.data_sources})
        return StockMetrics(**data)
    mc = m.market_cap
    fcf_raw = rec.get("fcf_raw")
    fcf_yield = round((float(fcf_raw) / mc) * 100.0, 2) if (fcf_raw is not None and mc and mc > 0) else None
    np_cut_ratio = rec.get("np_to_cut_ratio")
    pe_ttm = m.pe_ttm
    pe_cut = round(pe_ttm * float(np_cut_ratio), 2) if (pe_ttm and pe_ttm > 0 and np_cut_ratio and float(np_cut_ratio) > 0) else None
    sources = list(m.data_sources)
    if rec.get("src") == "yfinance" and "yfinance_cn_fallback" not in sources:
        sources.append("yfinance_cn_fallback")
    data = asdict(m)
    data.update({
        "price": price,
        "pe_norm": pe_cut,
        "roe_pct": rec.get("roe_pct"),
        "roe_med_5y_pct": rec.get("roe_med_5y_pct"),
        "roic_pct": rec.get("roic_pct"),
        "net_margin_pct": rec.get("net_margin_pct"),
        "gross_margin_pct": rec.get("gross_margin_pct"),
        "debt_assets_pct": rec.get("debt_assets_pct"),
        "debt_equity_pct": rec.get("debt_equity_pct"),
        "ocf_ni_ratio": rec.get("ocf_ni_ratio"),
        "fcf_yield_pct": fcf_yield,
        "payout_ratio_pct": rec.get("payout_ratio_pct"),
        "rev_cagr3_pct": rec.get("rev_cagr3_pct"),
        "ni_cagr3_pct": rec.get("ni_cagr3_pct"),
        "rev_yoy_pct": rec.get("rev_yoy_pct"),
        "ni_yoy_pct": rec.get("ni_yoy_pct"),
        "np_to_cut_ratio": np_cut_ratio,
        "closes": closes,
        "deep_audited": True,
        "data_sources": tuple(sources),
    })
    return _apply_statement_quality(StockMetrics(**data), rec)


def _westock_finance_with_retry(
    wcode: str, *, retries: int = 3
) -> tuple[dict[str, str], dict[str, str], dict[str, str], float | None]:
    """带退避重试的 `westock finance --limit 20` 三表解析（含 5 年 ROE 中枢），供单票直调与测试。"""
    for attempt in range(retries):
        inc, bal, cf, roe_med = parse_westock_finance_with_history(
            run_westock(["finance", wcode, "--limit", "20"])
        )
        if inc and (bal or cf):
            return inc, bal, cf, roe_med
        if attempt + 1 < retries:
            time.sleep(0.9 * (attempt + 1))
    return {}, {}, {}, None


def _apply_cn_deep_data(
    m: StockMetrics,
    inc: dict[str, str],
    bal: dict[str, str],
    cf: dict[str, str],
    roe_med_5y: float | None,
    closes: tuple[float, ...],
) -> StockMetrics:
    """将解析好的 A 股三表、5Y ROE 中枢与 K 线收盘合并进 `StockMetrics`（纯函数）。"""
    rec = _cn_fin_record_from_westock(inc, bal, cf, roe_med_5y)
    return _apply_cn_fin_record(m, rec, closes)


def _enrich_one_cn_deep(m: StockMetrics, wcode: str, as_of: str) -> StockMetrics:
    """单只 A 股深检便捷入口（供单票测试与直调）。"""
    inc, bal, cf, roe_med_5y = _westock_finance_with_retry(wcode, retries=3)
    kh, krows = _westock_table(["kline", wcode, "--period", "day", "--end", as_of, "--limit", "65"])
    closes: tuple[float, ...] = ()
    if kh and krows and "last" in kh:
        ci = kh.index("last")
        vals = [fnum(r[ci], None) for r in reversed(krows) if ci < len(r)]
        closes = tuple(round(v, 4) for v in vals if v is not None and v > 0)
    return _apply_cn_deep_data(m, inc, bal, cf, roe_med_5y, closes)


def _fetch_one_cn_deep(
    disp: str,
    wcode: str,
    as_of: str,
    bench_20d: float | None,
    pb_pct_5y: float | None,
    ht_val: dict[str, float | None] | None,
) -> StockMetrics | None:
    """单只 A 股全量拉取便捷入口（兼容单票测试与直调）。"""
    qh, qrows = _westock_table(["quote", wcode, "--date", as_of])
    if not (qh and qrows):
        qh, qrows = _westock_table(["quote", wcode], retries=1)
    quote = dict(zip(qh, qrows[0])) if qh and qrows else {}
    if not quote:
        return None
    ph, prows = _westock_table(["profile", wcode])
    prof = dict(zip(ph, prows[0])) if ph and prows else {}
    fast = _build_cn_fast_metric(disp, quote, prof, bench_20d, pb_pct_5y, ht_val)
    return _enrich_one_cn_deep(fast, wcode, as_of)


def _needs_cn_deep_audit(m: StockMetrics) -> bool:
    """数学无损初筛：过滤硬红线与必超双轨上限的标的，确保零漏选并大幅降低三表请求量。"""
    name_clean = (m.name or "").strip().replace(" ", "").upper()
    if name_clean.startswith(("ST", "*ST", "SST", "S*ST")) or "退市" in name_clean:
        return False
    if m.market_cap is not None and m.market_cap < MIN_CAP_CN_CNY:
        return False
    if m.daily_turnover is not None and m.daily_turnover < MIN_TURNOVER_CN_CNY:
        return False
    if m.pb is not None and m.pb <= 0:
        return False
    bucket = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
    if bucket == "reit":
        return (m.div_yield_pct or 0.0) >= REIT_MIN_DIV_PCT
    max_pe = _bucket_max_pe(bucket)
    if m.pe_ttm is None or m.pe_ttm <= 0 or (max_pe is not None and m.pe_ttm > max_pe):
        return False
    if bucket == "financial" and (m.div_yield_pct or 0.0) < VALUE_MIN_DIV_PCT:
        return False
    return not (m.pe_ttm < CYCLICAL_PEAK_PE and m.pb_pct_5y is not None and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT)


def _select_cn_deep_subset(fast_items: list[StockMetrics], deep_limit: int) -> list[StockMetrics]:
    """从通过 Layer-1 粗筛的 A 股中按 GARP/深价值均衡选取深检配额（`deep_limit<=0` 表示全量）。"""
    eligible = [m for m in fast_items if _needs_cn_deep_audit(m)]
    if deep_limit <= 0 or len(eligible) <= deep_limit:
        return eligible
    half = deep_limit // 2
    garp_cand = sorted(
        [m for m in eligible if classify_sector_bucket(m.sector, m.industry, m.name, m.ticker) == "core"],
        key=lambda x: abs((x.pe_ttm or 25.0) - 18.0),
    )
    val_cand = sorted(
        eligible,
        key=lambda x: (
            0 if (x.div_yield_pct or 0.0) >= 4.0 and (x.pe_ttm or 99.0) <= 18.0 else (1 if (x.div_yield_pct or 0.0) >= 3.0 else 2),
            -(x.div_yield_pct or 0.0),
            x.pb_pct_5y if x.pb_pct_5y is not None else 50.0,
            x.pe_ttm or 99.0,
        ),
    )
    picked: list[StockMetrics] = []
    seen: set[str] = set()
    for grp, cap in ((garp_cand, half), (val_cand, deep_limit), (eligible, deep_limit)):
        for m in grp:
            if len(picked) >= cap:
                break
            if m.ticker not in seen:
                seen.add(m.ticker)
                picked.append(m)
    return picked


def _fetch_cn_deep_stage(
    to_enrich: list[StockMetrics],
    disp_to_wc: dict[str, str],
    as_of: str,
    *,
    refresh: bool = False,
) -> tuple[dict[str, StockMetrics], list[dict[str, str]], int]:
    """执行 A 股深检：季度永久财报缓存 + westock 限频熔断 + yfinance 并发三表兜底 + K 线补齐。"""
    q_cache = _load_cn_finance_cache(as_of)
    need_ws = [
        disp_to_wc[m.ticker] for m in to_enrich
        if disp_to_wc[m.ticker] not in q_cache or (refresh and q_cache[disp_to_wc[m.ticker]].get("src") != "westock")
    ]
    updated = False
    if need_ws:
        ws_fin = _batch_westock_finance(need_ws, limit=12)
        for wc, (inc, bal, cf, roe_med) in ws_fin.items():
            rec = _cn_fin_record_from_westock(inc, bal, cf, roe_med)
            if rec:
                q_cache[wc] = rec
                updated = True

    missing_fin = [(m.ticker, disp_to_wc[m.ticker]) for m in to_enrich if disp_to_wc[m.ticker] not in q_cache]
    if missing_fin:
        _sync_system_proxy_env()
        print(f"  [A股三表兜底] westock 未覆盖 {len(missing_fin)} 只，切换 yfinance 并发拉取年报三表...", flush=True)
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_extract_cn_yf_finance, disp): wc for disp, wc in missing_fin}
            for done_n, fut in enumerate(as_completed(futs), start=1):
                rec = fut.result()
                if rec:
                    q_cache[futs[fut]] = rec
                    updated = True
                if done_n % 50 == 0 or done_n == len(missing_fin):
                    print(f"  [A股三表兜底] {done_n}/{len(missing_fin)}", flush=True)
    if updated:
        _save_cn_finance_cache(as_of, q_cache)

    deep_wcodes = [disp_to_wc[m.ticker] for m in to_enrich]
    kl_map = _batch_westock_klines(deep_wcodes, as_of, limit=65)
    miss_kl = [(m.ticker, disp_to_wc[m.ticker]) for m in to_enrich if disp_to_wc[m.ticker] not in kl_map]
    if miss_kl:
        print(f"  [A股K线兜底] load_ohlcv 并发补齐 {len(miss_kl)} 只日线...", flush=True)
        kl_map.update(_fill_cn_missing_klines(miss_kl, as_of))

    enriched: dict[str, StockMetrics] = {}
    failed_records: list[dict[str, str]] = []
    yf_fb_cnt = 0
    for m in to_enrich:
        wc = disp_to_wc[m.ticker]
        rec = q_cache.get(wc)
        res_m = _apply_cn_fin_record(m, rec, kl_map.get(wc, ()))
        enriched[m.ticker] = res_m
        if rec and rec.get("src") == "yfinance":
            yf_fb_cnt += 1
        if not res_m.deep_audited:
            failed_records.append({"market": "CN", "ticker": m.ticker, "reason": "westock+yfinance三表均解析为空"})
    return enriched, failed_records, yf_fb_cnt


def fetch_cn_metrics(
    *,
    pool: str = "hs300_plus",
    tickers: list[str] | None = None,
    as_of: str | None = None,
    deep_limit: int = 0,
    no_hithink: bool = False,
    refresh: bool = False,
) -> tuple[list[StockMetrics], dict[str, Any]]:
    """全池批量快照 + 分层深度审计 A 股候选池（默认沪深300+四预设合并全量深检）。"""
    as_of = as_of or _clock.as_of_date(None, _clock.CN_TZ)
    if not WESTOCK.exists():
        return [], {"market": "CN", "error": f"westock CLI 不存在: {WESTOCK}"}

    pairs, pool_fallback = _resolve_cn_pool(pool, tickers)
    eff_lim = 0 if tickers else deep_limit
    seed = ",".join(sorted(p[0] for p in pairs)) + f"|lim={eff_lim}|ht={not no_hithink}"
    cpath = _cache_path("cn", pool if not tickers else "custom", as_of, seed)
    if not refresh:
        cached = _load_cached_with_schema(cpath, {RADAR_CACHE_SCHEMA, RADAR_CACHE_SCHEMA - 1})
        if cached is not None:
            c_items, c_meta, c_sch = cached
            if c_sch == RADAR_CACHE_SCHEMA:
                return c_items, c_meta
            upgraded = _enrich_statement_quality_batch(c_items, as_of)
            _save_cached(cpath, upgraded, c_meta)
            return upgraded, c_meta

    print(f"  [A股池] {pool} 共 {len(pairs)} 只，正在批量拉取行情/档案/同花顺估值...", flush=True)
    cn_10y, bench_20d, pb_pct_map = _fetch_cn_macro_and_bench(as_of)
    ht_map = _batch_hithink_valuations(pairs, enabled=not no_hithink)
    quote_map = _batch_westock_quotes(pairs, as_of)
    prof_map = _batch_westock_profiles(pairs)

    fast_items: list[StockMetrics] = []
    disp_to_wc: dict[str, str] = {}
    failed_records: list[dict[str, str]] = []
    for disp, wc in pairs:
        q = quote_map.get(wc)
        if not q:
            failed_records.append({"market": "CN", "ticker": disp, "reason": "westock.quote无返回"})
            continue
        disp_to_wc[disp] = wc
        fast_items.append(
            _build_cn_fast_metric(disp, q, prof_map.get(wc, {}), bench_20d, pb_pct_map.get(wc), ht_map.get(disp))
        )

    to_enrich = list(fast_items) if tickers else _select_cn_deep_subset(fast_items, deep_limit)
    print(f"  [A股深检] 快照 {len(fast_items)}/{len(pairs)}，无损初筛待深检 {len(to_enrich)} 只...", flush=True)
    enriched: dict[str, StockMetrics] = {}
    yf_fb_cnt = 0
    if to_enrich:
        enriched, deep_fails, yf_fb_cnt = _fetch_cn_deep_stage(to_enrich, disp_to_wc, as_of, refresh=refresh)
        failed_records.extend(deep_fails)

    final_items = _enrich_statement_quality_batch([enriched.get(m.ticker, m) for m in fast_items], as_of, refresh=refresh)
    meta = {
        "market": "CN",
        "pool": pool if not tickers else "custom",
        "pool_fallback": pool_fallback,
        "universe_size": len(pairs),
        "snapshot_count": len(final_items),
        "deep_audited": sum(1 for x in final_items if x.deep_audited),
        "cn_finance_yf_fallback": yf_fb_cnt,
        "failed_count": len(failed_records),
        "failed_records": failed_records,
        "bench_20d_pct": bench_20d,
        "cn_rf_yield_pct": cn_10y,
        "hithink_matched": sum(1 for x in final_items if "hithink" in x.data_sources),
    }
    _save_cached(cpath, final_items, meta)
    return final_items, meta
