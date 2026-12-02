# lifecycle: reusable
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/_derive_ndx.py
"""派生指标计算器：从指数证据包导出所有「需要算术推导」的二级指标（支持 NDX / SPX）。

目的：把均线偏离、布林带内位置、ERP 分位、广度背离、斜率、集中度差额等
一次性算准，避免分析层各角色各自手算出不同结果，也便于复核。
不产生任何新数据——输入全部来自 wb_analysis/evidence/<INDEX>_<date>.md/.json。

用法：
    python wb_analysis/_derive_ndx.py [YYYY-MM-DD] [--index {NDX,SPX}]
      默认 --index NDX，因此原调用 `python wb_analysis/_derive_ndx.py 2026-09-17`
      仍读 wb_analysis/evidence/NDX_2026-09-17.md/.json，行为与改造前完全一致。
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

ROOT = Path(__file__).resolve().parent.parent
EV = ROOT / "wb_analysis" / "evidence"

# 各指数「官方发布的前十集中度」。
#   ★ 2026-10-16 修：**取消 NDX 的硬编码**。原代码为
#       OFFICIAL_TOP10 = {"NDX": 46.28}
#     把「官方口径前十」写成一个固定快照。实测 NDX_20261013 那轮的证据包里该值已是
#     **46.68%**（`top_holdings` 前 10 权重合计，逐日随行情/调样漂移），
#     但派生层仍写出 46.28% ⇒ 与真实值差 0.40pp，并被下游 11 个角色文件照抄引用
#     （`market.md` 的「官方 QQQ 口径前十大 46.28%」、差 21.63pp 等）。
#
#   现在统一改为：**一律从证据包的 `top_holdings` 实时求和**（与 SPX 分支同源、
#   与 `collect_index.py` 的 hold_sum 一致），并在取不到时才回退到常量。
#   这样「官方口径」不再是会漂移的魔法数，也消除了 NDX 与 SPX 两条代码路径的分歧。
OFFICIAL_TOP10_FALLBACK = {
    # 仅当证据包缺 `top_holdings` 时兜底；正常路径不读这里。
    "NDX": 46.28,
}

# 广度样本池缺省规模（仅当证据包未带 n_universe 时兜底）。
# NDX 去重后 101 只；SPX 不去重 503 只。
N_UNIVERSE_DEFAULT = {
    "NDX": 101,
    "SPX": 503,
}


def _print_index_kdj(series_fn) -> None:
    """复用个股派生层的 KDJ 摘要输出，避免重复逻辑。"""
    try:
        from _derive_stock import _print_kdj_summary
    except ImportError:
        from wb_analysis._derive_stock import _print_kdj_summary

    _print_kdj_summary(series_fn)


def _official_top10_pct(top_holdings: list, index: str) -> tuple[float, bool]:
    """官方前十大权重：从证据包 `top_holdings` 实时求和；缺失时回退兜底常量。

    ★ 2026-10-16 修：原为 `OFFICIAL_TOP10 = {"NDX": 46.28}` 硬编码快照。
      实测 NDX_20261013 那轮证据包里该值已是 46.68%（`top_holdings` 前10权重
      合计，逐日随行情/调样漂移），但派生层仍写出 46.28% ⇒ 与真实值差
      0.40pp，并被下游 11 个角色文件照抄引用（market.md 的「官方 QQQ 口径
      前十大 46.28%」、差 21.63pp 等）。

      现在统一改为：一律从证据包的 `top_holdings` 实时求和（与 collect_index.py
      的 hold_sum 同源），取不到时才回退到常量。这样「官方口径」不再是会漂移
      的魔法数，也消除了 NDX 与 SPX 两条代码路径的分歧。

    ``derive()`` 内此函数只搬运原地计算，未改变任何数值与格式（2026-12-01）。
    返回 (百分比, 是否走了兜底)。
    """
    if len(top_holdings) >= 2:
        # 与 collect_index.py 的 hold_sum 同源：ETF 代理公布的真实前十大权重合计。
        return round(sum(h.get("weight_pct", 0.0) for h in top_holdings[:10]), 2), False
    return OFFICIAL_TOP10_FALLBACK.get(index, 0.0), True


def _nq_futures_basis_line(index: str, nq: dict | None, latest_close: float | None) -> str | None:
    """NQ 期货/指数期现差那一行的渲染；非 NDX 指数不适用，说明理由而非瞎算。

    ★ 2026-10-31：只有 NDX 才能算 NQ 期现差。NQ 跟踪纳斯达克100，拿它除
      标普500 指数会得到 +276.435% 这种没有意义的数（实测 SPX 2026-10-31）。
      缺 ES=F 时只能声明缺口，不得用 NQ 顶替。

    ``derive()`` 内此函数只搬运原地计算，未改变任何数值与格式（2026-12-01）。
    返回 None 表示 nq 或 latest_close 缺失（调用方维持原判断，不打印这一行）。
    """
    if not (nq and nq.get("last_close") and latest_close):
        return None
    if index == "NDX":
        basis = (nq["last_close"] / latest_close - 1) * 100
        return (f"  NQ期货/指数 期现差 {basis:+.3f}%"
                f"（含展期与分红时点因素，**不等于精确理论基差**，只用于方向与量级）")
    return (f"  NQ期货/指数 期现差 **不适用** —— NQ 跟踪纳斯达克100，"
            f"与本指数（{index}）不是同一标的，相除无意义；"
            f"本指数对应的期货基准（ES=F）**该项数据缺失**，不得用 NQ 代替")


def _macd_zero_axis_state(m_first: float, m_last: float) -> str:
    """MACD 线零轴判读：必须看**最新值**，不能只看是否「由负转正」。

    ★ 2026-10-31：原实现只在 ``first<0<=last`` 时说「已跌破零轴」，其余一律
      印「仍在零轴上方」——实测 SPX 2026-10-30：MACD −5.304 → **−10.062**
      （首尾皆负），于是输出「仍在零轴上方」，与同一行的 −10.062 直接矛盾。
      四分支按符号分别表述，才不会漏掉「首尾皆负/皆正」这两种情况。

    ``derive()`` 内此函数只搬运原地判断，未改变任何文案（2026-12-01）。
    """
    if m_last < 0 <= m_first:
        return "已跌破零轴（由正转负）"
    if m_first < 0 <= m_last:
        return "已上穿零轴（由负转正）"
    if m_last < 0:
        return "仍在零轴下方"
    return "仍在零轴上方"


def _resolve_erp_cache_path(ev_dir: Path) -> Path:
    """解析 ERP 历史序列缓存的真实路径。

    ★ 2026-09-23：ERP 历史序列是**共享缓存**（不属于任何一轮运行），已移到
      `_cache/`。此前读 `evidence/` ⇒ 搬缓存后此处直接 FileNotFoundError。
      ⚠️ 教训：当年挪动共享文件时，用**字符串搜索**找消费者**漏掉了这种
      用变量拼路径的写法**。

    ★ 2026-12-01 行为变更（非单纯"只搬不改"）：此前硬编码读模块级常量
      `EV`（证据包目录），不跟随 `derive()` 的 `ev_dir` 参数——意味着显式
      传入隔离目录（例如测试用的临时 fixture）时，ERP 缓存查找仍会偷偷
      落到项目真实的 `wb_analysis/_cache/`，而不是调用方指定的目录。现在
      改为接收 `ev_dir`（即 `derive()` 内部已解析出的 `base`）作为参数，
      缓存路径与证据包目录共用同一套"基准目录"语义。生产环境默认调用
      （`ev_dir=None` ⇒ `base=EV`）行为不变；仅当显式传入不同的 `ev_dir`
      时，查找路径才会随之改变——这正是本次修复的目标。
    """
    _cache = ev_dir.parent / "_cache"
    return (_cache if (_cache / "erp_history_sp500.json").exists() else ev_dir) / "erp_history_sp500.json"


def _erp_percentile_stats(erp_rows: list[dict], cur: float) -> dict:
    """算 ERP 当前值在历史分布里的百分位与相关统计。

    ★ 2026-09-17 修正：`below` 是「历史观测中**低于**当前值的个数」，因此
      below/n 越小 ⇒ 估值越贵。原代码最终那句话打印 `len(vals) - below`
      （即"高于当前值的观测数"）却标注为"比它更低的观测"，两者矛盾
      （-1.52pp 时打印 326 个，实际应有约 115 个）。本函数把 below/above
      拆成两个独立字段，调用方据此分别打印，不再混用。

    ``derive()`` 内此函数只搬运原地计算，未改变任何数值与格式（2026-12-01）。
    """
    vals = sorted(r["erp_pp"] for r in erp_rows if r.get("erp_pp") is not None)
    n = len(vals)
    below = sum(1 for v in vals if v < cur)
    return {
        "n": n,
        "date_start": erp_rows[0].get("date"),
        "date_end": erp_rows[-1].get("date"),
        "vmin": vals[0], "vmedian": vals[n // 2], "vmax": vals[-1],
        "neg_pct": sum(1 for v in vals if v < 0) / n * 100,
        "percentile": below / n * 100,
        "below": below,
        "above": n - below,
    }


class EvidenceError(ValueError):
    """证据包不可用：结构缺字段或 JSON 损坏。

    ★ 2026-12-02：此前证据包缺字段时抛的是裸 `KeyError`，且位置在打印了 A~D 段
      之后 —— 看到的是 `KeyError: 'latest_close'` 加半份报告，既不知道是哪个
      容器缺，也不知道该去补哪一步。本类把「哪一段.哪个字段」编码进消息，
      由 `derive()` 入口统一翻译成可操作提示。
    """


#: K 线行：美股个股为 `YYYY-MM-DD`，指数为 `YYYY-MM-DD HH:MM:SS`（同一包内可能混用）。
#: ★ 2026-12-03：此前两条正则都只认纯日期，指数证据包带时间戳 ⇒ 一行都匹配不到，
#:   于是 `BAR_DATES[-1]` 抛 IndexError（裸崩，看不出是格式问题）。改为可选时间。
_BAR_ROW_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:\s+\d{2}:\d{2}:\d{2})?\s+"
    r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(\d+)\s*$",
    re.M,
)


def _bar_rows(md: str) -> list[tuple[str, float, float, float, float, float]]:
    """从证据包 §1 抽出 (日期, 开, 高, 低, 收, 量)。日期的时间部分（若有）丢弃。"""
    return [(m.group(1), *[float(x) for x in m.groups()[1:]]) for m in _BAR_ROW_RE.finditer(md)]


def _bar_dates(md: str) -> list[str]:
    return [m.group(1) for m in _BAR_ROW_RE.finditer(md)]


class _Section(dict):
    """带名字的 dict 视图：缺字段时抛出 `EvidenceError("<段名>.<字段>")`。

    子类化 dict 而非包装成对象，是为了让 `.get()` / 迭代 / `json.dumps` 等既有
    用法原样有效 —— 只把「下标取缺失键」这一种情况换成语义明确的异常。
    """

    __slots__ = ("_name",)

    def __init__(self, name: str, data: dict):
        super().__init__(data)
        self._name = name

    def __getitem__(self, key):
        try:
            return super().__getitem__(key)
        except KeyError:
            raise EvidenceError(f"{self._name}.{key}") from None


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        description="从指数证据包导出派生指标（支持 NDX / SPX，默认 NDX）")
    ap.add_argument("date", nargs="?", default="2026-09-16",
                    help="基准日期 YYYY-MM-DD（默认 2026-09-16，与改造前一致）")
    ap.add_argument("--index", choices=("NDX", "SPX"), default="NDX",
                    help="指数前缀 NDX（纳斯达克100）或 SPX（标普500），默认 NDX")
    return ap.parse_args(argv)


def _derive_body(index: str = "NDX", date: str = "2026-09-16",
                 ev_dir: Path | None = None) -> int:
    base = ev_dir or EV
    md_p = base / f"{index}_{date}.md"
    json_p = base / f"{index}_{date}.json"
    if not md_p.exists() or not json_p.exists():
        print(f"证据包不存在: {md_p} 或 {json_p}", file=sys.stderr)
        return 1

    INDEX = index
    DATE = date
    md = md_p.read_text(encoding="utf-8")
    try:
        d = _Section("evidence", json.loads(json_p.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise EvidenceError(
            f"证据包 JSON 解析失败：{json_p.name}（{exc.msg}，第 {exc.lineno} 行）"
        ) from exc

    # 官方口径前十：一律从证据包 `top_holdings` 实时求和（NDX / SPX 同一路径）。
    # ★ 2026-10-16 修：原为 `OFFICIAL_TOP10 = {"NDX": 46.28}` 硬编码快照，
    #   实测 NDX_20261013 那轮证据包已是 46.68%，派生层仍写 46.28%（差 0.40pp），
    #   并被下游 11 个角色文件照抄。⇒ 改为读证据包，常量只作取不到时的兜底。
    _th = d.get("top_holdings") or []
    # ★ 2026-12-01：计算逻辑已搬到 `_official_top10_pct()`（见上方，带完整
    #   历史修复说明），此处只搬运调用，未改变任何数值。
    OFFICIAL_TOP10_PCT, _used_top10_fallback = _official_top10_pct(_th, INDEX)
    if _used_top10_fallback:
        print(f"  ⚠ 证据包缺 top_holdings ⇒ 官方前十回退到兜底常量 {OFFICIAL_TOP10_PCT}%"
              f"（该值可能已漂移，引用需声明）")

    N_UNIVERSE = N_UNIVERSE_DEFAULT[INDEX]

    def series(name: str) -> list[tuple[str, float]]:
        """从证据包 §2 抽出某个指标的时间序列（新→旧）。"""
        m = re.search(rf"### {re.escape(name)}\n```\n(.*?)\n```", md, re.S)
        if not m:
            return []
        out = []
        for line in m.group(1).splitlines():
            mm = re.match(r"^(\d{4}-\d{2}-\d{2}):\s*(-?[\d.]+)$", line.strip())
            if mm:
                out.append((mm.group(1), float(mm.group(2))))
        return out

    def latest(name: str) -> float:
        s = series(name)
        return s[0][1]

    # 三个子段各自带名字，缺字段时报 `price_stats.latest_close` 这类可定位的错误。
    ps = _Section("price_stats", d["price_stats"])
    br = _Section("breadth", d["breadth"])
    val = _Section("valuation", d["valuation"])
    c = ps["latest_close"]
    BAR_DATES = _bar_dates(md)
    if not BAR_DATES:
        raise EvidenceError(
            "证据包 §1 未找到任何 K 线行（应形如 `2026-12-01` 或 `2026-12-01 09:30:00` 开头）；"
            "无法确定基准收盘日")
    print("=" * 74)
    print(f"A. 价格位置（基准：{BAR_DATES[-1]} 收盘 {c:.2f}；指标最新值 {series('close_50_sma')[0][0]}）")
    print("=" * 74)
    IND = {
        "50SMA": latest("close_50_sma"), "200SMA": latest("close_200_sma"),
        "10EMA": latest("close_10_ema"), "VWMA": latest("vwma"),
        "BOLL_MID": latest("boll"), "BOLL_UB": latest("boll_ub"), "BOLL_LB": latest("boll_lb"),
    }
    for k, v in IND.items():
        print(f"  {k:<9} {v:>10.2f}   距现价 {(c / v - 1) * 100:+.3f}%")
    for k, v in (("52W HIGH", ps["high_52w"]), ("52W LOW", ps["low_52w"])):
        print(f"  {k:<9} {v:>10.2f}   距现价 {(c / v - 1) * 100:+.3f}%")

    band = IND["BOLL_UB"] - IND["BOLL_LB"]
    print(f"\n  布林带宽 {band:.2f} 点 = {band / IND['BOLL_MID'] * 100:.3f}%（中轨口径）")
    print(f"  现价在带内位置 {(c - IND['BOLL_LB']) / band * 100:.2f}%（0=下轨 100=上轨）")
    print(f"  现价距下轨 {c - IND['BOLL_LB']:.2f} 点（{(c / IND['BOLL_LB'] - 1) * 100:+.3f}%）")
    print(f"  现价距上轨 {IND['BOLL_UB'] - c:.2f} 点（{(c / IND['BOLL_UB'] - 1) * 100:+.3f}%）")

    print("\n" + "=" * 74)
    print("B. 近 3 根 K 线：日内结构与量能")
    print("=" * 74)
    rows = _bar_rows(md)
    prev = rows[-4][4] if len(rows) >= 4 else None
    for date_str, _o, h, lo, cl, vol in rows[-3:]:
        rng = h - lo
        chg = f"{(cl / prev - 1) * 100:+.2f}%" if prev else "  n/a"
        print(f"  {date_str} 收 {cl:>9.2f} 日涨跌 {chg:>7} 振幅 {rng:>7.2f} "
              f"收盘位于日内 {(cl - lo) / rng * 100:>5.1f}% 量 {vol / 1e8:.2f}亿 = "
              f"20日均量 {vol / ps['avg_vol_20d'] * 100:.1f}%")
        prev = cl
    print(f"\n  20 日均量 {ps['avg_vol_20d'] / 1e8:.2f} 亿股")
    print(f"  收益 5日 {ps['ret_5d']:+.2f}% | 20日 {ps['ret_20d']:+.2f}% | "
          f"60日 {ps['ret_60d']:+.2f}% | 120日 {ps['ret_120d']:+.2f}%")

    print("\n" + "=" * 74)
    print("C. 均线斜率（按证据包真实最新值）")
    print("=" * 74)
    for nm, key in (("50SMA", "close_50_sma"), ("200SMA", "close_200_sma"), ("10EMA", "close_10_ema")):
        s = series(key)
        n = len(s) - 1
        d0, v0 = s[-1]
        d1, v1 = s[0]
        print(f"  {nm:<7} {d0} {v0:>10.2f} → {d1} {v1:>10.2f}  "
              f"变化 {v1 - v0:+.2f} 点 / {n} 个交易日 = {(v1 - v0) / n:+.2f} 点/日")
    print(f"  50SMA − 200SMA = {IND['50SMA'] - IND['200SMA']:+.2f} 点（仍在金叉上方）")

    print("\n" + "=" * 74)
    print("D. MACD / RSI / ATR 路径（新→旧为倒序，此处按时间正序打印）")
    print("=" * 74)
    m_, s_, h_ = series("macd"), series("macds"), series("macdh")
    for i in range(len(m_) - 1, -1, -1):
        print(f"  {m_[i][0]}  MACD {m_[i][1]:>8.3f}  Signal {s_[i][1]:>8.3f}  Hist {h_[i][1]:>9.3f}")
    _m_first, _m_last = m_[-1][1], m_[0][1]
    # ★ 2026-12-01：零轴判读逻辑已搬到 `_macd_zero_axis_state()`（见上方，
    #   带完整历史修复说明），此处只搬运调用，未改变任何文案。
    _zero_state = _macd_zero_axis_state(_m_first, _m_last)
    print(f"  → MACD 线 {_m_first:+.3f} → {_m_last:+.3f}：{_zero_state}")
    rs = series("rsi")
    print("  RSI: " + " | ".join(f"{dd[5:]} {vv:.2f}" for dd, vv in reversed(rs)))
    print(f"  → 窗口内最高 {max(v for _, v in rs):.2f}、最低 {min(v for _, v in rs):.2f}，"
          f"最新 {rs[0][1]:.2f}")
    atr = latest("atr")
    print(f"\n  ATR {atr:.2f} = 现价的 {atr / c * 100:.3f}%"
          f"（最新 {series('atr')[0][0]}；前值 {series('atr')[1][1]:.2f}）")
    if series("kdjk"):
        _print_index_kdj(series)

    print("\n" + "=" * 74)
    print("E. 估值与股权风险溢价")
    print("=" * 74)
    # ⚠️ 不要硬编码无风险利率：FRED 序列每天更新，硬编码会悄悄用上过期值。
    # 从证据包 §11 的 10y_treasury 段落解析 `Latest: <值> (<日期>)`。
    _blk = re.search(r"### 10y_treasury\n```\n(.*?)```", md, re.S)
    _m = re.search(r"\*\*Latest:\*\*\s*([\d.]+)\s*\(([\d-]+)\)", _blk.group(1) if _blk else "")
    if not _m:
        print("✗ 无法从证据包解析 10 年期美债最新值，请检查 §11 的 10y_treasury 段落", file=sys.stderr)
        return 1
    dgs10, dgs10_date = float(_m.group(1)), _m.group(2)
    _ch = re.search(r"Change over window:\*\*\s*([+-]?[\d.]+)", _blk.group(1))
    dgs10_prev = float(_ch.group(1)) if _ch else float("nan")
    ey = val["earnings_yield_pct"]
    print(f"  聚合 PE(TTM) {val['agg_pe']}  Forward PE {val['agg_forward_pe']}  "
          f"PB {val['agg_pb']}  PS {val['agg_ps']}  股息率 {val['agg_div_yield_pct']}%")
    print(f"  盈利收益率 {ey}% − 10Y美债 {dgs10}%（FRED DGS10，{dgs10_date}）= ERP {ey - dgs10:+.2f}pp")
    print(f"  （10Y 窗口内变化 {dgs10_prev:+.2f}pp）")
    print(f"  ROE {val['agg_roe_pct']}%  净利率 {val['agg_net_margin_pct']}%  "
          f"毛利率 {val['agg_gross_margin_pct']}%  营业利润率 {val['agg_op_margin_pct']}%")
    print(f"  → 营业利润率/毛利率 = {val['agg_op_margin_pct'] / val['agg_gross_margin_pct'] * 100:.1f}%")
    print(f"  加权营收增速 {val['agg_rev_growth_pct']}% vs 中位 {val['agg_rev_growth_median_pct']}%"
          f" = {val['agg_rev_growth_pct'] / val['agg_rev_growth_median_pct']:.2f}x")
    print(f"  加权盈利增速 {val['agg_eps_growth_pct']}% vs 中位 {val['agg_eps_growth_median_pct']}%"
          f" = {val['agg_eps_growth_pct'] / val['agg_eps_growth_median_pct']:.2f}x")
    print(f"  Beta {val['agg_beta']}（中位 {val['median_beta']}）；纳入 PE {val['n_pe_used']} 只，"
          f"剔除 {len(val['excluded_pe_tickers'])} 只 {val['excluded_pe_tickers']}")

    # ★ 2026-12-01：缓存路径解析与百分位计算已搬到 `_resolve_erp_cache_path()`
    #   / `_erp_percentile_stats()`（见上方，带完整历史修复说明）。
    #   ⚠️ 这不是纯粹的"只搬不改"：缓存路径解析改为跟随 `base`（即本函数
    #   已解析出的 ev_dir），不再硬编码读模块级 `EV` 常量——修复了与
    #   `ev_dir` 参数脱节的耦合（上次建安全网时发现的那个坑）。
    _erp = _resolve_erp_cache_path(base)
    if not _erp.exists():
        print(f"缺少 ERP 历史序列：{_erp}\n"
              f"（共享缓存应在 wb_analysis/_cache/；若缺失请跑 erp_context.py --append 重建）", file=sys.stderr)
        return 1
    erp_rows = json.loads(_erp.read_text(encoding="utf-8"))
    cur = ey - dgs10
    _erp_stats = _erp_percentile_stats(erp_rows, cur)
    print(f"\n  【ERP 历史分布】基准=标普500 TTM PE(multpl)+FRED DGS10 月度，{_erp_stats['n']} 个观测")
    print(f"    区间 {_erp_stats['date_start']} ~ {_erp_stats['date_end']}")
    print(f"    最低 {_erp_stats['vmin']:+.2f} / 中位 {_erp_stats['vmedian']:+.2f} / 最高 {_erp_stats['vmax']:+.2f} pp")
    print(f"    为负月份占比 {_erp_stats['neg_pct']:.1f}%")
    print(f"    当前 {cur:+.2f}pp 处于第 {_erp_stats['percentile']:.0f} 百分位（越低越贵）"
          f"（比它更低的观测 {_erp_stats['below']} 个 / 更高的 {_erp_stats['above']} 个）")

    print("\n" + "=" * 74)
    print("F. 市场广度与结构")
    print("=" * 74)
    print(f"  样本 {br['n_valid']}/{br.get('n_universe')}（覆盖 "
          f"{br['n_valid'] / br.get('n_universe', N_UNIVERSE) * 100:.1f}%）")
    print(f"  站上 200SMA {br['pct_above_200sma']}% | 站上 50SMA {br['pct_above_50sma']}%")
    print(f"  20/60/120 日收涨家数占比 {br['pct_up_20d']}% / {br['pct_up_60d']}% / {br['pct_up_120d']}%")
    print(f"  成分股中位收益 20日 {br['median_ret20']}% / 60日 {br['median_ret60']}%")
    print(f"  等权收益     20日 {br['equal_weight_ret20']}% / 60日 {br['equal_weight_ret60']}%")
    print(f"  ★ 指数−中位：20日 {ps['ret_20d'] - br['median_ret20']:+.2f}pp"
          f"  | 60日 {ps['ret_60d'] - br['median_ret60']:+.2f}pp")
    print(f"  20 日离散度 {br['dispersion_ret20']}%")
    sw = dict(val["sector_weights"])
    # ★ 前三行业改为「动态取实际权重最高的三个」，不再写死。
    #   原先写死 (Technology / Communication Services / Consumer Cyclical) 是按纳指100 校准的
    #   —— 纳指这三者恰好就是行业前三（实测 57.70 / 16.26 / 12.04），
    #   故本改动对 NDX 的数值与输出格式**逐字不变**。
    #   但标普500 的行业结构与纳指差异极大（金融、医疗权重高出一个量级），
    #   写死的三元组对 SPX 既不是真正的前三，`sw[k]` 还会直接 KeyError。
    _top3_keys = [k for k, _ in sorted(sw.items(), key=lambda kv: kv[1], reverse=True)[:3]]
    top3 = sum(sw[k] for k in _top3_keys)
    # 分散化/防守型板块：定义为固定篮子以便跨指数比较；用 .get 容错，缺项按 0 计。
    divs = sum(sw.get(k, 0.0) for k in
               ("Energy", "Financial Services", "Basic Materials", "Utilities"))
    print(f"\n  前三行业合计 {top3:.2f}% | 传统分散化板块合计 {divs:.2f}%")
    print(f"  集中度 官方前十 {OFFICIAL_TOP10_PCT:.2f}% vs 纯市值前十 {val['top10_weight_pct']}%"
          f"（差 {val['top10_weight_pct'] - OFFICIAL_TOP10_PCT:.2f}pp）| 纯市值前二十 {val['top20_weight_pct']}%"
          f" | HHI {val['hhi']}")
    print(f"  总市值 {val['total_market_cap'] / 1e12:.3f} 万亿美元")
    ins = d["insiders"]
    b = sum(r["buy_value"] for r in ins)
    s = sum(r["sell_value"] for r in ins)
    print(f"\n  内部人 买 ${b / 1e9:.3f}B / 卖 ${s / 1e9:.3f}B = {s / b:.1f}x")

    print("\n" + "=" * 74)
    print("G. 跨资产基准（NQ期货 / 原油 / 美债曲线）—— 最新性自检")
    print("=" * 74)
    # ★ 2026-10-22 新增：跨资产三通道（用户点名要求的基础数据）。
    #   自检口径：每个代码最后一个**已收盘** bar 的日期必须等于指数自身最后一根已收盘
    #   bar（采集器写入 JSON 的 cross_asset.ref_date）。不等 ⇒ 记 stale 并提示写进简报。
    ca = d.get("cross_asset") or {}
    proxies = {p["ticker"]: p for p in (ca.get("proxies") or [])}
    ref = ca.get("ref_date") or DATE
    if ca.get("error"):
        print(f"  ⚠ 证据包 cross_asset 段不可用（{ca['error']}）—— 跨资产维度缺失，须在 0_brief.md 声明")
    elif not proxies:
        print("  ⚠ 证据包无 cross_asset 段（采集器版本过旧）—— 跨资产维度缺失，须在 0_brief.md 声明")
    else:
        print(f"  新鲜度基准（指数最后已收盘 bar）: {ref}")
        for tkr, label in (("NQ=F", "纳指100期货"), ("CL=F", "WTI原油"), ("BZ=F", "布伦特原油"),
                           ("^TNX", "美债10Y"), ("^FVX", "美债5Y"), ("^TYX", "美债30Y")):
            p = proxies.get(tkr)
            if not p or not p.get("last_date"):
                print(f"  {tkr:<6} {label:<10} 缺失")
                continue
            flag = "✓=基准日" if p.get("fresh") else f"⚠ 陈旧{p.get('age_days')}天"
            chg = ""
            comp = [x for x in p["bars"] if x["date"] <= ref and x["close"] is not None]
            if len(comp) >= 2 and comp[-2]["close"]:
                chg = f"  日环比 {(p['last_close'] / comp[-2]['close'] - 1) * 100:+.2f}%"
            part = f"  （另有未收盘 bar: {', '.join(x['date'] for x in p.get('partial_bars', []))}）" \
                if p.get("partial_bars") else ""
            print(f"  {tkr:<6} {label:<10} 收 {p['last_close']:>10}  ({p['last_date']} {flag}){chg}{part}")
        nq = proxies.get("NQ=F")
        # ★ 2026-12-01：计算与文案已搬到 `_nq_futures_basis_line()`（见上方，
        #   带完整历史修复说明），此处只搬运调用，未改变任何数值与格式。
        _nq_line = _nq_futures_basis_line(INDEX, nq, ps.get("latest_close"))
        if _nq_line:
            print(_nq_line)
        y10 = (proxies.get("^TNX") or {}).get("last_close")
        y5 = (proxies.get("^FVX") or {}).get("last_close")
        y30 = (proxies.get("^TYX") or {}).get("last_close")
        if None not in (y10, y5, y30):
            print(f"  曲线 30Y−10Y = {y30 - y10:+.2f}pp | 10Y−5Y = {y10 - y5:+.2f}pp"
                  f"（单位=百分点；ERP 用 FRED DGS10 口径见 E 节）")
        stale = [t for t, p in proxies.items() if p.get("last_date") and not p.get("fresh")]
        if stale:
            print(f"  ⚠ 非基准日收盘的代码：{stale} —— 该缺口必须写进 0_brief.md 并降条件式结论")
        else:
            print("  ✓ 全部代码均已收盘至基准日 —— 跨资产通道无缺口")
    print("=" * 74)
    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    return derive(args.index, args.date)


def derive(index: str = "NDX", date: str = "2026-09-16", ev_dir: Path | None = None) -> int:
    """派生入口：把证据包结构问题翻译成可操作提示，其余行为交给 `_derive_body`。

    ★ 2026-12-02：之前证据包缺字段时抛裸 `KeyError`（堆栈指向内层某次下标，
    且报告已打印了一半）。现在统一捕获 `EvidenceError`，在 stderr 指明
    「哪一段.哪个字段」并给出该字段的产出通道，返回码 2（区别于「证据包不存在」
    的 1 —— 前者是结构问题、后者是文件没生成，处置方向不同）。
    """
    try:
        return _derive_body(index, date, ev_dir)
    except EvidenceError as exc:
        print(f"⛔ 证据包不可用：{exc}", file=sys.stderr)
        print("   证据包的 price_stats / breadth / valuation 由 wb_analysis/collect_index.py "
              "写入；请重跑采集，或核对证据包版本是否与当前派生逻辑匹配。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
