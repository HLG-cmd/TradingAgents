"""指数新闻通道的「主源 → ETF 代理」回退判据（2026-11-04 NDX 事故回归锁）。

事故：Yahoo 新闻接口整体故障时，主源与代理都返回
`Error fetching news for X: *** YAHOO! FINANCE IS CURRENTLY DOWN! ***`。
原判据只认 `"No news found" in txt or not txt.strip()` ⇒ 文本非空、又不含那句话
⇒ **回退不触发**，证据包 §7 只剩一行报错，通道记 unavailable。

这属于「失败被包装成人类可读字符串」的第三类静默失败（前两类：占位串、空态串）。
"""
from __future__ import annotations

import pytest

from wb_analysis.collect_index import _resolve_index_news

DOWN = "Error fetching news for ^NDX: *** YAHOO! FINANCE IS CURRENTLY DOWN! ***"
DOWN_PROXY = "Error fetching news for QQQ: *** YAHOO! FINANCE IS CURRENTLY DOWN! ***"
REAL_NEWS = "### NVDA beats estimates\n\n### AAPL 内存成本承压\n"


@pytest.mark.unit
class TestResolveIndexNews:
    def test_ok_with_content_is_untouched_and_proxy_not_called(self):
        """主源有内容 ⇒ 原样返回，且**不应**再打一次网络。"""
        called = []

        def proxy():
            called.append(1)
            return "ok", REAL_NEWS

        st, txt = _resolve_index_news("ok", REAL_NEWS, proxy)
        assert (st, txt) == ("ok", REAL_NEWS)
        assert called == [], "主源正常时不该调用代理"

    def test_primary_error_falls_back_to_proxy(self):
        """★ 事故回归锁：主源报错（非空、不含 No news found）也必须回退。"""
        st, txt = _resolve_index_news("unavailable", DOWN, lambda: ("ok", REAL_NEWS))
        assert st == "ok", "回退成功必须把状态改成 ok，否则台账凭空多一条缺口"
        assert "口径声明" in txt and "ETF 代理" in txt
        assert REAL_NEWS in txt

    def test_primary_empty_state_falls_back_to_proxy(self):
        """主源返回自然语言空态（No news found）也要回退。"""
        st, txt = _resolve_index_news("unavailable", "No news found for ^NDX", lambda: ("ok", REAL_NEWS))
        assert st == "ok" and "口径声明" in txt

    def test_both_failed_keeps_failure_and_names_both_sources(self):
        """双源失败：状态保持失败，正文写清两侧错误，且不得粉饰。"""
        st, txt = _resolve_index_news("unavailable", DOWN, lambda: ("unavailable", DOWN_PROXY))
        assert st == "unavailable", "双源失败绝不能记 ok（假绿）"
        assert "新闻通道不可用" in txt
        assert "YAHOO! FINANCE IS CURRENTLY DOWN!" in txt
        assert "不得" in txt

    def test_primary_ok_but_blank_and_proxy_failed_keeps_original(self):
        """主源 ok 但只有空白 + 代理也失败 ⇒ 保持原状（不改状态、不编造声明）。"""
        st, txt = _resolve_index_news("ok", "   \n ", lambda: ("unavailable", DOWN_PROXY))
        assert st == "ok"
        assert txt == "   \n "

    def test_primary_unavailable_and_proxy_empty_state_is_declared(self):
        """主源 unavailable（空态）+ 代理仍空态 ⇒ 归入「双源失败」并如实声明。"""
        st, txt = _resolve_index_news("unavailable", "No news found for ^NDX",
                                      lambda: ("unavailable", "No news found for QQQ"))
        assert st == "unavailable"
        assert "新闻通道不可用" in txt

    def test_whitespace_only_primary_triggers_fallback(self):
        st, txt = _resolve_index_news("ok", "   \n ", lambda: ("ok", REAL_NEWS))
        assert st == "ok" and "口径声明" in txt
