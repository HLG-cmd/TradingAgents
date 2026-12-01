# lifecycle: reusable
# created: 2026-10-22
# usage: from tradingagents.dataflows.nan_daily_fix import agg_1m_daily, patch_nan_ohlcv
"""日线 NaN 行的 1 分钟聚合补救。

## 背景（2026-10-22 实测）

yfinance 日线聚合对 **2026-10-21**（最新已完成交易日）全天返回 NaN OHLC：
AAPL / MSFT / SPY / ^GSPC / ^NDX / QQQ 全部中招，且 `Ticker.history` 与
`yf.download` 两条路径一致；同日期权链与 1 分钟 bar 完好。特征是
**OHLC 四列全 NaN、仅剩 Volume 一列有值**（且该成交量本身也不可信）。

若不补救，下游会把「最新收盘」静默回退成 10-20（`dropna` 之后），
即**用陈旧一个交易日的价格冒充最新价** —— 典型静默降级（铁律 3）。

## 补救口径（必须随数据一起声明）

用**同日 1 分钟 bar** 聚合成日线一行：

  · 股票 / 指数 / 收益率指数：常规时段 **09:30–16:00 美东**，
    O=首根开、H=max、L=min、C=末根收、V=Σ1分钟量
  · 期货（代码以 `=F` 结尾）：近乎 23 小时连续交易，取**当日全部** 1 分钟 bar
    聚合（O=首根、C=当日最后一根）

补不动的日期**保留 NaN**，绝不编造。每次补救都返回 notes，由调用方写进
证据包 / CSV 头，保证口径可查。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import logging
from zoneinfo import ZoneInfo

import pandas as pd

from .session_calendar import is_us_listing, session_by_tz

logger = logging.getLogger(__name__)

__all__ = ["agg_1m_daily", "patch_nan_ohlcv", "patch_download_nan", "REGULAR_SESSION",
           "settled_close"]

#: 美东常规交易时段（美股股票 / 指数 / 收益率指数的日线口径）
REGULAR_SESSION = ("09:30", "16:00")

_NY_TZ = ZoneInfo("America/New_York")   # 使用 IANA 时区自动处理夏令时/冬令时切换

#: 单次补救最多回溯几天（防止上游大面积 NaN 时请求风暴）
MAX_PATCH_DAYS = 3

#: chart v8 主机，按序尝试（与 `net.fetch_yahoo_chart_direct` 同源策略）
_CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
_CHART_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def settled_close(
    canonical: str, date_str: str, *, high: float | None = None, timeout: float = 10.0
) -> tuple[float | None, str]:
    """取某日**已收盘**的官方收盘价（chart v8 ``meta.regularMarketPrice``）。

    Args:
        canonical: Yahoo 代码
        date_str: 目标交易日 ``YYYY-MM-DD``（必须与 ``regularMarketTime`` 同日）
        high: 该 bar 的 High（用于反推复权因子；None 表示无参照，要求因子必须≈1）

    Returns:
        ``(price, note)``。``price is None`` 表示不可用，``note`` 说明原因（供台账/日志）。
    """
    if _is_futures(canonical):
        return None, "期货不走 16:00 收盘口径，跳过 meta 补救"
    import requests

    for host in _CHART_HOSTS:
        url = f"https://{host}/v8/finance/chart/{canonical}?range=5d&interval=1d"
        try:
            r = requests.get(url, headers={"User-Agent": _CHART_UA}, timeout=timeout)
            if r.status_code != 200:
                continue
            res = r.json().get("chart", {}).get("result")
            if not res:
                continue
            meta = res[0].get("meta") or {}
        except Exception as exc:  # noqa: BLE001 — 网络异常一律「补不动」，不编造
            logger.debug("settled_close chart host %s failed for %s: %s", host, canonical, exc)
            continue

        t_raw, price = meta.get("regularMarketTime"), meta.get("regularMarketPrice")
        if t_raw is None or price is None:
            return None, "meta 缺 regularMarketTime / regularMarketPrice"

        tz_name = meta.get("exchangeTimezoneName")
        # ★ 2026-11-12：收盘时刻一律问 `session_calendar`（唯一定义源）。
        #   此处原本自己写了一份本地判断，把韩/日/港统一写成 15:00 ——
        #   港股 15:00–16:00、韩日 15:00–15:30 的 regularMarketPrice 是**盘中价**，
        #   却会被下面的 `>= close_cutoff` 当成官方收盘价补进日线
        #   （即 2026-10-26 A 股「半根 bar 冒充完整 bar」的亚洲版）。
        sess = session_by_tz(tz_name)
        close_cutoff = sess.close_hm
        tz_suffix = str(tz_name) if tz_name else "ET"
        try:
            ex_tz = sess.tz
        except Exception:  # noqa: BLE001 — 时区库异常不得让整条补救链失败
            ex_tz, close_cutoff = _NY_TZ, (16, 0)

        ts = dt.datetime.fromtimestamp(int(t_raw), dt.timezone.utc).astimezone(ex_tz)
        if ts.strftime("%Y-%m-%d") != date_str:
            return None, f"meta 时间戳 {ts:%Y-%m-%d %H:%M} 不在目标日 {date_str}"
        if (ts.hour, ts.minute) < close_cutoff:
            # 盘中：meta 价是「此刻价」，不是收盘价 —— 绝不拿它填日线
            return None, f"目标日尚未收盘（meta 时间 {ts:%H:%M}）"

        factor = 1.0
        m_high = meta.get("regularMarketDayHigh")
        if high is not None and m_high:
            try:
                factor = float(high) / float(m_high)
            except (TypeError, ValueError, ZeroDivisionError):
                factor = 1.0
            if not (0.95 <= factor <= 1.05):
                return None, (f"复权因子异常（bar.High {high} ÷ meta {m_high} = "
                              f"{factor:.3f}，超 ±5%）⇒ 放弃补救")
        return float(price) * factor, (
            f"meta 官方收盘价 {float(price) * factor:.4f}"
            f"（regularMarketTime {ts:%Y-%m-%d %H:%M} {tz_suffix}"
            + (f"，复权因子 {factor:.4f}" if abs(factor - 1) > 1e-9 else "")
            + "）")
    return None, "chart 主机均不可达"


def _is_futures(canonical: str) -> bool:
    return str(canonical).strip().endswith("=F")


@contextlib.contextmanager
def _yf_error_logs_silenced():
    """临时把 yfinance 的 ERROR 日志提到 CRITICAL，只包住一次 download 调用。

    为什么需要（2026-12-02 实测）：对**单个休市日**做批量 1 分钟请求时必然整批失败
    （2026-11-26 感恩节），yfinance 会为每只标打印
    `$XXX: possibly delisted; no price data found (1m ... -> ...)`，再汇总
    `N Failed downloads`。一次采集因此刷出 26 行 —— 措辞会被读成「这些标的退市了」，
    把真正的失败淹没，且这些行与本项目的数据质量无关。

    调用方（`patch_download_nan`）在拿到空结果时已按缺口处理，无需该日志；
    真实失败仍由上层 `log_gap` / 证据包缺口台账呈现。故此处只压制本调用期间，
    绝不全局修改日志级别（退出即恢复，异常路径同样恢复）。
    """
    yf_log = logging.getLogger("yfinance")
    prev = yf_log.level
    yf_log.setLevel(logging.CRITICAL)
    try:
        yield
    finally:
        yf_log.setLevel(prev)


def agg_1m_daily(canonical: str, date_str: str) -> dict | None:
    """把某标的某日的 1 分钟 bar 聚合成日线一行；失败返回 None（不编造）。"""
    import yfinance as yf

    canonical = str(canonical).strip()
    try:
        d = dt.date.fromisoformat(date_str)
    except ValueError:
        return None
    try:
        with _yf_error_logs_silenced():
            h = yf.Ticker(canonical).history(
                start=date_str, end=(d + dt.timedelta(days=1)).isoformat(),
                interval="1m", auto_adjust=False)
    except Exception as exc:  # noqa: BLE001 — 限流/网络异常都按「补不动」处理
        logger.debug("agg_1m_daily history failed for %s %s: %s", canonical, date_str, exc)
        return None
    if h is None or getattr(h, "empty", True):
        return None

    idx = h.index
    if getattr(idx, "tz", None) is not None:
        h = h.copy()
        # ★ 2026-11-12：后缀表收敛到 `session_calendar.is_us_listing`（唯一事实源）。
        #   此前这里另写一份 `.KS/.KQ/.T/.HK/.L/.DE/.SS/.SZ`，与注册表迟早分叉。
        is_us = is_us_listing(canonical, str(idx.tz))
        if is_us and not _is_futures(canonical):
            h.index = h.index.tz_convert("America/New_York")
            h = h.between_time(*REGULAR_SESSION)
        else:
            h = h[h.index.strftime("%Y-%m-%d") == date_str]
    if h.empty:
        return None
    try:
        row = {
            "Open": float(h["Open"].iloc[0]),
            "High": float(h["High"].max()),
            "Low": float(h["Low"].min()),
            "Close": float(h["Close"].iloc[-1]),
        }
        if "Volume" in h.columns:
            v = pd.to_numeric(h["Volume"], errors="coerce").fillna(0).sum()
            row["Volume"] = int(v) if v == v else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("agg_1m_daily row extraction failed for %s %s: %s", canonical, date_str, exc)
        return None
    return row


def _date_of(v) -> str | None:
    """从索引值 / Date 列值取 YYYY-MM-DD。"""
    try:
        ts = pd.Timestamp(v)
    except Exception:  # noqa: BLE001
        return None
    if pd.isna(ts):
        return None
    return ts.strftime("%Y-%m-%d")


def _nan_dates(df: pd.DataFrame) -> list[str]:
    """DataFrame 中 Close 为 NaN 的日期（新→旧，最多 MAX_PATCH_DAYS 个）。"""
    if "Close" not in df.columns:
        return []
    close = pd.to_numeric(df["Close"], errors="coerce")
    bad = close.isna()
    if not bad.any():
        return []
    if isinstance(df.index, pd.DatetimeIndex):
        dates = [_date_of(v) for v in df.index[bad]]
    elif "Date" in df.columns:
        dates = [_date_of(v) for v in df.loc[bad, "Date"]]
    else:
        return []
    out = [d for d in dates if d]
    out = sorted(set(out), reverse=True)[:MAX_PATCH_DAYS]
    return out


def _date_mask(df: pd.DataFrame, d: str):
    """返回「日期 == d」的布尔掩码；无法定位时返回 None。"""
    if isinstance(df.index, pd.DatetimeIndex):
        return (df.index.strftime("%Y-%m-%d") == d)
    if "Date" in df.columns:
        return (pd.to_datetime(df["Date"], errors="coerce").dt.strftime("%Y-%m-%d") == d)
    return None


def _repair_boundary_day(
    df: pd.DataFrame, canonical: str, d: str
) -> tuple[str, float | None, str, bool]:
    """补齐**边界日**（as_of 当天）的收盘价，必要时用 1 分钟聚合补 O/H/L。

    边界日是最容易出错的一天：它既可能是「当天还没收盘」（不能补），也可能是
    「已收盘但 Yahoo 收盘聚合尚未落库」（该补）。区分二者**只靠 chart meta 的
    `regularMarketTime`** —— 它是交易所口径的收盘时点，不是我们的猜测。

    Args:
        df: 待修补的日线帧（**就地修改**，与调用方共享对象）
        canonical: Yahoo 代码
        d: 边界日 ``YYYY-MM-DD``

    Returns:
        ``(status, price, why, used_agg)``：
          · ``("skip", None, why, False)``   正常情形（盘中 / 非当日），不刷 note
          · ``("fail", None, why, False)``   已收盘但补不动，须登记 note
          · ``("ok", price, why, used_agg)`` 已补齐
    """
    mask = _date_mask(df, d)
    if mask is None or not mask.any():
        return "skip", None, "该日不在帧内", False

    row_high = None
    if "High" in df.columns:
        _h = pd.to_numeric(df.loc[mask, "High"], errors="coerce")
        if len(_h) and not pd.isna(_h.iloc[0]):
            row_high = float(_h.iloc[0])

    # meta 是**唯一闸门**：只有它确认「该日已收盘」才补。1 分钟聚合盘中也能取到数据，
    # 但那是**半根 bar** —— 拿它填日线正是 2026-10-26 A 股事故的形态。
    price, why = settled_close(canonical, d, high=row_high)
    if price is None:
        if "尚未收盘" in why or "不在目标日" in why:
            return "skip", None, why, False
        return "fail", None, why, False

    # 已确认收盘 ⇒ 补 Close；若 O/H/L 也整行缺失，用同日 1 分钟聚合补齐。
    # 只补 Close 会让 `_fill_price_gaps` 把前一日的 High/Low 前向填充进来 ——
    # 外观完整、高低价却是假的，ATR / 布林带会全错。
    agg = None
    if "High" in df.columns and pd.isna(row_high):
        agg = agg_1m_daily(canonical, d)
        if agg:
            for col in ("Open", "High", "Low"):
                if col in df.columns and agg.get(col) is not None:
                    df.loc[mask, col] = agg[col]
            if "Volume" in df.columns:
                _v = pd.to_numeric(df.loc[mask, "Volume"], errors="coerce")
                if not len(_v) or pd.isna(_v.iloc[0]):
                    df.loc[mask, "Volume"] = agg.get("Volume")

    df.loc[mask, "Close"] = price
    if "Adj Close" in df.columns:
        df.loc[mask & df["Adj Close"].isna(), "Adj Close"] = price
    return "ok", price, why, bool(agg)


def patch_nan_ohlcv(
    df: pd.DataFrame, canonical: str, as_of: str | None = None
) -> tuple[pd.DataFrame, list[str]]:
    """补齐日线中 Close 为 NaN 的行。支持 DatetimeIndex 与 'Date' 列两种形态，原形态返回。

    只补**美东今天之前**的日期（当天未收盘的 bar 由调用方的未收盘逻辑处理，
    不在此处臆造）。返回 (df, notes)；无 NaN 时原样返回。

    as_of
    ----
    **数据基准日**（``YYYY-MM-DD``）。给了就以它为「今天」上限，而不是取真实当前时刻。

    为什么必须有这个参数（2026-10-23 实测）
    ---------------------------------------
    原实现一律用 ``pd.Timestamp.now()`` 当上限。于是**回测口径**下（例如
    ``load_ohlcv("AAPL", "2026-05-08")``）「缺失整行」扫描仍去看 2026-10-19~21，
    把这些**未来行**追加到调用方已经按 curr_date 过滤好的帧里
    ⇒ 前瞻泄漏（实测返回 1142 行、末行 2026-10-21，超出 curr_date 3 行）。
    同时它让本函数不可测：真实时钟使任何历史基准日的用例都去打网络。

    ``None`` 保留原行为（真实今天），供「就是取最新」的调用方使用。
    """
    if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
        return df, []

    today_et = as_of or pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")
    notes: list[str] = []
    patched: list[str] = []
    fut = _is_futures(canonical)
    calib = ("当日全部 1 分钟 bar（期货近乎 23 小时交易）" if fut
             else "常规时段 09:30–16:00 美东 1 分钟 bar 聚合")
    boundary: list[tuple[str, float, str, bool]] = []
    for d in _nan_dates(df):
        if d > today_et:
            continue  # 超出基准日：不在补救范围
        if d == today_et:
            # ★ 2026-10-26：边界日**不再一律跳过**（原 `d >= today_et` 会把收盘后仍为
            #   NaN 的当日 bar 整行丢掉 ⇒ `last_bar_date` 静默回退一个交易日）。
            #   判定与修补逻辑见 `_repair_boundary_day`（为控制本函数长度而抽出）。
            status, price, why, used_agg = _repair_boundary_day(df, canonical, d)
            if status == "ok" and price is not None:
                boundary.append((d, price, why, used_agg))
            elif status == "fail":
                notes.append(f"{canonical} {d} 收盘价缺失且无法补救（{why}）⇒ "
                             f"该 bar 会被上层丢弃，最新收盘回退一个交易日")
            continue
        row = agg_1m_daily(canonical, d)
        if not row:
            continue
        mask = None
        if isinstance(df.index, pd.DatetimeIndex):
            mask = (df.index.strftime("%Y-%m-%d") == d)
        elif "Date" in df.columns:
            mask = (pd.to_datetime(df["Date"], errors="coerce").dt.strftime("%Y-%m-%d") == d)
        if mask is None or not mask.any():
            continue
        for col in ("Open", "High", "Low", "Close", "Volume"):
            if col in df.columns and row.get(col) is not None:
                df.loc[mask, col] = row[col]
        patched.append(d)

    # 缺失整行检查（上游 yfinance 偶发整行漏掉而非置 NaN，如 2026-10-21 实测）
    existing_dates: set[str] = set()
    if isinstance(df.index, pd.DatetimeIndex):
        existing_dates = set(df.index.strftime("%Y-%m-%d"))
    elif "Date" in df.columns:
        existing_dates = set(pd.to_datetime(df["Date"], errors="coerce").dt.strftime("%Y-%m-%d").dropna())

    today_dt = dt.date.fromisoformat(today_et)
    missing_patched: list[str] = []
    for i in range(1, 6):
        cand = today_dt - dt.timedelta(days=i)
        if not fut and cand.weekday() >= 5:
            continue
        c_str = cand.strftime("%Y-%m-%d")
        if c_str not in existing_dates:
            row = agg_1m_daily(canonical, c_str)
            if row and row.get("Close") is not None:
                if isinstance(df.index, pd.DatetimeIndex):
                    ts = pd.Timestamp(c_str).tz_localize(df.index.tz) if getattr(df.index, "tz", None) is not None else pd.Timestamp(c_str)
                    new_df = pd.DataFrame([row], index=[ts])
                    for col in df.columns:
                        if col not in new_df.columns:
                            new_df[col] = 0.0
                    df = pd.concat([df, new_df]).sort_index()
                elif "Date" in df.columns:
                    row_dict = dict(row)
                    row_dict["Date"] = c_str
                    new_df = pd.DataFrame([row_dict])
                    df = pd.concat([df, new_df], ignore_index=True)
                    # ★ 补进来的这一行 Date 是字符串，而既有行经 `_clean_dataframe`
                    #   已是 datetime64 ⇒ concat 后整列降级成 object（混合 Timestamp/str），
                    #   `sort_values` 会抛 TypeError: '<' not supported between 'str'
                    #   and 'Timestamp'。必须先统一 dtype 再排序。
                    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
                    df = df.sort_values(by="Date").reset_index(drop=True)
                missing_patched.append(c_str)
                existing_dates.add(c_str)

    if boundary:
        for _d, _px, _why, _agg in boundary:
            _shape = "OHLC 整行为 NaN，O/H/L 由同日 1 分钟 bar 聚合" if _agg else "O/H/L/量齐全，仅缺收盘价"
            notes.append(
                f"{canonical} {_d} 收盘价缺失（Yahoo 日线收盘聚合尚未落库；{_shape}）"
                f"已用 {_why} 补齐 —— 交易所/分钟聚合口径，非本项目编造")
    if patched:
        notes.append(
            f"{canonical} 日线 OHLC 全 NaN 的日期 {', '.join(patched)} 已用同日 1 分钟 bar "
            f"聚合补齐（口径：{calib}；yfinance 日线聚合当日异常，非本项目编造）"
        )
    if missing_patched:
        notes.append(
            f"{canonical} 缺失整行日线的日期 {', '.join(sorted(missing_patched))} 已用同日 1 分钟 bar "
            f"聚合补齐（口径：{calib}；yfinance 日线聚合当日漏行，非本项目编造）"
        )
    return df, notes


def _agg_multi_1m(tickers: list[str], date_str: str) -> dict[str, dict]:
    """一次多代码 1 分钟请求聚合整批（breadth 补救用，避免 N 次单独请求触发限流）。"""
    import yfinance as yf

    out: dict[str, dict] = {}
    try:
        d = dt.date.fromisoformat(date_str)
        with _yf_error_logs_silenced():
            df = yf.download(list(tickers), start=date_str,
                             end=(d + dt.timedelta(days=1)).isoformat(),
                             interval="1m", progress=False, threads=False,
                             auto_adjust=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug("_agg_multi_1m download failed for %s (%d tickers): %s", date_str, len(tickers), exc)
        return out
    if df is None or getattr(df, "empty", True) or "Close" not in df.columns:
        return out
    close = df["Close"]
    for tkr in tickers:
        if tkr not in close.columns:
            continue
        sub = df.xs(tkr, axis=1, level=1) if isinstance(df.columns, pd.MultiIndex) else None
        if sub is None or sub.empty:
            continue
        try:
            o = float(sub["Open"].iloc[0])
            hi = float(sub["High"].max())
            lo = float(sub["Low"].min())
            cl = float(sub["Close"].iloc[-1])
            vol = sub["Volume"].sum() if "Volume" in sub.columns else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("_agg_multi_1m parse failed for %s %s: %s", tkr, date_str, exc)
            continue
        if any(v != v for v in (o, hi, lo, cl)):
            continue
        out[tkr] = {"Open": o, "High": hi, "Low": lo, "Close": cl,
                    "Volume": int(vol) if vol == vol else None}
    return out


def patch_download_nan(df: pd.DataFrame, tickers: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """修补 `yf.download` 多代码结果（MultiIndex 列 (字段, 代码)）里的 NaN 收盘。

    breadth 通道专用：yf.download 与 Ticker.history 走同一上游，NaN 形态一致。

    实现要点：`df.get(field)` 返回的是**副本切片**，在切片上 `loc` 赋值
    **不会写回父帧**（静默假绿：notes 说补齐、数据仍是 NaN）。因此这里
    先在父帧上定位所有 NaN 日期，按日期一次性批量 1 分钟聚合，最后统一
    `df.loc[mask, (field, tkr)] = 值` 写回父帧本体。
    """
    if df is None or getattr(df, "empty", True):
        return df, []
    if not isinstance(df.columns, pd.MultiIndex):
        return df, []  # 单代码帧走 patch_nan_ohlcv
    close = df["Close"] if ("Close" in df.columns.get_level_values(0)) else None
    if close is None:
        return df, []

    today_et = pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")

    # 第一遍：收集 (日期 → 需要补的代码)，不碰数据
    need: dict[str, list[str]] = {}
    for tkr in tickers:
        if tkr not in close.columns:
            continue
        s = pd.to_numeric(close[tkr], errors="coerce")
        for d in s[s.isna()].index.strftime("%Y-%m-%d"):
            if d < today_et:  # 当天未收盘不是补救范围
                need.setdefault(d, []).append(tkr)

    # 第二遍：每个日期一次批量 1 分钟请求（避免 N×M 请求触发限流）
    notes: list[str] = []
    patched: list[tuple[str, str]] = []
    for d in sorted(need, reverse=True)[:MAX_PATCH_DAYS]:
        batch = _agg_multi_1m(need[d], d)
        for tkr in need[d]:
            row = batch.get(tkr) or agg_1m_daily(tkr, d)
            if not row:
                continue
            mask = df.index.strftime("%Y-%m-%d") == d
            if not mask.any():
                continue
            for field in ("Open", "High", "Low", "Close", "Volume"):
                if (field in df.columns.get_level_values(0)
                        and (field, tkr) in df.columns
                        and row.get(field) is not None):
                    df.loc[mask, (field, tkr)] = row[field]  # 写回父帧本体
            patched.append((tkr, d))

    for tkr, d in patched:
        notes.append(f"{tkr} {d} 日线 NaN 已用 1 分钟 bar 聚合补齐（口径同单代码补救）")
    return df, notes
