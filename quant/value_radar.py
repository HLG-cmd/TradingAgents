# lifecycle: reusable
# created: 2026-12-26
# usage: ./.venv/Scripts/python.exe quant/value_radar.py --market both
"""A股 + 美股双引擎 · 双轨「优质被低估」排雷选股雷达 CLI。

一键执行四层排雷漏斗，产出零外部依赖的单页交互 HTML 看板与 UTF-8-SIG CSV（默认落盘
`reports/_datasets/`，完全兼容项目报告卫生门禁），每只幸存股均附带铁律 62 右侧状态灯
与一键 12 角色深度投研采证命令。

常用示例：
    # 双引擎全跑（A 股全市场四预设初筛 + 美股标普核心池）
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
from quant.value_radar_html import export_radar_csvs, render_radar_html  # noqa: E402
from wb_analysis import _clock  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="A股+美股双引擎·双轨「优质被低估」排雷选股雷达")
    ap.add_argument("--market", choices=["both", "cn", "us"], default="both",
                    help="扫描市场：both=A股+美股（默认），cn=仅A股，us=仅美股")
    ap.add_argument("--cn-pool", choices=["market_presets", "hs300", "sz50", "hldb100", "zz500"],
                    default="market_presets", help="A 股候选池（默认全市场四预设互补初筛）")
    ap.add_argument("--us-pool", choices=["sp500_core", "nasdaq", "sp500"],
                    default="sp500_core", help="美股候选池（默认标普500核心99只）")
    ap.add_argument("--tickers", default=None,
                    help="自定义代码列表（逗号分隔；指定后忽略对应池子参数）")
    ap.add_argument("--date", default=None, help="基准日期 YYYY-MM-DD（默认当日）")
    ap.add_argument("--deep-limit", type=int, default=35,
                    help="单市场深度财务核验上限（自定义代码不受限，默认 35）")
    ap.add_argument("--no-hithink", action="store_true", help="跳过同花顺批量估值交叉核验")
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
    hdr = f"{'市场':<4}{'代码':<11}{'名称':<12}{'状态':<10}{'现价':>8}{'有效PE':>8}{'PB':>6}{'ROIC/E':>7}{'3Y增速':>7}{'FCF%':>6}{'股息%':>6}  标签"
    print(hdr)
    print("-" * 92)
    for r in rows[:20]:
        st = "🟢右侧" if r.regime_status == "ALLOW_BULL" else "🟡观察"
        cap_ret = r.roic_pct if r.roic_pct is not None else r.roe_pct
        def _f(v, nd=1):
            return f"{v:.{nd}f}" if v is not None else "—"
        print(
            f"{r.market:<4}{r.ticker:<11}{r.name[:10]:<12}{st:<8}"
            f"{_f(r.price, 2):>8}{_f(r.pe_effective, 1):>8}{_f(r.pb, 2):>6}"
            f"{_f(cap_ret, 1):>7}{_f(r.rev_cagr3_pct, 1):>7}{_f(r.fcf_yield_pct, 1):>6}"
            f"{_f(r.div_yield_pct, 2):>6}  {'/'.join(r.attribution_tags[:3])}"
        )


def run_cli(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    as_of = args.date or _clock.iso_today()
    cn_tickers, us_tickers = _split_custom_tickers(args.tickers, args.market)

    items: list[StockMetrics] = []
    notes: list[str] = []
    bench_20d: dict[str, float | None] = {}
    cn_rf = us_rf = None

    if args.market in ("both", "cn") and (not args.tickers or cn_tickers):
        print(f"[A股引擎] 池={args.cn_pool if not cn_tickers else 'custom'} · 基准日 {as_of} ...")
        cn_items, cn_meta = fetch_cn_metrics(
            pool=args.cn_pool,
            tickers=cn_tickers,
            as_of=as_of,
            deep_limit=args.deep_limit,
            no_hithink=args.no_hithink,
            refresh=args.refresh,
        )
        items.extend(cn_items)
        cn_rf = cn_meta.get("cn_rf_yield_pct")
        bench_20d["CN"] = cn_meta.get("bench_20d_pct")
        if cn_meta.get("error"):
            notes.append(f"A股降级:{cn_meta['error']}")
        else:
            notes.append(
                f"A股({cn_meta.get('pool')}): 池{cn_meta.get('universe_size', 0)}→深检{len(cn_items)}"
                f"（同花顺核验{cn_meta.get('hithink_matched', 0)}）"
            )

    if args.market in ("both", "us") and (not args.tickers or us_tickers):
        print(f"[美股引擎] 池={args.us_pool if not us_tickers else 'custom'} · 基准日 {as_of} ...")
        us_items, us_meta = fetch_us_metrics(
            pool=args.us_pool,
            tickers=us_tickers,
            as_of=as_of,
            deep_limit=args.deep_limit,
            refresh=args.refresh,
        )
        items.extend(us_items)
        us_rf = us_meta.get("us_rf_yield_pct")
        bench_20d["US"] = us_meta.get("bench_20d_pct")
        notes.append(
            f"美股({us_meta.get('pool')}): 池{us_meta.get('universe_size', 0)}→"
            f"EDGAR+收益质量深检{us_meta.get('deep_audited', 0)}"
        )

    output: RadarOutput = run_radar_funnel(
        items,
        as_of=as_of,
        cn_rf_yield_pct=cn_rf,
        us_rf_yield_pct=us_rf,
        bench_20d=bench_20d,
        notes=notes,
    )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"value_radar_{args.market}_{as_of}"
    html_path = out_dir / f"{stem}.html"
    html_path.write_text(render_radar_html(output), encoding="utf-8", newline="\n")
    csv_paths = export_radar_csvs(output, out_dir, stem)

    _print_track("🚀 赛道一：GARP 稳健成长低估（非周期排雷榜）", output.garp_rows)
    _print_track("💰 赛道二：高息深价值现金奶牛（全行业排雷榜）", output.value_rows, is_value=True)
    print(f"\n🛡️ 排雷淘汰：{len(output.rejected_rows)} / {output.total_scanned} 只（淘汰明细见看板与 CSV）")
    print(f"📄 交互看板：{html_path}")
    print(f"📊 候选 CSV：{csv_paths['candidates_csv']}")
    print(f"📊 淘汰 CSV：{csv_paths['rejected_csv']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    sys.exit(main())
