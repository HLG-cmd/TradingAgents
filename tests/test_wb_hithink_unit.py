"""同花顺公开 REST API（_hithink / collect_a_hithink）与门禁联锁的离线单测（零网络）。

覆盖四项核心补盲能力与工程防线：
1. 代码规范化（.SS → .SH、sh/sz/bj 前缀、非 A 股显式拒收）与时区/as-of 截断；
2. 客户端信封契约：rate_limited 退避重试、daily_limited 零重试+熔断、2xxx/3xxx 即刻止损；
3. westock 灾备第二源：主通道正常零调用，失败时自动补齐 westock 兼容 quote/kline/etf_nav 表；
4. collect_a_hithink.py ETF 链（净值核验/QDII 额度/持有人回撤/宽基期权 PCR）与
   个股链（涨停温度计/龙虎榜机构/热榜排名走势/竞价异动/公告），含历史日防前视偏差；
5. 门禁全链路识别 `.ths.md`（_lint_drafts / _precheck / _role_prompt）。
"""
from __future__ import annotations

import datetime as dt
import io
import json
from urllib.error import HTTPError

import pytest

from wb_analysis import (
    _clock,
    _hithink as ht,
    _lint_drafts,
    _precheck,
    _role_prompt,
    collect_a_hithink as cah,
)


def _ts(date_str: str) -> int:
    d = dt.date.fromisoformat(date_str)
    return int(dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=_clock.CN_TZ).timestamp() * 1000)


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, size: int = -1) -> bytes:
        return self._body if size is None or size < 0 else self._body[:size]


def _http_err(status: int, payload: dict) -> HTTPError:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return HTTPError("https://fuyao.aicubes.cn/api/test", status, "err", {}, io.BytesIO(raw))


@pytest.mark.unit
class TestHithinkHelpersAndConfig:
    @pytest.mark.parametrize(
        ("raw", "expected", "kind"),
        [
            ("513180", "513180.SH", "etf"),
            ("512400.SS", "512400.SH", "etf"),
            ("sh515100", "515100.SH", "etf"),
            ("159915", "159915.SZ", "etf"),
            ("sz161725", "161725.SZ", "etf"),
            ("601899.SS", "601899.SH", "stock"),
            ("600519.SH", "600519.SH", "stock"),
            ("002242.SZ", "002242.SZ", "stock"),
            ("300308", "300308.SZ", "stock"),
            ("430001.BJ", "430001.BJ", "stock"),
            ("bj830799", "830799.BJ", "stock"),
        ],
    )
    def test_to_thscode_and_asset_kind(self, raw, expected, kind):
        assert ht.to_thscode(raw) == expected
        assert ht.infer_asset_kind(raw) == kind

    @pytest.mark.parametrize("bad", ["", "NVDA", "QQQ", "0700.HK", "hkHSTECH", "ABC.SH"])
    def test_to_thscode_rejects_non_a_share(self, bad):
        with pytest.raises(ValueError):
            ht.to_thscode(bad)

    def test_get_api_key_reads_env_and_dotenv(self, monkeypatch, tmp_path):
        env_p = tmp_path / ".env"
        env_p.write_text("# comment\nHITHINK_FINANCE_API_KEY='from-dotenv-key'\n", encoding="utf-8")
        monkeypatch.setattr(ht, "DOTENV_PATH", env_p)
        monkeypatch.delenv(ht.ENV_API_KEY, raising=False)
        assert ht.get_api_key() == "from-dotenv-key"
        assert ht.is_configured() is True

        monkeypatch.setenv(ht.ENV_API_KEY, "from-os-env")
        assert ht.get_api_key() == "from-os-env"

    def test_shanghai_dates_and_asof_filter(self):
        ms_23 = _ts("2026-12-23")
        ms_25 = _ts("2026-12-25")
        assert ht.shanghai_date_from_ms(ms_23) == "2026-12-23"
        s_ms, e_ms = ht.date_to_ms_range("2026-12-20", "2026-12-23")
        assert s_ms < e_ms
        kept, dropped = ht.filter_items_asof(
            [{"nav_date": ms_23, "v": 1}, {"nav_date": ms_25, "v": 2}],
            "2026-12-23",
            ms_field="nav_date",
        )
        assert len(kept) == 1 and dropped == 1
        kept2, dropped2 = ht.filter_items_asof(
            [{"date": "2026-12-22"}, {"date": "2026-12-24"}],
            "2026-12-23",
            date_field="date",
        )
        assert len(kept2) == 1 and dropped2 == 1


@pytest.mark.unit
class TestHithinkClientContract:
    def test_success_sends_x_api_key_and_unwraps_data(self, monkeypatch):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["key"] = req.get_header("X-api-key")
            return _FakeResp({"code": 0, "message": "success", "request_id": "r1", "data": {"ok": 1}})

        monkeypatch.setattr(ht, "urlopen", fake_urlopen)
        cli = ht.HithinkClient("secret-k", retries=2, delay=0.0, sleep_fn=lambda _: None)
        assert cli.get("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"}) == {"ok": 1}
        assert seen["key"] == "secret-k"
        assert "thscodes=600519.SH" in seen["url"]

    def test_rate_limited_retries_and_recovers(self, monkeypatch):
        calls = []
        sleeps = []

        def fake_urlopen(req, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise _http_err(429, {"code": 4001, "message": "rate_limited", "request_id": "rl1", "data": None})
            return _FakeResp({"code": 0, "message": "success", "request_id": "rl2", "data": {"v": 42}})

        monkeypatch.setattr(ht, "urlopen", fake_urlopen)
        cli = ht.HithinkClient("k", retries=3, delay=0.5, sleep_fn=sleeps.append)
        assert cli.get("/api/test") == {"v": 42}
        assert len(calls) == 2 and sleeps == [0.5]

    def test_daily_limited_stops_immediately_and_trips_circuit_breaker(self, monkeypatch):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(1)
            raise _http_err(429, {"code": 4001, "message": "daily_limited", "request_id": "dl1", "data": None})

        monkeypatch.setattr(ht, "urlopen", fake_urlopen)
        cli = ht.HithinkClient("k", retries=3, delay=0.5, sleep_fn=lambda _: None)
        with pytest.raises(ht.HithinkDailyLimitError):
            cli.get("/api/test")
        assert len(calls) == 1 and cli.daily_limited is True

        # 熔断后第二次请求不触网
        with pytest.raises(ht.HithinkDailyLimitError):
            cli.get("/api/test2")
        assert len(calls) == 1

    def test_auth_and_client_errors_do_not_retry(self, monkeypatch):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(1)
            return _FakeResp({"code": 2003, "message": "invalid key", "request_id": "a1", "data": None})

        monkeypatch.setattr(ht, "urlopen", fake_urlopen)
        cli = ht.HithinkClient("bad", retries=3, delay=0.5, sleep_fn=lambda _: None)
        with pytest.raises(ht.HithinkAuthError):
            cli.get("/api/test")
        assert len(calls) == 1


@pytest.mark.unit
class TestWestockHithinkFallback:
    class _FakeClient:
        def fund_market_historical(self, thscode, s, e):
            return {
                "item": [
                    {"date_ms": _ts("2026-12-22"), "open_price": 0.44, "high_price": 0.45, "low_price": 0.44, "close_price": 0.445, "volume": 50000000, "turnover": 2200000000},
                    {"date_ms": _ts("2026-12-23"), "open_price": 0.448, "high_price": 0.458, "low_price": 0.447, "close_price": 0.449, "volume": 75000000, "turnover": 3400000000},
                    {"date_ms": _ts("2026-12-25"), "open_price": 0.46, "high_price": 0.47, "low_price": 0.46, "close_price": 0.465, "volume": 80000000, "turnover": 3600000000},
                ]
            }

        def fund_nav_history(self, thscode, **k):
            return {
                "item": [
                    {"nav_date": _ts("2026-12-22"), "unit_nav": 0.4452},
                    {"nav_date": _ts("2026-12-23"), "unit_nav": 0.4492},
                    {"nav_date": _ts("2026-12-25"), "unit_nav": 0.4655},
                ]
            }

        def a_share_historical(self, thscode, s, e, adjust="forward"):
            return {
                "item": [
                    {"date_ms": _ts("2026-12-22"), "open_price": 18.0, "high_price": 18.4, "low_price": 17.9, "close_price": 18.2, "volume": 10000000, "turnover": 182000000},
                    {"date_ms": _ts("2026-12-23"), "open_price": 18.2, "high_price": 18.8, "low_price": 18.1, "close_price": 18.6, "volume": 12000000, "turnover": 223200000},
                ]
            }

    def test_noop_when_westock_channels_are_ok_or_unconfigured(self):
        raw_ok = {
            "quote": "| price |\n| --- |\n| 0.449 |",
            "kline": "| date | last |\n| --- |\n| 2026-12-23 | 0.449 |",
            "etf_nav": "| date | nav |\n| --- |\n| 2026-12-23 | 0.4492 |",
        }
        assert ht.apply_hithink_fallback(raw_ok, "513180", "2026-12-23", kind="etf", client=self._FakeClient()) == []

        raw_bad = {"quote": "<westock 退出码 1>", "kline": ""}
        # conftest 默认隔离 Key，未配置时零调用直接返回空
        assert ht.apply_hithink_fallback(raw_bad, "513180", "2026-12-23", kind="etf") == []

    def test_recovers_missing_etf_and_stock_channels_with_asof_cutoff(self):
        raw_etf = {"quote": "<westock 退出码 1>", "kline": "", "etf_nav": "<westock 调用失败>"}
        rec = ht.apply_hithink_fallback(raw_etf, "513180", "2026-12-23", kind="etf", client=self._FakeClient())
        assert set(rec) == {"quote", "kline", "etf_nav"}
        assert "2026-12-23" in raw_etf["kline"] and "2026-12-25" not in raw_etf["kline"]
        assert "0.449" in raw_etf["quote"]
        assert "0.4492" in raw_etf["etf_nav"] and "2026-12-25" not in raw_etf["etf_nav"]

        raw_stk = {"quote": "", "kline": "<westock 退出码 1>"}
        rec2 = ht.apply_hithink_fallback(raw_stk, "601899.SS", "2026-12-23", kind="stock", client=self._FakeClient())
        assert set(rec2) == {"quote", "kline"}
        assert "18.6" in raw_stk["quote"] and "2026-12-23" in raw_stk["kline"]


class _FullFakeHithinkClient:
    """覆盖 ETF + 个股 + 宽基期权全部公开端点的离线假客户端。"""

    daily_limited = False

    def fund_market_historical(self, thscode, s, e):
        return {
            "item": [
                {"date_ms": _ts("2026-12-22"), "close_price": 0.445},
                {"date_ms": _ts("2026-12-23"), "close_price": 0.449},
                {"date_ms": _ts("2026-12-26"), "close_price": 0.500},
            ]
        }

    def fund_market_snapshot(self, thscode):
        return {"timestamp": _ts("2026-12-25"), "item": [{"last_price": 0.451, "prev_price": 0.449, "price_change_ratio_pct": 0.45, "volume": 60000000, "turnover": 2700000000, "turnover_ratio_pct": 7.1}]}

    def fund_nav_snapshot(self, thscode):
        return {"item": [{"thscode": thscode, "unit_nav": 0.4492, "adj_nav": 0.4492, "nav_date": _ts("2026-12-25"), "chg_pct": 0.90}]}

    def fund_nav_history(self, thscode, **k):
        return {
            "item": [
                {"nav_date": _ts("2026-12-22"), "unit_nav": 0.4450, "adj_nav": 0.4450},
                {"nav_date": _ts("2026-12-23"), "unit_nav": 0.4492, "adj_nav": 0.4492},
                {"nav_date": _ts("2026-12-26"), "unit_nav": 0.4999, "adj_nav": 0.4999},
            ]
        }

    def fund_quota_summary(self, tabs):
        return [{"name": "remen", "total": "30", "buy": "28", "unlimited": "2", "total_limit": "5000.00"}]

    def fund_quota_list(self, tabs):
        return [{"name": "remen", "sub_tab": [{"name": "all", "fund_list": [{"thscode": "513180.SH", "fund_name": "恒生科技ETF华夏", "quota": "10000.00", "year": "-38.66"}]}]}]

    def fund_holders_detail(self, thscode):
        return {"item": [{"merge_scope": "separate", "report_date_ms": _ts("2026-06-30"), "ins_position": 42.5, "psnl_rate": 57.5, "holder_amount": 350000, "avg_holder_share": 110000.0, "mgmt_staff_hold_rate": 0.01}]}

    def fund_returns(self, thscode):
        return {"item": [{"return_month": 5.9, "peer_average_month": 2.1, "rank_month": 12, "rank_total_month": 200}]}

    def fund_drawdowns(self, thscode):
        return {"item": [{"month": 5.9, "year": 45.71}]}

    def options_varieties(self):
        return {"item": [{"variety_code": "IO", "name": "沪深300股指期权"}]}

    def options_contracts(self, limit=1000, offset=0):
        return {
            "item": [
                {"thscode": "IO2701-C-4000.CFE", "variety_code": "IO", "last_trade_date": "2027-01-15"},
                {"thscode": "IO2701-P-4000.CFE", "variety_code": "IO", "last_trade_date": "2027-01-15"},
                {"thscode": "IO2611-C-3900.CFE", "variety_code": "IO", "last_trade_date": "2026-11-20"},  # 已到期应剔除
            ]
        }

    def options_daily(self, thscode, s=None, e=None):
        is_c = "-C-" in thscode
        return {"item": [{"timestamp": _ts("2026-12-23"), "close_price": 55.0 if is_c else 48.0, "volume": 2000 if is_c else 2500, "open_interest": 4000 if is_c else 5000}]}

    def a_share_snapshot(self, thscodes):
        return {"timestamp": _ts("2026-12-25"), "item": [{"thscode": "600519.SH", "last_price": 1520.0}]}

    def a_share_historical(self, thscode, s, e, adjust="forward"):
        return {"item": [{"date_ms": _ts("2026-12-23"), "open_price": 18.1, "high_price": 18.9, "low_price": 18.0, "close_price": 18.6, "turnover": 250000000}]}

    def a_share_valuation(self, thscodes):
        return {"timestamp": _ts("2026-12-25"), "item": [{"thscode": thscodes, "pe_ttm": 15.2, "pe_mrq": 14.8, "pb_mrq": 3.1, "ps_ttm": 2.4, "pcf_ttm": 11.0}]}

    def limit_up_statistics(self, date):
        return {"trade_date": date, "limit_up_stock_count": 58, "open_stock_count": 19, "seal_rate": 0.7532, "exact_boards": [{"board_num": 5, "stock_count": 1}, {"board_num": 2, "stock_count": 12}]}

    def dragon_tiger_list(self, date, board_type="all"):
        return {"trade_date": date, "stock_count": 42, "stock_items": [{"thscode": "601899.SH", "range_days": 1, "net_value": 150000000, "org_net_value": 120000000, "org_buy_num": 3, "org_sell_num": 1, "hot_money_net_value": 30000000, "limit_reason": "有色金属涨停"}]}

    def dragon_tiger_institution(self, thscode, date):
        return {"thscode": thscode, "trade_date": date, "item": [{"range_days": 1, "start_date": date, "end_date": date, "org_buy_value": 200000000, "org_sell_value": 80000000, "org_net_value": 120000000, "org_buy_num": 3, "org_sell_num": 1, "org_net_rate": 0.048}]}

    def hot_stock_rank_trend(self, thscode, s, e):
        return {"item": [{"date": "2026-12-16", "rank": 85}, {"date": "2026-12-23", "rank": 12}]}

    def auction_snapshot(self, thscodes, stage="final"):
        return {"auction_phase": "final", "item": [{"auction_price": 18.5, "auction_pct": 1.65, "auction_amount": 32000000, "auction_volume_ratio": 2.1, "auction_turnover_pct": 0.12}]}

    def anomaly_stock(self, thscodes):
        return {"item": [{"tag_name": "大涨", "analysis_content": "铜金价格走强带动放量上攻", "keyword_list": ["黄金", "铜"]}]}

    def notice_list(self, thscode, limit=20, classify="all"):
        return {"items": [{"date": "2026-12-22", "title": "紫金矿业：产量快报"}, {"date": "2026-12-26", "title": "未来公告应剔除"}]}


@pytest.mark.unit
class TestCollectAHithinkEndToEnd:
    def test_etf_supplement_live_and_historical_asof(self, tmp_path, monkeypatch):
        fake = _FullFakeHithinkClient()
        monkeypatch.setattr(_clock, "now", lambda tz=None: dt.datetime(2026, 12, 25, 16, 0, tzinfo=_clock.CN_TZ))

        # 1) 历史基准日 2026-12-23：应跳过实时快照/QDII 实时额度，严格剔除 12-26 未来数据，保留宽基期权代理
        p_hist = cah.collect_supplement("513180", "2026-12-23", client=fake, evid_dir=tmp_path)
        assert p_hist == tmp_path / "513180_2026-12-23.ths.md"
        txt_h = p_hist.read_text(encoding="utf-8")
        assert "0.4492" in txt_h and "0.4999" not in txt_h
        assert "历史基准日复盘" in txt_h
        assert "成交量 PCR = `1.250`" in txt_h and "持仓量 PCR = `1.250`" in txt_h
        assert "IO2611-C-3900.CFE" not in txt_h  # 已到期合约排除

        # 2) 当日 2026-12-25：完整包含 QDII 额度命中、持有人、同类排名与快照
        p_live = cah.collect_supplement("513180", "2026-12-25", client=fake, evid_dir=tmp_path)
        txt_l = p_live.read_text(encoding="utf-8")
        assert "QDII 额度命中" in txt_l and "10000.00 元" in txt_l
        assert "42.50%" in txt_l and "12/200" in txt_l

    def test_stock_supplement_live_and_historical_and_cli_check_auth(self, tmp_path, monkeypatch, capsys):
        fake = _FullFakeHithinkClient()
        monkeypatch.setattr(_clock, "now", lambda tz=None: dt.datetime(2026, 12, 25, 16, 0, tzinfo=_clock.CN_TZ))

        p_live = cah.collect_supplement("601899.SS", "2026-12-25", client=fake, evid_dir=tmp_path)
        txt = p_live.read_text(encoding="utf-8")
        assert "封板率 **75.32%**" in txt
        assert "有色金属涨停" in txt and "+1.20 亿元" in txt
        assert "由 **#85** 变动至 **#12**（上升 73 位" in txt
        assert "铜金价格走强" in txt and "集合竞价" in txt
        assert "紫金矿业：产量快报" in txt and "未来公告应剔除" not in txt

        # 历史日跳过当日集合竞价、异动与估值快照
        p_hist = cah.collect_supplement("601899.SS", "2026-12-23", client=fake, evid_dir=tmp_path)
        txt_h = p_hist.read_text(encoding="utf-8")
        assert "集合竞价快照与当日异动解读无历史参数" in txt_h

        # check_auth 与无 Key 守卫
        assert cah.check_auth(client=fake) == 0
        assert "1520.0" in capsys.readouterr().out
        assert cah.main(["513180", "2026-12-23"]) == 1  # 未配 Key
        assert cah.maybe_collect_supplement("513180", "2026-12-23", evid_dir=tmp_path) is None


@pytest.mark.unit
class TestThsSupplementGatePlumbing:
    def test_ths_md_is_expanded_for_lint_precheck_and_role_prompt_and_skipped_as_main(self, tmp_path, monkeypatch):
        ev_main = tmp_path / "513180_2026-12-23.md"
        ev_ths = tmp_path / "513180_2026-12-23.ths.md"
        ev_main.write_text("# 主包\n收盘 0.449\n", encoding="utf-8")
        ev_ths.write_text("# 同花顺补充\n成交量 PCR = 1.250\n", encoding="utf-8")

        # 1) _precheck: pick_main_evidence 不把 .ths.md 当主包；_expand_evidence_paths 自动纳入 .ths.md
        assert _precheck.pick_main_evidence([ev_ths.name, ev_main.name]) == [ev_main.name]
        expanded = _precheck._expand_evidence_paths([ev_main])
        assert ev_ths in expanded

        # 2) _lint_drafts: 自动将同目录 .ths.md 纳入数字溯源来源
        draft = tmp_path / "draft"
        draft.mkdir()
        (draft / "0_brief.md").write_text("# 简报\n", encoding="utf-8")
        sources = _lint_drafts._collect_sources(draft, [str(ev_main)])
        assert ev_ths in sources

        # 3) _role_prompt: 自动将 .ths.md 加入角色可读白名单
        monkeypatch.setattr(_role_prompt, "EVID", tmp_path)
        readable = _role_prompt._readable("513180", "2026-12-23", draft, "market")
        assert ev_ths in readable

    def test_sse_and_szse_etf_option_ticker_parsing_and_own_chain_preference(self):
        assert cah._parse_option_side_and_strike({"ticker": "510300C2703M04400", "name": "300ETF购3月4400"}) == ("call", 4.4, True)
        assert cah._parse_option_side_and_strike({"ticker": "159915P2703M003200", "name": "创业板ETF沽3月3200"}) == ("put", 3.2, True)
        assert cah._parse_option_side_and_strike({"ticker": "510050C2703A02850", "name": "50ETF购3月2800A"}) == ("call", 2.85, False)
        assert cah._parse_option_side_and_strike({"thscode": "IO2701-P-4000.CFE"}) == ("put", 4000.0, True)

        pool = [
            {"thscode": "1001.SH", "ticker": "510300C2701M04000", "variety_code": "510300O", "last_trade_date": "2027-01-27"},
            {"thscode": "1002.SH", "ticker": "510300P2701M04000", "variety_code": "510300O", "last_trade_date": "2027-01-27"},
            {"thscode": "2001.SH", "ticker": "510050C2701M02800", "variety_code": "510050O", "last_trade_date": "2027-01-27"},
            {"thscode": "2002.SH", "ticker": "510050P2701M02800", "variety_code": "510050O", "last_trade_date": "2027-01-27"},
        ]
        # 510050.SH 优先命中自带期权链 510050O；非期权标的 513180.SH 回落宽基首推 510300O
        assert cah._select_near_month_contracts(pool, "2026-12-25", preferred_ticker="510050.SH")[0] == "510050O"
        assert cah._select_near_month_contracts(pool, "2026-12-25", preferred_ticker="513180.SH")[0] == "510300O"
