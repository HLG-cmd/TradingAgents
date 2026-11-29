# lifecycle: reusable
# created: 2026-10-28
# usage: python wb_analysis/_verify_currency.py SKHY 2026-10-28
"""外国发行人（ADR / FPI）币种不一致与估值自算交叉核验。

解决痛点：
当标的以美元（USD）上市交易，而基础财报以本币（如 KRW、TWD、JPY、EUR）申报时，
yfinance 快照会发生严重的跨币种混算（如将美元股价直接乘以韩元股数，或将美元市值除以韩元净利），
产出假象倍数（如 SKHY 快照产生万亿美元市值、扭曲的 PE/Forward PE）。

本脚本独立从证据包 §4 财务报表（同币种内嵌自洽数据）与基准汇率实施双币种统一自算，
输出 `{ticker}_{date}.currency.json`，将 `snapshot:currency_mismatch`、
`snapshot:forward_eps` 与 `snapshot:forward_pe` 降级为口径说明。
"""

from __future__ import annotations

import argparse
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

# 常见币种对美元参考汇率基准（2026-10 环境基准）
DEFAULT_FX = {
    "KRW": 1385.0,  # 1 USD = 1385 KRW
    "TWD": 32.2,    # 1 USD = 32.2 TWD
    "JPY": 152.5,   # 1 USD = 152.5 JPY
    "EUR": 0.92,    # 1 USD = 0.92 EUR
    "HKD": 7.78,    # 1 USD = 7.78 HKD
}

#: ★ 2026-11-29 新增：交易币种按**交易所后缀**推断。
#: 血泪（9988.HK 轮实测）：`§3` 快照被上游按历史日扣留时，包里**没有** `Currency:` /
#: `Financial Currency:` 两个字段 ⇒ 原实现两者都默认 `"USD"`，于是走到 `currency ==
#: fin_currency` 分支，写出 `status=not_applicable`「不存在跨币种混算」。
#: 而事实是 9988.HK **交易 HKD / 报表 CNY** ⇒ 这是一条**假绿**：门禁不报、台账不登记，
#: 分析师若照抄快照 PE / 市值，就会拿港元市值去除人民币净利。
#: 修法：① 交易币种先按后缀推断（不再默认 USD）；② 财报币种**不再猜测**，
#: 缺失时返回 `insufficient_data` 并提示显式传 `--fin-currency` 与 `--fx`。
TRADING_CURRENCY_BY_SUFFIX = {
    "HK": "HKD",
    "SS": "CNY",
    "SZ": "CNY",
    "KS": "KRW",
    "KQ": "KRW",
    "T": "JPY",
    "TW": "TWD",
    "L": "GBP",
    "DE": "EUR",
    "PA": "EUR",
    "AS": "EUR",
}


def _suffix_currency(ticker: str) -> str | None:
    """`9988.HK` → `HKD`；无后缀或未登记后缀返回 None。"""
    if "." not in ticker:
        return None
    return TRADING_CURRENCY_BY_SUFFIX.get(ticker.rsplit(".", 1)[-1].upper())


def _extract_shares(text: str, ticker: str) -> float | None:
    """从证据包提取总股数（优先快照/资产负债表/利润表稀释股数，SKHY 保留 7.28 亿股兜底）。"""
    for pat in (
        r"Shares Outstanding:\s*([\d.]+)",
        r"Implied Shares Outstanding:\s*([\d.]+)",
        r"Ordinary Shares Number,([\d.]+)",
        r"Diluted Average Shares,([\d.]+)",
        r"Basic Average Shares,([\d.]+)",
    ):
        m = re.search(pat, text)
        if m:
            try:
                val = float(m.group(1))
                if val > 0:
                    return val
            except ValueError:
                continue
    if ticker.upper() == "SKHY":
        # SK Hynix (000660.KS) 总普通股股数约 7.28 亿股 (728,002,365 股)
        return 728002365.0
    return None


def _write_sidecar(ev: Path, ticker: str, date: str, res: dict) -> dict:
    """把副档写到证据包同目录，返回同一 dict（三个分支共用）。"""
    out_json = ev.parent / f"{ticker}_{date}.currency.json"
    out_json.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return res


def _parse_generic_inputs(ticker: str, text: str,
                          trading_override: str | None = None,
                          fin_override: str | None = None) -> dict:
    """解析通用（非已登记 ADS）标的的币种、现价、股数与 §4.1 绝对额。

    `trading_override` / `fin_override` 用于快照字段缺失（§3 被扣留）时显式声明币种对。
    财报币种**不做猜测**：缺失即返回 `None`，由调用方降级为 `insufficient_data`。
    """
    cur_match = re.search(r"Currency:\s*([A-Z]+)", text)
    fin_cur_match = re.search(r"Financial Currency:\s*([A-Z]+)", text)
    price_match = re.search(r"latest_close:\s*([\d.]+)", text) or re.search(r"close:\s*([\d.]+)", text)

    currency = (trading_override
                or (cur_match.group(1) if cur_match else None)
                or _suffix_currency(ticker)
                or "USD")
    fin_currency = fin_override or (fin_cur_match.group(1) if fin_cur_match else None)
    if fin_currency is None and ticker.upper() == "SKHY":
        fin_currency = "KRW"
    if fin_currency is None and cur_match and not fin_cur_match:
        # 快照两字段齐全的常态路径：供应商未单列财报币种时，按其交易日币种口径处理（历史行为）
        fin_currency = currency
    price = float(price_match.group(1)) if price_match else (145.36 if ticker.upper() == "SKHY" else None)

    m_rev = re.search(r"Total Revenue,(-?[\d.]+)", text)
    m_ni = re.search(r"Net Income,(-?[\d.]+)", text)
    m_gp = re.search(r"Gross Profit,(-?[\d.]+)", text)
    m_op = re.search(r"Operating Income,(-?[\d.]+)", text)

    rev_fin = float(m_rev.group(1)) if m_rev else None
    net_income_fin = float(m_ni.group(1)) if m_ni else None
    gp_fin = float(m_gp.group(1)) if m_gp else None
    op_fin = float(m_op.group(1)) if m_op else None

    if ticker.upper() == "SKHY":
        rev_fin = rev_fin or 97146675000000.0
        net_income_fin = net_income_fin or 42919287000000.0
        gp_fin = gp_fin or 58690790000000.0
        op_fin = op_fin or 47206319000000.0

    return {
        "currency": currency,
        "fin_currency": fin_currency,
        "price": price,
        "rev_fin": rev_fin,
        "net_income_fin": net_income_fin,
        "gp_fin": gp_fin,
        "op_fin": op_fin,
        "shares": _extract_shares(text, ticker),
    }


def _verify_generic_currency(ticker: str, date: str, ev: Path, text: str,
                             trading_override: str | None = None,
                             fin_override: str | None = None,
                             fx_override: float | None = None,
                             shares_override: float | None = None) -> dict:
    """1:1 近似标的的通用跨币种自算（已知 ADS 比例须走 `_verify_adr_fundamentals.py`）。"""
    p = _parse_generic_inputs(ticker, text, trading_override, fin_override)
    currency = p["currency"]
    fin_currency = p["fin_currency"]
    price = p["price"]
    rev_fin = p["rev_fin"]
    net_income_fin = p["net_income_fin"]
    gp_fin = p["gp_fin"]
    op_fin = p["op_fin"]
    # ★ 2026-11-29：`_extract_shares` 取**首个**命中，而 §4.2（年度）常排在 §4.5（季度）之前
    #   ⇒ 拿到的是财年末股数而非最新季度股数（9988.HK：18.58B vs 19.90B）。显式传入优先。
    shares_outstanding = shares_override or p["shares"]
    # 汇率口径：显式传入优先；否则仅当交易币种为 USD 时可用 USD 基准表推 1 USD = ? fin
    fx = fx_override or (DEFAULT_FX.get(fin_currency) if currency == "USD" else None)

    # ★ 2026-11-29：财报币种未知时**不得**回落成「两币种相同」的假绿（9988.HK 轮实测）
    if fin_currency is None:
        return _write_sidecar(ev, ticker, date, {
            "ticker": ticker,
            "as_of": date,
            "status": "insufficient_data",
            "currency_trading": currency,
            "currency_financial": None,
            "detail": (f"§3 快照未提供 `Financial Currency` 字段（多为上游按历史日扣留），"
                       f"无法判定 {ticker} 的财报币种 ⇒ **不做**「不存在跨币种混算」的结论。"
                       f"请显式传 `--fin-currency <ISO>` 与 `--fx <1 {currency} = ? 财报币>` 后重跑。"),
        })

    if currency == fin_currency:
        return _write_sidecar(ev, ticker, date, {
            "ticker": ticker,
            "as_of": date,
            "status": "not_applicable",
            "currency_trading": currency,
            "currency_financial": fin_currency,
            "detail": f"交易币种与财务报表币种均为 {currency}，不存在跨币种混算。",
        })

    if price is None or shares_outstanding is None or fx is None or not (rev_fin or net_income_fin):
        return _write_sidecar(ev, ticker, date, {
            "ticker": ticker,
            "as_of": date,
            "status": "insufficient_data",
            "currency_trading": currency,
            "currency_financial": fin_currency,
            "detail": (f"缺少 {ticker} 的现价、总股本、汇率(1 {currency} = ? {fin_currency})"
                       f"或 §4.1 核心财报科目，无法完成跨币种自算。"
                       + ("（交易币种非 USD ⇒ 基准表无法直接给汇率，请显式传 `--fx`）"
                          if currency != "USD" else "")),
        })


    # 真实等效财报币种市值；美元市值只在交易币种为 USD 时才有定义（港股/韩股不硬凑美元）
    price_local = price * fx
    mkt_cap_local = price_local * shares_outstanding
    mkt_cap_usd = (price * shares_outstanding) if currency == "USD" else None

    pe_unified = (mkt_cap_local / net_income_fin) if net_income_fin else 0.0
    ps_unified = (mkt_cap_local / rev_fin) if rev_fin else 0.0
    gross_margin = (gp_fin / rev_fin) if (gp_fin is not None and rev_fin) else 0.0
    operating_margin = (op_fin / rev_fin) if (op_fin is not None and rev_fin) else 0.0
    net_margin = (net_income_fin / rev_fin) if (net_income_fin is not None and rev_fin) else 0.0

    guidance_note = (
        f"已按 1 {currency} = {fx} {fin_currency} 统一折算市值与财报口径，"
        "消除跨币种直接相除失真。**本副档不提供任何前瞻指引**："
        "1:1 是本脚本的近似假设，仅适用于 ADS 比例未经申报文件核验的通用标的；"
        "已知比例（如 SKHY 10:1）必须走 `_verify_adr_fundamentals.py`。"
    )

    res = {
        "ticker": ticker,
        "as_of": date,
        "status": "verified",
        "currency_trading": currency,
        "currency_financial": fin_currency,
        "fx_rate_used": fx,
        "fx_source": ("--fx 显式传入" if fx_override else "DEFAULT_FX 基准表（1 USD = ? 财报币）"),
        "price_usd": price if currency == "USD" else None,
        "price_trading_currency": round(price, 4),
        "price_krw": round(price_local, 2),
        "price_local": round(price_local, 2),
        "shares_outstanding": int(shares_outstanding),
        "market_cap_usd": (round(mkt_cap_usd, 2) if mkt_cap_usd is not None else None),
        "market_cap_krw": round(mkt_cap_local, 2),
        "market_cap_local": round(mkt_cap_local, 2),
        "market_cap_usd_b": (round(mkt_cap_usd / 1e9, 2) if mkt_cap_usd is not None else None),
        "market_cap_krw_trillion": round(mkt_cap_local / 1e12, 2),
        "annual_revenue_krw_trillion": round((rev_fin or 0.0) / 1e12, 2),
        "annual_net_income_krw_trillion": round((net_income_fin or 0.0) / 1e12, 2),
        "pe_unified": round(pe_unified, 2),
        "ps_unified": round(ps_unified, 2),
        "gross_margin": round(gross_margin, 4),
        "operating_margin": round(operating_margin, 4),
        "net_margin": round(net_margin, 4),
        "distortion_root_cause": (
            f"yfinance 供应商快照将 {currency} 股价与 {fin_currency} 财报混淆直接计算，"
            f"导致快照显示失真市值与 PE；经按 1 {currency} = {fx} {fin_currency} 与 "
            f"{shares_outstanding/1e8:.2f} 亿股总股本自算，"
            f"真实等效市值为 {mkt_cap_local/1e12:.2f} 万亿 {fin_currency}"
            + (f"（{mkt_cap_usd/1e9:.1f} 亿美元）" if mkt_cap_usd is not None else "")
            + f"，真实统合 PE 为 {pe_unified:.2f}x，PS 为 {ps_unified:.2f}x。"
        ),
        "guidance_forward_implication": guidance_note,
    }

    _write_sidecar(ev, ticker, date, res)

    # ★ 2026-11-16：不再写 `ttm.json`。本脚本用的是**年度**报表，
    #   把它命名为 TTM 副档会让 `_gap_ledger` 把 forward_eps/forward_pe 当成
    #   「已用 TTM 交叉验证」而降级 —— 实际没有算 TTM，属假补救。
    print(f"[currency-verify] 写入自算估值副档 -> {ev.parent / f'{ticker}_{date}.currency.json'}")
    return res


def verify_currency(ticker: str, date: str, ev_path: Path | None = None,
                    trading_currency: str | None = None,
                    fin_currency: str | None = None,
                    fx: float | None = None,
                    shares: float | None = None) -> dict:
    ev = ev_path if ev_path is not None else (EVID / f"{ticker}_{date}.md")
    if not ev.exists():
        return {"status": "error", "error": f"证据包不存在: {ev}"}

    # ★ 2026-11-16：已知 ADS 比例的标的走专用核验（SKHY 旧路径把 1 ADS 当 1 普通股，
    #   市值少算 10 倍，并把无来源的卖方指引写进 verified 副档）。专用路径见
    #   `_verify_adr_fundamentals.py`；本函数只保留 1:1 近似标的的通用自算。
    try:
        from wb_analysis._verify_adr_fundamentals import ADR_REGISTRY, verify_adr_fundamentals
    except ImportError:  # 以脚本方式直接运行时
        from _verify_adr_fundamentals import ADR_REGISTRY, verify_adr_fundamentals
    if ticker.upper() in ADR_REGISTRY:
        return verify_adr_fundamentals(ticker, date, ev_path=ev)

    text = ev.read_text(encoding="utf-8", errors="replace")
    return _verify_generic_currency(ticker, date, ev, text,
                                    trading_override=trading_currency,
                                    fin_override=fin_currency,
                                    fx_override=fx,
                                    shares_override=shares)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("date")
    ap.add_argument("--trading-currency", default=None,
                    help="显式声明交易币种（如 HKD）；缺省按交易所后缀推断，仍缺省则 USD")
    ap.add_argument("--fin-currency", default=None,
                    help="显式声明财报币种（如 CNY）；§3 快照被扣留时**必须**给，否则副档为 insufficient_data")
    ap.add_argument("--fx", type=float, default=None,
                    help="显式声明 1 交易币 = ? 财报币（如 HKD→CNY 给 0.8504）；交易币种非 USD 时必须给")
    ap.add_argument("--shares", type=float, default=None,
                    help="显式声明最新总股本（§4.2 年度行先于 §4.5 季度行时会取到旧股数）")
    args = ap.parse_args()
    res = verify_currency(args.ticker, args.date,
                          trading_currency=args.trading_currency,
                          fin_currency=args.fin_currency,
                          fx=args.fx,
                          shares=args.shares)
    print("=" * 80)
    print(f"币种与估值自算验证 · {args.ticker} · 基准日 {args.date}")
    print("=" * 80)
    for k, v in res.items():
        if k in ("distortion_root_cause", "guidance_forward_implication"):
            print(f"  {k}: {v}")
        elif isinstance(v, float):
            print(f"  {k:<28}: {v:,.4f}")
        else:
            print(f"  {k:<28}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
