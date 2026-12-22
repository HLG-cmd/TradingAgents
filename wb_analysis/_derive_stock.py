# lifecycle: reusable
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/_derive_stock.py
"""个股派生指标计算器：从个股证据包导出所有「需要算术推导」的二级指标。

与 `_derive_ndx.py` 对应，但面向个股：多出财务报表比率（增速、利润率、
现金流质量、资产负债健康度）这一整块。全部输入来自
`wb_analysis/evidence/<TICKER>_<date>.md`，不产生任何新数据。

用法：
    python wb_analysis/_derive_stock.py GOOG 2026-09-16 [GOOGL 2026-09-16 ...]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
EV = ROOT / "wb_analysis" / "evidence"

# ── 铁律 24 自检表：指标名 → 该指标**声称**的窗口长度（单位：K 线根数）──────
#   症状（2026-10-11 SKHY 实测，**第二次真阳性**；首次 AVGO）：
#   上市仅 65 个交易日，数据源仍返回 `close_200_sma = 167.35`，而该值恰等于
#   「全部 65 根收盘的算术均值」167.352923（误差 < 0.005）
#   ⇒ 所谓「200 日均线」实为「上市以来均价」——把 expanding mean 冒充固定窗口。
#   判据不是「值看起来怪」，而是**算术上不可能**：窗口 200 > 可用根数 65。
#   ⇒ 拿到新上市标的第一件事是数 K 线根数；本表把它变成机器动作。
#   ⚠️ 窗口值必须能从指标名直接读出，不得凭印象填：
#      close_50_sma / close_200_sma / close_10_ema 由名字给出 ⇒ 命中即「真阳性」；
#      boll 族与 vwma 取**源默认口径 20**，atr/rsi 取经典 14 ⇒ 命中只报「疑似」。
IND_WINDOW: dict[str, int] = {
    "close_50_sma": 50,
    "close_200_sma": 200,
    "close_10_ema": 10,
    "vwma": 20,
    "boll": 20,
    "boll_ub": 20,
    "boll_lb": 20,
    "atr": 14,
    "rsi": 14,
    "kdjk": 9,
    "kdjd": 9,
    "kdjj": 9,
}
# 窗口由名字直接给出的指标：命中即为**确定**的伪指标，而非疑似
IND_WINDOW_HARD = {"close_50_sma", "close_200_sma", "close_10_ema"}


def parse_bars(md: str) -> list[tuple]:
    """从 K 线表解析 ``(date, open, high, low, close, volume)``。

    全文只解析一次（供铁律 24 自检与 B/C 段复用），避免多处扫描产生漂移。
    """
    rows: list[tuple] = []
    for line in md.splitlines():
        # ★ 2026-12-09：盘中采集的 §1 表格会带时间戳（`2026-12-09 09:30:00 ...`）。
        #   旧正则只认纯日期 ⇒ 一根都解析不出来 ⇒ `_print_bull_gate` 拿到空列表，
        #   误报 `INSUFFICIENT_BARS(有效日线<20根)` 且核心读数丢失 Close/MA5/MA20。
        #   2a93322 只补了指数派生，股票这条路径漏了。时间戳设为可选（向后兼容纯日期）。
        mm = re.match(
            r"^(\d{4}-\d{2}-\d{2})(?:\s+\d{2}:\d{2}:\d{2})?\s+"
            r"([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(\d+)$",
            line.strip())
        if mm:
            rows.append((mm.group(1), *[float(x) for x in mm.groups()[1:]]))
    return rows


def parse_stat(md: str, key: str) -> float | None:
    """从 §1/§4.7 关键统计行读取单个数值字段（纯函数）。"""
    m = re.search(rf"-\s*{key}:\s*([-\d.]+)", md)
    return float(m.group(1)) if m else None


def parse_series(md: str, name: str) -> list[tuple[str, float]]:
    """解析 §2 某个指标代码块为 ``[(date, value)]``（新 → 旧；纯函数）。"""
    m = re.search(rf"### {re.escape(name)}\n```\n(.*?)\n```", md, re.S)
    if not m:
        return []
    out = []
    for line in m.group(1).splitlines():
        mm = re.match(r"^(\d{4}-\d{2}-\d{2}):\s*(-?[\d.]+)$", line.strip())
        if mm:
            out.append((mm.group(1), float(mm.group(2))))
    return out


def parse_statement(md: str, idx: int) -> dict[str, list[float | None]]:
    """从 §4.x 的代码块里解析报表为 {行名: [各期数值]}（列序与表头一致，新期在前）。"""
    m = re.search(rf"## 4\.{idx} .*?\n\n```\n(.*?)\n```", md, re.S)
    if not m:
        return {}
    rows: dict[str, list[float | None]] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split(",")
        name = parts[0].strip()
        if not name or name.startswith("20") or set(name) <= set("0123456789-"):
            continue  # 期间表头行
        vals: list[float | None] = []
        for p in parts[1:]:
            p = p.strip()
            try:
                vals.append(float(p))
            except ValueError:
                vals.append(None)
        if vals:
            rows[name] = vals
    return rows


def g(rows: dict, name: str, i: int = 0):
    v = (rows.get(name) or [None] * (i + 1))
    return v[i] if i < len(v) else None


def pct(a, b):
    if a is None or b in (None, 0):
        return None
    return (a / b - 1) * 100


def bn(x, unit="B"):
    return "n/a" if x is None else f"{x / 1e9:,.1f}{unit}"


def _extract_latest_extended(md: str) -> str | None:
    """从 §14 抽取最新盘前/夜盘/盘后读数，供派生层首屏展示。"""
    sec14 = md.find("## 14.")
    if sec14 < 0:
        return None
    sub = md[sec14:]
    m = re.search(r"^\*\*最新扩展时段读数\*\*[:：]\s*(.+)$", sub, re.M)
    return m.group(1).strip() if m else None


def format_hv_summary(hv20: float | None, hv60: float | None = None,
                      pct_1y: float | None = None, lo_1y: float | None = None,
                      hi_1y: float | None = None) -> str | None:
    """拼 HV20/HV60/一年分位摘要（纯格式化；无 HV20 返回 None）。"""
    if hv20 is None:
        return None
    parts = [f"20日年化历史波动率(HV20) {hv20:.2f}%"]
    if hv60 is not None:
        parts.append(f"60日年化(HV60) {hv60:.2f}%")
    if pct_1y is not None and lo_1y is not None and hi_1y is not None:
        parts.append(f"HV20 一年历史分位 {pct_1y:.1f}%（1年区间 {lo_1y:.2f}%~{hi_1y:.2f}%）")
    return " | ".join(parts)


def format_kdj_summary(ks: list, ds: list, js: list) -> list[str]:
    """由 KDJ 三条序列生成摘要行（纯函数；无数据时返回空列表）。"""
    n = min(len(ks), len(ds), len(js))
    if n == 0:
        return []
    lines = [
        "  KDJ(9,3,3): " + " | ".join(
            f"{ks[i][0][5:]} K={ks[i][1]:.2f}/D={ds[i][1]:.2f}/J={js[i][1]:.2f}"
            for i in range(n - 1, -1, -1)
        )
    ]
    k0, d0, j0 = ks[0][1], ds[0][1], js[0][1]
    if n >= 2:
        k1, d1 = ks[1][1], ds[1][1]
        if k1 <= d1 and k0 > d0:
            kd_state = "今日金叉（K 上穿 D）"
        elif k1 >= d1 and k0 < d0:
            kd_state = "今日死叉（K 下穿 D）"
        else:
            kd_state = "K 位于 D 上方" if k0 >= d0 else "K 位于 D 下方"
    else:
        kd_state = "K 位于 D 上方" if k0 >= d0 else "K 位于 D 下方"
    j_zone = "超买区(J>100)" if j0 > 100 else ("超卖区(J<0)" if j0 < 0 else "常态区间(0≤J≤100)")
    lines.append(f"  → KDJ {kd_state}；J={j0:.2f} 处{j_zone}")
    return lines


def _print_kdj_summary(series_fn) -> None:
    """打印 KDJ(9,3,3) 最近序列、K/D 交叉状态与 J 值区间。"""
    lines = format_kdj_summary(series_fn("kdjk"), series_fn("kdjd"), series_fn("kdjj"))
    if lines:
        print("\n".join(lines))


def _print_bull_gate(rows: list, stat_fn, md: str, hv20: float | None) -> None:
    """打印铁律 62 多头评级前置门控（机算硬绑定，防止下行趋势/追高/高波看多误判）。"""
    from wb_analysis._bull_gate import (  # noqa: PLC0415
        evaluate_bull_gate,
        format_bull_gate_block,
        parse_eps_revision_net,
    )

    closes = [r[4] for r in rows if r[4] and r[4] > 0]
    verdict = evaluate_bull_gate(
        closes,
        ret_5d_pct=stat_fn("ret_5d"),
        ret_20d_pct=stat_fn("ret_20d"),
        bench_ret_20d_pct=stat_fn("bench_ret_20d"),
        rs_20d_pct=stat_fn("rs_20d"),
        hv20_pct=hv20,
        eps_rev_net_30d=parse_eps_revision_net(md),
    )
    print("\nA1b. 多头评级前置门控（机算，铁律 62；见 wb_analysis/_bull_gate.py）")
    print(format_bull_gate_block(verdict))


def format_option_oi_walls(md: str, close: float) -> list[str]:
    """把 §11 期权 OI 墙与 Max Pain 渲染成行（纯函数；不可用时返回空列表）。"""
    from wb_analysis._option_levels import parse_oi_walls_summary  # noqa: PLC0415

    w = parse_oi_walls_summary(md)
    if not w or not close or close <= 0:
        return []

    def _fd(val: float | None) -> str:
        return f"{val:.2f}（{(val / close - 1.0) * 100.0:+.2f}%）" if val is not None else "—"

    lines = [
        f"  ⇒ 期权主力到期日 {w['primary_expiry']}（{w['primary_days']}天）OI 墙与 Max Pain（距日线收盘 {close:.2f}）："
        f"Put 支撑墙 {_fd(w['put_wall'])} | Max Pain {_fd(w['max_pain'])} | Call 阻力墙 {_fd(w['call_wall'])}"
    ]
    if any(w[k] is not None for k in ("agg_put_wall", "agg_max_pain", "agg_call_wall")):
        lines.append(
            f"  ⇒ 45天聚合期权结构：Put 支撑墙 {_fd(w['agg_put_wall'])} | "
            f"Max Pain {_fd(w['agg_max_pain'])} | Call 阻力墙 {_fd(w['agg_call_wall'])}"
        )
    return lines


def _print_option_oi_walls(md: str, close: float) -> None:
    """从证据包 §11 摘取机算期权 OI 墙与 Max Pain，并复算相对日线收盘的距离。"""
    lines = format_option_oi_walls(md, close)
    if lines:
        print("\n".join(lines))


def _print_hv_summary(stat_fn) -> float | None:
    """打印 20/60 日年化历史波动率及 HV20 一年历史分位（并返回 HV20 供 VRP 计算）。"""
    hv20 = stat_fn("hv_20d")
    text = format_hv_summary(
        hv20, stat_fn("hv_60d"), stat_fn("hv_20d_pct_1y"),
        stat_fn("hv_20d_min_1y"), stat_fn("hv_20d_max_1y"),
    )
    if text is None:
        return None
    print("  " + text)
    return hv20


def _quote_context(md: str, date: str) -> dict:
    """抽取 A 段需要的价格/时点口径（纯函数）。"""
    close = parse_stat(md, "latest_close")
    _date_probe = ("close_200_sma", "close_10_ema", "rsi", "boll", "atr", "close_50_sma")
    ind_latest_date = next(
        (s[0][0] for n in _date_probe if (s := parse_series(md, n))), date
    )
    m_rt = re.search(r"regularMarketPrice`?\*{0,2}\s*=\s*\*{0,2}([\d.]+)", md)
    m_rtd = re.search(r"实时字段所属常规交易时段：\*{0,2}(\d{4}-\d{2}-\d{2})", md)
    rt_px = float(m_rt.group(1)) if m_rt else None
    rt_date = m_rtd.group(1) if m_rtd else None
    rt_in_progress = bool(
        re.search(r"盘中价（\*\*非收盘\*\*）", md)
        or re.search(r"该 bar \*\*未收盘\*\*", md)
        or re.search(r"采集时点：.*常规交易时段内", md)
    )
    return {
        "close": close,
        "ind_latest_date": ind_latest_date,
        "rt_px": rt_px,
        "rt_date": rt_date,
        "rt_in_progress": rt_in_progress,
    }


def build_price_section(md: str, date: str) -> tuple[list[str], dict]:
    """A 段「价格位置」渲染（纯函数）；返回（行列表, 上下文）。"""
    ctx = _quote_context(md, date)
    close = ctx["close"]
    ind_latest_date = ctx["ind_latest_date"]
    rt_px, rt_date, rt_in_progress = ctx["rt_px"], ctx["rt_date"], ctx["rt_in_progress"]
    lines = [f"\nA. 价格位置（日线末日收盘 {close} @ {ind_latest_date}；指标最新 {ind_latest_date}）"]
    if rt_px is not None and rt_date:
        delta = (rt_px / close - 1) * 100 if close else 0.0
        rt_kind = "盘中价（**非收盘**）" if rt_in_progress else "收盘"
        lines.append(
            f"   ★ 最新交易日（§13 实时字段）：{rt_date} {rt_kind} **{rt_px}**"
            f"（相对日线末日 {close} 为 {delta:+.2f}%）"
        )
        if rt_date != ind_latest_date:
            lines.append(f"   ⚠️ **口径提示**：日线末日（{ind_latest_date}）比最新交易日（{rt_date}）**旧 1 个交易日**。")
            if rt_in_progress:
                lines.append(
                    f"      ⇒ {rt_date} 尚未走完美东 16:00，{rt_px} 只是**盘中读数**："
                    f"⛔ 不得当作收盘价，**不得用作止损 / 目标 / 估值锚点**（铁律 4）。"
                )
                lines.append(
                    f"      ⇒ 本轮**唯一**可用于收盘级判断的价格是日线末日 {ind_latest_date} 的 **{close}**；"
                    f"技术指标同样止于该日。"
                )
            else:
                lines.append(
                    f"      ⇒ **价格类引用（现价/涨跌/赔率/止损）用 {rt_px}（{rt_date}）**；"
                    f"**技术指标用日线末日（{ind_latest_date}）口径**。两者**不可混用**（铁律 4）。"
                )
            lines.append(
                f"      ⇒ 下表「距现价」一列**按日线末日 {close} 计算**；"
                f"若要用最新价，请以 ({rt_px} ÷ 指标值 − 1) 自行重算。"
            )
    if ind_latest_date != date:
        lines.append(f"   ⚠️ 日线末日（{ind_latest_date}）≠ 命令行基准日（{date}）：该收盘价属于 **{ind_latest_date}**。")
    ext_latest = _extract_latest_extended(md)
    if ext_latest:
        lines.append(f"   ★ 最新盘前/夜盘/盘后（§14 扩展时段，仅作事件反应与跳空参照）：{ext_latest}")
    ind = {k: (parse_series(md, k)[0][1] if parse_series(md, k) else None) for k in
           ("close_50_sma", "close_200_sma", "close_10_ema", "vwma", "boll", "boll_ub", "boll_lb")}
    for k, v in ind.items():
        if v:
            diff = close - v
            pct_diff = (close / v - 1) * 100
            lines.append(f"  {k:<13} {v:>9.2f}   距现价 {diff:+8.2f} ({pct_diff:+.3f}%)")
    for k, key in (("52W HIGH", "high_52w"), ("52W LOW", "low_52w")):
        v = parse_stat(md, key)
        if v:
            diff = close - v
            pct_diff = (close / v - 1) * 100
            lines.append(f"  {k:<13} {v:>9.2f}   距现价 {diff:+8.2f} ({pct_diff:+.3f}%)")

    bu, bm, bl = ind["boll_ub"], ind["boll"], ind["boll_lb"]
    if bu and bl and bm:
        band = bu - bl
        lines.append(f"\n  布林带宽 {band:.2f} = {band / bm * 100:.3f}%（中轨口径）")
        lines.append(f"  现价在带内位置 {(close - bl) / band * 100:.2f}%（0=下轨 100=上轨）")
        lines.append(
            f"  距下轨 {close - bl:+.2f}（{(close / bl - 1) * 100:+.3f}%）| "
            f"距上轨 {bu - close:+.2f}（{(close / bu - 1) * 100:+.3f}%）"
        )
    atr = ind.get("atr") or (parse_series(md, "atr")[0][1] if parse_series(md, "atr") else None)
    if atr:
        lines.append(f"  ATR {atr:.2f} = 现价的 {atr / close * 100:.3f}%")
    hv20 = parse_stat(md, "hv_20d")
    hv_text = format_hv_summary(
        hv20, parse_stat(md, "hv_60d"), parse_stat(md, "hv_20d_pct_1y"),
        parse_stat(md, "hv_20d_min_1y"), parse_stat(md, "hv_20d_max_1y"),
    )
    if hv_text:
        lines.append("  " + hv_text)
    lines.append(
        f"  收益 5日 {parse_stat(md, 'ret_5d')}% | 20日 {parse_stat(md, 'ret_20d')}% | "
        f"60日 {parse_stat(md, 'ret_60d')}% | 120日 {parse_stat(md, 'ret_120d')}%"
    )
    if parse_stat(md, "rs_20d") is not None:
        lines.append(
            f"  相对基准({parse_stat(md, 'bench_symbol') or '基准'}) 超额收益 "
            f"5日 {parse_stat(md, 'rs_5d')}% | 20日 {parse_stat(md, 'rs_20d')}%"
        )
    ind["_rows"] = parse_bars(md)
    ctx["ind"] = ind
    ctx["rows"] = ind["_rows"]
    ctx["hv20"] = hv20
    return lines, ctx


def resolve_bar_count(md: str, rows: list, bars_field: float | None) -> tuple[int | None, str]:
    """铁律 24 三态根数判定（纯函数）：字段 → 截断表不可判定 → 完整表行数。"""
    trunc = re.search(r"最近\s*(\d+)\s*根\s*K\s*线", md)
    if bars_field:
        return int(bars_field), "§1 `- bars:` 字段"
    if trunc and int(trunc.group(1)) == len(rows):
        return None, f"**不可判定**（缺 `bars:` 字段，且 K 线表被截断为 {len(rows)} 行）"
    return len(rows), f"K 线表行数 {len(rows)}（无截断标记，视为完整）"


def confirm_expanding_mean(series: list[tuple[str, float]], rows: list,
                           n_bars: int | None) -> tuple[int, bool] | None:
    """expanding-mean 反算校验：若序列是累加均值 E_n=S_n/n，则
    ``close_n = E_n·n − E_{n−1}·(n−1)``。与 K 线表吻合即证实是「上市以来均价」。
    """
    if n_bars is None or len(series) < 2 or not rows:
        return None
    table = {r[0]: r[4] for r in rows}
    hits: list[tuple[float, float]] = []
    for i in range(len(series) - 1):
        n, m = n_bars - i, n_bars - i - 1
        if n <= 0 or m <= 0 or series[i][0] not in table:
            continue
        hits.append((series[i][1] * n - series[i + 1][1] * m, table[series[i][0]]))
    if not hits:
        return None
    ok = all(abs(a - b) <= max(0.02, abs(b) * 5e-4) for a, b in hits)
    return (len(hits), ok)


def build_iron_law_lines(md: str, rows: list, ind: dict,
                         bars_field: float | None) -> list[str]:
    """A2 段「铁律 24 自检」渲染（纯函数）。"""
    n_bars, _bars_src = resolve_bar_count(md, rows, bars_field)
    lines = [f"\nA2. 铁律 24 自检（指标窗口 vs 可用 K 线根数；根数取自 {_bars_src}）"]
    if n_bars is None:
        # 无法判定可用根数时**保持沉默**，不得用截断后的表长冒充真实根数。
        lines.append("  ⚠ 跳过：可用 K 线根数不可判定 ⇒ 本次**不做**铁律 24 判定（不猜、不误报）。")
        lines.append("     ⇒ 若需判定，请用当前版本 `collect.py` 重采（§1 会写 `- bars:` 字段）。")
    _warned: list[str] = []
    for _name, _win in IND_WINDOW.items():
        if n_bars is None:
            break
        _s = parse_series(md, _name)
        _v = ind.get(_name)
        if _v is None and _s:
            _v = _s[0][1]
        if _v is None or n_bars >= _win:
            continue
        _possible = max(0, n_bars - _win + 1)
        _hard = _name in IND_WINDOW_HARD
        _lvl = "铁律 24 真阳性" if _hard else "疑似口径漂移（窗口为源默认值，非名字给出）"
        _warned.append(_name)
        lines.append(
            f"  ⛔ [{_lvl}] {_name}：声称窗口 {_win} 根，但可用 K 线仅 **{n_bars}** 根"
            f" ⇒ 该窗口最多只能产出 {_possible} 个值，**该指标在算术上不存在**。"
        )
        _cf = confirm_expanding_mean(_s, rows, n_bars)
        if _cf:
            _n, _ok = _cf
            lines.append(
                f"     最新值 {_v:.6f}；expanding-mean 反算校验：{_n} 个点"
                + ("**全部与 K 线表吻合** ⇒ 确认为「上市以来累加均值」伪装成固定窗口均线。"
                   if _ok else "**与 K 线表不符** ⇒ 非累加均值，但窗口本身已不可能，仍不得引用。")
            )
        else:
            lines.append(f"     最新值 {_v:.6f}；包内序列点数不足，无法反算均值（需用探针直取日线复算）。")
        lines.append(
            f"     ⇒ 下游**禁止**把它当作「{_win} 日线」用于牛熊分界 / 长线支撑 / "
            f"机构成本线等任何论证（铁律 24）。"
        )
    if n_bars is None:
        pass                       # 已在上面打印「跳过」，此处不再打印任何结论
    elif _warned:
        lines.append(
            f"  ⛔ 自检命中 {len(_warned)} 项：{', '.join(_warned)}（可用 K 线 {n_bars} 根）"
            f" —— 这些指标必须在下游按「不可用」处理。"
        )
    else:
        lines.append(f"  ✓ 未命中：可用 K 线 {n_bars} 根，覆盖全部已声明指标窗口。")
    return lines


def build_recent_bars_lines(rows: list, avg_vol: float | None) -> list[str]:
    """B 段「最近 3 根 K 线」渲染（纯函数）。"""
    lines = ["\nB. 最近 3 根 K 线"]
    prev = rows[-4][4] if len(rows) >= 4 else None
    for d, _o, h, lo, c, v in rows[-3:]:
        rng = h - lo
        chg = f"{(c / prev - 1) * 100:+.2f}%" if (prev and prev > 0) else " n/a"
        pos = f"{(c - lo) / rng * 100:>5.1f}%" if rng > 0 else "  0.0%"
        lines.append(
            f"  {d} 收 {c:>8.2f} 日涨跌 {chg:>7} 振幅 {rng:>6.2f} "
            f"收盘位于日内 {pos}  量 {v / 1e6:>7.2f}M"
        )
        prev = c
    if avg_vol:
        v_latest = rows[-1][5] if rows else None
        ratio_str = f"（最新日量占 20 日均量 {v_latest / avg_vol * 100:.1f}%）" if v_latest else ""
        lines.append(f"  20 日均量 {avg_vol / 1e6:.2f}M {ratio_str}")
    return lines


def build_momentum_lines(rows: list, md: str) -> list[str]:
    """C 段「均线斜率 / MACD / RSI / KDJ」渲染（纯函数）。"""
    lines = ["\nC. 均线斜率 / MACD / RSI / KDJ"]
    for nm in ("close_50_sma", "close_200_sma", "close_10_ema"):
        s = parse_series(md, nm)
        if len(s) >= 2:
            n = len(s) - 1
            lines.append(
                f"  {nm:<13} {s[-1][0]} {s[-1][1]:>9.2f} → {s[0][0]} {s[0][1]:>9.2f}"
                f"  变化 {s[0][1] - s[-1][1]:+.2f} / {n} 交易日 = {(s[0][1] - s[-1][1]) / n:+.2f}/日"
            )
    m_, s_, h_ = parse_series(md, "macd"), parse_series(md, "macds"), parse_series(md, "macdh")
    for i in range(len(m_) - 1, -1, -1):
        lines.append(f"  {m_[i][0]}  MACD {m_[i][1]:>8.3f}  Signal {s_[i][1]:>8.3f}  Hist {h_[i][1]:>8.3f}")
    if m_:
        cur = m_[0][1]
        prev = m_[1][1] if len(m_) >= 2 else None
        if prev is not None and prev >= 0 > cur:
            state = "今日跌破零轴（由正转负）"
        elif prev is not None and prev <= 0 < cur:
            state = "今日上穿零轴（由负转正）"
        elif cur < 0:
            state = "位于零轴下方（本窗口内未发生穿越）"
        else:
            state = "位于零轴上方（本窗口内未发生穿越）"
        lines.append(f"  → MACD {state}（{m_[-1][1]:+.3f} → {m_[0][1]:+.3f}）")
    rs = parse_series(md, "rsi")
    if rs:
        lines.append("  RSI: " + " | ".join(f"{d[5:]} {v:.2f}" for d, v in reversed(rs)))
        # 背离检验：检查价格与 RSI 走势是否同向（严防强行叫底背离）
        if len(rows) >= 2 and len(rs) >= 2:
            p_curr, p_prev = rows[-1][4], rows[-2][4]
            r_curr, r_prev = rs[0][1], rs[1][1]
            if p_curr < p_prev and r_curr < r_prev:
                lines.append(
                    f"  ⚠️ 背离检验：价格创低 ({p_curr:.2f} < {p_prev:.2f}) 且 RSI 走低 "
                    f"({r_curr:.2f} < {r_prev:.2f}) ⇒ **无底背离，属顺势下挫**！严禁误标底背离。"
                )
            elif p_curr < p_prev and r_curr > r_prev:
                lines.append(
                    f"  ★ 背离检验：价格创低 ({p_curr:.2f} < {p_prev:.2f}) 但 RSI 抬高 "
                    f"({r_curr:.2f} > {r_prev:.2f}) ⇒ 出现底背离反弹信号。"
                )
            elif p_curr > p_prev and r_curr < r_prev:
                lines.append(
                    f"  ⚠️ 背离检验：价格走高 ({p_curr:.2f} > {p_prev:.2f}) 但 RSI 降低 "
                    f"({r_curr:.2f} < {r_prev:.2f}) ⇒ 出现顶背离警告。"
                )
    lines.extend(format_kdj_summary(
        parse_series(md, "kdjk"), parse_series(md, "kdjd"), parse_series(md, "kdjj")
    ))
    return lines


def _parse_snapshot(md: str) -> dict[str, float]:
    snap = {}
    for key in ("Market Cap", "PE Ratio (TTM)", "Forward PE", "PEG Ratio", "Price to Book",
                "EPS (TTM)", "Forward EPS", "Dividend Yield", "Beta", "Revenue (TTM)",
                "Net Income", "Profit Margin", "Operating Margin", "Return on Equity",
                "Return on Assets", "Debt to Equity", "Current Ratio", "Book Value",
                "Free Cash Flow", "Gross Profit"):
        m = re.search(rf"^{re.escape(key)}:\s*([-\d.]+)", md, re.M)
        if m:
            snap[key] = float(m.group(1))
    return snap


def build_valuation_lines(md: str, close: float | None, hv20: float | None) -> list[str]:
    """D 段「估值快照 + ERP + IV/VRP + 期权墙」渲染（纯函数）。"""
    lines = ["\nD. 估值快照（§3）+ 口径校验"]
    snap = _parse_snapshot(md)
    for k, v in snap.items():
        lines.append(f"  {k:<22} {v:,.4f}")
    if snap.get("PE Ratio (TTM)") and snap.get("EPS (TTM)"):
        lines.append(
            f"  ⇒ PE(TTM) × EPS(TTM) = "
            f"{snap['PE Ratio (TTM)'] * snap['EPS (TTM)']:.2f}（应≈收盘 {close}）"
        )
    if snap.get("PE Ratio (TTM)") and snap.get("Forward PE"):
        lines.append(
            f"  ⇒ Forward PE {'高于' if snap['Forward PE'] > snap['PE Ratio (TTM)'] else '低于'}"
            f" PE(TTM) —— 前瞻{'更贵' if snap['Forward PE'] > snap['PE Ratio (TTM)'] else '更便宜'}"
        )

    # 宏观贴现与股权风险溢价 (ERP)；解析不到则明确不计算，绝不代入默认利率。
    _ust_blk = re.search(r"### 10y_treasury\n```\n(.*?)```", md, re.S)
    _ust_m = re.search(r"\*\*Latest:\*\*\s*([\d.]+)\s*\(([\d-]+)\)",
                       _ust_blk.group(1) if _ust_blk else "")
    pe_ttm = snap.get("PE Ratio (TTM)")
    if not _ust_m:
        lines.append("  ⚠️ 证据包 §10 未解析到 10y_treasury 的 Latest 值 ⇒ **ERP 不计算**"
                     "（不代入任何默认利率，须按数据缺口登记）")
    elif pe_ttm and pe_ttm > 0:
        ust_10y, ust_date = float(_ust_m.group(1)), _ust_m.group(2)
        ey = 100.0 / pe_ttm
        erp = ey - ust_10y
        lines.append(
            f"  ⇒ 静态盈利收益率 (E/P): {100.0 / pe_ttm:.2f}% "
            f"(= 100 / PE(TTM) {pe_ttm:.2f}) | 10年期美债 DGS10: {ust_10y:.2f}%（FRED，{ust_date}）"
        )
        lines.append(
            f"  ⇒ 股权风险溢价 (ERP): {ey:.2f}% − {ust_10y:.2f}% = {erp:+.2f}pp"
            f"（{'负值：盈利收益率低于无风险利率，股票端未获风险补偿' if erp < 0 else '正值：存在正向风险补偿'}）"
        )

    # 期权波动率敏感度（IV Crush 弹性）：只输出可复算弹性，不假设历史中枢。
    _iv_m = re.search(r"（(\d+)天）ATM IV ([\d.]+)", md)
    if _iv_m:
        _iv_days, _iv = int(_iv_m.group(1)), float(_iv_m.group(2))
        lines.append(
            f"  ⇒ 近月（{_iv_days} 天）ATM IV = {_iv:.2f}%；"
            f"Vega 弹性 ≈ 1/{_iv:.2f} ⇒ IV 每变动 1pp，ATM 权利金约变动 {100.0 / _iv:.2f}%"
        )
        if hv20 is not None:
            lines.append(
                f"  ⇒ 隐含 vs 历史波动率溢价 (VRP = ATM IV − HV20): "
                f"{_iv:.2f}% − {hv20:.2f}% = {_iv - hv20:+.2f}pp"
            )
        if _iv > 50.0:
            lines.append(
                "  ⚠️ 该 IV 处于高位，事件后回落风险显著；"
                "⛔ 本脚本**不假设**任何「历史中枢」，回落幅度须由期权市场定价给出。"
            )
    lines.extend(format_option_oi_walls(md, close))
    return lines


def build_financial_lines(md: str) -> list[str]:
    """E 段「三大报表」渲染（纯函数）。"""
    lines = ["\nE. 三大报表（FY，最新期在前）"]
    inc = parse_statement(md, 1)
    bal = parse_statement(md, 2)
    cfs = parse_statement(md, 3)
    if inc:
        lines.append("  利润表:")
        for name, fmt in (("Total Revenue", bn), ("Cost Of Revenue", bn), ("Gross Profit", bn),
                          ("Research And Development", bn), ("Operating Income", bn),
                          ("Pretax Income", bn), ("Net Income", bn),
                          ("Diluted EPS", lambda x: "n/a" if x is None else f"{x:.2f}")):
            v0, v1 = g(inc, name, 0), g(inc, name, 1)
            if v0 is not None:
                lines.append(
                    f"    {name:<34} {fmt(v0):>12}   YoY "
                    + (f"{pct(v0, v1):+.2f}%" if pct(v0, v1) is not None else "n/a")
                )
        rev0 = g(inc, "Total Revenue", 0)
        gp0, oi0, ni0 = g(inc, "Gross Profit", 0), g(inc, "Operating Income", 0), g(inc, "Net Income", 0)
        if rev0:
            gp_s = f"{gp0 / rev0 * 100:.2f}%" if gp0 is not None else "n/a"
            oi_s = f"{oi0 / rev0 * 100:.2f}%" if oi0 is not None else "n/a"
            ni_s = f"{ni0 / rev0 * 100:.2f}%" if ni0 is not None else "n/a"
            lines.append(f"    毛利率 {gp_s}  营业利润率 {oi_s}  净利率 {ni_s}")
    if bal:
        lines.append("  资产负债表:")
        ta, tl_c, tl_nc = g(bal, "Total Assets", 0), g(bal, "Current Liabilities", 0), \
            g(bal, "Total Non Current Liabilities Net Minority Interest", 0)
        eq = g(bal, "Stockholders Equity", 0)
        for name in ("Total Assets", "Current Assets", "Cash And Cash Equivalents",
                     "Cash Cash Equivalents And Short Term Investments", "Accounts Receivable",
                     "Net PPE", "Goodwill", "Current Liabilities",
                     "Total Non Current Liabilities Net Minority Interest",
                     "Long Term Debt", "Total Debt", "Stockholders Equity",
                     "Retained Earnings", "Working Capital"):
            v0, v1 = g(bal, name, 0), g(bal, name, 1)
            if v0 is not None:
                lines.append(
                    f"    {name:<50} {bn(v0):>12}   YoY "
                    + (f"{pct(v0, v1):+.2f}%" if pct(v0, v1) is not None else "n/a")
                )
        if ta and tl_c is not None and tl_nc is not None and eq:
            tl = tl_c + tl_nc
            lines.append(
                f"    ⇒ 总负债 {bn(tl)}，资产负债率 {tl / ta * 100:.2f}%，"
                f"权益 {bn(eq)}  →  L+E = {bn(tl + eq)} vs 总资产 {bn(ta)}"
                f"（差 {abs(tl + eq - ta) / ta * 100:.3f}%，≈0 即报表自洽）"
            )
            lines.append(f"    ⇒ 负债/权益 = {tl / eq:.3f} 倍（若快照的 Debt to Equity 是百分数需除以 100 对照）")
    if cfs:
        lines.append("  现金流量表:")
        for name in ("Operating Cash Flow", "Capital Expenditure", "Free Cash Flow",
                     "Net Income From Continuing Operations", "Repurchase Of Capital Stock",
                     "Cash Dividends Paid", "Issuance Of Debt", "Repayment Of Debt",
                     "End Cash Position"):
            v0, v1 = g(cfs, name, 0), g(cfs, name, 1)
            if v0 is not None:
                lines.append(
                    f"    {name:<44} {bn(v0):>12}   YoY "
                    + (f"{pct(v0, v1):+.2f}%" if pct(v0, v1) is not None else "n/a")
                )
        ocf, capex, fcf = (g(cfs, "Operating Cash Flow", 0), g(cfs, "Capital Expenditure", 0),
                           g(cfs, "Free Cash Flow", 0))
        ni0 = g(inc, "Net Income", 0) if inc else None
        if ocf is not None and ni0:
            if ni0 < 0:
                # 亏损企业净利与 OCF 同为负，负负得正会算出伪比率，必须声明不适用。
                lines.append(
                    f"    ⇒ 现金流质量 OCF/净利 = N/A（净利为负 {bn(ni0)}，比值口径不适用；OCF={bn(ocf)}）"
                )
            else:
                _r = ocf / ni0
                _verdict = ("利润有现金支撑" if _r >= 1.0
                            else "利润未完全转化为现金，营运资本在占用")
                lines.append(f"    ⇒ 现金流质量 OCF/净利 = {_r:.3f}（{'≥' if _r >= 1.0 else '<'}1：{_verdict}）")
        if fcf is not None and ni0:
            if ni0 < 0:
                lines.append(f"    ⇒ FCF/净利 = N/A（净利为负 {bn(ni0)}，比值口径不适用；FCF={bn(fcf)}）")
            else:
                lines.append(f"    ⇒ FCF/净利 = {fcf / ni0:.3f}")
        if capex is not None and ocf:
            if ocf <= 0:
                lines.append(f"    ⇒ 资本开支/OCF = N/A（OCF 为负 {bn(ocf)}，资本开支由现金储备或外部融资覆盖）")
            else:
                lines.append(f"    ⇒ 资本开支/OCF = {abs(capex) / ocf * 100:.1f}%")
    return lines


def build_insider_lines(md: str, filename: str) -> list[str]:
    """F 段「内部人交易」渲染（纯函数；截断必显式声明）。"""
    lines = ["\nF. 内部人交易"]
    ins = re.search(r"## 8\. 内部人交易\n(.*?)(?=\n## |\Z)", md, re.S)
    if ins:
        body = ins.group(1).strip()
        # ★★ 2026-10-08：凡是截断输出，都必须在输出内标明，不能靠读者猜到。
        lines_body = [line for line in body.splitlines() if line.strip()]
        LIMIT = 22
        lines.extend("  " + line.strip() for line in lines_body[:LIMIT])
        if len(lines_body) > LIMIT:
            lines.append(f"  ... [TRUNCATED: 仅显示前 {LIMIT} 行，本节共 {len(lines_body)} 行]")
            lines.append(
                f"  ... [完整内容见 {filename} §8 —— **不要据本截断视图下结论**（本行的存在就是为了防这一点）]"
            )
    else:
        lines.append("  (无该章节)")
    return lines


def build_channel_health_lines(md: str) -> list[str]:
    """G 段「通道健康度」渲染（纯函数）。"""
    h = re.search(r"## 通道健康度\n(.*?)$", md, re.S)
    if h:
        return ["\nG. " + h.group(1).strip()]
    return []


def report(ticker: str, date: str) -> None:
    p = EV / f"{ticker}_{date}.md"
    if not p.exists():
        print(f"✗ 找不到 {p}")
        return
    md = p.read_text(encoding="utf-8")
    print("=" * 78)
    print(f"{ticker}  基准日 {date}")
    print("=" * 78)

    price_lines, ctx = build_price_section(md, date)
    print("\n".join(price_lines))
    _print_bull_gate(ctx["rows"], lambda key: parse_stat(md, key), md, ctx["hv20"])
    print("\n".join(build_iron_law_lines(md, ctx["rows"], ctx["ind"], parse_stat(md, "bars"))))
    print("\n".join(build_recent_bars_lines(ctx["rows"], parse_stat(md, "avg_vol_20d"))))
    print("\n".join(build_momentum_lines(ctx["rows"], md)))
    print("\n".join(build_valuation_lines(md, ctx["close"], ctx["hv20"])))
    print("\n".join(build_financial_lines(md)))
    print("\n".join(build_insider_lines(md, p.name)))
    health = build_channel_health_lines(md)
    if health:
        print("\n".join(health))
    print("=" * 78)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        raise SystemExit(1)
    pairs = [(sys.argv[1], sys.argv[2])]
    if len(sys.argv) >= 5:
        pairs.append((sys.argv[3], sys.argv[4]))
    for t, d in pairs:
        report(t, d)
