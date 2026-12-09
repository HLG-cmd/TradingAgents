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


def _print_option_oi_walls(md: str, close: float) -> None:
    """从证据包 §11 摘取机算期权 OI 墙与 Max Pain，并复算相对日线收盘的距离。"""
    from wb_analysis._option_levels import parse_oi_walls_summary  # noqa: PLC0415

    w = parse_oi_walls_summary(md)
    if not w or not close or close <= 0:
        return

    def _fd(val: float | None) -> str:
        return f"{val:.2f}（{(val / close - 1.0) * 100.0:+.2f}%）" if val is not None else "—"

    print(
        f"  ⇒ 期权主力到期日 {w['primary_expiry']}（{w['primary_days']}天）OI 墙与 Max Pain（距日线收盘 {close:.2f}）："
        f"Put 支撑墙 {_fd(w['put_wall'])} | Max Pain {_fd(w['max_pain'])} | Call 阻力墙 {_fd(w['call_wall'])}"
    )
    if any(w[k] is not None for k in ("agg_put_wall", "agg_max_pain", "agg_call_wall")):
        print(
            f"  ⇒ 45天聚合期权结构：Put 支撑墙 {_fd(w['agg_put_wall'])} | "
            f"Max Pain {_fd(w['agg_max_pain'])} | Call 阻力墙 {_fd(w['agg_call_wall'])}"
        )


def _print_hv_summary(stat_fn) -> float | None:
    """打印 20/60 日年化历史波动率及 HV20 一年历史分位（并返回 HV20 供 VRP 计算）。"""
    hv20 = stat_fn("hv_20d")
    if hv20 is None:
        return None
    hv60 = stat_fn("hv_60d")
    pct_1y = stat_fn("hv_20d_pct_1y")
    lo_1y = stat_fn("hv_20d_min_1y")
    hi_1y = stat_fn("hv_20d_max_1y")
    parts = [f"20日年化历史波动率(HV20) {hv20:.2f}%"]
    if hv60 is not None:
        parts.append(f"60日年化(HV60) {hv60:.2f}%")
    if pct_1y is not None and lo_1y is not None and hi_1y is not None:
        parts.append(f"HV20 一年历史分位 {pct_1y:.1f}%（1年区间 {lo_1y:.2f}%~{hi_1y:.2f}%）")
    print("  " + " | ".join(parts))
    return hv20


def _print_kdj_summary(series_fn) -> None:
    """打印 KDJ(9,3,3) 最近序列、K/D 交叉状态与 J 值区间。"""
    ks, ds, js = series_fn("kdjk"), series_fn("kdjd"), series_fn("kdjj")
    n = min(len(ks), len(ds), len(js))
    if n == 0:
        return
    print(
        "  KDJ(9,3,3): "
        + " | ".join(
            f"{ks[i][0][5:]} K={ks[i][1]:.2f}/D={ds[i][1]:.2f}/J={js[i][1]:.2f}"
            for i in range(n - 1, -1, -1)
        )
    )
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
    print(f"  → KDJ {kd_state}；J={j0:.2f} 处{j_zone}")


def report(ticker: str, date: str) -> None:
    p = EV / f"{ticker}_{date}.md"
    if not p.exists():
        print(f"✗ 找不到 {p}")
        return
    md = p.read_text(encoding="utf-8")
    print("=" * 78)
    print(f"{ticker}  基准日 {date}")
    print("=" * 78)

    # ---------- 行情与指标 ----------
    def stat(key: str):
        m = re.search(rf"-\s*{key}:\s*([-\d.]+)", md)
        return float(m.group(1)) if m else None

    close = stat("latest_close")

    def series(name: str) -> list[tuple[str, float]]:
        m = re.search(rf"### {re.escape(name)}\n```\n(.*?)\n```", md, re.S)
        if not m:
            return []
        out = []
        for line in m.group(1).splitlines():
            mm = re.match(r"^(\d{4}-\d{2}-\d{2}):\s*(-?[\d.]+)$", line.strip())
            if mm:
                out.append((mm.group(1), float(mm.group(2))))
        return out

    # ★ 2026-10-23 修：原来只从 `close_50_sma` 取日期 —— 该通道一旦为空（bulk 计算瞬时失败后
    #   静默降级到 per-day，SMA-50 全 N/A），这里就退化成 `?`，打印出
    #   「日线末日收盘 320.76 @ ?；指标最新 ?」，下游无法判断该收盘价属于哪一天。
    #   实测 GOOG_2026-10-23 正是这种情形（其余 11 个指标都有值）。
    #   ⇒ 按优先级扫多个指标，取第一个有值序列的日期；全空才回退到命令行基准日。
    _DATE_PROBE = ("close_200_sma", "close_10_ema", "rsi", "boll", "atr", "close_50_sma")
    ind_latest_date = next((s[0][0] for n in _DATE_PROBE if (s := series(n))), date)

    # ★ K 线表只在全文解析一次（B/C 段与铁律 24 自检复用），避免多处扫描漂移
    rows = parse_bars(md)

    # ★★ 2026-09-23 修**贴错标签 + 用过时字段**两处缺陷：
    #   ① 原写法 `收盘 {close} @ {date}` 里 `date` 是**命令行基准日**，不是该收盘价真实日期；
    #   ② `close` 取证据包 L16 的 `latest_close`，而它**持有的是日线末日（可能已过时）的收盘**，
    #      不等于 §13「最新交易日实时收盘补充」里的 `regularMarketPrice`。
    #   实测 GOOG_2026-09-22：latest_close=350.87（实为 9/21），§13 regularMarketPrice=347.41（9/22 收盘），
    #   而 §13 的 regularMarketPreviousClose 正是 350.87 —— 三方印证 latest_close 属 9/21。
    #   ⇒ 必须同时打印「日线末日收盘」与「最新交易日实时收盘」两个数，并显式告警，交由下游选择。
    m_rt = re.search(r"regularMarketPrice`?\*{0,2}\s*=\s*\*{0,2}([\d.]+)", md)
    m_rtd = re.search(r"实时字段所属常规交易时段：\*{0,2}(\d{4}-\d{2}-\d{2})", md)
    rt_px = float(m_rt.group(1)) if m_rt else None
    rt_date = m_rtd.group(1) if m_rtd else None
    # ★ 2026-11-10 修：§13 在**盘中采集**时给出的是瞬时价，此处原写法无条件叫「收盘」，
    #   等于把 13:25 ET 的盘中价写成「2026-11-10 收盘」，并建议把它用于「止损」——
    #   正是铁律 4 要防的双口径混用（实测 NVDA 2026-11-10：13:25 采集，167.47）。
    #   判据取自 §13 自己的时点结论，不另猜时钟。
    rt_in_progress = bool(
        re.search(r"盘中价（\*\*非收盘\*\*）", md)
        or re.search(r"该 bar \*\*未收盘\*\*", md)
        or re.search(r"采集时点：.*常规交易时段内", md)
    )
    print(f"\nA. 价格位置（日线末日收盘 {close} @ {ind_latest_date}；指标最新 {ind_latest_date}）")
    if rt_px is not None and rt_date:
        delta = (rt_px / close - 1) * 100 if close else 0.0
        rt_kind = "盘中价（**非收盘**）" if rt_in_progress else "收盘"
        print(f"   ★ 最新交易日（§13 实时字段）：{rt_date} {rt_kind} **{rt_px}**（相对日线末日 {close} 为 {delta:+.2f}%）")
        if rt_date != ind_latest_date:
            print(f"   ⚠️ **口径提示**：日线末日（{ind_latest_date}）比最新交易日（{rt_date}）**旧 1 个交易日**。")
            if rt_in_progress:
                print(f"      ⇒ {rt_date} 尚未走完美东 16:00，{rt_px} 只是**盘中读数**："
                      f"⛔ 不得当作收盘价，**不得用作止损 / 目标 / 估值锚点**（铁律 4）。")
                print(f"      ⇒ 本轮**唯一**可用于收盘级判断的价格是日线末日 {ind_latest_date} 的 **{close}**；"
                      f"技术指标同样止于该日。")
            else:
                print(f"      ⇒ **价格类引用（现价/涨跌/赔率/止损）用 {rt_px}（{rt_date}）**；"
                      f"**技术指标用日线末日（{ind_latest_date}）口径**。两者**不可混用**（铁律 4）。")
            print(f"      ⇒ 下表「距现价」一列**按日线末日 {close} 计算**；若要用最新价，请以 ({rt_px} ÷ 指标值 − 1) 自行重算。")
    if ind_latest_date != date:
        print(f"   ⚠️ 日线末日（{ind_latest_date}）≠ 命令行基准日（{date}）：该收盘价属于 **{ind_latest_date}**。")
    ext_latest = _extract_latest_extended(md)
    if ext_latest:
        print(f"   ★ 最新盘前/夜盘/盘后（§14 扩展时段，仅作事件反应与跳空参照）：{ext_latest}")
    IND = {k: (series(k)[0][1] if series(k) else None) for k in
           ("close_50_sma", "close_200_sma", "close_10_ema", "vwma", "boll", "boll_ub", "boll_lb")}
    for k, v in IND.items():
        if v:
            diff = close - v
            pct_diff = (close / v - 1) * 100
            print(f"  {k:<13} {v:>9.2f}   距现价 {diff:+8.2f} ({pct_diff:+.3f}%)")
    for k, key in (("52W HIGH", "high_52w"), ("52W LOW", "low_52w")):
        v = stat(key)
        if v:
            diff = close - v
            pct_diff = (close / v - 1) * 100
            print(f"  {k:<13} {v:>9.2f}   距现价 {diff:+8.2f} ({pct_diff:+.3f}%)")

    bu, bm, bl = IND["boll_ub"], IND["boll"], IND["boll_lb"]
    if bu and bl and bm:
        band = bu - bl
        print(f"\n  布林带宽 {band:.2f} = {band / bm * 100:.3f}%（中轨口径）")
        print(f"  现价在带内位置 {(close - bl) / band * 100:.2f}%（0=下轨 100=上轨）")
        print(f"  距下轨 {close - bl:+.2f}（{(close / bl - 1) * 100:+.3f}%）| "
              f"距上轨 {bu - close:+.2f}（{(close / bu - 1) * 100:+.3f}%）")
    atr = IND.get("atr") or (series("atr")[0][1] if series("atr") else None)
    if atr:
        print(f"  ATR {atr:.2f} = 现价的 {atr / close * 100:.3f}%")
    hv20 = _print_hv_summary(stat)
    print(f"  收益 5日 {stat('ret_5d')}% | 20日 {stat('ret_20d')}% | "
          f"60日 {stat('ret_60d')}% | 120日 {stat('ret_120d')}%")
    if stat("rs_20d") is not None:
        print(f"  相对基准({stat('bench_symbol') or '基准'}) 超额收益 5日 {stat('rs_5d')}% | 20日 {stat('rs_20d')}%")
    _print_bull_gate(rows, stat, md, hv20)

    # ── 铁律 24 自检：可用 K 线根数 vs 指标窗口 ──────────────────────────
    #   ⚠️ 根数**必须**取自 §1 的 `- bars:` 字段，不能用 K 线表行数：
    #      证据包 §1 只显示「最近 20 根 K 线」，指标序列也只给最近 5 个点 ——
    #      拿表长当根数会让**所有**标的都误报（20 < 50/200）。
    #   ★ 2026-10-12 修：原实现「缺 `bars:` 字段就退回 `len(rows)`」是个**假阳性源** ——
    #      旧版证据包（如 GOOG_2026-10-10）确实没有该字段，而表恒为 20 行
    #      ⇒ 会对**长历史标的**报出「50 日线、200 日线都不存在」的假警报。
    #      故改为三态：有字段 ⇒ 用它；无字段但表带截断标记 ⇒ **无法判定，明确跳过**；
    #      无字段且无截断标记 ⇒ 才可用表长（视表为完整）。
    _barsf = stat("bars")
    _trunc = re.search(r"最近\s*(\d+)\s*根\s*K\s*线", md)
    n_bars: int | None
    if _barsf:
        n_bars = int(_barsf)
        _bars_src = "§1 `- bars:` 字段"
    elif _trunc and int(_trunc.group(1)) == len(rows):
        n_bars = None
        _bars_src = f"**不可判定**（缺 `bars:` 字段，且 K 线表被截断为 {len(rows)} 行）"
    else:
        n_bars = len(rows)
        _bars_src = f"K 线表行数 {len(rows)}（无截断标记，视为完整）"

    def _confirm_expanding_mean(name: str) -> tuple[int, bool] | None:
        """用 expanding-mean 反算校验：若序列是累加均值 E_n=S_n/n，则
        ``close_n = E_n·n − E_{n−1}·(n−1)``。反算出的收盘若与 K 线表吻合，
        即证实该序列是「上市以来均价」而非固定窗口均线。
        返回 (参与比对的点数, 是否全部吻合)，无法比对时返回 None。
        """
        s = series(name)          # 新 → 旧
        if len(s) < 2 or not rows:
            return None
        table = {r[0]: r[4] for r in rows}
        hits: list[tuple[float, float]] = []
        for i in range(len(s) - 1):
            n, m = n_bars - i, n_bars - i - 1
            if n <= 0 or m <= 0 or s[i][0] not in table:
                continue
            hits.append((s[i][1] * n - s[i + 1][1] * m, table[s[i][0]]))
        if not hits:
            return None
        ok = all(abs(a - b) <= max(0.02, abs(b) * 5e-4) for a, b in hits)
        return (len(hits), ok)

    _warned: list[str] = []
    print(f"\nA2. 铁律 24 自检（指标窗口 vs 可用 K 线根数；根数取自 {_bars_src}）")
    if n_bars is None:
        # 无法判定可用根数时**保持沉默**，不得用截断后的表长冒充真实根数
        # （那会把长历史标的一律误报成「指标不存在」）——比不报更危险。
        print("  ⚠ 跳过：可用 K 线根数不可判定 ⇒ 本次**不做**铁律 24 判定（不猜、不误报）。")
        print("     ⇒ 若需判定，请用当前版本 `collect.py` 重采（§1 会写 `- bars:` 字段）。")
    for _name, _win in IND_WINDOW.items():
        if n_bars is None:
            break
        _s = series(_name)
        _v = IND.get(_name)
        if _v is None and _s:
            _v = _s[0][1]
        if _v is None or n_bars >= _win:
            continue
        # 窗口 W 下、B 根 K 线最多能产出 max(0, B−W+1) 个值；B < W 时为 0。
        # ⇒ 只要取到了值，就**已经**在算术上不可能 ⇒ 直接判真阳性（硬窗口）。
        _possible = max(0, n_bars - _win + 1)
        _hard = _name in IND_WINDOW_HARD
        _lvl = "铁律 24 真阳性" if _hard else "疑似口径漂移（窗口为源默认值，非名字给出）"
        _warned.append(_name)
        print(f"  ⛔ [{_lvl}] {_name}：声称窗口 {_win} 根，但可用 K 线仅 **{n_bars}** 根"
              f" ⇒ 该窗口最多只能产出 {_possible} 个值，**该指标在算术上不存在**。")
        _cf = _confirm_expanding_mean(_name)
        if _cf:
            _n, _ok = _cf
            print(f"     最新值 {_v:.6f}；expanding-mean 反算校验：{_n} 个点"
                  + ("**全部与 K 线表吻合** ⇒ 确认为「上市以来累加均值」伪装成固定窗口均线。"
                     if _ok else "**与 K 线表不符** ⇒ 非累加均值，但窗口本身已不可能，仍不得引用。"))
        else:
            print(f"     最新值 {_v:.6f}；包内序列点数不足，无法反算均值（需用探针直取日线复算）。")
        print(f"     ⇒ 下游**禁止**把它当作「{_win} 日线」用于牛熊分界 / 长线支撑 / "
              f"机构成本线等任何论证（铁律 24）。")
    if n_bars is None:
        pass                       # 已在上面打印「跳过」，此处不再打印任何结论
    elif _warned:
        print(f"  ⛔ 自检命中 {len(_warned)} 项：{', '.join(_warned)}（可用 K 线 {n_bars} 根）"
              f" —— 这些指标必须在下游按「不可用」处理。")
    else:
        print(f"  ✓ 未命中：可用 K 线 {n_bars} 根，覆盖全部已声明指标窗口。")

    print("\nB. 最近 3 根 K 线")
    prev = rows[-4][4] if len(rows) >= 4 else None
    for d, _o, h, lo, c, v in rows[-3:]:
        rng = h - lo
        chg = f"{(c / prev - 1) * 100:+.2f}%" if (prev and prev > 0) else " n/a"
        pos = f"{(c - lo) / rng * 100:>5.1f}%" if rng > 0 else "  0.0%"
        print(f"  {d} 收 {c:>8.2f} 日涨跌 {chg:>7} 振幅 {rng:>6.2f} "
              f"收盘位于日内 {pos}  量 {v / 1e6:>7.2f}M")
        prev = c
    av = stat("avg_vol_20d")
    if av:
        v_latest = rows[-1][5] if rows else None
        ratio_str = f"（最新日量占 20 日均量 {v_latest / av * 100:.1f}%）" if v_latest else ""
        print(f"  20 日均量 {av / 1e6:.2f}M {ratio_str}")

    print("\nC. 均线斜率 / MACD / RSI / KDJ")
    for nm in ("close_50_sma", "close_200_sma", "close_10_ema"):
        s = series(nm)
        if len(s) >= 2:
            n = len(s) - 1
            print(f"  {nm:<13} {s[-1][0]} {s[-1][1]:>9.2f} → {s[0][0]} {s[0][1]:>9.2f}"
                  f"  变化 {s[0][1] - s[-1][1]:+.2f} / {n} 交易日 = {(s[0][1] - s[-1][1]) / n:+.2f}/日")
    m_, s_, h_ = series("macd"), series("macds"), series("macdh")
    for i in range(len(m_) - 1, -1, -1):
        print(f"  {m_[i][0]}  MACD {m_[i][1]:>8.3f}  Signal {s_[i][1]:>8.3f}  Hist {h_[i][1]:>8.3f}")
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
        print(f"  → MACD {state}（{m_[-1][1]:+.3f} → {m_[0][1]:+.3f}）")
    rs = series("rsi")
    if rs:
        print("  RSI: " + " | ".join(f"{d[5:]} {v:.2f}" for d, v in reversed(rs)))
        # 背离检验：检查价格与 RSI 走势是否同向（严防强行叫底背离）
        if len(rows) >= 2 and len(rs) >= 2:
            p_curr, p_prev = rows[-1][4], rows[-2][4]
            r_curr, r_prev = rs[0][1], rs[1][1]
            if p_curr < p_prev and r_curr < r_prev:
                print(f"  ⚠️ 背离检验：价格创低 ({p_curr:.2f} < {p_prev:.2f}) 且 RSI 走低 ({r_curr:.2f} < {r_prev:.2f}) ⇒ **无底背离，属顺势下挫**！严禁误标底背离。")
            elif p_curr < p_prev and r_curr > r_prev:
                print(f"  ★ 背离检验：价格创低 ({p_curr:.2f} < {p_prev:.2f}) 但 RSI 抬高 ({r_curr:.2f} > {r_prev:.2f}) ⇒ 出现底背离反弹信号。")
            elif p_curr > p_prev and r_curr < r_prev:
                print(f"  ⚠️ 背离检验：价格走高 ({p_curr:.2f} > {p_prev:.2f}) 但 RSI 降低 ({r_curr:.2f} < {r_prev:.2f}) ⇒ 出现顶背离警告。")
    _print_kdj_summary(series)

    # ---------- 基本面快照 ----------
    print("\nD. 估值快照（§3）+ 口径校验")
    snap = {}
    for key in ("Market Cap", "PE Ratio (TTM)", "Forward PE", "PEG Ratio", "Price to Book",
                "EPS (TTM)", "Forward EPS", "Dividend Yield", "Beta", "Revenue (TTM)",
                "Net Income", "Profit Margin", "Operating Margin", "Return on Equity",
                "Return on Assets", "Debt to Equity", "Current Ratio", "Book Value",
                "Free Cash Flow", "Gross Profit"):
        m = re.search(rf"^{re.escape(key)}:\s*([-\d.]+)", md, re.M)
        if m:
            snap[key] = float(m.group(1))
    for k, v in snap.items():
        print(f"  {k:<22} {v:,.4f}")
    if snap.get("PE Ratio (TTM)") and snap.get("EPS (TTM)"):
        print(f"  ⇒ PE(TTM) × EPS(TTM) = "
              f"{snap['PE Ratio (TTM)'] * snap['EPS (TTM)']:.2f}（应≈收盘 {close}）")
    if snap.get("PE Ratio (TTM)") and snap.get("Forward PE"):
        print(f"  ⇒ Forward PE {'高于' if snap['Forward PE'] > snap['PE Ratio (TTM)'] else '低于'}"
              f" PE(TTM) —— 前瞻{'更贵' if snap['Forward PE'] > snap['PE Ratio (TTM)'] else '更便宜'}")

    # 宏观贴现与股权风险溢价 (ERP)
    # ⚠️ 2026-10-31 修：原实现用 `## 10. 美国国债收益率` 定位 DGS10，但证据包 §10 的真实标题是
    #    `## 10. 宏观经济指标（FRED）` ⇒ 正则**永远不匹配**，于是 `else 5.05` 把 5.05% 这个
    #    凭空写死的值当成真实美债利率打印出去。这是「静默兜底 = 编造数字」，比缺数更危险。
    #    现改为与 `_derive_ndx.py` 同一套解析：定位 `### 10y_treasury` 段，取 `**Latest:** 值 (日期)`；
    #    解析不到就**明确宣告不计算**，绝不代入任何默认值。
    _ust_blk = re.search(r"### 10y_treasury\n```\n(.*?)```", md, re.S)
    _ust_m = re.search(r"\*\*Latest:\*\*\s*([\d.]+)\s*\(([\d-]+)\)",
                       _ust_blk.group(1) if _ust_blk else "")
    pe_ttm = snap.get("PE Ratio (TTM)")
    if not _ust_m:
        print("  ⚠️ 证据包 §10 未解析到 10y_treasury 的 Latest 值 ⇒ **ERP 不计算**"
              "（不代入任何默认利率，须按数据缺口登记）")
    elif pe_ttm and pe_ttm > 0:
        ust_10y, ust_date = float(_ust_m.group(1)), _ust_m.group(2)
        ey = 100.0 / pe_ttm
        erp = ey - ust_10y
        print(f"  ⇒ 静态盈利收益率 (E/P): {100.0 / pe_ttm:.2f}% "
              f"(= 100 / PE(TTM) {pe_ttm:.2f}) | 10年期美债 DGS10: {ust_10y:.2f}%（FRED，{ust_date}）")
        print(f"  ⇒ 股权风险溢价 (ERP): {ey:.2f}% − {ust_10y:.2f}% = {erp:+.2f}pp"
              f"（{'负值：盈利收益率低于无风险利率，股票端未获风险补偿' if erp < 0 else '正值：存在正向风险补偿'}）")

    # 期权波动率敏感度（IV Crush 弹性）
    # ⚠️ 2026-10-31 修：原实现拿 `35.0` 当「历史中枢」做均值回归目标 —— 该数字无任何来源。
    #    现只输出**可复算的 Vega 弹性**（ATM 期权价值 ∝ σ，故 dV/V ≈ dσ/σ），
    #    并明确声明不假设任何中枢水平，回归目标须由期权市场自身定价给出。
    _iv_m = re.search(r"（(\d+)天）ATM IV ([\d.]+)", md)
    if _iv_m:
        _iv_days, _iv = int(_iv_m.group(1)), float(_iv_m.group(2))
        print(f"  ⇒ 近月（{_iv_days} 天）ATM IV = {_iv:.2f}%；"
              f"Vega 弹性 ≈ 1/{_iv:.2f} ⇒ IV 每变动 1pp，ATM 权利金约变动 {100.0 / _iv:.2f}%")
        if hv20 is not None:
            print(f"  ⇒ 隐含 vs 历史波动率溢价 (VRP = ATM IV − HV20): "
                  f"{_iv:.2f}% − {hv20:.2f}% = {_iv - hv20:+.2f}pp")
        if _iv > 50.0:
            print("  ⚠️ 该 IV 处于高位，事件后回落风险显著；"
                  "⛔ 本脚本**不假设**任何「历史中枢」，回落幅度须由期权市场定价给出。")
    _print_option_oi_walls(md, close)

    # ---------- 财务报表 ----------
    print("\nE. 三大报表（FY，最新期在前）")
    inc = parse_statement(md, 1)
    bal = parse_statement(md, 2)
    cfs = parse_statement(md, 3)
    if inc:
        print("  利润表:")
        for name, fmt in (("Total Revenue", bn), ("Cost Of Revenue", bn), ("Gross Profit", bn),
                          ("Research And Development", bn), ("Operating Income", bn),
                          ("Pretax Income", bn), ("Net Income", bn),
                          ("Diluted EPS", lambda x: "n/a" if x is None else f"{x:.2f}")):
            v0, v1 = g(inc, name, 0), g(inc, name, 1)
            if v0 is not None:
                print(f"    {name:<34} {fmt(v0):>12}   YoY {pct(v0, v1) if pct(v0, v1) is None else f'{pct(v0, v1):+.2f}%'}")
        rev0 = g(inc, "Total Revenue", 0)
        gp0, oi0, ni0 = g(inc, "Gross Profit", 0), g(inc, "Operating Income", 0), g(inc, "Net Income", 0)
        if rev0:
            gp_s = f"{gp0 / rev0 * 100:.2f}%" if gp0 is not None else "n/a"
            oi_s = f"{oi0 / rev0 * 100:.2f}%" if oi0 is not None else "n/a"
            ni_s = f"{ni0 / rev0 * 100:.2f}%" if ni0 is not None else "n/a"
            print(f"    毛利率 {gp_s}  营业利润率 {oi_s}  净利率 {ni_s}")
    if bal:
        print("  资产负债表:")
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
                print(f"    {name:<50} {bn(v0):>12}   YoY {pct(v0, v1) if pct(v0, v1) is None else f'{pct(v0, v1):+.2f}%'}")
        if ta and tl_c is not None and tl_nc is not None and eq:
            tl = tl_c + tl_nc
            print(f"    ⇒ 总负债 {bn(tl)}，资产负债率 {tl / ta * 100:.2f}%，"
                  f"权益 {bn(eq)}  →  L+E = {bn(tl + eq)} vs 总资产 {bn(ta)}"
                  f"（差 {abs(tl + eq - ta) / ta * 100:.3f}%，≈0 即报表自洽）")
            print(f"    ⇒ 负债/权益 = {tl / eq:.3f} 倍（若快照的 Debt to Equity 是百分数需除以 100 对照）")
    if cfs:
        print("  现金流量表:")
        for name in ("Operating Cash Flow", "Capital Expenditure", "Free Cash Flow",
                     "Net Income From Continuing Operations", "Repurchase Of Capital Stock",
                     "Cash Dividends Paid", "Issuance Of Debt", "Repayment Of Debt",
                     "End Cash Position"):
            v0, v1 = g(cfs, name, 0), g(cfs, name, 1)
            if v0 is not None:
                print(f"    {name:<44} {bn(v0):>12}   YoY {pct(v0, v1) if pct(v0, v1) is None else f'{pct(v0, v1):+.2f}%'}")
        ocf, capex, fcf = (g(cfs, "Operating Cash Flow", 0), g(cfs, "Capital Expenditure", 0),
                           g(cfs, "Free Cash Flow", 0))
        ni0 = g(inc, "Net Income", 0) if inc else None
        if ocf is not None and ni0:
            if ni0 < 0:
                # 2026-12-01 ANT 实测：亏损企业净利与 OCF 同为负，负负得正会算出 0.063
                # 并误判为「利润未完全转化为现金」，必须声明比值不适用。
                print(f"    ⇒ 现金流质量 OCF/净利 = N/A（净利为负 {bn(ni0)}，比值口径不适用；OCF={bn(ocf)}）")
            else:
                # ★ 2026-10-30：括号里的判读**必须随数值变化**。原文无条件印
                #   「（>1 说明利润有现金支撑）」，实测 NVDA 为 0.856（<1）时，
                #   括号在说反话 —— 读者会以为利润有现金支撑，实际是营运资本在吃现金。
                _r = ocf / ni0
                _verdict = ("利润有现金支撑" if _r >= 1.0
                            else "利润未完全转化为现金，营运资本在占用")
                print(f"    ⇒ 现金流质量 OCF/净利 = {_r:.3f}（{'≥' if _r >= 1.0 else '<'}1：{_verdict}）")
        if fcf is not None and ni0:
            if ni0 < 0:
                print(f"    ⇒ FCF/净利 = N/A（净利为负 {bn(ni0)}，比值口径不适用；FCF={bn(fcf)}）")
            else:
                print(f"    ⇒ FCF/净利 = {fcf / ni0:.3f}")
        if capex is not None and ocf:
            if ocf <= 0:
                print(f"    ⇒ 资本开支/OCF = N/A（OCF 为负 {bn(ocf)}，资本开支由现金储备或外部融资覆盖）")
            else:
                print(f"    ⇒ 资本开支/OCF = {abs(capex) / ocf * 100:.1f}%")

    # ---------- 内部人 ----------
    print("\nF. 内部人交易")
    ins = re.search(r"## 8\. 内部人交易\n(.*?)(?=\n## |\Z)", md, re.S)
    if ins:
        body = ins.group(1).strip()
        # ★★ 2026-10-08：这里**必须**声明自己截断过。
        #    血泪：本函数为省版面只打印前 22 行，却**没有任何"已截断"字样**，
        #    于是被当成了完整事实 —— 简报据此写「内部人只有 2 笔带价卖出」，
        #    而证据包 §8 实际有 **150 行 / 44 笔 / $77,494,297**（差 22 倍）。
        #    两位分析师各自独立复核后才发现 ⇒ 已作为铁律 6 的实例记档。
        #    ⇒ 凡是"截断输出"，都必须在**输出内**标明，不能靠读者猜到。
        lines = [line for line in body.splitlines() if line.strip()]
        LIMIT = 22
        print("\n".join("  " + line.strip() for line in lines[:LIMIT]))
        if len(lines) > LIMIT:
            print(f"  ... [TRUNCATED: 仅显示前 {LIMIT} 行，本节共 {len(lines)} 行]")
            print(f"  ... [完整内容见 {p.name} §8 —— **不要据本截断视图下结论**（本行的存在就是为了防这一点）]")
    else:
        print("  (无该章节)")

    # ---------- 通道健康度 ----------
    h = re.search(r"## 通道健康度\n(.*?)$", md, re.S)
    if h:
        print("\nG. " + h.group(1).strip().replace("\n", "\n"))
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
