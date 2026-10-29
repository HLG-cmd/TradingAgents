# lifecycle: reusable
# created: 2026-10-26
# usage: from wb_analysis import _caliber_gate
"""口径闸门：统一处理「盘中采集 ⇒ 基准日回退」的公共模块。

★ 为什么要有这个模块（2026-10-26 事故复盘）
────────────────────────────────────────────────────────────────────────────
事故：A 股 ETF 采集器在 2026-10-26 09:53 CST（开盘 23 分钟）以 `--date 2026-10-26`
采集，`kline --end 2026-10-26` 返回了**当日未收盘 bar**（成交量 82 万手 vs 前一日
404 万手，只走完 20%），而证据包头部仍被硬写成「A股市场 2026-10-26 15:00 CST
**已正常收盘**（所有指标均基于当日收盘价）」⇒ MA / MACD / RSI / BOLL / ATR 全部
基于半根 bar 计算，当日涨跌幅 −3.36% 只是盘中瞬时值。一个未收盘 bar 足以把结论
方向整体改写（与 2026-09-17 美股侧同类事故同源）。

更严重的是**修复没有横向同步**：
  · `collect.py`（美股）2026-09-17 就有完整的「未收盘 bar 剔除」机制
  · `collect_index.py`（指数）也有「时点优先剔除」
  · `collect_a_etf.py` / `collect_a_stock.py`（A 股）直到 2026-10-26 才补
⇒ 同一缺陷在两个 A 股采集器里各写一遍，靠人工复制。本模块把逻辑收口到一处，
  新增采集器只要调用 `resolve()` + `rewrite_header()` 即可，不必重写。

★ 使用方式
────────────────────────────────────────────────────────────────────────────
    from wb_analysis._caliber_gate import resolve, rewrite_header, append_intraday_section

    dec = resolve(requested_date)                    # A 股默认 15:00 收盘
    if dec.is_intraday:
        snapshot = run_westock(["quote", wcode])     # 另抓一份盘中快照
        print(f"  ⚠️⚠️ {dec.note}")
    ...采集通道用 dec.effective_date...
    content = rewrite_header(content, ticker=ticker, kind="A股ETF", dec=dec)
    content = append_intraday_section(content, dec=dec, snapshot=snapshot)
    out = EVID_DIR / f"{ticker}_{dec.requested_date}.md"   # ★ 必须用 requested_date

★ 铁律：文件名必须用 `requested_date`
────────────────────────────────────────────────────────────────────────────
回退会改 `effective_date`。若文件名仍用 effective_date，会**静默覆盖**该交易日
已封存的证据包（实测：2026-10-26 盘中回退到 10-23 时，一度准备覆盖 10-23 的证据包）。
`resolve()` 因此同时保留两个日期，调用方不得混用。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from wb_analysis import _clock

#: 各市场收盘时刻（当地时间小时数，整点判定）
CLOSE_HOUR = {
    "A": 15,      # A 股 15:00 CST
    "HK": 16,     # 港股 16:00 HKT
    "US": 16,     # 美股 16:00 ET
}

#: 市场显示名与时区缩写（用于 note 文案）。
#: ★ 2026-10-26：note 此前硬写「A股市场 … CST」，而 CLOSE_HOUR 已支持 HK/US
#:   ⇒ 一旦用于港股/美股，声明会变成「A股市场 16:00 CST 尚未收盘」，属于**错误的元数据**。
#:   虽然当前只有 A 股两个采集器调用，但接口既然声明了 market 参数，就必须一致。
MARKET_LABEL = {
    "A": ("A股市场", "CST"),
    "HK": ("港股市场", "HKT"),
    "US": ("美股市场", "ET"),
}


@dataclass(frozen=True)
class CaliberDecision:
    """一次口径判定的结果。字段名即语义，调用方不得互换 requested / effective。"""

    requested_date: str    # 命令行 `--date` 传入的日期（用于**文件名**与标题）
    effective_date: str    # 实际用于通道采集的基准日（盘中会回退到上一已收盘交易日）
    is_intraday: bool      # 是否命中盘中闸门
    note: str              # 统一的市场状态声明（非盘中时为空串）
    now_local: dt.datetime  # 判定时刻（当地时区）

    @property
    def rolled_back(self) -> bool:
        return self.is_intraday and self.effective_date != self.requested_date


def _prev_weekday(d: dt.date) -> dt.date:
    """上一个工作日（仅跳周末；法定节假日需上游交易日历，此处保守处理）。

    ⚠️ 已知局限：遇法定节假日（如国庆/春节）会回退到节假日当天而非真正的上一交易日。
    此时 `kline` 会返回「该日无 bar」，下游 `_derive_*` 的「K 线末根 vs 基准日」自检
    会报不一致 ⇒ 属**显式失败**而非静默错误，可接受。若需精确，接入交易所日历后替换本函数。
    """
    d = d - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def resolve(requested_date: str, *, market: str = "A", tz=None) -> CaliberDecision:
    """判定是否处于盘中，必要时把基准日回退到最后一个已收盘交易日。

    Args:
        requested_date: 命令行传入的 `YYYY-MM-DD`
        market: ``"A"`` / ``"HK"`` / ``"US"``，决定收盘时刻
        tz: 判定时区，默认 A 股用 `_clock.CN_TZ`，其它用 `_clock.MARKET_TZ`

    Returns:
        CaliberDecision。非盘中时 ``effective_date == requested_date``、``note == ""``。
    """
    if tz is None:
        tz = _clock.CN_TZ if market in ("A", "HK") else _clock.MARKET_TZ
    now_local = _clock.now(tz)
    close_hour = CLOSE_HOUR.get(market, 15)

    # 只在「基准日就是当地今天」且「尚未到收盘时刻」时回退。
    # 历史日期复盘（requested < today）不受影响 —— 那天的 bar 早已收盘。
    if requested_date != now_local.date().isoformat() or now_local.hour >= close_hour:
        return CaliberDecision(requested_date, requested_date, False, "", now_local)

    effective = _prev_weekday(now_local.date()).isoformat()
    mkt_name, tz_abbr = MARKET_LABEL.get(market, MARKET_LABEL["A"])
    note = (
        f"{mkt_name} {requested_date} **尚未收盘**（采集时点 {now_local:%H:%M} {tz_abbr}）⇒ "
        f"指标基准日自动回退至 **{effective}**（最后一个已收盘交易日）；"
        f"{requested_date} 盘中实时读数见 **§1b**，**不得用于指标 / 止损 / 目标锚定**"
    )
    return CaliberDecision(requested_date, effective, True, note, now_local)


def rewrite_header(content: str, *, ticker: str, kind: str, dec: CaliberDecision) -> str:
    """把渲染函数里**硬写**的头部声明改写为真实状态。

    采集器的渲染函数无法预知是否盘中（它们在 build 阶段就写死了
    「15:00 CST 已正常收盘」），故在落盘前统一改写。只替换前 3 处，避免误伤正文。
    """
    # ★ 2026-10-26：**无论是否盘中都记录采集时点**。原先只在盘中写时刻，收盘后采集的
    #   证据包没有任何时刻字段 ⇒ `_precheck` 第 11 项永远只能 WARN（实测 100 个历史包
    #   里 69 个如此）。一条稳态下永远 WARN 的门禁等于没有门禁。
    stamp = f"- 采集时点: {dec.now_local:%Y-%m-%d %H:%M} CST"

    if not dec.is_intraday:
        return _insert_stamp(content, stamp)

    content = content.replace(
        f"# 证据包：{ticker}（{kind}）· 基准日 {dec.effective_date}",
        f"# 证据包：{ticker}（{kind}）· 基准日 {dec.requested_date}（**盘中采集**）",
        1,
    )
    content = content.replace(
        f"- 采集日期: {dec.effective_date}",
        f"- 采集日期: {dec.requested_date}（盘中 {dec.now_local:%H:%M} CST 采集；"
        f"指标基准日回退至 {dec.effective_date}）",
        1,
    )
    # 两种措辞都要覆盖：ETF 版与个股版文案略有差异
    for pat in (
        f"- 市场状态: A股市场 {dec.effective_date} 15:00 CST **已正常收盘**"
        f"（所有指标均基于当日收盘价）",
        f"- 市场状态: A股市场 {dec.effective_date} 15:00 CST **已正常收盘**"
        f"（所有价格与技术指标均基于当日收盘价）",
    ):
        if pat in content:
            content = content.replace(pat, f"- 市场状态: {dec.note}", 1)
    return _insert_stamp(content, stamp)


def _insert_stamp(content: str, stamp: str) -> str:
    """把 `- 采集时点: ...` 插到 `- 采集日期:` 行的下一行（幂等）。

    按整行插入而非字符串替换：盘中路径会把 `- 采集日期: X` 改写成
    `- 采集日期: X（盘中 ...）`，用前缀替换会把戳插进括号中间。
    """
    lines = content.split("\n")
    if any(ln.startswith("- 采集时点:") for ln in lines):
        return content
    for i, ln in enumerate(lines):
        if ln.startswith("- 采集日期:"):
            lines.insert(i + 1, stamp)
            return "\n".join(lines)
    return content


def append_intraday_section(content: str, *, dec: CaliberDecision, snapshot: str,
                            anchor: str = "日线、技术指标、筹码") -> str:
    """追加 §1b 盘中快照小节（未收盘读数单列，禁止作锚点）。"""
    if not dec.is_intraday or not snapshot.strip():
        return content
    return content + (
        "\n\n---\n\n"
        "## 1b. 盘中实时快照（**未收盘，仅供参考**）\n\n"
        f"- 采集时点：{dec.now_local:%Y-%m-%d %H:%M} CST\n"
        f"- ⛔ **禁止用途**：本快照是 {dec.requested_date} 的**盘中瞬时值**，"
        "会随交易继续变化。**不得**用于技术指标计算、止损/目标锚定、"
        "或作为「当日涨跌幅」引用。\n"
        f"- ✅ **正确用途**：§1 {anchor}一律基于 **{dec.effective_date}**"
        "（最后一个已收盘交易日），本快照只作「当前盘口位置」参考。\n\n"
        "```\n" + snapshot.strip() + "\n```\n"
    )


def news_asof(dec: CaliberDecision) -> str | None:
    """新闻 as-of 截断日。

    盘中回退后若仍按 effective_date 截断，会把**全部**新闻剔光（上游 `news list`
    只回溯到 T−1，实测 10-26 盘中 40 条全是 10-25/10-26，limit=200 直接报错）
    ⇒ 等于静默关掉一条通道（铁律 3）。故盘中改传 requested_date，并由渲染函数
    显式声明「含晚于指标基准日的消息，属前视信息」。

    Returns:
        盘中返回 requested_date；非盘中返回 None（调用方沿用基准日）。
    """
    return dec.requested_date if dec.is_intraday else None
