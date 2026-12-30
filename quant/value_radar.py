# lifecycle: reusable
# created: 2026-12-26
# usage: ./.venv/Scripts/python.exe quant/value_radar.py --market both
"""A股 + 美股双引擎 · 双轨「优质被低估」排雷选股雷达 CLI。

一键执行四层排雷漏斗，产出零外部依赖的单页交互 HTML 看板与 UTF-8-SIG CSV（默认落盘
`reports/_datasets/`，完全兼容项目报告卫生门禁），每只幸存股均附带铁律 62 右侧状态灯
与一键 12 角色深度投研采证命令。

常用示例：
    # 双引擎全跑（A 股四预设互补预筛池 + 美股标普核心池）
    ./.venv/Scripts/python.exe quant/value_radar.py --market both

    # 仅跑 A 股（可选 market_presets / hs300 / sz50 / hldb100 / zz500）
    ./.venv/Scripts/python.exe quant/value_radar.py --market cn --cn-pool hs300

    # 仅跑美股（可选 sp500_core / nasdaq / sp500）
    ./.venv/Scripts/python.exe quant/value_radar.py --market us --us-pool nasdaq

    # 自定义代码列表快速排雷
    ./.venv/Scripts/python.exe quant/value_radar.py --market cn --tickers 600519.SS,600036.SH,000651.SZ
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant.value_radar_core import EvaluationRow, RadarOutput, StockMetrics, run_radar_funnel  # noqa: E402
from quant.value_radar_data import fetch_cn_metrics, fetch_us_metrics  # noqa: E402
from quant.value_radar_etf import (  # noqa: E402
    EtfEvaluationRow,
    EtfMetrics,
    fetch_cn_etf_metrics,
    fetch_us_etf_metrics,
    run_etf_funnel,
)
from quant.value_radar_events import EventAudit, fetch_events_for_candidates  # noqa: E402
from quant.value_radar_html import export_radar_csvs, render_radar_html  # noqa: E402
from wb_analysis import _clock  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="A股+美股双引擎·双轨「优质被低估」排雷选股与中美ETF雷达")
    ap.add_argument("--market", choices=["both", "cn", "us"], default="both",
                    help="扫描市场：both=A股+美股（默认），cn=仅A股，us=仅美股")
    ap.add_argument("--asset", choices=["all", "stocks", "etf"], default="all",
                    help="资产范围：all=个股+中美ETF（默认），stocks=仅个股，etf=仅ETF")
    ap.add_argument("--cn-pool", choices=["csi800_plus", "hs300_plus", "csi800", "market_presets", "hs300", "sz50", "hldb100", "zz500"],
                    default="csi800_plus", help="A 股候选池（默认 csi800_plus=沪深300+中证500+四预设合并约900只；可选 hs300_plus/csi800/hs300 等）")
    ap.add_argument("--us-pool", choices=["sp900_plus", "sp500", "sp500_core", "nasdaq", "sp1500"],
                    default="sp900_plus", help="美股候选池（默认 sp900_plus=标普500+标普400中盘+纳指100+全球/中概ADR约950只；可选 sp500/sp1500 等）")
    ap.add_argument("--tickers", default=None,
                    help="自定义个股代码列表（逗号分隔；指定后忽略对应池子参数）")
    ap.add_argument("--etf-tickers", default=None,
                    help="自定义中美 ETF 代码列表（逗号分隔；默认扫64只A股/跨境+50只美股核心ETF）")
    ap.add_argument("--date", default=None, help="基准日期 YYYY-MM-DD（默认当日）")
    ap.add_argument("--tag", default="", help="输出文件名前缀标签（如 expanded -> value_radar_both_expanded_YYYY-MM-DD，用于保留历史版本不覆盖）")
    ap.add_argument("--deep-limit", type=int, default=0,
                    help="单市场深度财务核验配额（默认 0=全量不截断；正数则按配额截断）")
    ap.add_argument("--no-hithink", action="store_true", help="跳过同花顺批量估值/净值交叉核验")
    ap.add_argument("--no-events", action="store_true", help="跳过候选近90天公告/SEC 8-K/新闻事件排雷层")
    ap.add_argument("--refresh", action="store_true", help="忽略当日缓存强制重拉")
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "_datasets"),
                    help="看板与 CSV 输出目录（默认 reports/_datasets）")
    return ap


def _split_custom_tickers(raw: str | None, market: str) -> tuple[list[str] | None, list[str] | None]:
    """将 `--tickers` 按市场拆分；仅单市场时直通该市场，both 时按代码形态自动分流。"""
    if not raw:
        return None, None
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if market == "cn":
        return tokens, None
    if market == "us":
        return None, [t.upper() for t in tokens]
    cn, us = [], []
    for t in tokens:
        low = t.lower()
        if low.startswith(("sh", "sz", "bj")) or low.endswith((".ss", ".sh", ".sz", ".bj")) or low.isdigit():
            cn.append(t)
        else:
            us.append(t.upper())
    return (cn or None), (us or None)


def _print_track(title: str, rows: list[EvaluationRow], *, is_value: bool = False) -> None:
    print(f"\n{'=' * 92}")
    print(f"{title}（共 {len(rows)} 只）")
    print("=" * 92)
    if not rows:
        print("  （本轮无标的通过全部硬排雷关卡）")
        return
    hdr = f"{'市场':<4}{'代码':<11}{'名称':<11}{'象限':<10}{'事件':<6}{'有效/预测PE':>12}{'PB/FFO':>7}{'基本面':>6}{'时机分':>6}{'股息%':>6}  标签"
    print(hdr)
    print("-" * 100)
    for r in rows[:25]:
        ev_s = "🛡️清" if r.event_status == "CLEAR" else ("🟡警" if r.event_status == "YELLOW" else ("🔴雷" if r.event_status == "RED" else "—"))
        def _f(v, nd=1):
            return f"{v:.{nd}f}" if v is not None else "—"
        pe_pair = f"{_f(r.pe_effective, 1)}/{_f(r.pe_fwd, 1)}"
        pb_or_ffo = f"F{_f(r.p_ffo, 1)}" if r.p_ffo is not None else _f(r.pb, 2)
        f_sc = r.value_priority if is_value else r.garp_priority
        print(
            f"{r.market:<4}{r.ticker:<11}{r.name[:9]:<11}{r.action_quadrant:<9}{ev_s:<5}"
            f"{pe_pair:>12}{pb_or_ffo:>7}{f_sc:>6.1f}{r.timing_score:>6.1f}"
            f"{_f(r.div_yield_pct, 2):>6}  {'/'.join(r.attribution_tags[:3])}"
        )


def _print_etf_track(rows: list[EtfEvaluationRow]) -> None:
    print(f"\n{'=' * 100}")
    print(f"🧺 赛道三：中美 ETF 排雷精选榜（共 {len(rows)} 只：A股/跨境 {sum(1 for r in rows if r.market == 'CN')} · 美股 {sum(1 for r in rows if r.market == 'US')}）")
    print("=" * 100)
    if not rows:
        print("  （本轮无 ETF 通过全部排雷与低估/配置锚点）")
        return
    hdr = f"{'市场':<4}{'代码':<11}{'名称':<14}{'分类':<9}{'状态':<8}{'现价':>7}{'规模':>8}{'折溢价%':>7}{'PE/分位':>11}{'股息%':>6}  标签"
    print(hdr)
    print("-" * 100)
    for r in rows[:35]:
        st = "🟢右侧" if r.regime_status == "ALLOW_BULL" else ("🟠过热" if r.regime_status == "OVERHEAT" else "🟡观察")
        def _f(v, nd=1):
            return f"{v:.{nd}f}" if v is not None else "—"
        pe_col = (
            f"{r.pe_ttm:.1f}/{r.pe_pct:.0f}%"
            if (r.pe_ttm is not None and r.pe_pct is not None)
            else (_f(r.pe_ttm, 1) if r.pe_ttm is not None else "—")
        )
        prem = f"{r.premium_pct:+.2f}" if r.premium_pct is not None else "—"
        aum_s = f"{r.aum_b:.1f}{'B' if r.market == 'US' else '亿'}" if r.aum_b is not None else "—"
        print(
            f"{r.market:<4}{r.ticker:<11}{r.name[:12]:<14}{r.category_label:<8}{st:<7}"
            f"{_f(r.price, 2 if r.market == 'US' else 3):>7}{aum_s:>8}{prem:>7}{pe_col:>11}"
            f"{_f(r.div_yield_pct, 2):>6}  {'/'.join(r.tags[:3])}"
        )


def _run_etf_engine(
    args: argparse.Namespace,
    as_of: str,
    cn_rf: float | None,
    us_rf: float | None,
    bench_20d: dict[str, float | None],
    notes: list[str],
    failed_records: list[dict[str, str]],
) -> tuple[list[EtfEvaluationRow], list[EtfEvaluationRow], float | None, float | None]:
    raw_etf = args.etf_tickers or (args.tickers if args.asset == "etf" else None)
    cn_etf_tks, us_etf_tks = _split_custom_tickers(raw_etf, args.market)
    etf_items: list[EtfMetrics] = []
    univ_cnt = 0

    if args.market in ("both", "cn") and (not raw_etf or cn_etf_tks):
        print(f"[A股ETF引擎] 池={'custom' if cn_etf_tks else 'cn_core64'} · 基准日 {as_of} ...", flush=True)
        cn_e, cn_em = fetch_cn_etf_metrics(
            tickers=cn_etf_tks, as_of=as_of, cn_rf_yield_pct=cn_rf,
            bench_20d_pct=bench_20d.get("CN"), no_hithink=args.no_hithink, refresh=args.refresh,
        )
        etf_items.extend(cn_e)
        univ_cnt += int(cn_em.get("universe_size", len(cn_e)))
        cn_rf = cn_rf if cn_rf is not None else cn_em.get("cn_rf_yield_pct")
        if bench_20d.get("CN") is None and cn_em.get("bench_20d_pct") is not None:
            bench_20d["CN"] = cn_em.get("bench_20d_pct")
        failed_records.extend(cn_em.get("failed_records") or [])
        notes.append(
            f"A股ETF({cn_em.get('pool')}): {len(cn_e)}/{cn_em.get('universe_size', 0)}"
            f"（同花顺净值{cn_em.get('hithink_matched', 0)}/失败{cn_em.get('failed_count', 0)}）"
        )

    if args.market in ("both", "us") and (not raw_etf or us_etf_tks):
        print(f"[美股ETF引擎] 池={'custom' if us_etf_tks else 'us_core50'} · 基准日 {as_of} ...", flush=True)
        us_e, us_em = fetch_us_etf_metrics(
            tickers=us_etf_tks, as_of=as_of, us_rf_yield_pct=us_rf,
            bench_20d_pct=bench_20d.get("US"), refresh=args.refresh,
        )
        etf_items.extend(us_e)
        univ_cnt += int(us_em.get("universe_size", len(us_e)))
        us_rf = us_rf if us_rf is not None else us_em.get("us_rf_yield_pct")
        if bench_20d.get("US") is None and us_em.get("bench_20d_pct") is not None:
            bench_20d["US"] = us_em.get("bench_20d_pct")
        failed_records.extend(us_em.get("failed_records") or [])
        notes.append(
            f"美股ETF({us_em.get('pool')}): {len(us_e)}/{us_em.get('universe_size', 0)}"
            f"（失败{us_em.get('failed_count', 0)}）"
        )

    etf_res = run_etf_funnel(
        etf_items, cn_rf_yield_pct=cn_rf, us_rf_yield_pct=us_rf,
        universe_size=univ_cnt, failed_records=[],
    )
    return etf_res.passed_rows, etf_res.rejected_rows, cn_rf, us_rf


def _run_stock_engines(
    args: argparse.Namespace,
    as_of: str,
    cn_tickers: list[str] | None,
    us_tickers: list[str] | None,
    bench_20d: dict[str, float | None],
    notes: list[str],
    failed_records: list[dict[str, str]],
) -> tuple[list[StockMetrics], int, float | None, float | None]:
    items: list[StockMetrics] = []
    universe_total = 0
    cn_rf = us_rf = None
    if args.market in ("both", "cn") and (not args.tickers or cn_tickers):
        print(f"[A股引擎] 池={args.cn_pool if not cn_tickers else 'custom'} · 基准日 {as_of} ...")
        cn_items, cn_meta = fetch_cn_metrics(
            pool=args.cn_pool, tickers=cn_tickers, as_of=as_of,
            deep_limit=args.deep_limit, no_hithink=args.no_hithink, refresh=args.refresh,
        )
        items.extend(cn_items)
        universe_total += int(cn_meta.get("universe_size", len(cn_items)))
        failed_records.extend(cn_meta.get("failed_records") or [])
        cn_rf = cn_meta.get("cn_rf_yield_pct")
        bench_20d["CN"] = cn_meta.get("bench_20d_pct")
        if cn_meta.get("error"):
            notes.append(f"A股降级:{cn_meta['error']}")
        else:
            fb_note = f" [{cn_meta['pool_fallback']}]" if cn_meta.get("pool_fallback") else ""
            yf_note = f"/YF财报兜底{cn_meta['cn_finance_yf_fallback']}" if cn_meta.get("cn_finance_yf_fallback") else ""
            notes.append(
                f"A股({cn_meta.get('pool')}): 池{cn_meta.get('universe_size', 0)}"
                f"→快照{len(cn_items)}→深检{cn_meta.get('deep_audited', 0)}"
                f"（同花顺核验{cn_meta.get('hithink_matched', 0)}{yf_note}/失败{cn_meta.get('failed_count', 0)}）{fb_note}"
            )
    if args.market in ("both", "us") and (not args.tickers or us_tickers):
        print(f"[美股引擎] 池={args.us_pool if not us_tickers else 'custom'} · 基准日 {as_of} ...")
        us_items, us_meta = fetch_us_metrics(
            pool=args.us_pool, tickers=us_tickers, as_of=as_of,
            deep_limit=args.deep_limit, refresh=args.refresh,
        )
        items.extend(us_items)
        universe_total += int(us_meta.get("universe_size", len(us_items)))
        failed_records.extend(us_meta.get("failed_records") or [])
        us_rf = us_meta.get("us_rf_yield_pct")
        bench_20d["US"] = us_meta.get("bench_20d_pct")
        notes.append(
            f"美股({us_meta.get('pool')}): 池{us_meta.get('universe_size', 0)}"
            f"→快照{len(us_items)}→深检{us_meta.get('deep_audited', 0)}"
            f"（5Y_PB分位{us_meta.get('pb_pct_5y_matched', 0)}/失败{us_meta.get('failed_count', 0)}）"
        )
        if as_of < _clock.iso_today():
            notes.append("美股提示: yfinance.info为实时快照，历史--date仅截断K线与EDGAR")
    return items, universe_total, cn_rf, us_rf


def run_cli(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    as_of = args.date or _clock.iso_today()
    cn_tickers, us_tickers = _split_custom_tickers(args.tickers, args.market)

    items: list[StockMetrics] = []
    notes: list[str] = []
    failed_records: list[dict[str, str]] = []
    universe_total = 0
    bench_20d: dict[str, float | None] = {}
    cn_rf = us_rf = None

    if args.asset in ("all", "stocks"):
        items, universe_total, cn_rf, us_rf = _run_stock_engines(
            args, as_of, cn_tickers, us_tickers, bench_20d, notes, failed_records
        )

    etf_passed: list[EtfEvaluationRow] = []
    etf_rejected: list[EtfEvaluationRow] = []
    run_etf = (args.asset == "etf") or (
        args.asset == "all" and (not args.tickers or args.etf_tickers)
    )
    if run_etf:
        etf_passed, etf_rejected, cn_rf, us_rf = _run_etf_engine(
            args, as_of, cn_rf, us_rf, bench_20d, notes, failed_records
        )

    output: RadarOutput = run_radar_funnel(
        items,
        as_of=as_of,
        cn_rf_yield_pct=cn_rf,
        us_rf_yield_pct=us_rf,
        bench_20d=bench_20d,
        notes=notes,
        universe_size=universe_total,
        failed_records=failed_records,
    )
    if args.asset in ("all", "stocks") and not args.no_events and items:
        overflow_fin = [
            r for r in output.rejected_rows
            if any("同金融板块已满额" in x for x in r.value_reasons)
        ]
        ev_targets = [
            (r.market, r.ticker)
            for r in (*output.garp_rows, *output.value_rows, *overflow_fin)
        ]
        events_map: dict[tuple[str, str], EventAudit] = fetch_events_for_candidates(
            ev_targets, as_of, refresh=args.refresh
        )
        if events_map:
            n_red = sum(1 for v in events_map.values() if v.status == "RED")
            n_yel = sum(1 for v in events_map.values() if v.status == "YELLOW")
            notes.append(f"事件排雷: 核验{len(events_map)}只（🔴红牌{n_red}/🟡警示{n_yel}）")
            output = run_radar_funnel(
                items,
                as_of=as_of,
                cn_rf_yield_pct=cn_rf,
                us_rf_yield_pct=us_rf,
                bench_20d=bench_20d,
                notes=notes,
                universe_size=universe_total,
                failed_records=failed_records,
                events_map=events_map,
            )
    output.etf_rows = etf_passed
    output.etf_rejected_rows = etf_rejected

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tag_s = "".join(ch for ch in (args.tag or "").strip() if ch.isalnum() or ch in ("-", "_"))
    tag_mid = f"_{tag_s}" if tag_s else ""
    stem = f"value_radar_{'etf' if args.asset == 'etf' else args.market}{tag_mid}_{as_of}"
    html_path = out_dir / f"{stem}.html"
    html_path.write_text(render_radar_html(output), encoding="utf-8", newline="\n")
    csv_paths = export_radar_csvs(output, out_dir, stem)

    if args.asset in ("all", "stocks"):
        _print_track("🚀 赛道一：GARP 稳健成长低估（非周期排雷榜）", output.garp_rows)
        _print_track("💰 赛道二：高息深价值现金奶牛（全行业排雷榜）", output.value_rows, is_value=True)
    if run_etf:
        _print_etf_track(output.etf_rows)
    print(
        f"\n🛡️ 个股质量淘汰：{len(output.rejected_rows)} ｜ 待深检快照：{len(output.pending_rows)}"
        f" / 总快照 {output.total_scanned}（候选池 {output.universe_size} · 深度审计 {output.deep_audited_count}）"
        f" ｜ ETF 通过 {len(output.etf_rows)} / 淘汰 {len(output.etf_rejected_rows)}"
        f" ｜ 取数失败 {len(output.failed_records)}"
    )
    print(f"📄 交互看板：{html_path}")
    print(f"📊 候选 CSV：{csv_paths['candidates_csv']}")
    print(f"📊 淘汰 CSV：{csv_paths['rejected_csv']}")
    if "etfs_csv" in csv_paths:
        print(f"📊 ETF  CSV：{csv_paths['etfs_csv']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())
