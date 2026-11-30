"""窗口化新闻替代源（Google News RSS）的契约。

背景（2026-11-30 GOOG 轮实测）：Yahoo `Ticker().news` 对全 symbol 返回
`*** YAHOO! FINANCE IS CURRENTLY DOWN! ***`，`Search()` 兜底已被否决（语义不专属、
窗口过滤后为空），于是 §5 只剩「最近 1 小时头条流」，新闻分析师拿不到窗口内事件。
修法是接一条**能按 pubDate 硬过滤**的独立源，成功则落 `news.json` 让台账降级。

本文件锁三件事：
1. 窗口外的条目必须被丢弃（否则就是拿 1 小时头条 / 两周前旧闻冒充窗口新闻）；
2. 窗口内 0 条时必须抛错（让调用方退守下一级，而不是静默返回空串）；
3. 补救副档 `news.json` 必须能被缺口台账识别为有效补救（status 白名单内）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wb_analysis import collect


class _FakeResp:
    def __init__(self, text: str):
        self._text = text

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._text.encode("utf-8")


def _rss(items: list[tuple[str, str, str]]) -> str:
    from xml.sax.saxutils import escape

    body = "".join(
        f"<item><title>{escape(t)}</title><pubDate>{escape(d)}</pubDate>"
        f"<source>{escape(s)}</source><link>https://example.com/{i}</link></item>"
        for i, (t, d, s) in enumerate(items)
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss><channel>{body}</channel></rss>'


def _patch(monkeypatch, items: list[tuple[str, str, str]]) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout=None: _FakeResp(_rss(items))
    )


@pytest.mark.unit
class TestWindowedGoogleNewsRss:
    def test_out_of_window_items_are_dropped(self, monkeypatch):
        _patch(monkeypatch, [
            ("Alphabet beats cloud estimates", "Sat, 28 Nov 2026 13:00:00 GMT", "Reuters"),
            ("Google unveils new TPU", "Mon, 30 Nov 2026 14:10:00 GMT", "The Verge"),
            ("Stale story from two weeks ago", "Mon, 16 Nov 2026 09:00:00 GMT", "Old Wire"),
        ])
        out = collect._google_news_rss("GOOG", "2026-11-23", "2026-11-30")
        assert "Alphabet beats cloud estimates" in out
        assert "Google unveils new TPU" in out
        assert "Stale story from two weeks ago" not in out
        assert out.count("### ") == 2
        # 每条都必须带 ISO 日期，供分析师标注事件时点
        assert "[2026-11-30]" in out and "[2026-11-28]" in out

    def test_empty_window_raises_so_caller_falls_back(self, monkeypatch):
        _patch(monkeypatch, [
            ("Way too old", "Mon, 01 Sep 2026 09:00:00 GMT", "Old Wire"),
        ])
        with pytest.raises(RuntimeError):
            collect._google_news_rss("GOOG", "2026-11-23", "2026-11-30")

    def test_items_without_pubdate_are_not_admitted(self, monkeypatch):
        """无 pubDate 就无法证明在窗口内 ⇒ 不得放行（宁可少，不可混入旧闻）。"""
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda req, timeout=None: _FakeResp(
                '<?xml version="1.0"?><rss><channel><item>'
                "<title>Undated headline</title></item></channel></rss>"
            ),
        )
        with pytest.raises(RuntimeError):
            collect._google_news_rss("GOOG", "2026-11-23", "2026-11-30")

    def test_option_quote_pages_are_not_news(self, monkeypatch):
        """`"GOOG stock"` 检索会召回期权合约报价页，那不是新闻事件。"""
        _patch(monkeypatch, [
            ("GOOG Dec 2026 262.500 call (GOOG261211C00262500) Stock Price, News, Quote & History",
             "Mon, 30 Nov 2026 12:00:00 GMT", "Yahoo! Finance Canada"),
            ("Alphabet shares rise on cloud momentum",
             "Mon, 30 Nov 2026 13:00:00 GMT", "Reuters"),
        ])
        out = collect._google_news_rss("GOOG", "2026-11-23", "2026-11-30")
        assert "Stock Price, News, Quote" not in out
        assert "Alphabet shares rise on cloud momentum" in out
        assert out.count("### ") == 1

    def test_dedupes_repeated_titles(self, monkeypatch):
        dup = ("Same headline syndicated twice", "Sun, 29 Nov 2026 10:00:00 GMT", "Wire")
        _patch(monkeypatch, [dup, dup])
        out = collect._google_news_rss("GOOG", "2026-11-23", "2026-11-30")
        assert out.count("### ") == 1


@pytest.mark.unit
class TestNewsRemedySidecar:
    def test_sidecar_is_valid_remedy_and_keeps_primary_status(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(collect, "EV_DIR", tmp_path)
        path = collect._write_news_remedy("GOOG", "2026-11-30", "2026-11-23", 7, "unavailable")
        assert path.name == "GOOG_2026-11-30.news.json"

        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["status"] == "verified"
        assert data["substitute_source"] == "google_news_rss"
        assert data["item_count"] == 7
        # 关键：不得把主通道状态改成 ok（否则「主通道挂了」这件事会被假绿掩盖）
        assert data["primary_status"] == "unavailable"

        from wb_analysis import _gap_ledger as gl

        assert gl._is_remedy_valid(path) is True
        assert gl.RULES["get_news"]["remedy_file"] == "news.json"
