# lifecycle: reusable
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/collect.py
"""免费证据采集器 —— 全程不调用任何 LLM。

复用 ``tradingagents.dataflows.interface.route_to_vendor`` 把 TradingAgents
喂给 12 个智能体的**全部数据通道**独立拉取出来，压成一份结构化证据包。
数据部分零 API 成本，推理部分交给分析层（多智能体 / 顶层模型协同）完成，
从而把原系统里最贵的 LLM 调用段整段省掉。

用法：
    python wb_analysis/collect.py NVDA AMD
    python wb_analysis/collect.py NVDA --lookback 180
    python wb_analysis/collect.py NVDA --no-news

产物：
    wb_analysis/evidence/<TICKER>_<YYYY-MM-DD>.md    证据包（供人/模型阅读）
    wb_analysis/evidence/<TICKER>_<YYYY-MM-DD>.json  通道健康度与关键数值
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
# ★ 2026-10-15：移除模块级 os.chdir(PROJECT_ROOT)，改为在 main() 入口执行，消除 import 副作用

from dotenv import load_dotenv

# 交易所日历的唯一事实源（收盘时刻 / 时区 / 时段标签）。
# ★ 2026-11-12：此前本文件三处各写一份 (tz, 收盘时刻)，与 nan_daily_fix 的那份
#   已经分叉（韩/日/港写成了 15:00）⇒ 收敛到 session_calendar，见该模块 docstring。
from tradingagents.dataflows.session_calendar import session_of
from wb_analysis import _clock
from wb_analysis._fmt import compact_series
from wb_analysis._integrity import write_manifest
from wb_analysis._log import log_gap

load_dotenv(PROJECT_ROOT / ".env")

EV_DIR = PROJECT_ROOT / "wb_analysis" / "evidence"
ANALYSIS_DIR = PROJECT_ROOT / "wb_analysis" / "analysis"

# market_analyst 提示词里列出的有效指标名（stockstats 口径）
TECH_INDICATORS = (
    "close_50_sma",
    "close_200_sma",
    "close_10_ema",
    "macd",
    "macds",
    "macdh",
    "rsi",
    "kdjk",
    "kdjd",
    "kdjj",
    "boll",
    "boll_ub",
    "boll_lb",
    "atr",
    "vwma",
)

# 三大报表要保留的**关键行**（精确行名，按重要性排序）。
# 数据源返回的报表有 50~80 行且行序与重要性无关，必须按此表抽取，
# 否则会像修复前那样把 Total Revenue / Total Assets 全部截掉。详见 _compact_statement。
_STATEMENT_PRIORITY: dict[str, tuple[str, ...]] = {
    "income": (
        "Total Revenue", "Operating Revenue", "Cost Of Revenue", "Gross Profit",
        "Research And Development", "Selling General And Administration",
        "Selling And Marketing Expense", "General And Administrative Expense",
        "Operating Expense", "Operating Income", "Total Operating Income As Reported",
        "Net Non Operating Interest Income Expense", "Interest Expense",
        "Other Income Expense", "Pretax Income", "Tax Provision",
        "Net Income", "Net Income Common Stockholders",
        "Net Income Continuous Operations", "Net Income From Continuing Operation Net Minority Interest",
        "Diluted EPS", "Basic EPS", "Diluted Average Shares", "Basic Average Shares",
        "EBITDA", "EBIT", "Normalized EBITDA", "Reconciled Depreciation",
        "Total Unusual Items", "Tax Rate For Calcs",
    ),
    "balance": (
        "Total Assets", "Current Assets", "Cash And Cash Equivalents",
        "Cash Cash Equivalents And Short Term Investments", "Accounts Receivable",
        "Inventory", "Other Current Assets", "Total Non Current Assets",
        "Net PPE", "Gross PPE", "Construction In Progress",
        "Goodwill", "Goodwill And Other Intangible Assets",
        "Investments And Advances", "Investmentin Financial Assets",
        "Total Liabilities Net Minority Interest", "Current Liabilities",
        "Total Non Current Liabilities Net Minority Interest",
        "Accounts Payable", "Payables And Accrued Expenses",
        "Current Debt And Capital Lease Obligation", "Long Term Debt And Capital Lease Obligation",
        "Long Term Debt", "Total Debt", "Net Debt",
        "Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest",
        "Retained Earnings", "Working Capital", "Tangible Book Value",
        "Share Issued", "Ordinary Shares Number",
    ),
    "cashflow": (
        "Operating Cash Flow", "Cash Flow From Continuing Operating Activities",
        "Capital Expenditure", "Free Cash Flow",
        "Net Income From Continuing Operations", "Depreciation And Amortization",
        "Change In Working Capital", "Stock Based Compensation",
        "Investing Cash Flow", "Financing Cash Flow",
        "Repurchase Of Capital Stock", "Cash Dividends Paid",
        "Issuance Of Debt", "Repayment Of Debt",
        "Changes In Cash", "End Cash Position", "Beginning Cash Position",
    ),
}

# 默认跟踪的宏观指标别名（FRED），缺 FRED_API_KEY 时会整体降级
MACRO_ALIASES = (
    "fed_funds_rate",
    "10y_treasury",
    "cpi",
    "unemployment",
    "vix",
)

# 默认跟踪的预测市场命题（Polymarket，免密钥）
PREDICTION_TOPICS = (
    "Fed rate cut",
    "US recession",
)

_INDICATOR_LOOKBACK = 10

#: 走网络的数据通道的**默认重试次数**（`_safe_call` 的退避 = 1.5×(n+1) 秒）。
#:
#: ★★ 2026-10-11 新增。起因：NFLX 采集时 yfinance **整片 403**，35 通道险些全废。
#: 归因结论（实测，务必别再误判）：
#:   · 本机出网走 v2rayN 代理（**Tun 模式** ⇒ 改 `NO_PROXY`/直连都没用，出口 IP 不变）；
#:   · **代理节点会间歇性抽风**，不是 Yahoo 对 IP 的永久封禁 ——
#:     同一 URL 连打：第 1 次 `HTTP 403`、第 2 次 `HTTP 200`；
#:     `query1/query2/finance.yahoo.com` 首页三者同时 403；
#:     同一时段 Nasdaq 官方端点先 200、几分钟后 `502 Bad Gateway`。
#:   · ⇒ 判据是「**重试能否穿透**」，而不是「换个 UA 或换台主机」。
#: 原实现只给 FRED 传了 `retries=2`，其余 yfinance 通道全 `retries=0` ——
#: **一次抖动就静默丢掉一个通道**，整包从 35/35 掉成 N/35，
#: 而汇总只写「非全绿通道: get_stock_data=fail」，看起来像上游真缺数据（假缺口）。
#: ⇒ 凡走网络的通道一律给足重试；这是**单一口径**，不要再在调用点各写各的数字。
_NET_RETRIES: int = 3

# 通道「优雅降级」时写进证据包的占位串（大小写不敏感匹配）。
# 被 ``_safe_call`` 用于把「返回了占位串的通道」判为 unavailable 而非 ok —— 见其文档。
_PLACEHOLDER_MARKERS = (
    "<stocktwits unavailable",
    "<reddit unavailable",
    "<unavailable",
    "this is not an absence of posts",
    # ⚠️ 2026-10-08 新增（GOOG 轮实测）：**「内容为空」也是失败**。
    #    新闻通道按设计不抛异常，拿不到内容时返回人类可读的空态串。
    #    原实现只认占位串前缀 ⇒ `No news found for GOOG` 被记为 **ok**，
    #    健康度照报「32 / 35 成功」，但 §5 实际整节为空。
    #    这与 2026-09-17 修 StockTwits 假绿是**同一类漏洞的不同面**：
    #    那次是「失败返回占位串」，这次是「失败返回自然语言空态」。
    #    ⚠️ 匹配串必须**足够长**以避免误伤真数据（例如真有标题含 "no global news"）。
    "no news found for",
    "no global news found",
    # ⚠️ 2026-11-05 新增（NVDA 轮实测）：**社媒的「窗口内无消息」空态串也是失败**。
    #    `fetch_stocktwits_messages` / `fetch_reddit_posts` 都按设计返回人类可读的空态串：
    #      · `<no StockTwits messages for $NVDA within 2026-10-28..2026-11-04 ...>`
    #      · `r/stocks: <no posts found mentioning NVDA in the past 7 days>`
    #    这两串既非空、也不含上面任何标记 ⇒ 通道被记 **ok**。
    #    实测后果：NVDA 轮 `social:StockTwits` 报 ok，而 §7 只有一行「无消息」，
    #    情绪分析师若照信通道状态，会把「没采到样本」当成「情绪中性」。
    #    这是「失败被包装成人类可读字符串」的**第四个面**（前三个：占位串 / 空态串 / 文本化异常）。
    #    ⚠️ 匹配串保持足够长：`no posts found mentioning` 不会误伤正常帖子正文。
    "no stocktwits messages",
    "no posts found mentioning",
    # ⚠️ 2026-11-20 新增（NVDA 轮实测）：Reddit 被源站反爬全面封锁（官方 RSS 对
    #    任意 UA 均返回 266 字节空 feed、JSON API 403、公共镜像全 WAF），改用
    #    Hacker News（Algolia 官方免费搜索）作**独立第二社媒源**。它的空态/失败
    #    串同样必须判 unavailable —— 「没采到」不等于「情绪中性」。
    "no hacker news posts",
    "<hackernews unavailable",
)
# 注意：正文回填后宏观新闻可能个别条目仍只有标题，这不影响该通道判 ok ——
# 只要**至少有一条**内容，就该算成功。故这里只匹配「整段为空」的空态串。

#: 以「文本化异常」**开头**的通道返回（★ 2026-11-02 新增，NDX/NVDA 两轮实测）。
#:
#: 为什么必须单独一套**前缀**判据：`tradingagents/dataflows` 里有 7 处在 `except`
#: 分支 `return f"Error retrieving ..."` / `return f"Error fetching ..."`，
#: stockstats 指标路径另有 4 处 `return f"Error: ..."`。这些返回**既不抛异常、
#: 也不含 `_PLACEHOLDER_MARKERS` 里的任何占位串** ⇒ 原 `_safe_call` 一律记 `ok`：
#: 健康度照报全绿，而证据包里躺着
#: `Error retrieving income statement for NVDA: ConnectionError(...)`。
#:
#: 这是同一类漏洞的**第三个面**（前两个面都已修）：
#:   · 2026-09-17 —— StockTwits 失败返回 `<stocktwits unavailable: ...>` 占位串；
#:   · 2026-10-08 —— 新闻通道失败返回 `No news found for X` 自然语言空态；
#:   · 2026-11-02 —— dataflows 失败返回 `Error retrieving ...` 文本化异常。
#: 共同点：**失败被包装成人类可读的字符串**，而调用方只看「有没有抛错」。
#:
#: 为什么用 `startswith` 而不是子串：这些签名出现在**整段返回的开头**；
#: 若按子串匹配，会误伤正文里恰好写到 "error retrieving" 的新闻或研报段落。
_ERROR_PREFIXES: tuple[str, ...] = (
    "error retrieving",
    "error fetching",
    "error:",
)


def _get_router():
    """延迟导入，避免无关调用时的加载开销与循环导入。"""
    from tradingagents.dataflows.interface import route_to_vendor

    return route_to_vendor


def _compact_series(raw: object, keep: int = 5, *, ticker: str = "") -> str:
    """压成「最近 keep 个有效值」并剔除未收盘 bar。

    实现与口径已收敛到 `wb_analysis/_fmt.compact_series`（唯一定义源）——
    那里保留了「顺序陷阱」与「未收盘 bar」两段完整事故记录，勿在此处再写一份。
    若传入非美股标的（如 .KS/.KQ/.T/.HK 等），自动切换至该交易所时区与收盘时间。
    """
    tz = _clock.MARKET_TZ
    close_hour = 16.0
    tz_label = "美东"
    sess = session_of(ticker)
    if sess.key != "US":
        tz, close_hour, tz_label = sess.tz, sess.close_hour, sess.label

    return compact_series(raw, keep, tz=tz, close_hour=close_hour, tz_label=tz_label)




def _indicator_health(status: str, compact: str) -> str:
    """指标通道健康度：正文非空、但**一行有效数据都没有** ⇒ 降级 `unavailable`。

    为什么需要（2026-10-23 实测）：`_safe_call` 只判断「有没有抛错 / 是不是占位串」，
    而指标通道可能返回一大段正文（含标题与指标说明），其中数值行全为 N/A —— 典型是
    bulk 计算瞬时失败后静默降级到 per-day（每天窗口太短，SMA-50 算不出来）。
    实测 `GOOG_2026-10-23`：`close_50_sma` 整段 `(无有效值)`，而 health 仍记 ok、
    健康度照报 36/36 ⇒ 下游会把「缺指标」读成「指标中性」（铁律 3 假绿）。

    `(无数据)` 与 `(无有效值)` 是 `_compact_series` 的两个空态标记，语义都是「没有可用数值」。
    """
    if status == "ok" and compact in ("(无有效值)", "(无数据)"):
        return "unavailable"
    return status


def _compact_statement(raw: object, key: str, max_rows: int | None = 34) -> str:
    """保留报表表头 + **关键行**（按重要度排序），而不是盲截前 N 行。

    ⚠️ **盲截是个严重的坑（2026-09-16 定位并修复）**

    ``get_income_statement`` / ``get_balance_sheet`` / ``get_cashflow`` 返回的是 CSV，
    **行序由数据源决定，与重要性无关**。原实现 ``splitlines()[:22]`` 恰好把最关键的
    条目全部切掉。实测 GOOG（2026-09-16）：

    | 报表 | 总行数 | 关键行所在位置 | 原实现是否保留 |
    |---|---|---|---|
    | 利润表 | 51 | **Total Revenue 在第 50 行**、Gross Profit 第 48、Operating Income 第 41、Diluted EPS 第 24 | ❌ 全部丢失 |
    | 资产负债表 | 79 | **Total Assets 在第 48 行**、Current Assets 第 69 | ❌ 全部丢失 |
    | 现金流量表 | — | Operating Cash Flow / Capex 同样靠后 | ❌ 部分丢失 |

    ⇒ 基本面分析师拿到的是一份**没有营收、没有毛利、没有营业利润、没有总资产**的
    「三大报表」。现改为按预设优先级精确抽取关键行；命中不足时用原顺序补齐。
    传入 ``max_rows=None``（或 ``<= 0``）时**保留全部报表行**（优先行置顶、其余全量附后）。

    说明：本函数按行名**精确匹配**（非前缀），因为报表里存在
    ``Total Debt`` 与 ``Total Debt And Capital Lease Obligation`` 这类高度相似的条目。
    """
    if not raw:
        return "(无数据)"
    lines = [ln.rstrip("\n") for ln in str(raw).splitlines()]
    if not lines:
        return "(无数据)"

    want = _STATEMENT_PRIORITY.get(key, ())
    # 前 4 行是「标题 / 取数时间 / 空行 / 期间表头」，必须原样保留
    preamble: list[str] = []
    body: list[str] = []
    for ln in lines:
        if not body and (ln.startswith("#") or not ln.strip() or ln.lstrip().startswith(",")):
            preamble.append(ln)
        else:
            body.append(ln)
    if not preamble and body:  # 报文格式变化时的兜底
        preamble, body = body[:1], body[1:]

    by_name = {ln.split(",", 1)[0].strip(): ln for ln in body}
    picked = [by_name[n] for n in want if n in by_name]
    truncated = 0
    if max_rows is None or max_rows <= 0:
        picked_names = {n for n in want if n in by_name}
        rest = [ln for ln in body if ln.split(",", 1)[0].strip() not in picked_names]
        picked = picked + rest
    elif len(picked) < 8:  # 优先级表未命中（数据源改名）→ 退回原顺序
        if len(body) > max_rows:
            truncated = len(body) - max_rows
        picked = body[:max_rows]
    else:
        if len(picked) > max_rows:
            truncated = len(picked) - max_rows
        picked = picked[:max_rows]

    out = "\n".join(preamble + picked)
    # ★ 2026-10-08：截断**必须在输出内声明**（同类事故见 `_derive_stock.py` 内部人一节 ——
    #   那里静默只打印前 22 行，被当成完整事实，导致内部人笔数写错 22 倍）。
    #   不加这行 ⇒ 下游无法区分「报表就这么短」与「被我们切短了」。
    if truncated:
        out += f"\n# ... [TRUNCATED: 本节另有 {truncated} 行未显示；完整报表见证据包原始返回]"
    return out


def _fundamentals_sanity(text: object) -> str:
    """对 §3 基本面快照做内部一致性校验，返回告警块（无问题时返回 ""）。

    实测（GOOG，2026-09-16）快照存在两类会直接误导分析的问题：

    ① **派生比率互相矛盾**（不同口径混在一起）
       - 净利率 54.771% × 营收 445.866B ⇒ 净利 **244.1B**
       - ROE 48.676% × 股东权益 415.265B ⇒ 净利 **202.1B**
       - 而年度利润表的 2025 财年净利是 **132.17B**（另一口径）
       三个数字对不上，说明快照混合了 TTM / 财年 / 不同分母，**不可交叉引用**。

    ② **单位陷阱**：``Debt to Equity = 18.859`` 显然是**百分数**（即 18.859%），
       若按「倍」引用会得出「负债是权益的 18.9 倍」这种荒谬结论。

    ③ **币种不一致**（2026-10-15 新增）：外国发行人 ADR 的 ``currency``（价格/市值口径）
       与 ``financialCurrency``（财报口径）可能不同（实测 SKHY：USD vs KRW）
       ⇒ 快照把两套币种混算，产出「净利率 85.6%」这类荒谬值。
       此时**跨币种倍数（PE 系列）与绝对金额不可用**，但**纯比率仍可用**。

    本函数把这三类问题显式写进证据包，避免分析角色把无法对账的数字当事实用。
    """
    if not text:
        return ""

    def num(label: str):
        m = re.search(rf"^{re.escape(label)}:\s*([-\d.]+)", str(text), re.M)
        return float(m.group(1)) if m else None

    def txt(label: str):
        m = re.search(rf"^{re.escape(label)}:\s*(\S+)", str(text), re.M)
        return m.group(1) if m else None

    rev = num("Revenue (TTM)")
    net_margin, roe = num("Profit Margin"), num("Return on Equity")
    mcap, pb = num("Market Cap"), num("Price to Book")
    pe, fpe = num("PE Ratio (TTM)"), num("Forward PE")
    eps, feps = num("EPS (TTM)"), num("Forward EPS")
    de = num("Debt to Equity")
    cur, fin_cur = txt("Currency"), txt("Financial Currency")

    warns: list[str] = []

    # ★★★ 2026-10-15 新增：币种一致性（外国发行人 ADR 的静默失真）。
    #   实测 SKHY（SK 海力士美股 ADR）：`currency=USD` 而 `financialCurrency=KRW`
    #   ⇒ 快照把美元价格/市值与韩元财报**混算**，产出「净利率 85.6%」「Forward EPS 34.48」
    #   这类荒谬值；而既有的「净利多口径不一致」只报「差距 100%」，**不点出根因**。
    #   这是铁律 3 的典型静默失败：字段外观正常、不触发任何缺失检查。
    if cur and fin_cur and cur.strip().upper() != fin_cur.strip().upper():
        warns.append(
            f"- **⚠️ 币种不一致（关键，优先于本块其它条目）**：快照的**价格 / 市值口径为 {cur}**，"
            f"而**财务报表口径为 {fin_cur}** ⇒ 快照把两套币种混算。\n"
            f"  · **不可用**：一切**跨币种推出的倍数与每股指标** —— `PE Ratio (TTM)` / `Forward PE` / "
            f"`PEG Ratio` / `EPS (TTM)` / `Forward EPS` / `Price to Book` / `Book Value`；\n"
            f"  · **不可用**：带币种的**绝对金额**（`Market Cap` / `Revenue (TTM)` / `Net Income` / "
            f"`Free Cash Flow` / `EBITDA` / `Gross Profit`）—— 它们与 {cur} 计价的价格不同币种；\n"
            f"  · **仍可用**：**纯比率**（`Profit Margin` / `Operating Margin` / `Return on Equity` / "
            f"`Return on Assets` / `Current Ratio`）—— 分子分母同币种，比值与币种无关。\n"
            f"  ⇒ 估值倍数请**改用 §4 财务报表口径自行复算**（或先做汇率换算再计算），"
            f"**禁止直接引用快照的 PE 系列**。"
        )

    # 用 市值/PB 反推**总**账面价值。
    # ⚠️ 不能用快照里的 `Book Value`——那是**每股**账面价值（GOOG 为 50.896 美元/股），
    # 拿去乘 ROE 会得到 0 量级的荒谬结果。
    equity_pb = (mcap / pb) if (mcap and pb) else None
    ni_margin = (rev * net_margin) if (rev and net_margin) else None
    ni_roe = (roe * equity_pb) if (roe and equity_pb) else None
    ni_pe = (mcap / pe) if (mcap and pe) else None

    cands = [("净利率×营收", ni_margin), ("ROE×(市值/PB)", ni_roe), ("市值/PE", ni_pe)]
    vals = [(k, v) for k, v in cands if v]
    if len(vals) >= 2:
        lo = min(v for _, v in vals)
        hi = max(v for _, v in vals)
        gap = (hi - lo) / hi * 100
        detail = "；".join(f"{k} = {v / 1e9:.1f}B" for k, v in vals)
        if gap > 15:
            warns.append(
                f"- **净利多口径不一致**：{detail}，最大差距 {gap:.0f}%。"
                "快照混合了不同期与不同分母的比率，**不可交叉引用**；"
                "如需净利，请以 §4.1 利润表的 `Net Income` 为准。"
            )
        else:
            warns.append(f"- 净利口径自洽（{detail}，差距 {gap:.0f}%）。")

    if pe and eps:
        warns.append(
            f"- 隐含股价校验：PE(TTM) {pe} × EPS(TTM) {eps} = {pe * eps:.2f}"
            "（应与 §1 的 latest_close 吻合；偏差大说明快照价格已更新而 EPS 滞后，"
            "引用倍数时须注明口径）。"
        )

    if pe and fpe and eps and feps and fpe > pe and feps < eps:
        warns.append(
            f"- **前瞻 EPS 低于 TTM EPS**（{feps} < {eps}，降幅 "
            f"{(1 - feps / eps) * 100:.1f}%），故 Forward PE {fpe} > PE(TTM) {pe}。"
            "市场预期盈利**下降**——这是一个需要正面解释的事实，不要默认「前瞻更便宜」。"
        )

    if de is not None and abs(de) > 5:
        warns.append(
            f"- **单位陷阱**：Debt to Equity = {de}。该字段是**百分数**"
            f"（即 {de}% ≈ {de / 100:.3f} 倍），按「倍」引用会得到荒谬结论"
            "（实测 GOOG 若按倍引用，会得出「负债是权益的 18.9 倍」）。"
        )

    if not warns:
        return ""
    return "\n【快照口径校验（由采集器自动生成，务必阅读）】\n" + "\n".join(warns) + "\n"


def _compact_macro(raw: object, keep_obs: int = 26, max_chars: int = 2200) -> str:
    """压缩一段 FRED 宏观输出：保留标题/口径说明/最新值，表格只留**最近**的观测。

    ⚠️ **截断方向搞反了（2026-09-16 修复）**：原实现是 ``txt[:700]``——直接切前 700 字符。
    但 FRED 的报文是**升序**（``showing the most recent 40 of 249 observations`` 之后
    从旧到新排列），所以切掉的恰好是**最新的那些观测**，留下的表格在「最新值」上
    与顶部 ``**Latest:**`` 行互相矛盾，而且最后一行常被切成 ``| 2`` 这种残行。

    现改为：完整保留前置说明与 ``**Latest:**`` 行，表格保留表头 + **最近 keep_obs 行**，
    并在超长时明确标注省略了多少行。
    """
    if not raw:
        return "(无数据)"
    lines = [ln.rstrip() for ln in str(raw).splitlines()]
    if not lines:
        return "(无数据)"

    head: list[str] = []          # 标题 / Units / Frequency / Window / Latest
    tbl: list[str] = []           # markdown 表格行
    for ln in lines:
        if ln.strip().startswith("|"):
            tbl.append(ln)
        elif not tbl:
            head.append(ln)

    if not tbl:
        out = "\n".join(lines)
        return out if len(out) <= max_chars else out[:max_chars] + "\n…(已截断)"

    sep_idx = 1 if len(tbl) > 1 and set(tbl[1].replace("|", "").strip()) <= set("-: ") else 0
    header_part, body = tbl[: sep_idx + 1], tbl[sep_idx + 1:]
    kept = body[-keep_obs:]
    omitted = len(body) - len(kept)

    note = f"\n_(本表共 {len(body)} 行，仅显示最近 {len(kept)} 行)" + (
        f"，省略较早的 {omitted} 行_" if omitted else "_"
    )
    out = "\n".join(head).rstrip() + "\n\n" + "\n".join(header_part + kept) + note
    return out if len(out) <= max_chars else out[:max_chars] + "\n…(已截断)"


def _session_in_progress(bar_date: object, canonical: str = "") -> bool:
    """该 bar 所在交易日的**常规时段**是否仍在进行中（在 ⇒ 才需要按未收盘剔除）。

    ★ 2026-09-22 新增，修「量能闸门对指数误伤」：
    yfinance 对 **^NDX 等指数**的**当日 Volume 字段不完整**（实测 2026-09-21 仅
    20 日均量的 **20.5%**，而当日实为完整交易日：1 分钟 bar 覆盖 09:30–15:59 ET、
    OHLC 与 QQQ 代理比值互证成立）。仅凭量比会把一根**已收盘**的 bar 判为未收盘并剔除，
    导致「最新收盘价」缺失、且 §1 与 §2 的口径互相矛盾
    （§2 的技术指标其实**包含**该 bar —— 已用 250 日序列重算 50SMA/200SMA 逐位核对）。

    ⇒ 判据改为「时点」优先：**交易日已过完该交易所常规收盘时点 ⇒ 该 bar 视为已收盘，不剔除**；
    只有在同一交易日的收盘之前，才回退到原有的量能判据。
    若传入非美股代码（.KS/.KQ/.T/.HK 等），按该交易所本地时区判定；解析不出日期时返回 True。
    """
    try:
        d = dt.date.fromisoformat(str(bar_date).strip()[:10])
    except Exception:  # noqa: BLE001
        return True

    sess = session_of(canonical)
    now_m = _clock.now(sess.tz)
    if d > now_m.date():
        return True
    if d < now_m.date():
        return False
    return (now_m.hour, now_m.minute) < sess.close_hm


# ★ 2026-11-12 删：此处原本有个 `_is_session_in_progress()` 兼容壳，用
#   `try: f(bar_date, canonical) except TypeError: f(bar_date)` 兼容测试里
#   `lambda bar_date: ...` 的单参数打桩。那是个**双向**的坏设计：
#   ① 它包住整个调用，函数内部任何真实 TypeError 都会被接住并按「无 canonical」
#      重跑 ⇒ 韩/日/港标的静默回落到美股 16:00 口径，判据错得毫无痕迹；
#   ② 生产代码被测试的偷懒签名反向塑形（测试该改，代码不该迁就）。
#   现统一：调用方一律传 canonical，测试打桩一律 `lambda *a, **kw: ...`。


def _drop_unclosed_bar_if_needed(df, ticker: str) -> tuple[object, str, dict]:
    """按「时点优先」检查并剔除未收盘末根 K 线，返回 (清洗后 df, 说明文本, 元信息字典)。"""
    import pandas as pd

    unclosed_note = ""
    unclosed_info: dict = {}
    # 至少保留 2 根 K 线才能安全剔除末根；不再把 len(df) < 21 当作跳过「时点优先」的理由
    # （2026-12-01 ANT 新股实测：上市仅 8 根 K 线，旧版因 len<21 跳过剔除，导致 §1 含盘中未收盘 bar 而 §2 已剔除）。
    if len(df) < 2:
        return df, unclosed_note, unclosed_info
    try:
        has_vol = "Volume" in df.columns
        has_20d = has_vol and len(df) >= 21
        ratio = float("nan")
        if has_vol:
            vol = pd.to_numeric(df["Volume"], errors="coerce")
            last_vol = float(vol.iloc[-1])
            avg_base = float(vol.iloc[-21:-1].mean()) if has_20d else float(vol.iloc[:-1].mean())
            ratio = (last_vol / avg_base) if avg_base > 0 else float("nan")
        _last_date = df["Date"].iloc[-1] if "Date" in df.columns else df.index[-1]
        if _session_in_progress(_last_date, ticker):
            d0 = df.tail(1).iloc[0]
            unclosed_info = {
                "unclosed_bar_date": str(d0.get("Date", "?")),
                "unclosed_bar_close": round(float(d0["Close"]), 2),
                "unclosed_bar_dropped": True,
                "unclosed_drop_reason": "session_in_progress",
            }
            if not math.isnan(ratio):
                unclosed_info["unclosed_volume_ratio"] = round(ratio * 100, 1)
            _base_lbl = "20 日均量" if has_20d else f"前 {len(df) - 1} 日均量"
            _ratio_txt = (
                f"，量为{_base_lbl}的 {ratio * 100:.1f}%"
                if not math.isnan(ratio) else "（该通道无有效成交量字段）"
            )
            unclosed_note = (
                f"⚠ 已剔除未收盘 bar：{d0.get('Date', '?')} "
                f"(瞬时价 {float(d0['Close']):.2f}{_ratio_txt})。\n"
                "   判据：**时点优先** —— 该 bar 所属交易日尚未走完美东 16:00，\n"
                "   它在定义上就不是一个完整交易日的观测，故**无论量比多高**都剔除。\n"
                "   （2026-09-30 事故：盘中 13:32 量比已达 60.3%，旧判据因而漏剔。）\n"
                "   本证据包的价格与技术指标均基于**已收盘** bar。\n"
            )
            df = df.iloc[:-1]
        elif has_20d and not math.isnan(ratio) and ratio < 0.60:
            unclosed_note = (
                f"ℹ️ 末根 bar {_last_date} 的量为 20 日均量的 {ratio * 100:.1f}%，"
                "但其交易日已过完美东 16:00 ⇒ 判为**已收盘**，不剔除。\n"
                "   量比偏低属该通道当日 volume 字段不完整（指数尤甚），"
                "OHLC 需另用 1 分钟 bar / ETF 代理比值核验。\n"
            )
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.unclosed_bar_volume_ratio", exc)
    return df, unclosed_note, unclosed_info


def _compute_hv_stats(close_series) -> dict:
    """计算 20/60 日年化历史波动率及 HV20 在过去 1 年内的历史分位。"""
    import numpy as np

    clean = close_series.dropna()
    clean = clean[clean > 0]
    if len(clean) < 21:
        return {}
    log_ret = np.log(clean / clean.shift(1)).dropna()
    hv20 = (log_ret.rolling(20).std(ddof=1) * math.sqrt(252) * 100.0).dropna()
    if hv20.empty:
        return {}
    cur20 = float(hv20.iloc[-1])
    out: dict = {"hv_20d": round(cur20, 2)}
    hv60 = (log_ret.rolling(60).std(ddof=1) * math.sqrt(252) * 100.0).dropna()
    if not hv60.empty:
        out["hv_60d"] = round(float(hv60.iloc[-1]), 2)
    win = [float(v) for v in hv20.tail(252) if not math.isnan(float(v))]
    if len(win) >= 20:
        out["hv_20d_pct_1y"] = round(sum(1 for v in win if v <= cur20) / len(win) * 100.0, 1)
        out["hv_20d_min_1y"] = round(min(win), 2)
        out["hv_20d_max_1y"] = round(max(win), 2)
    return out


def _price_summary(csv_text: object, ticker: str = "") -> tuple[str, dict]:
    """把 OHLCV CSV 压成「关键统计 + 最近 20 根 K 线」，并回传结构化统计。"""
    import pandas as pd

    if not csv_text:
        return "(无数据)", {}
    text = str(csv_text)
    if text.startswith("DATA_UNAVAILABLE") or text.startswith("Error"):
        return text, {}

    try:
        df = pd.read_csv(io.StringIO(text), comment="#")
    except Exception as exc:  # noqa: BLE001
        return f"(行情解析失败: {exc})", {}

    if df.empty or "Close" not in df.columns:
        return "(行情为空)", {}

    df = df.dropna(subset=["Close"])
    if df.empty:
        return "(行情无有效收盘价)", {}

    df, unclosed_note, unclosed_info = _drop_unclosed_bar_if_needed(df, ticker)

    close = df["Close"]
    last = float(close.iloc[-1])
    stats: dict = {"latest_close": round(last, 2), "bars": int(len(df))}
    _last_d = df["Date"].iloc[-1] if "Date" in df.columns else df.index[-1]
    stats["last_bar_date"] = str(_last_d)[:10]
    stats.update(unclosed_info)

    for label, n in (("ret_5d", 5), ("ret_20d", 20), ("ret_60d", 60), ("ret_120d", 120)):
        if len(close) > n:
            stats[label] = round((last / float(close.iloc[-1 - n]) - 1) * 100, 2)

    if len(close) >= 200:
        stats["high_52w"] = round(float(df["High"].tail(252).max()), 2)
        stats["low_52w"] = round(float(df["Low"].tail(252).min()), 2)
    if "Volume" in df.columns:
        stats["avg_vol_20d"] = int(df["Volume"].tail(20).mean())
    stats.update(_compute_hv_stats(close))

    cols = [c for c in ("Date", "Open", "High", "Low", "Close", "Volume") if c in df.columns]
    recent = df[cols].tail(20).to_string(index=False)

    lines = ["关键统计:"]
    for k, v in stats.items():
        lines.append(f"  - {k}: {v}")
    lines.append("")
    if unclosed_note:
        lines.append(unclosed_note.rstrip())
        lines.append("")
    lines.append("最近 20 根 K 线:")
    lines.append(recent)
    if unclosed_note:
        lines.append("")
        lines.append("注：上表为已收盘 bar。当日未收盘 bar 已按**时点优先**判据剔除"
                     "（所属交易日未走完美东 16:00 ⇒ 无论量比多少都剔除；"
                     "2026-09-30 起取代旧的「量 < 20 日均量 60%」判据，"
                     "后者在盘中晚段量比升破 60% 时会漏剔）。")
    return "\n".join(lines), stats


def _fetch_us_live_extended_quote(ticker: str, now_et: dt.datetime, closes: dict[dt.date, float]) -> dict | None:
    """读取美股盘前 (`04:00–09:30 ET`) 或隔夜夜盘 (`20:00–04:00 ET`) 实时盘口价。

    yfinance 的 `1m` (`prepost=True`) 只包含 `04:00–20:00 ET` 且刚开盘前常有数分钟滞后，
    完全不含 `20:00–04:00 ET` 隔夜夜盘（BOATS）。此处用 Yahoo `v8/finance/chart` meta 的
    实时 `fulldayPrice`（及正式盘前 `info.preMarketPrice`）补齐，零新增依赖。
    """
    if session_of(ticker).key != "US":
        return None
    wd, t = now_et.weekday(), now_et.time()
    is_pre = wd < 5 and dt.time(4, 0) <= t < dt.time(9, 30)
    is_overnight = (wd < 5 and t < dt.time(4, 0)) or (wd in (0, 1, 2, 3, 6) and t >= dt.time(20, 0))
    if not (is_pre or is_overnight):
        return None

    import json
    import urllib.parse
    import urllib.request

    et = _clock.MARKET_TZ
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
        "?interval=1m&range=1d&includePrePost=true"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            meta = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]["meta"]
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        log_gap("collect.extended_hours_live_quote", exc)
        return None

    if meta.get("exchangeTimezoneName") != "America/New_York":
        return None
    live_px = meta.get("preMarketPrice") if is_pre else None
    if live_px is None:
        live_px = meta.get("fulldayPrice")
    reg_px = meta.get("regularMarketPrice")
    if live_px is None or float(live_px) <= 0:
        return None
    live_f = float(live_px)
    if reg_px is not None and abs(live_f - float(reg_px)) <= 1e-4 and is_overnight:
        return None

    reg_start_ts = meta.get("currentTradingPeriod", {}).get("regular", {}).get("start")
    target_day = now_et.date()
    if reg_start_ts:
        target_day = dt.datetime.fromtimestamp(int(reg_start_ts), tz=dt.timezone.utc).astimezone(et).date()
    if t >= dt.time(20, 0) and target_day <= now_et.date():
        target_day = now_et.date() + dt.timedelta(days=1)
        while target_day.weekday() >= 5:
            target_day += dt.timedelta(days=1)

    prev_days = sorted(d for d in closes if d < target_day)
    ref = closes.get(prev_days[-1]) if prev_days else (float(reg_px) if reg_px else None)
    chg = (live_f / ref - 1.0) * 100.0 if ref else None
    return {
        "day": target_day.isoformat(),
        "label": "盘前" if is_pre else "夜盘",
        "open": live_f,
        "high": live_f,
        "low": live_f,
        "last": live_f,
        "volume": 0.0,
        "bars": 0,
        "ref_close": ref,
        "chg_pct": chg,
        "source": "Yahoo fulldayPrice 实时盘口" if is_overnight else "Yahoo 盘前实时盘口",
    }


def _empty_extended_hours_message(has_1m: bool) -> str:
    """区分「1m 取数为空（上游失败/限流）」与「有 1m 数据但确实无扩展时段成交」。

    ★ 2026-12-25：ANT 轮实测把空 DataFrame 误报成「窗口内无盘前/盘后/夜盘成交」，
    稍后重查同标的即可拿到 4,346 根（含盘前 1,645 / 盘后 959）⇒ 空取数不能伪装成
    无成交的事实判断。抛出让 `_retry` 重试，重试耗尽由调用方记 fail。
    """
    if not has_1m:
        raise RuntimeError("1m prepost history 返回空（上游取数失败/限流），无法确认窗口内是否有扩展时段成交")
    return "(不可用: 窗口内无盘前/盘后/夜盘成交)"


def _extended_hours_block(ticker: str, as_of: str) -> tuple[str, dict]:
    """盘前 / 盘后 / 隔夜夜盘（扩展时段）汇总 —— 覆盖 20:00–09:30 与 16:00–20:00 ET。

    ★ 2026-10-21 新增：补 §13 未覆盖的扩展时段价格发现；
    ★ 2026-11-16 升级：接入美股隔夜夜盘 (20:00–04:00 ET / BOATS 口径) 与盘前实时 `fulldayPrice`
      探针，避免亚洲白天采集美股时丢失最新夜盘跳空反应。

    口径（必须声明，写进证据包）：
      - 数据源 = yfinance 1 分钟 bar（`prepost=True`）+ Yahoo `v8/chart` 实时盘口（夜盘/盘前补充）；
      - 夜盘 = 20:00–04:00 ET（参照前一常规收盘）；盘前 = 04:00–09:30 ET（参照前一常规收盘）；
        盘后 = 16:00–20:00 ET（参照当日常规收盘）；
      - **扩展时段流动性低、点差宽，成交价不代表常规时段可成交价** ⇒
        只能作「事件反应 / 情绪 / 开盘跳空」证据，**不得用于止损 / 目标 / 估值锚定**。
    """
    import pandas as pd
    import yfinance as yf

    et = _clock.MARKET_TZ
    now_et = pd.Timestamp.now(tz=et)
    df = yf.Ticker(ticker).history(interval="1m", period="5d", prepost=True)
    has_1m = df is not None and not df.empty
    if has_1m:
        df = df.tz_convert(et)

    # 常规收盘（扩展时段变动的参照）：取日线序列，避免与 1 分钟 bar 的口径混用
    closes: dict[dt.date, float] = {}
    try:
        daily = yf.Ticker(ticker).history(period="10d")
        if daily is not None and not daily.empty:
            # ★ 2026-11-16：与 §1 同源补 NaN。Yahoo 日线聚合在收盘后数小时内
            #   可能整行 NaN（仅 Volume 有值）；不补则 `closes` 缺当日收盘，
            #   夜盘/盘前会把「前一交易日」误取成更早的一天（实测 11-17 夜盘
            #   拿 11-13 的 162.85 当参照，而正确参照是 11-16 的 156.14）。
            try:
                from tradingagents.dataflows.nan_daily_fix import patch_nan_ohlcv
                daily, _nan_notes = patch_nan_ohlcv(daily, ticker, as_of=as_of)
                for _n in _nan_notes:
                    log_gap("collect.extended_hours_nan_patch", _n)
            except Exception as exc:  # noqa: BLE001 — 补不动则退回缺当日参照
                log_gap("collect.extended_hours_nan_patch", exc)
            if getattr(daily.index, "tz", None) is not None:
                daily = daily.tz_convert(et)
            for ts, r in daily.iterrows():
                c = r.get("Close")
                if c is not None and pd.notna(c):
                    closes[ts.date()] = float(c)
    except Exception as exc:  # noqa: BLE001 — 参照收盘取不到不阻断本节
        log_gap("collect.extended_hours_daily_closes", exc)

    rows: list[dict] = []
    if has_1m:
        for day in sorted(set(df.index.date), reverse=True)[:4]:
            g = df[df.index.date == day]
            segs = (
                ("盘前", g[(g.index.time >= dt.time(4, 0)) & (g.index.time < dt.time(9, 30))]),
                ("盘后", g[(g.index.time >= dt.time(16, 0)) & (g.index.time < dt.time(20, 0))]),
            )
            prev_days = sorted(d for d in closes if d < day)
            for label, seg in segs:
                if seg.empty:
                    continue
                o, h, lo, c = (float(seg["Open"].iloc[0]), float(seg["High"].max()),
                               float(seg["Low"].min()), float(seg["Close"].iloc[-1]))
                vol = float(seg["Volume"].sum()) if "Volume" in seg else 0.0
                ref = closes.get(day) if label == "盘后" else (closes.get(prev_days[-1]) if prev_days else None)
                chg = (c / ref - 1.0) * 100.0 if ref else None
                rows.append({"day": day.isoformat(), "label": label, "open": o, "high": h,
                             "low": lo, "last": c, "volume": vol, "bars": int(len(seg)),
                             "ref_close": ref, "chg_pct": chg})

    live_ext = _fetch_us_live_extended_quote(ticker, now_et.to_pydatetime(), closes)
    if live_ext is not None:
        matched = next((r for r in rows if r["day"] == live_ext["day"] and r["label"] == live_ext["label"]), None)
        if matched is not None:
            matched["last"] = live_ext["last"]
            matched["high"] = max(matched["high"], live_ext["last"])
            matched["low"] = min(matched["low"], live_ext["last"])
            if matched["ref_close"]:
                matched["chg_pct"] = (matched["last"] / matched["ref_close"] - 1.0) * 100.0
            matched["source"] = live_ext["source"]
        else:
            rows.insert(0, live_ext)

    if not rows:
        return _empty_extended_hours_message(has_1m), {"sessions": 0}

    lines = [
        f"- 采集时点：{now_et:%Y-%m-%d %H:%M} 美东"
        f"（{'常规交易时段内' if (now_et.weekday() < 5 and dt.time(9, 30) <= now_et.time() < dt.time(16, 0)) else '非交易时段'}）",
        "- 数据源：yfinance **1 分钟 bar**（`prepost=True`）+ Yahoo `v8/chart` 实时盘口（夜盘/盘前补充），美东时区",
        "- 时段定义：**夜盘 = 20:00–04:00 ET**；**盘前 = 04:00–09:30 ET**；**盘后 = 16:00–20:00 ET**（夜盘/盘前参照**前一交易日收盘**，盘后参照**当日常规收盘**）",
        "- ⚠️ **口径限制**：扩展时段流动性低、点差宽，成交价**不代表常规时段可成交价** ⇒ 只作「事件反应 / 情绪」证据，"
        "**不得用于止损 / 目标 / 估值锚定**。",
        "",
        "| 交易日 | 时段 | 开 | 高 | 低 | 末 | 分钟数 | 成交量 | 参照收盘 | 相对变动 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows[:8]:
        chg = f"{r['chg_pct']:+.2f}%" if r["chg_pct"] is not None else "—"
        ref = f"{r['ref_close']:.2f}" if r["ref_close"] else "—"
        lines.append(f"| {r['day']} | {r['label']} | {r['open']:.2f} | {r['high']:.2f} | "
                     f"{r['low']:.2f} | **{r['last']:.2f}** | {r['bars']} | {r['volume']:,.0f} | "
                     f"{ref} | **{chg}** |")
    _SESSION_ORDER = {"夜盘": 0, "盘前": 1, "盘后": 2}
    latest = max(rows, key=lambda r: (r["day"], _SESSION_ORDER.get(r["label"], -1)))
    src_note = f"（来源：{latest['source']}）" if latest.get("source") else ""
    lines += ["", f"**最新扩展时段读数**：{latest['day']} {latest['label']}末价 **{latest['last']:.2f}**"
                  + (f"（相对参照收盘 {latest['ref_close']:.2f} 为 **{latest['chg_pct']:+.2f}%**）"
                     if latest["chg_pct"] is not None else "") + f"{src_note}。"]
    stats_out = {"sessions": len(rows), "latest": latest, "rows": rows[:8],
                 "collected_at_et": f"{now_et:%Y-%m-%d %H:%M}"}
    return "\n".join(lines), stats_out


def _trading_day_lag(daily_index, daily_last: str, sess_date: str) -> int:
    """日线末日 → 实时时段之间的**交易日**数（不是日历天数）。

    2026-11-16 事故：`realtime_lag_days` 直接取 `sess_date - daily_last` 的
    日历日差，于是周五（11-13）→ 周一（11-16）被写成「新 **3 个交易日**」。
    §13 的这句话会被 12 份角色稿直接引用，等于给他们一个错误的滞后量。

    交易日数取「日线原始索引里严格介于两者之间的交易日」+ 终点这一段：
    周末与休市日自然不在索引里，故不会把 11-14/15 算进去；
    若上游漏发某一根日线（Close 为 NaN 被 dropna），原始索引仍保留该日期，
    它依然是实际走过的交易日，仍应计入。
    """
    if not (daily_last and sess_date and sess_date > daily_last):
        return 0
    between: set[str] = set()
    for ix in daily_index or ():
        d = ix.strftime("%Y-%m-%d") if hasattr(ix, "strftime") else str(ix)[:10]
        if daily_last < d < sess_date:
            between.add(d)
    return len(between) + 1


def _resolve_rt_session_date(info: dict, ticker: str, ny) -> str | None:
    try:
        rt = info.get("regularMarketTime")
        if not rt:
            return None
        tk = str(ticker or "").strip().upper()
        target_tz = ny
        if tk:
            sess_rt = session_of(tk)
            if sess_rt.key != "US":
                target_tz = sess_rt.tz
        return dt.datetime.fromtimestamp(int(rt), tz=dt.timezone.utc).astimezone(target_tz).strftime("%Y-%m-%d")
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.regular_market_time", exc)
        return None


def _fetch_daily_and_vol_ratio(t, ticker: str, as_of: str) -> tuple[str | None, float | None, list, float | None]:
    """单次拉取 30d 日线：同时计算未收盘量比与修补后最近已收盘日线，避免重复 15d+30d 请求。"""
    import pandas as pd

    daily_last, daily_close = None, None
    daily_index: list = []
    vol_ratio = None
    try:
        h_raw = t.history(period="30d", interval="1d")
        if len(h_raw) >= 21 and "Volume" in h_raw.columns:
            v = pd.to_numeric(h_raw["Volume"], errors="coerce")
            if v.iloc[-1] == v.iloc[-1]:
                avg20 = float(v.iloc[-21:-1].mean())
                if avg20 > 0:
                    vol_ratio = round(float(v.iloc[-1]) / avg20 * 100, 1)
        h = h_raw.tail(15).copy()
        try:
            from tradingagents.dataflows.nan_daily_fix import patch_nan_ohlcv

            h, _nan_notes = patch_nan_ohlcv(h, ticker, as_of=as_of)
            for _n in _nan_notes:
                log_gap("collect.daily_history_nan_patch", _n)
        except Exception as exc:  # noqa: BLE001
            log_gap("collect.daily_history_nan_patch", exc)
        daily_index = list(h.index)
        h = h.dropna(subset=["Close"])
        if len(h) and _session_in_progress(h.index[-1].strftime("%Y-%m-%d"), ticker):
            h = h.iloc[:-1]
        if len(h):
            daily_last = h.index[-1].strftime("%Y-%m-%d")
            daily_close = round(float(h["Close"].iloc[-1]), 2)
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.daily_history_30d", exc)
    return daily_last, daily_close, daily_index, vol_ratio


def _fetch_intraday_1m(t, ny) -> dict:
    try:
        m = t.history(period="2d", interval="1m")
        if not len(m):
            return {}
        m.index = m.index.tz_convert(ny) if m.index.tz is not None else m.index
        last_day = m.index[-1].strftime("%Y-%m-%d")
        reg = m[m.index.strftime("%Y-%m-%d") == last_day].between_time("09:30", "16:00")
        if not len(reg):
            return {}
        return {
            "session": last_day,
            "n_bars": int(len(reg)),
            "first_ts": reg.index[0].strftime("%H:%M"),
            "last_ts": reg.index[-1].strftime("%H:%M"),
            "open": round(float(reg["Open"].iloc[0]), 2),
            "high": round(float(reg["High"].max()), 2),
            "low": round(float(reg["Low"].min()), 2),
            "last_close": round(float(reg["Close"].iloc[-1]), 2),
            "volume_sum": int(reg["Volume"].sum()),
        }
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.intraday_1m", exc)
        return {}


def _format_realtime_close_md(
    *,
    now_ny,
    ticker: str,
    stats: dict,
    daily_last: str | None,
    daily_close: float | None,
    rt_price,
    rt_price_eff,
    rt_price_src: str,
    prev_close,
    sess_date: str | None,
    intraday: dict,
    vol_ratio: float | None,
) -> str:
    newer = bool(sess_date and daily_last and sess_date > daily_last)
    sess_in_progress = _session_in_progress(sess_date, ticker) if sess_date else False
    rt_kind = "盘中价（**非收盘**）" if sess_in_progress else "收盘"
    in_reg = now_ny.weekday() < 5 and 9.5 <= now_ny.hour + now_ny.minute / 60 < 16
    lines: list[str] = [
        "【本节用途】yfinance 的**日线接口**在当日收盘后数小时内不发布当日 bar"
        "（仅 Volume 有值、OHLC 为 NaN），会被上游数据层剔除。"
        "本节用**实时字段 + 1 分钟 bar** 把「最新交易日」补回来。",
        "",
        f"- 采集时点：{now_ny:%Y-%m-%d %H:%M} 美东（{'常规交易时段内' if in_reg else '非交易时段'}）",
        f"- **日线序列最后一根有效 bar**：{daily_last}　收盘 **{daily_close}**（§1 与 §2 的价格/指标口径**止于此日**）",
    ]
    prev_close_txt = "不可用" if prev_close is None else prev_close
    if stats.get("info_error"):
        lines.append(
            f"- ⚠️ 实时快照接口本次异常：`{stats['info_error']}` ⇒ "
            "`regularMarketPreviousClose` / 日高日低 / 实时成交量不可用；"
            "价格改用 1 分钟 bar 末根降级（若可用），非官方实时字段。"
        )
    if sess_date:
        lines.append(
            f"- 实时字段所属常规交易时段：**{sess_date}**　"
            f"{rt_price_src} = **{rt_price_eff}**　`regularMarketPreviousClose` = {prev_close_txt}"
        )
    else:
        lines.append(
            f"- 实时字段（`regularMarketPrice` / 所属交易时段）：**不可用**"
            f"（本次取数失败）　`regularMarketPreviousClose` = {prev_close_txt}"
        )
    if newer:
        tail = (
            "；且该最新价**不是收盘价，不得用作止损/目标/估值锚点**（铁律 4）。"
            if sess_in_progress else "。"
        )
        lines.append(
            f"- ⇒ **实时时段比日线末日新 {stats['realtime_lag_days']} 个交易日**："
            f"最新价按 **{rt_price_eff}**（{sess_date} {rt_kind}）计，"
            f"相对日线末日 {daily_close} 变化 {(rt_price_eff / daily_close - 1) * 100:+.2f}%。"
            "**两者口径不同，不可混用**：技术指标必须用日线末日，「最新价」用实时字段" + tail
        )
        if rt_price is None:
            lines.append(
                "  - ⚠️ 上述读数由 **1 分钟 bar 末根**降级替代（`regularMarketPrice` 本次取数失败）；"
                "它可作「当日已实现盘中价」引用，但⛔**不是官方实时字段，更不是收盘价**。"
            )
    if intraday:
        lines.append(
            f"- 1 分钟 bar 复核（{intraday['session']}，{intraday['n_bars']} 根，"
            f"{intraday['first_ts']}–{intraday['last_ts']} ET）：开 {intraday['open']} / "
            f"高 {intraday['high']} / 低 {intraday['low']} / 末根收 {intraday['last_close']}，"
            f"分钟级成交量合计 {intraday['volume_sum']:,}"
        )
        if rt_price:
            d = abs(intraday["last_close"] - float(rt_price))
            diff_kind = (
                "实时报价与最后一根分钟 bar 的时点差（当前**未收盘**）"
                if sess_in_progress
                else "收盘集合竞价成交价与最后一根分钟 bar 的正常差异"
            )
            lines.append(f"  - 与 `regularMarketPrice` 的差 = {d:.2f} 美元（{diff_kind}）")
    if vol_ratio is not None:
        if sess_in_progress:
            verdict = (
                f"该 bar **未收盘** —— 其所属交易日 {sess_date} 尚未走完美东 16:00"
                f"（采集时点 {now_ny:%H:%M} ET）。**时点判据优先于量比**，"
                f"故量比 {vol_ratio}% 即使已过 60% 也不改判。"
            )
        elif sess_date is None:
            verdict = (
                "**无法用实时字段交叉确认**（本次实时取数失败）；"
                f"量比 {vol_ratio}% 只说明成交量水平，**不构成收盘判据**"
            )
        elif vol_ratio >= 60:
            verdict = f"该 bar **已收盘**（交易日 {sess_date} 已过美东 16:00；量比 {vol_ratio}% ≥ 60%）"
        else:
            verdict = (
                f"该 bar **已收盘**（交易日 {sess_date} 已过美东 16:00）；"
                f"量比仅 {vol_ratio}% < 60%，属该通道当日 volume 字段不完整（指数尤甚），**不是**未收盘。"
            )
        lines.append(f"- 量能判据（§1 铁律）：最新那根日线 bar 量 ÷ 20 日均量 = **{vol_ratio}%** ⇒ {verdict}")
    lines.append("")
    if newer:
        lines.append(
            "⚠️ **本节不重算技术指标**。§2 的 RSI / MACD / ATR / 布林 / 均线"
            "一律以**日线最后一根有效 bar**为准；实时时段比日线末日新，"
            "故这些指标**尚未反映最新一个交易日**——引用时必须声明该滞后。"
        )
    else:
        lines.append(
            f"✅ **本节与 §1/§2 口径一致**：日线最后一根有效 bar 已包含 {daily_last} 的收盘价，"
            "§2 的技术指标**已反映该交易日**，不存在「实时价 vs 指标末日」的双口径。"
            "`regularMarketPrice` 只用于交叉复核，不得另立一套价格。"
        )
    return "\n".join(lines)


def _realtime_close_block(ticker: str, as_of: str) -> tuple[str, dict]:
    """补充「最新交易日」的收盘快照 —— 解决 yfinance 日线接口的当日滞后。"""
    import yfinance as yf

    stats: dict = {}
    try:
        t = yf.Ticker(ticker)
    except Exception as exc:  # noqa: BLE001
        return f"(不可用: {type(exc).__name__}: {exc})", stats
    info: dict = {}
    info_err: str | None = None
    try:
        info = t.info or {}
    except Exception as exc:  # noqa: BLE001 — info 失败不再整节放弃：继续走 1m bar 降级
        info_err = f"{type(exc).__name__}: {exc}"
        stats["info_error"] = info_err
        log_gap("collect.realtime_close_info", exc)

    ny = _clock.MARKET_TZ
    now_ny = _clock.now()
    sess_date = _resolve_rt_session_date(info, ticker, ny) if info else None
    daily_last, daily_close, daily_index, vol_ratio = _fetch_daily_and_vol_ratio(t, ticker, as_of)
    intraday = _fetch_intraday_1m(t, ny)

    rt_price = info.get("regularMarketPrice")
    prev_close = info.get("regularMarketPreviousClose")
    rt_price_src = "`regularMarketPrice`"
    rt_price_eff = rt_price
    if rt_price_eff is None and intraday.get("last_close") is not None:
        rt_price_eff = intraday["last_close"]
        rt_price_src = "1 分钟 bar 末根（**非收盘价**，`regularMarketPrice` 本次取数失败）"
        if not sess_date:
            sess_date = intraday.get("session")

    stats.update({
        "daily_last_bar": daily_last,
        "daily_last_close": daily_close,
        "realtime_session": sess_date,
        "realtime_price": rt_price,
        "realtime_price_effective": rt_price_eff,
        "realtime_price_source": rt_price_src,
        "realtime_prev_close": prev_close,
        "realtime_day_high": info.get("regularMarketDayHigh"),
        "realtime_day_low": info.get("regularMarketDayLow"),
        "realtime_day_volume": info.get("regularMarketVolume"),
        "realtime_lag_days": (
            None if not (sess_date and daily_last)
            else _trading_day_lag(daily_index, daily_last, sess_date)
        ),
        "intraday": intraday,
        "realtime_vol_ratio_pct": vol_ratio,
    })
    if rt_price_eff is None and info_err:
        return f"(不可用: {info_err})", stats
    md = _format_realtime_close_md(
        now_ny=now_ny,
        ticker=ticker,
        stats=stats,
        daily_last=daily_last,
        daily_close=daily_close,
        rt_price=rt_price,
        rt_price_eff=rt_price_eff,
        rt_price_src=rt_price_src,
        prev_close=prev_close,
        sess_date=sess_date,
        intraday=intraday,
        vol_ratio=vol_ratio,
    )
    return md, stats


def _render_option_header(opts: dict, fresh: dict, grade: str) -> list[str]:
    from wb_analysis.collect_index import _source_label

    lines: list[str] = [
        f"- 标的价（BSM 反解用的 spot）: **{opts.get('spot')}**"
        f"　|　无风险利率: {opts.get('rate_used')}"
        f"　|　股息率: {opts.get('div_yield_used')}",
    ]
    _sc = opts.get("session_close")
    try:
        if _sc and opts.get("spot") and abs(float(opts["spot"]) / float(_sc) - 1.0) > 0.001:
            lines.append(
                f"- ⚠️ **spot 与常规收盘不一致**：期权链报价时点是「上一时段收盘快照」"
                f"（CBOE `last_trade_time`），对齐基准应为该时段**收盘价 {_sc}**；"
                f"上面的 {opts.get('spot')} 取自 CBOE `current_price`（**含扩展时段最后成交**）。"
                f"⇒ ATM 选取与 25Δ 配对以 spot 为基准，但**价格锚定一律用 §1 收盘价 {_sc}**（铁律 4）。"
            )
    except (TypeError, ValueError):
        pass
    lines.append(f"- 扫描范围: **{opts.get('n_expiries_scanned')} / {opts.get('n_expiries_total')}** 个未来到期日（全量，非抽样）")
    lines.append(f"- **IV 数据等级：{grade}**（FULL=ATM+偏斜齐 / SKEW_ONLY=仅偏斜 / ATM_ONLY=仅 ATM / PARTIAL=降级 / NONE=不可用）")
    if fresh.get("min_age_days") is None and fresh.get("source") == "cboe_delayed":
        lines.append(
            f"- **报价新鲜度闸门**：**不适用**（{fresh.get('skipped_reason') or '已切 CBOE 源'}）；"
            "CBOE 延迟报价为**上一时段收盘快照**，按设计不做 yfinance 口径的成交日探测"
        )
    else:
        lines.append(
            f"- **报价新鲜度闸门**：只接受 ``lastTradeDate`` ≤ {opts.get('quote_age_filter_days')} 天的合约；"
            f"本次最新成交距今 **{fresh.get('min_age_days')} 天**，合格样本 **{fresh.get('n_fresh')}** 个"
            f"（扫描到有双边报价的合约 {fresh.get('n_quoted')} 个）"
        )
    lines.append(f"- **采集时点**：{fresh.get('session_note') or '未记录'}")
    _src = (opts.get("source") or "").strip()
    _is_cboe = not _src.startswith("yfinance")
    lines.append(f"- **数据来源：{_source_label(_src)}**")
    lines.append(f"  - {opts.get('source_note') or '（未记录时点说明）'}")
    if _is_cboe:
        lines.append(
            "  - ⚠️ **口径提示**：本源的 `iv`/`delta` 由**交易所模型**给出，"
            "与项目自建 BSM 反解的数值**不可直接比较**"
            "（实测同轮偏斜差异可达数 pp，根因是样本数与 delta 定义）。**本报告全篇统一使用本接口口径。**"
        )
    lines.append(
        "- **IV 算法**：" + (
            "**交易所模型直出（CBOE 官方，无需反解）**。过滤链：双边报价 > 0 → `ask ≥ bid` → 点差 ≤ 30% → 成交日新鲜度合格。"
            if _is_cboe else
            "**自建 Black-Scholes-Merton 反解**（拟合中间价，含股息率），**不使用 yfinance 的 ``impliedVolatility``** —— "
            "后者与报价不自洽。过滤链：双边报价 > 0 → `ask ≥ bid` → 点差 ≤ 30% → **成交日新鲜度合格** → 反解 IV 落在 [2%,120%]。"
        )
    )
    lines.append("- **偏斜主口径 = 25-delta 配对**（put IV(−25Δ) − call IV(+25Δ)）；±10% 距现价为备用口径。**两个口径数值不同，不可混用。**")
    return lines


def _render_option_notes(opts: dict, fresh: dict, grade: str) -> list[str]:
    lines: list[str] = ["**口径说明（必须随结论一并引用）**"]
    if fresh.get("stale"):
        lines.append(
            "- 🚨 **本次期权快照整体陈旧 ⇒ 全部 IV / 偏斜 / P-C 结论不可引用。**\n"
            f"  扫描 {fresh.get('expiries_checked')} 个未来到期日、{fresh.get('n_quoted')} 个有双边报价的合约，"
            f"**最新一笔成交距今仍有 {fresh.get('min_age_days')} 天**，合格（≤{opts.get('quote_age_filter_days')} 天）样本数 = 0。\n"
            "  根因是**采集时点**：期权链只在美东 09:30–16:00 实时刷新，盘前/盘后/休市采集拿到的是上一交易日的残留挂单。"
            "**这是采集时点问题，不是数据源缺陷**（同一标的盘中复测即新鲜）。"
        )
    elif grade == "FULL":
        lines.append("- ✅ **IV / ATM / 25Δ 偏斜全部可用**（put 与 call 两侧都能配到 25-delta 样本）。")
    elif grade == "SKEW_ONLY":
        lines.append("- ⚠️ **可给 25Δ 偏斜，但 ATM 两侧样本不齐** ⇒ ATM IV 不可得，偏斜可用。")
    elif grade == "ATM_ONLY":
        lines.append("- ⚠️ **只有 ATM IV 可用，无法构造偏斜**。")
    elif grade in ("PARTIAL_2SIDE", "PARTIAL"):
        lines.append("- ⚠️ **降级读数：有效报价覆盖不足，无法构造 25Δ 偏斜。**")
    else:
        lines.append(f"- ⛔ **IV 与偏斜本次不可用**：{opts.get('iv_note') or ''}")

    for r in opts.get("by_expiry", []):
        if r.get("pc_volume") is not None:
            lines.append(f"- 📊 **P/C（成交量口径）**：{r['expiry']} = **{r['pc_volume']}**（>1 表示认沽成交占比高于认购）。")
            break
    if opts.get("put_skew_ratio"):
        lines.append(
            f"- 📐 **风险中性偏度替代指标**：OTM put IV ÷ ATM put IV = **{opts['put_skew_ratio']}**（>1 表示虚值 put 贵于平价）。"
            "该比值**不依赖 call 侧样本**，无法配对时是方向性的稳健替代。"
        )
    ts = opts.get("term_structure")
    if ts:
        lines.append(
            f"- 📈 **期限结构**：{ts['near_expiry']}（{ts['near_days']}天）ATM IV {ts['near_atm_iv']} vs "
            f"{ts['far_expiry']}（{ts['far_days']}天） {ts['far_atm_iv']} → **端点**斜率 **{ts['slope_pp']:+}pp**，"
            f"形态为 **{'正向（近低远高）' if ts['contango'] else '倒挂（近高远低）'}**。"
        )
        if ts.get("atm_series"):
            lines.append("  · 逐档 ATM IV：" + " → ".join(f"{s['days']}天 {s['atm_iv']}" for s in ts["atm_series"]))
        if ts.get("hump"):
            h = ts["hump"]
            lines.append(
                f"  ⚠️ **曲线非单调 —— {h['days']} 天处出现驼峰**：ATM IV {h['atm_iv']}，"
                f"同时高出相邻两档 ≥ **{h['excess_pp']}pp**（{h['window_from']} 与 {h['window_to']}）"
                f" ⇒ **事件风险定价集中在 {h['window_from']} ~ {h['window_to']} 窗口内**。"
            )
            lines.append("  ⛔ **不得**仅据端点斜率说「近期未被额外定价」—— 该结论已被驼峰证伪。")
        elif ts["contango"]:
            lines.append("  · 逐档走势与端点斜率一致，未见内部驼峰 ⇒ 可说「近期未被额外定价」。")
        else:
            lines.append("  · 倒挂通常对应**近期事件风险定价**高于长期。")
        sts = ts.get("skew_term_structure")
        if sts:
            lines.append(
                f"- 📐 **25Δ 偏斜全期限横截面分布（共 {sts['n_expiries']} 个到期日）**："
                f"近端 {sts['near_days']}天 {sts['near_skew_pp']:+}pp vs 远端 {sts['far_days']}天 {sts['far_skew_pp']:+}pp｜"
                f"全链中位数 **{sts['median_skew_pp']:+}pp**（区间 {sts['min_skew_pp']:+}pp ~ {sts['max_skew_pp']:+}pp，"
                f"近端处于全期限 **{sts['near_skew_term_pct']}%** 分位）。"
            )
    if opts.get("fallback_note"):
        lines.append(f"- 📌 **回退说明**：{opts['fallback_note']}")
    if opts.get("oi_note"):
        lines.append(f"- ⚠️ **持仓量（OI）口径不可信**：{opts['oi_note']}")
    lines.append(
        "- ℹ️ **跨期对比与波动率分位边界**：免费期权源只提供当期全链截面、不提供多年前的历史每日偏斜序列，"
        "但波动率历史位置请直接引用 `§1` 的 `hv_20d_pct_1y`（1年 HV 分位）与 `§12` 的 `^VIX/^VXN` 1年历史分位，"
        "偏斜位置可引用上方全期限横截面分位；**不得**自行臆测多年前的历史期权偏斜分位。"
    )
    return lines


def _render_option_block(ticker: str, opts: dict) -> str:
    """把 ``fetch_option_structure`` 的结果渲染成证据包章节。"""
    if opts.get("error"):
        return f"(不可用: {opts['error']})"

    grade = opts.get("iv_grade", "NONE")
    fresh = opts.get("freshness") or {}
    lines = _render_option_header(opts, fresh, grade)
    lines.extend(["", "**选中到期日明细**", "```"])
    for r in opts.get("by_expiry", []):
        parts = [f"  {r['expiry']}（{r['days']:>4}天） 有效 C{r['n_quoted_call']:>3}/P{r['n_quoted_put']:>3}  P/C(Vol) {str(r['pc_volume']):>6}"]
        if r["atm_call_iv"] is not None and r["atm_put_iv"] is not None:
            parts.append(f"ATM_C {r['atm_call_iv']:>6}  ATM_P {r['atm_put_iv']:>6}")
        if r["skew_25d_pp"] is not None:
            parts.append(
                f"25Δ偏斜 {r['skew_25d_pp']:>6}pp(put {r['skew_25d_mn']}% / call {r['skew_25d_call_mn']}%, "
                f"区间 {r['skew_25d_band']}, n={r['n_skew_put']}/{r['n_skew_call']})"
            )
        elif r["otm_put_iv"] is not None:
            parts.append(f"单边OTM_PutIV {r['otm_put_iv']:>6}(n={r['n_otm_put']})")
        if r["skew_10pct_pp"] is not None:
            parts.append(f"±10%口径 {r['skew_10pct_pp']:>6}pp")
        lines.append("".join(parts))
    if not opts.get("by_expiry"):
        lines.append("  （无任何到期日有新鲜报价）")
    lines.extend(["```", "", "**全部未来到期日扫描结果（证明「不是没取，是真的没有」）**", "```"])
    for x in opts.get("all_expiry_scan", []):
        lines.append(f"  {x['expiry']}（{x['days']:>4}天） 有效 C{x['n_quoted_call']:>3}/P{x['n_quoted_put']:>3}  等级 {x['grade'] or '—'}")
    lines.extend(["```"])
    from wb_analysis._option_levels import format_oi_walls_markdown  # noqa: PLC0415

    lines.extend(format_oi_walls_markdown(opts.get("oi_walls"), oi_unreliable=bool(opts.get("oi_note"))))
    lines.append("")
    lines.extend(_render_option_notes(opts, fresh, grade))
    return "\n".join(lines)


def _render_vol_proxy_block(vp: dict) -> str:
    """渲染波动率 / 债券代理的日线 OHLC（弥补 FRED 的约一个工作日发布滞后）。"""
    vl: list[str] = []
    for p in vp.get("proxies", []):
        rows = [b for b in p["bars"] if b.get("close") is not None]
        if not rows:
            continue
        vl.append(f"### {p['ticker']}（最近 {len(rows)} 个交易日）")
        vl.append("```")
        vl.append("  日期        开      高      低      收            成交量   日振幅%  收盘距高点%")
        for b in rows:
            rg = (f"{b.get('intraday_range_pct'):>7.2f}"
                  if b.get("intraday_range_pct") is not None else "      -")
            cv = (f"{b.get('close_vs_high_pct'):>11.2f}"
                  if b.get("close_vs_high_pct") is not None else "          -")
            vol = f"{b['volume']:>15,}" if b.get("volume") else f"{'无成交量数据':>15}"
            vl.append(f"  {b['date']}  {b['open']:>7} {b['high']:>7} {b['low']:>7} "
                      f"{b['close']:>7} {vol} {rg} {cv}")
        if p["ticker"] == "^TNX":
            vl.append("")
            vl.append("  （^TNX 单位为百分数的收益率，日振幅另按基点计："
                      + "  ".join(f"{b['date'][5:]}={b.get('range_bp')}bp"
                                  for b in rows if b.get("range_bp") is not None) + "）")
        if p.get("pct_1y") is not None:
            vl.append(
                f"  （1年历史分位：{p['pct_1y']}%，样本 {p['n_1y']} 交易日，"
                f"1年收盘区间 {p['min_1y']} ~ {p['max_1y']}）"
            )
        vl.append("```")
        vl.append("")
    if vp.get("notes"):
        vl.append("**通道说明**：" + "；".join(vp["notes"]))
    return "\n".join(vl) if vl else "(无数据)"


def _retry(fn, *args, retries: int = _NET_RETRIES, delay: float = 1.5):
    """给**不走 `_safe_call` 的网络块**（期权 / 波动率代理 / 实时收盘）同一套退避重试。

    为什么需要第二个重试入口：§11/§12/§13 是直接 `try/except` 调用的
    （它们返回结构化 dict，不是文本，塞不进 `_safe_call` 的「占位串识别」契约）。
    但它们同样走 yfinance，同样会被**代理抖动**打成 403 ——
    若只修 `_safe_call` 路径，这三节仍会在抖动时整段变成 `(不可用: ...)`。

    与 `_safe_call` 保持**同一退避口径**（1.5×(n+1) 秒），避免两处漂移。
    """
    from wb_analysis._net import retry as _net_retry

    return _net_retry(fn, *args, retries=retries, delay=delay, retryable=Exception)


def _safe_call(name: str, fn, *args, retries: int = _NET_RETRIES) -> tuple[str, str]:
    """调用一个数据通道，返回 (状态, 文本)。状态为 ok / unavailable / fail。"""
    from wb_analysis._net import is_retryable

    last: tuple[str, str] = ("fail", "未执行")
    for attempt in range(retries + 1):
        try:
            out = fn(*args)
            text = str(out)
            if text.startswith("DATA_UNAVAILABLE"):
                return "unavailable", text
            low = text.lower()
            if any(marker in low for marker in _PLACEHOLDER_MARKERS):
                return "unavailable", text
            head = low.lstrip()
            if head.startswith(_ERROR_PREFIXES) or not head:
                return "unavailable", text
            return "ok", text
        except Exception as exc:  # noqa: BLE001
            last = "fail", f"{type(exc).__name__}: {exc}"
            if attempt < retries and is_retryable(exc):
                time.sleep(1.5 * (attempt + 1))
            elif not is_retryable(exc):
                break
    return last


_INSIDER_MISSING_MARKERS = (
    "insider_data_missing",
    "no insider transactions reported",
    "error retrieving insider transactions",
)


def _insider_needs_sec_fallback(status: str, text: str) -> bool:
    """yfinance 内部人通道为空/报错/标缺失时，才值得走 SEC Form 4 兜底。"""
    if status != "ok":
        return True
    low = (text or "").lower()
    if not low.strip():
        return True
    return any(marker in low for marker in _INSIDER_MISSING_MARKERS)


def _collect_insider_section(route, ticker: str, as_of: str) -> tuple[str, str]:
    """§8 内部人：yfinance 空表时回退 SEC EDGAR Form 4（实测 ANT 有 5 份 Form 4）。"""
    st, text = _safe_call("get_insider_transactions", route, "get_insider_transactions", ticker)
    if not _insider_needs_sec_fallback(st, text):
        return st, text
    try:
        from wb_analysis._sec_form4 import fetch_form4_csv

        fb_st, fb_text = fetch_form4_csv(ticker, as_of=as_of)
    except Exception as exc:  # noqa: BLE001 — 兜底失败必须保留原 vendor 文本
        log_gap("collect.sec_form4_fallback", exc)
        return st, text
    if fb_st == "ok":
        return "ok", fb_text
    return st, text


def _yahoo_rss_news(ticker: str, limit: int = 15) -> str:
    """Yahoo RSS 头条流（**仅最新约 1 小时**，不是历史窗口）。

    为什么需要它（2026-11-04/05 NVDA 轮实测）：Yahoo 的历史新闻接口整体故障时，
    `get_news` 返回 `Error fetching news for NVDA: *** YAHOO! FINANCE IS CURRENTLY DOWN! ***`，
    §5 只剩一行报错，新闻分析师完全无米下锅。而同一家的 RSS 头条端点仍然可用。

    ⚠️ **口径差异必须写死在返回值里**：RSS 只给「此刻最新」的十几条，
    不是 `start..end` 窗口内的新闻。调用方**必须**把它标成降级替代，
    且**不得**把通道状态改 ok（否则就是拿「1 小时头条」冒充「7 天窗口」）。
    """
    import xml.etree.ElementTree as ET
    from urllib.request import Request, urlopen

    url = ("https://feeds.finance.yahoo.com/rss/2.0/headline"
           f"?s={ticker.upper()}&region=US&lang=en-US")
    req = Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    })
    with urlopen(req, timeout=15) as resp:  # noqa: S310 —— 固定 https 域名，非用户输入
        raw = resp.read()
    items = ET.fromstring(raw).findall(".//item")[:limit]
    if not items:
        raise RuntimeError("RSS 返回 0 条")

    lines = [f"### {it.findtext('title') or '(无标题)'}  "
             f"[{(it.findtext('pubDate') or '').strip()[:25]}]"
             for it in items]
    return "\n".join(lines)


#: Google News 的 `"<TICKER> stock"` 检索会混入大量**期权合约报价页**
#: （"GOOG Dec 2026 262.500 call (GOOG261211C00262500) Stock Price, News, Quote & History"）。
#: 这些不是新闻事件，若放行会让事件驱动类论证建立在报价页标题上 ⇒ 一律丢弃。
_NEWS_TITLE_NOISE = re.compile(
    r"(Stock Price,?\s*News,?\s*Quote|Quote\s*&\s*History|Options?\s+Chain"
    r"|\b\d{2,5}\.\d{2,3}\s+(?:Call|Put)\b)",
    re.IGNORECASE,
)


def _google_news_rss(ticker: str, start: str, end: str, limit: int = 25) -> str:
    """Google News RSS 的**窗口内**个股新闻（`pubDate` 落在 `start..end` 才算）。

    为什么需要它（2026-11-30 GOOG 轮实测）：Yahoo `Ticker().news` 端点整体不可用
    （`*** YAHOO! FINANCE IS CURRENTLY DOWN! ***`，对全 symbol 生效），`Search()` 兜底
    又被本项目否决（语义不专属 + 窗口过滤后为空），于是 §5 只剩「最近 1 小时头条流」，
    新闻分析师拿不到窗口内事件——这是**可以补的缺口**，不该长期挂着。

    与 `_yahoo_rss_news` 的本质区别：本函数**带 `when:Nd` 检索限定 + 本地 `pubDate` 硬过滤**，
    返回的每一条都落在 `start..end` 之内，因此语义上等价于「窗口新闻」，
    可写入 `{ticker}_{date}.news.json` 补救副档让台账降级为口径说明。
    ⚠️ 仍是**替代源**：主通道 `get_news` 的通道状态**不改**（保持 unavailable），
    只在证据包 §5 头部写清「主通道不可用、已用 Google News RSS 窗口补齐」。
    """
    import email.utils
    import xml.etree.ElementTree as ET
    from urllib.parse import quote
    from urllib.request import Request, urlopen

    d0 = dt.date.fromisoformat(start)
    d1 = dt.date.fromisoformat(end)
    span = max(1, min(30, (d1 - d0).days + 1))
    q = quote(f"{ticker.upper()} stock when:{span}d")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    req = Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "application/rss+xml, application/xml, text/xml, */*",
    })
    with urlopen(req, timeout=20) as resp:  # noqa: S310 —— 固定 https 域名，非用户输入
        raw = resp.read()

    kept: list[tuple[dt.date, str]] = []
    seen: set[str] = set()
    for it in ET.fromstring(raw).findall(".//item"):
        title = (it.findtext("title") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        if not title or title in seen or _NEWS_TITLE_NOISE.search(title):
            continue
        try:
            day = email.utils.parsedate_to_datetime(pub).astimezone(dt.timezone.utc).date()
        except (TypeError, ValueError):
            continue  # 无 pubDate 或格式异常 ⇒ 无法证明在窗口内，弃用（不放行）
        if not (d0 <= day <= d1):
            continue
        seen.add(title)
        src = (it.findtext("source") or "").strip()
        kept.append((day, f"### {title}" + (f"（{src}）" if src else "") + f"  [{day.isoformat()}]"))

    if not kept:
        raise RuntimeError(f"Google News RSS 在窗口 {start}~{end} 内 0 条")
    kept.sort(key=lambda x: x[0], reverse=True)
    return "\n".join(line for _d, line in kept[:limit])


def _write_news_remedy(ticker: str, as_of: str, start: str, items: int, primary_status: str) -> Path:
    """落 `{TICKER}_{date}.news.json` 补救副档，让缺口台账把 `get_news` 降级为「口径说明」。

    **只证明「窗口内公司新闻已由替代源补齐」，不证明主通道可用** —— 通道状态仍保持
    `primary_status`（通常 `unavailable`），台账依据 `RULES["get_news"]["remedy_file"]`
    与本文件的存在，把它降级为 resolved 并标 decisive=False。
    """
    path = EV_DIR / f"{ticker.upper()}_{as_of}.news.json"
    payload = {
        "ticker": ticker.upper(),
        "as_of": as_of,
        "status": "verified",
        "primary_channel": "get_news",
        "primary_status": primary_status,
        "substitute_source": "google_news_rss",
        "window": [start, as_of],
        "item_count": items,
        "caliber": "替代源仅提供标题 + 来源 + 日期（无正文摘要）；pubDate 已硬过滤到窗口内",
        "note": ("主通道 `Ticker().news` 端点不可用（全 symbol 生效），改用 Google News RSS "
                 "`when:Nd` 检索并本地按 pubDate 过滤 ⇒ 语义上等同窗口新闻；"
                 "引用时须标日期，且不得把标题当全文结论。"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")
    return path


def _stocktwits_block(ticker: str, start: str, end: str) -> str:
    """StockTwits cashtag 流（sentiment_analyst 的同款调用）。"""
    from tradingagents.dataflows.stocktwits import fetch_stocktwits_messages

    return fetch_stocktwits_messages(ticker, limit=30, start_date=start, end_date=end)


def _reddit_block(ticker: str, start: str, end: str) -> str:
    """Reddit 相关讨论帖（sentiment_analyst 的同款调用）。"""
    from tradingagents.dataflows.reddit import fetch_reddit_posts

    return fetch_reddit_posts(ticker, start_date=start, end_date=end)


#: Hacker News 搜索 API（Algolia 官方索引，免 key、免 OAuth、无反爬）。
#: 2026-11-20 NVDA 轮定案：Reddit 官方 RSS 对本机出口 IP 及平台独立出口**均**返回
#: 266 字节空 feed（404）、JSON API 403、公共镜像（redlib/teddit/RSSHub/pullpush）全
#: 部 WAF/验证码拦截 ⇒ Reddit 通道已是**结构性的源站封锁**，非采集器 bug、亦非网络抖动。
#: HN 是唯一实测稳定可取的独立"公众讨论"源，故作为 Reddit 的**替代社媒第二源**接入。
_HN_SEARCH = "https://hn.algolia.com/api/v1/search"

#: ticker → HN 讨论中常见的公司名写法。HN 标题多用公司名（"Nvidia"）而非代码
#: （"NVDA"），只用 ticker token 过滤会漏掉标题型关键新闻（实测 NVDA 轮漏掉
#: "Nvidia Chair says board doesn't intend to reinstate Huang"）。此表只覆盖
#: 高频大票，未列出的 ticker 回退为仅匹配代码本身——宁缺毋滥，避免把
#: "Nvidia driver writes to SSD" 以外的无关技术帖也当股票讨论引入。
_HN_NAME_ALIASES: dict[str, tuple[str, ...]] = {
    "NVDA": ("Nvidia",),
    "AAPL": ("Apple",),
    "MSFT": ("Microsoft",),
    "GOOGL": ("Google", "Alphabet"),
    "GOOG": ("Google", "Alphabet"),
    "AMZN": ("Amazon",),
    "META": ("Meta", "Facebook"),
    "TSLA": ("Tesla",),
    "AMD": ("AMD", "Advanced Micro Devices"),
    "AVGO": ("Broadcom",),
    "MU": ("Micron",),
    "INTC": ("Intel",),
    "NFLX": ("Netflix",),
    "ORCL": ("Oracle",),
    "QQQ": ("Nasdaq", "Nasdaq 100", "Invesco"),
    "NDX": ("Nasdaq", "Nasdaq 100"),
    "SPX": ("S&P 500",),
    "PDD": ("PDD Holdings", "Pinduoduo", "Temu"),
    "SPY": ("S&P 500", "SPDR", "S&P 500 ETF"),
    "ANT": ("Anthropic", "Claude"),
    "TSM": ("TSMC", "Taiwan Semiconductor"),
    "WDC": ("Western Digital",),
    "SNDK": ("SanDisk",),
    "SKHY": ("SK Hynix", "Hynix"),
    "SPCX": ("SpaceX",),
    "SOXX": ("iShares Semiconductor", "PHLX Semiconductor"),
    "GLD": ("SPDR Gold", "Gold ETF"),
    "BTC-USD": ("Bitcoin", "BTC"),
    "ETH-USD": ("Ethereum", "ETH"),
    "SOL-USD": ("Solana",),
    "BRK-B": ("Berkshire Hathaway", "Berkshire"),
    "BRK-A": ("Berkshire Hathaway", "Berkshire"),
    "PLTR": ("Palantir",),
    "QCOM": ("Qualcomm",),
    "TXN": ("Texas Instruments",),
    "CRM": ("Salesforce",),
    "ADBE": ("Adobe",),
    "PYPL": ("PayPal",),
    "COIN": ("Coinbase",),
    "SHOP": ("Shopify",),
    "APP": ("AppLovin",),
    "NET": ("Cloudflare",),
    "SNOW": ("Snowflake",),
    "COST": ("Costco",),
    "WMT": ("Walmart",),
    "DIS": ("Disney",),
    "JPM": ("JPMorgan", "JP Morgan"),
    "GS": ("Goldman Sachs",),
    "CRWD": ("CrowdStrike",),
    "PANW": ("Palo Alto Networks",),
    "DDOG": ("Datadog",),
    "MDB": ("MongoDB",),
    "SMCI": ("Supermicro", "Super Micro"),
    "MRVL": ("Marvell",),
    "LRCX": ("Lam Research",),
    "AMAT": ("Applied Materials",),
    "KLAC": ("KLA Corp",),
    "NVO": ("Novo Nordisk",),
    "LLY": ("Eli Lilly",),
    "BABA": ("Alibaba",),
    "JD": ("JD.com",),
    "BIDU": ("Baidu",),
}

#: 裸代码本身在 HN 上**歧义过大**的标的：代码同时是常见英文单词或技术缩写，
#: 裸 token 命中的大量是无关内容。实测：
#: - `PDD` 命中 "Probabilistic De-Duplication"、"Pizza Driven Development"、pdd 日期工具；
#: - `SPY` 命中 "Jensen Huang Spy Story"、"spy balloons"、"Slope Spy"、"Congress Watch" 等
#:   （2026-11-29 轮 8 条命中里仅 1 条真与 ETF 相关）；
#: - `ANT` 命中 "Sydney Fire Ant Infestation"、"Show HN: Ant – A scripting language"
#:   （2026-12-01 Anthropic 轮，漏掉 30 条真实 Anthropic/Claude 热帖）。
#: 这些标的只认 `$CODE` 或公司名/指数名别名，**不认裸代码**——宁可判「无讨论」，
#: 也不把噪声当情绪。
_HN_AMBIGUOUS_SYMBOLS: frozenset[str] = frozenset({
    "PDD", "SPY", "ANT", "COIN", "SHOP", "APP", "NET", "SNOW", "COST",
})

#: HN 讨论几乎只用公司名/指数名/币名而极少直接写证券代码的标的：
#: 检索词改用主别名（`aliases[0]`），避免 Algolia 按代码召回 0 命中。
_HN_QUERY_BY_ALIAS: frozenset[str] = frozenset({
    "QQQ", "NDX", "SPX", "SOXX", "GLD",
    "BTC-USD", "ETH-USD", "SOL-USD", "BRK-B", "BRK-A",
    "TSM", "WDC", "SNDK", "SKHY", "SPCX",
})


def _resolve_hn_query_and_pattern(sym: str) -> tuple[str, re.Pattern[str]]:
    """纯函数：根据规范化大写标的代码返回 `(Algolia 检索词, 标题/评论命中正则)`。"""
    aliases = _HN_NAME_ALIASES.get(sym, ())
    query_term = sym
    if aliases and (sym in _HN_AMBIGUOUS_SYMBOLS or sym in _HN_QUERY_BY_ALIAS):
        query_term = aliases[0]

    if sym in _HN_AMBIGUOUS_SYMBOLS:
        # 歧义标的：只认 `$CODE` 或公司名别名（见 `_HN_AMBIGUOUS_SYMBOLS` 注释）。
        alias_alts = "|".join(re.escape(t) for t in aliases)
        parts = [rf"(?<![A-Za-z0-9])\${re.escape(sym)}(?![A-Za-z0-9])"]
        if alias_alts:
            parts.append(rf"(?<![A-Za-z0-9])(?:{alias_alts})(?![A-Za-z0-9])")
        pat = re.compile("|".join(parts), re.IGNORECASE)
    else:
        terms = (sym,) + aliases
        alts = "|".join(re.escape(t) for t in terms)
        pat = re.compile(rf"(?<![A-Za-z0-9])\$?(?:{alts})(?![A-Za-z0-9])", re.IGNORECASE)
    return query_term, pat


def _hackernews_block(ticker: str, start: str, end: str) -> str:
    """Hacker News 讨论（Reddit 的替代社媒第二源；sentiment 分析用）。

    与 ``_reddit_block`` 同签名的替代通道。用 Algolia 官方只读搜索 API，按 ticker
    过滤近端 story + comment。**口径声明写死在返回值里**：HN 是技术/投资社区，
    与 Reddit 散户板块、StockTwits cashtag 情绪**口径不同、不可混算**，只补"独立
    第二来源"这一层，不改变"情绪置信度上限"的判定逻辑。

    ⚠️ 与 `_safe_call` 的契约：失败或窗口内无命中都返回**占位串**（含
    ``_PLACEHOLDER_MARKERS`` 中的标记），由 ``_safe_call`` 判 ``unavailable``，
    绝不把"没采到"包装成"情绪中性"的空态。
    """
    import json
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen

    sym = ticker.strip().upper()
    query_term, pat = _resolve_hn_query_and_pattern(sym)
    # 近端窗口以 end 为右界、start 为左界（含端点日），转 UTC epoch 供 API 过滤。
    try:
        d0 = dt.datetime.fromisoformat(start).replace(tzinfo=dt.timezone.utc)
        d1 = dt.datetime.fromisoformat(end).replace(tzinfo=dt.timezone.utc) + dt.timedelta(days=1)
        since, until = int(d0.timestamp()), int(d1.timestamp())
    except Exception:  # noqa: BLE001
        since, until = 0, int(dt.datetime.now(dt.timezone.utc).timestamp())

    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def _fetch(tag: str, per_page: int = 30) -> list[dict]:
        qs = urlencode({
            "query": query_term,
            "tags": tag,
            "numericFilters": f"created_at_i>={since},created_at_i<{until}",
            "hitsPerPage": per_page,
        })
        req = Request(
            f"{_HN_SEARCH}?{qs}",
            headers={"User-Agent": ua, "Accept": "application/json"},
        )
        with urlopen(req, timeout=15) as resp:  # noqa: S310 —— 固定 https 域名，非用户输入
            payload = json.loads(resp.read(2 * 1024 * 1024))
        hits = payload.get("hits") or []
        return [h for h in hits if isinstance(h, dict)]

    def _clean(text: str) -> str:
        import html
        import re as _re

        if not text:
            return ""
        text = _re.sub(r"<[^>]+>", " ", text)
        return " ".join(html.unescape(text).split())

    try:
        stories = _fetch("story")
        comments = _fetch("comment")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"hackernews fetch failed: {type(exc).__name__}: {exc}") from exc

    story_hits = [h for h in stories if pat.search(_clean(h.get("title") or ""))]
    comment_hits = [h for h in comments if pat.search(_clean(h.get("comment_text") or ""))]

    if not story_hits and not comment_hits:
        return (
            f"<no Hacker News posts found mentioning {sym} within {start}..{end} "
            f"(Algolia search returned 0 matching items)>"
        )

    lines: list[str] = []
    if story_hits:
        lines.append(f"Stories mentioning {sym}: {len(story_hits)}")
        for h in story_hits[:8]:
            pts = h.get("points")
            nc = h.get("num_comments")
            created = (h.get("created_at") or "")[:10]
            meta = created + (f" · {pts}↑ · {nc}c" if pts is not None else "")
            lines.append(f"  [{meta}] {_clean(h.get('title') or '')[:200]}")
    if comment_hits:
        if lines:
            lines.append("")
        lines.append(f"Comments mentioning {sym}: {len(comment_hits)}")
        for h in comment_hits[:8]:
            created = (h.get("created_at") or "")[:10]
            body = _clean(h.get("comment_text") or "")
            if len(body) > 240:
                body = body[:240] + "…"
            lines.append(f"  [{created}] {body}")

    header = (
        "⚠️ 口径：Hacker News 为技术/投资社区讨论，**非 Reddit 散户板块**，"
        "与 StockTwits cashtag 情绪不可混算；仅作独立第二来源参考。"
    )
    return header + "\n\n" + "\n".join(lines)


def _emit_stub(ticker: str, as_of: str, evidence_md: Path, health: dict) -> Path | None:
    """若尚无分析结果，写一份符合 FRAMEWORK.md 第 4 节契约的骨架 JSON。

    已存在则不覆盖——避免把已完成的深度分析冲掉。骨架里的评级预填 ``Hold``，
    仅仅是为了让下游解析器不报错；真正分析时必须逐项改写。
    """
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    stub_path = ANALYSIS_DIR / f"{ticker}_{as_of}.json"
    if stub_path.exists():
        return None

    missing = [k for k, v in health.items() if v in ("fail", "unavailable", "skipped", "withheld")]
    notes = f"证据包: {evidence_md}\n"
    if missing:
        notes += f"以下通道在本次采集中不可用，分析时须显式声明缺口、不得臆测: {', '.join(missing)}\n"

    stub = {
        "ticker": ticker,
        "as_of": as_of,
        "ratings": {
            "research_manager": "Hold",
            "trader_action": "Hold",
            "portfolio_manager": "Hold",
        },
        "analysts": {"market": "", "sentiment": "", "news": "", "fundamentals": ""},
        "research": {"bull": "", "bear": "", "manager": ""},
        "trading": {"trader": ""},
        "risk": {
            "aggressive": "",
            "conservative": "",
            "neutral": "",
            "portfolio_manager": "",
        },
        "notes": notes,
    }
    stub_path.write_text(json.dumps(stub, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
    return stub_path


def _collect_statements_section(
    route, ticker: str, as_of: str, health: dict[str, str], blocks: list[str],
) -> None:
    """并发拉取年度（4.1–4.3）+ 季度（4.4–4.6）三大完整报表，并附 SEC EDGAR 官方 8-K/10-Q 全文（4.7）。"""
    _stmts = (
        ("利润表（年度）", "get_income_statement", "income", "annual", "get_income_statement"),
        ("资产负债表（年度）", "get_balance_sheet", "balance", "annual", "get_balance_sheet"),
        ("现金流量表（年度）", "get_cashflow", "cashflow", "annual", "get_cashflow"),
        ("利润表（季度）", "get_income_statement", "income", "quarterly", "quarterly_income"),
        ("资产负债表（季度）", "get_balance_sheet", "balance", "quarterly", "quarterly_balance"),
        ("现金流量表（季度）", "get_cashflow", "cashflow", "quarterly", "quarterly_cashflow"),
    )

    def _fetch_stmt(item):
        label, method, key, freq, hkey = item
        st, txt = _safe_call(hkey, route, method, ticker, freq)
        return label, key, hkey, st, txt

    with ThreadPoolExecutor(max_workers=6) as ex:
        stmt_results = list(ex.map(_fetch_stmt, _stmts))

    for idx, (label, key, hkey, st, txt) in enumerate(stmt_results, 1):
        health[hkey] = st
        blocks.append(
            f"## 4.{idx} {label}\n\n```\n{_compact_statement(txt, key, max_rows=None)}\n```"
        )

    try:
        from wb_analysis._sec_filings import collect_sec_filings_block

        sec_md, sec_meta = collect_sec_filings_block(ticker, as_of)
        if sec_meta.get("applicable"):
            health["sec_filings"] = sec_meta.get("status", "ok") if sec_md else "unavailable"
            blocks.append(
                "## 4.7 SEC EDGAR 官方财报与最新业绩公告全文（8-K / 10-Q / 10-K）\n\n" + sec_md
            )
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.sec_filings", exc)
        health["sec_filings"] = "fail"
        blocks.append(
            "## 4.7 SEC EDGAR 官方财报与最新业绩公告全文（8-K / 10-Q / 10-K）\n\n"
            f"(不可用: {type(exc).__name__}: {exc})"
        )


def _collect_indicators_section(route, ticker: str, as_of: str) -> tuple[dict[str, str], str]:
    def _fetch_ind(ind: str):
        st, txt = _safe_call("get_indicators", route, "get_indicators", ticker, ind, as_of, _INDICATOR_LOOKBACK)
        compact = _compact_series(txt, ticker=ticker)
        raw_st = st
        st = _indicator_health(st, compact)
        if raw_st == "ok" and st == "unavailable":
            log_gap(f"collect.indicator_empty:{ind}", f"{ind} 通道返回正文但无有效数据行（已降级 unavailable）")
        return ind, st, compact

    with ThreadPoolExecutor(max_workers=min(len(TECH_INDICATORS), 6)) as ex:
        ind_results = list(ex.map(_fetch_ind, TECH_INDICATORS))

    sec_health: dict[str, str] = {}
    ind_lines: list[str] = []
    for ind, st, compact in ind_results:
        sec_health[f"indicator:{ind}"] = st
        ind_lines.append(f"### {ind}\n```\n{compact}\n```")
    return sec_health, "## 2. 技术指标\n\n" + "\n\n".join(ind_lines)


def _benchmark_rs_lines(ticker: str, stats: dict) -> str:
    """计算标的相对所属市场基准的 5/20 日超额收益（铁律 59：严格对齐 `last_bar_date`）。"""
    last_bar = str(stats.get("last_bar_date") or "").strip()
    if not last_bar or (stats.get("ret_5d") is None and stats.get("ret_20d") is None):
        return ""
    try:
        from wb_analysis._outcome_tracker import resolve_yf_symbol  # noqa: PLC0415

        yf_sym, _, bench = resolve_yf_symbol(ticker)
        if not bench or yf_sym.upper() == bench.upper():
            return ""
        import yfinance as yf  # noqa: PLC0415

        end_d = dt.date.fromisoformat(last_bar)
        start_d = end_d - dt.timedelta(days=50)
        df = yf.download(
            bench,
            start=start_d.isoformat(),
            end=(end_d + dt.timedelta(days=1)).isoformat(),
            progress=False,
            auto_adjust=False,
        )
        if df is None or df.empty:
            log_gap("collect.benchmark_rs", f"基准 {bench} 日线为空")
            return ""
        close_col = df["Close"]
        if hasattr(close_col, "iloc") and getattr(close_col, "ndim", 1) > 1:
            close_col = close_col.iloc[:, 0]
        close_col = close_col.dropna()
        # 严格截断至 <= last_bar（防前视与未收盘 bar 混入）
        close_col = close_col[[str(idx)[:10] <= last_bar for idx in close_col.index]]
        if len(close_col) < 6:
            return ""
        b_last = float(close_col.iloc[-1])
        out_lines = [f"  - bench_symbol: {bench}"]
        if stats.get("ret_5d") is not None and len(close_col) > 5:
            b5 = round((b_last / float(close_col.iloc[-6]) - 1.0) * 100.0, 2)
            rs5 = round(float(stats["ret_5d"]) - b5, 2)
            stats["bench_ret_5d"] = b5
            stats["rs_5d"] = rs5
            out_lines.append(f"  - bench_ret_5d: {b5}")
            out_lines.append(f"  - rs_5d: {rs5}")
        if stats.get("ret_20d") is not None and len(close_col) > 20:
            b20 = round((b_last / float(close_col.iloc[-21]) - 1.0) * 100.0, 2)
            rs20 = round(float(stats["ret_20d"]) - b20, 2)
            stats["bench_ret_20d"] = b20
            stats["rs_20d"] = rs20
            out_lines.append(f"  - bench_ret_20d: {b20}")
            out_lines.append(f"  - rs_20d: {rs20}")
        return "\n".join(out_lines) if len(out_lines) > 1 else ""
    except Exception as exc:  # noqa: BLE001 — 基准相对强弱为增强通道，失败记缺口不阻断主采集
        log_gap("collect.benchmark_rs", exc)
        return ""


def _eps_revisions_block(ticker: str) -> str:
    """拉取卖方一致预期 EPS 趋势与 30 日修正计数（前瞻 Alpha，失败留痕降级）。"""
    try:
        import yfinance as yf  # noqa: PLC0415

        tk = yf.Ticker(ticker)
        rev = getattr(tk, "eps_revisions", None)
        trd = getattr(tk, "eps_trend", None)
        parts: list[str] = []
        net_30: int | None = None
        if rev is not None and not getattr(rev, "empty", True):
            up_col = next((c for c in rev.columns if c.lower() == "uplast30days"), None)
            dn_col = next((c for c in rev.columns if c.lower() == "downlast30days"), None)
            if up_col and dn_col:
                up_sum = int(rev[up_col].fillna(0).sum())
                dn_sum = int(rev[dn_col].fillna(0).sum())
                net_30 = up_sum - dn_sum
                parts.append(f"- eps_rev_up_30d: {up_sum} | eps_rev_down_30d: {dn_sum} | eps_rev_net_30d: {net_30:+d}")
            parts.append("EPS 修正计数（eps_revisions）:\n" + rev.to_string())
        if trd is not None and not getattr(trd, "empty", True):
            parts.append("EPS 一致预期演进（eps_trend）:\n" + trd.to_string())
        if not parts:
            return ""
        return "\n### 3.1 卖方一致预期修正（前瞻 Alpha）\n\n```\n" + "\n\n".join(parts) + "\n```\n"
    except Exception as exc:  # noqa: BLE001 — ETF/指数或网络异常时留痕降级
        log_gap("collect.eps_revisions", exc)
        return ""


def _collect_fundamentals_section(route, ticker: str, as_of: str) -> tuple[dict[str, str], str]:
    st, txt = _safe_call("get_fundamentals", route, "get_fundamentals", ticker, as_of)
    if st == "ok" and re.search(r"withheld|拒答|point-in-time fundamentals", str(txt), re.I):
        st = "withheld"
    sanity = _fundamentals_sanity(txt)
    eps_rev = _eps_revisions_block(ticker)
    block = (
        "## 3. 基本面快照\n\n"
        "> **口径提示**：本表为 yfinance `info` 的**快照字段**；其「52 周高低」按 info 自身滚动窗口计算，"
        "与 §1「行情与价格结构」的**日线自算**口径可能相差数个点位。两者**不可混用**，引用时须声明来源。\n\n"
        f"```\n{txt}\n```\n"
        + (f"\n```\n{sanity.strip()}\n```\n" if sanity else "")
        + eps_rev
    )
    return {"get_fundamentals": st}, block


def _collect_news_sections(route, ticker: str, start: str, as_of: str, with_news: bool) -> tuple[dict[str, str], list[str]]:
    if not with_news:
        return {"get_news": "skipped", "get_global_news": "skipped"}, []

    def _fetch_stock_news():
        st, txt = _safe_call("get_news", route, "get_news", ticker, start, as_of)
        if st == "ok":
            return st, txt
        _p1 = (txt.strip().splitlines() or ["（空）"])[0][:150]
        # ① 首选替代：Google News RSS 的**窗口内**新闻（pubDate 硬过滤）⇒ 语义等同窗口新闻。
        #    2026-11-30 GOOG 轮：主通道整体不可用，Yahoo RSS 只给 1 小时头条，导致
        #    「事件驱动」这一整类证据缺失。窗口化替代源可补，且能落 news.json 让台账降级。
        _g_st, _g = _safe_call("get_news_windowed_rss", _google_news_rss, ticker, start, as_of)
        if _g_st == "ok" and _g.strip():
            _n = sum(1 for ln in _g.splitlines() if ln.startswith("### "))
            _write_news_remedy(ticker, as_of, start, _n, st)
            return st, (
                "> ⚠️ **主通道降级：`get_news` 不可用，本节由替代源补齐（窗口内，非头条流）**\n"
                f"> - 主通道失败：{_p1}\n"
                f"> - 替代源：**Google News RSS**（`news.google.com/rss/search`，检索式 "
                f"`{ticker.upper()} stock when:{max(1, min(30, (dt.date.fromisoformat(as_of) - dt.date.fromisoformat(start)).days + 1))}d`），"
                f"每条 `pubDate` 已硬过滤到 **{start} ~ {as_of}**，共 **{_n}** 条。\n"
                "> - 口径：替代源只给**标题 + 来源 + 日期**，无正文摘要 ⇒ 引用事件须标日期，"
                "**不得**把标题当全文结论；台账按 `news.json` 降级为口径说明。\n\n"
                f"{_g}"
            )
        # ② 退守：Yahoo RSS 头条流（仅最近约 1 小时）
        _rss_st, _rss = _safe_call("get_news_rss", _yahoo_rss_news, ticker)
        if _rss_st == "ok" and _rss.strip():
            txt = (
                "> ⚠️ **本节为降级替代：窗口新闻查询失败，以下只是「最新头条流」**\n"
                f"> - 窗口查询（{start} ~ {as_of}）失败：{_p1}\n"
                "> - 下列条目取自 Yahoo RSS 头条端点，**仅覆盖最近约 1 小时**，"
                "**不是窗口内新闻**；只作当期事件背景，**不得**用于「本周发生了什么」的归纳，"
                "也不得据此推断事件对价格的影响。\n\n"
                f"{_rss}"
            )
        else:
            txt = (
                "> ⚠️ **本节无内容：个股新闻通道不可用（窗口查询、窗口化 RSS 与头条流均失败）**\n"
                f"> - 窗口查询：{_p1}\n"
                "> ⇒ 属 B 类非决定性缺口，已登记台账；**不得**据此推断「公司无新闻」。"
            )
        return st, txt

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_stock = ex.submit(_fetch_stock_news)
        f_global = ex.submit(_safe_call, "get_global_news", route, "get_global_news", as_of, 7, 10)
        st_s, txt_s = f_stock.result()
        st_g, txt_g = f_global.result()

    return (
        {"get_news": st_s, "get_global_news": st_g},
        [f"## 5. 个股新闻\n\n{txt_s}", f"## 6. 全球宏观新闻\n\n{txt_g}"],
    )


def _collect_social_section(ticker: str, as_of: str, with_social: bool) -> tuple[dict[str, str], list[str]]:
    if not with_social:
        return {"social:StockTwits": "skipped", "social:HackerNews": "skipped"}, []

    social_start = (dt.date.fromisoformat(as_of) - dt.timedelta(days=7)).isoformat()
    # ★ 2026-11-20：Reddit → Hacker News。Reddit 官方 RSS/JSON/公共镜像已是对本机
    #   出口 IP 的**结构性源站封锁**（详见 _hackernews_block 文档），换 HN 作第二源。
    #   保持 StockTwits 在第一位：下方 _tw_span 的时间跨度统计只读 social_lines[0]。
    _soc_targets = (("StockTwits", _stocktwits_block), ("HackerNews", _hackernews_block))

    def _fetch_soc(item):
        label, fn = item
        st, txt = _safe_call(label, fn, ticker, social_start, as_of)
        return label, st, txt

    with ThreadPoolExecutor(max_workers=2) as ex:
        soc_results = list(ex.map(_fetch_soc, _soc_targets))

    sec_health: dict[str, str] = {}
    social_lines: list[str] = []
    for label, st, txt in soc_results:
        sec_health[f"social:{label}"] = st
        social_lines.append(f"### {label}\n{txt}")

    _tw_span = ""
    _tw_ts = sorted(re.findall(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)", social_lines[0]))
    if len(_tw_ts) >= 2:
        try:
            _a = dt.datetime.strptime(_tw_ts[0], "%Y-%m-%dT%H:%M:%SZ")
            _b = dt.datetime.strptime(_tw_ts[-1], "%Y-%m-%dT%H:%M:%SZ")
            _mins = (_b - _a).total_seconds() / 60.0
            _tw_span = (
                f"> ⚠️ **有效覆盖**：StockTwits 的 {len(_tw_ts)} 条消息实际落在 "
                f"**{_tw_ts[0]} ~ {_tw_ts[-1]}**，跨度仅 **{_mins:.0f} 分钟**（请求窗口 7 天）。"
                f"该流只返回「最近 {len(_tw_ts)} 条」，**热门标的的 30 条可能只覆盖几分钟** ⇒ "
                "**样本是「单次盘中快照」，不是「7 天情绪序列」**，不得据此推断趋势或群体强度。\n"
            )
        except ValueError:
            _tw_span = ""

    block = f"## 7. 社媒情绪（**请求窗口** {social_start} ~ {as_of}）\n\n" + _tw_span + "\n" + "\n\n".join(social_lines)
    return sec_health, [block]


def _collect_prediction_section(route) -> tuple[dict[str, str], str]:
    def _fetch_topic(topic: str):
        st, txt = _safe_call("get_prediction_markets", route, "get_prediction_markets", topic)
        if "<polymarket unavailable" in (txt or ""):
            st = "unavailable"
            log_gap(f"collect.prediction:{topic}", f"Polymarket 命题「{topic}」取数失败（网络错误，已重试 3 次）")
        return topic, st, txt

    with ThreadPoolExecutor(max_workers=min(len(PREDICTION_TOPICS), 4)) as ex:
        results = list(ex.map(_fetch_topic, PREDICTION_TOPICS))

    sec_health: dict[str, str] = {}
    pm_lines: list[str] = []
    for topic, st, txt in results:
        sec_health[f"prediction:{topic}"] = st
        pm_lines.append(f"### {topic}\n{txt}")
    return sec_health, "## 9. 预测市场（Polymarket 隐含概率）\n\n" + "\n\n".join(pm_lines)


def _collect_macro_section(route, as_of: str) -> tuple[dict[str, str], str]:
    def _fetch_alias(alias: str):
        st, txt = _safe_call("get_macro_indicators", route, "get_macro_indicators", alias, as_of, 365)
        return alias, st, _compact_macro(txt)

    with ThreadPoolExecutor(max_workers=min(len(MACRO_ALIASES), 4)) as ex:
        results = list(ex.map(_fetch_alias, MACRO_ALIASES))

    sec_health: dict[str, str] = {}
    macro_lines: list[str] = []
    for alias, st, compact in results:
        sec_health[f"macro:{alias}"] = st
        macro_lines.append(f"### {alias}\n```\n{compact}\n```")
    return sec_health, "## 10. 宏观经济指标（FRED）\n\n" + "\n\n".join(macro_lines)


def _print_option_session_gate() -> None:
    try:
        _n = _clock.now()
        _h = _n.hour + _n.minute / 60.0
        if _n.weekday() < 5 and 9.5 <= _h < 16.0:
            print(f"  ✓ 期权时点闸门：美东 {_n:%H:%M} 处常规交易时段，期权链应实时刷新")
        else:
            _phase = "非交易日" if _n.weekday() >= 5 else ("盘前" if _h < 9.5 else "盘后")
            print(
                f"  ⚠️⚠️ 期权时点闸门：当前美东 {_n:%m-%d %H:%M} 属**{_phase}** —— "
                "yfinance 期权链此时**不刷新**，将自动尝试 CBOE 延迟报价快照（上一时段收盘）。"
            )
    except Exception as _gate_exc:  # noqa: BLE001
        print(
            f"  ⚠️ 期权时点闸门自身异常（{type(_gate_exc).__name__}: {_gate_exc}）"
            " —— 无法判定交易时段，请人工确认采集时点"
        )


def _collect_options_and_vol_sections(
    ticker: str, as_of: str, session_close, with_options: bool
) -> tuple[dict[str, str], list[str]]:
    if not with_options:
        return {}, []
    _print_option_session_gate()
    sec_health: dict[str, str] = {}
    sec_blocks: list[str] = []

    try:
        from wb_analysis.collect_index import fetch_option_structure

        opts = _retry(fetch_option_structure, ticker)
        if isinstance(opts, dict):
            opts["session_close"] = session_close
        if opts.get("error"):
            sec_health["option_structure"] = "error"
        else:
            grade = opts.get("iv_grade", "NONE")
            fresh = opts.get("freshness") or {}
            sec_health["option_structure"] = "ok"
            sec_health["option_iv"] = (
                "ok" if grade == "FULL"
                else (f"partial({grade})" if grade in ("SKEW_ONLY", "ATM_ONLY", "PARTIAL_2SIDE", "PARTIAL") else "unavailable")
            )
            if opts.get("skew_available"):
                sec_health["option_skew"] = "ok"
            if opts.get("oi_note"):
                sec_health["option_oi"] = "unavailable"
            _src = (opts.get("source") or "").strip()
            _is_cboe = not _src.startswith("yfinance")
            if fresh.get("stale"):
                sec_health["option_quote_freshness"] = "stale"
            elif fresh.get("n_fresh"):
                sec_health["option_quote_freshness"] = "ok"
            elif _is_cboe:
                # ★ 2026-12-05：CBOE 源按设计**跳过** yfinance 口径的新鲜度探测
                #   （证据包已写明「报价新鲜度闸门：不适用」）。此前键整体消失；
                #   上一版补成 `unknown` 又被台账误判为「任何 IV 读数都不可用」，
                #   而 CBOE 快照的收盘级 IV 其实是可用的。语义必须分开：
                #   **不适用（by design）** ≠ **判不出来（真缺口）**。
                sec_health["option_quote_freshness"] = "not_applicable"
            else:
                sec_health["option_quote_freshness"] = "unknown"
        sec_blocks.append(f"## 11. 期权市场内部结构（{ticker} 自身期权链）\n\n" + _render_option_block(ticker, opts))
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.option_structure", exc)
        sec_health["option_structure"] = "fail"
        sec_blocks.append(f"## 11. 期权市场内部结构（{ticker} 自身期权链）\n\n(不可用: {type(exc).__name__}: {exc})")

    try:
        from wb_analysis.collect_index import fetch_volatility_proxies

        vp = _retry(fetch_volatility_proxies, as_of)
        sec_health["vol_proxies"] = "ok" if vp.get("proxies") else "unavailable"
        sec_blocks.append(
            "## 12. 波动率与债券代理通道（弥补 FRED 发布滞后）\n\n"
            "- **为什么单独列一节**：FRED 的 ``VIXCLS`` / ``DGS10`` 属 H.15 系列，"
            "有约**一个工作日**的发布滞后，最新观测常停在采集日的前一两天。"
            "本节用 yfinance 的同标的日线 OHLC 补上最近几个交易日的**当日盘中区间与收盘位置**。\n"
            "- **口径限制（必须声明）**：``^VIX`` / ``^VXN`` 是 **30 天前瞻隐含波动率**，"
            "**不是当日已实现波动率**；ETF 代理（VIXY/VXX/UVXY）有期货展期与跟踪损耗，"
            "**不能线性换算回 VIX 点位**；债券 ETF（TLT/IEF/SHY）同理，只能定性说明久期端资金流向。\n\n"
            + _render_vol_proxy_block(vp)
        )
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.vol_proxies", exc)
        sec_health["vol_proxies"] = "fail"
        sec_blocks.append(f"## 12. 波动率与债券代理通道（弥补 FRED 发布滞后）\n\n(不可用: {type(exc).__name__}: {exc})")

    return sec_health, sec_blocks


def _collect_realtime_and_extended_sections(ticker: str, as_of: str) -> tuple[dict[str, str], list[str], dict]:
    def _run_rt():
        try:
            rt_md, rt_stats = _retry(_realtime_close_block, ticker, as_of)
            st = "ok" if (
                rt_stats.get("realtime_price")
                or rt_stats.get("realtime_price_effective")
                or (rt_stats.get("intraday") or {}).get("last_close")
            ) else "unavailable"
            return st, "## 13. 最新交易日实时收盘补充\n\n" + rt_md, rt_stats
        except Exception as exc:  # noqa: BLE001
            log_gap("collect.realtime_close", exc)
            return "fail", f"## 13. 最新交易日实时收盘补充\n\n(不可用: {type(exc).__name__}: {exc})", None

    def _run_eh():
        try:
            eh_md, eh_stats = _retry(_extended_hours_block, ticker, as_of)
            st = "ok" if eh_stats.get("sessions") else "unavailable"
            return st, "## 14. 盘前 / 盘后（扩展时段）\n\n" + eh_md, eh_stats
        except Exception as exc:  # noqa: BLE001
            log_gap("collect.extended_hours", exc)
            return "fail", f"## 14. 盘前 / 盘后（扩展时段）\n\n(不可用: {type(exc).__name__}: {exc})", None

    with ThreadPoolExecutor(max_workers=2) as ex:
        f_rt = ex.submit(_run_rt)
        f_eh = ex.submit(_run_eh)
        st_rt, blk_rt, rt_stats = f_rt.result()
        st_eh, blk_eh, eh_stats = f_eh.result()

    extra_stats: dict = {}
    if rt_stats is not None:
        extra_stats["realtime"] = rt_stats
    if eh_stats is not None:
        extra_stats["extended_hours"] = eh_stats
    return {"realtime_close": st_rt, "extended_hours": st_eh}, [blk_rt, blk_eh], extra_stats


def _render_health_summary(health: dict[str, str]) -> str:
    ok = sum(1 for v in health.values() if v == "ok")
    bad = [k for k, v in health.items() if v != "ok"]
    summary = ["## 通道健康度\n", f"- 成功: {ok} / {len(health)}"]
    if bad:
        summary.append("- **非全绿通道**: " + "、".join(f"{k}={health[k]}" for k in bad))
        if any(k.startswith("macro:") for k in bad):
            summary.append(
                "- 提示: FRED 宏观通道需要免费的 FRED_API_KEY，"
                "见 https://fred.stlouisfed.org/docs/api/api_key.html"
            )
        summary.append(
            "- ⚠️ 「非全绿」不等于「数据缺口」：可能是**上游发布滞后**（可用替代通道补）、"
            "**采集时点不对**（如期权链只在美东盘中刷新）、或**上游真实未发布**。"
            "定性方法见项目铁律的「数据缺口三分类」（A 上游真缺 / B 阈值误伤 / C 采集器 bug）。"
        )
    return "\n".join(summary)


def _auto_calibrate_options(ticker: str, as_of: str, md_path: Path, with_options: bool) -> dict | None:
    """非盘中触发 CBOE 延迟期权快照时自动校准，使 CBOE_fallback_used 降级为已解决。"""
    if not with_options or not md_path.exists():
        return None
    try:
        txt = md_path.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"切\s*CBOE\s*官方延迟报价", txt):
            return None
        if "IV 数据等级：NONE" in txt or "本次期权快照整体陈旧" in txt:
            return None
        from wb_analysis._calibrate_options import calibrate_options

        return calibrate_options(ticker, as_of, ev_path=md_path)
    except Exception as exc:  # noqa: BLE001
        log_gap("collect.auto_calibrate_options", exc)
        return None


def collect_one(
    ticker: str, as_of: str, lookback_days: int, with_news: bool, with_social: bool = True,
    with_options: bool = True,
) -> dict:
    """采集单只标的的全部免费证据，写出 .md 与 .json（独立通道并发抓取，输出严格保序）。"""
    route = _get_router()
    ticker = ticker.upper()
    start = (dt.date.fromisoformat(as_of) - dt.timedelta(days=lookback_days)).isoformat()
    health: dict[str, str] = {}
    blocks: list[str] = [
        f"# 证据包：{ticker}",
        (
            f"- 采集日期: {as_of}\n"
            f"- 行情窗口: {start} ~ {as_of}（{lookback_days} 自然日）\n"
            "- 数据来源: TradingAgents 内置数据层（免费通道）\n"
            "- 说明: 本文件不含任何 LLM 输出，纯原始证据。"
        ),
    ]

    # --- §1 行情（先完成以便将 session_close 传入 §11 期权口径对账）---
    status, text = _safe_call("get_stock_data", route, "get_stock_data", ticker, start, as_of)
    price_block, stats = _price_summary(text, ticker)
    rs_lines = _benchmark_rs_lines(ticker, stats)
    if rs_lines and "关键统计:\n" in price_block:
        price_block = price_block.replace("\n\n最近 20 根 K 线:", f"\n{rs_lines}\n\n最近 20 根 K 线:", 1)
    health["get_stock_data"] = status
    blocks.append(f"## 1. 行情与价格结构\n\n```\n{price_block}\n```")

    def _run_statements():
        s_health: dict[str, str] = {}
        s_blocks: list[str] = []
        _collect_statements_section(route, ticker, as_of, s_health, s_blocks)
        return s_health, s_blocks

    # --- §2~§14 独立通道组并发执行，随后按规范章节顺序合并 ---
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_ind = ex.submit(_collect_indicators_section, route, ticker, as_of)
        f_fund = ex.submit(_collect_fundamentals_section, route, ticker, as_of)
        f_stmt = ex.submit(_run_statements)
        f_news = ex.submit(_collect_news_sections, route, ticker, start, as_of, with_news)
        f_soc = ex.submit(_collect_social_section, ticker, as_of, with_social)
        f_ins = ex.submit(_collect_insider_section, route, ticker, as_of)
        f_pred = ex.submit(_collect_prediction_section, route)
        f_macro = ex.submit(_collect_macro_section, route, as_of)
        f_opt = ex.submit(_collect_options_and_vol_sections, ticker, as_of, stats.get("latest_close"), with_options)
        f_rt = ex.submit(_collect_realtime_and_extended_sections, ticker, as_of)

        ind_h, ind_blk = f_ind.result()
        fund_h, fund_blk = f_fund.result()
        stmt_h, stmt_blks = f_stmt.result()
        news_h, news_blks = f_news.result()
        soc_h, soc_blks = f_soc.result()
        ins_st, ins_txt = f_ins.result()
        pred_h, pred_blk = f_pred.result()
        macro_h, macro_blk = f_macro.result()
        opt_h, opt_blks = f_opt.result()
        rt_h, rt_blks, extra_stats = f_rt.result()

    health.update(ind_h)
    blocks.append(ind_blk)
    health.update(fund_h)
    blocks.append(fund_blk)
    health.update(stmt_h)
    blocks.extend(stmt_blks)
    health.update(news_h)
    blocks.extend(news_blks)
    health.update(soc_h)
    blocks.extend(soc_blks)
    health["get_insider_transactions"] = ins_st
    blocks.append(f"## 8. 内部人交易\n\n```\n{ins_txt}\n```")
    health.update(pred_h)
    blocks.append(pred_blk)
    health.update(macro_h)
    blocks.append(macro_blk)
    health.update(opt_h)
    blocks.extend(opt_blks)
    health.update(rt_h)
    blocks.extend(rt_blks)
    stats.update(extra_stats)
    blocks.append(_render_health_summary(health))

    md = "\n\n---\n\n".join(blocks) + "\n"
    EV_DIR.mkdir(parents=True, exist_ok=True)
    md_path = EV_DIR / f"{ticker}_{as_of}.md"
    json_path = EV_DIR / f"{ticker}_{as_of}.json"
    md_path.write_text(md, encoding="utf-8", newline="\n")
    write_manifest(md_path)   # 只读清单：防角色回改证据包（AGENT_PROTOCOL §6）
    _auto_calibrate_options(ticker, as_of, md_path, with_options)
    payload = {
        "ticker": ticker, "as_of": as_of, "window_start": start, "lookback_days": lookback_days,
        "price_stats": stats, "channel_health": health, "evidence_md": str(md_path),
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")

    stub = _emit_stub(ticker, as_of, md_path, health)
    return {"ticker": ticker, "md": md_path, "json": json_path, "stub": stub, "health": health, "stats": stats}


def today_eastern() -> str:
    """返回**美东当日**（数据源 `today` 的口径），而非本机日期。

    ★ 2026-10-11（O3）修正：`--date` 的默认值原为 `_clock.market_date()`＝**本机日期**。
    北京时区比美东早 12~13 小时 ⇒ 本机日期**天然比美东当日早一天**（例：
    本机 10-11 10:15 = 美东 10-10 22:15）。而数据源的 `today` 走美东日历
    ⇒ 默认值本身就是一个「未来日期」，会静默触发下面的 §3 扣留。
    """
    return _clock.iso_today()


def date_caliber_guard(date_str: str, allow_stale: bool) -> bool:
    """★ O3 守卫：`--date` 口径＝**美东当日**，不是「最后一根 bar 的日期」。

    血泪（2026-10-05 NFLX 轮实测）：传**早于**美东当日的日期时，数据源会
    **静默扣留 §3 估值快照**（PE / PB / 市值 / 52 周区间整段消失），而
    **通道健康度照读 35/35** —— 因为调用确实「成功」、返回的是一段**非空的
    拒答说明**，所以 channel_health / 空段落检测 / 占位符检测**全都抓不到**。
    这类「外观正常的数据缺失」正是本项目最贵的失败模式（铁律 3 同类）。

    返回 True 表示可继续采集。
    """
    try:
        want = dt.date.fromisoformat(date_str)
    except ValueError:
        print(f"✗ --date 不是合法日期：{date_str!r}（应为 YYYY-MM-DD）")
        return False
    now_ny = _clock.now()
    today_ny = now_ny.date()
    print(f"[口径检查] --date={want} ｜ 美东当日={today_ny}"
          f"（采集时点 美东 {now_ny:%Y-%m-%d %H:%M %a}）")
    if want == today_ny:
        print("  ✓ 口径一致：--date 即美东当日。")
        return True
    if want > today_ny:
        print(f"  ✗ --date 晚于美东当日 {(want - today_ny).days} 天 —— 属未来日期，"
              f"数据源不可能存在该日数据 ⇒ 拒绝执行。")
        return False
    print(f"  ⚠️ --date 早于美东当日 {(today_ny - want).days} 天。"
          f"**这正是「§3 估值快照被静默扣留」的触发条件**（通道健康度仍会显示全绿）。")
    print(f"     ⇒ 若确为按历史基准日复盘，请加 `--allow-stale-date` 显式确认；"
          f"否则请改用 `--date {today_ny}` 重跑。")
    return bool(allow_stale)


def main(argv: list[str] | None = None) -> int:
    os.chdir(PROJECT_ROOT)
    ap = argparse.ArgumentParser(description="TradingAgents 免费证据采集器（不调用 LLM）")
    ap.add_argument("tickers", nargs="+", help="股票代码，可多个，如 NVDA AMD")
    ap.add_argument("--date", default=None,
                    help="基准日期 YYYY-MM-DD。口径＝**美东当日**（数据源的 today），"
                         "**不是**最后一根 bar 的日期；默认取美东当日（**非本机日期**）")
    ap.add_argument("--allow-stale-date", action="store_true",
                    help="显式确认 `--date` 早于美东当日（会触发 §3 快照扣留，默认拒绝）")
    ap.add_argument("--lookback", type=int, default=365, help="行情/新闻回溯自然日数")
    ap.add_argument("--no-news", action="store_true", help="跳过新闻通道（更快）")
    ap.add_argument("--no-social", action="store_true", help="跳过 StockTwits/Reddit 通道（更快）")
    ap.add_argument("--no-options", action="store_true",
                    help="跳过期权链/波动率代理通道（期权链需较长时间）")
    ap.add_argument("--session", choices=["pre_market", "in_session", "after_hours"], default=None,
                    help="显式指定交易时段（如盘前 pre_market）")
    args = ap.parse_args(argv)

    if args.session:
        os.environ["FORCE_SESSION_PHASE"] = args.session

    if args.date is None:
        args.date = today_eastern()
    if not date_caliber_guard(args.date, args.allow_stale_date):
        return 2

    print(f"[证据采集] 标的: {', '.join(t.upper() for t in args.tickers)}  基准日: {args.date}")
    results = []
    for tk in args.tickers:
        try:
            res = collect_one(tk, args.date, args.lookback, not args.no_news, not args.no_social,
                              not args.no_options)
            ok = sum(1 for v in res["health"].values() if v == "ok")
            n_bad = len(res["health"]) - ok
            flag = "" if n_bad == 0 else "  ⚠ 非全绿"
            print(f"  ✓ {res['ticker']}: {ok}/{len(res['health'])} 通道成功{flag} -> {res['md'].name}")
            results.append(res)
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ {tk}: 采集异常 {type(exc).__name__}: {exc}")
            traceback.print_exc()

    print(f"\n证据包目录: {EV_DIR}")
    for res in results:
        print(f"  {res['md']}")
        if res.get("stub"):
            print(f"  → 已生成分析骨架: {res['stub']}")
    if results:
        print(
            "\n下一步：按 wb_analysis/FRAMEWORK.md 第 4 节契约填写分析 JSON，"
            "然后运行 python wb_analysis/assemble.py <TICKER> 渲染报告树。"
        )
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())
