# lifecycle: maintenance
# created: 2026-10-31
# usage: ./.venv/Scripts/python.exe scripts/_prune_cold_reports.py [--days 30] [--mode slices|tree] [--apply]
"""历史旧报告清理与磁盘瘦身工具（支持方案B：切片瘦身；以及方案A：整树删除）。

用途：
  当历史报告树数量逐渐增长（如超过 100 棵、占用近百兆空间）时，
  本工具提供安全、彻底的旧数据瘦身清理能力。

  模式说明：
  1. `--mode slices`（方案B，默认推荐）：
     对已封存（拥有 _source.zip）且超过指定保留天数（默认 30 天）的历史旧报告树，
     删除 12 角色切片子目录（1_analysts/ ~ 5_portfolio/），
     保留主报告 complete_report.md、RUN.json 与审计包 _source.zip。
     既释放了大量冗余 inode 和磁盘空间，又完整保留了可读报告与可追溯历史！
  2. `--mode tree`（方案A）：
     物理删除整棵历史旧报告树。

安全原则（遵循 TradingAgents 铁律）：
  1. 默认只读盘点（Dry-Run）—— 输出待瘦身/删除的清单及预计释放体积，不修改任何文件；
  2. 只有显式传入 `--apply` 时才执行实际删除操作；
  3. 仅清理已密封（存在 _source.zip）的完整报告树，未密封草稿绝不误删；
  4. 清理前确保 RUN.json 中关键评级与元数据已固化，防止下游索引降级；
  5. 操作完成后自动触发索引与质量记分卡重建，保持 INDEX.md 与 QUALITY.csv 强一致。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPORTS_DIR = ROOT / "reports"

from wb_analysis import _clock
from wb_analysis._log import log_gap
from wb_analysis._paths import SLICE_DIRS, TREE_RE, iter_report_trees


def parse_tree_date(tree: Path) -> dt.date | None:
    """从 RUN.json 或目录名中解析报告日期。"""
    run_file = tree / "RUN.json"
    if run_file.exists():
        try:
            data = json.loads(run_file.read_text(encoding="utf-8"))
            if "data_date" in data:
                return dt.date.fromisoformat(data["data_date"])
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            log_gap(f"prune_cold_reports.parse_tree_date.{tree.name}", exc)
    m = TREE_RE.match(tree.name)
    if m:
        try:
            return dt.datetime.strptime(m.group(2), "%Y%m%d").date()
        except ValueError:
            pass
    return None


def partition_trees(
    trees: list[Path], today: dt.date, days: int
) -> tuple[list[Path], list[tuple[Path, dt.date, int]]]:
    """把报告树划分为活跃树与满足封存天数阈值的冷报告树。"""
    cold_trees: list[tuple[Path, dt.date, int]] = []
    active_trees: list[Path] = []
    for t in trees:
        d = parse_tree_date(t)
        if not d:
            active_trees.append(t)
            continue
        age_days = (today - d).days
        if age_days > days and (t / "_source.zip").exists():
            cold_trees.append((t, d, age_days))
        else:
            active_trees.append(t)
    return active_trees, cold_trees


def preview_cold_trees(cold_trees: list[tuple[Path, dt.date, int]], mode: str) -> tuple[int, int]:
    """打印冷报告树分区清单并返回 (总预计释放字节数, 拟清理切片文件数)。"""
    grouped: dict[str, list[tuple[Path, dt.date, int]]] = defaultdict(list)
    for t, d, age in cold_trees:
        grouped[d.strftime("%Y%m")].append((t, d, age))

    total_bytes = 0
    total_files_pruned = 0
    for month, items in sorted(grouped.items()):
        print(f"\n[月份分区: {month}] 共有 {len(items)} 棵报告树拟处理:")
        for t, d, age in items:
            if mode == "slices":
                target_subdirs = [t / sd for sd in SLICE_DIRS if (t / sd).is_dir()]
                tree_bytes = 0
                tree_files = 0
                for sd in target_subdirs:
                    for f in sd.rglob("*"):
                        if f.is_file():
                            tree_files += 1
                            tree_bytes += f.stat().st_size
                total_bytes += tree_bytes
                total_files_pruned += tree_files
                size_kb = tree_bytes / 1024.0
                status_str = (
                    f"可清理切片: {tree_files:2d} 个文件 ({size_kb:6.1f} KB)"
                    if tree_files > 0
                    else "切片已清理过"
                )
                print(f"  · {t.name:<32} 日期: {d} (已生成 {age} 天)  {status_str}")
            else:
                tree_bytes = sum(f.stat().st_size for f in t.rglob("*") if f.is_file())
                total_bytes += tree_bytes
                size_kb = tree_bytes / 1024.0
                print(f"  · {t.name:<32} 日期: {d} (已生成 {age} 天)  体积: {size_kb:6.1f} KB")
    return total_bytes, total_files_pruned


def apply_cold_prune(cold_trees: list[tuple[Path, dt.date, int]], mode: str) -> int:
    """实际执行清理（切片瘦身或整树物理删除）。"""
    from wb_analysis._reports_index import read_ratings

    processed_count = 0
    for t, _, _ in cold_trees:
        try:
            if mode == "slices":
                run_file = t / "RUN.json"
                if run_file.exists():
                    try:
                        run_data = json.loads(run_file.read_text(encoding="utf-8"))
                        rr = run_data.get("ratings") or {}
                        if not any(rr.values()):
                            r_map = read_ratings(t)
                            run_data["ratings"] = {
                                "research_manager": r_map.get("manager"),
                                "trader_action": r_map.get("trader"),
                                "portfolio_manager": r_map.get("pm"),
                            }
                            run_file.write_text(
                                json.dumps(run_data, indent=2, ensure_ascii=False),
                                encoding="utf-8",
                            )
                    except (
                        OSError,
                        UnicodeDecodeError,
                        json.JSONDecodeError,
                        ValueError,
                        TypeError,
                        AttributeError,
                    ) as exc:
                        log_gap(f"prune_cold_reports.persist_ratings.{t.name}", exc)
                        print(f"  ⚠️ 回写 RUN.json 评级失败 ({t.name}): {exc}")
                for sd in SLICE_DIRS:
                    sub_p = t / sd
                    if sub_p.is_dir():
                        shutil.rmtree(sub_p)
                processed_count += 1
            else:
                shutil.rmtree(t)
                processed_count += 1
                parent = t.parent
                if parent != REPORTS_DIR and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
        except Exception as e:  # noqa: BLE001
            print(f"  ✗ 处理失败 {t.name}: {e}")
    return processed_count


def sync_indices() -> None:
    """清理后重新同步生成报告索引与质量记分卡。"""
    print("\n[SYNC] 正在同步更新 INDEX.md 与 QUALITY.csv...")
    try:
        subprocess.run([sys.executable, str(ROOT / "wb_analysis" / "_reports_index.py")], check=True)
        subprocess.run([sys.executable, str(ROOT / "wb_analysis" / "_scorecard.py")], check=True)
        print("✓ 报告索引与质量记分卡已全量更新。")
    except Exception as e:  # noqa: BLE001
        print(f"⚠ 同步索引失败: {e}")


def main() -> int:
    parser = argparse.ArgumentParser(description="历史旧报告清理与磁盘瘦身工具")
    parser.add_argument("--days", type=int, default=30, help="清理阈值天数（默认清理 30 天以前的报告）")
    parser.add_argument(
        "--mode",
        choices=["slices", "tree"],
        default="slices",
        help="瘦身模式：slices (方案B: 删除12角色中间切片，保留整篇报告与审计包，默认)；tree (方案A: 删除整棵树)",
    )
    parser.add_argument("--apply", action="store_true", help="确认执行直接清理并同步索引（默认只读预览）")
    args = parser.parse_args()

    today = _clock.market_date()
    threshold_date = today - dt.timedelta(days=args.days)
    mode_label = (
        "方案B (切片瘦身: 仅清理 12 角色散落子目录，保留整篇报告与审计包)"
        if args.mode == "slices"
        else "方案A (整树物理删除)"
    )

    print("=" * 80)
    print(f"TradingAgents 历史旧报告瘦身盘点 [{mode_label}]")
    print(f"阈值: > {args.days} 天（即 {threshold_date} 之前生成的报告）")
    print("=" * 80)

    trees = [tr for _, tr in iter_report_trees(REPORTS_DIR)]
    active_trees, cold_trees = partition_trees(trees, today, args.days)

    print(f"当前报告树总数: {len(trees)} 棵")
    print(f"保留（活跃）报告树: {len(active_trees)} 棵")
    print(f"拟瘦身（冷）报告树: {len(cold_trees)} 棵")
    print("-" * 80)

    if not cold_trees:
        print("✓ 当前无满足清理条件的历史旧报告，无需清理。")
        return 0

    total_bytes, total_files = preview_cold_trees(cold_trees, args.mode)
    total_mb = total_bytes / (1024 * 1024)
    if args.mode == "slices":
        print(f"\n预计释放磁盘空间: {total_mb:.2f} MB，拟清理冗余切片文件: {total_files} 个")
    else:
        print(f"\n预计释放磁盘空间: {total_mb:.2f} MB")

    if not args.apply:
        print("\n[DRY-RUN] 当前为只读预览模式，未做任何修改。")
        print("若确认执行操作与索引更新，请追加参数: --apply")
        return 0

    print(f"\n[APPLY] 正在执行历史旧报告清理 [{mode_label}]...")
    processed_count = apply_cold_prune(cold_trees, args.mode)
    action_name = "切片瘦身" if args.mode == "slices" else "物理删除"
    print(f"✓ 成功完成 {processed_count} 棵历史旧报告树的{action_name}。")

    sync_indices()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
