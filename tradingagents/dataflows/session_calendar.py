# lifecycle: reusable
# created: 2026-11-12
# usage: from tradingagents.dataflows.session_calendar import session_of, session_by_tz
"""交易所常规时段日历（**唯一事实源**）。

## 为什么需要这个模块（2026-11-12）

韩 / 日 / 港支持加进来以后，同一条「交易所 → (时区, 收盘时刻)」映射在**四处各写一份**：

| 位置 | 韩国 | 日本 | 香港 |
|---|---|---|---|
| `wb_analysis/collect.py`（3 段） | 15:30 | 15:30 | 16:00 |
| `tradingagents/dataflows/nan_daily_fix.py` | **15:00** | **15:00** | **15:00** |
| `wb_analysis/_precheck.py`（KST） | 15:30 | — | — |

于是 `settled_close()` 的判据「meta 时间戳 ≥ 收盘时刻 ⇒ 认作官方收盘价」
在港股 15:00–16:00、韩日 15:00–15:30 会**把盘中价当成收盘价** ——
正是 2026-10-26 A 股那类「半根 bar 冒充完整 bar」事故的亚洲版，
也是提交 `ef78095`（盘中不再把实时价叫收盘）刚修掉的那一类。

复制粘贴的日历表迟早会再次分叉，所以收敛到这里：**任何模块要判断「某交易所今天收盘了没有」，
只能问本模块**，不要再写第二份 `(tz, 收盘时刻)`。

## 各市场收盘时刻的取值依据

- **美股** 16:00 ET（NYSE/Nasdaq 常规时段）
- **韩国** 15:30 KST（KRX 常规时段，含收盘集合竞价）
- **日本** 15:30 JST（TSE 自 2024-11 起延长至 15:30，此前为 15:00）
- **香港** 16:00 HKT（HKEX 午后续市至 16:00）
- **沪深** 15:00 CST（含 14:57–15:00 收盘集合竞价）
- **欧洲** 16:30 本地时（取 LSE 口径；Xetra / Euronext 为 17:30，**当前无标的走这条**，
  真要接入须先补按交易所区分，不要拿 16:30 套全部欧洲市场）

期货（`=F`）不走本表：近乎 23 小时连续交易，日线口径由调用方另行处理。
"""
from __future__ import annotations

import zoneinfo
from dataclasses import dataclass, field

__all__ = ["Session", "MARKETS", "NON_US_SUFFIXES", "session_of", "session_by_tz",
           "is_us_listing"]


@dataclass(frozen=True)
class Session:
    """一个交易所的常规时段定义。"""

    key: str
    tz_name: str
    close_hm: tuple[int, int]
    label: str
    #: 代码后缀（大写，含点）。空元组表示**不参与代码匹配**（只能按时区名命中）。
    suffixes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def tz(self) -> zoneinfo.ZoneInfo:
        return zoneinfo.ZoneInfo(self.tz_name)

    @property
    def close_hour(self) -> float:
        """收盘时刻的小时浮点（15:30 ⇒ 15.5），供 `_fmt.compact_series` 消费。"""
        return self.close_hm[0] + self.close_hm[1] / 60.0


#: 市场注册表。**顺序即匹配优先级**：`session_of()` 按后缀首个命中返回。
MARKETS: dict[str, Session] = {
    "US": Session("US", "America/New_York", (16, 0), "美东"),
    "KR": Session("KR", "Asia/Seoul", (15, 30), "首尔", (".KS", ".KQ")),
    "JP": Session("JP", "Asia/Tokyo", (15, 30), "东京", (".T",)),
    "HK": Session("HK", "Asia/Hong_Kong", (16, 0), "香港", (".HK",)),
    "CN": Session("CN", "Asia/Shanghai", (15, 0), "沪深", (".SS", ".SZ")),
    # 欧洲：只按时区名命中（`.L`/`.DE` 等后缀暂不匹配，避免把 Xetra 的 17:30 套成 16:30）
    "EU": Session("EU", "Europe/London", (16, 30), "伦敦"),
}

#: 已知的**非美股**代码后缀。除注册表里的亚洲/沪深后缀外，还含欧洲市场后缀 ——
#: 欧洲的收盘时刻暂未按交易所细分（见模块 docstring），因此不进 `MARKETS` 的后缀路由；
#: 但「是不是美股常规时段」这个判据需要它们，否则 `.L` / `.DE` 会被当成美股。
NON_US_SUFFIXES: tuple[str, ...] = (
    ".KS", ".KQ", ".T", ".HK", ".SS", ".SZ",
    ".L", ".DE", ".PA", ".AS", ".MI", ".MC", ".SW", ".ST", ".OL", ".HE", ".CO",
)

_US = MARKETS["US"]


def session_of(ticker: object) -> Session:
    """按**代码后缀**判定所属市场；不认识的后缀一律按美股处理（保持历史行为）。"""
    tk = str(ticker or "").strip().upper()
    for sess in MARKETS.values():
        if sess.suffixes and tk.endswith(sess.suffixes):
            return sess
    return _US


def session_by_tz(tz_name: object) -> Session:
    """按 **Yahoo 的 `exchangeTimezoneName`** 判定市场；未知时区按美股处理。

    用于 `settled_close()` 这类**只有 meta、没有我们的代码规范**的场景：
    上游给的时区名比代码后缀更权威（同一代码在不同数据源后缀可能不同）。
    """
    name = str(tz_name or "").strip()
    if not name:
        return _US
    for sess in MARKETS.values():
        if sess.tz_name == name:
            return sess
    if name.startswith("Europe/"):
        return MARKETS["EU"]
    return _US


def is_us_listing(ticker: object, tz_name: object = "") -> bool:
    """标的是否在**美股常规时段**交易（供 1 分钟 bar 归一 / 扩展时段判断用）。

    判据顺序刻意与历史行为一致，任何消费方都不要再自己写一份后缀表：

    1. 时区名明确是美东（`New_York` / `Eastern`）⇒ 是；
    2. 时区名能识别为非美股市场（含 `Europe/*`）⇒ 否；
    3. 时区名缺失或不可识别 ⇒ 看代码后缀；连后缀也不认识时按美股处理。

    注意：期货（`=F`）不参与本判据 —— 近乎 23 小时连续交易，由调用方另行处理。
    """
    name = str(tz_name or "")
    if "New_York" in name or "Eastern" in name:
        return True
    if name and session_by_tz(name).key != "US":
        return False
    tk = str(ticker or "").strip().upper()
    return not tk.endswith(NON_US_SUFFIXES)
