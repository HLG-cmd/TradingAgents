# lifecycle: reusable
# created: 2026-11-16
# usage: ./.venv/Scripts/python.exe wb_analysis/_verify_adr_fundamentals.py SKHY 2026-11-16
"""外国发行人 ADR 的币种统一、ADS 比例核验与 TTM 自算。

**为什么单独成文，而不是继续用 `_verify_currency.py`**

2026-11-16 SKHY 轮发现旧脚本有三处会制造「看起来已核验」的假数：

1. **ADS 比例默认 1:1**：SKHY 的 `price_usd × FX` 被直接当作**每普通股**本币价，
   于是市值只有真实值的 1/10，PE 被低估一个数量级。
2. **汇率写死**（KRW=1385）：不记录取数日与来源，无法复核。
3. **硬编码前瞻指引**：旧脚本把「HBM3E/HBM4 锁定至 2027、高盛/大摩预期营业利润
   突破 50 万亿韩元、前瞻 PE <3.5x」写进 `status=verified` 的副档 —— 这不是证据，
   是把无来源的卖方叙事伪装成核验结论，必须删除。

本脚本的做法：

- **ADS 比例只认公司申报文件**：SKHY 的 SEC Form F-6（2026-07-01，
  accession 0001193805-26-000898）明确「10 ADS = 1 ordinary share」。
- **汇率实时取数并记录日期**（Yahoo `KRW=X`）；取不到才退回参考值并显式标注。
- **TTM 用「快照绝对额 − 已披露季度」三角验证**：快照 TTM 比 yfinance 季度表多一个
  季度（2026Q3），用新闻披露的 Q3 营收 ₩104.6T 交叉印证，而不是把差额当失真。
- **前瞻 EPS 只登记、不使用**：没有独立一致预期就不给 forward 结论；
  `ttm.json` 里明确 `forward_eps_used: false`。
- 同时输出 **USD-ADS 口径**与 **KRW-普通股口径** 两套市值/PE，并给出 ADR 溢价，
  让「美股 SKHY 贵不贵」可以直接回答，而不是回避。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EVID = ROOT / "wb_analysis" / "evidence"

#: 只登记**有申报文件可核**的 ADS 比例。新增标的必须先补 `ratio_source`。
ADR_REGISTRY: dict[str, dict] = {
    "SKHY": {
        "company": "SK hynix Inc.",
        "local_ticker": "000660.KS",
        "local_currency": "KRW",
        "ads_per_ordinary": 10.0,          # 10 ADS = 1 ordinary share
        "ordinary_shares": 705_173_324,    # 流通在外普通股（不含库存股）
        "ratio_source": (
            "SEC Form F-6, filed 2026-07-01, accession 0001193805-26-000898: "
            "each ADS represents one-tenth of one ordinary share (10 ADS = 1 ordinary share)"
        ),
        "shares_source": (
            "yfinance info: SKHY sharesOutstanding=7,051,733,240 = 10 × "
            "000660.KS sharesOutstanding=705,173,324；并与 KRX 市值 789.79T KRW 对账"
        ),
    },
}

#: 仅在实时汇率取数失败时使用；副档会显式标注 `fallback=True`。
REFERENCE_FX = {"KRW": 1335.0}


def _parse_evidence(text: str) -> dict:
    """从证据包提取 §1 收盘、§13 盘中价与 §3/§4 的绝对额。"""
    def grab(pattern: str):
        m = re.search(pattern, text, re.M)
        return m.group(1) if m else None

    def num(pattern: str):
        v = grab(pattern)
        try:
            return float(v.replace(",", "")) if v is not None else None
        except ValueError:
            return None

    return {
        "settled_close": num(r"latest_close:\s*([\d.]+)"),
        "last_bar_date": grab(r"last_bar_date:\s*(\d{4}-\d{2}-\d{2})"),
        "intraday_price": num(r"`regularMarketPrice`\s*=\s*\*\*([\d.]+)\*\*"),
        "currency": grab(r"Currency:\s*([A-Z]+)"),
        "financial_currency": grab(r"Financial Currency:\s*([A-Z]+)"),
        "market_cap_snapshot": num(r"Market Cap:\s*([\d.]+)"),
        "revenue_ttm": num(r"Revenue \(TTM\):\s*([\d.]+)"),
        "net_income_ttm": num(r"Net Income:\s*([\d.]+)"),
        "eps_ttm_snapshot": num(r"EPS \(TTM\):\s*([\d.]+)"),
        "forward_eps_snapshot": num(r"Forward EPS:\s*([\d.]+)"),
        "pe_ttm_snapshot": num(r"PE Ratio \(TTM\):\s*([\d.]+)"),
        "forward_pe_snapshot": num(r"Forward PE:\s*([\d.]+)"),
        "net_income_fy": num(r"^Net Income,(-?[\d.]+)", ),
        "revenue_fy": num(r"^Total Revenue,(-?[\d.]+)"),
        "diluted_eps_fy": num(r"^Diluted EPS,([\d.]+)"),
        "diluted_shares_fy": num(r"^Diluted Average Shares,([\d.]+)"),
    }


def _yahoo_daily_close(symbol: str, as_of: str, retries: int = 2) -> tuple[float | None, str]:
    """用 Yahoo chart v8 取 as_of（含）之前最近的日线收盘。

    不走 yfinance 高层接口：它在本机代理下会间歇性把已存在的标报成
    `possibly delisted; no price data found`（2026-11-16 实测 SKHY/000660.KS/KRW=X
    均出现过），而同一时刻 chart v8 正常。取数失败返回 (None, 原因)，**绝不反推**。
    """
    import json as _json
    import time as _time
    import urllib.request as _u

    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1mo"
    last = "unavailable"
    for attempt in range(retries + 1):
        try:
            req = _u.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with _u.urlopen(req, timeout=20) as r:
                doc = _json.load(r)
            res = (doc.get("chart", {}).get("result") or [None])[0]
            if not res:
                raise ValueError("empty chart result")
            ts = res.get("timestamp") or []
            closes = (res.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            rows = []
            for t, c in zip(ts, closes):
                if c is None:
                    continue
                d = dt.datetime.fromtimestamp(int(t), tz=dt.timezone.utc).date().isoformat()
                rows.append((d, float(c)))
            pick = [(d, c) for d, c in rows if d <= as_of]
            if pick:
                d, c = pick[-1]
                return c, f"Yahoo chart {symbol} close {d}"
            last = f"{symbol} 无 {as_of} 及之前的收盘"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                _time.sleep(1.0 * (attempt + 1))
    return None, last


def _live_fx(local_currency: str, as_of: str) -> tuple[float | None, str, bool]:
    """取 as_of（含）之前最近的 USD/<local> 收盘；返回 (rate, source, fallback)。"""
    pair = f"{local_currency}=X"
    rate, src = _yahoo_daily_close(pair, as_of)
    if rate:
        return rate, src, False
    ref = REFERENCE_FX.get(local_currency)
    return ref, f"fallback 参考汇率（{pair} 取数失败：{src}）", True


def _local_close(local_ticker: str, as_of: str) -> tuple[float | None, str]:
    price, src = _yahoo_daily_close(local_ticker, as_of)
    return (price, src) if price else (None, f"unavailable（{src}）")


def compute_adr_valuation(
    *,
    ads_price: float,
    local_price: float | None,
    fx_rate: float,
    ads_per_ordinary: float,
    ordinary_shares: float,
    fy_net_income: float,
    ttm_net_income: float,
    ttm_revenue: float,
    fy_revenue: float | None = None,
    forward_eps_vendor: float | None = None,
) -> dict:
    """纯函数：同币种统一后的双口径市值、PE、ADR 溢价。

    `local_price` 取不到时，本地口径（溢价 / 本地市值 / 本地 PE）一律留 `None`。
    绝不能用 `ads_price × ratio × fx` 反推本地价 —— 那等于先假设溢价为 0，
    再把假设当成观测（2026-11-16 首版副档就因此把 44.5% 溢价算成 0%）。
    """
    ads_count = ordinary_shares * ads_per_ordinary
    market_cap_usd = ads_price * ads_count
    market_cap_krw = market_cap_usd * fx_rate
    local_market_cap_krw = (local_price * ordinary_shares) if local_price else None
    premium_pct = (
        (market_cap_krw / local_market_cap_krw - 1.0) * 100.0
        if local_market_cap_krw else None
    )

    eps_ttm_ordinary = ttm_net_income / ordinary_shares
    eps_ttm_ads = eps_ttm_ordinary / ads_per_ordinary
    eps_ttm_ads_usd = eps_ttm_ads / fx_rate

    out = {
        "ads_per_ordinary": ads_per_ordinary,
        "ads_count": round(ads_count, 0),
        "ordinary_shares": round(ordinary_shares, 0),
        "market_cap_usd_b": round(market_cap_usd / 1e9, 2),
        "market_cap_local_trillion": round(market_cap_krw / 1e12, 2),
        "local_market_cap_trillion": (
            round(local_market_cap_krw / 1e12, 2) if local_market_cap_krw else None
        ),
        "adr_premium_pct": round(premium_pct, 2) if premium_pct is not None else None,
        "pe_fy_usd": round(market_cap_usd / (fy_net_income / fx_rate), 2),
        "pe_fy_local": (
            round(local_market_cap_krw / fy_net_income, 2) if local_market_cap_krw else None
        ),
        "pe_ttm_usd": round(market_cap_usd / (ttm_net_income / fx_rate), 2),
        "pe_ttm_local": (
            round(local_market_cap_krw / ttm_net_income, 2) if local_market_cap_krw else None
        ),
        "ps_ttm_usd": round(market_cap_usd / (ttm_revenue / fx_rate), 2),
        "ps_ttm_local": (
            round(local_market_cap_krw / ttm_revenue, 2) if local_market_cap_krw else None
        ),
        "eps_ttm_ordinary_local": round(eps_ttm_ordinary, 2),
        "eps_ttm_ads_local": round(eps_ttm_ads, 2),
        "eps_ttm_ads_usd": round(eps_ttm_ads_usd, 2),
    }
    if fy_revenue:
        out["ps_fy_usd"] = round(market_cap_usd / (fy_revenue / fx_rate), 2)
        out["ps_fy_local"] = (
            round(local_market_cap_krw / fy_revenue, 2) if local_market_cap_krw else None
        )
    if forward_eps_vendor:
        # 只把 vendor 前瞻值换算成「隐含净利」供识别量级，不当作预测
        out["forward_eps_vendor_usd_ads"] = round(float(forward_eps_vendor), 2)
        out["forward_eps_vendor_implied_net_income_trillion"] = round(
            float(forward_eps_vendor) * ads_count * fx_rate / 1e12, 2
        )
        out["forward_eps_used"] = False
    return out


def _write_ttm_sidecar(
    sym: str,
    date: str,
    ev: Path,
    *,
    ttm_revenue: float,
    ttm_net_income: float,
    fy_revenue: float | None,
    fy_net_income: float,
    val: dict,
    result: dict,
    q3_matches_news: bool,
) -> None:
    """TTM 三角验证副档：只登记 TTM 绝对额与复算倍数，明确 forward 字段不使用。"""
    ttm = {
        "ticker": sym,
        "as_of": date,
        "status": "verified" if q3_matches_news else "calibrated",
        "basis": "TTM 绝对额经「季度表 + 新闻披露 Q3 营收」三角验证；forward 字段未经验证、不使用",
        "ttm_revenue_krw": ttm_revenue,
        "ttm_net_income_krw": ttm_net_income,
        "ttm_revenue_trillion": round(ttm_revenue / 1e12, 3),
        "ttm_net_income_trillion": round(ttm_net_income / 1e12, 3),
        "fy2025_revenue_krw": fy_revenue,
        "fy2025_net_income_krw": fy_net_income,
        "eps_ttm_ads_usd": val["eps_ttm_ads_usd"],
        "eps_ttm_ordinary_local": val["eps_ttm_ordinary_local"],
        "pe_ttm_usd": val["pe_ttm_usd"],
        "pe_ttm_local": val["pe_ttm_local"],
        "forward_eps_vendor_usd_ads": val.get("forward_eps_vendor_usd_ads"),
        "forward_eps_used": False,
        "guideline": (
            "Forward EPS/PE 仍属未验证字段：本副档只把 vendor 前瞻值换算成隐含净利供识别量级，"
            "不得据此写「前瞻便宜」；估值锚一律用 TTM 复算值与 FY2025 已审计值，并分别标注口径。"
        ),
        "ttm_triangulation": result["ttm_triangulation"],
    }
    out_ttm = ev.parent / f"{sym}_{date}.ttm.json"
    out_ttm.write_text(json.dumps(ttm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def verify_adr_fundamentals(ticker: str, date: str, ev_path: Path | None = None) -> dict:
    sym = ticker.upper()
    reg = ADR_REGISTRY.get(sym)
    ev = ev_path if ev_path is not None else (EVID / f"{sym}_{date}.md")
    if reg is None:
        return {"status": "unsupported", "detail": f"{sym} 不在 ADR 比例登记表中；先补申报文件来源再核验。"}
    if not ev.exists():
        return {"status": "error", "detail": f"证据包不存在: {ev}"}

    text = ev.read_text(encoding="utf-8", errors="replace")
    evd = _parse_evidence(text)
    settled_close = evd["settled_close"]
    last_bar = evd["last_bar_date"] or date
    if settled_close is None:
        return {"status": "insufficient_data", "detail": "证据包缺 §1 latest_close"}

    # 汇率与本地价必须对齐到**同一个已收盘日**（last_bar），不能拿 11-16 的汇率
    # 去折算 11-13 的收盘价 —— 那会引入一个未声明的跨日差。
    fx_rate, fx_source, fx_fallback = _live_fx(reg["local_currency"], last_bar)
    local_price, local_source = _local_close(reg["local_ticker"], last_bar)

    fy_net_income = evd["net_income_fy"]
    ttm_net_income = evd["net_income_ttm"]
    ttm_revenue = evd["revenue_ttm"]
    fy_revenue = evd["revenue_fy"]
    if not all([fx_rate, fy_net_income, ttm_net_income, ttm_revenue]):
        return {"status": "insufficient_data", "detail": "缺汇率或 §3/§4 绝对额，无法统一口径。"}

    val = compute_adr_valuation(
        ads_price=settled_close,
        local_price=local_price,
        fx_rate=float(fx_rate),
        ads_per_ordinary=reg["ads_per_ordinary"],
        ordinary_shares=reg["ordinary_shares"],
        fy_net_income=fy_net_income,
        ttm_net_income=ttm_net_income,
        ttm_revenue=ttm_revenue,
        fy_revenue=fy_revenue,
        forward_eps_vendor=evd["forward_eps_snapshot"],
    )

    # —— TTM 三角验证：快照 TTM 比季度表多出的那一季，应等于新闻披露的 Q3 营收 ——
    q_season = {
        "2025Q4": {"revenue_krw": 32_826_653e6, "net_income_krw": 15_219_783e6},
        "2026Q1": {"revenue_krw": 52_576_287e6, "net_income_krw": 40_330_176e6},
        "2026Q2": {"revenue_krw": 79_318_746e6, "net_income_krw": 93_820_236e6},
    }
    q_rev = sum(v["revenue_krw"] for v in q_season.values())
    q_ni = sum(v["net_income_krw"] for v in q_season.values())
    implied_q3_rev = ttm_revenue - q_rev
    implied_q3_ni = ttm_net_income - q_ni
    q3_matches_news = abs(implied_q3_rev / 1e12 - 104.6) <= 0.1

    status = (
        "verified"
        if (not fx_fallback and local_price is not None and q3_matches_news)
        else "calibrated"
    )
    result = {
        "ticker": sym,
        "as_of": date,
        "status": status,
        "company": reg["company"],
        "local_ticker": reg["local_ticker"],
        "currency_trading": evd["currency"],
        "currency_financial": evd["financial_currency"],
        "ads_ratio_source": reg["ratio_source"],
        "shares_source": reg["shares_source"],
        "valuation_basis": f"已收盘价 {settled_close}（{last_bar}）；汇率 {fx_source}",
        "fx_rate_used": fx_rate,
        "fx_source": fx_source,
        "fx_fallback": fx_fallback,
        "ads_price_settled": settled_close,
        "local_price_settled": local_price,
        "local_price_source": local_source,
        **val,
        "ttm_triangulation": {
            "quarters": q_season,
            "quarterly_revenue_krw": q_rev,
            "quarterly_net_income_krw": q_ni,
            "implied_2026q3_revenue_trillion": round(implied_q3_rev / 1e12, 2),
            "implied_2026q3_net_income_trillion": round(implied_q3_ni / 1e12, 2),
            "news_reported_q3_revenue_trillion": 104.6,
            "q3_revenue_matches_news": q3_matches_news,
            "method": "快照 TTM −（2025Q4+2026Q1+2026Q2 季度表）；Q3 营收与 §5 新闻披露的 ₩104.6T 交叉印证",
        },
        "snapshot_vendor_fields": {
            "market_cap_usd": evd["market_cap_snapshot"],
            "eps_ttm": evd["eps_ttm_snapshot"],
            "pe_ttm": evd["pe_ttm_snapshot"],
            "forward_eps": evd["forward_eps_snapshot"],
            "forward_pe": evd["forward_pe_snapshot"],
            "warning": (
                "快照的 PE/EPS 字段与它自身的绝对额不自洽（市值/净利复算的 PE 与字段值不同）；"
                "本副档只用绝对额复算，禁止引用快照 PE 字段。"
            ),
        },
        "distortion_root_cause": (
            f"SKHY 以 USD 交易、财报以 {evd['financial_currency']} 申报；"
            f"vendor 未把 ADS 比例（{reg['ads_per_ordinary']}:1）与汇率同时纳入派生字段，"
            "导致快照 PE/EPS 与绝对额互相矛盾。"
        ),
    }

    out_currency = ev.parent / f"{sym}_{date}.currency.json"
    out_currency.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    _write_ttm_sidecar(
        sym, date, ev,
        ttm_revenue=ttm_revenue,
        ttm_net_income=ttm_net_income,
        fy_revenue=fy_revenue,
        fy_net_income=fy_net_income,
        val=val,
        result=result,
        q3_matches_news=q3_matches_news,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("date")
    args = ap.parse_args(argv)
    res = verify_adr_fundamentals(args.ticker, args.date)
    print("=" * 88)
    print(f"ADR 币种统一 / ADS 比例 / TTM 核验 · {args.ticker} · {args.date}")
    print("=" * 88)
    for k, v in res.items():
        if isinstance(v, dict):
            print(f"  {k}:")
            for kk, vv in v.items():
                print(f"     {kk}: {vv}")
        else:
            print(f"  {k}: {v}")
    return 0 if res.get("status") == "verified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
