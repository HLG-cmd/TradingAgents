"""`fetch_yahoo_chart_direct` 的主机轮询与缺字段容错。

## 为什么测它（2026-10-26）

这是 yfinance 取不到 cookie 时的**唯一备用路径**。它此前有两个缺陷，且**两个都没有可见症状**：

1. **只连 `query2`** —— 2026-10-25 实测故障里恰好是 `query1` 通、`query2` 与 `fc.yahoo.com`
   超时。主路径（yfinance 需 fc 取 cookie）挂了，备用路径也挂在同一台主机上 ⇒
   **两条路一起死，而日志里只有一行 debug**。
2. **`auto_adjust=False` 分支的 `.get()` 缺默认值** —— 字段缺失时返回 `None`，
   `pd.DataFrame({"High": None, ...})` 抛 `ValueError`，被外层 `except` 吞掉后
   **静默返回空帧**，与「真的没数据」无法区分（铁律 3 的典型形态）。

因此本文件把「换一台主机再试」和「缺字段不崩」钉成断言，全部用 monkeypatch 离线跑。
"""
from __future__ import annotations

import pytest
import requests

from tradingagents.dataflows.net import YAHOO_CHART_HOSTS, fetch_yahoo_chart_direct


def _payload(*, with_high: bool = True) -> dict:
    """构造一份 chart v8 的最小可用响应。"""
    quote = {
        "open": [100.0, 101.0],
        "low": [99.0, 100.0],
        "close": [100.5, 101.5],
        "volume": [1000, 2000],
    }
    if with_high:
        quote["high"] = [101.0, 102.0]
    return {
        "chart": {
            "result": [{
                "timestamp": [1729500000, 1729586400],
                "indicators": {
                    "quote": [quote],
                    "adjclose": [{"adjclose": [100.5, 101.5]}],
                },
            }]
        }
    }


class _Resp:
    def __init__(self, status: int, body: dict | None = None):
        self.status_code = status
        self._body = body or {}

    def json(self) -> dict:
        return self._body


@pytest.mark.unit
class TestHostRotation:
    def test_first_host_is_query1(self):
        """query1 必须排在前面 —— 故障实测中它是唯一可达的那台。"""
        assert YAHOO_CHART_HOSTS[0] == "query1.finance.yahoo.com"

    def test_falls_through_to_second_host(self, monkeypatch):
        """第一台超时 ⇒ 必须换第二台，而不是直接返回空帧。"""
        calls: list[str] = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                raise requests.Timeout("simulated")
            return _Resp(200, _payload())

        monkeypatch.setattr(requests, "get", fake_get)
        df = fetch_yahoo_chart_direct("AAPL", "2026-10-20", "2026-10-24")
        assert len(df) == 2
        assert YAHOO_CHART_HOSTS[0] in calls[0]
        assert YAHOO_CHART_HOSTS[1] in calls[1]

    def test_all_hosts_down_returns_empty_frame(self, monkeypatch):
        """全部主机不可达 ⇒ 返回空帧（调用方据此走别的回退），不得抛异常。"""
        monkeypatch.setattr(requests, "get",
                            lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("down")))
        df = fetch_yahoo_chart_direct("AAPL", "2026-10-20", "2026-10-24")
        assert df.empty

    def test_non_200_falls_through(self, monkeypatch):
        seq = [_Resp(429), _Resp(200, _payload())]
        monkeypatch.setattr(requests, "get", lambda *a, **k: seq.pop(0))
        df = fetch_yahoo_chart_direct("AAPL", "2026-10-20", "2026-10-24")
        assert len(df) == 2


@pytest.mark.unit
class TestMissingFields:
    def test_missing_high_does_not_crash(self, monkeypatch):
        """缺 `high` 字段时不得抛 ValueError（旧实现会，且被外层吞成空帧）。"""
        monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, _payload(with_high=False)))
        df = fetch_yahoo_chart_direct("AAPL", "2026-10-20", "2026-10-24", auto_adjust=False)
        assert len(df) == 2
        assert "High" in df.columns

    def test_auto_adjust_scales_ohlc(self, monkeypatch):
        """复权口径：O/H/L 按 adjclose/close 比值缩放，Close 用 adjclose。"""
        body = _payload()
        body["chart"]["result"][0]["indicators"]["adjclose"][0]["adjclose"] = [50.25, 50.75]
        monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(200, body))
        df = fetch_yahoo_chart_direct("AAPL", "2026-10-20", "2026-10-24")
        assert df["Close"].iloc[0] == pytest.approx(50.25)
        assert df["Open"].iloc[0] == pytest.approx(50.0)   # 100.0 × (50.25/100.5)
