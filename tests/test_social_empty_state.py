"""社媒空态与新闻降级兜底的回归锁（2026-11-05 NVDA 轮事故）。

事故一（假绿）：`fetch_stocktwits_messages` / `fetch_reddit_posts` 在「窗口内无消息」时
返回人类可读空态串（`<no StockTwits messages ...>` / `r/stocks: <no posts found mentioning ...>`），
这两串既非空、也不含既有占位标记 ⇒ `_safe_call` 把通道记成 **ok**。
后果：健康度显示 social 通道正常，而 §7 只有一行「无消息」；情绪分析师若照信通道状态，
会把「没采到样本」当成「情绪中性」。

事故二（降级冒充）：Yahoo 历史新闻接口整体故障时，RSS 头条端点仍可用，但它只覆盖约 1 小时。
若把它当窗口新闻并记 ok，就是拿 1 小时头条冒充 7 天窗口。
"""
from __future__ import annotations

import pytest

from wb_analysis.collect import _PLACEHOLDER_MARKERS, _safe_call, _yahoo_rss_news

ST_EMPTY = ("<no StockTwits messages for $NVDA within 2026-10-28..2026-11-04 "
            "(public stream serves only recent messages)>")
REDDIT_EMPTY = "r/stocks: <no posts found mentioning NVDA in the past 7 days>"
REAL_ST = "Bullish: 6 (20%) · Bearish: 4 (13%) · Unlabeled: 20 · Total: 30 most-recent messages"


@pytest.mark.unit
class TestSocialEmptyStateIsNotGreen:
    @pytest.mark.parametrize("empty", [ST_EMPTY, REDDIT_EMPTY])
    def test_empty_state_marked_unavailable(self, empty):
        """★ 事故一回归锁：窗口内无消息必须记 unavailable，不能记 ok。"""
        st, txt = _safe_call("probe", lambda: empty, retries=0)
        assert st == "unavailable", f"空态串被误判为 {st}：{empty[:40]}"
        assert txt == empty, "状态改了，但正文应原样保留（不吞证据）"

    def test_real_messages_still_ok(self):
        """反向保护：真有数据不能被新标记误伤。"""
        st, _ = _safe_call("probe", lambda: REAL_ST, retries=0)
        assert st == "ok"

    def test_markers_are_long_enough(self):
        """标记串太短会误伤正文（历史上踩过 'no global news' 的坑）。"""
        for m in _PLACEHOLDER_MARKERS:
            assert len(m) >= 12, f"占位标记过短，易误伤：{m!r}"


@pytest.mark.unit
class TestYahooRssFallback:
    RSS = """<?xml version="1.0"?><rss><channel>
    <item><title>5-star analyst resets Nvidia stock target</title>
          <pubDate>Thu, 05 Nov 2026 00:37:00 +0000</pubDate></item>
    <item><title>Midterms put a lid on AI spending</title>
          <pubDate>Thu, 05 Nov 2026 00:09:00 +0000</pubDate></item>
    </channel></rss>"""

    def test_parses_items(self, monkeypatch):
        import io

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp(self.RSS.encode()))
        out = _yahoo_rss_news("NVDA")
        assert "5-star analyst resets Nvidia stock target" in out
        assert "Midterms put a lid on AI spending" in out
        assert out.count("###") == 2

    def test_raises_on_empty_feed(self, monkeypatch):
        """空 feed 必须抛错，让调用方走「双源失败」分支，而不是返回空串装成功。"""
        import io

        class _Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr("urllib.request.urlopen",
                            lambda *a, **k: _Resp(b"<?xml version='1.0'?><rss><channel></channel></rss>"))
        with pytest.raises(RuntimeError):
            _yahoo_rss_news("NVDA")
