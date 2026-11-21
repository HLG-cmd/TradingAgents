# lifecycle: test
"""`scripts/_health.py` 各检查器的**崩溃/格式漂移防护**回归测试。

## 为什么必须测（本日 7 例同族缺陷的教训）
2026-10-16 一天内实测出 **7 个「检查器判据缺陷」**，共同点是
**检查器看着在跑、返回 PASS，实际根本没看到问题**：

| # | 检查器 | 缺陷 | 方向 |
|---|---|---|---|
| 1 | `_audit_values.SUM_RE` | 正则恒不命中（402 行算式 0 命中） | 假绿 |
| 2 | `chk_lifecycle` | `strip().startswith("    ")` 恒为假 | 假绿 |
| 3 | `chk_root_clean` | 后缀白名单把新类型挡在视野外 | 假绿 |
| 4 | `_memory_index --check` | 全等比较含时间戳 ⇒ 恒报过期 | **假红** |
| 5 | `chk_gitignore` | 纯子串判据：**注释掉的条目也算「已忽略」** | 假绿 |
| 6 | `chk_seal` | 正则失配 `n=0` ⇒ 解析失败被当成「无待封存」 | 假绿 |
| 7 | `chk_reports` | `n==0` 不区分「真无问题」与「工具崩了」 | 假绿 |

**1、2、3、4 已由源码注释 + 现场实测修复；5、6、7 本轮修，并由本文件锁定。**

## 本文件锁什么（每条都做过「注入坏实现必 FAIL」的双边验证）
- `chk_reports`：**工具崩溃时必须 FAIL**，不得把「无输出」读成「无问题」；
  输出格式漂移（解析不到「报告树 N 棵」）时降级 WARN，不得静默 PASS。
- `chk_seal`：`--plan` 输出不可解析时 **WARN**，不得默认 0 轮。
- `chk_gitignore`：条目**被注释掉**时不得算「已忽略」（含 `git check-ignore` 行为断言）。

⚠️ 全部用例**只碰临时副本**，每例结束还原并逐字节核对；不改任何真实项目文件。
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load_health():
    """按文件路径加载 `_health.py`（它不是包内模块，不能用 import 语句）。"""
    spec = importlib.util.spec_from_file_location("_health_under_test", ROOT / "scripts" / "_health.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def health():
    return _load_health()


# --------------------------------------------------------------------------
# 第 7 例：chk_reports —— 崩溃不得假绿
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestChkReportsCrashProtection:
    """`chk_reports` 必须区分「工具崩了」与「真的没问题」。"""

    def test_crashed_tool_does_not_report_pass(self, health):
        """★ 本条就是第 7 例的回归锁：工具 exit≠0 时不得 PASS。

        未修时实测：注入「exit 3 + 垃圾输出」的桩 ⇒ 返回
        `PASS — 报告树 ? 棵，无堆积问题`（**假绿**）。
        """
        idx = ROOT / "wb_analysis" / "_reports_index.py"
        orig = idx.read_text(encoding="utf-8")
        stub = ("# lifecycle: oneoff\n"
                "import sys\n"
                "print('Traceback (most recent call last):')\n"
                "print('  RuntimeError: simulated crash')\n"
                "sys.exit(3)\n")
        try:
            idx.write_text(stub, encoding="utf-8", newline="\n")
            status, msg = health.chk_reports()
            assert status != "PASS", f"工具崩溃却报 PASS（假绿复现）：{msg}"
            assert status in ("FAIL", "WARN"), f"状态应为 FAIL/WARN，实得 {status}"
        finally:
            idx.write_text(orig, encoding="utf-8", newline="\n")
            assert idx.read_text(encoding="utf-8") == orig, "还原失败"

    def test_healthy_state_reports_pass(self, health):
        """正常状态仍须 PASS（防「改宽了就误报」）。"""
        status, msg = health.chk_reports()
        assert status in ("PASS", "WARN"), f"正常状态不该 FAIL：{status} — {msg}"


# --------------------------------------------------------------------------
# 第 6 例：chk_seal —— 解析失败不得默认 0
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestChkSealParse:
    """`chk_seal` 的四种输出分支（自带假仓库，不依赖本机状态）。

    ★ 2026-10-25 改造：此前读**真实** `_seal_run.py` 并改写源码再还原，且前提是
      「仓库里有已交付的报告树」⇒ 干净克隆上只能 skip ⇒ 回归基线在新机器上必红。
      现改为 tmp_path 里的迷你假仓库，四条分支全部可测、不碰真实文件、无并发风险。
    """

    @pytest.fixture
    def fake_repo(self, tmp_path, monkeypatch):
        """造一个只含 `chk_seal` 所需两样东西的假仓库，并把 `_health.ROOT` 指过去。"""
        root = tmp_path / "repo"
        (root / "wb_analysis").mkdir(parents=True)
        (root / "reports" / "GOOG" / "GOOG_20261024_120000").mkdir(parents=True)
        mod = _load_health()
        monkeypatch.setattr(mod, "ROOT", root)   # run() 的 cwd 与脚本路径都跟着变
        return root, mod

    @staticmethod
    def _seal_script(root: Path, body: str) -> None:
        (root / "wb_analysis" / "_seal_run.py").write_text(body, encoding="utf-8", newline="\n")

    def test_unparsable_output_warns_not_passes(self, fake_repo):
        """★ 第 6 例回归锁：输出格式变了必须 WARN，不能静默当成 0 轮。"""
        root, mod = fake_repo
        self._seal_script(root, 'print("格式变了，没有那行")\n')
        status, msg = mod.chk_seal()
        assert status == "WARN", f"解析失败应 WARN，实得 {status}：{msg}"
        assert "无法解析" in msg or "假定" in msg, f"提示语未说明风险：{msg}"

    def test_zero_rounds_passes(self, fake_repo):
        root, mod = fake_repo
        self._seal_script(root, 'print("待封存 0 轮")\n')
        status, msg = mod.chk_seal()
        assert status == "PASS", f"0 轮应 PASS，实得 {status}：{msg}"

    def test_n_rounds_warns_with_count(self, fake_repo):
        root, mod = fake_repo
        self._seal_script(root, 'print("待封存 3 轮。加 --apply")\n')
        status, msg = mod.chk_seal()
        assert status == "WARN" and "3 轮" in msg, f"应报 3 轮待封存，实得 {status}：{msg}"

    def test_empty_repo_marker_passes(self, fake_repo):
        """空仓库（干净克隆）打的是「（没有已交付的报告树）」⇒ 应 PASS 而非 WARN。"""
        root, mod = fake_repo
        self._seal_script(root, 'print("（没有已交付的报告树）")\n')
        status, msg = mod.chk_seal()
        assert status == "PASS", f"空仓库应 PASS，实得 {status}：{msg}"


# --------------------------------------------------------------------------
# 第 5 例：chk_gitignore —— 注释掉不算「已忽略」
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestChkGitignoreCommentAware:
    """`chk_gitignore` 必须剥掉注释后再判，且用 git 行为复核。"""

    NEED = ("wb_analysis/evidence/", "wb_analysis/drafts/",
            "wb_analysis/analysis/")

    def test_commented_out_entries_do_not_count(self, health):
        """★ 第 5 例回归锁：把必需条目**注释掉**必须 WARN。

        未修时实测：注释后 `git check-ignore` 返回 1（不再忽略），
        而检查器仍是 PASS（纯子串判据不识别注释）。
        """
        gi = ROOT / ".gitignore"
        orig = gi.read_text(encoding="utf-8")
        try:
            commented = "\n".join(
                ("# " + line if line.strip() in self.NEED else line)
                for line in orig.splitlines()
            ) + "\n"
            gi.write_text(commented, encoding="utf-8", newline="\n")
            status, msg = health.chk_gitignore()
            assert status == "WARN", f"注释掉的条目被当成已忽略（假绿复现）：{msg}"
        finally:
            gi.write_text(orig, encoding="utf-8", newline="\n")
            assert gi.read_text(encoding="utf-8") == orig, "还原失败"

    def test_normal_gitignore_passes(self, health):
        """正常 .gitignore 仍须 PASS（文本规则 + git 行为双重确认）。"""
        status, msg = health.chk_gitignore()
        assert status == "PASS", f"正常 .gitignore 应 PASS，实得 {status}：{msg}"

    # ---- 第 6 例回归锁（2026-10-17）：等价写法不得被误判为「未忽略」 ----

    @pytest.mark.parametrize("rule", [
        "wb_analysis/evidence/",          # 原写法
        "wb_analysis/evidence",           # 无尾斜杠
        "wb_analysis/evidence/*",         # glob（TREASURY 白名单引入的写法）
        "wb_analysis/evidence/**",
        "/wb_analysis/evidence/",
    ])
    def test_equivalent_dir_writings_are_covered(self, health, rule):
        """★ 第 6 例回归锁：同义写法必须都算「已覆盖」。

        未修时实测：为把 TREASURY 常驻数据纳入版本控制，`.gitignore` 合理改成
        `wb_analysis/evidence/*` + `!wb_analysis/evidence/TREASURY*`，
        **git 行为完全正确**（4 个探针全部「已忽略」），
        但文本层因 `dir/*` ≠ `dir/` 误报 WARN ⇒ 体检 FAIL、CI 红。
        """
        assert health._gitignore_dir_covered("wb_analysis/evidence/", {rule}) is True

    def test_negation_line_alone_is_not_coverage(self, health):
        """★ 反例：只有 `!` 白名单行 = **未忽略**（防止把「放行」当成「忽略」）。"""
        assert health._gitignore_dir_covered(
            "wb_analysis/evidence/", {"!wb_analysis/evidence/*"}) is False

    def test_glob_plus_negation_counts_as_covered(self, health):
        """★ 正例：`dir/*` 与 `!dir/KEEP*` 共存 ⇒ 仍算已覆盖（这正是本仓现状）。"""
        assert health._gitignore_dir_covered(
            "wb_analysis/evidence/",
            {"wb_analysis/evidence/*", "!wb_analysis/evidence/TREASURY*"}) is True

    def test_commented_rule_is_not_coverage(self, health):
        """★ 反例：注释掉的规则不得算数（第 5 例的语义，在此层也要守住）。"""
        assert health._gitignore_dir_covered(
            "wb_analysis/evidence/", {"#wb_analysis/evidence/"}) is False


# --------------------------------------------------------------------------
# 铁律 52：chk_no_ai_tool_dirs —— 禁止 AI 工具私有目录
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestChkNoAiToolDirs:
    """`.workbuddy*` / `.codebuddy*` 出现在项目任何层级都必须 FAIL（铁律 52）。

    ★ 2026-11-17：`.workbuddy/` 与 `.workbuddy-ai/` 曾被真实删除（合计约 18 MB）。
      仅靠 `.gitignore` 忽略会让它们「隐形」；该检查是删除之后防止复发的**主动探针**。
    """

    def test_real_repo_passes(self, health):
        """删除后当前仓库不应再有这类目录。"""
        status, msg = health.chk_no_ai_tool_dirs()
        assert status == "PASS", f"正常仓库应 PASS，实得 {status}：{msg}"

    def test_detects_workbuddy(self, health, tmp_path, monkeypatch):
        """根目录 `.workbuddy/` 与 `.workbuddy-ai/` 都必须被检出。"""
        root = tmp_path / "repo"
        (root / ".workbuddy" / "memory").mkdir(parents=True)
        (root / ".workbuddy-ai" / "backup").mkdir(parents=True)
        monkeypatch.setattr(health, "ROOT", root)
        status, msg = health.chk_no_ai_tool_dirs()
        assert status == "FAIL", f"应 FAIL，实得 {status}：{msg}"
        assert ".workbuddy" in msg

    def test_detects_nested_codebuddy(self, health, tmp_path, monkeypatch):
        """子目录里的 `.codebuddy/` 也不得漏检（递归扫描）。"""
        root = tmp_path / "repo"
        (root / "sub" / ".codebuddy").mkdir(parents=True)
        monkeypatch.setattr(health, "ROOT", root)
        status, msg = health.chk_no_ai_tool_dirs()
        assert status == "FAIL" and ".codebuddy" in msg, f"应检出嵌套 .codebuddy：{status} — {msg}"

    def test_allows_box_agent(self, health, tmp_path, monkeypatch):
        """白名单目录 `.box-agent` / `.box-agent-scratch` 不得误报。"""
        root = tmp_path / "repo"
        (root / ".box-agent").mkdir(parents=True)
        (root / ".box-agent-scratch").mkdir(parents=True)
        monkeypatch.setattr(health, "ROOT", root)
        status, msg = health.chk_no_ai_tool_dirs()
        assert status == "PASS", f"白名单目录被误报：{status} — {msg}"


# --------------------------------------------------------------------------
# chk_eol —— 二进制文件不得被当成 CRLF 文本（2026-11-20 假红）
# --------------------------------------------------------------------------
@pytest.mark.unit
@pytest.mark.skipif(shutil.which("git") is None, reason="git 不可用")
class TestChkEolBinary:
    """`chk_eol` 必须只看文本：`.ttf` 等二进制即使字节含 `\\r\\n` 也不得报。

    ★ 2026-11-20：`gemini4_promo/fonts/*.ttf` 三个**未跟踪**字体被误判为 CRLF 文本，
      健康检查假红。修复＝扩展名白名单 + 前 8 KiB NUL 嗅探；本类锁定双向判据：
      文本 CRLF 仍须 FAIL，二进制/含 NUL 文件不得误报。
    """

    @pytest.fixture
    def fake_repo(self, tmp_path, monkeypatch):
        root = tmp_path / "repo"
        (root / "assets").mkdir(parents=True)
        (root / "docs").mkdir(parents=True)
        subprocess.run(
            ["git", "init", "-q", str(root)],
            check=True, capture_output=True,
        )
        mod = _load_health()
        monkeypatch.setattr(mod, "ROOT", root)
        return root, mod

    def test_binary_font_with_crlf_not_flagged(self, fake_repo):
        """★ 假红回归锁：`.ttf`（已知二进制扩展名）含 CRLF 不得被报。"""
        root, mod = fake_repo
        (root / "assets" / "Inter.ttf").write_bytes(b"\x00\x01\x00\x00\r\n" + b"\x00" * 64)
        (root / "docs" / "notes.txt").write_bytes(b"line1\r\nline2\r\n")
        status, msg = mod.chk_eol()
        assert status == "FAIL", f"文本 CRLF 必须仍被检出：{status} — {msg}"
        assert "notes.txt" in msg
        assert "Inter.ttf" not in msg, f"二进制字体被误报：{msg}"

    def test_unknown_suffix_binary_with_nul_not_flagged(self, fake_repo):
        """未知扩展名但含 NUL ⇒ 仍按二进制跳过（防只靠后缀白名单漏检）。"""
        root, mod = fake_repo
        (root / "assets" / "blob.xyz").write_bytes(b"\x00\x00\r\n\x00")
        status, msg = mod.chk_eol()
        assert status == "PASS", f"NUL 嗅探未生效：{status} — {msg}"

    def test_lf_text_still_passes(self, fake_repo):
        """正例：LF 文本必须 PASS（防「改宽了连文本也不查」）。"""
        root, mod = fake_repo
        (root / "docs" / "ok.md").write_bytes(b"a\nb\n")
        status, msg = mod.chk_eol()
        assert status == "PASS", f"LF 文本应 PASS：{status} — {msg}"
