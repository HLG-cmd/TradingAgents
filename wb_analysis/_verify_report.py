# lifecycle: maintenance
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe wb_analysis/_verify_report.py
"""渲染后反读校验器 —— 用上游解析器验证报告树，不依赖 assemble 的「契约校验通过」。

**为什么必须单独做这一步**（FRAMEWORK 与 WORKFLOW 都强调过）：
`assemble.py` 打印的「契约校验通过」只覆盖**格式**；它比较的是自己声明的评级与
自己渲染的内容，属于自洽检查。真正要防的是**上游解析器把评级读成别的词**——
`extract_rating` 是两段式：先找 `Rating: X` 标签，退化后扫描全文取**第一个**五档英文词。
因此必须把**产物文件**重新交给上游解析器读一遍。

用法：
    python wb_analysis/_verify_report.py <report_tree_dir>
    python wb_analysis/_verify_report.py reports/GOOG_20260917_151945
"""
from __future__ import annotations

import re
import sys
from collections import Counter
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tradingagents.agents.utils.rating import RATINGS_5_TIER, extract_rating  # noqa: E402
from wb_analysis._contract import FINAL_PROPOSAL, PROPOSAL_STRICT_RE as TRADER_RE  # noqa: E402

# ⚠️ 2026-10-10：`TRADER_RE` 此前在本文件与 `assemble.py:54` **逐字各写了一遍**
#   （同为 `FINAL TRANSACTION PROPOSAL:\s*\*\*(BUY|HOLD|SELL)\*\*` + re.I），
#   而 `_contract` 里已有等价正则 ⇒ 改为 import 单一来源。
#   `re` 仍被本文件其它地方使用，故保留其 import。


_REQUIRED_NON_CORE_FILES = (
    "complete_report.md",
    "1_analysts/market.md",
    "1_analysts/fundamentals.md",
    "1_analysts/news.md",
    "1_analysts/sentiment.md",
    "2_research/bull.md",
    "2_research/bear.md",
    "4_risk/aggressive.md",
    "4_risk/conservative.md",
    "4_risk/neutral.md",
)

_SEAT_FILES = (
    "2_research/manager.md",
    "3_trading/trader.md",
    "5_portfolio/decision.md",
    "4_risk/aggressive.md",
    "4_risk/conservative.md",
    "4_risk/neutral.md",
)


def _check_core_seats(tree: Path) -> list[str]:
    """用上游解析器反读 manager / decision / trader 三处核心席位与收尾契约。"""
    fails: list[str] = []
    mgr = tree / "2_research" / "manager.md"
    dec = tree / "5_portfolio" / "decision.md"
    trd = tree / "3_trading" / "trader.md"

    if mgr.exists():
        got = extract_rating(mgr.read_text(encoding="utf-8"))
        ok = got in RATINGS_5_TIER
        print(f"  研究经理 (2_research/manager.md)  -> {got}   {'✓' if ok else '✗ 无法解析'}")
        if not ok:
            fails.append("manager.md 评级无法被上游解析器识别")
    else:
        fails.append("缺少 2_research/manager.md")
        print("  研究经理 -> 文件缺失 ✗")

    if dec.exists():
        got = extract_rating(dec.read_text(encoding="utf-8"))
        ok = got in RATINGS_5_TIER
        print(f"  组合经理 (5_portfolio/decision.md) -> {got}   {'✓' if ok else '✗ 无法解析'}")
        if not ok:
            fails.append("decision.md 评级无法被上游解析器识别")
    else:
        fails.append("缺少 5_portfolio/decision.md")
        print("  组合经理 -> 文件缺失 ✗")

    if trd.exists():
        t = trd.read_text(encoding="utf-8")
        m = TRADER_RE.search(t)
        lines = t.strip().splitlines()
        last = lines[-1].strip() if lines else ""
        first = t.splitlines()[0].strip() if t.splitlines() else ""
        print(f"  交易员 **Action**  -> {first}")
        print(f"  交易员收尾行      -> {m.group(1).upper() if m else 'MISSING'}")
        print(f"  交易员真正末行    -> {last}")
        if not m:
            fails.append("trader.md 缺少 FINAL TRANSACTION PROPOSAL 收尾行")
        if not last.upper().startswith(FINAL_PROPOSAL):
            fails.append(f"trader.md 末行不是契约行：{last!r}")
    else:
        fails.append("缺少 3_trading/trader.md")
        print("  交易员 -> 文件缺失 ✗")
    return fails


def _check_required_files(tree: Path) -> list[str]:
    """校验除三核心席位外的 10 份必需文件是否齐全。"""
    missing = [r for r in _REQUIRED_NON_CORE_FILES if not (tree / r).exists()]
    if missing:
        print(f"\n  文件完整性: ✗ 缺 {missing}")
        return [f"缺少文件: {missing}"]
    print(f"\n  文件完整性: ✓ 本表 {len(_REQUIRED_NON_CORE_FILES)} 项齐全（manager / trader / decision 已在上方单独校验）")
    return []


def _detect_report_spam(cr_text: str) -> list[str]:
    """检测 complete_report.md 段落内连续复读同一长句（≥3 次）的恶性灌水。"""
    hits: list[str] = []
    for p_idx, para in enumerate(cr_text.split("\n\n")):
        p_clean = para.strip()
        if not p_clean:
            continue
        sents = [s.strip() for s in re.split(r"[。！？\n\r]+", p_clean) if len(s.strip()) >= 8]
        sents = [
            s for s in sents
            if not set(s).issubset(set("|-: *#`"))
            and not s.startswith("#")
            and not s.startswith("|")
        ]
        for s, count in Counter(sents).items():
            if count >= 3:
                hits.append(f"第 {p_idx+1} 段句子重复 {count} 次：\"{s[:30]}…\"")
    return hits


def _tier_hits(text: str) -> int:
    """统计五档英文评级词出现次数（剔除已授权的 `## 决策卡` 摘要区块）。"""
    cleaned = re.sub(r"## 决策卡.*?(?=\n## )", "", text, flags=re.S)
    return sum(len(re.findall(rf"\b{w}\b", cleaned)) for w in RATINGS_5_TIER)


def _check_five_tier_seats(tree: Path, cr_text: str | None) -> list[str]:
    """校验 6 席每席五档英文词恰 1 处，且合成报告总数与 6 席合计一致。"""
    fails: list[str] = []
    per_seat: list[tuple[str, int]] = []
    for rel in _SEAT_FILES:
        f = tree / rel
        if f.exists():
            per_seat.append((rel, _tier_hits(f.read_text(encoding="utf-8"))))
    total_seats = sum(n for _, n in per_seat)
    off = [f"{rel}={n}" for rel, n in per_seat if n != 1]
    print(f"\n  五档词席位: 6 席合计 {total_seats} 处" + (f"，异常 {off}" if off else "，每席恰 1 处 ✓"))
    if off:
        fails.append(f"五档英文词出现次数不是恰 1 处（{off}）")
    if cr_text is not None:
        n_cr = _tier_hits(cr_text)
        if n_cr != total_seats:
            fails.append(
                f"complete_report.md 五档词 {n_cr} 处 ≠ 6 席合计 {total_seats} 处"
                " ⇒ **合成环节引入了额外评级词**"
            )
            print(f"  ✗ complete_report.md 五档词 {n_cr} 处，与 6 席合计 {total_seats} 处不符")
    return fails


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    tree = Path(sys.argv[1])
    if not tree.is_dir():
        print(f"✗ 报告树不存在: {tree}")
        return 1

    print("=" * 66)
    print(f"反读校验: {tree}")
    print("=" * 66)

    fails: list[str] = []
    fails.extend(_check_core_seats(tree))
    fails.extend(_check_required_files(tree))

    cr = tree / "complete_report.md"
    cr_text = cr.read_text(encoding="utf-8") if cr.exists() else None
    if cr_text is not None:
        print(f"  complete_report.md: {len(cr_text):,} 字符")
        if "附：数据缺口与说明" not in cr_text:
            print("  ⚠ complete_report.md 未包含「附：数据缺口与说明」章节")
        cr_spam = _detect_report_spam(cr_text)
        if cr_spam:
            fails.append(f"complete_report.md 存在恶性死循环灌水（{len(cr_spam)} 处）：{cr_spam[0]}")
            print(f"  ✗ complete_report.md 发现恶性死循环灌水：{cr_spam[0]}")

    fails.extend(_check_five_tier_seats(tree, cr_text))

    print()
    if fails:
        print("✗ 校验失败：")
        for f in fails:
            print(f"    - {f}")
        return 2
    print("✓ 全部通过：评级可被上游解析器正确识别，三处动作与收尾行一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
