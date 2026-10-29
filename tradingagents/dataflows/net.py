"""HTTP helpers shared by the vendors."""

import datetime as dt
import logging

import pandas as pd
import requests

logger = logging.getLogger(__name__)

#: chart v8 的可用主机，**按顺序尝试**。
#: ★ 2026-10-26：原先硬写 `query2` —— 而 2026-10-25 的实测故障里正是
#:   `query1` 通、`query2` 与 `fc.yahoo.com` 超时（fake-ip 代理下同一规则同一节点）。
#:   fallback 若只认 query2，就会与主路径（yfinance 需 fc 取 cookie）**同时失效**，
#:   等于没有 fallback。两台的响应格式完全一致，轮询无副作用。
YAHOO_CHART_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")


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
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        item = None
        for host in YAHOO_CHART_HOSTS:
            url = (f"https://{host}/v8/finance/chart/{canonical}"
                   f"?period1={start_ts}&period2={end_ts}&interval=1d")
            try:
                r = requests.get(url, headers=headers, timeout=timeout)
            except requests.RequestException as exc:
                logger.debug("chart host %s unreachable for %s: %s", host, canonical, exc)
                continue
            if r.status_code != 200:
                logger.debug("chart host %s returned %s for %s", host, r.status_code, canonical)
                continue
            res = r.json().get("chart", {}).get("result")
            if not res or not res[0].get("timestamp"):
                continue
            item = res[0]
            break
        if item is None:
            return pd.DataFrame()
        ts = item["timestamp"]
        q = item.get("indicators", {}).get("quote", [{}])[0]
        adj_list = item.get("indicators", {}).get("adjclose", [{}])[0].get("adjclose")
        if not adj_list:
            adj_list = q.get("close", [])

        idx = pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York")

        # ★ 2026-10-26：**缺字段必须补齐到同一长度**，否则 `pd.DataFrame` 抛 ValueError，
        #   被外层 except 吞成空帧 —— 与「真的没数据」无法区分。
        #   注意 `q.get(k, [])` 不够：返回空列表同样长度不匹配（实测 auto_adjust=False
        #   + 缺 high 字段 ⇒ 0 行）。必须按 bar 数补 None。
        n = len(idx)

        def _col(key: str) -> list:
            vals = q.get(key)
            return list(vals) if vals else [None] * n

        if auto_adjust:
            closes = _col("close")
            factors = [(a / c if c and a is not None and c != 0 else 1.0)
                       for a, c in zip(adj_list, closes)]
            df = pd.DataFrame(
                {
                    "Close": adj_list,
                    "High": [(h * f if h is not None else None)
                             for h, f in zip(_col("high"), factors)],
                    "Low": [(lo * f if lo is not None else None)
                            for lo, f in zip(_col("low"), factors)],
                    "Open": [(o * f if o is not None else None)
                             for o, f in zip(_col("open"), factors)],
                    "Volume": _col("volume"),
                },
                index=idx,
            )
        else:
            df = pd.DataFrame(
                {
                    "Open": _col("open"),
                    "High": _col("high"),
                    "Low": _col("low"),
                    "Close": _col("close"),
                    "Adj Close": adj_list,
                    "Volume": _col("volume"),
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
