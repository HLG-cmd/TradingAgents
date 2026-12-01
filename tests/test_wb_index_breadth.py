"""`index_breadth.py`（指数广度）—— 离线测试。

锁两件 2026-11-02 实测踩到的事：

1. **下载全失败必须降级为 error，不能崩**：`_download_close_chunked` 返回 `None` 时，
   `compute_breadth` 要返回 `{"error": ...}`。
2. **被剔除的成分股必须留名留因**：只报 `n_valid` 计数会让下游把
   「静态名单滞后（摘牌）」误读成「数据不全」。两种剔除原因必须可区分：
   `无价格数据：摘牌/停牌/代码变更` vs `历史不足：N 根 < 180，多为新成分股`。

全部离线：`_download_close_chunked` 被整体 mock，不触碰 yfinance。
"""
from __future__ import annotations

import pandas as pd
import pytest

from wb_analysis import index_breadth as ib


def _series(values: list[float]) -> pd.Series:
    return pd.Series(values, index=pd.date_range("2025-01-01", periods=len(values), freq="B"))


def _flat(n: int = 200, price: float = 100.0) -> pd.Series:
    return _series([price] * n)


def _rising_tail(n: int = 200, base: float = 100.0, step: float = 5.0, tail: int = 20) -> pd.Series:
    """前 n-tail 根平盘，最后 tail 根线性上行 —— 便于手算 ret20/60/120。"""
    vals = [base] * (n - tail) + [base + step * (i + 1) for i in range(tail)]
    return _series(vals)


@pytest.fixture()
def stub_download(monkeypatch):
    def _install(frame):
        monkeypatch.setattr(ib, "_download_close_chunked", lambda tickers, period="1y": frame)
    return _install


# ── 降级路径 ────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_download_failure_returns_error_not_crash(stub_download):
    stub_download(None)
    assert ib.compute_breadth(["A", "B"]) == {"error": "成分股价格下载全部失败"}


@pytest.mark.unit
def test_no_usable_constituent_returns_error(stub_download):
    stub_download(pd.DataFrame({"A": _series([100.0] * 10)}))   # 只有 10 根，全部不足
    out = ib.compute_breadth(["A"])
    assert out == {"error": "无有效成分股价格数据"}


# ── 剔除明细：留名 + 留因 ───────────────────────────────────────────────

@pytest.mark.unit
def test_missing_column_recorded_as_delisted(stub_download):
    """代码不在下载结果里 ⇒ 摘牌/停牌/代码变更，必须点名。"""
    stub_download(pd.DataFrame({"A": _flat(200), "B": _flat(200)}))
    out = ib.compute_breadth(["A", "B", "WBD"])

    reasons = {e["ticker"]: e["reason"] for e in out["excluded"]}
    assert "WBD" in reasons, "被剔除的标的必须留名，不能只留计数"
    assert "摘牌" in reasons["WBD"]


@pytest.mark.unit
def test_short_history_recorded_with_count_and_reason(stub_download):
    """历史不足与摘牌是两种成因，措辞必须不同，且给出实际根数。"""
    stub_download(pd.DataFrame({"A": _flat(200), "NEW": _flat(120)}))
    out = ib.compute_breadth(["A", "NEW"])

    reasons = {e["ticker"]: e["reason"] for e in out["excluded"]}
    assert "NEW" in reasons
    assert "历史不足" in reasons["NEW"] and "120" in reasons["NEW"]
    assert "摘牌" not in reasons["NEW"], "不得把新成分股说成摘牌"


@pytest.mark.unit
def test_excluded_and_universe_counts_are_consistent(stub_download):
    stub_download(pd.DataFrame({"A": _flat(200), "NEW": _flat(50)}))
    out = ib.compute_breadth(["A", "NEW", "GONE"])

    assert out["n_universe"] == 3
    assert out["n_valid"] == 1
    assert len(out["excluded"]) == 2
    assert out["n_valid"] + len(out["excluded"]) == out["n_universe"]


# ── 广度指标：用可手算的合成序列 ────────────────────────────────────────

@pytest.mark.unit
def test_breadth_metrics_on_flat_and_rising_names(stub_download):
    """A 全程平盘（不站上任何均线、涨幅 0）；B 末段上行（站上双均线、涨幅 100%）。"""
    stub_download(pd.DataFrame({"A": _flat(200), "B": _rising_tail(200)}))

    out = ib.compute_breadth(["A", "B"])

    assert out["n_valid"] == 2
    assert out["pct_above_200sma"] == 50.0, "A 不站上、B 站上 ⇒ 50%"
    assert out["pct_above_50sma"] == 50.0
    assert out["pct_up_20d"] == 50.0
    assert out["median_ret20"] == pytest.approx(50.0), "中位 (0 + 100)/2"
    assert out["equal_weight_ret20"] == pytest.approx(50.0)


@pytest.mark.unit
def test_flat_market_has_zero_breadth_and_zero_dispersion(stub_download):
    stub_download(pd.DataFrame({"A": _flat(200), "B": _flat(200)}))
    out = ib.compute_breadth(["A", "B"])

    assert out["pct_above_200sma"] == 0.0
    assert out["pct_up_20d"] == 0.0
    assert out["dispersion_ret20"] == 0.0


@pytest.mark.unit
def test_nan_prices_are_dropped_before_metrics(stub_download):
    """成分股某段有 NaN 时按有效根数判定，不得把 NaN 当价格参与计算。"""
    s = _flat(200)
    s.iloc[0:30] = float("nan")      # 有效 170 根 < 180 ⇒ 应被剔除
    stub_download(pd.DataFrame({"A": _flat(200), "B": s}))

    out = ib.compute_breadth(["A", "B"])

    reasons = {e["ticker"]: e["reason"] for e in out["excluded"]}
    assert "B" in reasons and "历史不足" in reasons["B"]
    assert out["n_valid"] == 1


# ── _download_close_chunked：分块与整轮重试 ────────────────────────────
#
# 为什么单测这段：一次性传 101 只会稳定触发 yfinance 批量限流（实测约 27 只返回
# `possibly delisted`，含 AAPL/AMZN 这类不可能退市的代码），广度样本从 95 只缩到
# 70 只左右且不可复现。分块 20 + 失败整轮重试 2 次是对该问题的修复，
# 这里的用例锁住「分块粒度、重试轮次、全失败降级、全 NaN 列丢弃」四条性质。

def _multi(tickers: list[str], rows: int = 250, base: float = 100.0) -> pd.DataFrame:
    """构造 yf.download 多代码返回形状：列是 (字段, 代码) 的 MultiIndex。"""
    idx = pd.date_range("2025-01-01", periods=rows, freq="B")
    data = {("Close", t): [base + i * 0.1 for i in range(rows)] for t in tickers}
    return pd.DataFrame(data, index=idx)


@pytest.fixture()
def fake_yf(monkeypatch):
    """按 `batches` 里记录的顺序返回预设结果；结果可以是 DataFrame 或异常。"""
    calls: list[list[str]] = []

    def _install(script):
        def _download(batch, **kwargs):
            calls.append(list(batch))
            return script(batch, len(calls))

        monkeypatch.setattr("yfinance.download", _download)
        monkeypatch.setattr("tradingagents.dataflows.nan_daily_fix.patch_download_nan",
                            lambda df, tk: (df, []))
        monkeypatch.setattr(ib.time, "sleep", lambda _s: None)
        return calls

    return _install


@pytest.mark.unit
def test_single_batch_returns_all_columns(fake_yf):
    calls = fake_yf(lambda batch, n: _multi(batch))
    out = ib._download_close_chunked(["AAA", "BBB"], chunk=20)

    assert calls == [["AAA", "BBB"]], "不足一批时应只请求一次"
    assert sorted(out.columns) == ["AAA", "BBB"]


@pytest.mark.unit
def test_large_universe_is_chunked_by_twenty(fake_yf):
    tickers = [f"T{i:02d}" for i in range(45)]
    calls = fake_yf(lambda batch, n: _multi(batch))
    out = ib._download_close_chunked(tickers, chunk=20)

    assert [len(c) for c in calls] == [20, 20, 5], "分块粒度必须是 20"
    assert len(out.columns) == 45


@pytest.mark.unit
def test_only_failed_subset_is_retried(fake_yf):
    """首轮缺一只 ⇒ 第二轮只重试这一只，而不是整批重下。"""
    def _script(batch, n):
        if n == 1:
            return _multi(["AAA"])          # 只回了 AAA，BBB 视为失败
        return _multi(batch)

    calls = fake_yf(_script)
    out = ib._download_close_chunked(["AAA", "BBB"], chunk=20, retries=2)

    assert calls == [["AAA", "BBB"], ["BBB"]], "重试应只针对失败代码"
    assert sorted(out.columns) == ["AAA", "BBB"]


@pytest.mark.unit
def test_all_rounds_failing_returns_none(fake_yf):
    def _boom(batch, n):
        raise RuntimeError("rate limited")

    calls = fake_yf(_boom)
    assert ib._download_close_chunked(["AAA"], retries=2) is None
    assert len(calls) == 3, "retries=2 ⇒ 首轮 + 2 次重试 = 3 轮"


@pytest.mark.unit
def test_all_nan_column_is_dropped(fake_yf):
    """全 NaN 的代码等同没数据，不能混进收盘矩阵（否则均线覆盖率静默失真）。"""
    def _script(batch, n):
        df = _multi(batch)
        df[("Close", batch[-1])] = float("nan")
        return df

    fake_yf(_script)
    out = ib._download_close_chunked(["AAA", "BBB"], chunk=20)
    assert list(out.columns) == ["AAA"]


@pytest.mark.unit
def test_single_ticker_series_shape_is_normalized(fake_yf):
    """yf 对单代码返回 Series 而非 DataFrame，须转成单列帧。"""
    def _script(batch, n):
        return pd.DataFrame({"Close": [100.0, 101.0, 102.0]},
                            index=pd.date_range("2025-01-01", periods=3, freq="B"))

    fake_yf(_script)
    out = ib._download_close_chunked(["AAA"], chunk=20)
    assert list(out.columns) == ["AAA"]
