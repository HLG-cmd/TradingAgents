# lifecycle: maintenance
# created: 2026-09-23
# usage: ./.venv/Scripts/python.exe scripts/_health.py [--quiet] [--ci]
"""项目健康检查：**一条命令看整个项目状态**（把散落的各处门禁汇总成一个入口）。

## 为什么需要
此前有 5 个各自独立的检查，但要跑 5 条命令、看 5 种输出格式：
  `wb_analysis/_selftest.py` · `scripts/_tidy_scripts.py --check` ·
  `wb_analysis/_reports_index.py --check` · `wb_analysis/_seal_run.py --plan`
  · 以及"根目录有没有散落文件""版本库有没有漏配忽略"
⇒ 结果是**没人会每次全跑**，于是问题总是拖到累积之后才被发现。本工具把它们收成一条命令。

## 判读
  ✓ PASS  正常
  △ WARN  需要人工过目（不影响使用）
  ✗ FAIL  必须处理（退出码 1）

## 用法
  ./.venv/Scripts/python.exe scripts/_health.py          # 完整输出
  ./.venv/Scripts/python.exe scripts/_health.py --quiet  # 只印非 PASS 项
  ./.venv/Scripts/python.exe scripts/_health.py --ci     # 只跑仓库内生检查（CI 用）
"""
import argparse
import ast
import concurrent.futures
import os
import re
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
SKIP = {
    ".venv", ".git", "__pycache__", ".pytest_cache", ".cache", ".ruff_cache",
    "node_modules", ".box-agent", ".box-agent-scratch", ".workbuddy-ai", "reports",
    "gemini4_promo",
}

# ★ 2026-10-10：非 12 角色专用通道的豁免表与 `_reports_index.py` / `_seal_run.py` **同源**
#   （唯一定义源＝`wb_analysis/_contract.py`）。此前本检查只数文件数、不认豁免，
#   于是对同一份 TREASURY 文件，`_reports_index` 报「0 问题」而这里报 WARN —— 判据打架。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from wb_analysis._contract import is_non_tree_artifact  # noqa: E402
from wb_analysis._paths import FUNC_DIRS, TREE_RE  # noqa: E402


def run(args: list[str], timeout: int = 300) -> tuple[int, str]:
    try:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=str(ROOT), env=env)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 999, "超时"
    except Exception as exc:  # noqa: BLE001
        return 998, f"执行失败: {exc!r}"


def chk_selftest() -> tuple[str, str]:
    rc, out = run([PY, str(ROOT / "wb_analysis" / "_selftest.py")])
    m = re.search(r"全部\s*(\d+)\s*项通过", out)
    if rc == 0 and m:
        return "PASS", f"门禁自检 {m.group(1)}/{m.group(1)} 项通过"
    tail = [line for line in out.splitlines() if line.strip().startswith(("✗", "✓"))]
    return "FAIL", (tail[-1][:70] if tail else "自检未通过")


def chk_lifecycle() -> tuple[str, str]:
    rc, out = run([PY, str(ROOT / "scripts" / "_tidy_scripts.py"), "--check"])
    if rc == 0:
        m = re.search(r"全部\s*(\d+)\s*个脚本", out)
        return "PASS", f"{m.group(1) if m else '?'} 个脚本均已声明生命周期"
    # ★ 2026-10-16 修：原判据 `l.strip().startswith("    ")` 恒为 False
    #   —— `str.strip()` 已去掉前导空格，结果**永不可能**以 4 个空格开头。
    #   实测后果：健康检查显示「✗ FAIL 0 个脚本缺 lifecycle 或 serves 标记」，
    #   状态与计数自相矛盾，且真实文件名被掩盖（实际是 2 个 _oneoff 脚本）。
    #   改为「缩进 4 空格且非空」的原始行，与 `_tidy_scripts.py` 的输出格式对齐。
    # ★ 2026-10-22 修：不再自己给失败原因起标题。
    #   `_tidy_scripts.py --check` 未通过的原因**不止一种**，最常见的是新脚本还没被
    #   `--apply` 收进 `docs/TOOLS.md` 索引（脚本本身 `# lifecycle:` 头写得好好的）。
    #   原先一律报「缺 lifecycle 或 serves 标记」，会把真实原因盖掉 —— 实测被误导两次。
    #   ⇒ 透传工具自己的输出，它才是唯一知道原因的一方。
    first = out.strip().splitlines()[0][:80] if out.strip() else "(无输出)"
    bad = [line.strip() for line in out.splitlines()
           if line.startswith("    ") and line.strip()]
    detail = ("：" + "、".join(bad[:3]) + ("…" if len(bad) > 3 else "")) if bad else f"：{first}"
    return "FAIL", f"_tidy_scripts.py --check 未通过（rc={rc}）{detail}"


def chk_reports() -> tuple[str, str]:
    """报告层是否有堆积 / 孤儿 / 缺草稿。

    ★★ 2026-10-16 修（本日第 7 例「检查器判据缺陷」，**已实测复现**）：
    原判据把「0 条问题条目」直接当成「无问题」，但 **`n == 0` 有两种含义**：
      · 真的没有卫生问题（正常）；
      · **工具崩了 / 没跑起来 ⇒ 一条问题条目都没输出（同样 n == 0）**。
    ⇒ 两者不可区分 ⇒ **工具崩溃被读成「无问题」= 假绿**。

    实测：把 `_reports_index.py` 换成「exit 3 + 打印垃圾」的桩后，
    本函数仍返回 `PASS — 报告树 ? 棵，无堆积问题`。

    与铁律 3「静默失败」同族；`test_precheck_gate.py` 已为 `_precheck` 守住
    「崩溃 ≠ 检出问题」，但 **本检查当时没有同样的保护**。

    ⇒ 修法：**先验 rc，再看内容**。`rc != 0` 一律不得进 PASS 分支。

    ★★ 2026-10-19 修（同一判据的另一面）：`_reports_index.py --check` 的退出码
    **契约是「0=干净，1=检出问题」**（见其 `--help`）。上一版把 `rc != 0` 一律
    当成「工具崩溃」，于是「检出问题」被误报成「无法判断」的 FAIL，
    下面带清理入口（`_seal_run.py --orphans --apply`）的 WARN 分支**永远不可达**。
    ⇒ 只有 **`0/1` 之外**的退出码才是崩溃；`rc == 1` 却列不出任何问题条目时，
    才判「输出自相矛盾」。
    """
    rc, out = run([PY, str(ROOT / "wb_analysis" / "_reports_index.py"), "--check"])
    first = out.strip().splitlines()[0][:70] if out.strip() else "(无输出)"
    # ① 先验「工具是否真的跑成功」—— 崩溃时不得把「无输出」读成「无问题」
    if rc not in (0, 1):
        return "FAIL", f"`_reports_index.py --check` 未正常退出（rc={rc}）⇒ 无法判断，首行：{first}"
    lines = [line.strip() for line in out.splitlines() if line.strip().startswith("- [")]
    n = len(lines)
    if n == 0:
        m = re.search(r"报告树\s*(\d+)\s*棵", out)
        if not m:
            # ② 连「报告树 N 棵」都解析不到 ⇒ 输出格式已变，不能假定为 0
            return "WARN", ("`_reports_index.py --check` 输出无法解析（未见「报告树 N 棵」）"
                            "⇒ **不能假定为 0 问题**，请人工跑一次确认")
        if rc == 1:
            # ③ 退出码说「有问题」，却一条明细都没列出 ⇒ 输出自相矛盾，不能当干净
            return "FAIL", ("`_reports_index.py --check` 退出码 1（契约=检出问题）"
                            f"但未列出任何问题条目 ⇒ 无法判断，首行：{first}")
        return "PASS", f"报告树 {m.group(1)} 棵，无堆积问题"
    # ★ 2026-10-11（O6）：告警必须**带可执行入口**。
    #   此前只报「N 项待整理（孤儿/重复/散落）」，操作者得自己猜到该跑
    #   `_seal_run.py --orphans` —— 而该入口**早就存在**且已是「先打包回滚、校验不过即中止」
    #   的完整链路。检测与处置之间缺的只是一句指路，于是 TSM 那类残留能挂十多个小时没人动。
    orphans = [line for line in lines if "孤儿" in line]
    parts = []
    if orphans:
        parts.append(f"孤儿 {len(orphans)} 项 → `_seal_run.py --orphans --apply`"
                     f"（先打包回滚、逐项校验不过即中止）")
    other = n - len(orphans)
    if other:
        parts.append(f"其它 {other} 项（重复/散落/缺草稿）→ `_reports_index.py --check` 看明细")
    return "WARN", f"{n} 项待整理（孤儿/重复/散落）：" + "；".join(parts)


def chk_seal() -> tuple[str, str]:
    """是否有待封存产物。

    ★★ 2026-10-16 修（本日第 6 例「检查器判据缺陷」）：
    原判据 `n = int(m.group(1)) if m else 0` —— **正则不命中就当作「0 轮」**
    ⇒ 只要 `_seal_run.py --plan` 的输出格式一变（改措辞、加前缀、被警告截断），
    本检查就**静默报 PASS**，而实际可能堆着一批待封存产物。

    ⇒ 判据改为：**解析失败 ≠ 没问题**。取不到数字时报 WARN 并要求人工确认
    （与铁律 3「静默失败」同源：报成功 + 外观正常 ≠ 真的没问题）。
    """
    rc, out = run([PY, str(ROOT / "wb_analysis" / "_seal_run.py"), "--plan"])
    m = re.search(r"待封存\s*(\d+)\s*轮", out)
    if not m:
        # ★ 2026-10-25：空仓库（干净克隆）时 `--plan` 打的是「（没有已交付的报告树）」，
        #   根本没有「待封存 N 轮」这一行 ⇒ 原来一律报 WARN，新用户开箱就看到假警报。
        #   显式识别这一句，其余解析失败仍然不假定为 0。
        if "没有已交付的报告树" in out:
            return "PASS", "无待封存产物（尚无已交付的报告树）"
        return "WARN", ("无法解析 `_seal_run.py --plan` 的输出 ⇒ **不能假定为 0**，"
                        "请人工确认；首行："
                        + (out.strip().splitlines()[0][:60] if out.strip() else "(空输出)"))
    n = int(m.group(1))
    return ("PASS", "无待封存产物（瞬态目录已清）") if n == 0 else \
           ("WARN", f"{n} 轮产物待封存：跑 _seal_run.py --all --apply")


def chk_transient_empty() -> tuple[str, str]:
    """瞬态目录应为空 —— 这是「只留最终报告」政策的体检点。

    ★ 2026-10-10：`evidence/` 里的**非 12 角色专用通道**产物（如 `collect_treasury.py`
    写的 `TREASURY_<date>.*`）**以 `evidence/` 为正规归宿**，不算「非空」。
    豁免表与 `_reports_index.py` / `_seal_run.py` 同源（`wb_analysis/_contract.py`）——
    此前本检查只数文件数、不认豁免，与另两处对同一份文件给出相反结论。
    """
    left = []
    exempt = 0
    for sub in ("evidence", "drafts", "analysis"):
        d = ROOT / "wb_analysis" / sub
        if not d.exists():
            continue
        n = 0
        for p in d.rglob("*"):
            if not p.is_file():
                continue
            if sub == "evidence" and is_non_tree_artifact(p.name):
                exempt += 1
                continue
            n += 1
        if n:
            left.append(f"{sub}={n}")
    tail = f"（豁免非 12 角色通道 {exempt} 个）" if exempt else ""
    return ("PASS", f"evidence/drafts/analysis 无待清产物{tail}") if not left else \
           ("WARN", "瞬态目录非空：" + ", ".join(left) + tail)


def _gitignore_dir_covered(need: str, active: set[str]) -> bool:
    """目录 `need`（形如 `wb_analysis/evidence/`）是否被某条**有效**规则覆盖。

    ★★ 2026-10-17 修（本日第 6 例「检查器判据缺陷」，由 TREASURY 入版本控制触发）：
    原判据是**精确等于** `n not in active` ⇒ 只认 `wb_analysis/evidence/` 这一种写法。
    但为把常驻宏观数据 TREASURY 纳入版本控制，`.gitignore` 被合理改写为：

        wb_analysis/evidence/*          ← 忽略目录下全部
        !wb_analysis/evidence/TREASURY* ← 白名单放行常驻数据

    这**在 git 语义下等价于（且优于）**原写法 —— 实测 `git check-ignore` 对
    普通探针仍返回「已忽略」，4 个目录的功能行为**全部正确**。
    然而文本层因 `wb_analysis/evidence/*` ≠ `wb_analysis/evidence/` 而误报 WARN，
    连带 `tests/test_health_checkers.py::test_normal_gitignore_passes` 失败
    —— 即**检查器把「写法不同」误判成「未忽略」**。

    ⇒ 判据放宽为「覆盖」而非「精确相等」，同时**坚持排除 `!` 白名单行**
      （白名单是放行，不是忽略；若把它算作忽略，注释/反转类假绿会重新出现）。

    **为什么仍保留文本层**：它是快速失败的前置检查，能在 git 不可用时（如
    CI 无 git、或 `check-ignore` 行为异常）仍给出判断；真正的判据仍是下面的行为层。
    """
    base = need.rstrip("/")           # wb_analysis/evidence
    for rule in active:
        if rule.startswith("!"):      # 白名单行 = 放行，不算「已忽略」
            continue
        r = rule.rstrip("/")
        # 接受的等价写法：`dir/`、`dir`、`dir/*`、`dir/**`、`/dir/`
        if r.lstrip("/") in (base, base + "/*", base + "/**"):
            return True
    return False


def _git_check_ignored(path: str) -> bool:
    """让 git 自己回答「该路径是否被忽略」（真正的判据：行为，不是文本形态）。"""
    # ⚠️ `run()` 已内置 `cwd=ROOT` 且签名不含 cwd ⇒ 不要多传。（多传会 TypeError）
    rc, _out = run(["git", "check-ignore", "-q", path])
    return rc == 0


def chk_gitignore() -> tuple[str, str]:
    """瞬态目录与回滚包是否真被 git 忽略。

    ★★ 2026-10-16 修（本日第 5 例「检查器判据缺陷」，实测复现）：
    原判据是**纯子串** `n not in t`（`t` = 全文）⇒
    **把条目注释掉后，注释行里仍含该子串 ⇒ 照样报 PASS**。

    实证：把 4 条必需项全部写成 `# wb_analysis/evidence/` 后，
    `git check-ignore -v wb_analysis/evidence/x.md` 返回 **1（不再忽略）**
    —— 瞬态文件此时可被 `git add` 进去，而体检仍报「均已忽略」= **假绿**。

    ⇒ 判据改为：**先剥掉注释（`#` 之后）与空行，再逐条比对有效规则**。
      并额外用 `git check-ignore` 做一次**功能性断言**（真正的判据是 git 的行为，
      不是文本形态）—— 这是把「文本检查」升级为「行为检查」。

    ★★ 2026-10-17 修（本日第 6 例，同族）：
      文本层从「精确相等」改为「覆盖」（见 `_gitignore_dir_covered`），
      行为层从**单个探针**改为**逐目录探针**。
      原因：原实现只探 `wb_analysis/evidence/__probe__.md` 一个路径 ⇒
      若另外 3 个目录的规则被破坏（如被 `!` 反转），行为层**看不见** ——
      与「后缀白名单把新类型文件挡在视野外」是同一类盲区。
    """
    f = ROOT / ".gitignore"
    if not f.exists():
        return "WARN", "无 .gitignore"

    # ① 文本层：剥注释后逐条比对（注释行不算数；白名单行不算「已忽略」）
    active: set[str] = set()
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            active.add(s)
    # ★ 2026-11-17：`.workbuddy-ai/backup/` 已随目录删除，不再作为忽略项要求
    need = ["wb_analysis/evidence/", "wb_analysis/drafts/", "wb_analysis/analysis/"]
    miss = [n for n in need if not _gitignore_dir_covered(n, active)]
    if miss:
        return "WARN", f"未忽略（注释掉的不算）：{', '.join(miss)}"

    # ② 行为层：让 git 自己回答（真正的判据）——**逐目录**探针，不漏任何一个
    probe_name = "__probe_transient__.md"
    not_ignored = [d for d in need if not _git_check_ignored(f"{d}{probe_name}")]
    if not_ignored:
        return ("WARN", f"{len(need)} 条规则文本存在，但 `git check-ignore` 判定这些目录"
                       f"**未忽略**：{', '.join(not_ignored)}"
                       f"（rc≠0）⇒ 规则可能被后面的 ! 反转或写法有误")
    return "PASS", f"{len(need)}/{len(need)} 个瞬态目录均已忽略（文本规则 + git 行为双重确认）"


# 根目录允许的 .py：只有 pytest 配置（它必须放在根，否则不被识别）
ROOT_PY_ALLOWED = {"conftest.py"}
ROOT_FILE_ALLOWED = {
    "conftest.py", "pyproject.toml", "README.md", "LICENSE",
    "screen.bat", "start.bat", ".env", ".env.example", ".gitignore", ".gitattributes",
    "requirements.lock.txt",          # 依赖锁定快照（2026-10-16 新增）
}


def chk_root_clean() -> tuple[str, str]:
    """根目录整洁：**除白名单外的任何文件**都算散件。

    ★ 2026-10-16 修（第三个「检查器静默失效」）。原判据是**双重白名单**：
        p.name not in ROOT_FILE_ALLOWED
        and (p.suffix.lower() in (".log",".tmp",".txt",".csv") or p.name.startswith("_"))
      即「不在文件名白名单」**且**「后缀在白名单内」。后果：`.png`、`nul` 这类
      **不在后缀白名单里**的文件**永远不会被检出**。

      实测：根目录躺着 4 张粘贴截图（`image*.png`）与 1 个名为 `nul` 的残留文件
      （内容是 `ERROR: Invalid pattern is specified in "path:pattern"`，
      某次命令把错误输出重定向到 Windows 保留设备名 `nul` 时误建的真实文件），
      而检查器照样报「✓ PASS 根目录无散落 .py 与临时日志」。

      ⇒ 这与同日修复的另两个属**同一类型**：
        · `_audit_values.SUM_RE`    正则恒不命中（402 行算式 0 命中）
        · `chk_lifecycle`           `strip().startswith("    ")` 恒为假
        · 本函数                     后缀白名单把新类型文件挡在视野外
      共同点：**检查器看着在跑、返回 PASS，实际根本没看到问题。**

      ⇒ 改为**单层判据**：除白名单外，根目录出现任何文件即 WARN。
        新增文件类型无需再打补丁（不必每来一种后缀就改一次代码）。
    """
    stray = sorted(p.name for p in ROOT.iterdir()
                   if p.is_file() and p.name not in ROOT_FILE_ALLOWED)
    if not stray:
        return "PASS", "根目录无散件（仅白名单文件）"
    head = ", ".join(stray[:5]) + (f" 等 {len(stray)} 个" if len(stray) > 5 else "")
    return "WARN", f"根目录有 {len(stray)} 个散件：{head}"


# 铁律 52：这些前缀的目录是第三方 AI 工具私有目录，项目内**绝对禁止**出现。
# `.workbuddy*` 覆盖 `.workbuddy/`、`.workbuddy-ai/` 以及任何同族变体。
FORBIDDEN_TOOL_DIR_PREFIXES = (".workbuddy", ".codebuddy")

#: 遍历时跳过的生成/重型目录（不是业务目录，扫描它们既慢又无意义）。
_WALK_SKIP = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", "_cache"}


def chk_no_ai_tool_dirs() -> tuple[str, str]:
    """铁律 52：项目内禁止出现 `.workbuddy*` / `.codebuddy*` 等 AI 工具私有目录。

    ★ 2026-11-17 增：`.workbuddy/`（本地记忆）与 `.workbuddy-ai/`（报告冷备份 zip）
      曾在项目内真实存在，合计约 18 MB，把仓库目录架构打乱。
      仅靠 `.gitignore` 忽略等于「让它隐形」—— 忽略规则已随目录删除一并移除，
      此检查负责**主动扫描**：一旦它们重新出现（无论是否被忽略）当场 FAIL，
      而不是等下一轮采集互相污染或冷备份悄悄堆积。
    """
    found: list[str] = []
    for dirpath, dirnames, _files in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in _WALK_SKIP]
        for d in dirnames:
            if d.lower().startswith(FORBIDDEN_TOOL_DIR_PREFIXES):
                found.append((Path(dirpath) / d).relative_to(ROOT).as_posix())
    if found:
        shown = ", ".join(sorted(found)[:5])
        more = f" 等 {len(found)} 个" if len(found) > 5 else ""
        return "FAIL", f"发现禁止的 AI 工具私有目录：{shown}{more} ⇒ 立即删除（铁律 52）"
    return "PASS", "无 .workbuddy* / .codebuddy* 等工具私有目录（铁律 52）"


def chk_quant() -> tuple[str, str]:
    # ★★ 2026-10-16 修（本日第 8 例「检查器判据缺陷」，**已精确复现**）：
    #   原判据是 `if "OK" in out`，而被执行代码末句是 `print('OK')`。
    #   **断言失败时 traceback 会回显整行源码**，那行里就含 `print('OK')`
    #   ⇒ 子串命中 ⇒ 实测「`.env` 清空（凭证失效）时仍报 PASS」= **假绿**。
    #   这是**凭证检查**，假绿意味着「体检说凭证正常、实际 EDGAR 会 403」——
    #   铁律 3「静默失败」的典型。
    #   ⇒ 两条修法：① **先验 rc**（真正的判据是退出码，不是输出里有无某串）；
    #     ② 成功标记改成**源码回显里不出现**的形式（见 `_MARK`：它由 chr() 拼出，
    #        源码里没有该字面量 ⇒ 失败回显时不会误命中）。
    _MARK = chr(79) + chr(75)   # == "OK"，但源码中无此字面量
    code = ("import sys; sys.path.insert(0, r'%s');"  # noqa: UP031
            "from quant import screener_engine, stock_pools, edgar_fundamentals, price_history;"
            "ua = edgar_fundamentals.SEC_USER_AGENT;"
            "assert '@' in ua and 'admin@example.com' not in ua, f'SEC 凭证未配置或为默认占位符: {ua}';"
            "print(%r)" % (str(ROOT), _MARK))
    rc, out = run([PY, "-c", code])
    if rc == 0 and _MARK in out:
        return "PASS", "自建包可导入，且 .env 凭证读取正常"
    if "No module named" in out or "ModuleNotFoundError" in out:
        mod = out.strip().splitlines()[-1]
        return "WARN", f"当前解释器缺运行依赖（{mod}）⇒ 请用项目 .venv 运行"
    first = out.strip().splitlines()[-1][:70] if out.strip() else f"(无输出, rc={rc})"
    return "FAIL", f"自建包或凭证异常（rc={rc}）：{first}"


# ── 长期堆积预算 ──────────────────────────────────────────────────────────────
# 目标：项目**长期运行不积累没用的东西**。做法不是"天天清"，而是
#   ① 占用**可见**（PASS 消息也带各项尺寸）；② 每类堆积物有**预算**；③ 超预算时给出**明确出口**。
# 预算依据（2026-09-23 实测基线）：reports 10.0 / _cache 0.13 / backup 4.2 / memory 0.24 MB，
#   **外部缓存 ~/.tradingagents**（prices + cache + edgar + edgar_raw + logs + memory）——
#   它是全项目最大的堆积物、且在仓库之外（`.gitignore` 管不到），此前对任何检查都不可见。
#   ⚠️ 此处**不写死数值**（写死必漂移）：首测 2026-09-23 为 591 MB，其中 cache 占 220 MB；
#      2026-09-26 复测 373 MB —— cache 已降至约 2.5 MB（"按天累积"的旧变体被清掉后不再增殖）。
#      ⇒ 要具体数字请跑 `quant/cleanup_cache.py --status`，不要抄这里的数。
# 预算取余量 ⇒ 正常增长不报警，只在"真积累"时说话（误报过多的闸门等于没有闸门）。
# 「磁盘占用」不是正确性问题 ⇒ 本检查永远不 FAIL。
DISK_BUDGETS: list[tuple[str, str, float, str]] = [
    # (显示名, 路径【绝对=项目外，相对=ROOT 下】, 预算 MB, 超预算时的处置)
    ("reports", "reports", 200.0, "旧版报告可清：先跑 wb_analysis/_reports_index.py --check 定位孤儿/重复，删前先打包回滚包"),
    ("_cache", "wb_analysis/_cache", 50.0, "共享参考数据，可删后由 erp_context.py 等重采"),
    ("backup", ".workbuddy-ai/backup", 40.0, "scripts/_prune_backup.py"),
    ("memory", ".workbuddy-ai/memory", 10.0, "旧日志归档进 _backup/ 并精简"),
    ("外部缓存", str(Path.home() / ".tradingagents"), 1024.0,
     "quant/cleanup_cache.py --status 先看占用，再选 --keep-edgar / --yes"),
    # ★ 2026-10-23 补：`conftest.py` 把 `sys.pycache_prefix` 指到 `.cache/pycache`，
    #   于是**跑测试时导入的第三方包**（pandas/numpy/langchain…）的 .pyc 全落在这里，
    #   实测 51 MB。而 `_pyc_mb()` 只扫仓库内 `__pycache__` ⇒ 这 51 MB 对门禁**完全不可见**
    #   （体检报 "pyc 1.3MB"，正是本文件自己警告过的「检测器恒 PASS」形态）。
    #   它可随时删、下次运行自动重建 ⇒ 预算给足（只为可见 + 防失控），不参与 FAIL。
    ("pycache", ".cache/pycache", 120.0,
     "可随时删：rm -rf .cache/pycache（下次运行自动重建，不影响正确性）"),
]
PYC_BUDGET_MB = 20.0  # .pyc 正常约 1 MB；超过 20 MB 属异常（不是"该清了"而是"哪里坏了"）


def _dir_mb(p: Path) -> float:
    t = 0
    if not p.is_dir():
        return 0.0
    for dp, _dn, fn in os.walk(p):
        for f in fn:
            try:
                t += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return t / 1024 / 1024


def _pyc_mb() -> float:
    """项目内 .pyc 总量（排除 .venv 等运行时目录）。

    ⚠️ 判据沿自 2026-09-23 修过的 bug：不能写 `any(s in d.parts for s in SKIP)`——
    `rglob` 迭代出的目录本身就叫 `__pycache__` 而 `SKIP` 里也含它，条件恒真、检测器恒 PASS
    （实测漏掉 82 个 .pyc 却报"无残留"）。必须只看 `__pycache__` **之上**的目录。
    ★ 2026-10-30 优化：顶层先过滤 `excluded`，避免 `ROOT.rglob` 递归遍历 `.venv` 下上万个文件。
    """
    excluded = SKIP - {"__pycache__"}
    t = 0
    for top in ROOT.iterdir():
        if top.name in excluded or not top.is_dir():
            continue
        dirs = [top] if top.name == "__pycache__" else list(top.rglob("__pycache__"))
        for d in dirs:
            if any(s in d.relative_to(ROOT).parts[:-1] for s in excluded):
                continue
            for f in d.glob("*.pyc"):
                try:
                    t += f.stat().st_size
                except OSError:
                    pass
    return t / 1024 / 1024


def chk_disk_budget() -> tuple[str, str]:
    """堆积预算体检（取代原「编译缓存」单项检查，2026-09-23）。

    为什么取代：.pyc 被 .gitignore 覆盖、每次运行必然重生 —— 逐个计数只会产出
    **永远黄的噪声闸门**。把它并进整体占用后，只在总量异常的量级上说话。
    路径支持绝对（项目外，如 ~/.tradingagents）与相对（ROOT 下）两种。
    """
    def _path(rel: str) -> Path:
        return Path(rel) if os.path.isabs(rel) else ROOT / rel

    sizes = [(name, _dir_mb(_path(rel))) for name, rel, _b, _r in DISK_BUDGETS]
    pyc = _pyc_mb()
    overview = " · ".join(f"{n} {v:.1f}MB" for n, v in sizes) + f" · pyc {pyc:.1f}MB"
    over = [
        f"{name} {v:.0f}MB 超预算 {b:.0f}MB ⇒ {remedy}"
        for (name, _rel, b, remedy), (_n, v) in zip(DISK_BUDGETS, sizes)
        if v > b
    ]
    if pyc > PYC_BUDGET_MB:
        over.append(f"pyc {pyc:.0f}MB 异常（正常 ≈1MB）⇒ 逐文件清理项目内 __pycache__")
    if over:
        return "WARN", "；".join(over)
    return "PASS", overview



def chk_memory_size() -> tuple[str, str]:
    """记忆体积 + 索引新鲜度门禁。

    体积部分：宿主的注入是按**字节**截断的（实测 ≈15,000 字节），**超了就静默丢尾部**——
    而尾部恰好是「用户偏好」这类最不该丢的内容。靠"记得精简"必然失效 ⇒ 设成门禁。

    索引部分（2026-10-16 加）：`_INDEX.md` 是「按天日志的主题入口」，
    由 `scripts/_memory_index.py` 生成。**索引过期比没有索引更危险**——
    它会让人以为「就这些主题」，而实际新的判例没进去（与铁律 3 同型：静默失效）。
    """
    p = ROOT / ".workbuddy-ai" / "memory" / "MEMORY.md"
    if not p.exists():
        return "PASS", "未启用本地私有记忆（开源干净克隆环境）"
    n = len(p.read_bytes())
    tail_ok = "用户偏好" in p.read_text(encoding="utf-8")

    # 索引新鲜度（与体积合并成一项：同一职责「记忆可维护性」）
    idx_rc, idx_out = run([PY, str(ROOT / "scripts" / "_memory_index.py"), "--check"])
    idx_bad = idx_rc != 0
    idx_note = "；`_INDEX.md` 已过期 ⇒ 跑 `scripts/_memory_index.py`" if idx_bad else ""

    if n > 14800:
        return "FAIL", f"MEMORY.md 已达 {n} 字节（宿主 ≈15000 处截断）⇒ **必须精简**{idx_note}"
    if not tail_ok:
        return "FAIL", f"MEMORY.md 尾部内容缺失（可能已被截断）—— 当前 {n} 字节{idx_note}"
    if idx_bad:
        return "WARN", f"MEMORY.md {n} 字节；记忆索引已过期 ⇒ 跑 `scripts/_memory_index.py`"
    if n > 14200:
        return "WARN", f"MEMORY.md {n} 字节，余量不足（建议压到 14200 以下）{idx_note}"
    return "PASS", f"MEMORY.md {n} 字节，尾部完好；记忆索引最新"


# ★ 确定性回归基线（2026-09-23 立）
#   为什么必须排除 `DeepSeekLive`：那是**真实 API 调用**测试，API 没余额时返回 402 ⇒ 假红。
#   实测过一次：全量跑出 `724 passed, 1 failed`，看起来像代码回归，实际是"余额不足"。
#   ⇒ **能让"改文件找 bug"失效的，不是测试少，而是基线不确定**。
#   基线数 = `python -m pytest tests/ -q -k "not DeepSeekLive"` 的 passed 数。
BASELINE_K = "not DeepSeekLive"
# 2026-10-02：730 → 735。新增 `tests/test_unclosed_bar_time_first.py`（5 项），
#   锁定 `collect.py` 未收盘 bar 检测的「时点优先」修复（原实现以量比为主判据，违反铁律 2，
#   只在交易日盘中后段触发：同一半根 bar 在 11:16 ET 量比 40.3% 被剔除、13:32 ET 量比 60.3% 被写进证据包）。
#   该 WARN「735 > 基线 730」由另一会话发现但未改（不确定文件归属）⇒ 本次确认归属后更新。
# 2026-10-08：737 → 747。新增 `tests/test_earnings_quality_gate.py`（10 项），
#   锁定 `_verify_earnings_quality.py` 的 **Q5 非经营收益闸门**（GOOG 轮实测发现：
#   报表 PE(TTM) 17.3x 看着便宜，实际 55.7% 的 TTM 净利来自未实现权益证券浮盈，
#   剥离后经营性 PE 44.1x）。单测覆盖**双向**：坏夹具（浮盈 61%）必 FAIL、
#   好夹具（4%）必不误报、中间带（15%）只 WARN、负 gain 与缺失值保持沉默。
# 2026-10-15：747 → 752。`tests/test_earnings_quality_gate.py` 新增 5 项
#   `TestQuarterlyReconciliation`，锁定 `_verify_earnings_quality.py::_quarterly_unreliable`
#   —— SKHY（SK 海力士美股 ADR，外国私人发行人）事件：`quarterly_income_stmt` 返回
#   累计/错标期间数据（单季营收 79.319T = FY2025 全年 97.147T 的 81.6%），
#   据此合计 4 季会算出「非经营/净利 +30.0%」的**假 FAIL**（年报口径实为 −19.8%，
#   方向相反，按「只挡抬高方向」本不该触发）。修法：对账失败即强制降级到 FY 口径。
#   单测覆盖双向：坏夹具（单季 81.6% / 合计 1.84×）必命中、好夹具（正常季度 / 强季节性 42%）必不误报。
# 2026-10-16：752 → 766。新增 `tests/test_audit_values_sumregex.py`（14 项），
#   锁定 `_audit_values.py::check_sums` 的正则修复（原 `SUM_RE` 要求 `X% + Y% = Z%`，
#   而真实写法是「（算式：8.79+7.16+…+2.54 = 45.54%）」不带 %、10 项 ⇒ 402 行算式命中 0 行，
#   自洽校验完全失效，本次审计的 4 处「持仓合计」错误全部漏检）。
#   测试三边锁定：真实写法必命中（含加减混合/千分位/10 项）、日期区间不得误报
#   （`1982-1984=100`、`09-16=7.0bp`）、真错误必判不符。
# 2026-10-16（第二批）：766 → 829。新增 3 个文件共 63 项，覆盖「出错就丢数据/失去保护」
#   的三条关键路径（此前 11 个自建流水线脚本中 9 个无测试）：
#   · `tests/test_seal_run_safety.py`（18 项）—— `_seal_run.seal()` 会在校验通过后
#     **unlink 散件**，是全项目唯一「出错就丢东西」的环节。锁定：① 归档名映射（drafts
#     必须保留嵌套相对路径，否则同名文件在包内互相覆盖）；② 静默期拒绝封存（回归
#     2026-09-23「子智能体仍在写就封存」事故）且拒绝时不得动文件；③ **内容级幂等判据**
#     （逐字节一致才可删散件；回归 2026-10-12「只比文件名 ⇒ 删掉新版、留下旧包」事故，
#     含「等长但内容不同」用例，可同时抓出 size-only 与 name-only 两种坏判据）。
#   · `tests/test_derive_a_etf_parsing.py`（29 项）—— A 股 ETF 派生指标是 12 个角色
#     文件的算术前提。锁定解析层契约：`fnum` 取第一个数（不是最后一个）、`kv_from_block`
#     容忍 `- ` 前缀与全角冒号、**跨代码块合并**（回归「§2.1 与 §2.2 是两个独立块，
#     要求单块同时含 MA_5 与 RSI_6 会永远解空」）、以及「格式漂移时必须解出 0 字段
#     以便上层判为不可信」（防静默失败）。
#   · `tests/test_precheck_gate.py`（16 项）—— `_precheck` 是交付前唯一入口。
#     锁定 `crashed()` 能区分「工具崩了」与「工具检出了问题」：崩溃返非零会被误读成
#     「检出问题」、崩溃返零会被当成「通过」（**坏掉的检测器伪装成干净的检测器**，
#     与本日修复的三个 bug 同型）。另锁 `run()` 的 cwd 固定与 UTF-8 强制。
#   三者的「坏夹具必检出」均已实测：注入坏实现后对应用例 FAIL，还原后全绿。
# 2026-10-16（第三批）：829 → 852。新增 `tests/test_reports_index.py`（23 项），
#   覆盖 `_reports_index`（生成 INDEX.md + 报告卫生检查，也是 _health「报告卫生」的实现）。
#   锁定三处真实踩过坑的判据：① `_zip_text`/`_manifest_has` 的**封存后回退**
#   （散落目录被清空本就是正常终态；坏包/坏 JSON 必须返回 None 而非抛异常，
#    否则一处损坏会中断整个索引生成）；② `read_ratings` 的三个字段解析，
#    含 TRAder 列走 PROPOSAL_RE 兜底的**已知边界**（已文档化：pick() 不认 Action 标签，
#    但 scan() 对 47/51 棵有 RUN.json 的树走清单，故真实显示仍是 Title Case）；
#   ③ 报告树命名契约 TREE_RE 与功能目录 SKIP_DIRS。
# 2026-10-22（第二次）：1078 → 1111。新增 5 个 quant 模块单测（33 项）：
#   - tests/quant/test_cleanup_cache.py（8 项：目录尺寸统计、嵌套清理、keep-edgar/prices、--yes/status）
#   - tests/quant/test_wb_deep_dive.py（8 项：动态池路由、核心子集、自定义代码、一阶段初筛与导出）
#   - tests/quant/test_smart_screener.py（3 项：因子权重总和、--skip-agent 量化初筛与导出）
#   - tests/quant/test_factor_backtest.py（8 项：Spearman秩相关、IC/ICIR/t-stat、趋势加权、五分位差）
#   - tests/quant/test_fundamental_backtest.py（6 项：截面百分位与行业中性化、多因子加权、五分位差）
# 2026-10-22：1039 → 1078。新增 4 个门禁测试模块（39 项）：
#   - tests/test_wb_paths.py（14 项：TREE_RE 命名契约 / FUNC_DIRS / iter_report_trees 枚举）
#   - tests/test_wb_check_residuals.py（8 项：订正残留分类 / 留痕豁免 / 真残留检出）
#   - tests/test_wb_check_freshness.py（6 项：骨架判定 / 单调时序校验）
#   - tests/test_wb_verify_ratings.py（5 项：评级词扫描 / 席位白名单 / 必需字段）
#   - tests/test_wb_thresholds.py（+1 项：US_MARKET_HOLIDAYS 2024-2027 锚点测试）
#   - tests/test_wb_contract.py（+5 项：FIVE_RE 小写英文正文不误报）
# 2026-10-23：1111 → 1117 → 1143。
#   · 新增 `tests/test_nan_daily_fix.py`（6 项）：锁定 `nan_daily_fix` 美股常规时段 vs 期货聚合、
#     `as_of` 防未来数据前瞻泄漏、`Date` 列混合排序与 MultiIndex 修补；
#   · 新增 `tests/test_channel_ok_of.py`（14 项）：锁定 `_channel.ok_of` 双向判据与采集器单一来源；
#   · 新增 `tests/test_wb_collect_assemble_pure.py`（10 项）：锁定 `collect`/`assemble`/`_derive_stock` 纯函数；
#   · `tests/quant/test_factor_backtest.py`（+1 项）：锁定 `stats_utils` 统计函数单一来源；
#   · `tests/test_no_naive_clock.py`（+1 项）：禁止 `_clock.py` 外硬编码 `ZoneInfo` 时区字面量。
# 2026-11-17：1454 → 1458。依据＝实测「1458 passed」（新增 4 项：
#   `test_health_checkers.py::TestChkNoAiToolDirs`，锁定铁律 52「工具私有目录」探针 ——
#   `.workbuddy/` 与 `.workbuddy-ai/` 已从项目内完整删除，该检查防其复发）。
# 2026-11-16：1418 → 1449 → 1454。依据＝实测「1454 passed」。
#   第一批 +31（1449）：`test_extended_hours_live_quote.py`（19 项，此前夜盘/盘前探针**零覆盖**）
#   + `test_session_calendar.py::TestIsUsListing`（11 项，后缀/时区联合判据）
#   + `test_session_calendar.py::TestNoSecondCopy::test_nan_daily_fix_uses_shared_listing_judge`
#   （1 项，防后缀表再次分叉）。
#   第二批 +5（1454）：`test_wb_collect_assemble_pure.py`（3 项，§13「交易日间隔」不得写成
#   日历天数：周五→周一 = 1 个交易日，不是 3 个）+ `test_gate_false_green.py`（2 项：
#   ADR 估值必须用 SEC F-6 的 10:1 比例；本地价缺失时溢价必须留空，不得反推成 0%）。
# 2026-11-13：1415 → 1417。依据＝实测「1417 passed」（新增 2 项：`test_extended_hours_gap.py`
#   补齐「同日盘前不得当收盘后缺口」「次日盘前缺口必须登记」—— 前者是 11-13 实测到的**假阳性**）。
# 2026-11-18：1458 → 1463。依据＝实测新增 5 项 `test_wb_collect_assemble_pure.py::TestSecFilingsAndFullStatements`
#   （覆盖 §4 全量报表无静默截断、`wb_analysis/_sec_filings.py` HTML 清洗、无前视申报筛选、8-K 附件与 FilingSummary 解析）。
# 2026-11-19：1463 → 1483。依据＝新增 20 项 `tests/test_reliability_optimizations.py`（锁定 HTTP 429/5xx 重试区分、
#   StockTwits 403 快速切 curl_cffi、共享窗口过滤、DST 美东时区、并发保序与单遍期权链扫描及 zip 句柄关闭）。
# 2026-11-19（二调）：1483 → 1487。依据＝在 `tests/test_reliability_optimizations.py` 新增 4 项
#   （锁定 KDJ 采集、HV 1 年分位、`^VIX/^VXN` 1 年分位、25Δ 偏斜横截面分布与 `_auto_calibrate_options` 自动消缺）。
# 2026-11-20：1487 → 1490。依据＝实测「1490 passed」（新增 3 项：
#   `test_health_checkers.py::TestChkEolBinary`，锁定 `chk_eol` 的二进制判据 ——
#   未跟踪的 `.ttf` 字体曾被当成 CRLF 文本误报（假红），修复为扩展名白名单 + 前 8 KiB NUL 嗅探）。
# 2026-11-20：1490 → 1502。依据＝实测「1502 passed」。增量 12 项：
#   `tests/test_hackernews_block.py`，锁定社媒第二源由 Reddit 换成 Hacker News
#   （Algolia 官方搜索）的契约：别名命中、无关过滤、空态不被判 ok、失败抛错、
#   以及 `_collect_social_section` 的目标表已切到 HN。Reddit 官方 RSS/JSON/公共
#   镜像已是对本机出口 IP 的结构性源站封锁，换源为确定性修复。
# 2026-11-21：1502 → 1503。依据＝新增 `test_cboe_fallback_not_emitted_when_reverted_to_yfinance`
#   （锁定 CBOE 失败回退 yfinance 主源时不误发射 CBOE_fallback_used 缺口）。
# 2026-11-23：1503 → 1504。依据＝新增 `test_request_carries_cboe_referer`
#   （锁定 CBOE CDN 必须带 `Referer: https://www.cboe.com/`，缺则 403 —— 本轮实测
#   盘前因此误记 option_iv/option_oi unavailable，属采集器缺 header 的 C 类缺口）。
# 2026-11-29：1504 → 1510。依据＝实测「1510 passed」。增量 6 项：
#   `tests/test_hackernews_block.py` +3（PDD 等歧义代码：裸 token 噪声须过滤 /
#   `$CODE` 与公司名别名仍须命中 / `_HN_AMBIGUOUS_SYMBOLS` 登记表不得误伤 NVDA）；
#   `tests/test_gate_false_green.py` +3（9988.HK：§3 快照被扣留时不得判「不存在跨币种混算」、
#   显式 HKD→CNY 须按报告币种自算市值与 PE；QQQ：ETF 豁免走 1940 年投资公司法而非 FPI 规则）。
# 2026-11-29（第二笔）：1510 → 1511。依据＝新增 `test_spy_common_word_noise_is_filtered`
#   （SPY 是英文常用词，实测 8 条 HN 命中里 7 条是 "Spy Story" / "Slope Spy" 等噪声，
#   锁定只认 `$SPY` 与 S&P 500 / SPDR 别名）。
# 2026-11-30：1511 → 1517。依据＝新增 `tests/test_news_windowed_rss.py` 6 项
#   （Yahoo `get_news` 端点整体不可用，§5 只剩 1 小时头条流 ⇒ 接 Google News RSS
#   做 `when:Nd` 检索 + 本地 pubDate 硬过滤；锁「窗口外条目必弃」「窗口内 0 条必抛错」
#   「无 pubDate 不放行」「标题去重」「期权报价页不算新闻」
#   「news.json 补救副档有效且不改主通道状态」）。
# 2026-12-02（第十二笔）：1680 → 1685。依据＝实跑 GLD/ANT 修复 4 处缺陷，+5 项：
#   `test_hackernews_block.py` +1（ANT 纳入歧义表，拦截火蚁/脚本语言噪声）；
#   `test_stockstats_date_column.py` +2（OHLCV 缓存空文件降级为 miss + 原子写入无残留 .tmp）；
#   `test_wb_collect_assemble_pure.py` +2（新股 <21 根 K 线仍按时点优先剔除盘中未收盘 bar；
#   亏损企业 OCF/净利与 CapEx/OCF 负分母输出 N/A 不再负负得正）。
# 2026-12-09（第十五笔）：1796 → 1800。依据＝`_derive_stock.parse_bars`
#   支持带时间戳 K 线行（盘中采集格式），防门控误报 INSUFFICIENT_BARS，+4 项。
# 2026-12-05（第十四笔）：1774 → 1796。依据＝`not_applicable` 与 `unknown` 分流
#   （四态×双源参数化）+ 跨轮引用不误伤会计表述，+22 项。
#   ⚠️ 收集数对报告树数量敏感（新增一棵树约 +12 条），改基线前须先封存再实测。
# 2026-12-03（第十三笔）：1769 → 1774。依据＝期权报价新鲜度通道不再静默丢键，+5 项
#   （三分支参数化 + 通道数稳定性）。
# 2026-12-03（第十二笔）：1766 → 1769。依据＝`_derive_ndx` 支持带时间戳的 K 线行，+3 项
#   （两种日期格式的参数化用例 + 缺 K 线时报 EvidenceError 而非 IndexError）。
# 2026-12-02（第十一笔）：1678 → 1680。依据＝压制 yfinance 休市日 1 分钟告警，+2 项
#   （`nan_daily_fix._yf_error_logs_silenced`：批量下载期间压制、退出/异常均恢复）。
# 2026-12-02（第十笔）：1674 → 1678。依据＝`_derive_ndx` 解析层结构错误翻译，+4 项
#   （缺段命名 / 段内字段命名 / 晚段字段 / JSON 损坏；合法证据包输出经基准与 SPX 差分确认未变）。
# 2026-12-01（第九笔）：1666 → 1674。依据＝+8 项：
#   `_verify_growth_edgar` 的 verdict 缺陷回归 2 项（33% → 85%，含 main() 路径）；
#   `index_breadth._download_close_chunked` 分块/重试 6 项（40% → 90%）。
# 2026-12-01（第八笔）：1665 → 1666。依据＝ERP 缓存路径解耦，新增 1 项行为验证
#   （`test_erp_cache_resolution_follows_ev_dir_not_module_ev`；同时去掉基准夹具里
#   的 `monkeypatch EV`，使既有用例也具备「耦合回退即红」的能力）。
# 2026-12-01（第七笔）：1661 → 1665。依据＝为 `_derive_ndx.derive()` 建基准输出安全网，+4 项
#   （`test_wb_derive_ndx_baseline.py`：夹具完整性/返回码/stdout 逐字节比对/ERP 缓存隔离）。
#   夹具 150KB 固化在 `tests/fixtures/derive_ndx_baseline/`（`reports/` 被 gitignore，不能动态抽）。
# 2026-12-01（第六笔）：1647 → 1661。依据＝P3 剩余两份，+14 项：
#   `test_wb_writeback_analysis.py` 5（12 角色文件齐全才回写；缺文件拒绝且不落半成品；
#   空白节仍落盘但返回 1；多 ticker 用 |= 累积返回码；奇数参数返回 2）
#   `test_wb_stats_handler.py` 9（计数器与 on_llm_end 防御；真实 AIMessage 的 token 计数
#   已在 langchain-core 1.6.3 下实测确认，原「未经真实环境验证」的标注已更正）
# 2026-12-01（第五笔）：1643 → 1647。依据＝`test_wb_wrap_derived.py` 4 项（P3 首个模块）。
#   另含 2 个 xfail（strict）记录 `wrap_derived` 的换行边界脆弱点，修复后会自动转为 XPASS 并失败，
#   提醒删除标记。
# 2026-12-01（第四笔）：1635 → 1643。依据＝P2 收尾，+8 项：
#   `test_wb_gen_supplement.py` 4（`_selfcalc_section` 的假值过滤/正常拼接/两条异常兜底）
#   `test_wb_nasdaq_official.py` 4（main 的正常/空 rows 返回 0/网络异常返回 1/默认参数）
# 2026-12-01（第三笔）：1604 → 1635。依据＝P2 覆盖率缺口，+31 项：
#   `test_wb_audit_gaps.py` 8 + `test_wb_insider_agg.py` 4（纯文本/CSV 解析）
#   `test_wb_audit_gaps_network.py` 5（audit_macro 四种判定：OK/A滞后/A不可达/C）
#   `test_wb_erp_retry.py` 5（重试接线：6 次上限、不可重试快速失败、导入即打补丁）
#   `test_wb_collect_treasury.py` 9（fetch 四条结局 + main 编排与口径纪律，22% → 97%）
# 2026-12-01（第二笔）：1561 → 1604。依据＝补齐 P1 剩余三个模块，+43 项：
#   `test_wb_erp_context.py` 15 项（ERP 计算与自建累积序列，0% → 91%）
#   `test_wb_index_breadth.py` 8 项（指数广度与剔除留名留因，0% → 40%）
#   `test_wb_verify_growth_edgar.py` 20 项（成长雷达选股与三条护栏，0% → 33%）
# 2026-12-01：1517 → 1561。依据＝补齐 P1 覆盖率缺口，+44 项：
#   `test_wb_verify_report.py` 7 项（报告树反读校验器，此前零覆盖）
#   `test_wb_verify_edgar_raw.py` 23 项（SEC 全量 companyfacts 复核，0% → 89%）
#   `test_wb_index_valuation.py` 14 项（按市值加权的调和口径聚合，11% → 55%）
# 2026-12-02（第二笔）：1685 → 1744。依据＝规则税减负 (+35) + 历史报告后验胜率追踪器 (+24)：
#   `test_length_and_role_check.py` 35 项（`_length` 两段式硬底线/建议区间、冒号内外同口径、`_role_prompt` 档位）
#   `test_outcome_tracker.py` 24 项（`_outcome_tracker` 标的映射、噪声过滤、零前视偏差回测、止损洗盘审计与离线回退）
# 2026-12-02（第三笔）：1744 → 1759。依据＝铁律 62 多头硬门控 + 卖方 EPS 修正 + 短间隔重复报告去重，+15 项：
#   `test_bull_gate_and_dedup.py` 15 项（`_bull_gate` 四条硬门控/零评级词泄露、`_lint_drafts` 铁律 62 拦截、`_dedup_reports` 有界分桶与安全护栏）
# 2026-12-02（第四笔）：1759 → 1766。依据＝期权 OI 墙 / Max Pain 机算模块，+7 项：
#   `test_option_levels.py` 7 项（Max Pain 精确解、活跃带 ±25% 过滤深虚值彩票、Gamma 磁吸、OI 不可信屏蔽、45天汇总与派生输出）
# 2026-12-23（第十六笔）：1800 → 1853（Gemini +8 / DeepSeek +45，协作优化轮次）：
#   · `tests/test_exception_narrowing.py` +8（铁律 61 零裸 `except Exception: pass` AST 守卫、
#     `_reports_index`/`_scorecard`/`_selftest`/`price_history`/`_prune_cold_reports`/`_settlement`
#     异常收窄与 `log_gap` 留痕及 `requirements.lock.txt` 契约）；
#   · `tests/test_wb_{derive_stock,derive_etf,collect_a_etf,collect_a_stock}_pure.py` +45
#     （4 个超长核心函数拆出的纯函数离线夹具单测）。
# 2026-12-23（第十七笔）：1853 → 1883（核心门禁/台账/收益质量/渲染四大信任边界专项，+30 项）：
#   · `tests/test_wb_precheck_unit.py` +12（_precheck.py 覆盖率 30% → 84%）；
#   · `tests/test_wb_gap_ledger_unit.py` +5（修复 .edgar.json/.earnings.json 损坏副档静默假绿 → fail-closed + log_gap，39% → 70%）；
#   · `tests/test_wb_earnings_quality_unit.py` +8（_verify_earnings_quality.py 19% → 86%）；
#   · `tests/test_wb_assemble_unit.py` +5（assemble.py 48% → 91%）。
# 2026-12-23（第十八笔）：1883 → 1905（采集主链/期权链/港股指数/报告反读专项，+22 项）：
#   · `tests/test_wb_collect_unit.py` +10（修复 collect.py 周末盘前误判与骨架 CRLF、补通道降级 log_gap，38% → 80%）；
#   · `tests/test_wb_index_options_unit.py` +7（index_options.py BSM/波动率/跨资产离线单测，43% → 77%）；
#   · `tests/test_wb_hk_and_verify_report_unit.py` +5（拆解 collect_hk_index::main 与 _verify_report::main，10% → 90% / 85%）。
# 2026-12-23（第十九笔）：1905 → 1933（封存安全/指数采集与审计/量化回测与选股专项，+28 项）：
#   · `tests/test_wb_seal_run_unit.py` +10（修复 unseal Zip Slip 与读错假绿、抽 _diff_archive_against_groups，33% → 87%）；
#   · `tests/test_wb_index_val_and_audit_gaps_unit.py` +6（拆解 aggregate_valuation 与 audit_options，55%→99% / 39%→94%）；
#   · `tests/test_wb_collect_index_unit.py` +6（collect_index.py 补 log_gap 与全链路离线单测，29% → 94%）；
#   · `tests/quant/test_quant_pipeline_unit.py` +6（修复 fundamental_backtest 分组价差列名 bug、清零 quant/ 全部 4 个超长函数，11%~71% → 84%~88%）。
# 2026-12-23（第二十笔）：1933 → 1941（清零 wb_analysis 剩余 3 个长函数 + A/H 采集与索引/记分卡/SEC/ADR 离线测试，+8 项）：
#   · `tests/test_wb_cn_hk_collectors_unit.py` +4（collect_a_stock 19%→94% 修复 CRLF、collect_a_etf 57%→85%、collect_hk_stock 21%→92%）；
#   · `tests/test_wb_index_scorecard_sec_adr_unit.py` +4（_reports_index 32%→88%、_scorecard 53%→87%、_sec_filings 51%→90%、_verify_adr_fundamentals 27%→83%）。
# 2026-12-23（第二十一笔）：1941 → 1957（R1 牛熊切片提示词 + StockTwits TLS 降级 + HN 别名扩展，+16 项）：
#   · `tests/test_stocktwits_resilience.py` +3（URLError/SSLError 即刻切换 curl_cffi(verify=True) 回归锁）；
#   · `tests/test_hackernews_block.py` +11（扩展 HN 别名表/歧义词表与 `_resolve_hn_query_and_pattern` 离线单测）；
#   · `tests/test_wb_seal_lint_role_pure.py` +2（`_role_prompt.R1_SLICE_GUIDANCE` 注入与无评级词泄露校验）。
# 2026-12-25（第二十二笔）：1967 → 1996（同花顺公开 REST 接入层 `_hithink` + A 股/ETF 补充包 `collect_a_hithink` + 门禁联锁，+29 项）：
#   · `tests/test_wb_hithink_unit.py` +29（代码映射/as-of 截断/限流与日额熔断/westock 灾备/ETF+个股+宽基期权 SSE/SZSE 解析/门禁 `.ths.md` 联锁）。
# 2026-12-26（第二十三笔）：1996 → 1998（根除 `.env` 测试竞态 + StockTwits 429 降级，+2 项）：
#   · `test_gate_false_green.py::test_missing_credentials_fails` 改走 `TRADINGAGENTS_DOTENV_PATH` 临时文件并断言真实 `.env` 零修改；
#   · `tests/test_stocktwits_resilience.py` +2（HTTP 429 退避重试后切 `curl_cffi(verify=True)` 及双失败占位降级）。
# 2026-12-26（第二十四笔）：1998 → 2006。依据＝实测「2006 passed」。增量 8 项：`test_wb_collect_a_stock_pure.py`
#   新增 `TestDateCorrectnessRegressions`（52 周切片方向、20 日均量取前 20 根、两融窗口随基准日、
#   §5.1 标题日期、vendor 取数窗口、§8 10Y 按 EndDate 取最新行、§2.3 筹码被套比例动态计算与
#   turnover_rate/volume_ratio/bars_count 零硬编码兜底），彻底清零 A 股个股采集器历史硬编码缺陷。
# 2026-12-26（第二十五笔）：2006 → 2026（A股+美股双引擎·双轨优质低估排雷选股雷达，+20 项）：
#   · `tests/quant/test_value_radar.py` +20（四层排雷漏斗/假便宜与周期顶点拦截/铁律62右侧门控/
#     westock+同花顺+EDGAR+收益质量适配器/系统代理同步与空缓存保护/交互HTML与UTF-8-SIG CSV导出）。
# 2026-12-26（第二十六笔）：2026 → 2050（选股子系统 P0/P1/P2 + 16 项金融/工程缺陷全面修复 + 中美 ETF 雷达与大池全量深检，+24 项）：
#   · `tests/quant/test_value_radar.py` +20（美股 ST 零误杀/未深检分流 pending 与格力高股息优先/高 ROIC 零误杀/
#     US 缓存键含 deep_limit/高失败率拒固化缓存/pe_norm 不混 forwardPE/EDGAR 5Y_PB+5Y_ROE+3Y净利CAGR+ROIC/
#     A股 5Y_ROE 中枢+船舶爆发顶拦截+finance 批量重试/EQ 真实 FCF+OCF 覆写/净利下滑禁假 PEG/REIT 豁免 GAAP PE/
#     金融禁 FCF 与展示置空/未分类与不足 3 家不贴行业折价/中美 ETF 排雷漏斗+QDII 高溢价拦截+美股宽基债基REIT+HTML/CSV）；
#   · `tests/quant/test_screener_engine.py` +4（负权益 D/E 记 0/局部 weights 自动归一与非法校验/
#     .info 重试与亏损不退 forwardPE/基本面失败入 failed_records 与空池 return_details 返回 dict）。
# 2026-12-30（第二十七笔）：2059 → 2074（价值雷达 Pro 升级 + 双市场机构级 PIT 回测引擎，+15 项）：
#   · `tests/quant/test_value_radar_pro.py` +9（三轨盈利估值 TTM/正常化/NTM预测与盈利断崖防御、银行PB-ROE/
#     保险偿付赔付/REIT NAREIT FFO 独立估值体系、CN官方公告+US SEC 8-K/RSS 事件红黄牌排雷与否定词护栏、
#     基本面分与时机分100%物理隔离解耦及 Node.js Mock DOM 验证）；
#   · `tests/quant/test_radar_backtest.py` +6（严格零未来函数 NOTICE_DATE/filed<=T 守卫、拆股还原未除息 PB/PE、
#     最大回撤与精确恢复时间、真实漂移换手/成本/期中退市 -30% 残值折损、IS/OOS 锁参拆分与双股本去重抽样）。
# ★ 2026-12-31 调：2074 → 2078。依据＝实测「2078 passed」。
#   · 新增 4 项 Pro/EDGAR/ETF/PIT 审计回归测试（DEF 14A 屏蔽、非银行金融归一化、寿险/财险分轨、YELLOW 禁标优先建仓、GDX/100x PE/SMH、Sortino/换手/OOS/红框）。
BASELINE_PASSED = 2078
# ★ 2026-11-12 调（第二笔）：1404 → 1411。依据＝实测「1411 passed」。
#   增量 7 项：`tests/test_extended_hours_gap.py`（6 项，之前该检测器**零覆盖**）
#   + `test_session_calendar.py::test_no_typeerror_shim`（1 项，防兼容壳复活）。
# ★ 2026-11-12 调：1356 → 1404。依据＝实测「1404 passed」。
#   增量 48 项：`tests/test_session_calendar.py` —— 锁定交易所日历的唯一事实源，
#   以及 `settled_close` 在韩/日/港的「接受/拒绝」边界（事故详见该文件 docstring）。
# ★ 2026-11-09 调：1355 → 1356。依据＝实测「1356 passed」。
#   增量 1 项：`test_reddit_fallback.py::TestFailedFetchIsNotSilence::
#   test_deferred_retry_recovers_a_burst_limited_subreddit` —— 锁住「一次 429
#   不得清空剩余子版块」：实测 /r/stocks 连发第 4 次 429、第 5 次即 200，限流是
#   浅的突发上限而非预算耗尽；同日 NVDA 轮因此把 3 个子版块里的 2 个误判成
#   unavailable（报告树 NVDA_20261109_100558，台账 1 条非决定性缺口）。
# ★ 2026-11-02 二调：1338 → 1342。依据＝实测「1342 passed」。
#   增量 4 项：`test_gate_false_green.py::TestTtmOverrideIsBoundedAndAuditable`
#   —— 锁住 SOFI 人工兜底的三条约束（有到期日 / XBRL 有值时不被覆盖 / 只供输入不供结论）。
# ★ 2026-11-02 首调：1316 → 1338。依据＝实测「1338 passed」。
#   增量 22 项，对应本轮「数据不全」专项治理（三处 fail-open 修补）：
#   · `test_gate_false_green.py::TestSafeCallTextualisedException`（16 项）——
#     `_safe_call` 把「文本化异常」`Error retrieving/fetching/Error:` 与**空返回**
#     判为 unavailable（此前一律记 ok，健康度报全绿而证据包是空的）；
#   · `test_gate_false_green.py::TestGapLedgerCoversEveryChannel`（3 项）——
#     采集器写入的**每一个** health 键都必须有 RULES 规则；未登记时 fail-closed；
#   · `test_collect_index_render.py::TestRenderExcludedConstituents`（3 项）——
#     §4 必须写出被剔除成分股的**代码与原因**，不只报覆盖率。
# ★ 2026-11-01 上调：1312 → 1316。依据＝实测「1316 passed」。
#   增量 4 项：`tests/test_fred.py::FredRetryTests`（4 项，锁定 FRED 请求层
#   5xx/连接错误重试、4xx 不重试、预算耗尽后上抛 —— 对应 2026-11-01 的
#   「FRED 5xx 风暴 + 路由层降级成字符串 ⇒ 外层重试永不触发」事故）。
# ★ 2026-10-30 上调：1303 → 1312。依据＝实测「1312 passed」。
#   增量 9 项：`test_gate_false_green.py::TestVerificationSidecarDiscriminative`（8 项，
#   锁定 `_gap_ledger` 补救文件状态校验及 `_verify_ttm`/`_verify_currency`/`_verify_insider`/`_calibrate_options` 判别力）
#   + `test_seal_run_safety.py::TestSealRebuildEntryCountConsistency`（1 项，锁定 `--rebuild` carried 条目计数一致）。
# ★ 2026-10-27 五次上调：1289 → 1303。依据＝实测「1303 passed」。
#   增量 14 项：`test_settled_close.py`（9 项，边界日收盘补齐与 meta 闸门）
#   + `test_decision_card.py`（5 项，赔率口径同源/混用/空头/缺字段）。
# ★ 2026-10-26 四次上调：1287 → 1289。依据＝实测「1289 passed」。
#   增量 2 项为 `TestRoundTrip`：采集侧写出的头部 ↔ 交付侧门禁的**往返**校验。
# ★ 2026-10-26 三次上调：1281 → 1287。依据＝实测「1287 passed」。
#   增量 6 项来自 `tests/test_yahoo_chart_direct.py`（Yahoo 直连 fallback 的主机轮询与缺字段容错）。
# ★ 2026-10-26 二次上调：1270 → 1281。依据＝实测 `pytest tests/ -q` 输出「1281 passed」。
#   增量 11 项覆盖当日第二轮修复：口径传播（meta.indicator_as_of → 决策卡/RUN.json，5 项）
#   与门禁稳态化（采集时点始终写入、补采历史日不误杀、衍生件不参与校验，6 项）。
# ★ 2026-10-26：1257 → 1270。依据＝实测 `pytest tests/ -q` 输出「1270 passed」，
#   增量 13 项全部来自新增的 `tests/test_caliber_gate.py`，为当日修复的**两层防线**补测试：
#   · `_caliber_gate.resolve()`（5 项）：盘中回退判据、跳周末、15:00 边界、新闻 as-of 截断日；
#   · `_precheck.intraday_caliber_check()`（8 项）：含**事故原貌复刻**（末根量 20% 必须 FAIL）、
#     「声明已收盘但 09:55 采集」必须 FAIL、美股双口径不得误判、无法判定必须 WARN 而非 PASS。
#   起因：这两层是 2026-10-26 盘中采集事故的修复，落地时**零测试覆盖** —— 与事故本身同构
#   （防线存在，但没人发现它会失效）。已实测：临时禁用量能判据后
#   `test_incident_reproduction_fails` 变红，恢复后全绿 ⇒ 测试不是「永远绿」的摆设。
# ★ 2026-10-21（第二次）：935 → 937。依据＝实测 `pytest tests/ -q` 输出「937 passed」，
#   增量 2 项来自统一网络重试参数化测试：
#   - test_retry_with_custom_retryable_tuple (支持异常元组)
#   - test_retry_with_custom_retryable_callable (支持判定谓词)
# ★ 2026-10-17（第二次）：921 → 929。依据＝实测 `pytest tests/ -q` 输出「929 passed」，
#   增量 8 项全部来自 `tests/test_health_checkers.py::TestChkGitignoreCommentAware`：
#   锁定本日第 6 例「检查器判据缺陷」—— `chk_gitignore` 的文本层原用**精确相等**
#   （`n not in active`），只认 `wb_analysis/evidence/` 一种写法。而为把常驻宏观数据
#   TREASURY 纳入版本控制，`.gitignore` 被合理改写为 `wb_analysis/evidence/*`
#   + `!wb_analysis/evidence/TREASURY*` —— **git 行为完全正确**（4 个目录探针全部
#   「已忽略」），但文本层因 `dir/*` ≠ `dir/` 误报 WARN ⇒ 体检 FAIL、CI 红。
#   ⇒ 修复：判据放宽为「覆盖」（接受 `dir` / `dir/` / `dir/*` / `dir/**` / `/dir/`），
#     但**坚持排除 `!` 白名单行**（白名单是放行、不是忽略，否则注释/反转类假绿会复发）；
#     同时把行为层从**单个探针**改为**逐目录探针** —— 原实现只探 evidence 一个路径，
#     另 3 个目录的规则若被破坏，行为层**看不见**（与「后缀白名单把新类型文件挡在
#     视野外」是同族盲区）。
#   8 项锁定：5 种等价写法必判「已覆盖」+ 3 条反例（仅白名单 / 仅注释 / 无关目录）。
# ★ 2026-10-17：868 → 921。依据＝实测 `pytest tests/ -q` 输出「921 passed」，
#   增量 53 项全部来自新增 `tests/test_option_source.py`：
#   期权数据源随时点切换（盘中 yfinance / 非盘中 CBOE 官方延迟报价）这条分支此前**无法被测试**
#   —— 它把 `datetime.now()` 写死在函数体里，非盘中那条路径只能靠「某天恰好凌晨跑一次」验证。
#   现将时钟改为可注入（`_thresholds.option_source_decision(now=...)`），两条路径均可被夹具证明。
#   53 项覆盖：时段边界（09:30 含起点 / 16:00 不含终点，两端闭区间化都会静默错配）、
#   源选择与快照声明文案、CBOE 符号解析与同形接口、错误语义（4xx 不重试 / 瞬时错误必重试 /
#   `available()` 吞异常）、**来源声明诚实性**（`source` 由「实际成功」驱动而非「时间判据」——
#   修复前 CBOE 取数失败退回 yfinance 时仍错标成 CBOE 口径），
#   以及「判据不得在消费方本地重写」的单一来源约束（用 tokenize 剔除注释后检查，
#   避免把「这里曾写死过 X」的留痕误报成违规）。
# ★ 2026-10-16（第三次）：864 → 868。依据＝实测 `pytest tests/ -q -k "not DeepSeekLive"`
#   输出「868 passed」，增量 4 项来自新增 `tests/test_gate_false_green.py`：
#   锁定本日第 8/9 例『假绿』（chk_quant 凭证检查被源码回显骗过 /
#   _check_role_files 空草稿被判通过）。两者均已用『注入坏实现必 FAIL』验证测试有判别力。
# ★ 2026-10-16（第二次）：858 → 864。依据＝实测 `pytest tests/ -q -k "not DeepSeekLive"`
#   输出「864 passed」，增量 6 项来自新增 `tests/test_health_checkers.py`：
#   锁定本日第 5/6/7 例『检查器判据缺陷』（chk_gitignore 注释不算忽略 /
#   chk_seal 解析失败不得默认 0 / chk_reports 工具崩溃不得假绿），
#   并已用 `_verify_new_tests_have_teeth.py` 验证**测试本身有判别力**（注入坏实现必 FAIL）。
# ★ 2026-10-16：852 → 858。依据＝实测 `pytest tests/ -q -k "not DeepSeekLive"`
#   输出「858 passed」，增量 6 项来自 `test_audit_values_sumregex.py` 补齐的
#   「右侧带显式正负号」算式用例（EXPR_RE 剩余缺口修复的回归保护）。

# safe-delete 钩子的批量确认标记：出现它说明「删除被拦」而非「测试没收集」。
SAFE_DELETE_MARK = "SAFE_DELETE_BULK_CONFIRM_REQUIRED"


def chk_tests() -> tuple[str, str]:
    """回归门禁：与确定性基线比。少了 ⇒ 真回归（FAIL）；多了 ⇒ 有新测试没更新基线（WARN）。

    ★ 2026-10-10 修正：加 `--basetemp`（**每轮唯一**）。为什么值得写进代码：

    此前 pytest 用默认临时目录，会在会话结束时按保留策略**批量删除**旧的
    `pytest-of-<user>/garbage-*`。本机 safe-delete 钩子的 bulk 阈值是 **50 条/轮**，
    实测一次运行要删 **92** 项 ⇒ 钩子抛 `SAFE_DELETE_BULK_CONFIRM_REQUIRED`
    并**直接中止 pytest 进程**。后果极其隐蔽：

      · 全部用例**其实已经跑完**（进度点打到 100%，实测 747 passed）；
      · 但汇总行 `N passed` 因进程被中止而**从未打印**；
      · ⇒ 本检查把**满绿的套件**报成 `✗ FAIL 测试未能收集（语法/导入错误？）`，
        把一个**根本没有的语法错误**写进健康表，并把退出码推成 1。

    「把绿报成红」和「把红报成绿」一样危险（铁律 3 的镜像）：
    前者会让人**不再相信门禁**，后者会让人**相信错的结论**。
    传一个**尚不存在**的 basetemp 会让 pytest 走 `given_basetemp` 分支、
    跳过那套垃圾回收，从而不再触发钩子。basetemp 带 pid 后缀以保证每轮都是新的。
    """
    import tempfile

    bt = Path(tempfile.gettempdir()) / f"ta-pytest-bt-{os.getpid()}"
    rc, out = run([PY, "-m", "pytest", "tests/", "-q", "--no-header", "-k", BASELINE_K,
                   "--basetemp", str(bt)], timeout=900)
    m = re.search(r"(\d+) passed", out)
    if not m:
        if out == "超时":
            return "FAIL", "pytest 执行超时（>900s）"
        if SAFE_DELETE_MARK in out:
            return "FAIL", ("pytest 疑似已跑完但收尾被 safe-delete 钩子中止（未打印汇总行）—— "
                            "本检查已加 --basetemp，若仍出现请核查钩子阈值")
        if "No module named" in out or "ModuleNotFoundError" in out:
            return "WARN", "当前解释器未安装 pytest 或测试依赖 ⇒ 请用项目 .venv 运行"
        return "FAIL", "测试未能收集（语法/导入错误？）"
    n = int(m.group(1))
    if n < BASELINE_PASSED:
        return "FAIL", f"回归：{n} passed < 基线 {BASELINE_PASSED}（少 {BASELINE_PASSED - n} 个）"
    if n > BASELINE_PASSED:
        return "WARN", f"{n} passed > 基线 {BASELINE_PASSED} ⇒ 有新测试，请更新 BASELINE_PASSED"
    return "PASS", f"{n} passed，与确定性基线一致（已排除真实 API 测试）"


# ⚠️ **不要加 `\b`** —— 首版写成 `\b\d{2,}\s*个\s*(...)\b`，
#   而 `\b` 在「中文 ↔ 数字」边界上不可靠：`有 999 个单元测试` 实测**不匹配**，
#   于是注入的真漂移被漏掉（双边测试才发现）。CJK 场景下用 `\d{2,}` 直接起头即可。
_DOC_COUNT_RE = re.compile(
    r"\d{2,}\s*(?:个\s*(?:单元测试|测试|脚本|\.py|通道)|条[^\n。；，]{0,12}铁律|passed\b)"
)
_DOC_BARE_CMD_RE = re.compile(r"\bpython\s+([A-Za-z_][A-Za-z0-9_]*)\.py")
_DOC_BARE_IMP_RE = re.compile(r"^\s*from\s+([A-Za-z_][A-Za-z0-9_]*)\s+import", re.M)
# ④ 行号引用 —— ★ 2026-10-10 新增。行号是**必然漂移**的引用方式：本轮实测 4 处
#   （`collect.py:686` / `wb_deep_dive.py:38` / `smart_screener.py:71` / `screener_engine.py` 的 L459）
#   全部在源码改动后失真，且**读到的人无从分辨真假**。项目原则：要引用就写**符号名**，
#   让读者自己 grep —— 判别力的代价是零，收益是整类失效被根除。
_DOC_LINE_REF_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.py:\d+"
                              r"|(?<![A-Za-z0-9_])L\d{2,}(?![0-9])")
_DOC_WARN_WORDS = ("不写", "禁止", "必漂移", "刻意", "历史教训", "实测", "已全部与现状不符", "别再")


def _doc_is_warning_context(t: str, pos: int) -> bool:
    """该位置是否处于「告诫别人别这么写」的语境。

    ⚠️ 判据必须**行内为主**：首版用「前后各 400 字符」的段落窗口，
    结果把注入在文档**末尾**的真漂移给漏掉了（远处恰好有告诫词）——
    窗口过宽 ⇒ 判别力退化。现改为：只看**本行**（± 上一行），
    加一个引用块判定。这正是铁律 20「豁免表改后双边必测」要防的退化。
    """
    line_start = t.rfind("\n", 0, pos) + 1
    line_end = t.find("\n", pos)
    line = t[line_start: line_end if line_end != -1 else len(t)]
    if line.lstrip().startswith(">"):          # Markdown 引用块
        return True
    # 再看紧邻的上一行（告诫常写在数字行的正上方，如 `> 历史教训：…`）
    prev_start = t.rfind("\n", 0, max(0, line_start - 1)) + 1
    prev_line = t[prev_start: max(0, line_start - 1)]
    return any(w in line or w in prev_line for w in _DOC_WARN_WORDS)


def scan_doc_text(name: str, text: str, pkg_mods: set[str]) -> list[str]:
    """扫一份文档文本，返回漂移命中列表（**纯函数** ⇒ 可被 `_selftest` 双边夹具直接调用）。

    ★ 2026-10-10 从 `chk_doc_drift` 内联逻辑抽出。抽出的理由就是本项目的自检原则：
    「没有自检的门禁只是更隐蔽的静默失败源」—— 检测器必须能脱离真实文件系统被双向验证。
    """
    hits: list[str] = []

    def _add(pos: int, msg: str) -> None:
        ln = text[:pos].count("\n") + 1
        hits.append(f"{name}:L{ln} {msg}")

    for m in _DOC_COUNT_RE.finditer(text):
        if not _doc_is_warning_context(text, m.start()):
            _add(m.start(), f"硬编码计数「{m.group(0).strip()}」")
    for m in _DOC_BARE_CMD_RE.finditer(text):
        if m.group(1) in pkg_mods and not _doc_is_warning_context(text, m.start()):
            _add(m.start(), f"旧路径 `python {m.group(1)}.py`（实际在 quant/）")
    for m in _DOC_BARE_IMP_RE.finditer(text):
        if m.group(1) in pkg_mods and not _doc_is_warning_context(text, m.start()):
            _add(m.start(), f"旧 import `from {m.group(1)} import`（实际在 quant/）")
    for m in _DOC_LINE_REF_RE.finditer(text):
        if not _doc_is_warning_context(text, m.start()):
            _add(m.start(), f"行号引用「{m.group(0)}」（行号必漂移 ⇒ 改写符号名，让读者自己 grep）")
    return hits


def _doc_drift_scope() -> list[Path]:
    """文档漂移检查的**扫描面**。

    ★ 2026-10-10 扩面：原先只扫 `docs/*.md` ⇒ **`.workbuddy-ai/memory/**` 完全不在门禁内**，
    这正是实测 13 处陈旧数字/漂移行号长期零告警的根因（`IRONLAWS.md` 的「8 个标签」、
    `DOMAINS.md` 的「21.5x」「collect.py:686」全在此列）。
    ⇒ 凡「会被当成权威口径引用」的 md 都纳入，**唯独当日流水除外** ——
    它是 append-only 的**历史记录**（写"当时实测是 L686"是如实留痕，改了反而失真）。
    """
    out: list[Path] = list((ROOT / "docs").glob("*.md"))
    sk_docs = ROOT / "docs" / "skills"
    if sk_docs.exists():
        out += list(sk_docs.glob("*/SKILL.md"))
    mem = ROOT / ".workbuddy-ai" / "memory"
    if mem.exists():
        out += [p for p in mem.glob("*.md")
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", p.name)]
    sk = ROOT / ".workbuddy-ai" / "skills"
    if sk.exists():
        out += list(sk.glob("*/SKILL.md"))
    for nm in ("README.md", "CHANGELOG.md", "requirements.lock.txt"):
        p = ROOT / nm
        if p.exists():
            out.append(p)
    fw = ROOT / "wb_analysis" / "FRAMEWORK.md"
    if fw.exists():
        out.append(fw)
    for pkg in ("quant", "wb_analysis", "scripts", "tests", "cli", "tradingagents"):
        p = ROOT / pkg / "README.md"
        if p.exists():
            out.append(p)
    return sorted({p.resolve() for p in out})


def chk_doc_drift() -> tuple[str, str]:
    """文档里是否又写死了会漂移的数字 / 用了迁移前的旧命令路径。

    ★ 2026-10-08 新增。为什么值得单列一项：

    实测 `docs/WORKFLOW.md` 曾写「**508 个单元测试**」，而实际已 737 —— 差 229，
    却**无人察觉**，因为没人会记得回来改。更糟的是该文档有 **19 处命令用旧路径**
    （`python wb_deep_dive.py`、`from screener_engine import ...`），
    而自 2026-09-23 起这些代码已全部移入 `quant/` 包 ⇒ **照文档抄命令直接报错**。

    项目已有两条明确原则，本检查是把它们从"纪律"变成"代码"：
      · 「能靠代码根除的写进代码，不靠『记得注意』」
      · 「同一口径只在一个地方写一遍 —— 写两遍必然漂移」

    ⇒ 检测**四类**信号（命中即 WARN，不阻断交付，但必须处理）：
      ① 文档里出现 `N 个单元测试 / N 个脚本 / N 个 .py` 这类硬编码计数；
      ② 文档示例命令用了**根目录裸模块名**（`python xxx.py` 但该文件实际在 `quant/`）；
      ③ `from <模块> import` 而该模块实际在 `quant/` 包内；
      ④ **行号引用**（`xxx.py:123` 或裸 `L123`）—— 行号必漂移，要引用就写符号名。

    ★ **2026-10-10 扩面**：原先只扫 `docs/*.md`（5 份）⇒ `.workbuddy-ai/memory/**` 与 skill 文档
    **完全不在门禁内**，这正是实测 13 处陈旧断言长期零告警的根因 ⇒ 扫描面扩到 12 份
    （见 `_doc_drift_scope()`）；**唯独当日流水 `YYYY-MM-DD.md` 豁免**（它是 append-only 的历史记录）。

    ⚠️ **判别力要求（铁律 20）**：必须能区分「真的写死了数字」与「正在警告别人别写死数字」。
    实测首次运行就把 `WORKFLOW.md` / `PROJECT_MAP.md` 里**两处反例说明**误报为漂移 ——
    那两行恰恰是「本表刻意不写数量」的告诫本身。⇒ 加 `_is_warning_context()` 排除
    引用块（`>` 开头）、以及同段含「不写 / 刻意 / 历史教训 / 实测」等告诫词的场合。
    """
    docs = _doc_drift_scope()
    # `TOOLS.md` 由 `_tidy_scripts.py --apply` 自动重建，数字本就每次刷新 ⇒ 豁免。
    EXEMPT = {"TOOLS.md"}
    hits: list[str] = []

    # quant/ 包内真实存在的模块名（用于判「裸名其实在包里」）
    pkg_mods = {p.stem for p in (ROOT / "quant").glob("*.py") if p.stem != "__init__"}

    for d in sorted(docs):
        if d.name in EXEMPT:
            continue
        rel_name = d.relative_to(ROOT).as_posix() if d.is_relative_to(ROOT) else d.name
        hits += scan_doc_text(rel_name, d.read_text(encoding="utf-8"), pkg_mods)

    if hits:
        head = "；".join(hits[:3])
        more = f"（共 {len(hits)} 处）" if len(hits) > 3 else ""
        return "WARN", f"{len(hits)} 处文档漂移{more}：{head}"
    return "PASS", f"{len(docs)} 份文档无硬编码计数、无旧路径、无行号引用"


def chk_scorecard() -> tuple[str, str]:
    """记分卡覆盖度：「越用越好」要有度量，未打分的交付就是没度量。

    ★ 2026-10-15 修：使用 `TREE_RE` 与 `FUNC_DIRS` 过滤有效报告树，并校验 `QUALITY.csv`
      是否存在空 ticker 的脏行（此前 `reports/SKHY/_archive` 被两边同时计入，造成 50/50 假绿）。
    """
    csv = ROOT / "reports" / "QUALITY.csv"
    n_trees = 0
    reports = ROOT / "reports"
    if reports.exists():
        for d in reports.iterdir():
            if d.is_dir() and d.name not in FUNC_DIRS:
                n_trees += len([x for x in d.iterdir() if x.is_dir() and TREE_RE.match(x.name)])
    if not csv.exists():
        return ("WARN", f"{n_trees} 轮交付但无记分卡 ⇒ 跑 wb_analysis/_scorecard.py") if n_trees else \
               ("PASS", "尚无交付轮次")
    rows = [line for line in csv.read_text(encoding="utf-8").splitlines()[1:] if line.strip()]
    bad_rows = [line for line in rows if line.startswith(",")]
    if bad_rows:
        return "WARN", f"记分卡含 {len(bad_rows)} 条非报告树脏记录 ⇒ 重跑 wb_analysis/_scorecard.py"
    if len(rows) != n_trees:
        return "WARN", f"记分卡 {len(rows)} 轮 ≠ 交付 {n_trees} 轮 ⇒ 跑 wb_analysis/_scorecard.py 同步"
    return "PASS", f"记分卡覆盖 {len(rows)}/{n_trees} 轮（趋势看 _scorecard.py --trend）"


# ── 长函数预算 ────────────────────────────────────────────────────────────────
# 为什么要有这条（2026-10-23）：函数长度本身不是 bug，但**超长函数必然不可单测** ——
#   `collect_index`（576 行）与 `collect_a_stock`（553 行）都是「取数 + 格式化 + 落盘」三合一，
#   想测任何一段都得联网跑整条链路。拆它属于重构级动作，不能靠"记得拆"。
# 做法与 `test_no_naive_clock.py` 的 KNOWN_FILES 同构：**基线 + 禁止新增**。
#   减少 → WARN（提醒下调基线，别让预算变成摆设）；新增 → FAIL（新代码不该再堆长函数）。
# 口径：≥120 行的函数；排除 `.venv/.git/.cache/__pycache__` 与 `_oneoff`（后者不入库）。
LONG_FUNC_LINES = 120
LONG_FUNC_BUDGET = 5   # 2026-12-23（第五笔）：清零 wb_analysis/ 剩余 3 个超长函数
                       #   （_derive_ndx::_derive_body、collect_a_etf::_render_strategy、collect_treasury::main），预算 8 → 5。
                       # 2026-12-23（第四笔）：拆解 index_valuation::aggregate_valuation、_audit_gaps::audit_options
                       #   及 quant/ 全部 4 个超长函数（smart_screener::main、fundamental_backtest::main、
                       #   factor_backtest::watch_report、screener_engine::run_quant_screening），预算 14 → 8。
                       # 2026-12-23（第三笔）：拆解 collect_hk_index::main（196 行）与 _verify_report::main（149 行），
                       #   预算 16 → 14。
                       # 2026-12-23（第二笔）：拆解核心门禁/台账/收益质量/渲染 6 个超长函数
                       #   （_precheck::main/intraday_caliber_check、_gap_ledger::build、
                       #   _verify_earnings_quality::analyze_one/main、assemble::main），预算 22 → 16。
                       # 2026-12-23：拆出 4 个核心超长函数纯逻辑（_derive_stock::report 409→23、
                       #   _derive_a_etf::build 241→81、collect_a_stock::collect_a_stock 357→115、
                       #   collect_a_etf::main 406→97），预算 26 → 22。
                       # 2026-12-02：load_ohlcv 拆出 _read_ohlcv_cache/_write_ohlcv_cache_atomic，预算 27 -> 26。
                       #   _prepare_run_artifacts / _wrap_buffer_for_logging / _process_stream_messages /
                       #   _handle_investment_debate_chunk / _handle_trader_plan_chunk / _handle_risk_debate_chunk /
                       #   _stream_analysis_chunks / _finalize_run_state / _post_analysis_prompts），预算 29 -> 27。
                       #   已用 AST 全仓实测复核：27 个 ≥120 行函数，与此基线一致。


def _iter_repo_py():
    """遍历仓库内活跃 Python 源码文件（顶层直接跳过 SKIP，避免递归进 .venv 的上万个包文件）。"""
    for top in ROOT.iterdir():
        if top.name in SKIP:
            continue
        if top.is_file() and top.suffix == ".py":
            yield top
        elif top.is_dir():
            yield from top.rglob("*.py")


def _long_funcs() -> list[tuple[int, str, str]]:
    """全仓 ≥LONG_FUNC_LINES 行的函数，按行数降序。"""
    rows: list[tuple[int, str, str]] = []
    for p in _iter_repo_py():
        rel = p.relative_to(ROOT).as_posix()
        parts = rel.split("/")
        if parts[0] in SKIP or "_oneoff" in parts:
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ln = (n.end_lineno or n.lineno) - n.lineno + 1
                if ln >= LONG_FUNC_LINES:
                    rows.append((ln, rel, n.name))
    return sorted(rows, reverse=True)


#: `chk_eol` 只检查**文本**文件；字体/图片/压缩包等二进制即便字节里含 \r\n，也不是行尾。
#: 2026-11-20：未跟踪的 `.ttf` 字体被 `chk_eol` 当成 CRLF 文本误报（假红）——
#: 扩展名白名单 + 前 8 KiB NUL 嗅探，双保险；不要仅凭「文件里有 \r\n」判定为文本。
BINARY_SUFFIXES = {
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
    ".pdf", ".zip", ".gz", ".tgz", ".7z", ".rar", ".xz", ".bz2",
    ".mp3", ".mp4", ".mov", ".wav", ".webm",
    ".pyc", ".pyd", ".so", ".dll", ".exe", ".bin",
    ".xls", ".xlsx", ".doc", ".docx", ".ppt", ".pptx",
}


def _looks_binary(path: Path) -> bool:
    """二进制判定：已知扩展名，或前 8 KiB 含 NUL。读失败按「非二进制」处理，宁可误报。"""
    if path.suffix.lower() in BINARY_SUFFIXES:
        return True
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(8192)
    except OSError:
        return False


def chk_eol() -> tuple[str, str]:
    """工作区换行归一化：文本文件必须 LF（`.bat/.ps1/.cmd` 按 `.gitattributes` 保留 crlf）。

    为什么要有这条（2026-10-24）：本机是 Windows，用 `Path.write_text()` 改文件时 Python 默认
    把 `\n` 写成 `\r\n` —— 一次批量改写就把项目当天的 LF 归一化**悄悄回退**了 17 个文件，
    而当时所有门禁都是绿的（git 只在 `git diff` 时打一行 `CRLF will be replaced by LF` 警告）。
    这与铁律 3「静默失败」同类：**改动发生了，但没有任何检查在看它**。
    """
    try:
        out = subprocess.run(
            ["git", "ls-files", "--eol"], cwd=str(ROOT),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except Exception as exc:  # noqa: BLE001
        return "WARN", f"git 不可用（{type(exc).__name__}），跳过"
    if out.returncode != 0:
        return "WARN", "git ls-files 失败（非 git 环境？），跳过"
    bad: list[str] = []
    for line in out.stdout.splitlines():
        if "w/crlf" not in line and "w/mixed" not in line:
            continue
        path = line.split("\t", 1)[-1].strip()
        if path.endswith((".bat", ".ps1", ".cmd")):
            continue          # 规范要求保留 crlf
        if Path(path).suffix.lower() in BINARY_SUFFIXES:
            continue          # 二进制不是文本（防 git 偶然标成 w/crlf 的假红）
        bad.append(path)
    # ★ 未跟踪文件同样要查：新建文件用 `Path.write_text()` 写出来也是 CRLF，
    #   而 `git ls-files --eol` 只看**已跟踪**文件 —— 实测有 3 个新文件就这样漏过了门禁。
    others = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=str(ROOT),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout
    for rel in others.splitlines():
        rel = rel.strip()
        if not rel or rel.endswith((".bat", ".ps1", ".cmd")):
            continue
        fp = ROOT / rel
        if _looks_binary(fp):
            continue          # 二进制不是文本（字体/图片等含 \r\n 属正常字节序列）
        try:
            if fp.is_file() and b"\r\n" in fp.read_bytes():
                bad.append(rel + "（未跟踪）")
        except OSError:
            continue
    if bad:
        return "FAIL", (
            f"{len(bad)} 个文本文件不是 LF：{'、'.join(bad[:3])}"
            f"{' 等' if len(bad) > 3 else ''}"
            " ⇒ 跑 scripts/_normalize_eol.py（或手动把 CRLF 改回 LF）"
        )
    return "PASS", "工作区文本文件均为 LF（.bat/.ps1 按规范保留 crlf）"


def chk_long_functions() -> tuple[str, str]:
    """长函数预算：只许减少，不许新增。"""
    rows = _long_funcs()
    n = len(rows)
    detail = f"{n} 个 ≥{LONG_FUNC_LINES} 行函数（基线 {LONG_FUNC_BUDGET}）"
    if n > LONG_FUNC_BUDGET:
        new = "、".join(f"{f}::{fn}({ln})" for ln, f, fn in rows[:3])
        return "FAIL", f"{detail} ⇒ 新增长函数：{new}；请拆分，或同步上调基线并写明理由"
    if n < LONG_FUNC_BUDGET:
        return "WARN", f"{detail} ⇒ 已减少 {LONG_FUNC_BUDGET - n} 个，请下调 LONG_FUNC_BUDGET"
    return "PASS", detail


def chk_ruff() -> tuple[str, str]:
    """代码规范（ruff check .）：与 GitHub Actions CI 的 lint 作业同口径，防本地绿 / CI 红分叉。"""
    rc, out = run([PY, "-m", "ruff", "check", "."])
    if rc == 0:
        return "PASS", "ruff check . 零违规（与 CI lint 同口径）"
    if "No module named ruff" in out:
        return "WARN", "当前解释器未装 ruff ⇒ 请在 .venv 下运行"
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    summary = lines[-1] if lines else f"rc={rc}"
    head = "；".join(lines[:2])
    return "FAIL", f"ruff 检出违规（{summary}）：{head}"


CHECKS = [
    ("门禁自检", chk_selftest),
    ("代码规范", chk_ruff),
    ("脚本生命周期", chk_lifecycle),
    ("报告卫生", chk_reports),
    ("待封存产物", chk_seal),
    ("瞬态目录", chk_transient_empty),
    ("自建包与凭证", chk_quant),
    ("版本库忽略", chk_gitignore),
    ("根目录整洁", chk_root_clean),
    ("工具私有目录", chk_no_ai_tool_dirs),
    ("堆积预算", chk_disk_budget),
    ("换行归一化", chk_eol),
    ("长函数预算", chk_long_functions),
    ("记忆体积", chk_memory_size),
    ("回归基线", chk_tests),
    ("文档漂移", chk_doc_drift),
    ("质量记分卡", chk_scorecard),
]

#: `--ci` 模式只跑**仓库内生**的检查：不依赖本地 `reports/`、`.env`、缓存与记忆目录。
#:
#: ★ 2026-10-24 补：此前 CI 只跑 pytest + ruff，这 7 项门禁（含换行归一化、长函数预算、
#:   文档漂移、脚本生命周期）**在 CI 上从未执行** ⇒ 换机器 / 别人 clone 后它们形同不存在。
#:   而它们恰好是「长期不跑偏」唯一不依赖人记性的那一层。
CI_CHECKS = {
    "门禁自检",        # _selftest 的 41 项判据
    "代码规范",        # ruff check . 与 CI lint 同口径
    "脚本生命周期",     # 每个脚本必须有 lifecycle 头 + 索引覆盖
    "版本库忽略",       # 3 个瞬态目录确实被 git 忽略
    "根目录整洁",       # 仓库根只允许白名单文件
    "工具私有目录",     # 铁律 52：不得出现 .workbuddy* / .codebuddy*
    "换行归一化",       # 文本文件必须 LF（含未跟踪）
    "长函数预算",       # ≥120 行函数只减不增
    "文档漂移",         # 19 份文档无硬编码计数 / 旧路径 / 行号
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true", help="只印非 PASS 项")
    ap.add_argument("--ci", action="store_true",
                    help="只跑仓库内生的检查（跳过依赖本地 reports/.env/缓存/记忆的项）")
    args = ap.parse_args()

    checks = [(n, f) for n, f in CHECKS if (n in CI_CHECKS if args.ci else True)]
    # 除 chk_tests 外其余检查均为只读（test_health_checkers 会临时改写 _reports_index.py/.gitignore，
    # 故不能与其它检查并发，须单独串行执行）。
    parallel = [(n, f) for n, f in checks if f is not chk_tests]
    results: dict[str, tuple[str, str]] = {}
    if parallel:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(parallel))) as pool:
            futs = {pool.submit(fn): name for name, fn in parallel}
            for fut in concurrent.futures.as_completed(futs):
                results[futs[fut]] = fut.result()
    for name, fn in checks:
        if fn is chk_tests:
            results[name] = fn()
    rows = [(name, *results[name]) for name, _fn in checks]
    icon = {"PASS": "✓", "WARN": "△", "FAIL": "✗"}
    print("=" * 88)
    print("TradingAgents 项目健康检查" + ("（--ci：仅仓库内生项）" if args.ci else ""))
    print("=" * 88)
    if not args.quiet:
        print(f"\n  {'检查项':16s} {'结果':6s} 说明")
        print("  " + "-" * 82)
    for name, level, msg in rows:
        if args.quiet and level == "PASS":
            continue
        print(f"  {name:16s} {icon[level]} {level:4s} {msg}")
    n_fail = sum(1 for _, lv, _ in rows if lv == "FAIL")
    n_warn = sum(1 for _, lv, _ in rows if lv == "WARN")
    n_pass = len(rows) - n_fail - n_warn
    print(f"\n  合计：✓ {n_pass} PASS · △ {n_warn} WARN · ✗ {n_fail} FAIL")
    if n_fail:
        print("  ⇒ 有阻断项，按上表逐条处理后重跑本命令。")
    elif n_warn:
        print("  ⇒ 无阻断项；WARN 项按需处理（不影响功能）。")
    else:
        print("  ⇒ 项目状态全绿。")
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
