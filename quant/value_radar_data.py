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

import datetime as dt
import hashlib
import json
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

import numpy as np
import pandas as pd
import yfinance as yf

from quant.edgar_fundamentals import (
    _annual_chain as _edgar_annual_chain,
    _annual_growth_n as _edgar_annual_growth_n,
    _dedupe_by_end as _edgar_dedupe_by_end,
    _latest_instant as _edgar_latest_instant,
    _pick_series as _edgar_pick_series,
    cumulative_split_factor as _edgar_split_factor,
    fetch_facts as _edgar_fetch_facts,
    get_point_in_time,
)
from quant.stock_pools import (
    SP_500_CORE,
    get_latest_nasdaq_100,
    get_latest_sp400,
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
    MIN_TURNOVER_US_USD,
    REIT_MIN_DIV_PCT,
    VALUE_MAX_PE_CORE,
    VALUE_MAX_PE_FIN,
    VALUE_MAX_PE_FIN_US,
    VALUE_MIN_DIV_PCT,
    StockMetrics,
    classify_sector_bucket,
    effective_pe,
)
from quant.value_radar_models import (
    INS_MAX_PE_CN,
    INS_MAX_PE_US,
    classify_valuation_model,
    normalize_cn_sector_name,
)
from quant.value_radar_pro_enrich import (
    enrich_cn_consensus_batch,
    enrich_sector_special_batch,
    enrich_us_forward_growth,
    parse_cn_insurer_fields,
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
RADAR_CACHE_SCHEMA = 12
STMT_QUALITY_VER = 4
CN_FIN_CACHE_VER = 5

# 标普指数外的主流美股上市全球龙头、中概 ADR 与高流动性成长代表（补齐 TSM/ASML/NVO/BABA/PDD 等盲区）
US_GLOBAL_ADR_EXTRAS: tuple[str, ...] = (
    "TSM", "ASML", "NVO", "SAP", "SONY", "TM", "SHOP", "MELI", "SE", "NU",
    "PDD", "BABA", "JD", "BIDU", "NTES", "TCOM", "BEKE",
    "BHP", "RIO", "VALE", "UL", "DEO", "SNY", "AZN", "GSK", "NVS",
    "SHEL", "TTE", "BP", "HSBC", "RY", "TD", "BN",
    "ARM", "MRVL", "TEAM", "ZS", "NET", "SNOW", "DDOG", "MDB",
    "SPOT", "SOFI", "HOOD", "TOST", "DUOL", "ONON", "VRT", "TRI",
)
_US_ADR_SET = frozenset(US_GLOBAL_ADR_EXTRAS)
# 全球 ADR / 标普外核心美股静态行业兜底表（防 yfinance 限流缺 sector 时将 HSBC/TCOM 错分入 core）
_US_ADR_SECTOR_FALLBACK: dict[str, tuple[str, str]] = {
    "TSM": ("Technology", "Semiconductors"), "ASML": ("Technology", "Semiconductor Equipment & Materials"),
    "NVO": ("Healthcare", "Drug Manufacturers - General"), "SAP": ("Technology", "Software - Application"),
    "SONY": ("Technology", "Consumer Electronics"), "TM": ("Consumer Cyclical", "Auto Manufacturers"),
    "SHOP": ("Technology", "Software - Application"), "MELI": ("Consumer Cyclical", "Internet Retail"),
    "SE": ("Consumer Cyclical", "Internet Retail"), "NU": ("Financial Services", "Banks - Regional"),
    "PDD": ("Consumer Cyclical", "Internet Retail"), "BABA": ("Consumer Cyclical", "Internet Retail"),
    "JD": ("Consumer Cyclical", "Internet Retail"), "BIDU": ("Communication Services", "Internet Content & Information"),
    "NTES": ("Communication Services", "Electronic Gaming & Multimedia"), "TCOM": ("Consumer Cyclical", "Travel Services"),
    "BEKE": ("Real Estate", "Real Estate Services"),
    "BHP": ("Basic Materials", "Other Industrial Metals & Mining"), "RIO": ("Basic Materials", "Other Industrial Metals & Mining"),
    "VALE": ("Basic Materials", "Other Industrial Metals & Mining"),
    "UL": ("Consumer Defensive", "Household & Personal Products"), "DEO": ("Consumer Defensive", "Beverages - Wineries & Distilleries"),
    "SNY": ("Healthcare", "Drug Manufacturers - General"), "AZN": ("Healthcare", "Drug Manufacturers - General"),
    "GSK": ("Healthcare", "Drug Manufacturers - General"), "NVS": ("Healthcare", "Drug Manufacturers - General"),
    "SHEL": ("Energy", "Oil & Gas Integrated"), "TTE": ("Energy", "Oil & Gas Integrated"),
    "BP": ("Energy", "Oil & Gas Integrated"),
    "HSBC": ("Financial Services", "Banks - Diversified"), "RY": ("Financial Services", "Banks - Diversified"),
    "TD": ("Financial Services", "Banks - Diversified"), "BN": ("Financial Services", "Asset Management"),
    "ARM": ("Technology", "Semiconductors"), "MRVL": ("Technology", "Semiconductors"),
    "TEAM": ("Technology", "Software - Application"), "ZS": ("Technology", "Software - Infrastructure"),
    "NET": ("Technology", "Software - Infrastructure"), "SNOW": ("Technology", "Software - Application"),
    "DDOG": ("Technology", "Software - Application"), "MDB": ("Technology", "Software - Infrastructure"),
    "SPOT": ("Communication Services", "Internet Content & Information"),
    "SOFI": ("Financial Services", "Credit Services"), "HOOD": ("Financial Services", "Capital Markets"),
    "TOST": ("Technology", "Software - Infrastructure"), "DUOL": ("Technology", "Software - Application"),
    "ONON": ("Consumer Cyclical", "Footwear & Accessories"), "VRT": ("Industrials", "Electrical Equipment & Parts"),
    "TRI": ("Industrials", "Specialty Business Services"),
}

# Wikipedia GICS 大类名 → yfinance 标准大类名归一化，避免 compute_sector_medians 把同一行业劈成两半
_GICS_TO_YF_SECTOR: dict[str, str] = {
    "Information Technology": "Technology",
    "Health Care": "Healthcare",
    "Financials": "Financial Services",
    "Consumer Discretionary": "Consumer Cyclical",
    "Consumer Staples": "Consumer Defensive",
    "Materials": "Basic Materials",
}
# 标普 500 指数池去重与异常代码清洗（保留投票权/主流动股本，剔除双股本副股与无行情衍生代码）
_US_POOL_DROP_DUPS = frozenset({"GOOG", "FOX", "NWS", "FDXF", "HONA"})


def atomic_write_text(path: Path, content: str) -> None:
    """进程/线程安全的原子写盘（同目录临时文件 + `os.replace`，防并发写截断 JSON）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                log_gap("value_radar.atomic_tmp_cleanup", exc)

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
    for f in sorted(keep.parent.glob(f"{prefix}*.json")):
        if f.name == keep.name or removed >= 15:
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


def _load_same_day_ticker_items(market: str, as_of: str) -> dict[str, StockMetrics]:
    """跨池复用当日已核验单票缓存（仅限当前 schema 版本，防止旧口径脏缓存跨池污染）。"""
    out: dict[str, StockMetrics] = {}
    prefix = f"value_radar_{market.lower()}_"
    for p in CACHE_DIR.glob(f"{prefix}*_{as_of}_*.json"):
        res = _load_cached_with_schema(p, {RADAR_CACHE_SCHEMA})
        if res is None:
            continue
        items, meta, _sch = res
        if int(meta.get("failed_count") or 0) > 0:
            continue
        for m in items:
            out.setdefault(m.ticker, m)
    return out


def _load_cached(path: Path) -> tuple[list[StockMetrics], dict[str, Any]] | None:
    res = _load_cached_with_schema(path, {RADAR_CACHE_SCHEMA})
    if res is None:
        return None
    items, meta, _ = res
    if int(meta.get("failed_count") or 0) > 0:
        return None  # 含失败记录的缓存不静默固化，下次运行自动重拉补齐
    return items, meta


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
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False))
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


_FIN_CCY_TO_USD_FALLBACK: dict[str, float] = {
    "USD": 1.0, "CNY": 0.138, "RMB": 0.138, "TWD": 0.031, "JPY": 0.0064,
    "EUR": 1.08, "GBP": 1.27, "DKK": 0.145, "CAD": 0.72, "CHF": 1.13,
    "BRL": 0.17, "AUD": 0.65, "HKD": 0.128, "KRW": 0.00072, "SEK": 0.095,
    "NOK": 0.091, "MXN": 0.050, "INR": 0.0118, "SGD": 0.74, "ILS": 0.27,
}
_FX_LIVE_CACHE: dict[str, float] = {"USD": 1.0}
_FX_LOCK = threading.Lock()


def _fx_to_usd(fin_ccy: Any, trade_ccy: Any = "USD") -> float:
    """将美股 ADR 的财报币种（如 CNY/TWD/JPY/DKK/EUR）换算为交易币种 USD，消除跨币种 FCF 虚高。"""
    fc = str(fin_ccy or "").strip().upper()
    tc = str(trade_ccy or "USD").strip().upper()
    if not fc or fc == tc:
        return 1.0
    if tc != "USD":
        return 1.0
    with _FX_LOCK:
        if fc in _FX_LIVE_CACHE:
            return _FX_LIVE_CACHE[fc]
    rate: float | None = None
    try:
        h = yf.Ticker(f"{fc}USD=X").history(period="5d")
        if h is not None and not h.empty and "Close" in h.columns:
            v = float(h["Close"].dropna().iloc[-1])
            if v > 0:
                rate = v
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.fx.{fc}", exc)
    if rate is None:
        rate = _FIN_CCY_TO_USD_FALLBACK.get(fc, 1.0)
    with _FX_LOCK:
        _FX_LIVE_CACHE[fc] = rate
    return rate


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
        raw = get_latest_nasdaq_100()
    elif key == "sp500":
        raw = get_latest_sp500()
    elif key == "sp900_plus":
        raw = list(dict.fromkeys([
            *get_latest_sp500(),
            *get_latest_sp400(),
            *get_latest_nasdaq_100(),
            *US_GLOBAL_ADR_EXTRAS,
        ]))
    elif key == "sp1500":
        raw = list(dict.fromkeys([*get_latest_sp1500(), *US_GLOBAL_ADR_EXTRAS]))
    else:
        raw = list(SP_500_CORE)
    # 指数池去重双股本副股（留 GOOGL/FOXA/NWSA）并剔除无行情异常代码（FDXF/HONA）
    return [t for t in raw if t not in _US_POOL_DROP_DUPS]


def _fetch_us_benchmark(as_of: str) -> tuple[float | None, float | None]:
    """获取美股 SPY 近 20 日涨跌幅与截至 `as_of` 的 10Y 美债收益率(^TNX)。"""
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
        d_as = dt.date.fromisoformat(as_of)
        start_s = (d_as - dt.timedelta(days=15)).isoformat()
        end_s = (d_as + dt.timedelta(days=1)).isoformat()
        tnx = yf.Ticker("^TNX").history(start=start_s, end=end_s)
        if tnx is None or tnx.empty:
            tnx = yf.Ticker("^TNX").history(period="5d")
        if tnx is not None and not tnx.empty and "Close" in tnx.columns:
            idx_d = [str(i)[:10] for i in tnx.index]
            vals = [float(v) for d, v in zip(idx_d, tnx["Close"]) if d <= as_of and pd.notna(v)]
            if vals:
                us_10y = round(vals[-1], 3)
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


def _fetch_us_unadj_date_closes(
    ticker: str, as_of: str, fallback: list[tuple[str, float]]
) -> list[tuple[str, float]]:
    """拉取美股 `auto_adjust=False` 仅拆股复权收盘序列（不扣股息），消除高息股 5Y PB 分位虚高漂移。"""
    try:
        raw_h = yf.Ticker(ticker).history(period="5y", auto_adjust=False)
        if raw_h is not None and not raw_h.empty and "Close" in raw_h.columns:
            pts = [
                (str(idx)[:10], float(val))
                for idx, val in raw_h["Close"].dropna().items()
                if str(idx)[:10] <= as_of and float(val) > 0
            ]
            if len(pts) >= 200:
                return pts
    except Exception as exc:  # noqa: BLE001
        log_gap(f"value_radar.us_pb5y_rawpx.{ticker}", exc)
    return fallback


def _compute_us_pb_pct_5y(
    ticker: str,
    as_of: str,
    date_closes: list[tuple[str, float]],
    facts: dict[str, Any],
) -> float | None:
    """纯离线：用 SEC EDGAR 时点净资产/股本（严格期别对齐）+ 传入价格序列计算美股 5 年 PB 分位。"""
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
        # 严格校验股本/净资产期别新鲜度，防止 BRK-B(2011)/V(2010) 拿十年前陈旧股本算 PB
        try:
            d_pt = dt.date.fromisoformat(d_str)
            d_eq = dt.date.fromisoformat(str(eq_rec.get("end", ""))[:10])
            d_sh = dt.date.fromisoformat(str(sh_rec.get("end", ""))[:10])
            if abs((d_pt - d_eq).days) > 220 or abs((d_eq - d_sh).days) > 180:
                return None
        except ValueError:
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
    """用 EDGAR 连续年度净利与精确同财年期末净资产（`filed <= as_of`）计算美股 5 年 ROE 中位数（%）。"""
    if not facts:
        return None
    _tag, by_end, chain = _edgar_annual_chain(facts, "net_income", as_of, 5)
    if len(chain) < 3:
        return None
    _etag, eq_rows = _edgar_pick_series(facts, "equity", "USD", None, as_of)
    eq_by_end = _edgar_dedupe_by_end(eq_rows) if eq_rows else {}
    if not eq_by_end:
        return None

    def _match_eq(target_end: str) -> float | None:
        rec = eq_by_end.get(target_end)
        if rec is None:
            try:
                td = dt.date.fromisoformat(target_end)
                near = [
                    (abs((dt.date.fromisoformat(k) - td).days), v)
                    for k, v in eq_by_end.items()
                    if abs((dt.date.fromisoformat(k) - td).days) <= 15
                ]
                if near:
                    rec = min(near, key=lambda x: x[0])[1]
            except ValueError:
                return None
        return _sfloat((rec or {}).get("val"))

    roes: list[float] = []
    for end_d in chain[:5]:
        ni_v = _sfloat((by_end.get(end_d) or {}).get("val"))
        eq_v = _match_eq(end_d)
        if ni_v is not None and eq_v and eq_v > 0:
            r = (ni_v / eq_v) * 100.0
            if -100.0 < r < 300.0:
                roes.append(r)
    if len(roes) < 3:
        return None
    roes.sort()
    return round(roes[len(roes) // 2], 1)


def _is_us_info_usable(info: dict[str, Any], *, require_equity: bool) -> bool:
    """判定 yfinance `.info` 是否非空壳（防限流返回半空 dict 伪装成“亏损/无PE”）。"""
    if not isinstance(info, dict) or not info:
        return False
    has_name = bool(str(info.get("shortName") or info.get("longName") or "").strip())
    if not has_name:
        return False
    if require_equity:
        mc = _sfloat(info.get("marketCap"))
        return mc is not None and mc > 0
    return any(
        (_sfloat(info.get(k)) or 0.0) > 0
        for k in ("totalAssets", "navPrice", "regularMarketPrice", "previousClose")
    )


def _is_us_info_complete(info: dict[str, Any], *, require_equity: bool) -> bool:
    if not _is_us_info_usable(info, require_equity=require_equity):
        return False
    if not require_equity:
        return _sfloat(info.get("totalAssets")) is not None or _sfloat(info.get("navPrice")) is not None
    has_sec = bool(str(info.get("sector") or info.get("industry") or "").strip())
    has_metric = any(
        _sfloat(info.get(k)) is not None
        for k in ("returnOnEquity", "profitMargins", "trailingPE")
    )
    return has_sec and has_metric


def _fetch_us_info_with_retry(
    ticker: str, *, require_equity: bool = True
) -> tuple[dict[str, Any] | None, str | None]:
    """拉取 yfinance `.info` 并做完整性校验（空壳重试 3 次，仍为空壳则如实报错入 failed_records）。"""
    last_err = "yfinance.info返回空壳(缺名称或市值/净值)"
    best_usable: dict[str, Any] | None = None
    for attempt in range(3):
        try:
            info = yf.Ticker(ticker).info or {}
            if _is_us_info_complete(info, require_equity=require_equity):
                return info, None
            if _is_us_info_usable(info, require_equity=require_equity):
                best_usable = info
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {str(exc)[:60]}"
            log_gap(f"value_radar.us_info.{ticker}", exc)
        if attempt < 2:
            time.sleep(0.8 * (attempt + 1))
    if best_usable is not None:
        return best_usable, None
    return None, last_err


def _normalize_gics_sector(sec: str) -> str:
    """将 Wikipedia GICS 大类名归一化为 yfinance 标准行业大类名，杜绝行业中位数劈裂。"""
    s = (sec or "").strip()
    return _GICS_TO_YF_SECTOR.get(s, s)


def _load_sp500_gics_map() -> dict[str, tuple[str, str]]:
    """加载标普 500 + 标普 400 官方 GICS 行业映射（归一化至 yfinance 大类 + 原子缓存，消除未分类）。"""
    cache_p = CACHE_DIR / "sp900_gics.json"
    if cache_p.is_file() and (time.time() - cache_p.stat().st_mtime) < 30 * 86400:
        try:
            raw = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and len(raw) >= 400:
                return {
                    str(k): (_normalize_gics_sector(str(v[0])), str(v[1]))
                    for k, v in raw.items()
                    if isinstance(v, list) and len(v) >= 2
                }
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar.sp900_gics_load", exc)
    out: dict[str, tuple[str, str]] = {}
    old_p = CACHE_DIR / "sp500_gics.json"
    if old_p.is_file():
        try:
            for k, v in (json.loads(old_p.read_text(encoding="utf-8")) or {}).items():
                if isinstance(v, list) and len(v) >= 2:
                    out[str(k)] = (_normalize_gics_sector(str(v[0])), str(v[1]))
        except (OSError, ValueError, TypeError):
            pass
    try:
        import io

        import requests

        urls = (
            "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
            "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies",
        )
        for url in urls:
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                    timeout=15,
                )
                resp.raise_for_status()
                for tbl in pd.read_html(io.StringIO(resp.text)):
                    if "Symbol" in tbl.columns and "GICS Sector" in tbl.columns:
                        sub_col = "GICS Sub-Industry" if "GICS Sub-Industry" in tbl.columns else "GICS Sector"
                        for sym, sec, sub in zip(tbl["Symbol"], tbl["GICS Sector"], tbl[sub_col]):
                            tk = str(sym).strip().upper().replace(".", "-")
                            if tk and pd.notna(sec):
                                sec_n = _normalize_gics_sector(str(sec).strip())
                                out[tk] = (sec_n, str(sub).strip() if pd.notna(sub) else sec_n)
                        break
            except Exception as exc:  # noqa: BLE001
                log_gap(f"value_radar.gics_fetch.{url[-12:]}", exc)
        if out:
            atomic_write_text(cache_p, json.dumps({k: [v[0], v[1]] for k, v in out.items()}, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        log_gap("value_radar.sp900_gics_fetch", exc)
    return out


def _fetch_one_us_fast(
    ticker: str,
    as_of: str,
    bench_20d: float | None,
    gics_map: dict[str, tuple[str, str]] | None = None,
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
    fin_fx = _fx_to_usd(info.get("financialCurrency"), info.get("currency"))
    ocf_ni = round(ocf / ni, 2) if (ocf is not None and ni and ni > 0) else None
    fcf_yield = round((fcf * fin_fx / mc) * 100.0, 2) if (fcf is not None and mc and mc > 0) else None
    roe = _sfloat(info.get("returnOnEquity"))
    margin = _sfloat(info.get("profitMargins"))
    gm = _sfloat(info.get("grossMargins"))
    rg = _sfloat(info.get("revenueGrowth"))
    eg = _sfloat(info.get("earningsGrowth"))
    payout = _sfloat(info.get("payoutRatio"))

    gics_sec, gics_ind = (gics_map or {}).get(ticker, _US_ADR_SECTOR_FALLBACK.get(ticker, ("", "")))
    raw_pb = _sfloat(info.get("priceToBook"))
    if fin_fx != 1.0 and raw_pb is not None and raw_pb > 30.0:
        raw_pb = None  # ADR 原股/存托股折算失真（如 TSM 66x / ASML 1190x），留给三表按汇率重算
    pe_ttm_v = _sfloat(info.get("trailingPE"))
    pe_fwd_v = _sfloat(info.get("forwardPE"))
    if pe_fwd_v is not None and not (0.5 <= pe_fwd_v <= 500.0):
        pe_fwd_v = None
    # ADR 跨币种 pe_fwd 错配护栏（防 Yahoo 用 USD 股价 ÷ CNY/JPY 预测 EPS 产出 0.9x~1.5x 脏值）
    if pe_fwd_v is not None and pe_ttm_v and pe_ttm_v > 0:
        fx_mismatch = (
            fin_fx < 0.5
            and (pe_fwd_v < 3.0 or abs(pe_fwd_v / (pe_ttm_v * fin_fx) - 1.0) <= 0.45)
        )
        extreme_drop = (pe_fwd_v / pe_ttm_v < 0.25 and pe_fwd_v < 3.5)
        if fx_mismatch or extreme_drop:
            pe_fwd_v = None
    fwd_eps = _sfloat(info.get("forwardEps"))
    trail_eps = _sfloat(info.get("trailingEps"))
    fwd_g: float | None = None
    if pe_fwd_v is not None:
        if fwd_eps is not None and trail_eps and trail_eps > 0 and fwd_eps > 0:
            # 确认 forwardEps 与 price/pe_fwd 处于同一币种量级（防 CNY EPS vs USD price 虚高 +159%）
            eps_fx_ok = (price is None or price <= 0) or (0.5 <= (price / fwd_eps) / pe_fwd_v <= 2.0)
            if eps_fx_ok:
                fwd_g = round(max(-95.0, min(300.0, (fwd_eps / trail_eps - 1.0) * 100.0)), 1)
        if fwd_g is None and pe_ttm_v and pe_ttm_v > 0:
            fwd_g = round(max(-95.0, min(300.0, (pe_ttm_v / pe_fwd_v - 1.0) * 100.0)), 1)
    an_raw = _sfloat(info.get("numberOfAnalystOpinions"))
    analysts_v = int(an_raw) if (an_raw is not None and an_raw > 0) else None
    return StockMetrics(
        ticker=ticker,
        market="US",
        name=str(info.get("shortName") or info.get("longName") or ticker),
        sector=str(info.get("sector") or gics_sec or ""),
        industry=str(info.get("industry") or gics_ind or ""),
        price=price,
        market_cap=mc,
        daily_turnover=daily_to,
        pe_ttm=pe_ttm_v,
        pe_norm=None,
        pe_fwd=pe_fwd_v,
        fwd_eps_growth_pct=fwd_g,
        analyst_count=analysts_v,
        pb=raw_pb,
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
        fin_to_usd_fx=fin_fx,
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
    fcf_ex_sbc_y = m.fcf_ex_sbc_yield_pct
    ocf_ni = m.ocf_ni_ratio
    roic_pct = m.roic_pct
    sources = list(m.data_sources)

    try:
        eq = verify_us_earnings_quality(m.ticker)
        eq_ok = bool(eq.get("ok"))
        eq_reasons = tuple(eq.get("reasons") or ())
        eq_warns = tuple(eq.get("warns") or ())
        fx = m.fin_to_usd_fx if m.fin_to_usd_fx > 0 else 1.0
        # 同口径换算正常化 PE：优先用无量纲税率倍率与无量纲非经常项占比，彻底免疫 ADR 跨币种失真（如 PDD 1.31x / NTES 1.84x）
        p_norm_cands: list[float] = []
        pe_rep_fy = _sfloat(eq.get("pe_rep"))
        pe_norm_fy = _sfloat(eq.get("pe_norm"))
        if m.pe_ttm and m.pe_ttm > 0 and pe_rep_fy and pe_rep_fy > 0 and pe_norm_fy and pe_norm_fy > 0:
            tax_mult = pe_norm_fy / pe_rep_fy
            if 1.02 <= tax_mult <= 10.0:
                p_norm_cands.append(m.pe_ttm * tax_mult)
        gain_src = str(eq.get("gain_src") or "")
        pe_ex_g = _sfloat(eq.get("pe_ex_gain"))
        g_share = _sfloat(eq.get("gain_ni_share"))
        if m.pe_ttm and m.pe_ttm > 0 and g_share is not None and 0.05 <= g_share < 0.90:
            p_norm_cands.append(m.pe_ttm / (1.0 - g_share))
        elif gain_src.startswith("TTM") and pe_ex_g and pe_ex_g > 0:
            pe_ex_g_usd = pe_ex_g / fx
            if 1.0 <= pe_ex_g_usd <= 1000.0:
                p_norm_cands.append(pe_ex_g_usd)
        p_norm_valid = [v for v in p_norm_cands if 1.0 <= v <= 1000.0]
        if p_norm_valid:
            pe_norm = round(max(p_norm_valid), 2)
        if isinstance(eq.get("sbc_oi"), (int, float)):
            sbc_oi = round(float(eq["sbc_oi"]) * 100.0, 1)
        if isinstance(eq.get("mc_fcf_sbc"), (int, float)):
            mc_fcf_sbc = round(float(eq["mc_fcf_sbc"]) / fx, 1)
        mc_ref = _sfloat(eq.get("mc")) or m.market_cap
        eq_fcf = _sfloat(eq.get("fcf"))
        eq_sbc = _sfloat(eq.get("sbc"))
        eq_ocf = _sfloat(eq.get("ocf"))
        eq_ni = _sfloat(eq.get("ni"))
        if eq_fcf is not None and mc_ref and mc_ref > 0:
            fcf_yield = round((eq_fcf * fx / mc_ref) * 100.0, 2)
            if eq_sbc is not None and eq_sbc > 0:
                fcf_ex_sbc_y = round(((eq_fcf - eq_sbc) * fx / mc_ref) * 100.0, 2)
        if eq_ocf is not None and eq_ni and eq_ni > 0:
            ocf_ni = round(eq_ocf / eq_ni, 2)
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
            if not ed.get("assets_end") or ed.get("liabilities_end") == ed.get("assets_end"):
                assets_v = float(ed["assets"])
                if assets_v > 0:
                    debt_assets = round(float(ed["liabilities"]) / assets_v * 100.0, 1)
        if pb_pct_5y is None and date_closes:
            raw_dc = _fetch_us_unadj_date_closes(m.ticker, as_of, date_closes)
            pb_pct_5y = _compute_us_pb_pct_5y(m.ticker, as_of, raw_dc, facts)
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
        "fcf_ex_sbc_yield_pct": fcf_ex_sbc_y,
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


def _bucket_max_pe(bucket: str, market: str = "CN", vmodel: str = "") -> float | None:
    """各赛道数学无损 PE 上限（`effective_pe = max(pe_ttm, pe_norm) >= pe_ttm`，超上限必落选）。"""
    if bucket == "reit":
        return None
    if vmodel == "insurance":
        return INS_MAX_PE_US if market == "US" else INS_MAX_PE_CN
    if bucket == "financial":
        return VALUE_MAX_PE_FIN_US if market == "US" else VALUE_MAX_PE_FIN
    if bucket == "cyclical":
        return VALUE_MAX_PE_CORE
    return GARP_MAX_PE


def _needs_us_deep_audit(m: StockMetrics) -> bool:
    """数学无损初筛：仅跳过必败于 Layer-1 或双轨硬上限的标的，确保零漏选且深检提速。"""
    bucket = classify_sector_bucket(m.sector, m.industry, m.name, m.ticker)
    vmodel = classify_valuation_model(m.sector, m.industry, m.name, bucket, m.ticker)
    if m.market_cap is not None and m.market_cap < MIN_CAP_US_USD:
        return False
    if m.daily_turnover is not None and m.daily_turnover < MIN_TURNOVER_US_USD:
        return False
    if (m.pb is not None and m.pb <= 0) or (m.debt_equity_pct is not None and m.debt_equity_pct < 0):
        return False
    if bucket == "reit":
        return (m.div_yield_pct or 0.0) >= REIT_MIN_DIV_PCT
    max_pe = _bucket_max_pe(bucket, "US", vmodel)
    pe_eff = effective_pe(m)
    return not (pe_eff is None or pe_eff <= 0 or (max_pe is not None and pe_eff > max_pe))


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
        cached = _load_cached(cpath)
        if cached is not None:
            return cached

    bench_20d, us_10y = _fetch_us_benchmark(as_of)
    gics_map = _load_sp500_gics_map()
    reused_map = {} if refresh else _load_same_day_ticker_items("us", as_of)
    reused_items = [reused_map[tk] for tk in universe if tk in reused_map]
    to_fetch = [tk for tk in universe if tk not in reused_map]
    if reused_items:
        print(f"  [美股复用] 命中当日单票缓存 {len(reused_items)}/{len(universe)} 只，增量拉取 {len(to_fetch)} 只...", flush=True)
    fast_items: list[StockMetrics] = []
    dc_map: dict[str, list[tuple[str, float]]] = {}
    failed_records: list[dict[str, str]] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_fetch_one_us_fast, tk, as_of, bench_20d, gics_map): tk for tk in to_fetch}
        for done_n, fut in enumerate(as_completed(futs), start=1):
            tk = futs[fut]
            res, dcs, err = fut.result()
            if res is not None:
                fast_items.append(res)
                dc_map[tk] = dcs
            else:
                failed_records.append({"market": "US", "ticker": tk, "reason": err or "拉取失败"})
            if done_n % 100 == 0 or done_n == len(to_fetch):
                print(f"  [美股快照] {done_n}/{len(to_fetch)} (成功 {len(fast_items)} / 失败 {len(failed_records)})", flush=True)

    reused_ready: list[StockMetrics] = []
    reused_upgrade: list[StockMetrics] = []
    for m in reused_items:
        if not m.deep_audited and _needs_us_deep_audit(m):
            reused_upgrade.append(m)
        else:
            reused_ready.append(m)

    to_enrich = [m for m in (*fast_items, *reused_upgrade) if _needs_us_deep_audit(m)]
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

    new_final = _enrich_statement_quality_batch([enriched.get(m.ticker, m) for m in (*fast_items, *reused_upgrade)], as_of, refresh=refresh)
    final_items = enrich_us_forward_growth([*reused_ready, *new_final])
    final_items = enrich_sector_special_batch(final_items, as_of, refresh=refresh)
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
            prev_map: dict[str, float] = {}
            if pb_cache_p.is_file():
                try:
                    raw_prev = json.loads(pb_cache_p.read_text(encoding="utf-8"))
                    if raw_prev.get("as_of") == as_of:
                        prev_map = {str(k): float(v) for k, v in (raw_prev.get("map") or {}).items()}
                except (OSError, ValueError, TypeError):
                    prev_map = {}
            pb_pct_map = {**prev_map, **pb_pct_map}
            try:
                atomic_write_text(pb_cache_p, json.dumps({"as_of": as_of, "map": pb_pct_map}))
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
    elif key == "csi800_plus":
        merged = {
            p[0]: p
            for p in (
                *_fetch_cn_index_members("sh000300"),
                *_fetch_cn_index_members("sh000905"),
                *_fetch_cn_preset_members(80),
            )
        }
        live_pairs = list(merged.values())
    elif key == "hs300_plus":
        merged = {p[0]: p for p in (*_fetch_cn_index_members("sh000300"), *_fetch_cn_preset_members(80))}
        live_pairs = list(merged.values())
    else:
        live_pairs = _fetch_cn_preset_members(60)

    cp = _cn_pool_cache_path(key)
    if live_pairs:
        try:
            atomic_write_text(cp, json.dumps({"pairs": live_pairs}, ensure_ascii=False))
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


def _use_live_cn_quote(as_of: str) -> bool:
    """仅当基准日就是今天（CN 时区）时使用无 `--date` 实时快照；历史日期严格走 `--date` 杜绝前视偏差。"""
    try:
        return as_of == _clock.as_of_date(None, _clock.CN_TZ)
    except ValueError:
        return False


def _batch_westock_quotes(pairs: list[tuple[str, str]], as_of: str) -> dict[str, dict[str, str]]:
    """批量拉取全池 A 股行情快照（含限频退避、缺失补拉与 `high_52week` 完整保留）。"""
    out: dict[str, dict[str, str]] = {}
    all_codes = [wc for _, wc in pairs]
    prefer_live = _use_live_cn_quote(as_of)

    def _run_pass(codes: list[str], chunk_size: int, use_date: bool, pause_s: float) -> None:
        rl_hits = 0
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            cmd = ["quote", ",".join(chunk), "--date", as_of] if use_date else ["quote", ",".join(chunk)]
            raw = run_westock(cmd)
            if _is_westock_rate_limited(raw):
                rl_hits += 1
                time.sleep(min(12.0, 4.0 * rl_hits))
                raw = run_westock(cmd)
            h, rows = parse_md_table(raw)
            if h and rows and "code" in h:
                ci = h.index("code")
                for r in rows:
                    if ci < len(r) and r[ci]:
                        out[r[ci].strip().lower()] = dict(zip(h, r))
            if i + chunk_size < len(codes):
                time.sleep(pause_s)

    _run_pass(all_codes, chunk_size=25, use_date=not prefer_live, pause_s=1.0)
    for rnd, (csz, wait_s) in enumerate(((15, 2.0), (8, 2.5)), start=1):
        missing = [wc for wc in all_codes if wc not in out]
        if not missing:
            break
        time.sleep(wait_s)
        _run_pass(missing, chunk_size=csz, use_date=not prefer_live, pause_s=1.2 + 0.3 * rnd)
    still_missing = [wc for wc in all_codes if wc not in out]
    for wc in still_missing[:25]:
        time.sleep(0.8)
        cmd_one = ["quote", wc] if prefer_live else ["quote", wc, "--date", as_of]
        h, rows = parse_md_table(run_westock(cmd_one))
        if h and rows:
            out[wc] = dict(zip(h, rows[0]))
    return out


def _fetch_one_em_profile(wcode: str) -> dict[str, str] | None:
    """用东方财富 `RPT_F10_BASIC_ORGINFO` 并发拉取 A 股行业档案（免 REPORT_DATE 排序，比 westock 快 50 倍）。"""
    ex = wcode[:2].upper()
    if len(wcode) != 8 or ex not in ("SH", "SZ", "BJ"):
        return None
    sec = f"{wcode[2:]}.{ex}"
    try:
        rows = _em_query_report(
            "RPT_F10_BASIC_ORGINFO", sec, "SECUCODE,SECURITY_NAME_ABBR,EM2016", 1, sort_col=None
        )
        if not rows:
            return None
        r = rows[0]
        raw_ind = str(r.get("EM2016") or "").strip()
        parts = [p.strip() for p in raw_ind.split("-") if p.strip()]
        if not parts:
            return None
        sector = parts[1] if (parts[0] == "金融" and len(parts) >= 2) else parts[0]
        sector = normalize_cn_sector_name(sector)
        return {
            "name": str(r.get("SECURITY_NAME_ABBR") or "").strip(),
            "sector": sector,
            "industry": normalize_cn_sector_name(parts[-1]),
        }
    except (OSError, ValueError, TypeError) as exc:
        log_gap(f"value_radar.em_profile.{wcode}", exc)
        return None


def _batch_westock_profiles(pairs: list[tuple[str, str]]) -> dict[str, dict[str, str]]:
    """批量拉取全池 A 股行业档案（`cn_profiles.json` 缓存 + 东财主源并发 + westock 兜底）。"""
    cache_p = CACHE_DIR / "cn_profiles.json"
    cached: dict[str, dict[str, str]] = {}
    if cache_p.is_file():
        try:
            raw = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cached = {str(k).lower(): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar.cn_profiles_load", exc)

    out: dict[str, dict[str, str]] = {}
    for _, wc in pairs:
        if wc in cached:
            rec_c = dict(cached[wc])
            if rec_c.get("sector"):
                rec_c["sector"] = normalize_cn_sector_name(rec_c["sector"])
            if rec_c.get("industry"):
                rec_c["industry"] = normalize_cn_sector_name(rec_c["industry"])
            out[wc] = rec_c
    to_fetch = [wc for _, wc in pairs if wc not in out]
    updated = False

    if to_fetch:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(_fetch_one_em_profile, wc): wc for wc in to_fetch}
            for fut in as_completed(futs):
                wc = futs[fut]
                rec = fut.result()
                if rec:
                    out[wc] = rec
                    cached[wc] = rec
                    updated = True
        to_fetch = [wc for wc in to_fetch if wc not in out]

    def _run_pass(codes: list[str], chunk_size: int, pause_s: float) -> None:
        nonlocal updated
        rl_hits = 0
        for i in range(0, len(codes), chunk_size):
            chunk = codes[i:i + chunk_size]
            raw = run_westock(["profile", ",".join(chunk)])
            if _is_westock_rate_limited(raw):
                rl_hits += 1
                time.sleep(min(12.0, 4.0 * rl_hits))
                raw = run_westock(["profile", ",".join(chunk)])
            h, rows = parse_md_table(raw)
            if h and rows and "code" in h:
                ci = h.index("code")
                for r in rows:
                    if ci < len(r) and r[ci]:
                        wc = r[ci].strip().lower()
                        rec = dict(zip(h, r))
                        slim = {
                            "name": rec.get("name", ""),
                            "sector": normalize_cn_sector_name(rec.get("sector", "")),
                            "industry": normalize_cn_sector_name(rec.get("industry", "")),
                        }
                        out[wc] = slim
                        cached[wc] = slim
                        updated = True
            if i + chunk_size < len(codes):
                time.sleep(pause_s)

    if to_fetch:
        _run_pass(to_fetch, chunk_size=12, pause_s=1.2)
        for csz, wait_s in ((6, 2.5), (3, 3.0)):
            missing = [wc for wc in to_fetch if wc not in out]
            if not missing:
                break
            time.sleep(wait_s)
            _run_pass(missing, chunk_size=csz, pause_s=1.5)

    if updated:
        try:
            atomic_write_text(cache_p, json.dumps(cached, ensure_ascii=False))
        except OSError as exc:
            log_gap("value_radar.cn_profiles_save", exc)
    return out


def _adjust_intraday_cn_turnover(amount: float | None, as_of: str) -> float | None:
    """盘中运行无 `--date` 实时快照时按已交易分钟数折算全日成交额，防上午盘误杀流动性。"""
    if amount is None or amount <= 0:
        return amount
    try:
        now_cn = _clock.now(_clock.CN_TZ)
        if now_cn.date().isoformat() != as_of or now_cn.weekday() >= 5:
            return amount
        hm = now_cn.hour * 60 + now_cn.minute
        if hm < 9 * 60 + 35 or hm >= 14 * 60 + 55:
            return amount
        if hm <= 11 * 60 + 30:
            elapsed = max(hm - (9 * 60 + 30), 15)
        elif hm < 13 * 60:
            elapsed = 120
        else:
            elapsed = 120 + max(hm - 13 * 60, 1)
        scale = min(6.0, 240.0 / float(elapsed))
        return round(amount * scale, 2)
    except (ValueError, TypeError):
        return amount


def _build_cn_fast_metric(
    disp: str,
    quote: dict[str, str],
    prof: dict[str, str],
    bench_20d: float | None,
    pb_pct_5y: float | None,
    ht_val: dict[str, float | None] | None,
    as_of: str = "",
) -> StockMetrics:
    """由全池轻量快照组装 A 股 `StockMetrics`（`deep_audited=False`）。"""
    price = fnum(quote.get("price"), None)
    hi52 = fnum(quote.get("high_52week"), None)
    dd52 = round((price / hi52 - 1.0) * 100.0, 2) if (price and hi52 and hi52 > 0) else None
    raw_mc = fnum(quote.get("total_market_cap"), None)
    # westock quote 无 --date 时 total_market_cap 单位为「亿元」(如 19126.37)，带 --date 时为「元」(如 1.91e12)
    mc_cny = (raw_mc * 1e8) if (raw_mc is not None and 0 < raw_mc < 1e7) else raw_mc
    raw_to = fnum(quote.get("amount"), None)
    daily_to = _adjust_intraday_cn_turnover(raw_to, as_of) if as_of else raw_to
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
        market_cap=mc_cny,
        daily_turnover=daily_to,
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
    """加载季度原生 A 股三表缓存（仅接受最新版本 `westock`/`eastmoney` 年化 TTM 季报，严禁滞后/未年化脏记录）。"""
    path = _cn_finance_cache_path(as_of)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                str(k).lower(): dict(v)
                for k, v in raw.items()
                if isinstance(v, dict)
                and v.get("src") in ("westock", "eastmoney")
                and v.get("ver") == CN_FIN_CACHE_VER
            }
    except (OSError, ValueError, TypeError) as exc:
        log_gap("value_radar.cn_fin_cache_load", exc)
    return {}


def _save_cn_finance_cache(as_of: str, data: dict[str, dict[str, Any]]) -> None:
    native_only = {
        k: v
        for k, v in data.items()
        if isinstance(v, dict)
        and v.get("src") in ("westock", "eastmoney")
        and v.get("ver") == CN_FIN_CACHE_VER
    }
    if not native_only:
        return
    path = _cn_finance_cache_path(as_of)
    try:
        for old in path.parent.glob("cn_finance_*.json"):
            if old.name != path.name:
                try:
                    old.unlink()
                except OSError as exc:
                    log_gap("value_radar.cn_fin_cache_purge", exc)
        atomic_write_text(path, json.dumps(native_only, ensure_ascii=False))
    except OSError as exc:
        log_gap("value_radar.cn_fin_cache_save", exc)


_EM_MAINFINA_COLS = (
    "SECUCODE,REPORT_DATE,ROEJQ,ROIC,XSMLL,XSJLL,ZCFZL,INTEREST_DEBT_RATIO,BPS,TOTAL_SHARE,"
    "TOTALOPERATEREVE,OPERATE_PROFIT_PK,TAXRATE,PARENTNETPROFIT,KCFJCXSYJLR,TOTALOPERATEREVETZ,"
    "PARENTNETPROFITTZ,NETCASH_OPERATE_PK,FCFF_FORWARD,INTSTCOVRATE,"
    "TOTAL_ASSETS_PK,TOTAL_EQUITY_PK,LIABILITY,NONPERLOAN,BLDKBBL,NEWCAPITALADER,"
    "SOLVENCY_AR,NBV_LIFE,NBV_RATE,SURRENDER_RATE_LIFE"
)
_EM_CASHFLOW_COLS = "SECUCODE,REPORT_DATE,NETCASH_OPERATE,CONSTRUCT_LONG_ASSET"


def _em_ttm(by_d: dict[str, dict[str, Any]], d0: str, key: str) -> float | None:
    """按中国财报累计季报规则计算真实 TTM：`当期累计 + 上年年报 - 上年同期累计`（纯函数；缺同期返回 None）。"""
    v0 = _sfloat(by_d[d0].get(key))
    if v0 is None:
        return None
    if d0.endswith("-12-31"):
        return v0
    prev_yr = str(int(d0[:4]) - 1)
    v_ann = _sfloat((by_d.get(f"{prev_yr}-12-31") or {}).get(key))
    v_prev = _sfloat((by_d.get(f"{prev_yr}{d0[4:]}") or {}).get(key))
    if v_ann is not None and v_prev is not None:
        return v0 + v_ann - v_prev
    return None


def _annualize_ytd(val: float | None, report_date: str) -> float | None:
    """将 Q1/Q2/Q3 年初至今累计值按月数折算年化（仅在无法 TTM 滚动时作次级兜底）。"""
    if val is None or len(report_date) < 7:
        return val
    try:
        mo = int(report_date[5:7])
        if mo in (3, 6, 9):
            return val * (12.0 / mo)
    except ValueError:
        pass
    return val


def _em_nopat_avg_ic_roic(by_d: dict[str, dict[str, Any]], d0: str) -> float | None:
    """用 TTM 营业利润×(1-税率) ÷ 期初期末平均投入资本(权益+有息负债) 计算真实 ROIC（绝不对百分数比率做加减滚动）。"""
    r0 = by_d[d0]
    op_ttm = _em_ttm(by_d, d0, "OPERATE_PROFIT_PK")
    if op_ttm is None:
        return None
    tax_raw = _sfloat(r0.get("TAXRATE"))
    tax_r = min(max((tax_raw / 100.0) if tax_raw is not None else 0.18, 0.0), 0.35)

    def _ic_of(rec: dict[str, Any]) -> float | None:
        eq = _sfloat(rec.get("TOTAL_EQUITY_PK"))
        ta = _sfloat(rec.get("TOTAL_ASSETS_PK"))
        id_pct = _sfloat(rec.get("INTEREST_DEBT_RATIO"))
        if eq is None or eq <= 0:
            return None
        debt = (ta * max(id_pct, 0.0) / 100.0) if (ta and ta > 0 and id_pct is not None) else 0.0
        return eq + debt

    prev_y = str(int(d0[:4]) - 1)
    prev_rec = by_d.get(f"{prev_y}{d0[4:]}") or by_d.get(f"{prev_y}-12-31") or {}
    ic0, ic1 = _ic_of(r0), _ic_of(prev_rec)
    avg_ic = ((ic0 + ic1) / 2.0) if (ic0 and ic1) else ic0
    if avg_ic and avg_ic > 0:
        val = op_ttm * (1.0 - tax_r) / avg_ic * 100.0
        if -100.0 < val < 250.0:
            return val
    return None


def _em_ttm_fcf(
    by_d: dict[str, dict[str, Any]], d0: str, cf_rows: list[dict[str, Any]] | None, as_of: str
) -> float | None:
    """计算东财 TTM 自由现金流（优先 TTM `OCF - CapEx`，缺现金流表时回退 `FCFF_FORWARD`）。"""
    if cf_rows:
        cf_d = {
            str(r.get("REPORT_DATE") or "")[:10]: r
            for r in cf_rows
            if len(str(r.get("REPORT_DATE") or "")) >= 10
            and (not as_of or str(r.get("REPORT_DATE"))[:10] <= as_of)
        }
        if cf_d:
            cd0 = max(cf_d)
            c_ocf = _em_ttm(cf_d, cd0, "NETCASH_OPERATE")
            c_capex = _em_ttm(cf_d, cd0, "CONSTRUCT_LONG_ASSET")
            if c_ocf is not None and c_capex is not None:
                return c_ocf - c_capex
    return _em_ttm(by_d, d0, "FCFF_FORWARD")


def parse_eastmoney_cn_finance(
    rows: list[dict[str, Any]],
    as_of: str,
    cf_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """解析东方财富主指标+现金流双表为标准 TTM 财务字典（纯函数：NOPAT/AvgIC ROIC、TTM OCF-CapEx、TTM 扣非与 BPS 序列）。"""
    by_d: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        rd = str(r.get("REPORT_DATE") or "")[:10]
        if len(rd) == 10 and (not as_of or rd <= as_of):
            by_d[rd] = r
    if not by_d:
        return None
    d0 = max(by_d)
    r0 = by_d[d0]

    np_ttm = _em_ttm(by_d, d0, "PARENTNETPROFIT")
    cut_ttm = _em_ttm(by_d, d0, "KCFJCXSYJLR")
    if np_ttm is not None and cut_ttm and cut_ttm != 0:
        np_cut_ratio: float | None = round(np_ttm / cut_ttm, 2)
    else:
        np_own, np_cut = _sfloat(r0.get("PARENTNETPROFIT")), _sfloat(r0.get("KCFJCXSYJLR"))
        np_cut_ratio = round(np_own / np_cut, 2) if (np_own is not None and np_cut and np_cut != 0) else None

    ocf_ttm = _em_ttm(by_d, d0, "NETCASH_OPERATE_PK")
    ocf_ni = round(ocf_ttm / np_ttm, 2) if (ocf_ttm is not None and np_ttm and np_ttm > 0) else None
    fcf_ttm = _em_ttm_fcf(by_d, d0, cf_rows, as_of)
    roic_ttm = _em_nopat_avg_ic_roic(by_d, d0) or _annualize_ytd(_sfloat(r0.get("ROIC")), d0)

    def _parent_eq(rec: dict[str, Any]) -> float | None:
        bps, sh = _sfloat(rec.get("BPS")), _sfloat(rec.get("TOTAL_SHARE"))
        if bps and sh and bps > 0 and sh > 0:
            return bps * sh
        eq = _sfloat(rec.get("TOTAL_EQUITY_PK"))
        return eq if (eq and eq > 0) else None

    prev_y_rec = by_d.get(f"{int(d0[:4]) - 1}{d0[4:]}") or by_d.get(f"{int(d0[:4]) - 1}-12-31") or {}
    eq_now, eq_prev = _parent_eq(r0), _parent_eq(prev_y_rec)
    eq_avg = ((eq_now + eq_prev) / 2.0) if (eq_now and eq_prev) else eq_now
    roe_ttm = (
        round(np_ttm / eq_avg * 100.0, 2)
        if (np_ttm is not None and eq_avg and eq_avg > 0)
        else _annualize_ytd(_sfloat(r0.get("ROEJQ")), d0)
    )

    ann_dates = sorted((d for d in by_d if d.endswith("-12-31")), reverse=True)
    ann_roes = [v for d in ann_dates[:5] if (v := _sfloat(by_d[d].get("ROEJQ"))) is not None and -100.0 < v < 300.0]
    roe_med_5y = round(sorted(ann_roes)[len(ann_roes) // 2], 1) if len(ann_roes) >= 3 else None

    def _cagr3(key: str) -> float | None:
        if not ann_dates:
            return None
        d_new = ann_dates[0]
        d_old = f"{int(d_new[:4]) - 3}-12-31"
        v_new = _sfloat((by_d.get(d_new) or {}).get(key))
        v_old = _sfloat((by_d.get(d_old) or {}).get(key))
        if v_new is not None and v_old is not None and v_new > 0 and v_old > 0:
            return round(((v_new / v_old) ** (1.0 / 3.0) - 1.0) * 100.0, 2)
        return None

    bps_hist = [
        [d, round(v, 4)]
        for d in sorted(by_d)
        if (v := _sfloat(by_d[d].get("BPS"))) is not None and v > 0
    ]
    liab, eq_tot = _sfloat(r0.get("LIABILITY")), _sfloat(r0.get("TOTAL_EQUITY_PK"))
    de_pct = round(liab / eq_tot * 100.0, 2) if (liab is not None and eq_tot and eq_tot > 0) else None
    ic_v = _sfloat(r0.get("INTSTCOVRATE"))
    int_debt = _sfloat(r0.get("INTEREST_DEBT_RATIO"))
    # 银行资产质量字段：部分城商行(如江苏/长沙/常熟银行)三季报缺 NEWCAPITALADER，但半年报有披露，回溯近 2 期取最新有效值
    recent_dates = sorted(by_d, reverse=True)[:2]

    def _recent_pos(col: str) -> float | None:
        for dk in recent_dates:
            v = _sfloat(by_d[dk].get(col))
            if v is not None and v > 0:
                return v
        return None

    npl_v = _recent_pos("NONPERLOAN")
    prov_v = _recent_pos("BLDKBBL")
    car_v = _recent_pos("NEWCAPITALADER")
    ins_ext = parse_cn_insurer_fields(rows, as_of)
    return {
        "ver": CN_FIN_CACHE_VER,
        "src": "eastmoney",
        "report_date": d0,
        "roe_pct": round(roe_ttm, 2) if roe_ttm is not None else None,
        "roe_med_5y_pct": roe_med_5y,
        "roic_pct": round(roic_ttm, 2) if roic_ttm is not None else None,
        "net_margin_pct": round(v, 2) if (v := _sfloat(r0.get("XSJLL"))) is not None else None,
        "gross_margin_pct": round(v, 2) if (v := _sfloat(r0.get("XSMLL"))) is not None else None,
        "debt_assets_pct": round(v, 2) if (v := _sfloat(r0.get("ZCFZL"))) is not None else None,
        "interest_debt_assets_pct": round(int_debt, 2) if int_debt is not None else None,
        "debt_equity_pct": de_pct,
        "ocf_ni_ratio": ocf_ni,
        "fcf_raw": fcf_ttm,
        "payout_ratio_pct": None,
        "rev_cagr3_pct": _cagr3("TOTALOPERATEREVE"),
        "ni_cagr3_pct": _cagr3("PARENTNETPROFIT"),
        "rev_yoy_pct": round(v, 2) if (v := _sfloat(r0.get("TOTALOPERATEREVETZ"))) is not None else None,
        "ni_yoy_pct": round(v, 2) if (v := _sfloat(r0.get("PARENTNETPROFITTZ"))) is not None else None,
        "np_to_cut_ratio": np_cut_ratio,
        "interest_coverage": round(ic_v, 1) if (ic_v is not None and ic_v > 0) else None,
        "npl_ratio_pct": round(npl_v, 2) if (npl_v is not None and npl_v > 0) else None,
        "provision_coverage_pct": round(prov_v, 1) if (prov_v is not None and prov_v > 0) else None,
        "capital_adequacy_pct": round(car_v, 2) if (car_v is not None and car_v > 0) else None,
        "solvency_ratio_pct": ins_ext.get("solvency_ratio_pct"),
        "nbv_yoy_pct": ins_ext.get("nbv_yoy_pct"),
        "bps_hist": bps_hist,
    }


def _em_query_report(
    report: str, secucode: str, cols: str, page_size: int, *, sort_col: str | None = "REPORT_DATE"
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "reportName": report,
        "columns": cols,
        "filter": f'(SECUCODE="{secucode}")',
        "pageSize": page_size,
    }
    if sort_col:
        params["sortColumns"] = sort_col
        params["sortTypes"] = "-1"
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return (payload.get("result") or {}).get("data") or []


def _fetch_one_eastmoney_cn_finance(wcode: str, as_of: str) -> dict[str, Any] | None:
    """单票拉取东方财富主指标 + 现金流双表（含 1 次重试，零限流，确保真实 TTM FCF 与 TTM ROIC）。"""
    ex = "SH" if wcode.startswith("sh") else ("SZ" if wcode.startswith("sz") else "BJ")
    secucode = f"{wcode[2:]}.{ex}"
    for attempt in range(2):
        try:
            main_rows = _em_query_report("RPT_F10_FINANCE_MAINFINADATA", secucode, _EM_MAINFINA_COLS, 25)
            cf_rows: list[dict[str, Any]] = []
            try:
                cf_rows = _em_query_report("RPT_DMSK_FN_CASHFLOW", secucode, _EM_CASHFLOW_COLS, 12)
            except (OSError, ValueError, TypeError) as exc:
                log_gap(f"value_radar.eastmoney_cn_cf.{wcode}", exc)
            rec = parse_eastmoney_cn_finance(main_rows, as_of, cf_rows)
            if rec is not None:
                return rec
        except (OSError, ValueError, TypeError) as exc:
            if attempt == 1:
                log_gap(f"value_radar.eastmoney_cn_fin.{wcode}", exc)
            else:
                time.sleep(0.5)
    return None


def _batch_eastmoney_cn_finance(
    wcodes: list[str], as_of: str, *, on_batch: Any = None
) -> dict[str, dict[str, Any]]:
    """并发拉取东方财富原生 A 股最新季报（含扣非/ROIC/TTM现金流/5Y ROE，200 股约 8 秒）。"""
    if not wcodes:
        return {}
    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_fetch_one_eastmoney_cn_finance, wc, as_of): wc for wc in wcodes}
        for done_n, fut in enumerate(as_completed(futs), start=1):
            wc = futs[fut]
            rec = fut.result()
            if rec:
                out[wc] = rec
            if done_n % 50 == 0 or done_n == len(wcodes):
                print(f"    [A股三表·东财原生] 进度 {done_n}/{len(wcodes)} (成功 {len(out)}/{len(wcodes)})", flush=True)
    if out and on_batch is not None:
        on_batch(out)
    return out


def _batch_westock_finance(
    wcodes: list[str], *, limit: int = 12, on_batch: Any = None
) -> dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]]:
    """分批调用原生 `westock finance`（单请求 8 股、按批计限频并渐进冷却 + 增量回调落盘，绝不写 YF 脏缓存）。"""
    out: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]] = {}

    def _run_pass(codes: list[str], csz: int, pause_s: float) -> bool:
        rl_chunks = 0
        for i in range(0, len(codes), csz):
            chunk = codes[i:i + csz]
            raw = run_westock(["finance", ",".join(chunk), "--limit", str(limit)])
            if _is_westock_rate_limited(raw):
                time.sleep(min(25.0, 10.0 + 5.0 * rl_chunks))
                raw = run_westock(["finance", ",".join(chunk), "--limit", str(limit)])
            if _is_westock_rate_limited(raw):
                rl_chunks += 1
                if rl_chunks >= 5:
                    log_gap("value_radar.cn_finance_ratelimit", RuntimeError(f"westock.finance 连续 5 批限频冷却中止(已完成 {len(out)}/{len(wcodes)})"))
                    return False
                time.sleep(min(30.0, 12.0 + 6.0 * rl_chunks))
                continue
            rl_chunks = 0
            got = parse_batch_westock_finance(raw)
            valid = {wc: rec for wc, rec in got.items() if rec[0] and (rec[1] or rec[2])}
            if valid:
                out.update(valid)
                if on_batch is not None:
                    on_batch(valid)
            if (i // csz + 1) % 5 == 0 or i + csz >= len(codes):
                print(f"    [A股三表] 进度 {min(i + csz, len(codes))}/{len(codes)} (累计成功 {len(out)}/{len(wcodes)})", flush=True)
            if i + csz < len(codes):
                time.sleep(pause_s)
        return True

    _run_pass(wcodes, csz=8, pause_s=2.5)
    for csz, wait_s in ((4, 6.0), (2, 8.0)):
        missing = [wc for wc in wcodes if wc not in out]
        if not missing:
            break
        time.sleep(wait_s)
        if not _run_pass(missing, csz=csz, pause_s=2.8):
            break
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
            return {
                str(k): dict(v)
                for k, v in raw.items()
                if isinstance(v, dict) and v.get("ver") == STMT_QUALITY_VER
            }
    except (OSError, ValueError, TypeError) as exc:
        log_gap("value_radar.stmt_q_load", exc)
    return {}


def _save_stmt_quality_cache(as_of: str, data: dict[str, dict[str, Any]]) -> None:
    if not data:
        return
    path = _stmt_quality_cache_path(as_of)
    try:
        merged = {**_load_stmt_quality_cache(as_of), **data}
        for old in path.parent.glob("stmt_quality_*.json"):
            if old.name != path.name:
                try:
                    old.unlink()
                except OSError as exc:
                    log_gap("value_radar.stmt_q_purge", exc)
        atomic_write_text(path, json.dumps(merged, ensure_ascii=False))
    except OSError as exc:
        log_gap("value_radar.stmt_q_save", exc)


def _yf_col_map(df: Any, names: tuple[str, ...]) -> dict[str, float]:
    """按日期键 `YYYY-MM-DD -> float` 提取首条命中行，杜绝独立 `.dropna()` 导致的跨年错位除法。"""
    if df is None or getattr(df, "empty", True):
        return {}
    for k in names:
        if k not in df.index:
            continue
        out: dict[str, float] = {}
        row = df.loc[k]
        for col, raw_v in row.items():
            d_key = str(col)[:10]
            fv = _sfloat(raw_v)
            if len(d_key) == 10 and fv is not None:
                out[d_key] = fv
        if out:
            return out
    return {}


def _aligned_pairs(m_num: dict[str, float], m_den: dict[str, float]) -> list[tuple[str, float, float]]:
    """按公共报告期降序对齐分子与分母（确保同年份相除，绝不跨年错配）。"""
    common = sorted(set(m_num) & set(m_den), reverse=True)
    return [(d, m_num[d], m_den[d]) for d in common]


def _dated_cagr(cmap: dict[str, float], *, min_span_y: float = 1.8, max_span_y: float = 3.5) -> float | None:
    """按真实列日期跨度 `(d_new - d_old) / 365.25` 计算年化复合变化率（%），严防缺年算错。"""
    ds = sorted(cmap, reverse=True)
    if len(ds) < 2:
        return None
    try:
        d_new = dt.date.fromisoformat(ds[0])
        v_new = cmap[ds[0]]
        if v_new <= 0:
            return None
        best_old: tuple[float, float] | None = None
        for d_s in ds[1:]:
            span = (d_new - dt.date.fromisoformat(d_s)).days / 365.25
            if min_span_y <= span <= max_span_y and cmap[d_s] > 0:
                best_old = (span, cmap[d_s])
                if span >= 2.7:
                    break
        if best_old is None:
            return None
        span_y, v_old = best_old
        return round(((v_new / v_old) ** (1.0 / span_y) - 1.0) * 100.0, 2)
    except ValueError:
        return None


def compute_piotroski_f_score(inc: Any, bal: Any, cf: Any) -> tuple[int | None, int | None]:
    """基于日期严格对齐的多期年报三表计算 Piotroski F-Score（纯函数，返回 `(score, computable_max)`）。"""
    revs = _yf_col_map(inc, ("Operating Revenue", "Total Revenue"))
    nis = _yf_col_map(inc, ("Net Income Common Stockholders", "Net Income"))
    gp = _yf_col_map(inc, ("Gross Profit",))
    assets = _yf_col_map(bal, ("Total Assets",))
    liabs = _yf_col_map(bal, ("Total Liabilities Net Minority Interest",))
    debts = _yf_col_map(bal, ("Total Debt", "Long Term Debt"))
    ca = _yf_col_map(bal, ("Current Assets",))
    cl = _yf_col_map(bal, ("Current Liabilities",))
    shs = _yf_col_map(bal, ("Ordinary Shares Number", "Share Issued"))
    ocfs = _yf_col_map(cf, ("Operating Cash Flow",))

    score = max_n = 0
    roa_p = _aligned_pairs(nis, assets)
    if roa_p and roa_p[0][2] > 0:
        max_n += 1
        score += int(roa_p[0][1] / roa_p[0][2] > 0)
    if ocfs:
        max_n += 1
        score += int(ocfs[max(ocfs)] > 0)
    if len(roa_p) >= 2 and roa_p[0][2] > 0 and roa_p[1][2] > 0:
        max_n += 1
        score += int((roa_p[0][1] / roa_p[0][2]) > (roa_p[1][1] / roa_p[1][2]))
    ocf_ni_p = _aligned_pairs(ocfs, nis)
    if ocf_ni_p:
        max_n += 1
        score += int(ocf_ni_p[0][1] > ocf_ni_p[0][2])
    lev_p = _aligned_pairs(debts, assets) if len(_aligned_pairs(debts, assets)) >= 2 else _aligned_pairs(liabs, assets)
    if len(lev_p) >= 2 and lev_p[0][2] > 0 and lev_p[1][2] > 0:
        max_n += 1
        score += int((lev_p[0][1] / lev_p[0][2]) <= (lev_p[1][1] / lev_p[1][2]) + 0.005)
    liq_p = _aligned_pairs(ca, cl)
    if len(liq_p) >= 2 and liq_p[0][2] > 0 and liq_p[1][2] > 0:
        max_n += 1
        score += int((liq_p[0][1] / liq_p[0][2]) >= (liq_p[1][1] / liq_p[1][2]) - 0.02)
    sh_ds = sorted(shs, reverse=True)
    if len(sh_ds) >= 2 and shs[sh_ds[1]] > 0:
        max_n += 1
        score += int(shs[sh_ds[0]] <= shs[sh_ds[1]] * 1.01)
    gm_p = _aligned_pairs(gp, revs)
    if len(gm_p) >= 2 and gm_p[0][2] > 0 and gm_p[1][2] > 0:
        max_n += 1
        score += int((gm_p[0][1] / gm_p[0][2]) >= (gm_p[1][1] / gm_p[1][2]) - 0.002)
    at_p = _aligned_pairs(revs, assets)
    if len(at_p) >= 2 and at_p[0][2] > 0 and at_p[1][2] > 0:
        max_n += 1
        score += int((at_p[0][1] / at_p[0][2]) >= (at_p[1][1] / at_p[1][2]) - 0.005)
    return (score, max_n) if max_n >= 4 else (None, None)


def _compute_aligned_roic(
    inc: Any, bal: Any
) -> tuple[float | None, float | None, float | None, float | None, float | None]:
    """同报告期严格列对齐计算 ROIC(扣超额现金)、毛利率、总负债率、有息负债率与净利率（纯函数）。"""
    revs = _yf_col_map(inc, ("Operating Revenue", "Total Revenue"))
    gp = _yf_col_map(inc, ("Gross Profit",))
    nis = _yf_col_map(inc, ("Net Income Common Stockholders", "Net Income"))
    ebits = _yf_col_map(inc, ("EBIT", "Operating Income"))
    taxes = _yf_col_map(inc, ("Tax Provision",))
    pres = _yf_col_map(inc, ("Pretax Income",))
    assets = _yf_col_map(bal, ("Total Assets",))
    liabs = _yf_col_map(bal, ("Total Liabilities Net Minority Interest",))
    debts = _yf_col_map(bal, ("Total Debt", "Long Term Debt"))
    eqs = _yf_col_map(bal, ("Common Stock Equity", "Stockholders Equity"))
    cashes = _yf_col_map(bal, ("Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"))

    gm_p = _aligned_pairs(gp, revs)
    gm_pct = round(gm_p[0][1] / gm_p[0][2] * 100.0, 2) if (gm_p and gm_p[0][2] > 0) else None
    da_p = _aligned_pairs(liabs, assets)
    da_pct = round(da_p[0][1] / da_p[0][2] * 100.0, 1) if (da_p and da_p[0][2] > 0) else None
    id_p = _aligned_pairs(debts, assets)
    int_debt_pct = round(id_p[0][1] / id_p[0][2] * 100.0, 1) if (id_p and id_p[0][2] > 0) else None
    nm_p = _aligned_pairs(nis, revs)
    nm_pct = round(nm_p[0][1] / nm_p[0][2] * 100.0, 2) if (nm_p and nm_p[0][2] > 0) else None

    roic_pct = None
    common_rc = sorted(set(ebits) & set(eqs), reverse=True)
    if common_rc:
        d0 = common_rc[0]
        ebit_v = ebits[d0]
        tax_v, pre_v = taxes.get(d0), pres.get(d0)
        etr = min(max(tax_v / pre_v, 0.0), 0.35) if (tax_v is not None and pre_v and pre_v > 0) else 0.21

        def _ic_eff_at(dk: str) -> float | None:
            eq_v = eqs.get(dk)
            if eq_v is None:
                return None
            ic_gross = eq_v + debts.get(dk, 0.0)
            if ic_gross <= 0:
                return None
            # 保留 3% 营收营运现金后仅扣超额现金，并设 0.50*IC_gross 下限防高现金公司(如 DECK) ROIC 被地板拉爆
            op_cash = max(revs.get(dk, 0.0), 0.0) * 0.03
            ex_cash = max(0.0, max(cashes.get(dk, 0.0), 0.0) - op_cash)
            return max(ic_gross - ex_cash, ic_gross * 0.50)

        ic0 = _ic_eff_at(d0)
        ic1 = _ic_eff_at(common_rc[1]) if len(common_rc) >= 2 else None
        avg_ic = ((ic0 + ic1) / 2.0) if (ic0 and ic1) else ic0
        if avg_ic and avg_ic > 0:
            roic_pct = round(ebit_v * (1.0 - etr) / avg_ic * 100.0, 2)
    return roic_pct, gm_pct, da_pct, int_debt_pct, nm_pct


def compute_statement_quality(inc: Any, bal: Any, cf: Any) -> dict[str, Any]:
    """从三表按同日期列对齐计算制度级质量指标（含平均资本扣超额现金 ROIC、扣SBC净回购、净利息收入兜底与 3Y CAGR）。"""
    f_score, f_max = compute_piotroski_f_score(inc, bal, cf)
    roic_pct, gm_pct, da_pct, int_debt_pct, nm_pct = _compute_aligned_roic(inc, bal)
    revs = _yf_col_map(inc, ("Operating Revenue", "Total Revenue"))
    nis = _yf_col_map(inc, ("Net Income Common Stockholders", "Net Income"))
    ebits = _yf_col_map(inc, ("EBIT", "Operating Income"))
    int_exps = _yf_col_map(inc, ("Interest Expense", "Interest Expense Non Operating"))
    net_int_incs = _yf_col_map(inc, ("Net Interest Income",))
    debts = _yf_col_map(bal, ("Total Debt",))
    eqs = _yf_col_map(bal, ("Common Stock Equity", "Stockholders Equity"))
    shs = _yf_col_map(bal, ("Ordinary Shares Number", "Share Issued"))
    ocfs = _yf_col_map(cf, ("Operating Cash Flow",))
    capex = _yf_col_map(cf, ("Capital Expenditure",))
    fcfs_map = _yf_col_map(cf, ("Free Cash Flow",))
    if not fcfs_map:
        fcfs_map = {d: o + c for d, o, c in _aligned_pairs(ocfs, capex)}
    sbcs = _yf_col_map(cf, ("Stock Based Compensation",))
    reps = _yf_col_map(cf, ("Repurchase Of Capital Stock", "Common Stock Payments"))
    isss = _yf_col_map(cf, ("Issuance Of Capital Stock",))

    fcf_ds = sorted(fcfs_map, reverse=True)
    fcf_3y = [fcfs_map[d] for d in fcf_ds[:3]]
    fcf_pos_3y = sum(1 for v in fcf_3y if v > 0) if len(fcf_3y) >= 3 else None
    fcf_3y_avg_raw = (sum(fcf_3y) / len(fcf_3y)) if len(fcf_3y) >= 2 else None
    fcf_ex_sbc_raw = None
    if fcf_ds and fcf_ds[0] in sbcs and sbcs[fcf_ds[0]] > 0:
        fcf_ex_sbc_raw = fcfs_map[fcf_ds[0]] - sbcs[fcf_ds[0]]

    # 美股/跨市场真实净回购必须扣除同报告期 SBC，防止“回购抵消高额股权激励”虚报高股东回报
    net_bb_raw = None
    if reps:
        rd0 = max(reps)
        rep_pos = -reps[rd0] if reps[rd0] < 0 else reps[rd0]
        iss_pos = isss[rd0] if (rd0 in isss and isss[rd0] > 0) else 0.0
        sbc_pos = sbcs[rd0] if (rd0 in sbcs and sbcs[rd0] > 0) else 0.0
        net_bb_raw = rep_pos - iss_pos - sbc_pos

    dil_3y = _dated_cagr(shs, min_span_y=0.8, max_span_y=3.5)
    sh_ds_sorted = sorted(shs, reverse=True)
    dil_years_up = (
        sum(
            1
            for i in range(min(3, len(sh_ds_sorted) - 1))
            if shs[sh_ds_sorted[i + 1]] > 0 and shs[sh_ds_sorted[i]] > shs[sh_ds_sorted[i + 1]] * 1.015
        )
        if len(sh_ds_sorted) >= 2
        else None
    )
    rev_cagr3 = _dated_cagr(revs, min_span_y=2.6, max_span_y=3.4)
    ni_cagr3 = _dated_cagr(nis, min_span_y=2.6, max_span_y=3.4)

    int_cov = None
    if ebits:
        ed0 = max(ebits)
        ie0 = int_exps.get(ed0)
        if ie0 is not None and abs(ie0) > 0:
            int_cov = round(ebits[ed0] / abs(ie0), 1)
        elif ebits[ed0] > 0 and (
            (ie0 is not None and ie0 == 0)
            or (ie0 is None and (net_int_incs.get(ed0) or 0.0) > 0)
            or (ed0 in debts and debts[ed0] == 0)
            or (ed0 in debts and ed0 in eqs and eqs[ed0] > 0 and debts[ed0] / eqs[ed0] < 0.02)
        ):
            int_cov = 99.0

    roe_pct = None
    roe_p = _aligned_pairs(nis, eqs)
    if roe_p:
        eq_d = (roe_p[0][2] + roe_p[1][2]) / 2.0 if (len(roe_p) >= 2 and roe_p[1][2] > 0) else roe_p[0][2]
        if eq_d > 0:
            roe_pct = round(roe_p[0][1] / eq_d * 100.0, 2)
    latest_eq = eqs[sorted(eqs, reverse=True)[0]] if eqs else None
    return {
        "ver": STMT_QUALITY_VER,
        "f_score": f_score,
        "f_score_max": f_max,
        "fcf_pos_years_3y": fcf_pos_3y,
        "fcf_3y_avg_raw": fcf_3y_avg_raw,
        "fcf_ex_sbc_raw": fcf_ex_sbc_raw,
        "net_buyback_raw": net_bb_raw,
        "latest_equity_raw": latest_eq,
        "share_dilution_3y_pct": dil_3y,
        "share_dilution_years_up": dil_years_up,
        "interest_coverage": int_cov,
        "roic_pct": roic_pct,
        "gross_margin_pct": gm_pct,
        "debt_assets_pct": da_pct,
        "interest_debt_assets_pct": int_debt_pct,
        "roe_pct": roe_pct,
        "net_margin_pct": nm_pct,
        "rev_cagr3_pct": rev_cagr3,
        "ni_cagr3_pct": ni_cagr3,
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
    """将季度三表质量字典与当日市值/股息率动态合并进 `StockMetrics`（严防跨期 SBC>FCF 矛盾）。"""
    if not q:
        return m
    mc = m.market_cap
    fx = m.fin_to_usd_fx if (m.market == "US" and m.fin_to_usd_fx > 0) else 1.0
    fcf_3y_avg_y = (
        round(float(q["fcf_3y_avg_raw"]) * fx / mc * 100.0, 2)
        if (q.get("fcf_3y_avg_raw") is not None and mc and mc > 0)
        else m.fcf_3y_avg_yield_pct
    )
    # 扣 SBC 真实 FCF 仅用于美股且绝不覆盖同源 EQ(TTM) 结果；严防跨期拼接导致 扣SBC_FCF > FCF
    fcf_ex_sbc_y = m.fcf_ex_sbc_yield_pct
    if m.market == "US" and fcf_ex_sbc_y is None and "earnings_quality" not in m.data_sources:
        if q.get("fcf_ex_sbc_raw") is not None and mc and mc > 0:
            cand = round(float(q["fcf_ex_sbc_raw"]) * fx / mc * 100.0, 2)
            fcf_ex_sbc_y = min(cand, m.fcf_yield_pct) if m.fcf_yield_pct is not None else cand
    if fcf_ex_sbc_y is not None and m.fcf_yield_pct is not None and fcf_ex_sbc_y > m.fcf_yield_pct:
        fcf_ex_sbc_y = m.fcf_yield_pct
    sh_yield = m.shareholder_yield_pct
    if q.get("net_buyback_raw") is not None and mc and mc > 0:
        bb_y = max(-15.0, min(20.0, float(q["net_buyback_raw"]) * fx / mc * 100.0))
        sh_yield = round((m.div_yield_pct or 0.0) + bb_y, 2)
    pb_val = m.pb
    if m.market == "US" and q.get("latest_equity_raw") and mc and mc > 0:
        eq_usd = float(q["latest_equity_raw"]) * fx
        if eq_usd > 0:
            stmt_pb = round(mc / eq_usd, 2)
            # ADR（含 fin_fx==1.0 的多股合一存托股如 HSBC 1:5、或 CNY/JPY 财报如 NTES/TM）一律用总市值/净资产(USD)纠偏失真 PB
            adr_or_fx = fx != 1.0 or (m.ticker in _US_ADR_SET)
            ratio_bad = (
                pb_val is not None and pb_val > 0 and stmt_pb > 0
                and not (0.45 <= pb_val / stmt_pb <= 2.2)
            )
            if (adr_or_fx and 0.05 <= stmt_pb <= 150.0) or (pb_val is None and 0.05 <= stmt_pb <= 150.0) or (adr_or_fx and ratio_bad):
                pb_val = stmt_pb
    sources = list(m.data_sources)
    if "yf_stmt" not in sources and any(q.get(k) is not None for k in ("f_score", "fcf_pos_years_3y", "interest_coverage")):
        sources.append("yf_stmt")
    data = asdict(m)
    data.update({
        "pb": pb_val,
        "f_score": q.get("f_score") if q.get("f_score") is not None else m.f_score,
        "f_score_max": q.get("f_score_max") if q.get("f_score_max") is not None else m.f_score_max,
        "fcf_pos_years_3y": q.get("fcf_pos_years_3y") if q.get("fcf_pos_years_3y") is not None else m.fcf_pos_years_3y,
        "fcf_3y_avg_yield_pct": fcf_3y_avg_y,
        "fcf_ex_sbc_yield_pct": fcf_ex_sbc_y,
        "shareholder_yield_pct": sh_yield,
        "share_dilution_3y_pct": q.get("share_dilution_3y_pct") if q.get("share_dilution_3y_pct") is not None else m.share_dilution_3y_pct,
        "share_dilution_years_up": q.get("share_dilution_years_up") if q.get("share_dilution_years_up") is not None else m.share_dilution_years_up,
        "interest_coverage": q.get("interest_coverage") if q.get("interest_coverage") is not None else m.interest_coverage,
        "roic_pct": m.roic_pct if m.roic_pct is not None else q.get("roic_pct"),
        "gross_margin_pct": m.gross_margin_pct if m.gross_margin_pct is not None else q.get("gross_margin_pct"),
        "debt_assets_pct": m.debt_assets_pct if m.debt_assets_pct is not None else q.get("debt_assets_pct"),
        "interest_debt_assets_pct": m.interest_debt_assets_pct if m.interest_debt_assets_pct is not None else q.get("interest_debt_assets_pct"),
        "roe_pct": m.roe_pct if m.roe_pct is not None else q.get("roe_pct"),
        "net_margin_pct": m.net_margin_pct if m.net_margin_pct is not None else q.get("net_margin_pct"),
        "rev_cagr3_pct": m.rev_cagr3_pct if m.rev_cagr3_pct is not None else q.get("rev_cagr3_pct"),
        "ni_cagr3_pct": m.ni_cagr3_pct if m.ni_cagr3_pct is not None else q.get("ni_cagr3_pct"),
        "closes": m.closes,
        "eq_reasons": m.eq_reasons,
        "eq_warns": m.eq_warns,
        "data_sources": tuple(sources),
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
    end_d = str(inc.get("EndDate") or "")[:10]
    roic_raw = _annualize_ytd(fnum(inc.get("ROIC"), None), end_d)
    fcf_ann = _annualize_ytd(fcf_val, end_d)
    return {
        "ver": CN_FIN_CACHE_VER,
        "src": "westock",
        "report_date": end_d,
        "roe_pct": fnum(inc.get("ROETTM"), None) or _annualize_ytd(fnum(inc.get("ROEWeighted"), None), end_d),
        "roe_med_5y_pct": roe_med_5y,
        "roic_pct": round(roic_raw, 2) if roic_raw is not None else None,
        "net_margin_pct": fnum(inc.get("NetProfitRatio"), None),
        "gross_margin_pct": fnum(inc.get("GrossIncomeRatio"), None),
        "debt_assets_pct": fnum(bal.get("DebtAssetsRatio"), None),
        "debt_equity_pct": fnum(bal.get("DebtEquityRatio"), None),
        "ocf_ni_ratio": ocf_ni,
        "fcf_raw": fcf_ann,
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
    payout_v = rec.get("payout_ratio_pct")
    if payout_v is None and m.div_yield_pct is not None and m.div_yield_pct > 0 and pe_ttm and pe_ttm > 0:
        payout_v = round(m.div_yield_pct * pe_ttm, 1)
    sources = list(m.data_sources)
    if rec.get("src") == "eastmoney" and "eastmoney" not in sources:
        sources.append("eastmoney")
    elif rec.get("src") == "yfinance" and "yfinance_cn_fallback" not in sources:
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
        "interest_debt_assets_pct": rec.get("interest_debt_assets_pct"),
        "debt_equity_pct": rec.get("debt_equity_pct"),
        "ocf_ni_ratio": rec.get("ocf_ni_ratio"),
        "fcf_yield_pct": fcf_yield,
        "payout_ratio_pct": payout_v,
        "rev_cagr3_pct": rec.get("rev_cagr3_pct"),
        "ni_cagr3_pct": rec.get("ni_cagr3_pct"),
        "rev_yoy_pct": rec.get("rev_yoy_pct"),
        "ni_yoy_pct": rec.get("ni_yoy_pct"),
        "np_to_cut_ratio": np_cut_ratio,
        "npl_ratio_pct": rec.get("npl_ratio_pct"),
        "provision_coverage_pct": rec.get("provision_coverage_pct"),
        "capital_adequacy_pct": rec.get("capital_adequacy_pct"),
        "solvency_ratio_pct": rec.get("solvency_ratio_pct"),
        "nbv_yoy_pct": rec.get("nbv_yoy_pct"),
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
    vmodel = classify_valuation_model(m.sector, m.industry, m.name, bucket, m.ticker)
    if bucket == "reit":
        return (m.div_yield_pct or 0.0) >= REIT_MIN_DIV_PCT
    max_pe = _bucket_max_pe(bucket, "CN", vmodel)
    pe_eff = effective_pe(m)
    if pe_eff is None or pe_eff <= 0 or (max_pe is not None and pe_eff > max_pe):
        return False
    if bucket == "financial" and (m.div_yield_pct or 0.0) < VALUE_MIN_DIV_PCT:
        return False
    is_broken_book_fin = bucket == "financial" and m.pb is not None and 0 < m.pb <= 1.0
    if is_broken_book_fin:
        return True
    return not (pe_eff < CYCLICAL_PEAK_PE and m.pb_pct_5y is not None and m.pb_pct_5y >= CYCLICAL_PEAK_PB_PCT)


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


def _fetch_cn_unadj_weekly(wcode: str, as_of: str) -> list[tuple[str, float]]:
    """拉取 A 股近 5 年不复权周线 `(date, close)`：腾讯行情为主源（免 IP 封锁），东财 `fqt=0` 为备源。"""
    hdrs = {"User-Agent": "Mozilla/5.0"}
    # 1) 主源：腾讯财经不复权周线
    try:
        tx_url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={wcode},week,,,265"
        with urllib.request.urlopen(urllib.request.Request(tx_url, headers=hdrs), timeout=8) as resp:
            d = ((json.loads(resp.read().decode("utf-8")).get("data") or {}).get(wcode) or {})
            rows = d.get("week") or []
        pts = [
            (str(r[0])[:10], px)
            for r in rows
            if len(r) >= 3 and str(r[0])[:10] <= as_of and (px := _sfloat(r[2])) is not None and px > 0
        ]
        if len(pts) >= 40:
            return pts
    except (OSError, ValueError, TypeError):
        pass
    # 2) 备源：东方财富不复权周线 fqt=0
    sec_mkt = "1" if wcode.startswith("sh") else "0"
    end_d = dt.date.fromisoformat(as_of)
    beg_s = (end_d - dt.timedelta(days=5 * 365 + 30)).strftime("%Y%m%d")
    em_url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={sec_mkt}.{wcode[2:]}"
        f"&fields1=f1,f2,f3&fields2=f51,f53&klt=102&fqt=0&beg={beg_s}&end={end_d.strftime('%Y%m%d')}"
    )
    with urllib.request.urlopen(urllib.request.Request(em_url, headers=hdrs), timeout=10) as resp:
        kl = ((json.loads(resp.read().decode("utf-8")).get("data") or {}).get("klines")) or []
    return [
        (parts[0][:10], px)
        for row in kl
        if len(parts := str(row).split(",")) >= 2 and (px := _sfloat(parts[1])) is not None and px > 0
    ]


def _compute_cn_pb_pct_5y_em(wcode: str, bps_hist: list[list[Any]], as_of: str) -> float | None:
    """用不复权 5 年周线（腾讯/东财双源）+ 历史每股净资产 `BPS`（+45 天公告延迟）自算 A 股 5 年 PB 分位。"""
    if len(bps_hist) < 4:
        return None
    try:
        wk_pts = _fetch_cn_unadj_weekly(wcode, as_of)
        if len(wk_pts) < 40:
            return None
        bps_sorted = sorted(
            ((dt.date.fromisoformat(str(d)[:10]) + dt.timedelta(days=45)).isoformat(), float(b))
            for d, b in bps_hist
            if b and float(b) > 0
        )
        pbs: list[float] = []
        for d_s, px in wk_pts:
            b_val = None
            for bd_eff, bv in reversed(bps_sorted):
                if bd_eff <= d_s:
                    b_val = bv
                    break
            if b_val and b_val > 0:
                pb_v = px / b_val
                if 0 < pb_v < 200:
                    pbs.append(pb_v)
        if len(pbs) < 30:
            return None
        cur = pbs[-1]
        return round(sum(1 for x in pbs if x <= cur) / len(pbs) * 100.0, 1)
    except (OSError, ValueError, TypeError) as exc:
        log_gap(f"value_radar.cn_pb5y_em.{wcode}", exc)
        return None


def _backfill_cn_pb_pct_5y(
    enriched: dict[str, StockMetrics],
    q_cache: dict[str, dict[str, Any]],
    disp_to_wc: dict[str, str],
    as_of: str,
) -> dict[str, StockMetrics]:
    """为 westock 预设未覆盖的已深检 A 股补算 5 年 PB 分位并持久化回 `cn_pb_pct_5y.json`。"""
    need = [
        (tk, disp_to_wc[tk], (q_cache.get(disp_to_wc[tk]) or {}).get("bps_hist") or [])
        for tk, m in enriched.items()
        if m.deep_audited and m.pb_pct_5y is None and len((q_cache.get(disp_to_wc[tk]) or {}).get("bps_hist") or []) >= 4
    ]
    if not need:
        return enriched
    print(f"  [A股PB分位补齐] 东财5年周线+BPS 自算缺失的 {len(need)} 只标的...", flush=True)
    got_wc: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_compute_cn_pb_pct_5y_em, wc, bh, as_of): (tk, wc) for tk, wc, bh in need}
        for fut in as_completed(futs):
            tk, wc = futs[fut]
            pv = fut.result()
            if pv is not None:
                got_wc[wc] = pv
                d = asdict(enriched[tk])
                d["pb_pct_5y"] = pv
                d["closes"] = enriched[tk].closes
                d["eq_reasons"] = enriched[tk].eq_reasons
                d["eq_warns"] = enriched[tk].eq_warns
                d["data_sources"] = enriched[tk].data_sources
                enriched[tk] = StockMetrics(**d)
    if got_wc:
        pb_p = CACHE_DIR / "cn_pb_pct_5y.json"
        existing: dict[str, float] = {}
        if pb_p.is_file():
            try:
                existing = dict((json.loads(pb_p.read_text(encoding="utf-8"))).get("map") or {})
            except (OSError, ValueError, TypeError):
                existing = {}
        existing.update(got_wc)
        try:
            atomic_write_text(pb_p, json.dumps({"as_of": as_of, "map": existing}))
        except OSError as exc:
            log_gap("value_radar.cn_pb_backfill_save", exc)
    return enriched


def _fetch_cn_deep_stage(
    to_enrich: list[StockMetrics],
    disp_to_wc: dict[str, str],
    as_of: str,
    *,
    refresh: bool = False,
) -> tuple[dict[str, StockMetrics], list[dict[str, str]], int]:
    """执行 A 股深检：东财原生最新季报 + westock 原生三表双源互补（含扣非净利，绝不拿滞后 YF 年报冒充）。"""
    q_cache = _load_cn_finance_cache(as_of)
    need_fin = [
        disp_to_wc[m.ticker] for m in to_enrich
        if refresh or disp_to_wc[m.ticker] not in q_cache
    ]

    def _on_em_batch(batch_recs: dict[str, dict[str, Any]]) -> None:
        if batch_recs:
            q_cache.update(batch_recs)
            _save_cn_finance_cache(as_of, q_cache)

    def _on_ws_batch(batch_got: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str], float | None]]) -> None:
        changed = False
        for wc, (inc, bal, cf, roe_med) in batch_got.items():
            rec = _cn_fin_record_from_westock(inc, bal, cf, roe_med)
            if rec:
                q_cache[wc] = rec
                changed = True
        if changed:
            _save_cn_finance_cache(as_of, q_cache)

    if need_fin:
        print(f"  [A股三表] 原生季报拉取 {len(need_fin)} 只（已命中季度缓存 {len(to_enrich) - len(need_fin)} 只）...", flush=True)
        _batch_eastmoney_cn_finance(need_fin, as_of, on_batch=_on_em_batch)
        still_need = [wc for wc in need_fin if wc not in q_cache]
        if still_need:
            print(f"  [A股三表] westock 原生补拉剩余 {len(still_need)} 只...", flush=True)
            _batch_westock_finance(still_need, limit=12, on_batch=_on_ws_batch)

    deep_wcodes = [disp_to_wc[m.ticker] for m in to_enrich]
    kl_map = _batch_westock_klines(deep_wcodes, as_of, limit=65)
    miss_kl = [(m.ticker, disp_to_wc[m.ticker]) for m in to_enrich if disp_to_wc[m.ticker] not in kl_map]
    if miss_kl:
        print(f"  [A股K线兜底] load_ohlcv 并发补齐 {len(miss_kl)} 只日线...", flush=True)
        kl_map.update(_fill_cn_missing_klines(miss_kl, as_of))

    enriched: dict[str, StockMetrics] = {}
    failed_records: list[dict[str, str]] = []
    for m in to_enrich:
        wc = disp_to_wc[m.ticker]
        rec = q_cache.get(wc)
        res_m = _apply_cn_fin_record(m, rec, kl_map.get(wc, ()))
        enriched[m.ticker] = res_m
        if not res_m.deep_audited:
            failed_records.append({"market": "CN", "ticker": m.ticker, "reason": "原生三表未返回(拒绝滞后YF冒充)"})
    enriched = _backfill_cn_pb_pct_5y(enriched, q_cache, disp_to_wc, as_of)
    return enriched, failed_records, 0


def fetch_cn_metrics(
    *,
    pool: str = "hs300_plus",
    tickers: list[str] | None = None,
    as_of: str | None = None,
    deep_limit: int = 0,
    no_hithink: bool = False,
    refresh: bool = False,
) -> tuple[list[StockMetrics], dict[str, Any]]:
    """全池批量快照 + 分层深度审计 A 股候选池（默认沪深300+四预设合并全量原生深检）。"""
    as_of = as_of or _clock.as_of_date(None, _clock.CN_TZ)
    if not WESTOCK.exists():
        return [], {"market": "CN", "error": f"westock CLI 不存在: {WESTOCK}"}

    pairs, pool_fallback = _resolve_cn_pool(pool, tickers)
    eff_lim = 0 if tickers else deep_limit
    seed = ",".join(sorted(p[0] for p in pairs)) + f"|lim={eff_lim}|ht={not no_hithink}"
    cpath = _cache_path("cn", pool if not tickers else "custom", as_of, seed)
    if not refresh:
        cached = _load_cached(cpath)
        if cached is not None:
            return cached

    reused_map = {} if (refresh or no_hithink) else _load_same_day_ticker_items("cn", as_of)
    reused_items = [reused_map[disp] for disp, _ in pairs if disp in reused_map]
    fetch_pairs = [(d, wc) for d, wc in pairs if d not in reused_map]
    if reused_items:
        print(f"  [A股复用] 命中当日单票缓存 {len(reused_items)}/{len(pairs)} 只，增量拉取 {len(fetch_pairs)} 只...", flush=True)
    else:
        print(f"  [A股池] {pool} 共 {len(pairs)} 只，正在批量拉取行情/档案/同花顺估值...", flush=True)
    cn_10y, bench_20d, pb_pct_map = _fetch_cn_macro_and_bench(as_of)
    ht_map = _batch_hithink_valuations(fetch_pairs, enabled=not no_hithink) if fetch_pairs else {}
    quote_map = _batch_westock_quotes(fetch_pairs, as_of) if fetch_pairs else {}
    print(f"  [A股行情] quote {len(quote_map)}/{len(fetch_pairs)} · 同花顺估值 {len(ht_map)} · PB分位表 {len(pb_pct_map)}", flush=True)
    prof_map = _batch_westock_profiles(fetch_pairs) if fetch_pairs else {}
    print(f"  [A股档案] profile {len(prof_map)}/{len(fetch_pairs)}", flush=True)

    fast_items: list[StockMetrics] = []
    disp_to_wc: dict[str, str] = {}
    failed_records: list[dict[str, str]] = []
    for disp, wc in fetch_pairs:
        q = quote_map.get(wc)
        if not q:
            failed_records.append({"market": "CN", "ticker": disp, "reason": "westock.quote无返回"})
            continue
        disp_to_wc[disp] = wc
        fast_items.append(
            _build_cn_fast_metric(disp, q, prof_map.get(wc, {}), bench_20d, pb_pct_map.get(wc), ht_map.get(disp), as_of=as_of)
        )

    pair_wc_map = dict(pairs)
    reused_ready: list[StockMetrics] = []
    reused_upgrade: list[StockMetrics] = []
    for m in reused_items:
        if not m.deep_audited and _needs_cn_deep_audit(m) and m.ticker in pair_wc_map:
            reused_upgrade.append(m)
            disp_to_wc[m.ticker] = pair_wc_map[m.ticker]
        else:
            reused_ready.append(m)

    candidates_for_deep = [*fast_items, *reused_upgrade]
    to_enrich = list(candidates_for_deep) if tickers else _select_cn_deep_subset(candidates_for_deep, deep_limit)
    print(f"  [A股深检] 增量快照 {len(fast_items)}/{len(fetch_pairs)}，无损初筛待深检 {len(to_enrich)} 只...", flush=True)
    enriched: dict[str, StockMetrics] = {}
    yf_fb_cnt = 0
    if to_enrich:
        enriched, deep_fails, yf_fb_cnt = _fetch_cn_deep_stage(to_enrich, disp_to_wc, as_of, refresh=refresh)
        failed_records.extend(deep_fails)

    new_final = _enrich_statement_quality_batch([enriched.get(m.ticker, m) for m in candidates_for_deep], as_of, refresh=refresh)
    final_items = enrich_cn_consensus_batch([*reused_ready, *new_final], as_of, refresh=refresh)
    final_items = enrich_sector_special_batch(final_items, as_of, refresh=refresh)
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
