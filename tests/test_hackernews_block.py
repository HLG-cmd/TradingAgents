"""Hacker News 社媒第二源（Reddit 替代）的契约锁。

背景（2026-11-20 NVDA 轮）：Reddit 官方 RSS 对本机出口 IP 及平台独立出口**均**
返回 266 字节空 feed（HTTP 404）、JSON API 403、公共镜像（redlib/teddit/RSSHub/
pullpush）全部被 WAF/验证码拦截 ⇒ Reddit 通道已是**结构性源站封锁**，非采集器
bug、亦非网络抖动。采集器把社媒第二源从 Reddit 换成 Hacker News（Algolia 官方
免费搜索 API），本文件锁定它的行为。

三个必须守住的契约：
1. **别名命中**：HN 标题多写公司名（"Nvidia"）而非代码（"NVDA"），只用 ticker
   过滤会漏掉标题型关键新闻。别名表要能命中，且不误伤子串（"Intel"↛"Intelligence"）。
2. **失败/空态 ≠ 情绪中性**：取不到或窗口内无命中，必须返回含占位标记的串，
   由 `_safe_call` 判 unavailable —— 绝不包装成"没消息=中性"。
3. **网络异常向上抛**：让 `_safe_call` 的退避重试接管，而不是静默返回空串。
"""

from __future__ import annotations

import json

import pytest

from wb_analysis import collect
from wb_analysis.collect import _hackernews_block, _safe_call


class _Resp:
    """最小可作上下文的响应对象，read() 返回预置字节。"""

    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, size=-1):
        return self._payload if size is None or size < 0 else self._payload[:size]


def _json_resp(obj) -> _Resp:
    return _Resp(json.dumps(obj).encode("utf-8"))


def _feed(stories=None, comments=None):
    """按 collect 的调用顺序（story 先、comment 后）提供两个响应。"""

    calls = [_json_resp({"hits": stories or []}), _json_resp({"hits": comments or []})]
    it = iter(calls)

    def _fake_urlopen(*a, **k):
        return next(it)

    return _fake_urlopen


@pytest.mark.unit
class TestHackerNewsParsing:
    def test_parses_stories_and_comments(self, monkeypatch):
        stories = [{
            "title": "$NVDA earnings beat",
            "points": 56, "num_comments": 47, "created_at": "2026-11-17T10:00:00Z",
        }]
        comments = [{
            "comment_text": "NVDA forward P/E is ~16 after normalizing",
            "created_at": "2026-11-19T10:00:00Z",
        }]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, comments))
        out = _hackernews_block("NVDA", "2026-11-13", "2026-11-20")
        assert "Stories mentioning NVDA: 1" in out
        assert "$NVDA earnings beat" in out
        assert "Comments mentioning NVDA: 1" in out
        assert "forward P/E" in out

    def test_company_alias_matches_title(self, monkeypatch):
        """标题写 "Nvidia" 不写 "NVDA" 也必须命中（实测漏过关键新闻）。"""
        stories = [{
            "title": "Nvidia Chair says board doesn't intend to reinstate Huang",
            "points": 56, "num_comments": 47, "created_at": "2026-11-17T10:00:00Z",
        }]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("NVDA", "2026-11-13", "2026-11-20")
        assert "Nvidia Chair" in out
        assert "Stories mentioning NVDA: 1" in out

    def test_unrelated_titles_are_filtered(self, monkeypatch):
        stories = [
            {"title": "Nvidia driver writes to the SSD constantly",  # 无 NVDA/Nvidia 股票语义也含 Nvidia → 会命中
             "points": 4, "num_comments": 1, "created_at": "2026-11-18T10:00:00Z"},
            {"title": "Rust 1.90 released",
             "points": 300, "num_comments": 90, "created_at": "2026-11-18T10:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("NVDA", "2026-11-13", "2026-11-20")
        assert "Rust 1.90" not in out
        assert "Nvidia driver" in out

    def test_alias_does_not_overmatch_substring(self, monkeypatch):
        """别名用独立 token 边界：Intel 不能命中 "Intelligence"。"""
        stories = [{"title": "Artificial Intelligence is eating software",
                    "points": 10, "num_comments": 0, "created_at": "2026-11-18T10:00:00Z"}]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("INTC", "2026-11-13", "2026-11-20")
        assert "Artificial Intelligence" not in out


@pytest.mark.unit
class TestHackerNewsUnavailableIsNotNeutral:
    def test_empty_window_returns_placeholder(self, monkeypatch):
        monkeypatch.setattr("urllib.request.urlopen", _feed([], []))
        out = _hackernews_block("NVDA", "2026-11-13", "2026-11-20")
        assert out.startswith("<no Hacker News posts found")
        assert "NVDA" in out

    @pytest.mark.parametrize("feed", [([], []), (
        [{"title": "Rust 1.90 released", "created_at": "2026-11-18T10:00:00Z"}], []
    )])
    def test_empty_state_marked_unavailable_by_safe_call(self, monkeypatch, feed):
        """★ 空态/无关必须被 _safe_call 判 unavailable，不能记 ok（否则假绿）。"""
        monkeypatch.setattr("urllib.request.urlopen", _feed(*feed))
        st, txt = _safe_call("HackerNews", _hackernews_block,
                             "NVDA", "2026-11-13", "2026-11-20", retries=0)
        assert st == "unavailable", f"空态被误判为 {st}"
        assert txt  # 正文原样保留，不吞证据

    def test_real_data_is_ok(self, monkeypatch):
        """反向保护：真有数据不能被新标记误伤。"""
        stories = [{"title": "$NVDA pops 5%", "points": 10, "num_comments": 1,
                    "created_at": "2026-11-18T10:00:00Z"}]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        st, _ = _safe_call("HackerNews", _hackernews_block,
                           "NVDA", "2026-11-13", "2026-11-20", retries=0)
        assert st == "ok"


@pytest.mark.unit
class TestHackerNewsFailureRaises:
    def test_network_error_raises_runtimeerror(self, monkeypatch):
        """网络异常向上抛，交由 _safe_call 退避重试 —— 不静默返回空串。"""
        def _boom(*a, **k):
            raise OSError("connection reset")

        monkeypatch.setattr("urllib.request.urlopen", _boom)
        with pytest.raises(RuntimeError):
            _hackernews_block("NVDA", "2026-11-13", "2026-11-20")

    def test_bad_json_raises_runtimeerror(self, monkeypatch):
        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp(b"<<not json>>"))
        with pytest.raises(RuntimeError):
            _hackernews_block("NVDA", "2026-11-13", "2026-11-20")


@pytest.mark.unit
class TestHackerNewsAmbiguousSymbols:
    """歧义代码（2026-11-26 PDD 轮）：裸 token 命中的全是无关技术帖。

    实测 Algolia 返回 "Show HN: PDD – Probabilistic De-Duplication"（2016）、
    "pdd – tiny date, time diff utility"、"Pizza Driven Development" 等，
    若放行就等于把十年前的技术帖当作 PDD 情绪证据。
    """

    def test_bare_symbol_noise_is_filtered(self, monkeypatch):
        stories = [
            {"title": "Show HN: PDD – Probabilistic De-Duplication of Streams",
             "points": 86, "num_comments": 12, "created_at": "2026-11-18T10:00:00Z"},
            {"title": "Pizza Driven Development (PDD) at scale",
             "points": 5, "num_comments": 0, "created_at": "2026-11-18T10:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("PDD", "2026-11-19", "2026-11-26")
        assert "Probabilistic De-Duplication" not in out
        assert "Pizza Driven Development" not in out
        assert out.startswith("<no Hacker News posts found")

    def test_cashtag_and_aliases_still_match(self, monkeypatch):
        stories = [
            {"title": "$PDD jumps 13% after Q3",
             "points": 20, "num_comments": 3, "created_at": "2026-11-20T10:00:00Z"},
            {"title": "Temu owner PDD Holdings beats estimates",
             "points": 8, "num_comments": 1, "created_at": "2026-11-20T10:00:00Z"},
            {"title": "Pinduoduo's merchant ad revenue grows",
             "points": 4, "num_comments": 0, "created_at": "2026-11-20T10:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("PDD", "2026-11-19", "2026-11-26")
        assert "Stories mentioning PDD: 3" in out
        assert "$PDD jumps 13%" in out
        assert "Temu owner" in out
        assert "Pinduoduo" in out

    def test_spy_common_word_noise_is_filtered(self, monkeypatch):
        """SPY 是英文常用词（间谍）：裸 token 命中的是时政/产品帖，不是 ETF。

        2026-11-29 轮实测：8 条命中里 7 条是 "Jensen Huang Spy Story"、
        "spy balloons"、"Slope Spy"、"Congress Watch" 之类，仅 1 条真与 ETF 相关。
        """
        stories = [
            {"title": "Jensen Huang Spy Story Is a Hoax",
             "points": 61, "num_comments": 85, "created_at": "2026-11-24T10:00:00Z"},
            {"title": "Show HN: Slope Spy, compare 3D ski resorts side by side",
             "points": 2, "num_comments": 0, "created_at": "2026-11-25T10:00:00Z"},
            {"title": "$SPY hits record high as megacap earnings beat",
             "points": 12, "num_comments": 2, "created_at": "2026-11-26T10:00:00Z"},
            {"title": "SPDR S&P 500 ETF Trust crosses $700 billion in assets",
             "points": 6, "num_comments": 1, "created_at": "2026-11-27T10:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("SPY", "2026-11-22", "2026-11-29")
        assert "Spy Story" not in out
        assert "Slope Spy" not in out
        assert "Stories mentioning SPY: 2" in out
        assert "$SPY hits record high" in out
        assert "SPDR" in out

    def test_ant_common_word_noise_is_filtered(self, monkeypatch):
        """ANT 是英文常用词（蚂蚁）也是软件名：2026-12-01 Anthropic 轮实测命中火蚁与脚本语言。"""
        stories = [
            {"title": "Sydney Fire Ant Infestation",
             "points": 114, "num_comments": 92, "created_at": "2026-11-26T10:00:00Z"},
            {"title": "Show HN: Ant – A scripting language with goroutines and static types",
             "points": 16, "num_comments": 5, "created_at": "2026-11-24T10:00:00Z"},
            {"title": "Anthropic has made a major breakthrough in theoretical cryptanalysis",
             "points": 645, "num_comments": 616, "created_at": "2026-11-29T10:00:00Z"},
            {"title": "$ANT rebounds above $105 after IPO dip",
             "points": 42, "num_comments": 19, "created_at": "2026-11-30T10:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("ANT", "2026-11-24", "2026-12-01")
        assert "Fire Ant" not in out
        assert "scripting language" not in out
        assert "Stories mentioning ANT: 2" in out
        assert "Anthropic" in out
        assert "$ANT rebounds" in out

    def test_alias_table_declares_pdd(self):
        assert "PDD" in collect._HN_NAME_ALIASES
        assert "PDD" in collect._HN_AMBIGUOUS_SYMBOLS
        assert "SPY" in collect._HN_AMBIGUOUS_SYMBOLS
        assert "ANT" in collect._HN_NAME_ALIASES
        assert "ANT" in collect._HN_AMBIGUOUS_SYMBOLS
        # 非歧义标的仍按原规则放行裸代码（不能因新增约束误伤 NVDA 等）
        assert "NVDA" not in collect._HN_AMBIGUOUS_SYMBOLS


@pytest.mark.unit
class TestSocialSectionUsesHackerNews:
    def test_social_targets_include_hackernews_not_reddit(self):
        """锁死：社媒第二源已由 Reddit 换成 HackerNews，且 StockTwits 仍在首位。"""
        src = collect._collect_social_section
        import inspect

        text = inspect.getsource(src)
        assert "_hackernews_block" in text
        assert '("Reddit", _reddit_block)' not in text
        # StockTwits 必须排第一：_tw_span 只读 social_lines[0]
        assert text.index("StockTwits") < text.index("HackerNews")

    def test_skipped_state_lists_hackernews(self):
        health, _ = collect._collect_social_section("NVDA", "2026-11-20", with_social=False)
        assert health == {"social:StockTwits": "skipped", "social:HackerNews": "skipped"}


@pytest.mark.unit
class TestHackerNewsExpandedAliases:
    """扩展别名表与检索词映射契约（2026-12-23）。"""

    @pytest.mark.parametrize(
        ("sym", "expected_query"),
        [
            ("TSM", "TSMC"),
            ("WDC", "Western Digital"),
            ("SNDK", "SanDisk"),
            ("SKHY", "SK Hynix"),
            ("SPX", "S&P 500"),
            ("BTC-USD", "Bitcoin"),
            ("COIN", "Coinbase"),
            ("NET", "Cloudflare"),
            ("NVDA", "NVDA"),
        ],
    )
    def test_resolve_query_term_uses_alias_only_when_needed(self, sym, expected_query):
        q, _ = collect._resolve_hn_query_and_pattern(sym)
        assert q == expected_query

    def test_new_ambiguous_symbols_filter_common_word_noise(self, monkeypatch):
        stories = [
            {"title": "Flip a coin to decide your cloud provider",
             "points": 50, "num_comments": 20, "created_at": "2026-12-20T10:00:00Z"},
            {"title": "Coinbase launches institutional custody upgrade",
             "points": 80, "num_comments": 35, "created_at": "2026-12-21T10:00:00Z"},
            {"title": "$COIN surges after volume beat",
             "points": 15, "num_comments": 4, "created_at": "2026-12-21T12:00:00Z"},
        ]
        monkeypatch.setattr("urllib.request.urlopen", _feed(stories, []))
        out = _hackernews_block("COIN", "2026-12-15", "2026-12-22")
        assert "Flip a coin" not in out
        assert "Stories mentioning COIN: 2" in out
        assert "Coinbase" in out
        assert "$COIN surges" in out

    def test_all_special_sets_have_declared_aliases(self):
        for sym in collect._HN_AMBIGUOUS_SYMBOLS | collect._HN_QUERY_BY_ALIAS:
            assert collect._HN_NAME_ALIASES.get(sym), f"{sym} 缺少 _HN_NAME_ALIASES 定义"
