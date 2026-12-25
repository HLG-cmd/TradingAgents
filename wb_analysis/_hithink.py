# lifecycle: reusable
# created: 2026-12-25
# usage: from wb_analysis._hithink import HithinkClient, to_thscode, is_configured   （库；不单独运行）
"""同花顺官方金融数据（Hithink Financial-API / Fuyao）轻量 REST 接入层与 A 股灾备工具。

## 定位与原则（严守本项目铁律）
- **零额外依赖**：仅用 Python 标准库 `urllib.request` + `wb_analysis._net.retry`，不引入外部 SDK 或 Node/MCP 强依赖；
- **只用于前置采集固化证据包**（产 `.ths.md` 补充包或作 `westock` 失败时的通道灾备），绝不给 12 角色在写作期自由联网调数；
- **严格区分公开接口与端内专用**：仅调用 `Hithink-Tech-Org/Financial-API` 文档中标记为「公开」的 GET 端点；
- **严格遵循限流契约**：`HTTP 429 / code=4001` 中 `rate_limited` 退避重试，`daily_limited` 立即置位并熔断后续请求；
  `1xxx/2xxx/3xxx` 业务错不重试，绝不补零或伪造数据。

## 鉴权配置
从环境变量 `HITHINK_FINANCE_API_KEY` 读取（未设置时自动回退读取项目根目录 `.env`）；
免费申请页：`https://fuyao.aicubes.cn/admin/`。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from wb_analysis import _clock
from wb_analysis._channel import ok_of
from wb_analysis._log import log_gap
from wb_analysis._net import retry

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOTENV_PATH = ROOT / ".env"

BASE_URL = "https://fuyao.aicubes.cn"
ENV_API_KEY = "HITHINK_FINANCE_API_KEY"
DEFAULT_TIMEOUT = 15.0
USER_AGENT = "TradingAgents-HithinkClient/1.0"

#: 不可重试的同花顺业务码（参数错 / 鉴权错 / 标的无数据 / 资产类型不支持）
_NON_RETRYABLE_BIZ_CODES = frozenset({
    1001, 1002, 1003, 1004,
    2001, 2003, 2004,
    3001, 3002, 3004,
})
_AUTH_BIZ_CODES = frozenset({2001, 2003, 2004})
_RETRYABLE_BIZ_CODES = frozenset({5001, 5002, 5003})

#: A 股场内 ETF / LOF 代码前缀
_SH_ETF_PREFIXES = ("50", "51", "52", "56", "58")
_SZ_ETF_PREFIXES = ("15", "16")


class HithinkError(RuntimeError):
    """同花顺 REST API 业务或协议错误。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.request_id = request_id


class HithinkAuthError(HithinkError):
    """鉴权失败或 Key 无权限（2001/2003/2004），不重试。"""


class HithinkRateLimitError(HithinkError):
    """触发秒级频控（rate_limited），允许有界退避重试。"""


class HithinkDailyLimitError(HithinkError):
    """触发当日额度上限（daily_limited），必须立刻停止重试。"""


def _read_dotenv_key(dotenv_path: pathlib.Path, key: str) -> str:
    """轻量解析 `.env` 单个键值（不修改 `os.environ`，不打印密钥原文）。"""
    if not dotenv_path.is_file():
        return ""
    try:
        for raw in dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() != key:
                continue
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val.strip()
    except OSError:
        return ""
    return ""


def get_api_key(dotenv_path: pathlib.Path | None = None) -> str:
    """获取同花顺 API Key：优先 `os.environ`，其次项目 `.env`。"""
    val = (os.environ.get(ENV_API_KEY) or "").strip()
    if val:
        return val
    return _read_dotenv_key(dotenv_path or DOTENV_PATH, ENV_API_KEY)


def is_configured(dotenv_path: pathlib.Path | None = None) -> bool:
    """是否已配置 `HITHINK_FINANCE_API_KEY`（绝不暴露密钥内容）。"""
    return bool(get_api_key(dotenv_path))


def to_thscode(ticker: str) -> str:
    """将本项目 A 股代码规范化为同花顺完整 `thscode`（`.SH` / `.SZ` / `.BJ`）。

    支持：`513180` / `512400.SS` / `sh513180` / `601899.SH` / `002242.SZ` / `sz159915` / `430001.BJ`。
    非 A 股代码（如美股 `QQQ`、港股 `0700.HK`）显式抛出 `ValueError`，绝不乱猜后缀。
    """
    raw = (ticker or "").strip()
    if not raw:
        raise ValueError("空标的代码")

    m_pref = re.fullmatch(r"(sh|sz|bj)(\d{6})", raw, re.IGNORECASE)
    if m_pref:
        return f"{m_pref.group(2)}.{m_pref.group(1).upper()}"

    m_suf = re.fullmatch(r"(\d{6})\.(ss|sh|sz|bj)", raw, re.IGNORECASE)
    if m_suf:
        ex = m_suf.group(2).upper()
        if ex == "SS":
            ex = "SH"
        return f"{m_suf.group(1)}.{ex}"

    if re.fullmatch(r"\d{6}", raw):
        if raw.startswith(("5", "6", "9")):
            return f"{raw}.SH"
        if raw.startswith(("0", "1", "2", "3")):
            return f"{raw}.SZ"
        if raw.startswith(("4", "8")):
            return f"{raw}.BJ"

    raise ValueError(f"非 A 股标准代码，无法映射为 thscode: {ticker!r}")


def is_a_etf_code(ticker_or_thscode: str) -> bool:
    """判断规范化 A 股代码是否为场内 ETF / LOF。"""
    code = to_thscode(ticker_or_thscode)
    num, ex = code.split(".", 1)
    if ex == "SH":
        return num.startswith(_SH_ETF_PREFIXES)
    if ex == "SZ":
        return num.startswith(_SZ_ETF_PREFIXES)
    return False


def infer_asset_kind(ticker_or_thscode: str) -> str:
    """推断 A 股标的资产类别：`'etf'` 或 `'stock'`。"""
    return "etf" if is_a_etf_code(ticker_or_thscode) else "stock"


def shanghai_date_from_ms(ms: int | float | None) -> str | None:
    """毫秒级 Unix 时间戳 → `Asia/Shanghai` 自然日 `YYYY-MM-DD`。"""
    if ms is None:
        return None
    try:
        ts = float(ms) / 1000.0
        return dt.datetime.fromtimestamp(ts, tz=_clock.CN_TZ).strftime("%Y-%m-%d")
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def date_to_ms_range(start_date: str, end_date: str) -> tuple[int, int]:
    """将 `[start_date, end_date]`（`Asia/Shanghai` 自然日）转为毫秒时间戳闭区间。"""
    d0 = dt.date.fromisoformat(start_date)
    d1 = dt.date.fromisoformat(end_date)
    if d0 > d1:
        raise ValueError(f"起始日 {start_date} 晚于结束日 {end_date}")
    t0 = dt.datetime(d0.year, d0.month, d0.day, 0, 0, 0, tzinfo=_clock.CN_TZ)
    t1 = dt.datetime(d1.year, d1.month, d1.day, 23, 59, 59, tzinfo=_clock.CN_TZ)
    return int(t0.timestamp() * 1000), int(t1.timestamp() * 1000)


def filter_items_asof(
    items: list[dict[str, Any]],
    as_of: str,
    *,
    ms_field: str | None = None,
    date_field: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """按 `as_of`（YYYY-MM-DD）严格剔除晚于基准日的记录，防前视偏差。"""
    kept: list[dict[str, Any]] = []
    dropped = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        item_day: str | None = None
        if date_field and it.get(date_field):
            m = re.search(r"(20\d\d-\d\d-\d\d)", str(it[date_field]))
            if m:
                item_day = m.group(1)
        elif ms_field and it.get(ms_field) is not None:
            item_day = shanghai_date_from_ms(it.get(ms_field))
        if item_day and item_day > as_of:
            dropped += 1
            continue
        kept.append(it)
    return kept, dropped


def _is_retryable_hithink(exc: BaseException) -> bool:
    """仅对秒级限流、5xxx 服务端异常及瞬时网络超时重试；日额/鉴权/参数错立刻止损。"""
    if isinstance(exc, (HithinkDailyLimitError, HithinkAuthError)):
        return False
    if isinstance(exc, HithinkRateLimitError):
        return True
    if isinstance(exc, HithinkError):
        return exc.code in _RETRYABLE_BIZ_CODES
    return isinstance(exc, (URLError, TimeoutError, OSError))


def _raise_for_envelope(payload: dict[str, Any], http_status: int) -> Any:
    """校验同花顺 `{code, message, request_id, data}` 信封并返回 `data`。"""
    code = payload.get("code")
    msg = str(payload.get("message") or "")
    req_id = payload.get("request_id")
    if http_status == 200 and code == 0:
        return payload.get("data")

    low = msg.lower()
    if http_status == 429 or code == 4001:
        if "daily_limited" in low or "daily" in low:
            raise HithinkDailyLimitError(
                f"同花顺当日额度已达上限 (code={code}, message={msg}, request_id={req_id})",
                code=code, http_status=http_status, request_id=req_id,
            )
        raise HithinkRateLimitError(
            f"同花顺触发秒级限流 (code={code}, message={msg}, request_id={req_id})",
            code=code, http_status=http_status, request_id=req_id,
        )
    if code in _AUTH_BIZ_CODES or http_status in (401, 403):
        raise HithinkAuthError(
            f"同花顺鉴权失败或无权限 (http={http_status}, code={code}, message={msg}, request_id={req_id})",
            code=code, http_status=http_status, request_id=req_id,
        )
    raise HithinkError(
        f"同花顺接口返回错误 (http={http_status}, code={code}, message={msg}, request_id={req_id})",
        code=code, http_status=http_status, request_id=req_id,
    )


class HithinkClient:
    """同花顺公开 REST API 轻量客户端（严格遵守限流/日额熔断契约）。"""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = 3,
        delay: float = 1.5,
        sleep_fn=None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else get_api_key()).strip()
        if not self.api_key:
            raise HithinkAuthError(
                f"未配置 {ENV_API_KEY}（请在 https://fuyao.aicubes.cn/admin/ 申请并写入 .env）",
                code=2001,
            )
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = delay
        self._sleep_fn = sleep_fn
        self.daily_limited = False

    def _raw_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        qs = urlencode(clean_params)
        url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
        req = Request(
            url,
            headers={
                "X-api-key": self.api_key,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 — 固定官方 https 域名
                status = getattr(resp, "status", 200)
                body = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
        except HTTPError as exc:
            status = exc.code
            try:
                body = exc.read(1024 * 1024).decode("utf-8", errors="replace")
            except OSError:
                body = ""
            try:
                payload = json.loads(body) if body else {}
            except json.JSONDecodeError:
                payload = {"code": None, "message": body[:200] or str(exc)}
            if isinstance(payload, dict):
                _raise_for_envelope(payload, status)
            raise HithinkError(f"HTTP {status}: {exc}", http_status=status) from exc

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise HithinkError(f"同花顺响应非合法 JSON: {body[:120]}", http_status=status) from exc
        if not isinstance(payload, dict):
            raise HithinkError(f"同花顺响应结构异常: {type(payload).__name__}", http_status=status)
        return _raise_for_envelope(payload, status)

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """执行带限流退避与日额熔断的 GET 请求。"""
        if self.daily_limited:
            raise HithinkDailyLimitError("本次运行已触发同花顺日额度熔断，跳过后续请求", code=4001)
        try:
            return retry(
                self._raw_get,
                path,
                params,
                retries=self.retries,
                delay=self.delay,
                what=f"hithink:{path}",
                retryable=_is_retryable_hithink,
                sleep_fn=self._sleep_fn,
            )
        except HithinkDailyLimitError:
            self.daily_limited = True
            raise

    # ── 公共 / 基金 / ETF 公开端点 ──────────────────────────────────────────
    def search_tickers(self, q: str, *, asset_type: str | None = None, limit: int = 10) -> Any:
        return self.get("/api/meta/tickers/search", {"q": q, "asset_type": asset_type, "limit": limit})

    def fund_nav_snapshot(self, thscode: str) -> Any:
        return self.get("/api/fund/performance/nav-snapshot", {"thscodes": thscode})

    def fund_nav_history(self, thscode: str, *, range_: str = "month", nav_type: str = "unit,adj") -> Any:
        return self.get("/api/fund/performance/nav", {"thscode": thscode, "range": range_, "nav_type": nav_type})

    def fund_market_snapshot(self, thscode: str) -> Any:
        return self.get("/api/fund/market/snapshot", {"thscode": thscode})

    def fund_market_historical(self, thscode: str, start_date: str, end_date: str) -> Any:
        s_ms, e_ms = date_to_ms_range(start_date, end_date)
        return self.get(
            "/api/fund/market/historical",
            {"thscode": thscode, "interval": "1d", "start": s_ms, "end": e_ms},
        )

    def fund_returns(self, thscode: str) -> Any:
        return self.get("/api/fund/performance/returns", {"thscode": thscode})

    def fund_drawdowns(self, thscode: str) -> Any:
        return self.get("/api/fund/performance/drawdowns", {"thscode": thscode})

    def fund_holders_detail(self, thscode: str, *, merge_scope: str = "all") -> Any:
        return self.get("/api/fund/holders/detail", {"thscode": thscode, "merge_scope": merge_scope})

    def fund_quota_summary(self, tabs: list[str]) -> Any:
        return self.get("/api/fund/quota/summary", {"tab": json.dumps(tabs, ensure_ascii=False)})

    def fund_quota_list(self, tabs: list[str], *, buy: bool | None = None) -> Any:
        params: dict[str, Any] = {"tab": json.dumps(tabs, ensure_ascii=False)}
        if buy is not None:
            params["buy"] = "true" if buy else "false"
        return self.get("/api/fund/quota/list", params)

    # ── 期权公开端点 ────────────────────────────────────────────────────────
    def options_varieties(self) -> Any:
        return self.get("/api/options/varieties/list")

    def options_contracts(self, *, limit: int = 1000, offset: int = 0) -> Any:
        return self.get("/api/options/contracts/list", {"limit": limit, "offset": offset})

    def options_contract_detail(self, thscode: str) -> Any:
        return self.get("/api/options/contracts/detail", {"thscode": thscode})

    def options_daily(self, thscode: str, start_date: str | None = None, end_date: str | None = None) -> Any:
        params: dict[str, Any] = {"thscode": thscode, "time_period": "day_1"}
        if start_date and end_date:
            s_ms, e_ms = date_to_ms_range(start_date, end_date)
            params["start"] = s_ms
            params["end"] = e_ms
        return self.get("/api/options/prices/daily", params)

    # ── A 股个股公开端点 ────────────────────────────────────────────────────
    def a_share_snapshot(self, thscodes: str) -> Any:
        return self.get("/api/a-share/prices/snapshot", {"thscodes": thscodes})

    def a_share_historical(
        self, thscode: str, start_date: str, end_date: str, *, adjust: str = "forward"
    ) -> Any:
        s_ms, e_ms = date_to_ms_range(start_date, end_date)
        return self.get(
            "/api/a-share/prices/historical",
            {"thscode": thscode, "interval": "1d", "start": s_ms, "end": e_ms, "adjust": adjust},
        )

    def a_share_valuation(self, thscodes: str) -> Any:
        return self.get("/api/a-share/valuations/snapshot", {"thscodes": thscodes})

    def dragon_tiger_list(self, date: str, *, board_type: str = "all") -> Any:
        return self.get(
            "/api/a-share/special-data/dragon-tiger-list",
            {"board_type": board_type, "date": date},
        )

    def dragon_tiger_institution(self, thscode: str, date: str) -> Any:
        return self.get(
            "/api/a-share/special-data/dragon-tiger-stock-institution",
            {"thscode": thscode, "date": date},
        )

    def limit_up_statistics(self, date: str) -> Any:
        return self.get("/api/a-share/special-data/limit-up-statistics", {"date": date})

    def hot_stock_rank_trend(self, thscode: str, start_date: str, end_date: str) -> Any:
        return self.get(
            "/api/a-share/special-data/hot-stock-rank-trend",
            {"thscode": thscode, "start_date": start_date, "end_date": end_date},
        )

    def anomaly_stock(self, thscodes: str) -> Any:
        return self.get("/api/a-share/special-data/anomaly-analysis-stock", {"thscodes": thscodes})

    def auction_snapshot(self, thscodes: str, *, stage: str = "final") -> Any:
        return self.get("/api/a-share/auction/snapshot", {"thscodes": thscodes, "stage": stage})

    def notice_list(self, thscode: str, *, limit: int = 20, classify: str = "all") -> Any:
        return self.get(
            "/api/news/notice/list",
            {"thscode": thscode, "ctime": "0", "limit": limit, "classify": classify},
        )


# ─────────────────────────────────────────────────────────────────────────────
# westock A 股灾备第二源：仅在 westock 核心通道失败且已配 Key 时启用
# ─────────────────────────────────────────────────────────────────────────────

def _md_table(headers: list[str], rows: list[list[Any]]) -> str:
    """渲染标准 westock 兼容 Markdown 表格。"""
    def _cell(v: Any) -> str:
        return "-" if v is None else str(v)

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(_cell(x) for x in r) + " |")
    return "\n".join(lines)


def _bars_to_westock_kline(items: list[dict[str, Any]], as_of: str) -> tuple[str, list[dict[str, Any]]]:
    """将同花顺日线列表（升序）转为 westock 兼容倒序 Markdown 表格（严格 as-of 截断）。"""
    kept, _ = filter_items_asof(items, as_of, ms_field="date_ms")
    if not kept:
        return "", []
    ordered = sorted(kept, key=lambda x: x.get("date_ms") or 0, reverse=True)
    rows: list[list[Any]] = []
    for idx, bar in enumerate(ordered):
        day = shanghai_date_from_ms(bar.get("date_ms")) or ""
        close = bar.get("close_price")
        prev_close = ordered[idx + 1].get("close_price") if idx + 1 < len(ordered) else None
        chg_pct = (
            round((float(close) - float(prev_close)) / float(prev_close) * 100.0, 4)
            if (close is not None and prev_close not in (None, 0))
            else "-"
        )
        rows.append([
            day, bar.get("open_price"), close, bar.get("high_price"),
            bar.get("low_price"), bar.get("volume"), bar.get("turnover"), "-", chg_pct,
        ])
    headers = ["date", "open", "last", "high", "low", "volume", "amount", "exchange", "change_pct"]
    return _md_table(headers, rows), ordered


def _quote_from_bars_and_snap(
    name: str,
    snap: dict[str, Any] | None,
    ordered_bars: list[dict[str, Any]],
    val: dict[str, Any] | None = None,
) -> str:
    """用同花顺快照/日线组装 westock 兼容 `quote` 表格（按最后已收盘 bar 计算多周期涨跌幅）。"""
    latest = ordered_bars[0] if ordered_bars else {}
    prev = ordered_bars[1] if len(ordered_bars) > 1 else {}
    price = latest.get("close_price") if latest else (snap or {}).get("last_price")
    if price is None:
        return ""
    prev_c = prev.get("close_price") if prev else (snap or {}).get("prev_price")

    def _ret(n: int) -> Any:
        if len(ordered_bars) > n and ordered_bars[n].get("close_price"):
            base = float(ordered_bars[n]["close_price"])
            return round((float(price) - base) / base * 100.0, 2) if base else None
        return None

    chg_pct = (
        round((float(price) - float(prev_c)) / float(prev_c) * 100.0, 2)
        if prev_c not in (None, 0) else (snap or {}).get("price_change_ratio_pct")
    )
    row = [
        name or (val or {}).get("name") or "",
        price, prev_c,
        latest.get("open_price") or (snap or {}).get("open_price"),
        latest.get("high_price") or (snap or {}).get("high_price"),
        latest.get("low_price") or (snap or {}).get("low_price"),
        chg_pct,
        latest.get("volume") or (snap or {}).get("volume"),
        latest.get("turnover") or (snap or {}).get("turnover"),
        (snap or {}).get("turnover_ratio_pct"),
        _ret(5), _ret(10), _ret(20), _ret(60),
        (val or {}).get("pe_ttm"), (val or {}).get("pb_mrq"),
    ]
    headers = [
        "name", "price", "prev_close", "open", "high", "low", "change_percent",
        "volume", "amount", "turnover_rate", "chg_5d", "chg_10d", "chg_20d", "chg_60d",
        "pe_ratio", "pb_ratio",
    ]
    return _md_table(headers, [row])


def _nav_to_westock_table(
    nav_items: list[dict[str, Any]],
    ordered_bars: list[dict[str, Any]],
    as_of: str,
) -> str:
    """将同花顺基金净值序列转为 westock 兼容 `etf_nav` 表格（升序，严格 as-of 截断）。"""
    kept, _ = filter_items_asof(nav_items, as_of, ms_field="nav_date")
    if not kept:
        return ""
    close_by_day = {
        shanghai_date_from_ms(b.get("date_ms")): b.get("close_price")
        for b in ordered_bars
        if b.get("date_ms") is not None
    }
    ordered = sorted(kept, key=lambda x: x.get("nav_date") or 0)
    rows: list[list[Any]] = []
    prev_nav: float | None = None
    for item in ordered:
        day = shanghai_date_from_ms(item.get("nav_date")) or ""
        nav = item.get("unit_nav")
        if nav is None:
            continue
        nav_f = float(nav)
        chg = round(nav_f - prev_nav, 4) if prev_nav is not None else "-"
        chg_pct = round((nav_f - prev_nav) / prev_nav * 100.0, 2) if prev_nav else "-"
        rows.append([day, nav, close_by_day.get(day, "-"), chg, chg_pct])
        prev_nav = nav_f
    if not rows:
        return ""
    return _md_table(["date", "nav", "closePrice", "navChange", "navChangePct"], rows)


def apply_hithink_fallback(
    raw: dict[str, str],
    ticker: str,
    date: str,
    *,
    kind: str,
    client: HithinkClient | None = None,
) -> list[str]:
    """当 `westock` 的核心通道（`quote` / `kline` / `etf_nav`）失败时，用同花顺 REST API 灾备补齐。

    返回本次成功灾备补齐的通道名列表；未配置 Key 或 `westock` 均正常时零网络调用并返回空列表。
    """
    watch = ("quote", "kline", "etf_nav") if kind == "etf" else ("quote", "kline")
    missing = [k for k in watch if not ok_of(raw.get(k, ""))]
    if not missing:
        return []
    if client is None:
        if not is_configured():
            return []
        try:
            client = HithinkClient()
        except HithinkError as exc:
            log_gap("hithink_fallback", exc)
            return []

    try:
        thscode = to_thscode(ticker)
        start_dt = (dt.date.fromisoformat(date) - dt.timedelta(days=400)).isoformat()
    except ValueError as exc:
        log_gap("hithink_fallback", exc)
        return []

    recovered: list[str] = []
    ordered_bars: list[dict[str, Any]] = []
    try:
        hist = (
            client.fund_market_historical(thscode, start_dt, date)
            if kind == "etf"
            else client.a_share_historical(thscode, start_dt, date)
        )
        bar_items = (hist or {}).get("item") if isinstance(hist, dict) else []
        kline_md, ordered_bars = _bars_to_westock_kline(bar_items or [], date)
        if "kline" in missing and kline_md:
            raw["kline"] = kline_md
            recovered.append("kline")
    except HithinkError as exc:
        log_gap("hithink_fallback.kline", exc)

    if "quote" in missing:
        try:
            today_cn = _clock.now(_clock.CN_TZ).strftime("%Y-%m-%d")
            snap_item = None
            if date == today_cn:
                snap = client.fund_market_snapshot(thscode) if kind == "etf" else client.a_share_snapshot(thscode)
                s_items = (snap or {}).get("item") if isinstance(snap, dict) else []
                snap_item = s_items[0] if s_items else None
            val_item = None
            if kind == "stock" and date == today_cn:
                try:
                    val = client.a_share_valuation(thscode)
                    v_items = (val or {}).get("item") if isinstance(val, dict) else []
                    val_item = v_items[0] if v_items else None
                except HithinkError:
                    val_item = None
            quote_md = _quote_from_bars_and_snap("", snap_item, ordered_bars, val_item)
            if quote_md:
                raw["quote"] = quote_md
                recovered.append("quote")
        except HithinkError as exc:
            log_gap("hithink_fallback.quote", exc)

    if kind == "etf" and "etf_nav" in missing:
        try:
            nav_data = client.fund_nav_history(thscode, range_="hyear", nav_type="unit")
            nav_items = (nav_data or {}).get("item") if isinstance(nav_data, dict) else []
            nav_md = _nav_to_westock_table(nav_items or [], ordered_bars, date)
            if nav_md:
                raw["etf_nav"] = nav_md
                recovered.append("etf_nav")
        except HithinkError as exc:
            log_gap("hithink_fallback.etf_nav", exc)

    if recovered:
        log_gap(
            "westock_hithink_fallback",
            f"westock 缺失通道 {missing} 已由同花顺公开 REST API 灾备补齐: {recovered}（异源口径）",
        )
    return recovered
