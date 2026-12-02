# lifecycle: maintenance
# created: 2026-12-02
# usage: ./.venv/Scripts/python.exe wb_analysis/_dedup_reports.py [--window-days 2] [--plan | --apply]
"""短时间间隔重复报告树清理器（只保留每窗口内质量最高的一份）。

## 设计原则（铁律 50：判据函数零副作用）
- 默认 `--plan`（只读预览），**只有显式传 `--apply`** 才执行物理删除；
- 按**规范化标的代码**（`resolve_yf_symbol`，合并如 `512170` 与 `512170.SS`）分组，
  采用**有界非链式窗口**（以窗口首份报告的日期为锚点，跨度 ≤ `--window-days`，默认 2 天），
  既合并同日/周末/隔日高频重复，又绝不把连续多周的报告链式吞并成 1 份；
- 质量排序直接复用 `wb_analysis._scorecard.score_tree` 单一口径：
  可追溯性 → 通道完整率 → 成功通道数 → 决定性缺口惩罚 → 条件式结论 → 核验与诚实标记 → 最新时间戳。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wb_analysis._outcome_tracker import resolve_yf_symbol  # noqa: E402
from wb_analysis._paths import FUNC_DIRS, TREE_RE, iter_report_trees  # noqa: E402
from wb_analysis._scorecard import score_tree  # noqa: E402

REPORTS_DIR = ROOT / "reports"


@dataclass(frozen=True)
class TreeCandidate:
    """单棵报告树的路径、规范标的、锚定日期与质量分项。"""

    ticker_dir: str
    canonical_symbol: str
    tree_path: Path
    anchor_date: date
    run_stamp: str
    metrics: dict[str, Any]


def _int_or(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def quality_key(cand: TreeCandidate) -> tuple[Any, ...]:
    """纯函数：返回可比较的质量排序元组（越大质量越高）。"""
    m = cand.metrics
    traceable = 1 if m.get("traceable") == "yes" else 0
    complete_files = 1 if _int_or(m.get("n_files")) >= 16 else 0
    ch_ok = _int_or(m.get("channels_ok"))
    ch_tot = _int_or(m.get("channels_total"))
    completeness = round(ch_ok / ch_tot, 4) if ch_tot > 0 else 0.0

    raw_gaps = m.get("decisive_gaps")
    gaps_known = raw_gaps not in ("", None)
    decisive_gaps = _int_or(raw_gaps) if gaps_known else 1
    undeclared_penalty = -10 if (decisive_gaps > 0 and m.get("gap_declared") == "no") else 0
    gap_score = undeclared_penalty - decisive_gaps

    conditional = 1 if m.get("conditional") == "yes" else 0
    verif = _int_or(m.get("verif_marks"))
    honest = min(_int_or(m.get("honest_marks")), 5)
    canonical_match = 1 if cand.ticker_dir.upper() == cand.canonical_symbol.upper() else 0

    return (
        traceable,
        complete_files,
        1 if gaps_known else 0,
        completeness,
        ch_ok,
        gap_score,
        conditional,
        verif,
        honest,
        canonical_match,
        cand.run_stamp,
    )


def _extract_anchor_date(tree_path: Path, metrics: dict[str, Any]) -> tuple[date, str]:
    m = TREE_RE.match(tree_path.name)
    run_stamp = f"{m.group(2)}_{m.group(3)}" if m else tree_path.name
    dd = str(metrics.get("data_date") or "").strip()
    if dd:
        try:
            return date.fromisoformat(dd), run_stamp
        except ValueError:
            pass
    if m:
        ymd = m.group(2)
        return date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])), run_stamp
    return date(1970, 1, 1), run_stamp


def scan_candidates(reports_dir: Path = REPORTS_DIR) -> list[TreeCandidate]:
    """扫描 `reports/` 全部合法报告树并计算其质量指标（纯只读）。"""
    out: list[TreeCandidate] = []
    for tdir, tr in iter_report_trees(reports_dir):
        metrics = score_tree(tr)
        anchor, stamp = _extract_anchor_date(tr, metrics)
        canon, _, _ = resolve_yf_symbol(tdir.name)
        out.append(
            TreeCandidate(
                ticker_dir=tdir.name,
                canonical_symbol=canon,
                tree_path=tr,
                anchor_date=anchor,
                run_stamp=stamp,
                metrics=metrics,
            )
        )
    return out


def plan_dedup(
    candidates: list[TreeCandidate],
    window_days: int = 2,
) -> list[tuple[TreeCandidate, list[TreeCandidate]]]:
    """纯函数：按有界非链式窗口分桶，每桶选出唯一最高质量保留项及待清理列表。

    返回 `[(kept, dropped_list), ...]`（只包含 `len(dropped_list) >= 1` 的重复簇）。
    """
    by_sym: dict[str, list[TreeCandidate]] = defaultdict(list)
    for c in candidates:
        by_sym[c.canonical_symbol].append(c)

    plan: list[tuple[TreeCandidate, list[TreeCandidate]]] = []
    for sym in sorted(by_sym):
        grp = sorted(by_sym[sym], key=lambda x: (x.anchor_date, x.run_stamp, x.tree_path.name))
        buckets: list[list[TreeCandidate]] = []
        for item in grp:
            if not buckets or (item.anchor_date - buckets[-1][0].anchor_date).days > window_days:
                buckets.append([item])
            else:
                buckets[-1].append(item)
        for bucket in buckets:
            if len(bucket) <= 1:
                continue
            ranked = sorted(bucket, key=quality_key, reverse=True)
            plan.append((ranked[0], ranked[1:]))
    return plan


def _is_safe_report_tree(tree_path: Path, reports_dir: Path) -> bool:
    """双重路径安全校验：仅允许删除 `reports/<ticker>/<TREE_RE>` 下的合规报告树。"""
    try:
        resolved_reports = reports_dir.resolve()
        resolved_tree = tree_path.resolve()
        rel = resolved_tree.relative_to(resolved_reports)
    except ValueError:
        return False
    if len(rel.parts) != 2:
        return False
    ticker_part, tree_part = rel.parts
    if ticker_part in FUNC_DIRS or not TREE_RE.match(tree_part):
        return False
    return resolved_tree.is_dir()


def apply_dedup(
    plan: list[tuple[TreeCandidate, list[TreeCandidate]]],
    reports_dir: Path = REPORTS_DIR,
) -> tuple[int, int]:
    """执行删除计划，并清理因合并别名而变空的标的目录。返回 `(删除树数, 清理空目录数)`。"""
    removed_trees = 0
    touched_parents: set[Path] = set()
    for _kept, dropped in plan:
        for item in dropped:
            if not _is_safe_report_tree(item.tree_path, reports_dir):
                raise RuntimeError(f"安全护栏拒绝删除非报告树路径: {item.tree_path}")
            touched_parents.add(item.tree_path.parent)
            shutil.rmtree(item.tree_path)
            removed_trees += 1

    removed_dirs = 0
    for parent in sorted(touched_parents):
        if parent.exists() and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            removed_dirs += 1
    return removed_trees, removed_dirs


def _fmt_cand(c: TreeCandidate) -> str:
    m = c.metrics
    ch = f"{m.get('channels_ok', '?')}/{m.get('channels_total', '?')}"
    g = m.get("decisive_gaps", "")
    g_s = str(g) if g != "" else "?"
    return f"{c.ticker_dir}/{c.tree_path.name} ({c.anchor_date}, ch={ch}, gap={g_s}, v={m.get('verif_marks', 0)})"


def main() -> int:
    ap = argparse.ArgumentParser(description="短时间间隔重复报告树清理器（只保留每窗口质量最高者）")
    ap.add_argument("--window-days", type=int, default=2, help="有界非链式时间窗口（自然日，默认 2）")
    ap.add_argument("--apply", action="store_true", help="真正执行删除（默认只读 --plan 预览）")
    args = ap.parse_args()

    if args.window_days < 0:
        print("✗ --window-days 不能为负数", file=sys.stderr)
        return 1

    cands = scan_candidates(REPORTS_DIR)
    plan = plan_dedup(cands, window_days=args.window_days)
    total_drop = sum(len(d) for _, d in plan)

    print("=" * 84)
    print(
        f"短间隔重复报告去重（窗口 ≤{args.window_days} 天，非链式）："
        f"共扫描 {len(cands)} 棵 · 命中 {len(plan)} 簇 · 拟删除 {total_drop} 棵 · 保留 {len(cands) - total_drop} 棵"
    )
    print("=" * 84)
    for kept, dropped in plan:
        print(f"  [{kept.canonical_symbol}] 保留 ★ {_fmt_cand(kept)}")
        for d in dropped:
            print(f"               清理 ✗ {_fmt_cand(d)}")

    if not args.apply:
        print("\n（只读预览模式，未删除任何文件；确认无误后加 --apply 执行）")
        return 0

    rm_trees, rm_dirs = apply_dedup(plan, REPORTS_DIR)
    print(f"\n✓ 已删除 {rm_trees} 棵低质量重复报告树，清理 {rm_dirs} 个空标的目录。")
    print("  ⇒ 请接着重跑 _reports_index.py、_scorecard.py 与 _outcome_tracker.py --offline 同步索引与记分卡。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
