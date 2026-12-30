# lifecycle: reusable
# created: 2026-12-30
# usage: from quant.radar_backtest_html import render_backtest_html, export_backtest_csvs   （库；由 quant/radar_backtest.py 调用）
"""机构级双市场 PIT 回测报告：零外部依赖单页交互 HTML + UTF-8-SIG CSV 导出器。

完整可视化全部 7 项机构回测验收维度：
1. 逐自然年收益率与超额 Alpha 表（2019–2026）；
2. 相对沪深 300 / 标普 500 全收益基准的费前/费后/时机门控多曲线 SVG；
3. 最大回撤与精确恢复时间 + 水下回撤曲线 SVG；
4. 胜率、盈亏比、年化换手率与成本拖累 KPI 卡；
5. 严格时点财报纪律声明（SEC `filed<=T` / 东财 `NOTICE_DATE<=T`）；
6. 退市/暴雷压力样本池与残余幸存者偏差诚实披露；
7. 样本内（IS）vs 样本外（OOS）锁参检验与过拟合告警。
"""
from __future__ import annotations

import csv
import html
from pathlib import Path
from typing import Any

import pandas as pd

from wb_analysis import _clock

_CSS = """
:root {
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Microsoft YaHei", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  --bg: #f8fafc; --card: #ffffff; --text: #0f172a; --muted: #64748b;
  --border: #e2e8f0; --accent: #2563eb; --accent-bg: #eff6ff;
  --green: #059669; --green-bg: #ecfdf5; --amber: #d97706; --amber-bg: #fffbeb;
  --red: #dc2626; --red-bg: #fef2f2; --code-bg: #f1f5f9;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b101b; --card: #131c2e; --text: #f1f5f9; --muted: #94a3b8;
    --border: #25324a; --accent: #3b82f6; --accent-bg: #172554;
    --green: #10b981; --green-bg: #052e23; --amber: #f59e0b; --amber-bg: #3b2407;
    --red: #f87171; --red-bg: #3b1116; --code-bg: #1e293b;
  }
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: var(--font-sans); background: var(--bg); color: var(--text); line-height: 1.55; font-size: 14px; }
.wrap { max-width: 1360px; margin: 0 auto; padding: 1.25rem 1.5rem 3rem; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 1.2rem 1.4rem; margin-bottom: 1rem; }
h1 { font-size: 1.48rem; font-weight: 800; }
h2 { font-size: 1.06rem; font-weight: 700; margin-bottom: 0.7rem; }
.meta { color: var(--muted); font-size: 0.84rem; margin-top: 0.25rem; }
.alert { padding: 0.75rem 1rem; border-radius: 8px; border: 1px solid var(--border); font-size: 0.84rem; margin-top: 0.7rem; }
.alert-amber { background: var(--amber-bg); }
.alert-red { background: var(--red-bg); }
.alert-green { background: var(--green-bg); }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 0.75rem; margin: 0.9rem 0; }
.kpi { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 0.85rem 1rem; }
.kpi-l { color: var(--muted); font-size: 0.78rem; }
.kpi-v { font-size: 1.45rem; font-weight: 800; font-family: var(--font-mono); margin-top: 0.15rem; }
.kpi-s { color: var(--muted); font-size: 0.76rem; margin-top: 0.15rem; }
.pos { color: var(--green); }
.neg { color: var(--red); }
table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
th, td { padding: 0.56rem 0.68rem; border-bottom: 1px solid var(--border); text-align: left; }
th { background: var(--code-bg); color: var(--muted); font-weight: 700; }
.num { font-family: var(--font-mono); text-align: right; white-space: nowrap; }
.pill { display: inline-block; padding: 0.12rem 0.5rem; border-radius: 999px; font-size: 0.75rem; font-weight: 700; }
.p-g { background: var(--green-bg); color: var(--green); }
.p-r { background: var(--red-bg); color: var(--red); }
.p-a { background: var(--amber-bg); color: var(--amber); }
.p-b { background: var(--accent-bg); color: var(--accent); }
.legend { display: flex; gap: 1rem; flex-wrap: wrap; font-size: 0.82rem; margin-bottom: 0.5rem; color: var(--muted); }
.sw { display: inline-block; width: 12px; height: 3px; vertical-align: middle; margin-right: 5px; }
svg { width: 100%; height: auto; display: block; }
details summary { cursor: pointer; font-weight: 700; padding: 0.35rem 0; }
"""


def _fmt_pct(v: float | None, signed: bool = True) -> str:
    if v is None:
        return "—"
    return f"{v:+.2f}%" if signed else f"{v:.2f}%"


def _cls(v: float | None) -> str:
    if v is None:
        return ""
    return "pos" if v >= 0 else "neg"


def _svg_equity_chart(
    series_list: list[tuple[str, str, pd.Series]],
    split_date: str,
    *,
    is_dd: bool = False,
) -> str:
    """零依赖内联 SVG 净值 / 水下回撤多曲线图（纯函数）。"""
    valid = [(lbl, col, s.dropna()) for lbl, col, s in series_list if s is not None and len(s.dropna()) >= 2]
    if not valid:
        return '<div class="meta">无足够净值点绘制曲线</div>'
    base_idx = valid[0][2].index
    # 下采样至 ≤220 点保持 SVG 轻量清晰
    step = max(1, len(base_idx) // 220)
    idx_sub = base_idx[::step]
    if idx_sub[-1] != base_idx[-1]:
        idx_sub = idx_sub.append(pd.Index([base_idx[-1]]))

    aligned: list[tuple[str, str, list[float]]] = []
    all_v: list[float] = []
    for lbl, col, s in valid:
        al = s.reindex(idx_sub).ffill().bfill()
        if is_dd:
            arr = al.to_numpy(dtype=float)
            rm = pd.Series(arr).cummax().to_numpy()
            ys = [float((v / m - 1.0) * 100.0) if m > 0 else 0.0 for v, m in zip(arr, rm)]
        else:
            ys = [float(v) for v in al.to_numpy(dtype=float)]
        aligned.append((lbl, col, ys))
        all_v.extend(ys)

    w, h = 980, 270 if not is_dd else 175
    pl, pr, pt, pb = 58, 22, 16, 28
    pw, ph = w - pl - pr, h - pt - pb
    vmin, vmax = min(all_v), max(all_v)
    if vmax - vmin < 1e-6:
        vmax = vmin + 1.0
    pad = (vmax - vmin) * 0.06
    ymin, ymax = (vmin - pad, 0.5) if is_dd else (vmin - pad, vmax + pad)

    def _xy(i: int, v: float) -> tuple[float, float]:
        x = pl + (i / max(len(idx_sub) - 1, 1)) * pw
        y = pt + (1.0 - (v - ymin) / max(ymax - ymin, 1e-9)) * ph
        return round(x, 1), round(y, 1)

    grid: list[str] = []
    for k in range(5):
        yv = ymin + (ymax - ymin) * k / 4.0
        _, gy = _xy(0, yv)
        grid.append(f'<line x1="{pl}" y1="{gy}" x2="{w - pr}" y2="{gy}" stroke="var(--border)" stroke-dasharray="3,3"/>')
        lbl_y = f"{yv:.1f}%" if is_dd else f"{yv:.2f}x"
        grid.append(f'<text x="{pl - 8}" y="{gy + 4}" text-anchor="end" font-size="11" fill="var(--muted)">{lbl_y}</text>')

    # OOS 样本外分割竖线
    sp_ts = pd.Timestamp(split_date)
    sp_pos = int(idx_sub.searchsorted(sp_ts))
    oos_line = ""
    if 0 < sp_pos < len(idx_sub):
        sx, _ = _xy(sp_pos, ymin)
        oos_line = (
            f'<line x1="{sx}" y1="{pt}" x2="{sx}" y2="{h - pb}" stroke="var(--amber)" stroke-width="1.5" stroke-dasharray="5,4"/>'
            f'<text x="{sx + 5}" y="{pt + 12}" font-size="11" fill="var(--amber)" font-weight="700">样本外 OOS ({html.escape(split_date)}) →</text>'
        )

    # X 轴年份刻度
    x_ticks: list[str] = []
    seen_y: set[int] = set()
    for i, ts in enumerate(idx_sub):
        yr = pd.Timestamp(ts).year
        if yr not in seen_y:
            seen_y.add(yr)
            tx, _ = _xy(i, ymin)
            x_ticks.append(f'<text x="{tx}" y="{h - 8}" text-anchor="middle" font-size="11" fill="var(--muted)">{yr}</text>')

    paths: list[str] = []
    for _lbl, col, ys in aligned:
        pts = " ".join(f"{_xy(i, y)[0]},{_xy(i, y)[1]}" for i, y in enumerate(ys))
        paths.append(f'<polyline fill="none" stroke="{col}" stroke-width="2" points="{pts}"/>')

    legend = "".join(
        f'<span><i class="sw" style="background:{col}"></i>{html.escape(lbl)}</span>'
        for lbl, col, _ in aligned
    )
    return (
        f'<div class="legend">{legend}</div>'
        f'<svg viewBox="0 0 {w} {h}" xmlns="http://www.w3.org/2000/svg">'
        f'{"".join(grid)}{oos_line}{"".join(paths)}{"".join(x_ticks)}</svg>'
    )


def _render_is_oos_table(f_res: dict[str, Any], t_res: dict[str, Any], split_date: str) -> str:
    io_f, io_t = f_res["is_oos"], t_res["is_oos"]
    ov_cls = "alert-red" if io_f["overfit_warning"] else "alert-green"

    def _seg_row(name: str, seg: dict[str, Any]) -> str:
        if not seg:
            return ""
        rm = seg["mdd"]
        rd = f"{rm['recovery_trading_days']}交易日" if rm["recovery_trading_days"] is not None else "未恢复"
        return (
            f"<tr><td><b>{html.escape(name)}</b></td>"
            f"<td class='num'>{seg['start_date']} ~ {seg['end_date']}</td>"
            f"<td class='num {_cls(seg['cagr_net_pct'])}'>{_fmt_pct(seg['cagr_net_pct'])}</td>"
            f"<td class='num {_cls(seg['bench_cagr_pct'])}'>{_fmt_pct(seg['bench_cagr_pct'])}</td>"
            f"<td class='num {_cls(seg['annual_alpha_pct'])}'><b>{_fmt_pct(seg['annual_alpha_pct'])}</b></td>"
            f"<td class='num'>{seg['sharpe']:.2f}</td>"
            f"<td class='num neg'>{rm['max_drawdown_pct']:.2f}%</td>"
            f"<td class='num'>{rd}</td>"
            f"<td class='num'>{seg['period_win_rate_pct']:.1f}% / {seg['profit_loss_ratio']:.2f}</td>"
            f"<td class='num'>{seg['annual_turnover_pct']:.1f}%</td></tr>"
        )

    rows = "".join([
        _seg_row("纯基本面 · 全样本", f_res["summary"]),
        _seg_row("纯基本面 · 样本内 (IS)", io_f["in_sample"]),
        _seg_row("纯基本面 · 样本外 (OOS)", io_f["out_of_sample"]),
        _seg_row("基本面+时机门控 · 全样本", t_res["summary"]),
        _seg_row("基本面+时机门控 · 样本内 (IS)", io_t["in_sample"]),
        _seg_row("基本面+时机门控 · 样本外 (OOS)", io_t["out_of_sample"]),
    ])
    return (
        '<table><thead><tr><th>组合 / 样本区间</th><th class="num">起止日期</th><th class="num">费后CAGR</th>'
        '<th class="num">基准CAGR</th><th class="num">年化Alpha</th><th class="num">Sharpe</th>'
        '<th class="num">最大回撤</th><th class="num">恢复时间</th><th class="num">期胜率/盈亏比</th>'
        f'<th class="num">年化换手</th></tr></thead><tbody>{rows}</tbody></table>'
        f'<div class="alert {ov_cls}"><b>样本外稳健性结论（IS &lt; {html.escape(split_date)} vs OOS ≥ {html.escape(split_date)}）：</b>'
        f'{html.escape(io_f["overfit_note"])}</div>'
    )


def _render_annual_and_periods(f_res: dict[str, Any], t_res: dict[str, Any], bench_lbl: str) -> tuple[str, str]:
    t_by_yr = {r["year"]: r for r in t_res["annual"]}
    yr_rows = []
    for r in f_res["annual"]:
        tr = t_by_yr.get(r["year"], {})
        yr_rows.append(
            f"<tr><td><b>{r['year']}</b></td>"
            f"<td class='num {_cls(r['gross_ret_pct'])}'>{_fmt_pct(r['gross_ret_pct'])}</td>"
            f"<td class='num {_cls(r['net_ret_pct'])}'><b>{_fmt_pct(r['net_ret_pct'])}</b></td>"
            f"<td class='num {_cls(r['bench_ret_pct'])}'>{_fmt_pct(r['bench_ret_pct'])}</td>"
            f"<td class='num {_cls(r['alpha_pct'])}'><b>{_fmt_pct(r['alpha_pct'])}</b></td>"
            f"<td class='num neg'>{r['mdd_pct']:.2f}%</td>"
            f"<td class='num'>{r['avg_holdings']:.1f}</td>"
            f"<td class='num {_cls(tr.get('net_ret_pct'))}'>{_fmt_pct(tr.get('net_ret_pct'))}</td>"
            f"<td class='num {_cls(tr.get('alpha_pct'))}'>{_fmt_pct(tr.get('alpha_pct'))}</td>"
            f"<td class='num neg'>{_fmt_pct(tr.get('mdd_pct'), signed=False)}</td></tr>"
        )
    yr_tbl = (
        f'<table><thead><tr><th>自然年</th><th class="num">纯基本面(费前)</th><th class="num">纯基本面(费后)</th>'
        f'<th class="num">{html.escape(bench_lbl)}</th><th class="num">净超额Alpha</th><th class="num">年度MDD</th>'
        f'<th class="num">均持股</th><th class="num">+时机门控(费后)</th><th class="num">+时机Alpha</th>'
        f'<th class="num">+时机MDD</th></tr></thead><tbody>{"".join(yr_rows)}</tbody></table>'
    )
    p_rows = []
    for p in f_res["periods"]:
        tks = ", ".join(p["tickers"][:12]) + (f" 等{len(p['tickers'])}只" if len(p["tickers"]) > 12 else "")
        p_rows.append(
            f"<tr><td class='num'>{p['start_date']} → {p['end_date']}</td>"
            f"<td class='num'>{p['n_holdings']}只 (现金{p['cash_weight_pct']:.0f}%)</td>"
            f"<td class='num {_cls(p['net_ret_pct'])}'>{_fmt_pct(p['net_ret_pct'])}</td>"
            f"<td class='num {_cls(p['bench_ret_pct'])}'>{_fmt_pct(p['bench_ret_pct'])}</td>"
            f"<td class='num'>{p['turnover_one_way']*100:.1f}%</td>"
            f"<td class='num'>-{p['cost_drag_pct']:.2f}%</td>"
            f"<td style='font-size:0.78rem;color:var(--muted)'>{html.escape(tks or '空仓现金')}</td></tr>"
        )
    per_html = (
        f'<details style="margin-top:0.8rem"><summary>🧾 展开全部 {len(f_res["periods"])} 期季度调仓审计明细</summary>'
        '<table style="margin-top:0.5rem"><thead><tr><th class="num">持有区间</th><th class="num">持仓结构</th>'
        '<th class="num">费后收益</th><th class="num">基准收益</th><th class="num">单边换手</th>'
        f'<th class="num">交易成本</th><th>当期 PIT 入选标的</th></tr></thead><tbody>{"".join(p_rows)}</tbody></table></details>'
    )
    return yr_tbl, per_html


def _render_market_section(mkt_res: dict[str, Any]) -> str:
    mkt = mkt_res["market"]
    title = "🇨🇳 A 股 PIT 价值雷达回测" if mkt == "CN" else "🇺🇸 美股 PIT 价值雷达回测"
    bench_lbl = mkt_res["benchmark_label"]
    f_res, t_res = mkt_res["fundamental_only"], mkt_res["with_timing"]
    fs = f_res["summary"]
    mdd, bmdd = fs["mdd"], fs["bench_mdd"]
    rec_txt = f"{mdd['recovery_date']}（{mdd['recovery_trading_days']}交易日 / {mdd['recovery_calendar_days']}自然日）" if mdd["recovery_date"] else "尚未恢复新高"
    brec_txt = f"{bmdd['recovery_date']}（{bmdd['recovery_trading_days']}交易日）" if bmdd["recovery_date"] else "未恢复"
    kpis = f"""
    <div class="kpis">
      <div class="kpi"><div class="kpi-l">费后年化 CAGR（纯基本面）</div><div class="kpi-v {_cls(fs['cagr_net_pct'])}">{_fmt_pct(fs['cagr_net_pct'])}</div><div class="kpi-s">累计净值 {_fmt_pct(fs['total_net_ret_pct'])} · 费前 {_fmt_pct(fs['cagr_gross_pct'])}</div></div>
      <div class="kpi"><div class="kpi-l">年化超额 Alpha（vs {html.escape(bench_lbl)}）</div><div class="kpi-v {_cls(fs['annual_alpha_pct'])}">{_fmt_pct(fs['annual_alpha_pct'])}</div><div class="kpi-s">基准 CAGR {_fmt_pct(fs['bench_cagr_pct'])} · 信息比率 IR {fs['info_ratio']:.2f}</div></div>
      <div class="kpi"><div class="kpi-l">最大回撤 & 恢复时间</div><div class="kpi-v neg">{mdd['max_drawdown_pct']:.2f}%</div><div class="kpi-s">峰 {mdd['peak_date']}→谷 {mdd['trough_date']} · 恢复：{html.escape(rec_txt)}</div></div>
      <div class="kpi"><div class="kpi-l">胜率 / 盈亏比</div><div class="kpi-v">{fs['period_win_rate_pct']:.1f}% / {fs['profit_loss_ratio']:.2f}</div><div class="kpi-s">跑赢基准期胜率 {fs['alpha_win_rate_pct']:.1f}% · 个股持仓胜率 {fs['trade_win_rate_pct']:.1f}%</div></div>
      <div class="kpi"><div class="kpi-l">年化单边换手 / 成本拖累</div><div class="kpi-v">{fs['annual_turnover_pct']:.1f}%</div><div class="kpi-s">单边成本 {mkt_res['cost_bps_one_way']}bps · 年化拖累 -{fs['annual_cost_drag_pct']:.2f}% · 均持 {fs['avg_holdings']}只</div></div>
      <div class="kpi"><div class="kpi-l">夏普 / 卡玛 / 基准回撤</div><div class="kpi-v">{fs['sharpe']:.2f} / {fs['calmar']:.2f}</div><div class="kpi-s">基准MDD {bmdd['max_drawdown_pct']:.2f}%（{html.escape(brec_txt)}）</div></div>
    </div>"""
    eq_svg = _svg_equity_chart([
        ("纯基本面排雷（费后Net）", "#2563eb", f_res["net_equity"]),
        ("纯基本面排雷（费前Gross）", "#93c5fd", f_res["gross_equity"]),
        ("基本面+右侧时机门控（费后Net）", "#059669", t_res["net_equity"]),
        (f"基准 {bench_lbl}", "#94a3b8", f_res["bench_equity"]),
    ], mkt_res["split_date"], is_dd=False)
    dd_svg = _svg_equity_chart([
        ("纯基本面排雷回撤", "#dc2626", f_res["net_equity"]),
        ("基本面+时机门控回撤", "#059669", t_res["net_equity"]),
        (f"基准 {bench_lbl} 回撤", "#94a3b8", f_res["bench_equity"]),
    ], mkt_res["split_date"], is_dd=True)
    is_oos_tbl = _render_is_oos_table(f_res, t_res, mkt_res["split_date"])
    yr_tbl, per_html = _render_annual_and_periods(f_res, t_res, bench_lbl)
    delist_txt = (
        f" · 触发期中退市残值折损 {len(f_res['delist_events'])} 次"
        if f_res["delist_events"] else " · 期中无退市触发（压力样本完整成交）"
    )
    return f"""
    <div class="card">
      <h2>{title}</h2>
      <div class="meta">样本池：{mkt_res['universe_count']} 只（含 {mkt_res['stress_count']} 只退市/指数剔除暴雷压力样本） ｜ 时点口径：{html.escape(mkt_res['pit_rule'])} ｜ 调仓节奏：{html.escape(mkt_res['rebalance_rule'])}{html.escape(delist_txt)}</div>
      {kpis}
      <h2 style="margin-top:0.8rem">📈 累计净值对比（费前 vs 费后 vs 时机门控 vs {html.escape(bench_lbl)}）</h2>
      {eq_svg}
      <h2 style="margin-top:0.8rem">📉 水下回撤曲线（Underwater Drawdown）</h2>
      {dd_svg}
      <h2 style="margin-top:0.9rem">🧪 样本内 (IS) vs 样本外 (OOS) 与右侧时机门控消融检验</h2>
      {is_oos_tbl}
      <h2 style="margin-top:0.9rem">📅 逐自然年收益率与超额 Alpha 拆解</h2>
      {yr_tbl}{per_html}
    </div>"""


def render_backtest_html(payload: dict[str, Any]) -> str:
    """渲染零外部依赖的双市场 PIT 回测报告 HTML（纯函数）。"""
    now_s = _clock.now(_clock.CN_TZ).strftime("%Y-%m-%d %H:%M CST")
    sections = "".join(_render_market_section(m) for m in payload.get("markets", []))
    disclosure = payload.get("survivorship_disclosure", "")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline';">
<title>价值雷达机构级 PIT 回测验证报告 · {html.escape(payload.get('as_of', ''))}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>📊 双市场价值雷达 · 机构级 Point-in-Time (PIT) 回测验证报告</h1>
    <div class="meta">截止日：{html.escape(payload.get('as_of', ''))} ｜ 生成时间：{html.escape(now_s)} ｜ 严格零未来函数（不含实时一致预期 PE 与当代新闻）</div>
    <div class="alert alert-amber"><b>⚠️ 幸存者偏差与时点口径诚实披露：</b>{html.escape(disclosure)}</div>
  </div>
  {sections}
</div>
</body>
</html>
"""


def export_backtest_csvs(payload: dict[str, Any], out_dir: Path, stem: str) -> dict[str, Path]:
    """导出逐自然年收益 CSV 与逐期调仓明细 CSV（UTF-8-SIG，纯 LF）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    ann_p = out_dir / f"{stem}_annual.csv"
    per_p = out_dir / f"{stem}_periods.csv"

    with ann_p.open("w", encoding="utf-8-sig", newline="\n") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["市场", "策略模式", "自然年", "费前收益%", "费后收益%", "基准收益%", "净超额Alpha%", "年度MDD%", "平均持股数"])
        for m in payload.get("markets", []):
            for mode_lbl, key in (("纯基本面排雷", "fundamental_only"), ("基本面+右侧时机门控", "with_timing")):
                for r in m[key]["annual"]:
                    w.writerow([
                        m["market"], mode_lbl, r["year"], r["gross_ret_pct"],
                        r["net_ret_pct"], r["bench_ret_pct"], r["alpha_pct"], r["mdd_pct"], r["avg_holdings"],
                    ])

    with per_p.open("w", encoding="utf-8-sig", newline="\n") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["市场", "策略模式", "起始日", "结束日", "持股数", "现金比例%", "费前收益%", "费后收益%", "基准收益%", "单边换手%", "交易成本%", "持仓标的"])
        for m in payload.get("markets", []):
            for mode_lbl, key in (("纯基本面排雷", "fundamental_only"), ("基本面+右侧时机门控", "with_timing")):
                for p in m[key]["periods"]:
                    w.writerow([
                        m["market"], mode_lbl, p["start_date"], p["end_date"], p["n_holdings"],
                        p["cash_weight_pct"], p["gross_ret_pct"], p["net_ret_pct"], p["bench_ret_pct"],
                        round(p["turnover_one_way"] * 100.0, 2), p["cost_drag_pct"], " ".join(p["tickers"]),
                    ])
    return {"annual_csv": ann_p, "periods_csv": per_p}
