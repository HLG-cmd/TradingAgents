"""HTTP helpers shared by the vendors."""

import datetime as dt
import logging
import pandas as pd
import requests

logger = logging.getLogger(__name__)


def fetch_yahoo_chart_direct(
    canonical: str,
    start_date: str,
    end_date: str,
    auto_adjust: bool = True,
    timeout: float = 10.0,
) -> pd.DataFrame:
    """Directly query Yahoo Finance chart v8 API without requiring fc.yahoo.com cookies.

    Fallback helper when yfinance (which requires cookie from fc.yahoo.com) fails or times out.
    """
    try:
        start_ts = int(dt.datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
        end_ts = int((dt.datetime.strptime(end_date, "%Y-%m-%d") + dt.timedelta(days=1)).replace(tzinfo=dt.timezone.utc).timestamp())
        url = f"https://query2.finance.yahoo.com/v8/finance/chart/{canonical}?period1={start_ts}&period2={end_ts}&interval=1d"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        r = requests.get(url, headers=headers, timeout=timeout)
        if r.status_code != 200:
            return pd.DataFrame()
        res = r.json().get("chart", {}).get("result")
        if not res or not res[0].get("timestamp"):
            return pd.DataFrame()
        item = res[0]
        ts = item["timestamp"]
        q = item.get("indicators", {}).get("quote", [{}])[0]
        adj_list = item.get("indicators", {}).get("adjclose", [{}])[0].get("adjclose")
        if not adj_list:
            adj_list = q.get("close", [])

        idx = pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York")
        if auto_adjust:
            closes = q.get("close", [])
            factors = [(a / c if c and a is not None and c != 0 else 1.0) for a, c in zip(adj_list, closes)]
            opens = [(o * f if o is not None else None) for o, f in zip(q.get("open", []), factors)]
            highs = [(h * f if h is not None else None) for h, f in zip(q.get("high", []), factors)]
            lows = [(l * f if l is not None else None) for l, f in zip(q.get("low", []), factors)]
            df = pd.DataFrame(
                {
                    "Close": adj_list,
                    "High": highs,
                    "Low": lows,
                    "Open": opens,
                    "Volume": q.get("volume", []),
                },
                index=idx,
            )
        else:
            df = pd.DataFrame(
                {
                    "Open": q.get("open", []),
                    "High": q.get("high"),
                    "Low": q.get("low"),
                    "Close": q.get("close"),
                    "Adj Close": adj_list,
                    "Volume": q.get("volume", []),
                },
                index=idx,
            )
        df.index.name = "Date"
        return df
    except Exception as exc:
        logger.debug("fetch_yahoo_chart_direct failed for %s: %s", canonical, exc)
        return pd.DataFrame()


def get_scrubbed(url: str, *, params: dict, timeout: float, secret: str, passthrough=()):
    """``requests.get`` + ``raise_for_status``，但把 ``secret`` 挡在异常之外。

    为什么需要：FRED 与 Alpha Vantage 用**查询参数**鉴权，requests 在 HTTPError /
    ConnectionError / Timeout 的文本里会引用**完整 URL**，于是 key 会被写进任何记录该
    异常的日志或 traceback（上游 #1324；本项目 2026-10-24 从上游移植）。

    做法：把 requests 异常**以同一类型重抛**，文本中的 key 替换为 ``***``，
    且**不携带** request / response（两者都持有 URL）与异常链 —— 因此 raise 必须在
    ``except`` 块**之外**，否则隐式异常链会把原始异常（含 URL）重新挂上去。

    ``passthrough`` 里的状态码不抛错，交回调用方自行处理（如 FRED 的 400 带 JSON 错误体）。
    """
    try:
        response = requests.get(url, params=params, timeout=timeout)
        if response.status_code not in passthrough:
            response.raise_for_status()
        return response
    except requests.RequestException as exc:
        error = type(exc)(str(exc).replace(secret, "***")) if secret else exc
    raise error
