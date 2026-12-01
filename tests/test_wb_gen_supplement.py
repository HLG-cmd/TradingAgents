"""wb_analysis/_gen_supplement.py::_selfcalc_section 的单元测试。

覆盖率缺口补充(P2)——`_selfcalc_section` 本身不碰网络(调用方 `main()` 已经
把 `info`/`fi` 取好传进来)，真正发起网络请求的是其内部 `from wb_analysis
import _selfcalc_valuation as sv` 之后调用的 `sv.selfcalc`/`sv.render_markdown`。
这里把这两个点 mock 掉，只测 `_selfcalc_section` 自身的职责：
  1. 从 `info` 过滤出非空 vendor 字段传给 `sv.render_markdown`
  2. 正常路径下在渲染结果后追加固定的"报表类比率补法"说明文字
  3. `sv.selfcalc`/`sv.render_markdown` 任何异常都不传播，走兜底文案

★ vendor 过滤规则已用转录自源码的真实字典推导式核对（2026-12-01）：
  过滤条件是 Python 真值判断（`if v`），不是 `is not None` —— 这意味着
  `0`、`0.0`、`""` 这类"技术上有效但恰好等于假值"的输入也会被一并滤掉，
  这是源码本身的既有行为，不是本次新发现的 bug，测试按此行为断言。
"""
from __future__ import annotations

from wb_analysis import _gen_supplement as gs


class _FakeSelfcalcModule:
    """顶替 `wb_analysis._selfcalc_valuation`，记录被传入的参数供断言。"""

    def __init__(self, selfcalc_return=None, selfcalc_raises=None, render_return="RENDERED"):
        self.selfcalc_return = selfcalc_return if selfcalc_return is not None else {"ticker": "X"}
        self.selfcalc_raises = selfcalc_raises
        self.render_return = render_return
        self.selfcalc_calls = []
        self.render_calls = []

    def selfcalc(self, ticker, date, *, ttm_net_income=None, ttm_revenue=None):
        self.selfcalc_calls.append(
            {"ticker": ticker, "date": date, "ttm_net_income": ttm_net_income, "ttm_revenue": ttm_revenue}
        )
        if self.selfcalc_raises:
            raise self.selfcalc_raises
        return self.selfcalc_return

    def render_markdown(self, sc, vendor):
        self.render_calls.append({"sc": sc, "vendor": vendor})
        return self.render_return


def _patch_sv(monkeypatch, fake_module):
    """把 `wb_analysis._selfcalc_valuation` 换成假模块。

    `_selfcalc_section` 内部用 `from wb_analysis import _selfcalc_valuation as sv`
    做局部导入，因此补丁必须打在 `wb_analysis` 包属性上，而不是
    `_gen_supplement` 模块的全局命名空间（后者在导入时不存在该名字）。
    """
    import wb_analysis

    monkeypatch.setattr(wb_analysis, "_selfcalc_valuation", fake_module, raising=False)


def test_vendor_dict_filters_falsy_values_including_zero(monkeypatch):
    """0 / 0.0 / None 这类假值字段不得传给 render_markdown 的 vendor 参数。"""
    fake = _FakeSelfcalcModule()
    _patch_sv(monkeypatch, fake)

    info = {
        "marketCap": 1_500_000_000,
        "trailingPE": 0,                          # 假值，应被滤掉
        "priceToBook": None,                      # 应被滤掉
        "priceToSalesTrailing12Months": 3.5,
        "fiftyTwoWeekHigh": 200.0,
        "fiftyTwoWeekLow": 0.0,                   # 假值，应被滤掉（源码既有行为）
        "fiftyDayAverage": 190.0,
        "twoHundredDayAverage": 180.0,
    }
    gs._selfcalc_section("NVDA", "2026-11-01", info, {})

    vendor = fake.render_calls[0]["vendor"]
    assert "PE Ratio (TTM)" not in vendor
    assert "Price to Book" not in vendor
    assert "52 Week Low" not in vendor
    assert vendor["Market Cap"] == 1_500_000_000
    assert vendor["Price to Sales (TTM)"] == 3.5


def test_happy_path_appends_fixed_ratio_note_after_render(monkeypatch):
    """正常路径：返回值 = render_markdown 的结果 + 固定的"报表类比率补法"说明。"""
    fake = _FakeSelfcalcModule(render_return="## 自算结果\n一些内容\n")
    _patch_sv(monkeypatch, fake)

    body = gs._selfcalc_section("NVDA", "2026-11-01", {"netIncomeToCommon": 100, "totalRevenue": 500}, {})

    assert body.startswith("## 自算结果\n一些内容\n")
    assert "报表类比率（PE/PB/PS）的补法" in body
    assert "selfcalc(t, d, fy_net_income" in body
    # ttm_net_income/ttm_revenue 必须原样从 info 传给 sv.selfcalc
    call = fake.selfcalc_calls[0]
    assert call["ttm_net_income"] == 100
    assert call["ttm_revenue"] == 500
    assert call["ticker"] == "NVDA"
    assert call["date"] == "2026-11-01"


def test_selfcalc_exception_does_not_propagate_and_returns_fallback(monkeypatch):
    """sv.selfcalc 抛任何异常都不得传播出去，必须返回带错误类型/信息的兜底文案。"""
    fake = _FakeSelfcalcModule(selfcalc_raises=RuntimeError("cache missing"))
    _patch_sv(monkeypatch, fake)

    body = gs._selfcalc_section("NVDA", "2026-11-01", {}, {})

    assert "自算通道不可用" in body
    assert "RuntimeError" in body
    assert "cache missing" in body


def test_render_markdown_exception_also_falls_back(monkeypatch):
    """渲染阶段的异常同样要落到同一个兜底分支，不只是 selfcalc 阶段。"""
    class _RenderFails(_FakeSelfcalcModule):
        def render_markdown(self, sc, vendor):
            raise ValueError("bad vendor shape")

    fake = _RenderFails()
    _patch_sv(monkeypatch, fake)

    body = gs._selfcalc_section("NVDA", "2026-11-01", {}, {})

    assert "自算通道不可用" in body
    assert "ValueError" in body
    assert "bad vendor shape" in body
