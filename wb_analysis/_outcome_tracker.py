# lifecycle: maintenance
# created: 2026-12-02
# usage: ./.venv/Scripts/python.exe wb_analysis/_outcome_tracker.py [--refresh | --offline] [--summary]
"""历史报告「建议后验回测与胜率追踪器」（Outcome Scorecard / Hit-Rate Tracker）。

## 为什么需要（2026-12-02）
`reports/QUALITY.csv` 记录的 9 项指标全部属于**过程合规指标**（文件数、字符数、通道完整度、
诚实声明等），不包含任何真实投资结果。本工具扫描 `reports/` 全部报告树，提取终审/研究经理/
交易员评级与入场/止损/目标价，对照真实后验日线 OHLCV（零前视偏差）计算：
- `+5D / +10D / +20D` 交易日区间收益与相对市场基准（SPY / 510300.SS / ^HSI / ^KS11）超额收益；
- 方向性胜率（多头 `Buy/Overweight` 看涨，空头 `Underweight/Sell` 看跌；`Hold` 绝不计入胜率）；
- `Hold` 观望机会成本诊断（错失 ≥+5% 上涨 vs 躲过 ≤-5% 下跌）；
- 止损/目标位路径审计（有效保护 vs 扫损后反涨误杀率、20D 最大回撤/最大浮盈）。

产出：
- `reports/_audit/OUTCOMES.csv`（全量逐轮明细，含同日去重标记 `is_latest_for_day`）
- `reports/_audit/OUTCOMES.md`（分层复盘成绩单：评级分布 / 方向胜率 / Hold 成本 / 止损质量 / 标的排行 / 极值案例）
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wb_analysis import _clock  # noqa: E402
from wb_analysis._contract import LABEL_PATTERNS, PROPOSAL_RE  # noqa: E402
from wb_analysis._paths import TREE_RE, iter_report_trees  # noqa: E402
from wb_analysis.assemble import _field, _price  # noqa: E402

REPORTS_DIR = ROOT / "reports"
AUDIT_DIR = REPORTS_DIR / "_audit"
OUT_CSV = AUDIT_DIR / "OUTCOMES.csv"
OUT_MD = AUDIT_DIR / "OUTCOMES.md"
PRICE_CACHE = ROOT / "wb_analysis" / "_cache" / "outcome_prices.json"

HORIZONS: tuple[int, ...] = (5, 10, 20)
BULLISH_RATINGS: frozenset[str] = frozenset({"Buy", "Overweight"})
BEARISH_RATINGS: frozenset[str] = frozenset({"Underweight", "Sell"})
HOLD_SWING_THRESHOLD_PCT = 5.0

# 特殊目录名 → yfinance 标准符号（注意：SKHY 本身即为美元交易标的，不映射到 000660.KS）
_SPECIAL_YF_MAP: dict[str, tuple[str, str, str]] = {
    "NDX": ("^NDX", "US_INDEX", "SPY"),
    "SPX": ("^GSPC", "US_INDEX", "SPY"),
}

CSV_COLUMNS: tuple[str, ...] = (
    "ticker", "canonical_symbol", "market", "benchmark", "data_date", "tree",
    "is_latest_for_day", "pm_rating", "manager_rating", "trader_action",
    "direction", "entry_price", "stop_loss", "target_price", "price_source",
    "base_date", "base_close", "price_status",
    "ret_5d_pct", "alpha_5d_pct", "hit_5d", "alpha_hit_5d",
    "ret_10d_pct", "alpha_10d_pct", "hit_10d", "alpha_hit_10d",
    "ret_20d_pct", "alpha_20d_pct", "hit_20d", "alpha_hit_20d",
    "max_runup_20d_pct", "max_drawdown_20d_pct",
    "level_status", "first_hit", "stop_hit", "target_hit", "stop_whipsaw",
)


@dataclass(frozen=True)
class DailyBar:
    """单根日线 OHLC 报价。"""

    dt: str
    open: float
    high: float
    low: float
    close: float


def resolve_yf_symbol(ticker: str) -> tuple[str, str, str]:
    """将报告目录标的名映射为 `(yfinance 符号, 市场类别, 基准符号)`。"""
    raw = ticker.strip()
    upper = raw.upper()
    if upper in _SPECIAL_YF_MAP:
        return _SPECIAL_YF_MAP[upper]
    if upper.endswith((".KS", ".KQ")):
        return upper, "KR", "^KS11"
    if upper.endswith(".HK"):
        return upper, "HK", "^HSI"
    if upper.endswith((".SS", ".SZ")):
        return upper, "CN", "510300.SS"
    low = raw.lower()
    if low.startswith("sh") and raw[2:].isdigit() and len(raw) == 8:
        return f"{raw[2:]}.SS", "CN", "510300.SS"
    if low.startswith("sz") and raw[2:].isdigit() and len(raw) == 8:
        return f"{raw[2:]}.SZ", "CN", "510300.SS"
    if raw.isdigit() and len(raw) == 6:
        suffix = ".SS" if raw[0] in ("5", "6", "9") else ".SZ"
        return f"{raw}{suffix}", "CN", "510300.SS"
    return upper, "US", "SPY"


def rating_direction(rating: str) -> int:
    """将五档/三档评级映射为方向：`+1` 看多 / `-1` 看空 / `0` 中性或缺失。"""
    r = (rating or "").strip().capitalize()
    if r in BULLISH_RATINGS:
        return 1
    if r in BEARISH_RATINGS:
        return -1
    return 0


def _read_tree_text(tree: Path, rel: str) -> str:
    """读取报告树内切片文本；若磁盘缺失则回退至 `_source.zip`。"""
    p = tree / rel
    if p.exists():
        return p.read_text(encoding="utf-8", errors="replace")
    zp = tree / "_source.zip"
    if not zp.exists():
        return ""
    try:
        with zipfile.ZipFile(zp) as zf:
            for name in zf.namelist():
                if name == rel or name.endswith("/" + rel):
                    return zf.read(name).decode("utf-8", "replace")
    except (OSError, zipfile.BadZipFile):
        return ""
    return ""


def _to_float(val: str | None) -> float | None:
    if not val:
        return None
    try:
        num = float(val)
    except ValueError:
        return None
    return num if num > 0 else None


# 剔除非价格数值片段（日期 / 百分比 / ATR 倍数 / 交易日天数），避免误把 "2×ATR" 或 "≤5 个交易日" 当成价格
_NOISE_NUM_RE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"
    r"|\b\d{1,2}-\d{1,2}\b"
    r"|\d+(?:\.\d+)?\s*%"
    r"|\d+(?:\.\d+)?\s*(?:×|x|X|倍)\s*ATR"
    r"|\d+(?:\.\d+)?\s*个?(?:交易日|周|月|天|档)",
    re.IGNORECASE,
)


def _extract_level_candidates(text: str, label: str) -> list[float]:
    """抽取结论字段行中的候选绝对价格（过滤日期/百分比/ATR倍数/天数噪声）。"""
    raw = _field(text, label)
    if not raw:
        return []
    cleaned = _NOISE_NUM_RE.sub(" ", raw)
    nums: list[float] = []
    for m in re.finditer(r"([0-9][0-9,]*(?:\.[0-9]+)?)", cleaned):
        val = _to_float(m.group(1).replace(",", ""))
        if val is not None:
            nums.append(val)
    if not nums:
        fallback = _to_float(_price(text, label))
        if fallback is not None:
            nums.append(fallback)
    return nums


def _pick_level(pm_cands: list[float], tr_cands: list[float], base_close: float | None) -> tuple[float | None, str]:
    """按「终审优先、交易员兜底」择取量纲兼容的价格；若无法匹配基准价则返回首候选供量纲隔离。"""
    for src, cands in (("pm", pm_cands), ("trader", tr_cands)):
        if not cands:
            continue
        if base_close and base_close > 0:
            for v in cands:
                if 0.4 * base_close <= v <= 2.5 * base_close:
                    return v, src
    for src, cands in (("pm", pm_cands), ("trader", tr_cands)):
        if cands:
            return cands[0], src
    return None, ""


def extract_tree_signal(ticker: str, tree: Path) -> dict[str, Any]:
    """从单棵报告树抽取元数据、三席评级与入场/止损/目标价（与 `assemble` 同源）。"""
    run_meta: dict[str, Any] = {}
    rj = tree / "RUN.json"
    if rj.exists():
        try:
            run_meta = json.loads(rj.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            run_meta = {}

    data_date = str(run_meta.get("data_date") or run_meta.get("analysis_date") or "").strip()
    m_tree = TREE_RE.match(tree.name)
    run_stamp = f"{m_tree.group(2)}_{m_tree.group(3)}" if m_tree else tree.name
    if not data_date and m_tree:
        ymd = m_tree.group(2)
        data_date = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"

    dec = _read_tree_text(tree, "5_portfolio/decision.md")
    mgr = _read_tree_text(tree, "2_research/manager.md")
    trd = _read_tree_text(tree, "3_trading/trader.md")

    m_pm = LABEL_PATTERNS["Rating"].search(dec)
    pm_rating = m_pm.group(1).capitalize() if m_pm else ""
    m_mgr = LABEL_PATTERNS["Recommendation"].search(mgr)
    mgr_rating = m_mgr.group(1).capitalize() if m_mgr else ""
    m_trd = LABEL_PATTERNS["Action"].search(trd) or PROPOSAL_RE.search(trd)
    trd_action = m_trd.group(1).capitalize() if m_trd else ""

    entry_pm_c, stop_pm_c, target_pm_c = (
        _extract_level_candidates(dec, "Entry Price"),
        _extract_level_candidates(dec, "Stop Loss"),
        _extract_level_candidates(dec, "Price Target"),
    )
    entry_tr_c, stop_tr_c, target_tr_c = (
        _extract_level_candidates(trd, "Entry Price"),
        _extract_level_candidates(trd, "Stop Loss"),
        _extract_level_candidates(trd, "Price Target"),
    )
    entry, e_src = _pick_level(entry_pm_c, entry_tr_c, None)
    stop, s_src = _pick_level(stop_pm_c, stop_tr_c, None)
    target, t_src = _pick_level(target_pm_c, target_tr_c, None)
    srcs = {x for x in (e_src, s_src, t_src) if x}
    price_source = "+".join(sorted(srcs)) if srcs else ""

    yf_sym, market, bench = resolve_yf_symbol(ticker)
    return {
        "ticker": ticker,
        "canonical_symbol": yf_sym,
        "market": market,
        "benchmark": bench,
        "data_date": data_date,
        "tree": tree.name,
        "run_stamp": run_stamp,
        "pm_rating": pm_rating,
        "manager_rating": mgr_rating,
        "trader_action": trd_action,
        "direction": rating_direction(pm_rating),
        "entry_price": entry,
        "stop_loss": stop,
        "target_price": target,
        "price_source": price_source,
        "_cands": {
            "entry": (entry_pm_c, entry_tr_c),
            "stop": (stop_pm_c, stop_tr_c),
            "target": (target_pm_c, target_tr_c),
        },
    }


def mark_latest_per_day(rows: list[dict[str, Any]]) -> None:
    """按 `(canonical_symbol, base_date 或 data_date)` 标记同交易日最后一次运行的报告树。

    ★ 用 `base_date`（实际对齐的收盘日）作为主去重键：周六/周日复跑与周五盘后锚定同一根 K 线，
      避免同一交易日收盘价被重复计入胜率分母。
    """
    latest: dict[tuple[str, str], str] = {}
    for row in rows:
        day_key = str(row.get("base_date") or row.get("data_date") or "")
        key = (str(row["canonical_symbol"]), day_key)
        stamp = str(row.get("run_stamp") or row["tree"])
        if key not in latest or stamp > latest[key]:
            latest[key] = stamp
    for row in rows:
        day_key = str(row.get("base_date") or row.get("data_date") or "")
        key = (str(row["canonical_symbol"]), day_key)
        row["is_latest_for_day"] = str(row.get("run_stamp") or row["tree"]) == latest[key]


def _find_base_index(bars: list[DailyBar], target_date: str, max_lag_days: int = 7) -> int | None:
    """在有序日线中寻找不晚于 `target_date` 的最近一根 bar（允许节假日最多回溯 `max_lag_days`）。"""
    if not bars or not target_date:
        return None
    idx: int | None = None
    for i, bar in enumerate(bars):
        if bar.dt <= target_date:
            idx = i
        else:
            break
    if idx is None:
        return None
    try:
        gap = (date.fromisoformat(target_date) - date.fromisoformat(bars[idx].dt)).days
    except ValueError:
        return None
    return idx if 0 <= gap <= max_lag_days else None


def _aligned_return(bars: list[DailyBar], start_dt: str, end_dt: str) -> float | None:
    """按日期对齐基准行情，计算 `[start_dt, end_dt]` 区间收盘收益率（小数形式）。"""
    i0 = _find_base_index(bars, start_dt, max_lag_days=10)
    i1 = _find_base_index(bars, end_dt, max_lag_days=10)
    if i0 is None or i1 is None or i1 <= i0 or bars[i0].close <= 0:
        return None
    return bars[i1].close / bars[i0].close - 1.0


def _evaluate_levels(
    bars: list[DailyBar],
    base_idx: int,
    direction: int,
    stop_loss: float | None,
    target_price: float | None,
    window: int = 20,
) -> dict[str, Any]:
    """审计未来 `window` 个交易日内的止损/目标位触及顺序及「扫损后反涨」误杀信号。"""
    out: dict[str, Any] = {
        "max_runup_20d_pct": None,
        "max_drawdown_20d_pct": None,
        "level_status": "no_levels",
        "first_hit": "",
        "stop_hit": None,
        "target_hit": None,
        "stop_whipsaw": None,
    }
    base_close = bars[base_idx].close
    fwd = bars[base_idx + 1 : base_idx + 1 + window]
    if len(fwd) < 5 or base_close <= 0:
        out["level_status"] = "insufficient_horizon"
        return out

    hi = max(b.high for b in fwd)
    lo = min(b.low for b in fwd)
    out["max_runup_20d_pct"] = round((hi / base_close - 1.0) * 100.0, 2)
    out["max_drawdown_20d_pct"] = round((lo / base_close - 1.0) * 100.0, 2)

    if stop_loss is None and target_price is None:
        return out

    # 校验价格量纲（防止如 GLD 报告转 USD/oz 后与 ETF 股价比值偏离数倍导致假触发）
    for lvl in (stop_loss, target_price):
        if lvl is not None and not (0.4 * base_close <= lvl <= 2.5 * base_close):
            out["level_status"] = "scale_mismatch"
            return out

    # 仅对多头/中性防守框架（止损低于现价、目标高于现价）做标准多头路径校验；
    # 若看空且止损高于现价则按空头反转校验
    is_short_setup = direction < 0 and (stop_loss is not None and stop_loss > base_close)
    valid_stop = stop_loss is not None and (
        stop_loss > base_close if is_short_setup else stop_loss < base_close
    )
    valid_target = target_price is not None and (
        target_price < base_close if is_short_setup else target_price > base_close
    )
    if not valid_stop and not valid_target:
        out["level_status"] = "non_actionable_levels"
        return out

    out["level_status"] = "short_checked" if is_short_setup else "long_checked"
    stop_day: int | None = None
    target_day: int | None = None
    for step, bar in enumerate(fwd, 1):
        hit_s = valid_stop and (
            bar.high >= stop_loss if is_short_setup else bar.low <= stop_loss  # type: ignore[operator]
        )
        hit_t = valid_target and (
            bar.low <= target_price if is_short_setup else bar.high >= target_price  # type: ignore[operator]
        )
        if hit_s and stop_day is None:
            stop_day = step
        if hit_t and target_day is None:
            target_day = step

    out["stop_hit"] = stop_day is not None
    out["target_hit"] = target_day is not None
    if stop_day is not None and target_day is not None:
        if stop_day < target_day:
            out["first_hit"] = "stop"
        elif target_day < stop_day:
            out["first_hit"] = "target"
        else:
            out["first_hit"] = "same_day"
    elif stop_day is not None:
        out["first_hit"] = "stop"
    elif target_day is not None:
        out["first_hit"] = "target"
    else:
        out["first_hit"] = "neither"

    end_ret = fwd[-1].close / base_close - 1.0
    if stop_day is not None and (target_day is None or stop_day < target_day):
        out["stop_whipsaw"] = (end_ret < 0) if is_short_setup else (end_ret > 0)
    else:
        out["stop_whipsaw"] = False
    return out


def evaluate_signal(
    sig: dict[str, Any],
    bars: list[DailyBar],
    bench_bars: list[DailyBar],
) -> dict[str, Any]:
    """纯函数：对照标的与基准的真实日线，计算单轮报告的全部后验收益与命中指标。"""
    row: dict[str, Any] = dict.fromkeys(CSV_COLUMNS, "")
    for k in (
        "ticker", "canonical_symbol", "market", "benchmark", "data_date", "tree",
        "is_latest_for_day", "pm_rating", "manager_rating", "trader_action",
        "direction", "entry_price", "stop_loss", "target_price", "price_source",
    ):
        row[k] = sig.get(k, "")

    base_idx = _find_base_index(bars, sig["data_date"])
    if base_idx is None:
        row["price_status"] = "no_base_bar"
        row["level_status"] = "no_base_bar"
        return row

    base_bar = bars[base_idx]
    row["base_date"] = base_bar.dt
    row["base_close"] = round(base_bar.close, 4)
    row["price_status"] = "ok"
    row["run_stamp"] = sig.get("run_stamp", sig["tree"])
    direction = int(sig["direction"])

    # 若携带候选价位列表，则基于真实基准收盘价再做一次量纲对齐择优（过滤残留非价位数字）
    cands = sig.get("_cands") or {}
    entry_val = sig.get("entry_price")
    stop_val = sig.get("stop_loss")
    target_val = sig.get("target_price")
    if cands:
        entry_val, e_src = _pick_level(*cands["entry"], base_bar.close)
        stop_val, s_src = _pick_level(*cands["stop"], base_bar.close)
        target_val, t_src = _pick_level(*cands["target"], base_bar.close)
        row["entry_price"] = entry_val if entry_val is not None else ""
        row["stop_loss"] = stop_val if stop_val is not None else ""
        row["target_price"] = target_val if target_val is not None else ""
        srcs = {x for x in (e_src, s_src, t_src) if x}
        row["price_source"] = "+".join(sorted(srcs)) if srcs else ""

    for h in HORIZONS:
        if base_idx + h >= len(bars) or base_bar.close <= 0:
            continue
        end_bar = bars[base_idx + h]
        ret = end_bar.close / base_bar.close - 1.0
        row[f"ret_{h}d_pct"] = round(ret * 100.0, 2)

        bench_ret = _aligned_return(bench_bars, base_bar.dt, end_bar.dt)
        alpha = (ret - bench_ret) if bench_ret is not None else None
        if alpha is not None:
            row[f"alpha_{h}d_pct"] = round(alpha * 100.0, 2)

        if direction != 0:
            row[f"hit_{h}d"] = (ret > 0) if direction > 0 else (ret < 0)
            if alpha is not None:
                row[f"alpha_hit_{h}d"] = (alpha > 0) if direction > 0 else (alpha < 0)

    lvl = _evaluate_levels(
        bars=bars,
        base_idx=base_idx,
        direction=direction,
        stop_loss=stop_val,
        target_price=target_val,
    )
    row.update(lvl)
    return row


def _extract_series_bars(frame: Any) -> list[DailyBar]:
    """将 yfinance 单标的 DataFrame 转为按日期升序排列的 `DailyBar` 列表。"""
    if frame is None or getattr(frame, "empty", True):
        return []
    bars: list[DailyBar] = []
    for idx, rec in frame.iterrows():
        try:
            c = float(rec["Close"])
            o = float(rec["Open"])
            h = float(rec["High"])
            lo = float(rec["Low"])
        except (KeyError, TypeError, ValueError):
            continue
        if any(x != x for x in (o, h, lo, c)) or c <= 0:
            continue
        bars.append(DailyBar(dt=str(idx)[:10], open=o, high=h, low=lo, close=c))
    bars.sort(key=lambda b: b.dt)
    return bars


def fetch_price_history(
    symbols: list[str],
    start_date: str,
    end_date: str,
) -> dict[str, list[DailyBar]]:
    """通过 yfinance 批量拉取日线 OHLCV（仅在联机刷新时调用）。"""
    import yfinance as yf  # noqa: PLC0415

    uniq = sorted({s for s in symbols if s})
    if not uniq:
        return {}
    raw = yf.download(
        uniq,
        start=start_date,
        end=end_date,
        progress=False,
        auto_adjust=False,
        group_by="ticker",
        threads=True,
    )
    out: dict[str, list[DailyBar]] = {}
    if raw is None or raw.empty:
        return out
    if len(uniq) == 1:
        sym = uniq[0]
        sub = raw[sym] if hasattr(raw.columns, "levels") and sym in raw.columns.get_level_values(0) else raw
        out[sym] = _extract_series_bars(sub)
        return out

    lvl0 = set(raw.columns.get_level_values(0))
    for sym in uniq:
        out[sym] = _extract_series_bars(raw[sym]) if sym in lvl0 else []
    return out


def save_price_cache(cache_path: Path, prices: dict[str, list[DailyBar]]) -> None:
    """将拉取的日线序列化到本地 JSON 缓存，便于离线复算与单测。"""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": _clock.now_cn().strftime("%Y-%m-%d %H:%M:%S CST"),
        "symbols": {
            sym: [[b.dt, round(b.open, 4), round(b.high, 4), round(b.low, 4), round(b.close, 4)] for b in blist]
            for sym, blist in sorted(prices.items())
        },
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")


def load_price_cache(cache_path: Path) -> dict[str, list[DailyBar]]:
    """从本地 JSON 缓存还原日线序列。"""
    if not cache_path.exists():
        return {}
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    out: dict[str, list[DailyBar]] = {}
    for sym, rows in (data.get("symbols") or {}).items():
        out[sym] = [DailyBar(dt=r[0], open=float(r[1]), high=float(r[2]), low=float(r[3]), close=float(r[4])) for r in rows]
    return out


def _as_float(val: Any) -> float | None:
    if val in ("", None):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _as_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    if str(val).lower() == "true":
        return True
    if str(val).lower() == "false":
        return False
    return None


def _horizon_stats(rows: list[dict[str, Any]], h: int, directional: bool) -> dict[str, Any]:
    rets = [v for r in rows if (v := _as_float(r.get(f"ret_{h}d_pct"))) is not None]
    alphas = [v for r in rows if (v := _as_float(r.get(f"alpha_{h}d_pct"))) is not None]
    hits = [v for r in rows if (v := _as_bool(r.get(f"hit_{h}d"))) is not None]
    ahits = [v for r in rows if (v := _as_bool(r.get(f"alpha_hit_{h}d"))) is not None]
    return {
        "n": len(rets),
        "avg_ret": round(statistics.fmean(rets), 2) if rets else None,
        "med_ret": round(statistics.median(rets), 2) if rets else None,
        "avg_alpha": round(statistics.fmean(alphas), 2) if alphas else None,
        "win_rate": round(sum(hits) / len(hits) * 100.0, 1) if (directional and hits) else None,
        "alpha_win_rate": round(sum(ahits) / len(ahits) * 100.0, 1) if (directional and ahits) else None,
        "up_5": sum(1 for x in rets if x >= HOLD_SWING_THRESHOLD_PCT),
        "down_5": sum(1 for x in rets if x <= -HOLD_SWING_THRESHOLD_PCT),
    }


def _fmt_pct(val: float | None, signed: bool = True) -> str:
    if val is None:
        return "—"
    return f"{val:+.2f}%" if signed else f"{val:.1f}%"


def _build_stop_audit_section(rows: list[dict[str, Any]]) -> list[str]:
    """生成止损与目标位路径审计小节（区分有效护盘 vs 扫损洗盘）。"""
    checked = [r for r in rows if r.get("level_status") in ("long_checked", "short_checked")]
    mismatch = [r for r in rows if r.get("level_status") == "scale_mismatch"]
    if not checked:
        return ["## 4. 止损与目标位路径审计", "", "暂无满足 20 日窗口且量纲匹配的价位样本。", ""]

    stop_first = [r for r in checked if r.get("first_hit") == "stop"]
    target_first = [r for r in checked if r.get("first_hit") == "target"]
    neither = [r for r in checked if r.get("first_hit") == "neither"]
    whipsaws = [r for r in stop_first if _as_bool(r.get("stop_whipsaw")) is True]
    mdds = [v for r in checked if (v := _as_float(r.get("max_drawdown_20d_pct"))) is not None]
    runups = [v for r in checked if (v := _as_float(r.get("max_runup_20d_pct"))) is not None]

    lines = [
        "## 4. 止损与目标位路径审计（20 个交易日窗口，去重样本）",
        "",
        f"- 有效价位样本：**{len(checked)}** 轮（另有 {len(mismatch)} 轮因单位换算/量纲不匹配已自动隔离，不误判）",
        f"- 先触目标位：**{len(target_first)}** ({len(target_first)/len(checked)*100:.1f}%) · "
        f"先触止损位：**{len(stop_first)}** ({len(stop_first)/len(checked)*100:.1f}%) · "
        f"双向未触达：**{len(neither)}** ({len(neither)/len(checked)*100:.1f}%)",
    ]
    if stop_first:
        whip_pct = len(whipsaws) / len(stop_first) * 100.0
        lines.append(
            f"- **扫损洗盘率**（先打止损但窗口末反而回到盈利侧）：**{len(whipsaws)}/{len(stop_first)} ({whip_pct:.1f}%)**"
            f"；真护盘（打止损后期末仍处亏损侧）：**{len(stop_first)-len(whipsaws)}/{len(stop_first)} ({100.0-whip_pct:.1f}%)**"
        )
    if mdds and runups:
        lines.append(
            f"- 窗口极值中位数：最大浮盈 **{_fmt_pct(statistics.median(runups))}** · "
            f"最大回撤 **{_fmt_pct(statistics.median(mdds))}**"
        )
    lines.append("")
    return lines


def _build_extremes_section(rows: list[dict[str, Any]]) -> list[str]:
    """列出 10D 维度方向性建议中表现最好与最差的真实案例。"""
    scored: list[tuple[float, dict[str, Any]]] = []
    for r in rows:
        d = int(r.get("direction") or 0)
        ret10 = _as_float(r.get("ret_10d_pct"))
        if d != 0 and ret10 is not None:
            signed_pnl = ret10 if d > 0 else -ret10
            scored.append((signed_pnl, r))
    if not scored:
        return []
    scored.sort(key=lambda x: x[0], reverse=True)
    lines = ["## 6. 方向性建议极值复盘（+10D 顺方向盈亏）", "", "| 类型 | 日期 | 标的 | PM 评级 | 基准收盘 | +10D 涨跌 | 相对基准 Alpha | 顺方向盈亏 |", "|---|---|---|---|---:|---:|---:|---:|"]
    for tag, group in (("最佳命中", scored[:5]), ("最痛误判", list(reversed(scored[-5:])))):
        for pnl, r in group:
            lines.append(
                f"| {tag} | {r['data_date']} | `{r['ticker']}` | {r['pm_rating']} | "
                f"{r['base_close']} | {_fmt_pct(_as_float(r['ret_10d_pct']))} | "
                f"{_fmt_pct(_as_float(r['alpha_10d_pct']))} | {_fmt_pct(pnl)} |"
            )
    lines.append("")
    return lines


def render_markdown_report(rows: list[dict[str, Any]]) -> str:
    """把全部后验记录汇总为高密度 Markdown 复盘成绩单。"""
    dedup = [r for r in rows if _as_bool(r.get("is_latest_for_day")) is True]
    dates = sorted({str(r["data_date"]) for r in rows if r.get("data_date")})
    date_span = f"{dates[0]} ~ {dates[-1]}" if dates else "—"
    ok_rows = [r for r in dedup if r.get("price_status") == "ok"]

    pm_counts: dict[str, int] = {}
    for r in dedup:
        k = str(r.get("pm_rating") or "(缺失)")
        pm_counts[k] = pm_counts.get(k, 0) + 1
    hold_n = pm_counts.get("Hold", 0)
    hold_pct = (hold_n / len(dedup) * 100.0) if dedup else 0.0

    L: list[str] = [
        "# 历史报告后验胜率与回测成绩单（Outcome Scorecard）",
        "",
        f"- 统计时间：{_clock.now_cn().strftime('%Y-%m-%d %H:%M CST')} · 报告基准日区间：**{date_span}**",
        f"- 扫描报告树：**{len(rows)}** 棵 · 同日同标的去重有效决策：**{len(dedup)}** 笔 · 真实行情对齐成功：**{len(ok_rows)}/{len(dedup)}**",
        f"- **保守度诊断**：PM 终审 `Hold` 占比 **{hold_n}/{len(dedup)} ({hold_pct:.1f}%)**"
        f"（`Buy` {pm_counts.get('Buy', 0)} · `Overweight` {pm_counts.get('Overweight', 0)} · "
        f"`Underweight` {pm_counts.get('Underweight', 0)} · `Sell` {pm_counts.get('Sell', 0)}）",
        "",
        "## 1. 按 PM 终审评级分层：方向胜率与收益（去重样本）",
        "",
        "> 胜率定义：多头（Buy/Overweight）以区间收益 >0 计胜，空头（Underweight/Sell）以区间收益 <0 计胜；`Hold` 不计胜率。",
        "",
        "| 分组 | 笔数 | +5D 样本 / 胜率 / 均收益 / Alpha | +10D 样本 / 胜率 / 均收益 / Alpha | +20D 样本 / 胜率 / 均收益 / Alpha |",
        "|---|---:|---|---|---|",
    ]

    groups = [
        ("Buy", [r for r in ok_rows if r["pm_rating"] == "Buy"], True),
        ("Overweight", [r for r in ok_rows if r["pm_rating"] == "Overweight"], True),
        ("**看多合计 (Buy+OW)**", [r for r in ok_rows if r["pm_rating"] in BULLISH_RATINGS], True),
        ("Underweight", [r for r in ok_rows if r["pm_rating"] == "Underweight"], True),
        ("Sell", [r for r in ok_rows if r["pm_rating"] == "Sell"], True),
        ("**看空合计 (UW+Sell)**", [r for r in ok_rows if r["pm_rating"] in BEARISH_RATINGS], True),
        ("**全部方向性合计**", [r for r in ok_rows if int(r["direction"] or 0) != 0], True),
        ("Hold（观望参照）", [r for r in ok_rows if r["pm_rating"] == "Hold"], False),
    ]
    for name, subset, is_dir in groups:
        cells = []
        for h in HORIZONS:
            st = _horizon_stats(subset, h, directional=is_dir)
            wr = _fmt_pct(st["win_rate"], signed=False) if is_dir else "—"
            cells.append(f"n={st['n']} · {wr} · {_fmt_pct(st['avg_ret'])} · {_fmt_pct(st['avg_alpha'])}")
        L.append(f"| {name} | {len(subset)} | {cells[0]} | {cells[1]} | {cells[2]} |")

    L += [
        "",
        "## 2. 按交易员动作（Trader Action）对照",
        "",
        "| 交易动作 | 笔数 | +5D 均收益 / Alpha | +10D 均收益 / Alpha | +20D 均收益 / Alpha |",
        "|---|---:|---|---|---|",
    ]
    for act in ("Buy", "Hold", "Sell"):
        sub = [r for r in ok_rows if r["trader_action"] == act]
        cells = []
        for h in HORIZONS:
            st = _horizon_stats(sub, h, directional=False)
            cells.append(f"n={st['n']} · {_fmt_pct(st['avg_ret'])} · {_fmt_pct(st['avg_alpha'])}")
        L.append(f"| {act} | {len(sub)} | {cells[0]} | {cells[1]} | {cells[2]} |")

    # Hold 机会成本诊断
    hold_rows = [r for r in ok_rows if r["pm_rating"] == "Hold"]
    L += ["", "## 3. `Hold` 观望成本诊断（踏空 vs 避险）", ""]
    for h in HORIZONS:
        st = _horizon_stats(hold_rows, h, directional=False)
        if st["n"] > 0:
            L.append(
                f"- **+{h}D**（n={st['n']}）：均收益 **{_fmt_pct(st['avg_ret'])}**（中位 {_fmt_pct(st['med_ret'])}，"
                f"Alpha {_fmt_pct(st['avg_alpha'])}）· 错失大涨(≥+5%) **{st['up_5']}** ({st['up_5']/st['n']*100:.1f}%) · "
                f"躲过大跌(≤-5%) **{st['down_5']}** ({st['down_5']/st['n']*100:.1f}%)"
            )
    L.append("")

    L += _build_stop_audit_section(ok_rows)

    # 核心标的（去重 ≥3 轮）分项统计
    by_sym: dict[str, list[dict[str, Any]]] = {}
    for r in ok_rows:
        by_sym.setdefault(str(r["canonical_symbol"]), []).append(r)
    top_syms = sorted(
        [(sym, grp) for sym, grp in by_sym.items() if len(grp) >= 3],
        key=lambda x: len(x[1]),
        reverse=True,
    )
    if top_syms:
        L += [
            "## 5. 高频标的成绩单（去重 ≥3 笔）",
            "",
            "| 标的 | 笔数 | 多/中/空 | +10D 方向胜率 | +10D 均收益 | +10D Alpha | +20D 均收益 |",
            "|---|---:|---|---:|---:|---:|---:|",
        ]
        for sym, grp in top_syms:
            n_b = sum(1 for r in grp if int(r["direction"] or 0) > 0)
            n_h = sum(1 for r in grp if int(r["direction"] or 0) == 0)
            n_s = sum(1 for r in grp if int(r["direction"] or 0) < 0)
            dir_grp = [r for r in grp if int(r["direction"] or 0) != 0]
            st10_dir = _horizon_stats(dir_grp, 10, directional=True)
            st10 = _horizon_stats(grp, 10, directional=False)
            st20 = _horizon_stats(grp, 20, directional=False)
            L.append(
                f"| `{sym}` | {len(grp)} | {n_b}/{n_h}/{n_s} | "
                f"{_fmt_pct(st10_dir['win_rate'], signed=False)} | "
                f"{_fmt_pct(st10['avg_ret'])} | {_fmt_pct(st10['avg_alpha'])} | {_fmt_pct(st20['avg_ret'])} |"
            )
        L.append("")

    L += _build_extremes_section(ok_rows)
    return "\n".join(L) + "\n"


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    """写入 `OUTCOMES.csv`（强制 LF 换行与 UTF-8 编码）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_COLUMNS), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in CSV_COLUMNS})


def run_tracker(
    reports_dir: Path = REPORTS_DIR,
    cache_path: Path = PRICE_CACHE,
    refresh: bool = False,
    offline: bool = False,
    write_outputs: bool = True,
) -> tuple[list[dict[str, Any]], str]:
    """端到端运行：扫描报告树 → 取/读行情 → 评估全部后验指标 → 产出 CSV 与 MD。"""
    signals = [extract_tree_signal(tdir.name, tr) for tdir, tr in iter_report_trees(reports_dir)]
    signals.sort(key=lambda s: (s["data_date"], s["canonical_symbol"], s["tree"]))

    needed_syms = sorted(
        {s["canonical_symbol"] for s in signals} | {s["benchmark"] for s in signals}
    )
    prices = load_price_cache(cache_path) if not refresh else {}
    missing_syms = [s for s in needed_syms if not prices.get(s)]

    if (refresh or missing_syms) and not offline:
        valid_dates = [s["data_date"] for s in signals if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s["data_date"])]
        start_dt = (date.fromisoformat(min(valid_dates)) - timedelta(days=10)).isoformat() if valid_dates else "2026-09-25"
        end_dt = (_clock.now().date() + timedelta(days=2)).isoformat()
        fetched = fetch_price_history(needed_syms if refresh else missing_syms, start_dt, end_dt)
        prices.update(fetched)
        save_price_cache(cache_path, prices)

    rows = [
        evaluate_signal(sig, prices.get(sig["canonical_symbol"], []), prices.get(sig["benchmark"], []))
        for sig in signals
    ]
    mark_latest_per_day(rows)
    md = render_markdown_report(rows)
    if write_outputs:
        write_csv(OUT_CSV, rows)
        OUT_MD.parent.mkdir(parents=True, exist_ok=True)
        OUT_MD.write_text(md, encoding="utf-8", newline="\n")
    return rows, md


def main() -> int:
    ap = argparse.ArgumentParser(description="历史报告建议后验回测与胜率追踪器")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--refresh", action="store_true", help="强制联机刷新全部行情缓存")
    mode.add_argument("--offline", action="store_true", help="纯离线模式（仅使用本地缓存）")
    ap.add_argument("--summary", action="store_true", help="只打印 Markdown 成绩单，不落盘")
    args = ap.parse_args()

    rows, md = run_tracker(
        refresh=args.refresh,
        offline=args.offline,
        write_outputs=not args.summary,
    )
    print(md)
    if not args.summary:
        print(f"✓ 已写入 {OUT_CSV.relative_to(ROOT).as_posix()} ({len(rows)} 行) 与 {OUT_MD.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
