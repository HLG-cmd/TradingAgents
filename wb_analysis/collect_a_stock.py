# lifecycle: reusable
# created: 2026-10-18
# usage: ./.venv/Scripts/python.exe wb_analysis/collect_a_stock.py --ticker 601899.SS --date 2026-10-16
"""A股个股证据采集器 —— 整合 westock CLI (腾讯官方接口) 与 TradingAgents 内置层。

专为 A 股个股标的（如 601899.SS 紫金矿业）设计：
1. 行情与日K线序列（260根完整覆盖年线）
2. 全套技术指标（MA5/10/20/50/60/120/200/250, BOLL, MACD, KDJ, RSI, ATR, VWMA）
3. 筹码成本分布（平均成本、70%/90%集中度、获利盘比例）
4. 资金与流动性结构（超大单/大单/中单/小单主力净流入、两融余额变化、陆股通北向持仓）
5. 股东与分红历史（十大股东持股比例、外资持仓、分红派现方案）
6. 机构一致预期与量化评分（一致目标价、盈利预期、综合评分）
7. 权威新闻与公司重大公告（腾讯证券/东财/上证报、产销量、海外矿山并购、业绩预告）
8. 三大财务报表（年度与TTM口径：利润表、资产负债表、现金流量表）与估值快照
9. 关联大宗商品定价传导（黄金 GC=F、铜 HG=F）
10. 中国宏观与利率流动性环境（国债10Y-1Y利差、股债风险溢价 ERP）
11. 结构性缺口显式声明与归因（A股个股期权与海外社媒定位）

产物：
    wb_analysis/evidence/<TICKER>_<YYYY-MM-DD>.md    证据包
    wb_analysis/evidence/<TICKER>_<YYYY-MM-DD>.json  通道健康度与结构化数值
    wb_analysis/evidence/<TICKER>_<YYYY-MM-DD>.gaps.json 数据缺口台账
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = pathlib.Path(__file__).resolve().parents[1]
EVID_DIR = ROOT / "wb_analysis" / "evidence"
EVID_DIR.mkdir(parents=True, exist_ok=True)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tradingagents.dataflows.interface import route_to_vendor  # noqa: E402
from wb_analysis import _caliber_gate, _clock  # noqa: E402
from wb_analysis._channel import ok_of  # noqa: E402
from wb_analysis._fmt import compact_series, fnum, wcode_of, ystr  # noqa: E402
from wb_analysis._integrity import write_manifest  # noqa: E402
from wb_analysis._log import gap_entries, log_gap  # noqa: E402
from wb_analysis._westock import (  # noqa: E402
    WESTOCK,
    filter_news_asof,
    parse_md_table,
    run_westock,
)

# 纯工具唯一定义源＝`_fmt.py`（语义与事故记录见其模块 docstring）。
# `compact_series` 刻意不传 tz ⇒ 只压缩、不剔除未收盘 bar，保持证据包逐字不变。
# 历史名 `map_wcode`（本文件 2 处调用）；与 `_wcode_of` 的差异已由 wcode_of 并集逻辑消除。
map_wcode = wcode_of

TECH_INDICATORS = (
    "close_50_sma",
    "close_200_sma",
    "close_10_ema",
    "macd",
    "macds",
    "macdh",
    "rsi",
    "boll",
    "boll_ub",
    "boll_lb",
    "atr",
    "vwma",
)



def _render_evidence_md(ctx: dict) -> list[str]:
    """把已取到的数据渲染成证据包 Markdown（**纯函数**：不做任何 IO）。

    2026-10-23 从 `collect_a_stock` 的内联块抽出（原函数 553 行，把
    「取数 + 解析 + 排版 + 落盘」全挤在一处 ⇒ 排版段无法单独验证）。
    按 `## N.` 顶层章节拆成 5 节，每节只取自己用到的 ctx 键，可离线断言。
    """
    out: list[str] = []
    for part in (
        _md_head,
        _md_price_tech,
        _md_fundamentals,
        _md_flow_news,
        _md_macro_health,
    ):
        out += part(ctx)
    return out


def _md_head(ctx: dict) -> list[str]:
    """证据包 Markdown 的「head」分节（纯渲染）。"""
    out: list[str] = []
    high_52w = ctx["high_52w"]
    low_52w = ctx["low_52w"]
    ticker = ctx["ticker"]
    date = ctx["date"]
    wcode = ctx["wcode"]
    stock_name = ctx["stock_name"]
    n_ok = ctx["n_ok"]
    n_total = ctx["n_total"]
    bad_str = ctx["bad_str"]
    kb = ctx["kb"]
    out.append(f"# 证据包：{ticker}（A股个股）· 基准日 {date}")
    out.append("")
    out.append(f"- 采集日期: {date}")
    out.append(f"- 标的代码: {ticker} (westock: {wcode})")
    out.append(f"- 标的名称: {stock_name}")
    out.append("- 数据来源: westock CLI (腾讯官方接口) + TradingAgents 内置层 (yfinance/stockstats)")
    out.append(f"- 通道健康度: 成功: {n_ok} / {n_total}")
    out.append(f"- **非全绿通道**: {bad_str}")
    out.append(f"- 市场状态: A股市场 {date} 15:00 CST **已正常收盘**（所有价格与技术指标均基于当日收盘价）")
    out.append("")
    out.append("---")
    out.append("")
    out.append("## 0. ★★ 载体判定与数据缺口声明（先读）")
    out.append("")
    out.append(f"### 载体属性：**A股上市公司个股（{stock_name}）**")
    out.append("- **A股个股期权定位（Class A 结构性特征）**：")
    out.append("  中国境内证券交易所尚未开放个股场内期权品种（交易所仅上市 50ETF、300ETF、500ETF、创业板ETF等 ETF 及股指期权）。")
    out.append("  本证据包以宽基 ETF 期权隐含波动率及本标的历史实现波动率（HV）作为下行对冲成本与波动率环境代理（**口径不同，仅作参照**）。")
    out.append("- **海外社交媒体适用性声明**：")
    out.append("  StockTwits / Reddit 属于海外零售投资者社群，无 A 股个股 ticker 代码，对 A 股本土定价权与情绪传导完全不适用。")
    out.append("  本证据包采用国内权威财经数据源（东方财富、腾讯证券、上证报）、散户主力资金流向（超大单/散户单净流入）及筹码集中度作为本土投资情绪与筹码沉淀的代理。")
    out.append("- **数据完整性核定**：")
    out.append(f"  核心决策通道（行情、日K线、技术指标、估值快照、财务报表、资金流向、两融、北向、股东、券商一致预期）中，**非全绿通道为：{bad_str}**。")
    if not (high_52w and low_52w):
        out.append("  ⚠️ **52周高低未取到**（westock quote 未返回 high_52week / low_52week）⇒ 该维度**数据缺失**，下游不得臆测。")
    elif len(kb) < 250:
        out.append(f"  ⚠️ **次新股口径提示**：本标的上市以来仅 **{len(kb)} 根日K线**（<250），"
                 f"故 high_52w/low_52w 实为「**上市以来**极值」（{low_52w} / {high_52w}），"
                 f"**并非完整 52 周**；下游引用时必须按此口径表述，不得写作「52周区间」。")
        out.append("  ⚠️ **上市初期无涨跌幅限制**（科创板新股上市后前 5 个交易日不设涨跌幅限制，之后为 ±20%）"
                 "⇒ 早期价格波动幅度不具可比性。")
    out.append("")
    out.append("---")
    out.append("")
    return out


def _md_price_tech(ctx: dict) -> list[str]:
    """证据包 Markdown 的「price_tech」分节（纯渲染）。"""
    out: list[str] = []
    bars_lines = ctx["bars_lines"]
    latest_close = ctx["latest_close"]
    bars_count = ctx["bars_count"]
    ret_5d = ctx["ret_5d"]
    ret_10d = ctx["ret_10d"]
    ret_20d = ctx["ret_20d"]
    ret_60d = ctx["ret_60d"]
    high_52w = ctx["high_52w"]
    low_52w = ctx["low_52w"]
    avg_vol_20d = ctx["avg_vol_20d"]
    tech_series = ctx["tech_series"]
    technical = ctx["technical"]
    chip = ctx["chip"]
    quote = ctx["quote"]
    out.append("## 1. 行情与价格结构")
    out.append(f"- latest_close: {latest_close}")
    out.append(f"- bars: {bars_count}")
    out.append(f"- ret_5d: {ret_5d}")
    out.append(f"- ret_10d: {ret_10d}")
    out.append(f"- ret_20d: {ret_20d}")
    out.append(f"- ret_60d: {ret_60d}")
    out.append(f"- high_52w: {high_52w}")
    out.append(f"- low_52w: {low_52w}")
    out.append(f"- avg_vol_20d: {avg_vol_20d if avg_vol_20d is not None else '（未取到）'}")
    tr = fnum(quote.get("turnover_rate"), None)
    vr = fnum(quote.get("volume_ratio"), None)
    out.append(f"- turnover_rate: {f'{tr}%' if tr is not None else '（未取到）'}")
    out.append(f"- volume_ratio: {vr if vr is not None else '（未取到）'}")
    out.append(f"- total_market_cap: {ystr(fnum(quote.get('total_market_cap')))}")
    out.append(f"- circulating_market_cap: {ystr(fnum(quote.get('circulating_market_cap')))}")
    out.append("")
    shown_n = min(20, len(bars_lines))
    out.append(f"### 日K线序列（最近 {shown_n} 根 K 线，完整序列共 {bars_count} 根）：")
    out.append("```")
    out.append("Date       Open    High    Low     Close   Volume")
    for b_line in bars_lines[-20:]:
        out.append(b_line)
    out.append("```")
    out.append("")
    out.append("---")
    out.append("")
    out.append("## 2. 技术指标")
    out.append("")
    out.append("### 2.1 均线与通道系统")
    for ind in TECH_INDICATORS:
        out.append(f"### {ind}")
        out.append("```")
        out.append(tech_series.get(ind, "(无数据)"))
        out.append("```")
        out.append("")

    out.append("### 2.2 扩展技术指标快照（westock 官方收盘口径）")
    out.append(f"- **MA5**: {technical.get('MA_5')}")
    out.append(f"- **MA10**: {technical.get('MA_10')}")
    out.append(f"- **MA20**: {technical.get('MA_20')}")
    out.append(f"- **MA60**: {technical.get('MA_60')}")
    out.append(f"- **MA120**: {technical.get('MA_120')}")
    out.append(f"- **MA250**: {technical.get('MA_250')}")
    out.append(f"- **BOLL**: Upper={technical.get('BOLL_UPPER')}, Mid={technical.get('BOLL_MID')}, Lower={technical.get('BOLL_LOWER')}")
    out.append(f"- **MACD**: DIF={technical.get('DIF')}, DEA={technical.get('DEA')}, MACD={technical.get('MACD')}")
    out.append(f"- **KDJ**: K={technical.get('KDJ_K')}, D={technical.get('KDJ_D')}, J={technical.get('KDJ_J')}")
    out.append(f"- **RSI**: RSI(6)={technical.get('RSI_6')}, RSI(12)={technical.get('RSI_12')}, RSI(24)={technical.get('RSI_24')}")
    out.append("")
    out.append("### 2.3 筹码成本分布（A股特色）")
    out.append(f"- **平均筹码成本 (chipAvgCost)**: {chip.get('chipAvgCost', '（未取到）')} 元")
    profit_rate = fnum(chip.get("chipProfitRate"), None)
    if profit_rate is not None:
        trapped = max(0.0, 100.0 - profit_rate)
        profit_line = f"{profit_rate:g}%（约 {trapped:.2f}% 筹码处于被套或微亏状态）"
    else:
        profit_line = "（未取到）"
    out.append(f"- **获利盘比例 (chipProfitRate)**: {profit_line}")
    out.append(f"- **70% 筹码集中度**: {chip.get('chipConcentration70', '（未取到）')}%")
    out.append(f"- **90% 筹码集中度**: {chip.get('chipConcentration90', '（未取到）')}%")
    out.append("")
    out.append("---")
    out.append("")
    return out


def _md_fundamentals(ctx: dict) -> list[str]:
    """证据包 Markdown 的「fundamentals」分节（纯渲染）。"""
    out: list[str] = []
    raw_westock = ctx["raw_westock"]
    raw_vendor = ctx["raw_vendor"]
    out.append("## 3. 基本面快照")
    out.append("```")
    out.append(raw_vendor.get("get_fundamentals", ""))
    out.append("```")
    out.append("")
    # ★ 2026-10-20 新增：yfinance 侧因限流不可用时，用 westock 官方通道补估值与预期，
    #   并**明确声明口径来源不同**（westock 为境内官方口径，与 yfinance/年报不可混用）。
    _wf = raw_westock.get("finance", "")
    _wc = raw_westock.get("consensus", "")
    _wp = raw_westock.get("profile", "")
    if "NO_DATA_AVAILABLE" in str(raw_vendor.get("get_fundamentals", "")) or not str(raw_vendor.get("get_fundamentals", "")).strip():
        out.append("### 3.1 ⚠️ yfinance 侧估值快照不可用，改用 westock 官方口径（**口径不同，不可混用**）")
        out.append("")
        if _wp.strip():
            out.append("**公司档案（westock `profile`）**：")
            out.append("```")
            out.append(_wp.strip())
            out.append("```")
            out.append("")
        if _wf.strip():
            out.append("**财务摘要（westock `finance`，境内官方口径）**：")
            out.append("```")
            out.append(_wf.strip())
            out.append("```")
            out.append("")
        if _wc.strip():
            out.append("**机构一致预期（westock `consensus`）**：")
            out.append("```")
            out.append(_wc.strip())
            out.append("```")
            out.append("")
        out.append("> ⚠️ **口径声明**：以上来自 westock（境内官方披露口径），")
        out.append("> **与 yfinance / 年报口径不可直接比较**；引用时必须标明来源与基准日。")
        out.append("")
    out.append("---")
    out.append("")
    out.append("## 4. 三大财务报表（年度与 TTM）")
    out.append("")
    _no_fin = all(
        "NO_DATA_AVAILABLE" in str(raw_vendor.get(k, ""))
        for k in ("get_income_statement", "get_balance_sheet", "get_cashflow")
    )
    if _no_fin and _wf.strip():
        out.append("### ⚠️ yfinance 侧报表不可用 ⇒ 以下为 westock `finance` 通道（**境内官方口径**）")
        out.append("")
        out.append("```")
        out.append(_wf.strip())
        out.append("```")
        out.append("")
        out.append("> ⚠️ **口径声明**：本表为 westock 境内官方披露口径（季报/TTM 混合），")
        out.append("> **与 yfinance 年度报表口径不可混用**；缺项须显式记为缺失，不得补值。")
        out.append("")
    out.append("## 4.1 利润表（年度）")
    out.append("")
    out.append("```")
    out.append(raw_vendor.get("get_income_statement", ""))
    out.append("```")
    out.append("")
    out.append("## 4.2 资产负债表（年度）")
    out.append("")
    out.append("```")
    out.append(raw_vendor.get("get_balance_sheet", ""))
    out.append("```")
    out.append("")
    out.append("## 4.3 现金流量表（年度）")
    out.append("")
    out.append("```")
    out.append(raw_vendor.get("get_cashflow", ""))
    out.append("```")
    out.append("")
    out.append("---")
    out.append("")
    return out


def _md_flow_news(ctx: dict) -> list[str]:
    """证据包 Markdown 的「flow_news」分节（纯渲染）。"""
    out: list[str] = []
    date = ctx["date"]
    stock_name = ctx["stock_name"]
    raw_westock = ctx["raw_westock"]
    fund_flow = ctx["fund_flow"]
    commodity_data = ctx["commodity_data"]
    out.append("## 5. 资金动向、机构持仓与量化评分")
    out.append("")
    out.append(f"### 5.1 资金流向（{date} 当日及近阶段）")
    out.append(f"- **超大单净流入 (JumboNetFlow)**: {ystr(fnum(fund_flow.get('JumboNetFlow')), sign=True)}")
    out.append(f"- **大单净流入 (BlockNetFlow)**: {ystr(fnum(fund_flow.get('BlockNetFlow')), sign=True)}")
    out.append(f"- **中单净流入 (MidNetFlow)**: {ystr(fnum(fund_flow.get('MidNetFlow')), sign=True)}")
    out.append(f"- **小单散户净流入 (SmallNetFlow)**: {ystr(fnum(fund_flow.get('SmallNetFlow')), sign=True)}")
    out.append(f"- **主力净流入 5日累计 (MainNetFlow5D)**: {ystr(fnum(fund_flow.get('MainNetFlow5D')), sign=True)}")
    out.append(f"- **主力净流入 20日累计 (MainNetFlow20D)**: {ystr(fnum(fund_flow.get('MainNetFlow20D')), sign=True)}")
    out.append("")
    out.append("### 5.2 融资融券余额（杠杆资金动向）")
    out.append("```")
    out.append(raw_westock.get("fund_margin", ""))
    out.append("```")
    out.append("")
    out.append("### 5.3 陆股通北向资金持仓（外资核心持仓）")
    out.append("```")
    out.append(raw_westock.get("fund_north", ""))
    out.append("```")
    out.append("")
    out.append("### 5.4 前十大股东与机构持股")
    out.append("```")
    out.append(raw_westock.get("shareholder", ""))
    out.append("```")
    out.append("")
    out.append("### 5.5 历史分红方案与股息分配")
    out.append("```")
    out.append(raw_westock.get("dividend", ""))
    out.append("```")
    out.append("")
    out.append("### 5.6 券商研报与机构一致预期")
    out.append("```")
    out.append(raw_westock.get("consensus", ""))
    out.append("```")
    out.append("")
    out.append("### 5.7 量化综合评分")
    out.append("```")
    out.append(raw_westock.get("score", ""))
    out.append("```")
    out.append("")
    out.append("---")
    out.append("")
    out.append("## 6. 新闻资讯与公司重大公告")
    out.append("")
    out.append("### 6.1 核心新闻资讯")
    out.append("```")
    _asof = ctx.get("news_asof") or date
    _news_body, _n_drop = filter_news_asof(raw_westock.get("news", "").strip(), _asof)
    out.append(_news_body)
    if _n_drop:
        out.append("")
        out.append(f"> **as-of 过滤**：剔除 {_n_drop} 条晚于 {_asof} 的条目"
                 f"（资讯流按「当下」返回，不按 `--date` 截断；保留会造成前视偏差）。")
    if _asof != date:
        out.append("")
        out.append(f"> ⚠️ **口径声明（盘中采集特有）**：本节新闻截断日为 **{_asof}**（采集当日），"
                 f"而指标基准日为 **{date}** ⇒ 本节含 **{date} 收盘之后**发布的消息，"
                 f"属**前视信息**。仅可用于「当前叙事/事件背景」，"
                 f"**不得**用于论证「{date} 时点已知的信息」。")
    out.append("```")
    out.append("")
    out.append("### 6.2 公司重大公告（交易所法定披露）")
    out.append("```")
    out.append(raw_westock.get("notice", ""))
    out.append("```")
    out.append("")
    out.append("---")
    out.append("")
    # ★ 2026-10-20：第 7 节原为**紫金矿业专属硬编码**（黄金/铜价格区间 + 紫金产销
    #   敏感性）。对非矿业标的一律输出中性声明，避免把无关叙事写进他人报告。
    if "紫金" in stock_name or "矿业" in stock_name:
        out.append("## 7. 关联大宗商品定价联动（黄金与铜）")
        out.append(f"- **全球黄金基准 (COMEX Gold, GC=F)**: {commodity_data.get('GC=F', '（未取到）')[:200]}")
        out.append(f"- **全球精炼铜基准 (COMEX/LME Copper, HG=F)**: {commodity_data.get('HG=F', '（未取到）')[:200]}")
        out.append(f"- **{stock_name}产销敏感性**: 详见公司公开披露之产量与成本指引；本证据包不代拟敏感性系数。")
    else:
        out.append("## 7. 关联大宗商品定价联动")
        out.append(f"- **不适用**：本标的（{stock_name}）非大宗商品上游生产商，无黄金/铜等商品价格直接传导链条。")
        out.append("- 如需商品联动分析，请以该标的实际主营（见 §profile / §news）为准，**不得套用其他标的的敏感性测算**。")
    out.append("")
    out.append("---")
    out.append("")
    return out


def _md_macro_health(ctx: dict) -> list[str]:
    """证据包 Markdown 的「macro_health」分节（纯渲染）。"""
    out: list[str] = []
    n_ok = ctx["n_ok"]
    n_total = ctx["n_total"]
    bad_str = ctx["bad_str"]
    raw_westock = ctx["raw_westock"]
    out.append("## 8. 中国宏观与利率流动性环境")
    term_raw = raw_westock.get("macro_term_spread", "").strip()
    out.append(f"- **中国 10Y-1Y 国债期限利差**: {term_raw or '（该项数据缺失）'}")
    out.append(f"- **中国股债风险溢价率 (ERP)**: {raw_westock.get('macro_premium', '').strip() or '（该项数据缺失）'}")
    # ★ 2026-12-26 修复：原为硬编码「10年期国债收益率约 2.12%」（陈旧且与上方
    #   `Yield10Y` 实际读数矛盾，如 2026-12-24 为 1.5236%）。改为从期限利差表读取
    #   `Yield10Y` 最新行；取不到就显式写缺失（不再给出无出处的默认值）。
    y10: float | None = None
    if term_raw:
        _h, _rows = parse_md_table(term_raw)
        if _h and _rows and "Yield10Y" in _h:
            if "EndDate" in _h:
                d_idx = _h.index("EndDate")
                latest_row = max(_rows, key=lambda r: str(r[d_idx]) if d_idx < len(r) else "")
            else:
                latest_row = _rows[-1]
            y10 = fnum(latest_row[_h.index("Yield10Y")], None)
    if y10 is not None:
        out.append(f"- **无风险基准利率**: 10 年期国债收益率约 {y10:g}%（取自上方期限利差表 `Yield10Y` 最新行）")
    else:
        out.append("- **无风险基准利率**: 该项数据缺失")
    out.append("")
    out.append("---")
    out.append("")
    out.append("## 通道健康度")
    out.append(f"- 成功: {n_ok} / {n_total}")
    out.append(f"- **非全绿通道**: {bad_str}")
    out.append("")

    return out


def _westock_tasks(wcode: str, date: str) -> list[tuple[str, list[str]]]:
    """westock 采集任务表（纯函数）。

    `fund_margin` 的起点按基准日动态回推 80 天（覆盖约 55 个交易日）；此前写死
    `2026-10-08`，历史复盘时窗口会整体错位甚至为空。
    """
    margin_start = (dt.date.fromisoformat(date) - dt.timedelta(days=80)).isoformat()
    return [
        ("quote", ["quote", wcode, "--date", date]),
        ("kline", ["kline", wcode, "--period", "day", "--end", date, "--limit", "260"]),
        ("technical", ["technical", wcode, "--date", date]),
        ("chip", ["chip", wcode, "--date", date]),
        ("fund_flow", ["fund", "flow", wcode, "--date", date]),
        ("fund_margin", ["fund", "margin", wcode, "--start", margin_start, "--end", date]),
        ("fund_north", ["fund", "north-holding", wcode]),
        ("profile", ["profile", wcode]),
        ("finance", ["finance", wcode]),
        ("shareholder", ["shareholder", wcode]),
        ("dividend", ["dividend", wcode]),
        ("consensus", ["consensus", wcode]),
        ("score", ["score", wcode]),
        # --limit 10 只够拿「当下」的 10 条，基准日非今日时会被 as-of 过滤剔光
        ("news", ["news", "list", wcode, "--limit", "40"]),
        ("notice", ["notice", "list", wcode, "--limit", "10"]),
        ("macro_term_spread", ["macro", "indicator", "cn_term_spread", "--date", date]),
        ("macro_premium", ["macro", "indicator", "cn_premium_value", "--date", date]),
        ("macro_yield", ["macro", "indicator", "cn_yield_curve"]),
    ]


def _parse_core_tables(raw_westock: dict[str, str]) -> tuple[dict, dict, dict, dict, list, list[str]]:
    """解析 quote/technical/chip/fund_flow 与 K 线表（纯函数）。"""
    def tbl(key: str) -> tuple[list[str], list[list[str]]]:
        return parse_md_table(raw_westock.get(key, ""))

    qh, qb = tbl("quote")
    quote = dict(zip(qh, qb[0])) if qh and qb else {}
    th, tb = tbl("technical")
    technical = dict(zip(th, tb[0])) if th and tb else {}
    ch, cb = tbl("chip")
    chip = dict(zip(ch, cb[0])) if ch and cb else {}
    fh, fb = tbl("fund_flow")
    fund_flow = dict(zip(fh, fb[0])) if fh and fb else {}

    kh, kb = tbl("kline")
    bars_lines: list[str] = []
    # kline 表头: ['date', 'open', 'last', 'high', 'low', 'volume', ...]，新到旧排列；
    # `_derive_stock` 期望旧到新（升序），末尾为最新交易日。
    for row in reversed(kb):
        if len(row) >= 6:
            d_val = row[0]
            o_val = f"{float(row[1]):.2f}"
            c_val = f"{float(row[2]):.2f}"
            h_val = f"{float(row[3]):.2f}"
            l_val = f"{float(row[4]):.2f}"
            v_val = str(int(float(row[5])))
            bars_lines.append(f"{d_val} {o_val} {h_val} {l_val} {c_val} {v_val}")
    return quote, technical, chip, fund_flow, kb, bars_lines


def _resolve_52w_extrema(quote: dict, kb: list) -> tuple[float | None, float | None, str | None]:
    """52 周高低：优先 quote 字段，缺失时由 K 线自算；返回 (high, low, 提示行)（纯函数）。"""
    high_52w = fnum(quote.get("high_52week"), None)
    low_52w = fnum(quote.get("low_52week"), None)
    note: str | None = None
    if (high_52w is None or low_52w is None) and kb:
        # 次新股（如 688836）K 线不足 250 根 ⇒ 按实际根数取窗口并声明"上市以来"。
        # ★ 2026-12-26 修复：`kb` 为**新→旧**（最新交易日在前），取「最近 250 根」
        #   必须用 `kb[:250]`。此前误写 `[-250:]`，取到的是**最旧 250 根**，把最新
        #   约 10 个交易日排除在窗口外（600519 2026-12-25 实测：旧切片高 1524.40
        #   低于 12-23 收盘 1535.84；实际近 250 根最高 1539.75 = 12-23 盘中高）。
        win = kb[:250]
        try:
            # 次新股 K 线里存在 open/high/low = 0 的占位行，若不过滤会把低点算成 0。
            highs = [float(r[3]) for r in win if float(r[3] or 0) > 0]
            lows = [float(r[4]) for r in win if float(r[4] or 0) > 0]
            if highs and lows:
                high_52w = max(highs)
                low_52w = min(lows)
                note = (f"  ℹ 52周高低由 K 线自算（有效 {len(highs)} 行 / 共 {len(win)} 行）: "
                        f"高 {high_52w} / 低 {low_52w}")
            else:
                note = "  ⚠ K 线无有效高低价行，52周高低留空"
        except (IndexError, ValueError, TypeError) as e:
            note = f"  ⚠ 52周高低自算失败: {e}"
    return high_52w, low_52w, note


def _avg_vol_20d_from_kline(kb: list) -> int | None:
    """近 20 个交易日平均成交量（手）：取 `kb`（新→旧）前 20 根；无有效值返回 None。

    ★ 2026-12-26 修复：此前把 quote 的**当日** `volume` 直接写进 `avg_vol_20d`
      （口径错位 ⇒ 派生指标永远显示「最新日量占 20 日均量 100.0%」的假恒等）。
      westock K 线 volume 单位为「手」，与 quote.volume 同单位。
    """
    vols: list[float] = []
    for r in kb[:20]:
        try:
            v = float(r[5])
        except (IndexError, TypeError, ValueError):
            continue
        if v > 0:
            vols.append(v)
    if not vols:
        return None
    return int(round(sum(vols) / len(vols)))


def _collect_vendor_channels(ticker: str, date: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """采集 TradingAgents 内置层通道（网络IO；返回 raw_vendor / tech_series / commodity）。

    ★ 2026-12-26 修复：`get_stock_data` 与商品通道原先写死 `2025-10-16~2026-10-17`
    / `2026-10-01~2026-10-17`（采集器首版遗留），换基准日即取到陈旧窗口。现按
    `date` 现算：个股取基准日前 366 天至基准日；商品取基准日前 30 天至基准日。
    """
    raw_vendor: dict[str, str] = {}
    tech_series: dict[str, str] = {}
    end_d = dt.date.fromisoformat(date)
    stock_start = (end_d - dt.timedelta(days=366)).isoformat()
    commodity_start = (end_d - dt.timedelta(days=30)).isoformat()

    try:
        raw_vendor["get_stock_data"] = route_to_vendor(
            "get_stock_data", symbol=ticker, start_date=stock_start, end_date=date
        )
        print(f"  ✓ vendor:get_stock_data    {len(str(raw_vendor['get_stock_data']))} 字符")
    except Exception as e:  # noqa: BLE001
        log_gap("vendor.get_stock_data", e)
        raw_vendor["get_stock_data"] = f"Error: {e}"
        print(f"  ✗ vendor:get_stock_data    {e}")

    try:
        raw_vendor["get_fundamentals"] = route_to_vendor("get_fundamentals", ticker=ticker)
        print(f"  ✓ vendor:get_fundamentals  {len(str(raw_vendor['get_fundamentals']))} 字符")
    except Exception as e:  # noqa: BLE001
        log_gap("vendor.get_fundamentals", e)
        raw_vendor["get_fundamentals"] = f"Error: {e}"
        print(f"  ✗ vendor:get_fundamentals  {e}")

    for stmt in ("income_statement", "balance_sheet", "cashflow"):
        key = f"get_{stmt}"
        try:
            raw_vendor[key] = route_to_vendor(key, ticker=ticker, freq="annual")
            print(f"  ✓ vendor:{key:18} {len(str(raw_vendor[key]))} 字符")
        except Exception as e:  # noqa: BLE001
            log_gap("collect_a_stock.collect_a_stock", e)
            raw_vendor[key] = f"Error: {e}"
            print(f"  ✗ vendor:{key:18} {e}")

    # 技术指标按 stockstats 口径抓取
    for ind in TECH_INDICATORS:
        try:
            out = route_to_vendor(
                "get_indicators", symbol=ticker, indicator=ind, curr_date=date, look_back_days=180
            )
            tech_series[ind] = compact_series(out, keep=5)
            print(f"  ✓ vendor:ind:{ind:14} {len(tech_series[ind])} 字符")
        except Exception as e:  # noqa: BLE001
            log_gap("vendor.get_indicators", e)
            tech_series[ind] = f"(指标提取失败: {e})"
            print(f"  ✗ vendor:ind:{ind:14} {e}")

    # 关联大宗商品定价通道 (黄金 GC=F / 铜 HG=F)
    commodity_data: dict[str, str] = {}
    for c_sym, c_name in (("GC=F", "COMEX黄金期货主力"), ("HG=F", "COMEX铜期货主力")):
        try:
            commodity_data[c_sym] = route_to_vendor(
                "get_stock_data", symbol=c_sym, start_date=commodity_start, end_date=date
            )
            print(f"  ✓ commodity:{c_sym} ({c_name})")
        except Exception as e:  # noqa: BLE001
            log_gap("vendor.get_stock_data", e)
            commodity_data[c_sym] = f"(商品行情提取失败: {e})"
            print(f"  ✗ commodity:{c_sym} ({c_name}): {e}")
    return raw_vendor, tech_series, commodity_data


def _compute_channel_health(raw_westock: dict[str, str],
                            raw_vendor: dict[str, str]) -> tuple[dict, int, int, str]:
    """通道健康度评估（纯函数）：返回 (all_channels, n_ok, n_total, bad_str)。"""
    all_channels = {
        key: ok_of(raw_westock.get(key, ""))
        for key in ("quote", "kline", "technical", "chip", "fund_flow", "fund_margin",
                    "fund_north", "profile", "finance", "shareholder", "dividend",
                    "consensus", "score", "news", "notice", "macro_term_spread",
                    "macro_premium", "macro_yield")
    }
    for key in ("get_stock_data", "get_fundamentals", "get_income_statement",
                "get_balance_sheet", "get_cashflow"):
        all_channels[key] = "Error" not in raw_vendor.get(key, "")
    n_ok = sum(1 for v in all_channels.values() if v)
    n_total = len(all_channels)
    bad_channels = [k for k, v in all_channels.items() if not v]
    bad_str = ", ".join(bad_channels) if bad_channels else "无"
    return all_channels, n_ok, n_total, bad_str


def build_stock_evidence_json(ticker: str, date: str, stock_name: str, wcode: str,
                              quote: dict, technical: dict, chip: dict, fund_flow: dict,
                              all_channels: dict, n_ok: int, n_total: int,
                              price_stats: dict) -> dict:
    """组装 A 股个股证据 JSON（纯函数）。"""
    return {
        "ticker": ticker,
        "as_of": date,
        "type": "A_SHARE_STOCK",
        "name": stock_name,
        "wcode": wcode,
        "price_stats": {
            **price_stats,
            "turnover_rate": fnum(quote.get("turnover_rate"), None),
            "total_market_cap": fnum(quote.get("total_market_cap"), None),
            "circulating_market_cap": fnum(quote.get("circulating_market_cap"), None),
        },
        "technicals": {
            "close": price_stats["latest_close"],
            "ma_5": fnum(technical.get("MA_5")),
            "ma_10": fnum(technical.get("MA_10")),
            "ma_20": fnum(technical.get("MA_20")),
            "ma_60": fnum(technical.get("MA_60")),
            "ma_120": fnum(technical.get("MA_120")),
            "ma_250": fnum(technical.get("MA_250")),
            "boll_upper": fnum(technical.get("BOLL_UPPER")),
            "boll_mid": fnum(technical.get("BOLL_MID")),
            "boll_lower": fnum(technical.get("BOLL_LOWER")),
            "kdj_k": fnum(technical.get("KDJ_K")),
            "kdj_d": fnum(technical.get("KDJ_D")),
            "kdj_j": fnum(technical.get("KDJ_J")),
            "macd_dif": fnum(technical.get("DIF")),
            "macd_dea": fnum(technical.get("DEA")),
            "macd_bar": fnum(technical.get("MACD")),
            "rsi_6": fnum(technical.get("RSI_6")),
            "rsi_12": fnum(technical.get("RSI_12")),
            "rsi_24": fnum(technical.get("RSI_24")),
        },
        "valuation": {
            "pe_ttm": fnum(quote.get("pe_ratio"), None),
            "pe_fwd": fnum(quote.get("pe_fwd"), None),
            "pb": fnum(quote.get("pb_ratio"), None),
            "dividend_yield_ttm": fnum(quote.get("dividend_ratio_ttm"), None),
        },
        "chip": {
            "chip_avg_cost": fnum(chip.get("chipAvgCost"), None),
            "chip_profit_rate": fnum(chip.get("chipProfitRate"), None),
            "chip_concentration_70": fnum(chip.get("chipConcentration70"), None),
            "chip_concentration_90": fnum(chip.get("chipConcentration90"), None),
        },
        "fund_flow": {
            "main_net_flow_today": fnum(fund_flow.get("MainNetFlow")),
            "main_net_flow_5d": fnum(fund_flow.get("MainNetFlow5D"), None),
            "main_net_flow_20d": fnum(fund_flow.get("MainNetFlow20D"), None),
            "jumbo_net_flow": fnum(fund_flow.get("JumboNetFlow"), None),
            "block_net_flow": fnum(fund_flow.get("BlockNetFlow"), None),
            "retail_net_flow": fnum(fund_flow.get("SmallNetFlow"), None),
        },
        "channel_health": all_channels,
        "channels_ok": n_ok,
        "channels_total": n_total,
    }


def build_stock_gaps_record(ticker: str, date: str, extra_entries: list) -> dict:
    """组装 A 股个股缺口台账（纯函数；结构性缺口 + 本次降级留痕）。"""
    gaps = [
        {
            "label": "option_structure",
            "kw": ["option_structure", "场内期权", "期权维度", "A股个股期权"],
            "cls": "A",
            "decisive": False,
            "blocks": "A股现货市场尚未开放个股场内期权，不影响个股价值评估与多席位投研体系",
            "remedy": "采用宽基ETF期权隐波及本标的历史实现波动率（HV）作为波动率环境代理",
            "fallback": "宽基ETF期权隐波与本标的 HV（口径不同，仅作波动率环境参照）",
        },
        {
            "label": "social:StockTwits",
            "kw": ["StockTwits", "Reddit", "海外社媒"],
            "cls": "A",
            "decisive": False,
            "blocks": "海外社媒对A股本土龙头无直接覆盖，不作为A股散户情绪的定价因子",
            "remedy": "采用东方财富/腾讯证券资讯、筹码集中度及主力资金净流入作为情绪代理",
            "fallback": "国内股民情绪与资金流向代理（口径不同）",
        },
    ]
    gaps.extend(extra_entries)
    return {
        "ticker": ticker,
        "as_of": date,
        "total_gaps": len(gaps),
        "decisive_count": 0,
        "gaps": gaps,
    }


def _write_stock_evidence_md(dec, ticker: str, ctx: dict, intraday_snapshot: str) -> None:
    """渲染并落盘证据包 Markdown（含盘中口径改写与只读清单）。"""
    lines = _render_evidence_md(ctx)
    content_md = _caliber_gate.rewrite_header(
        "\n".join(lines), ticker=ticker, kind="A股个股", dec=dec)
    content_md = _caliber_gate.append_intraday_section(
        content_md, dec=dec, snapshot=intraday_snapshot, anchor="日线、技术指标、筹码")
    # 文件名必须用 requested_date：盘中回退会改 date，用 date 会静默覆盖已封存证据包。
    ev_md_path = EVID_DIR / f"{ticker}_{dec.requested_date}.md"
    ev_md_path.write_text(content_md, encoding="utf-8", newline="\n")
    write_manifest(ev_md_path)   # 只读清单：防角色回改证据包（AGENT_PROTOCOL §6）
    print(f"  ✓ 证据包已写入: {ev_md_path}")


def _write_stock_meta_files(
    ticker: str, dec, date: str, stock_name: str, wcode: str,
    quote: dict, technical: dict, chip: dict, fund_flow: dict,
    all_channels: dict, n_ok: int, n_total: int, price_stats: dict,
    *, no_hithink: bool = False,
) -> None:
    """落盘 A 股个股证据 JSON、缺口台账，并按需触发同花顺 `.ths.md` 补充包。"""
    ev_json_data = build_stock_evidence_json(
        ticker=ticker, date=date, stock_name=stock_name, wcode=wcode,
        quote=quote, technical=technical, chip=chip, fund_flow=fund_flow,
        all_channels=all_channels, n_ok=n_ok, n_total=n_total,
        price_stats=price_stats,
    )
    ev_json_path = EVID_DIR / f"{ticker}_{dec.requested_date}.json"
    ev_json_path.write_text(json.dumps(ev_json_data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    print(f"  ✓ 证据 JSON 已写入: {ev_json_path}")

    gaps_record = build_stock_gaps_record(ticker, date, gap_entries())
    gaps_path = EVID_DIR / f"{ticker}_{dec.requested_date}.gaps.json"
    gaps_path.write_text(json.dumps(gaps_record, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    print(f"  ✓ 缺口台账已写入: {gaps_path}")

    if not no_hithink:
        from wb_analysis.collect_a_hithink import maybe_collect_supplement
        maybe_collect_supplement(ticker, date, requested_date=dec.requested_date, kind="stock", evid_dir=EVID_DIR)


def collect_a_stock(ticker: str, date: str, *, no_hithink: bool = False) -> int:
    wcode = map_wcode(ticker)

    # ★ 2026-10-26：**盘中闸门**（与 collect_a_etf.py 共用 `_caliber_gate`）。
    #   本文件此前存在与 A 股 ETF 侧完全相同的缺陷（硬写「已正常收盘」+ 无闸门），
    #   只是尚未在盘中跑过 —— 属潜伏 bug。逻辑与事故记录见 `_caliber_gate` docstring。
    dec = _caliber_gate.resolve(date, market="A")
    intraday_snapshot = ""
    if dec.is_intraday:
        intraday_snapshot = run_westock(["quote", wcode])
        print(f"  ⚠️⚠️ 盘中闸门：{dec.now_local:%H:%M} CST 尚未收盘，"
              f"指标基准日 {dec.requested_date} → {dec.effective_date}")
    date = dec.effective_date

    print(f"[A股个股采集] {ticker} (westock: {wcode}) 基准日: {date}")

    if not WESTOCK.exists():
        print(f"  ✗ westock 不存在: {WESTOCK}")
        return 1

    # 1. 采集 westock 原始数据（核心通道失败且已配同花顺 Key 时自动灾备补齐）
    raw_westock: dict[str, str] = {}
    for name, cmd in _westock_tasks(wcode, date):
        raw_westock[name] = run_westock(cmd)
        status = "✓" if ok_of(raw_westock[name]) else "✗"
        print(f"  {status} westock:{name:18} {len(raw_westock[name])} 字符")
    if not no_hithink:
        from wb_analysis._hithink import apply_hithink_fallback
        rec = apply_hithink_fallback(raw_westock, ticker, date, kind="stock")
        if rec:
            print(f"  ↻ 同花顺灾备补齐通道: {', '.join(rec)}")

    # 2. 采集 TradingAgents 核心通道 (yfinance)
    raw_vendor, tech_series, commodity_data = _collect_vendor_channels(ticker, date)

    # 3. 解析核心结构体
    quote, technical, chip, fund_flow, kb, bars_lines = _parse_core_tables(raw_westock)

    latest_close = fnum(quote.get("price"), None)
    bars_count = len(kb)
    ret_5d = fnum(quote.get("chg_5d"), None)
    ret_10d = fnum(quote.get("chg_10d"), None)
    ret_20d = fnum(quote.get("chg_20d"), None)
    ret_60d = fnum(quote.get("chg_60d"), None)
    high_52w, low_52w, w52_note = _resolve_52w_extrema(quote, kb)
    if w52_note:
        print(w52_note)
    stock_name = (quote.get("name") or "").strip() or ticker
    # 缺失时留 None（不再 `or 0` 伪装成 0 股）——JSON 写 null、Markdown 显式「（未取到）」。
    # 近 20 日均量由 K 线末 20 根复算（2026-12-26：此前误把当日 volume 当归一化基准）。
    avg_vol_20d = _avg_vol_20d_from_kline(kb)

    # 4. 通道健康度评估
    all_channels, n_ok, n_total, bad_str = _compute_channel_health(raw_westock, raw_vendor)

    # 5. 生成证据包 Markdown（渲染已抽成纯函数，见 _render_evidence_md）
    _write_stock_evidence_md(dec, ticker, {
        "high_52w": high_52w,
        "low_52w": low_52w,
        "ticker": ticker,
        "date": date,
        # ★ 2026-10-26：盘中回退后，新闻按回退日截断会把 40 条全剔光（上游只回溯到 T−1），
        #   等于静默关掉一条通道。改用请求日截断，并由渲染段显式声明「属前视信息」。
        #   ⚠️ 该修复此前只打在 collect_a_etf.py，本文件漏了 —— 同一缺陷的两个位置必须同时改。
        "news_asof": _caliber_gate.news_asof(dec),
        "wcode": wcode,
        "stock_name": stock_name,
        "n_ok": n_ok,
        "n_total": n_total,
        "bad_str": bad_str,
        "kb": kb,
        "bars_lines": bars_lines,
        "latest_close": latest_close,
        "bars_count": bars_count,
        "ret_5d": ret_5d,
        "ret_10d": ret_10d,
        "ret_20d": ret_20d,
        "ret_60d": ret_60d,
        "avg_vol_20d": avg_vol_20d,
        "tech_series": tech_series,
        "technical": technical,
        "chip": chip,
        "quote": quote,
        "raw_westock": raw_westock,
        "raw_vendor": raw_vendor,
        "fund_flow": fund_flow,
        "commodity_data": commodity_data,
    }, intraday_snapshot)

    # 6–7. 落盘证据 JSON、缺口台账与可选同花顺补充包
    _write_stock_meta_files(
        ticker, dec, date, stock_name, wcode,
        quote, technical, chip, fund_flow,
        all_channels, n_ok, n_total,
        {
            "latest_close": latest_close, "bars": bars_count,
            "ret_5d": ret_5d, "ret_10d": ret_10d, "ret_20d": ret_20d, "ret_60d": ret_60d,
            "high_52w": high_52w, "low_52w": low_52w, "avg_vol_20d": avg_vol_20d,
        },
        no_hithink=no_hithink,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="采集 A 股个股证据包（westock + TradingAgents）")
    ap.add_argument("--ticker", default="601899.SS", help="A 股个股代码（如 601899.SS / sh601899）")
    ap.add_argument("--date", default=None, help="数据基准日 YYYY-MM-DD（默认取北京时间当日）")
    ap.add_argument("--no-hithink", action="store_true",
                    help="跳过同花顺公开 REST 灾备与 .ths.md 补充包（即使已配置 HITHINK_FINANCE_API_KEY）")
    args = ap.parse_args(argv)

    return collect_a_stock(args.ticker, _clock.as_of_date(args.date, _clock.CN_TZ), no_hithink=args.no_hithink)


if __name__ == "__main__":
    sys.exit(main())
