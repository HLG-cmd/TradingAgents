# lifecycle: reusable
# created: 2026-10-21
# usage: from wb_analysis import _clock
"""唯一时间源（Single source of truth for time）。

背景
----
本项目是 point-in-time 研究流水线，"用哪一天"直接决定报告对错。历史上同一类 bug
已经修过两次：

* ``collect.py`` 的 ``--date`` 默认值原为 ``dt.date.today()``（＝本机日期），
  2026-10-11 修正为纽约时区；
* ``_thresholds.py`` 的期权时点分支曾把 ``datetime.now()`` 写死在函数体里，
  导致该分支**无法被测试**。

所以从今天起：**任何取数、报告、落盘时间都必须经过本模块**，
禁止在别处直接调用 ``datetime.now()`` / ``dt.datetime.now()`` / ``date.today()``。
``tests/test_no_naive_clock.py`` 会把这条约定变成可执行门禁（基线 + 禁止新增）。

区分两类时间
------------
* **数据时点**（as-of / market date）：决定"看到的是哪一天的市场"，必须用市场时区。
  用 :func:`market_date` / :func:`iso_today` / :func:`as_of_date`。
* **记录时刻**（stamp）：本次运行发生在什么时候，仅用于留痕，允许取当前真实时间，
  但同样要带时区，不要用本机裸时间。用 :func:`now` / :func:`stamp`。
"""

from __future__ import annotations

import datetime as dt
import zoneinfo

__all__ = [
    "MARKET_TZ",
    "CN_TZ",
    "now",
    "now_et",
    "now_cn",
    "market_date",
    "today_et",
    "today_cn",
    "iso_today",
    "stamp",
    "as_of_date",
    "format_dual_time",
]

# 美股：纽约时区。机器在哪儿、本机时钟设成什么，都不影响结果。
MARKET_TZ = zoneinfo.ZoneInfo("America/New_York")
# A 股 / 港股 / 中债：东八区。
CN_TZ = zoneinfo.ZoneInfo("Asia/Shanghai")


def now(tz: dt.tzinfo = MARKET_TZ) -> dt.datetime:
    """带时区的当前时刻。默认纽约（美股口径）。"""
    return dt.datetime.now(tz)


def now_et() -> dt.datetime:
    """纽约时区当前时刻（now(MARKET_TZ) 的显式别名）。"""
    return now(MARKET_TZ)


def now_cn() -> dt.datetime:
    """东八区当前时刻（now(CN_TZ) 的显式别名）。"""
    return now(CN_TZ)


def market_date(tz: dt.tzinfo = MARKET_TZ) -> dt.date:
    """当前**市场日期**。``--date`` 的缺省值只应该用它，不要用本机日期。"""
    return now(tz).date()


def today_et() -> dt.date:
    """纽约时区当前日期（market_date(MARKET_TZ) 的显式别名）。"""
    return market_date(MARKET_TZ)


def today_cn() -> dt.date:
    """东八区当前日期（market_date(CN_TZ) 的显式别名）。"""
    return market_date(CN_TZ)


def iso_today(tz: dt.tzinfo = MARKET_TZ) -> str:
    """市场日期的 ISO 字符串。替代 ``dt.date.today().isoformat()``。"""
    return market_date(tz).isoformat()


def stamp(fmt: str = "%Y%m%d_%H%M%S", tz: dt.tzinfo = MARKET_TZ) -> str:
    """记录时刻字符串。用于备份名、``sealed_at`` 等留痕场景。"""
    return now(tz).strftime(fmt)


def as_of_date(explicit: str | None, tz: dt.tzinfo = MARKET_TZ) -> str:
    """解析 ``--date`` 参数：显式值优先，缺省取**市场日期**（不是本机日期）。"""
    if explicit:
        return explicit
    return iso_today(tz)


def format_dual_time(moment: dt.datetime | str | None = None) -> str:
    """把时刻格式化为「美东 + 北京」双时区可读串，消除裸时间戳引起的 12/13 小时错日误解。

    例：``2026-12-02 13:35:01 美东 / 2026-12-03 02:35:01 北京``。
    支持传入 ``datetime``（带时区）或 ISO 字符串（如 ``RUN.json`` 的 ``rendered_at``）；
    若输入缺时区（历史老报告），原样保留时间并注「未标注时区」，绝不猜测编造换算。
    """
    if moment is None:
        aware = now(MARKET_TZ)
    elif isinstance(moment, str):
        raw = moment.strip()
        if not raw:
            aware = now(MARKET_TZ)
        else:
            norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            try:
                parsed = dt.datetime.fromisoformat(norm)
            except ValueError:
                return raw
            if parsed.tzinfo is None:
                return f"{parsed:%Y-%m-%d %H:%M:%S}（未标注时区）"
            aware = parsed
    else:
        if moment.tzinfo is None:
            return f"{moment:%Y-%m-%d %H:%M:%S}（未标注时区）"
        aware = moment
    et = aware.astimezone(MARKET_TZ)
    cn = aware.astimezone(CN_TZ)
    return f"{et:%Y-%m-%d %H:%M:%S} 美东 / {cn:%Y-%m-%d %H:%M:%S} 北京"
