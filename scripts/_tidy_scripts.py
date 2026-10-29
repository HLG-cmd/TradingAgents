# lifecycle: maintenance
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe scripts/_tidy_scripts.py [--check|--apply|--new 名字 --serves 标的 日期]
"""全项目脚本生命周期管理：覆盖 `quant/` · `wb_analysis/` · `scripts/` 三个代码目录。

## 要解决的问题
临时探针与长期工具**从文件名和内容上看不出区别**，于是目录只增不减、没人敢删。
本工具让每个 `.py` 都必须声明自己的身份，并按身份归位。

## 生命周期（写在文件头部注释里，`ast` 解析不受影响）
    # lifecycle: reusable | maintenance | oneoff
    # created: YYYY-MM-DD
    # serves: <标的> <日期>      （仅 oneoff 需要）
    # usage: <命令行>

| 身份 | 含义 | 归位 |
|---|---|---|
| `reusable` | 每次分析都可能用到 | 留在原目录 |
| `maintenance` | 门禁 / 清理 / 索引 / 健康检查 | 留在原目录 |
| `oneoff` | 为某次结论临时写的探针（**是审计线索，不删**） | 移入同级 `_oneoff/` |

**豁免**：`__init__.py`（包标记）与 `conftest.py`（pytest 配置）不是脚本 ⇒ 显式豁免并在输出里标注，**不静默跳过**。

## 用法
  ./.venv/Scripts/python.exe scripts/_tidy_scripts.py --check      # 门禁：有未声明即失败
  ./.venv/Scripts/python.exe scripts/_tidy_scripts.py --report     # 打印分布
  ./.venv/Scripts/python.exe scripts/_tidy_scripts.py --apply       # 归位 + 生成 docs/TOOLS.md
  ./.venv/Scripts/python.exe scripts/_tidy_scripts.py --new 探针名 --serves NFLX 2026-09-21
"""
import argparse
import ast
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wb_analysis import _clock  # noqa: E402

# 三个代码目录都参与生命周期管理（原先只覆盖 scripts/ ⇒ 那是"半套机制"）
DIRS = [ROOT / "quant", ROOT / "wb_analysis", ROOT / "scripts"]
SELF = Path(__file__).name
VALID = {"reusable", "maintenance", "oneoff"}
EXEMPT = {"__init__.py", "conftest.py"}
INDEX = ROOT / "docs" / "TOOLS.md"
REPORTS = ROOT / "reports"

TEMPLATE = '''"""__PURPOSE__

lifecycle: oneoff
created: __DATE__
serves: __SERVES__
"""
# lifecycle: oneoff
# created: __DATE__
# serves: __SERVES__
# usage: ./.venv/Scripts/python.exe scripts/_oneoff/__NAME__ <参数>

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    print("[oneoff] __NAME__ 尚未实现")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def read_header(p: Path) -> dict:
    t = p.read_text(encoding="utf-8", errors="replace")[:2000]
    out = {}
    for key in ("lifecycle", "created", "serves", "usage"):
        m = re.search(rf"^#\s*{key}:\s*(.+)$", t, re.M)
        if m:
            out[key] = m.group(1).strip()
    return out


def git_ignored(paths: list[Path]) -> set[Path]:
    """返回其中被 git 忽略的路径。

    索引是**已提交的产物**，因此只能描述会被提交的文件：`scripts/_oneoff/` 这类
    本地收件箱（.gitignore 忽略）一旦进索引，干净克隆里就会全部变成「已不存在」，
    `--check` 在 CI 上必红（实测 gates job 首跑即红）。
    """
    if not paths:
        return set()
    try:
        # ★ 必须用 `-z`：默认模式下 git 会给含特殊字符的路径**加引号**，
        #   实测输出 `"D:/.../_normalize_eol.py"`（带引号）⇒ Path 比对全部失配、
        #   过滤静默失效（正是本文件反复警告的「检查器静默失效」）。
        r = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"], cwd=str(ROOT),
            input="\0".join(str(p) for p in paths),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return set()
    return {Path(x) for x in r.stdout.split("\0") if x}


def scan() -> tuple[list[tuple[Path, dict]], list[Path], list[Path]]:
    tagged, untagged, exempt = [], [], []
    for d in DIRS:
        if not d.is_dir():
            continue
        for p in sorted(list(d.glob("*.py")) + list((d / "_oneoff").glob("*.py"))):
            if p.name == SELF:
                continue
            if p.name in EXEMPT:
                exempt.append(p)
                continue
            h = read_header(p)
            (tagged if h.get("lifecycle") in VALID else untagged).append(
                (p, h) if h.get("lifecycle") in VALID else p)
    tagged = [(p, h) for p, h in tagged]        # type: ignore[misc]
    untagged = [p for p in untagged if isinstance(p, Path)]
    # ★ 2026-10-24：git 忽略的文件不进索引（它们是本地收件箱，不会随仓库分发）
    ignored = git_ignored([p for p, _ in tagged] + untagged + exempt)
    if ignored:
        tagged = [(p, h) for p, h in tagged if p not in ignored]
        untagged = [p for p in untagged if p not in ignored]
        exempt = [p for p in exempt if p not in ignored]
    return tagged, untagged, exempt


def doc_first_line(p: Path) -> str:
    try:
        d = ast.get_docstring(ast.parse(p.read_text(encoding="utf-8", errors="replace")))
    except Exception:  # noqa: BLE001
        return "（无法解析）"
    return (d or "（无文档字符串）").split("\n")[0][:68]


def write_index(tagged: list[tuple[Path, dict]], exempt: list[Path]) -> Path:
    groups: dict[str, list[tuple[Path, dict]]] = {"reusable": [], "maintenance": [], "oneoff": []}
    for p, h in tagged:
        groups[h["lifecycle"]].append((p, h))
    L = ["# 工具索引（自动生成，勿手改）", "",
         f"- 生成时间：{_clock.now():%Y-%m-%d %H:%M}",
         "- 覆盖目录：" + " · ".join(f"`{d.name}/`" for d in DIRS),
         "- **每个 `.py` 头部必须声明 `# lifecycle: reusable | maintenance | oneoff`**；",
         "  新增探针用 `scripts/_tidy_scripts.py --new <名字> --serves <标的> <日期>` 生成。", "",
         "| 身份 | 含义 | 归位 |", "|---|---|---|",
         "| `reusable` | 每次分析都可能用到 | 留在原目录 |",
         "| `maintenance` | 门禁 / 清理 / 索引 / 健康检查 | 留在原目录 |",
         "| `oneoff` | 为某次结论临时写的探针（**审计线索，不删**） | 移入同级 `_oneoff/` |", ""]
    for key, title, note in (
        ("reusable", "reusable —— 每次分析都可能用到", ""),
        ("maintenance", "maintenance —— 项目维护（门禁 / 清理 / 索引）", ""),
        ("oneoff", "oneoff —— 为某次结论临时写的探针",
         "> **`_oneoff/` 是本地审计收件箱（`.gitignore` 忽略，不入对外仓库）**："
         "探针服务的那一轮交付并封存后，会**随案卷进 "
         "`reports/<标的>/<时间戳>/_source.zip`**，`_oneoff/` 于是回到空 —— **看到它空是正常的**。"
         "治理类一次性脚本（如 `_fix_round3.py`）同步留存于**历史 commit** 中；确需长期冷备份时放**项目外**（与仓库平级），不得在仓库内建备份目录。"),
    ):
        L += ["", f"## {title}", ""]
        if note:
            L += [note, ""]
        L += ["| 文件 | 用途 | 用法 / 服务于 |", "|---|---|---|"]
        items = sorted(groups[key], key=lambda x: x[0].as_posix())
        if not items:
            L.append("| （空） | — | — |")
        for p, h in items:
            extra = h.get("serves") or h.get("usage") or "—"
            L.append(f"| `{p.relative_to(ROOT).as_posix()}` | {doc_first_line(p)} | {extra} |")
    L += ["", "## 豁免（不是脚本，无需声明）", "", "| 文件 | 原因 |", "|---|---|"]
    for p in sorted(exempt):
        L.append(f"| `{p.relative_to(ROOT).as_posix()}` | 包标记 / pytest 配置 |")
    L += ["", "> 规则：探针若**第二次被复用**，就补文档 + `# usage:` 提升为 `reusable` —— **复用即升级**。", ""]
    INDEX.parent.mkdir(parents=True, exist_ok=True)
    INDEX.write_text("\n".join(L) + "\n", encoding="utf-8", newline="\n")
    return INDEX


def sealed_oneoff_names() -> set[str]:
    """收集已随案卷封存进 `_source.zip` 的 oneoff 探针名。

    ★ 设计行为：探针服务的那一轮交付并封存后，会**随案卷进报告树的 `_source.zip`**，
    `scripts/_oneoff/` 于是删掉该文件（见 `write_index` 里 oneoff 段的说明）。
    ⇒ 这类脚本「磁盘上没有、但索引里还留着」是**正常的审计留痕**，不是索引过期。
    """
    names: set[str] = set()
    for zp in REPORTS.glob("*/*/_source.zip"):
        try:
            with zipfile.ZipFile(zp) as z:
                for n in z.namelist():
                    if n.startswith("oneoff/") and n.endswith(".py"):
                        names.add(n.split("/", 1)[1])
        except Exception:  # noqa: BLE001
            continue
    return names


def index_drift(tagged: list[tuple[Path, dict]], exempt: list[Path]) -> dict:
    """比对 `docs/TOOLS.md` 与受管脚本集合，返回 {'missing': [...], 'extra': [...]}。

    ★ 2026-10-18 立：此前 `--check` 只验「每个 .py 有 lifecycle 声明」，
    **不验「每个 .py 都进了索引」** ⇒ `collect_a_stock.py`（2026-10-18 新增）写了声明、
    门禁全绿，却在 `TOOLS.md` 里查不到 ⇒ 读文档的人以为没这个工具。本函数补该盲区。

    - `missing`：受管脚本未出现在索引中（新脚本忘了重生成索引）
    - `extra` ：索引里有、但磁盘上已不存在，**且未被封存**（脚本被删/改名后索引未更新）

    两类**不算** extra（否则全是假阳性）：
      1. 豁免文件（`__init__.py` / `conftest.py`）—— 在索引里单列「豁免」表；
      2. 已封存进 `_source.zip` 的 oneoff 探针 —— 按设计就该从 `_oneoff/` 消失。
    """
    if not INDEX.exists():
        return {"missing": ["<docs/TOOLS.md 不存在>"], "extra": []}
    text = INDEX.read_text(encoding="utf-8", errors="replace")
    # 索引里每行形如 | `wb_analysis/xxx.py` | 用途 | 用法 |
    indexed = set(re.findall(r"^\|\s*`([^`]+\.py)`", text, re.M))
    # ★ 2026-10-24：索引里若有被 git 忽略的条目（历史残留），不算「多」——
    #   它们在干净克隆里本就不存在，判失败只会制造跨机器假红。
    _ign = git_ignored([ROOT / x for x in indexed])
    indexed = {x for x in indexed if (ROOT / x) not in _ign}
    exempt_names = {p.relative_to(ROOT).as_posix() for p in exempt}
    sealed = {f"scripts/_oneoff/{n}" for n in sealed_oneoff_names()}
    expected = {p.relative_to(ROOT).as_posix() for p, _h in tagged}
    return {
        "missing": sorted(expected - indexed),
        "extra": sorted((indexed - expected) - exempt_names - sealed),
    }


def out_name() -> str:
    return INDEX.relative_to(ROOT).as_posix()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--new", default=None, metavar="NAME")
    ap.add_argument("--serves", default="")
    args = ap.parse_args()

    if args.new:
        d = ROOT / "scripts" / "_oneoff"
        d.mkdir(parents=True, exist_ok=True)
        name = args.new if args.new.endswith(".py") else f"{args.new}.py"
        p = d / name
        if p.exists():
            print(f"✗ 已存在：{p.relative_to(ROOT).as_posix()}")
            return 1
        p.write_text(
            TEMPLATE.replace("__NAME__", name).replace("__DATE__", _clock.iso_today())
                    .replace("__SERVES__", args.serves or "（待填）")
                    .replace("__PURPOSE__", "一行说明这个探针要回答什么问题。"),
            encoding="utf-8", newline="\n")
        print(f"✓ 已生成 {p.relative_to(ROOT).as_posix()}")
        return 0

    tagged, untagged, exempt = scan()
    misplaced = [p for p, h in tagged if h["lifecycle"] == "oneoff" and p.parent.name != "_oneoff"]
    if args.check:
        if untagged:
            print(f"✗ {len(untagged)} 个脚本缺少 `# lifecycle:` 声明：")
            for p in untagged:
                print(f"    {p.relative_to(ROOT).as_posix()}")
            print("  ⇒ 补声明（reusable / maintenance / oneoff）后重试。")
            return 1
        if misplaced:
            print(f"✗ {len(misplaced)} 个 oneoff 脚本尚未移入 `_oneoff/` 目录：")
            for p in misplaced:
                print(f"    {p.relative_to(ROOT).as_posix()}")
            print("  ⇒ 跑 `scripts/_tidy_scripts.py --apply` 归位。")
            return 1
        # ★ 2026-10-18 新增：索引覆盖度检查（此前是盲区）
        #   原 --check 只验「每个 .py 有 lifecycle 声明」，不验「每个 .py 都进了 docs/TOOLS.md」
        #   ⇒ 新脚本只要写了声明就能过门禁，但在索引里查不到，读文档的人以为没有这个工具，
        #     下次重复造轮子。现补上：索引必须覆盖全部受管脚本。
        drift = index_drift(tagged, exempt)
        if drift["missing"] or drift["extra"]:
            print(f"✗ docs/TOOLS.md 与受管脚本不一致（{out_name()} 过期）：")
            for miss in drift["missing"]:
                print(f"    缺 {miss}")
            for extra in drift["extra"]:
                print(f"    多（已不存在且未封存）{extra}")
            print("  ⇒ 跑 `scripts/_tidy_scripts.py --apply` 重生成索引。")
            return 1
        print(f"✓ 全部 {len(tagged)} 个脚本均已声明生命周期"
              f"（豁免 {len(exempt)}：{', '.join(p.name for p in exempt)}）")
        print(f"✓ 索引覆盖度：{out_name()} 与 {len(tagged)} 个受管脚本一致")
        return 0

    by_dir: dict[str, dict[str, int]] = {}
    for p, h in tagged:
        d = p.relative_to(ROOT).parts[0]
        by_dir.setdefault(d, {})
        by_dir[d][h["lifecycle"]] = by_dir[d].get(h["lifecycle"], 0) + 1
    print("=" * 88)
    print("脚本生命周期分布")
    print("=" * 88)
    for d in sorted(by_dir):
        print(f"  {d:14s} " + " · ".join(f"{k}={v}" for k, v in sorted(by_dir[d].items())))
    print(f"  豁免 {len(exempt)}：{', '.join(p.name for p in exempt)}")
    if untagged:
        print(f"\n  ★ 未声明 {len(untagged)} 个：")
        for p in untagged:
            print(f"      {p.relative_to(ROOT).as_posix()}")

    if args.apply:
        moved = 0
        for p, h in tagged:
            if h["lifecycle"] == "oneoff" and p.parent.name != "_oneoff":
                dst_dir = p.parent / "_oneoff"
                dst_dir.mkdir(exist_ok=True)
                dst = dst_dir / p.name
                shutil.copy2(p, dst)
                if dst.stat().st_size == p.stat().st_size:
                    p.unlink()
                    moved += 1
                    print(f"  → 移入 {dst.relative_to(ROOT).as_posix()}")
        if moved == 0:
            print("  （无需移动：oneoff 都已在 _oneoff/ 或不存在）")
        tagged2, _, exempt2 = scan()
        out = write_index(tagged2, exempt2)
        print(f"\n[索引] 已写入 {out.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
