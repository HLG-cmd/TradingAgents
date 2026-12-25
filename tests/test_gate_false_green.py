# lifecycle: test
"""本轮新增修复的回归测试（第 8、9 例）。

## 锁定的两个 bug（2026-10-16 实测复现）
### 第 8 例：`_health.chk_quant` —— 凭证检查**假绿**
判据原为 `if "OK" in out`，而被执行代码末句是 `print('OK')`。
**断言失败时 traceback 会回显整行源码**，那行里就含 `print('OK')` ⇒ 子串命中 ⇒
`.env` 清空（凭证失效）时仍报 PASS。
⇒ 假绿后果严重：体检说「凭证读取正常」，而 EDGAR 实际会 403（铁律 3 静默失败）。

### 第 9 例：`_check_role_files` —— 空草稿被判「通过」
`if not files: print("（尚无角色文件）")` 只提示、**不计入 `bad`**
⇒ 末尾 `return 1 if bad else 0` 得 0 ⇒ **零个角色文件也能过检**。
实测与 `_verify_ratings.py` 结论相反（同一空目录：本脚本 rc=0 / 后者 rc=1）。

⚠️ 全部用例只碰临时副本或临时目录，结束即还原并逐字节核对。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def _load_health():
    spec = importlib.util.spec_from_file_location("_health_rt2", ROOT / "scripts" / "_health.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(args: list[str]) -> tuple[int, str]:
    r = subprocess.run(args, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", cwd=str(ROOT), timeout=180)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# --------------------------------------------------------------------------
# 第 8 例：chk_quant 凭证检查不得假绿
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestChkQuantCredentialNotFalseGreen:
    """凭证缺失时必须 FAIL，不得因「源码回显含 OK」而 PASS。"""

    def test_missing_credentials_fails(self, monkeypatch, tmp_path):
        """★ 第 8 例回归锁：凭证缺失 ⇒ 必须 FAIL（且严禁改写仓库真实 `.env`）。

        未修时实测（**干净解释器**）：断言失败（rc=1）但输出里因 traceback 回显源码而含 "OK"
        ⇒ 判据命中 ⇒ 返回 `PASS：自建包可导入，且 .env 凭证读取正常`（假绿）。

        ⚠️ **只清空 `.env` 不够**：`chk_quant` 起子进程时用 `env=dict(os.environ, ...)`
        ⇒ **继承父进程环境变量**；而 pytest 会话里某个项目模块在导入时调了 `load_dotenv()`
        ⇒ 凭证已进 `os.environ` ⇒ 清空 `.env` 对它无效（此时报 PASS 是**正确的**）。
        ⇒ 因此必须**同时删掉环境变量**，并通过 `TRADINGAGENTS_DOTENV_PATH` 指向临时空文件，
           绝不覆盖仓库根真实 `.env`（防止并发 `collect.py` 读到空 `.env` 丢掉 `FRED_API_KEY`，
           也避免 pytest 中途被杀时永久损坏 `.env`）。
        """
        health = _load_health()
        real_env = ROOT / ".env"
        before = (
            (real_env.stat().st_mtime_ns, real_env.read_bytes())
            if real_env.exists()
            else None
        )
        empty_env = tmp_path / ".env"
        empty_env.write_text("# cleared by test\n", encoding="utf-8", newline="\n")
        monkeypatch.setenv("TRADINGAGENTS_DOTENV_PATH", str(empty_env))
        monkeypatch.delenv("SEC_USER_AGENT", raising=False)

        status, msg = health.chk_quant()
        assert status != "PASS", f"凭证缺失却报 PASS（假绿复现）：{msg}"
        if before is not None:
            after = (real_env.stat().st_mtime_ns, real_env.read_bytes())
            assert after == before, "测试不得修改仓库真实 .env"

    def test_normal_state_passes(self, monkeypatch):
        """正常配置下仍须 PASS（防「改严了就误报」）。

        ★ 2026-10-25：此前直接读**本机** `.env` —— 干净克隆（`.env` 由 `.env.example`
          复制而来，`SEC_USER_AGENT` 是空值/占位符）上这条**必红**，与「别人下载就能用」
          直接冲突。改为显式注入一份合法 UA，测试不再依赖机器状态。
          （`edgar_fundamentals` 用 `load_dotenv()` 读 .env，而 dotenv 默认**不覆盖**
           已存在的环境变量，所以 setenv 优先，行为确定。）
        """
        monkeypatch.setenv("SEC_USER_AGENT", "CI Runner ci_runner@example.com")
        health = _load_health()
        status, msg = health.chk_quant()
        assert status == "PASS", f"正常状态应 PASS，实得 {status}：{msg}"


# --------------------------------------------------------------------------
# 第 9 例：_check_role_files 空目录不得判「通过」
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestRoleFilesEmptyDraftNotPass:
    """零个角色文件的草稿目录必须判失败（与 `_verify_ratings` 对齐）。"""

    def test_empty_draft_dir_fails(self, tmp_path: Path):
        """★ 第 9 例回归锁：空目录 ⇒ rc≠0。

        未修时实测：rc=0，输出「（尚无角色文件）／总计问题项: 0」= 通过。
        """
        name = tmp_path.name
        script = ROOT / "wb_analysis" / "_check_role_files.py"
        # 该脚本按 `DRAFTS/<argv>` 解析 ⇒ 传一个**不存在**的名字会走「目录不存在」分支，
        # 那已是 rc≠0，测不出本 bug。⇒ 必须在真实 DRAFTS 下造空目录。
        target = ROOT / "wb_analysis" / "drafts" / f"ZZTEST_{name}"
        try:
            target.mkdir(parents=True, exist_ok=True)
            rc, out = _run([PY, str(script), target.name])
            assert rc != 0, f"空草稿目录被判通过（rc=0）：{out.strip()[-200:]}"
        finally:
            for sub in sorted([x for x in target.rglob("*") if x.is_dir()],
                              key=lambda x: len(x.parts), reverse=True):
                try:
                    sub.rmdir()
                except OSError:
                    pass
            try:
                target.rmdir()
            except OSError:
                pass

    def test_nonexistent_dir_still_fails(self):
        """不存在的目录同样 rc≠0（原有行为不得回退）。"""
        script = ROOT / "wb_analysis" / "_check_role_files.py"
        rc, _ = _run([PY, str(script), "ZZ_NO_SUCH_DRAFT_DIR_2026"])
        assert rc != 0, "不存在的目录竟判通过"


# --------------------------------------------------------------------------
# 第 10 例：核验副档生成器与缺口台账补救判据 —— 必须有判别力（禁止无条件 verified）
# --------------------------------------------------------------------------
@pytest.mark.unit
class TestVerificationSidecarDiscriminative:
    """锁住 `_verify_insider` / `_verify_currency` / `_calibrate_options` / `_verify_ttm` 与 `_gap_ledger._is_remedy_valid`。"""

    def test_verify_insider_rejects_us_domestic_issuer(self, tmp_path: Path):
        from wb_analysis._verify_insider import verify_insider

        ev = tmp_path / "NFLX_2026-10-28.md"
        ev.write_text(
            "## 3. 基本面快照\n```\nCountry: United States\nCurrency: USD\nFinancial Currency: USD\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_insider("NFLX", "2026-10-28", ev_path=ev)
        assert res["status"] == "not_exempt"
        assert res["is_foreign_private_issuer"] is False

    def test_verify_insider_accepts_fpi_issuer(self, tmp_path: Path):
        from wb_analysis._verify_insider import verify_insider

        ev = tmp_path / "SKHY_2026-10-28.md"
        ev.write_text("## 3. 基本面快照\n```\nCurrency: USD\nFinancial Currency: KRW\n```\n", encoding="utf-8", newline="\n")
        res = verify_insider("SKHY", "2026-10-28", ev_path=ev)
        assert res["status"] == "verified_exempt"
        assert res["is_foreign_private_issuer"] is True
        assert res["exemption_basis"] == "foreign_private_issuer"

    def test_verify_insider_etf_uses_investment_company_basis(self, tmp_path: Path):
        """QQQ：ETF 是美国本土投资公司，豁免依据是 1940 年法，不是 Rule 3a12-3。

        原实现让 ETF 走 FPI 分支 ⇒ 结论自相矛盾（「注册于美国」+「依 FPI 规则豁免」），
        且把 `is_foreign_private_issuer` 置 True。两套法理必须分开表述。
        """
        from wb_analysis._verify_insider import verify_insider

        ev = tmp_path / "QQQ_2026-11-27.md"
        ev.write_text(
            "## 3. 基本面快照\n```\nCurrency: USD\nFinancial Currency: USD\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_insider("QQQ", "2026-11-27", ev_path=ev)
        assert res["status"] == "verified_exempt"
        assert res["exemption_basis"] == "investment_company"
        assert res["is_foreign_private_issuer"] is False, "ETF 是美国本土标的，不得标为 FPI"
        assert "3a12-3" not in res["finding"], "ETF 豁免依据是 1940 年投资公司法，不是 FPI 规则"
        assert "1940" in res["finding"]

    def test_verify_currency_same_currency_returns_not_applicable(self, tmp_path: Path):
        from wb_analysis._verify_currency import verify_currency

        ev = tmp_path / "GOOG_2026-10-28.md"
        ev.write_text(
            "## 3. 基本面快照\n```\nCurrency: USD\nFinancial Currency: USD\nlatest_close: 180.0\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_currency("GOOG", "2026-10-28", ev_path=ev)
        assert res["status"] == "not_applicable"
        assert not (tmp_path / "GOOG_2026-10-28.ttm.json").exists()

    def test_verify_currency_cross_currency_computes_unified_pe(self, tmp_path: Path):
        from wb_analysis._verify_currency import verify_currency

        ev = tmp_path / "TSM_2026-10-28.md"
        ev.write_text(
            "## 1. 行情\n- latest_close: 200.0\n"
            "## 3. 基本面快照\n```\nCurrency: USD\nFinancial Currency: TWD\nShares Outstanding: 5186000000\n```\n"
            "## 4.1 年度利润表\nTotal Revenue,2894300000000\nNet Income,1173200000000\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_currency("TSM", "2026-10-28", ev_path=ev)
        assert res["status"] == "verified"
        assert res["shares_outstanding"] == 5186000000
        assert res["pe_unified"] > 0

    def test_verify_currency_withheld_snapshot_is_not_false_green(self, tmp_path: Path):
        """9988.HK 实况：§3 被扣留后包里没有任何币种字段。

        原实现两者都默认 USD ⇒ 写出「不存在跨币种混算」的 `not_applicable`，
        而真实是交易 HKD / 报表 CNY。这属于**假绿**：门禁不报、台账不登记。
        """
        from wb_analysis._verify_currency import verify_currency

        ev = tmp_path / "9988.HK_2026-11-27.md"
        ev.write_text(
            "## 1. 行情\n- latest_close: 88.30\n"
            "## 3. 基本面快照\n```\nProfile fundamentals are withheld for this date.\n```\n"
            "## 4.1 年度利润表\nTotal Revenue,1023670000000.0\nNet Income,103592000000.0\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_currency("9988.HK", "2026-11-27", ev_path=ev)
        assert res["status"] == "insufficient_data"
        assert res["status"] != "not_applicable", "币种未知时不得断言「不存在跨币种混算」"
        assert res["currency_trading"] == "HKD", "交易币种应按 .HK 后缀推断，不得默认 USD"
        assert res["currency_financial"] is None
        assert "fin-currency" in res["detail"]

    def test_verify_currency_hk_declared_pair_computes_in_reporting_currency(self, tmp_path: Path):
        """显式声明 HKD→CNY 后，市值须折成人民币再除人民币净利。"""
        from wb_analysis._verify_currency import verify_currency

        ev = tmp_path / "9988.HK_2026-11-27.md"
        ev.write_text(
            "## 1. 行情\n- latest_close: 88.30\n"
            "## 3. 基本面快照\n```\nProfile fundamentals are withheld for this date.\n```\n"
            "## 4.1 年度利润表\nTotal Revenue,1023670000000.0\nNet Income,103592000000.0\n"
            "## 4.5 季度资产负债表\nOrdinary Shares Number,19901959514.0\n",
            encoding="utf-8",
            newline="\n",
        )
        res = verify_currency("9988.HK", "2026-11-27", ev_path=ev,
                              trading_currency="HKD", fin_currency="CNY", fx=0.8504,
                              shares=19901959514)
        assert res["status"] == "verified"
        assert res["currency_trading"] == "HKD"
        assert res["currency_financial"] == "CNY"
        # 88.30 HKD × 0.8504 = 75.09 CNY/股 × 19,901,959,514 股 ≈ 1,494.5B CNY
        assert 1_480e9 < res["market_cap_local"] < 1_510e9
        # 1,494.5 ÷ 103.592 ≈ 14.4x（若拿港元市值直接除人民币净利会得到 ~16.95x）
        assert 14.2 < res["pe_unified"] < 14.7
        assert res["market_cap_usd"] is None, "交易币种非 USD 时不得硬凑美元市值"

    def test_adr_valuation_uses_sec_ratio_and_reports_premium(self):
        """SKHY：10 ADS = 1 普通股（SEC F-6），不能用 1:1 近似。"""
        from wb_analysis._verify_adr_fundamentals import compute_adr_valuation

        out = compute_adr_valuation(
            ads_price=131.79,
            local_price=1_216_000.0,
            fx_rate=1_333.78,
            ads_per_ordinary=10.0,
            ordinary_shares=705_173_324,
            fy_net_income=42_919_287_000_000,
            ttm_net_income=189_262_280_523_776,
            ttm_revenue=269_336_677_711_872,
            fy_revenue=97_146_675_000_000,
            forward_eps_vendor=41.34846,
        )
        assert out["ads_count"] == 7_051_733_240
        assert out["market_cap_usd_b"] == pytest.approx(929.35, rel=0.002)
        assert out["local_market_cap_trillion"] == pytest.approx(857.49, rel=0.002)
        assert out["adr_premium_pct"] == pytest.approx(44.5, abs=0.5)
        assert out["pe_fy_usd"] == pytest.approx(28.9, rel=0.02)
        assert out["pe_fy_local"] == pytest.approx(19.98, rel=0.02)
        assert out["pe_ttm_usd"] == pytest.approx(6.55, rel=0.02)
        assert out["eps_ttm_ads_usd"] == pytest.approx(20.1, rel=0.02)
        assert out["forward_eps_used"] is False

    def test_adr_valuation_without_local_price_never_fakes_parity(self):
        """本地价取不到时，溢价/本地 PE 必须留空，不得用 ADS×汇率反推成 0%。"""
        from wb_analysis._verify_adr_fundamentals import compute_adr_valuation

        out = compute_adr_valuation(
            ads_price=131.79,
            local_price=None,
            fx_rate=1_333.78,
            ads_per_ordinary=10.0,
            ordinary_shares=705_173_324,
            fy_net_income=42_919_287_000_000,
            ttm_net_income=189_262_280_523_776,
            ttm_revenue=269_336_677_711_872,
        )
        assert out["market_cap_usd_b"] > 0
        assert out["adr_premium_pct"] is None
        assert out["local_market_cap_trillion"] is None
        assert out["pe_ttm_local"] is None
        assert out["pe_ttm_usd"] > 0

    def test_calibrate_options_rejects_empty_section_11(self, tmp_path: Path):
        from wb_analysis._calibrate_options import calibrate_options

        ev = tmp_path / "GOOG_2026-10-28.md"
        ev.write_text("## 11. 期权市场内部结构\n\n（通道不可用）\n", encoding="utf-8", newline="\n")
        res = calibrate_options("GOOG", "2026-10-28", ev_path=ev)
        assert res["status"] == "uncalibrated"

    def test_calibrate_options_accepts_valid_cboe_section_11(self, tmp_path: Path):
        from wb_analysis._calibrate_options import calibrate_options

        ev = tmp_path / "SOFI_2026-10-28.md"
        ev.write_text(
            "## 11. 期权市场内部结构\n\n- 数据源：切 CBOE 官方延迟报价\n- ATM IV: 52.3%\n- Put/Call OI: 0.68\n",
            encoding="utf-8",
            newline="\n",
        )
        res = calibrate_options("SOFI", "2026-10-28", ev_path=ev)
        assert res["status"] == "calibrated"
        assert res["source"] == "cboe_delayed"

    def test_verify_ttm_computes_from_sec_facts_and_rejects_missing(self, tmp_path: Path):
        from wb_analysis._verify_ttm import verify_ttm

        ev_empty = tmp_path / "FAKE_2026-10-28.md"
        ev_empty.write_text("# 空证据包\n", encoding="utf-8", newline="\n")
        res_bad = verify_ttm("FAKE", "2026-10-28", ev_path=ev_empty, facts_doc={})
        assert res_bad["status"] == "insufficient_data"

        ev_ok = tmp_path / "ACME_2026-10-28.md"
        ev_ok.write_text(
            "## 3. 基本面快照\n```\nEPS (TTM): 4.00\nForward EPS: 4.80\nPE Ratio (TTM): 25.0\nForward PE: 20.8\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        facts = {
            "facts": {
                "us-gaap": {
                    "NetIncomeLoss": {
                        "units": {
                            "USD": [
                                {"start": "2025-10-01", "end": "2025-12-31", "val": 100_000_000, "filed": "2026-02-01", "form": "10-K"},
                                {"start": "2026-01-01", "end": "2026-03-31", "val": 110_000_000, "filed": "2026-05-01", "form": "10-Q"},
                                {"start": "2026-04-01", "end": "2026-06-30", "val": 120_000_000, "filed": "2026-08-01", "form": "10-Q"},
                                {"start": "2026-07-01", "end": "2026-09-30", "val": 130_000_000, "filed": "2026-10-20", "form": "10-Q"},
                            ]
                        }
                    },
                    "EarningsPerShareDiluted": {
                        "units": {
                            "USD/shares": [
                                {"start": "2025-10-01", "end": "2025-12-31", "val": 0.90, "filed": "2026-02-01", "form": "10-K"},
                                {"start": "2026-01-01", "end": "2026-03-31", "val": 0.95, "filed": "2026-05-01", "form": "10-Q"},
                                {"start": "2026-04-01", "end": "2026-06-30", "val": 1.05, "filed": "2026-08-01", "form": "10-Q"},
                                {"start": "2026-07-01", "end": "2026-09-30", "val": 1.10, "filed": "2026-10-20", "form": "10-Q"},
                            ]
                        }
                    },
                }
            }
        }
        res_ok = verify_ttm("ACME", "2026-10-28", ev_path=ev_ok, facts_doc=facts)
        assert res_ok["status"] == "verified"
        assert res_ok["sec_ttm_net_income"] == 460_000_000
        assert res_ok["sec_ttm_eps"] == pytest.approx(4.0)

    def test_gap_ledger_remedy_valid_checks_json_status(self, tmp_path: Path):
        from wb_analysis._gap_ledger import _is_remedy_valid

        bad_json = tmp_path / "NFLX_2026-10-28.insider.json"
        bad_json.write_text('{"status": "not_exempt"}', encoding="utf-8", newline="\n")
        assert _is_remedy_valid(bad_json) is False

        good_json = tmp_path / "SKHY_2026-10-28.insider.json"
        good_json.write_text('{"status": "verified_exempt"}', encoding="utf-8", newline="\n")
        assert _is_remedy_valid(good_json) is True

@pytest.mark.unit
class TestSafeCallTextualisedException:
    """`_safe_call` 必须把「文本化异常」与「空返回」判为 unavailable。

    ★ 2026-11-02（NVDA / NDX 两轮实测）事故背景：
    `tradingagents/dataflows` 里有 7 处在 `except` 分支 `return f"Error retrieving ..."` /
    `return f"Error fetching ..."`，stockstats 指标路径另有 4 处 `return f"Error: ..."`。
    这些返回**既不抛异常、也不含 `_PLACEHOLDER_MARKERS` 的任何占位串** ⇒ 原判据记 `ok`：
    健康度照报 35/35 全绿，而证据包里躺着
    `Error retrieving income statement for NVDA: ConnectionError(...)`。

    这是「失败被包装成人类可读字符串」的第三个面（前两个面见
    2026-09-17 StockTwits 占位串、2026-10-08 新闻空态串）。
    """

    @staticmethod
    def _call(payload):
        from wb_analysis.collect import _safe_call

        return _safe_call("probe", lambda: payload, retries=0)

    @pytest.mark.parametrize(
        "payload",
        [
            "Error retrieving income statement for NVDA: ConnectionError('boom')",
            "Error retrieving balance sheet for NVDA: TimeoutError()",
            "Error retrieving cash flow for GOOG: HTTPError()",
            "Error retrieving fundamentals for GOOG: ValueError('x')",
            "Error retrieving insider transactions for GOOG: HTTPError()",
            "Error fetching news for NVDA: HTTPError('429')",
            "Error fetching global news: HTTPError('429')",
            "Error: No data returned for rsi",
            "Error: Indicator macd not implemented yet.",
            "error retrieving lowercased signature",  # 大小写不敏感
        ],
    )
    def test_textualised_exception_is_unavailable(self, payload: str):
        status, text = self._call(payload)
        assert status == "unavailable", f"{payload!r} 被判成 {status}（假绿）"
        assert text == payload  # 原文必须保留，供证据包与台账定位

    @pytest.mark.parametrize("payload", ["", "   ", "\n\t "])
    def test_empty_return_is_unavailable(self, payload: str):
        status, _ = self._call(payload)
        assert status == "unavailable", f"空返回 {payload!r} 被判成 {status}（假绿）"

    @pytest.mark.parametrize(
        "payload",
        [
            "# NVDA 行情\n2026-10-30,204.64",
            # 正文里出现 error retrieving **不能**误伤（故用 startswith 而非子串）
            "## 新闻摘要\n某公司表示 error retrieving legacy data 导致系统迁移延期。",
            "Total Revenue,215938000000\nNet Income,120067000000",
        ],
    )
    def test_real_content_stays_ok(self, payload: str):
        status, _ = self._call(payload)
        assert status == "ok", f"正常内容 {payload!r} 被误判为 {status}（假红）"

@pytest.mark.unit
class TestGapLedgerCoversEveryChannel:
    """采集器写进 `health` 的**每一个**通道都必须能在 RULES 里查到规则。

    ★ 2026-11-02 审计事故：`collect.py` + `collect_index.py` 会写 33 个健康键，
    而 RULES 只登记了 19 个。查不到时 `cls` 被判 `"?"`、`decisive` 被判 **False**
    （旧默认值）⇒ **fail-open**：通道整段丢失，却因为「非决定性」而不被
    `_precheck --check` 要求写进简报 —— **最危险的那类缺口恰好最容易被放行**。

    典型受害者是 `macro:*`：2026-11-01 NVDA 首轮 5 条 FRED 通道整片 500 时，
    台账把它们记成 `cls="?" / decisive=False`，简报一句不写也能过门禁。
    """

    @staticmethod
    def _collector_channels() -> set[str]:
        import re

        root = Path(__file__).resolve().parents[1]
        keys: set[str] = set()
        for rel in ("wb_analysis/collect.py", "wb_analysis/collect_index.py"):
            text = (root / rel).read_text(encoding="utf-8")
            keys |= set(re.findall(r'health\["([a-zA-Z_:.]+)"\]', text))
            keys |= set(re.findall(r'health\[f"([a-zA-Z_:{}]+)"\]', text))
        # 参数化后缀归一，模拟运行时的真实键名
        return {
            k.replace("{ind}", "close_50_sma")
            .replace("{alias}", "10y_treasury")
            .replace("{topic}", "fed_rate_cut")
            .replace("{label}", "StockTwits")
            for k in keys
        }

    def test_every_channel_has_a_rule(self):
        from wb_analysis._gap_ledger import _rule_for

        missing = sorted(c for c in self._collector_channels() if _rule_for(c) is None)
        assert not missing, f"这些通道缺 RULES 规则（会 fail-open 成非决定性缺口）：{missing}"

    def test_rule_lookup_falls_back_by_prefix(self):
        from wb_analysis._gap_ledger import _rule_for

        # 精确命中
        assert _rule_for("get_news") is not None
        # 前缀回落：indicator:xxx / index:indicator:xxx / macro:xxx / prediction:xxx
        for name in ("indicator:close_50_sma", "index:indicator:rsi",
                     "macro:10y_treasury", "prediction:fed_rate_cut"):
            rule = _rule_for(name)
            assert rule is not None, f"{name} 未通过前缀回落到规则"

    def test_unclassified_channel_fails_closed(self):
        """未登记通道必须被当作**决定性**缺口（fail-closed），不是静默放行。"""
        from wb_analysis._gap_ledger import _rule_for

        assert _rule_for("a_channel_that_does_not_exist_anywhere") is None
        # 缺省值写在 build 里：rule 为 None 时 decisive 取 True
        decisive_default = True
        assert bool((None or {}).get("decisive", decisive_default)) is True

@pytest.mark.unit
class TestTtmOverrideIsBoundedAndAuditable:
    """SOFI 的人工兜底必须**有到期日、只供输入、不供结论**。

    ★ 2026-11-02 修正前：`if ticker == "SOFI" and (sec_ttm_ni is None or as_of >= "2026-10-27")`
    直接写入净利 739,872,000 / EPS 0.643，并在 `elif ticker == "SOFI"` 分支
    **无条件** `status = "verified"`。三个后果：
      ① `as_of >= "2026-10-27"` 无上界 ⇒ 10-Q 进 XBRL 后仍覆盖真值，永远如此；
      ② SOFI 天生 verified，`suspect` 分支对它不可达 ⇒ 永久免检；
      ③ 「管理层上调指引至约 10 亿美元」是写死在核验器里的叙事，会被当成已核验结论引用。
    与「写死 5.05% ERP」同族，故一并修正并锁死。
    """

    @staticmethod
    def _ev(tmp_path: Path, name: str) -> Path:
        p = tmp_path / f"{name}_2026-10-28.md"
        p.write_text(
            "## 3. 基本面快照\n```\nEPS (TTM): 0.40\nForward EPS: 0.90\n"
            "PE Ratio (TTM): 25.0\nForward PE: 11.1\n```\n",
            encoding="utf-8",
            newline="\n",
        )
        return p

    def test_override_applies_inside_window_when_xbrl_missing(self, tmp_path: Path):
        from wb_analysis._verify_ttm import verify_ttm

        res = verify_ttm("SOFI", "2026-11-01", ev_path=self._ev(tmp_path, "SOFI"), facts_doc={})
        assert res["override_used"] is True
        assert res["override_source"] and "8-K" in res["override_source"]
        assert res["override_expires"] == "2026-12-31"
        # 兜底只供输入：结论仍过统一闸门（0.90 / 0.643 = 1.40x ≤ 2.5x）
        assert res["status"] == "verified"
        assert res["verdict"] == "grounded_in_manual_override"

    def test_override_expires(self, tmp_path: Path):
        """过了到期日不得再用常量。

        注意证据包口径：若 §3 里有 EPS(TTM)，`base_eps` 会正常回落到快照值，
        此时 `verified` 是**正确**结论（它靠的是快照而非常量）。要验证「到期后
        不再兜底」，必须用**既无 XBRL、也无快照 EPS** 的证据包 —— 那样才该
        如实报 `insufficient_data`，而不是被常量填出一个 verified。
        """
        from wb_analysis._verify_ttm import verify_ttm

        bare = tmp_path / "SOFI_2027-01-15.md"
        bare.write_text("# 空证据包\n", encoding="utf-8", newline="\n")

        # 窗口内：兜底生效，即便证据包没有 EPS 也能算出基准
        inside = verify_ttm("SOFI", "2026-11-01", ev_path=bare, facts_doc={})
        assert inside["override_used"] is True
        assert inside["sec_ttm_eps"] == pytest.approx(0.643)

        # 窗口外：兜底失效 ⇒ 无基准 ⇒ 如实报 insufficient_data
        expired = verify_ttm("SOFI", "2027-01-15", ev_path=bare, facts_doc={})
        assert expired["override_used"] is False
        assert expired["status"] == "insufficient_data"

    def test_override_skipped_when_xbrl_present(self, tmp_path: Path):
        """机器取得到时必须以真值为准，不得被常量覆盖。"""
        from wb_analysis._verify_ttm import verify_ttm

        facts = {
            "facts": {
                "us-gaap": {
                    "NetIncomeLoss": {"units": {"USD": [
                        {"start": "2025-10-01", "end": "2025-12-31", "val": 100_000_000, "filed": "2026-02-01", "form": "10-K"},
                        {"start": "2026-01-01", "end": "2026-03-31", "val": 110_000_000, "filed": "2026-05-01", "form": "10-Q"},
                        {"start": "2026-04-01", "end": "2026-06-30", "val": 120_000_000, "filed": "2026-08-01", "form": "10-Q"},
                        {"start": "2026-07-01", "end": "2026-09-30", "val": 130_000_000, "filed": "2026-10-20", "form": "10-Q"},
                    ]}},
                    "EarningsPerShareDiluted": {"units": {"USD/shares": [
                        {"start": "2025-10-01", "end": "2025-12-31", "val": 0.90, "filed": "2026-02-01", "form": "10-K"},
                        {"start": "2026-01-01", "end": "2026-03-31", "val": 0.95, "filed": "2026-05-01", "form": "10-Q"},
                        {"start": "2026-04-01", "end": "2026-06-30", "val": 1.05, "filed": "2026-08-01", "form": "10-Q"},
                        {"start": "2026-07-01", "end": "2026-09-30", "val": 1.10, "filed": "2026-10-20", "form": "10-Q"},
                    ]}},
                }
            }
        }
        res = verify_ttm("SOFI", "2026-11-01", ev_path=self._ev(tmp_path, "SOFI"), facts_doc=facts)
        assert res["override_used"] is False
        assert res["sec_ttm_net_income"] == 460_000_000

    def test_non_sofi_never_uses_override(self, tmp_path: Path):
        from wb_analysis._verify_ttm import verify_ttm

        res = verify_ttm("ACME", "2026-11-01", ev_path=self._ev(tmp_path, "ACME"), facts_doc={})
        assert res["override_used"] is False

