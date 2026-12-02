"""`_derive_ndx.derive()` 基准输出回归测试 —— 拆分前的安全网。

## 为什么用「基准输出」而不是单元测试

`derive()` 约 280 行，是**边算边打印**的报告生成器：七个节（A~G）之间有真实数据依赖
（E 节算出的 `ey / dgs10` 会喂给后面 ERP 分位），且至少 5 处带日期的踩坑修复
（2026-09-17 分位口径 / 09-23 缓存搬家 / 10-16 前十权重取消硬编码 / 10-22 跨资产 /
10-31 MACD 看最新值、NQ 只能算 NDX）都绑定在具体执行位置上。

对这类代码，先拆结构再补测试是本末倒置 —— 拆的过程本身就可能把防护挪位。
本测试**零改动**地把当前全部输出钉住：无论将来是否拆分，只要输出变了就红。

## 夹具为什么必须进版本库

`reports/` 在 `.gitignore` 里，干净克隆拿不到封存包；若测试运行时从 zip 动态抽取，
新机器上会直接失败。故把证据包与 ERP 缓存快照固化在 `tests/fixtures/derive_ndx_baseline/`。

## ERP 缓存为什么必须锁快照

`_cache/erp_history_sp500.json` 会随每月 `--append` 增长，而 ERP 分位是按全部历史算的。
若测试读项目真实缓存，基准会在某个月份**无征兆变红**。故夹具里存一份定版快照，
并通过 `test_missing_erp_cache_returns_1` 证明它确实只读快照、不碰项目缓存。
"""
from __future__ import annotations

import difflib
import json
import shutil
from pathlib import Path

import pytest

from wb_analysis._derive_ndx import derive

FIXTURES = Path(__file__).parent / "fixtures" / "derive_ndx_baseline"
EV_MD = "NDX_2026-11-09.md"
EV_JSON = "NDX_2026-11-09.json"
ERP = "erp_history_sp500.json"
GOLDEN = FIXTURES / "expected_stdout.txt"


@pytest.fixture()
def evidence_tree(tmp_path) -> Path:
    """搭出 derive() 期望的目录形状：evidence/ 与同级 _cache/。

    ★ 2026-12-01 起**不再** monkeypatch 模块常量 `EV`：ERP 缓存路径已改为跟随
    `derive(ev_dir=…)`（见 `_resolve_erp_cache_path`）。此前必须 patch `EV`，
    是因为旧实现硬编码 `EV.parent / "_cache"` 而不认参数。
    去掉这层 patch 后，本组用例反而多了一层保护：若哪天耦合被改回去，
    缓存查找会落到项目真实目录，基准立刻变红。
    """
    ev = tmp_path / "evidence"
    ev.mkdir()
    for name in (EV_MD, EV_JSON):
        shutil.copy(FIXTURES / name, ev / name)
    cache = tmp_path / "_cache"
    cache.mkdir()
    shutil.copy(FIXTURES / ERP, cache / ERP)
    return ev


@pytest.mark.unit
def test_fixtures_are_present_and_baseline_is_not_empty():
    """防「夹具丢了导致比对双方都是空串」的假通过。"""
    for name in (EV_MD, EV_JSON, ERP, "expected_stdout.txt"):
        assert (FIXTURES / name).is_file(), f"夹具缺失：{name}"
    golden = GOLDEN.read_text(encoding="utf-8")
    assert len(golden) > 3000, "基准输出过短，疑似内容缺失"
    assert "A. 价格位置" in golden and "G." in golden, "基准应覆盖 A~G 各节"


@pytest.mark.unit
def test_returns_zero(evidence_tree):
    assert derive("NDX", "2026-11-09", ev_dir=evidence_tree) == 0


@pytest.mark.unit
def test_baseline_stdout_is_byte_identical(evidence_tree, capsys):
    rc = derive("NDX", "2026-11-09", ev_dir=evidence_tree)
    out = capsys.readouterr().out
    golden = GOLDEN.read_text(encoding="utf-8")

    assert rc == 0, f"derive 返回 {rc}，预期 0"
    if out != golden:
        diff = "\n".join(
            list(difflib.unified_diff(golden.splitlines(), out.splitlines(),
                                      "基准", "当前", lineterm="", n=1))[:40]
        )
        pytest.fail(f"stdout 与基准不一致（字符数 {len(golden)} → {len(out)}）：\n{diff}")


@pytest.mark.unit
def test_missing_erp_cache_returns_1_and_never_reads_project_cache(tmp_path, capsys):
    """证明本测试只用夹具快照：临时目录无缓存时，必须报错而不是去读项目 `_cache/`。

    ★ 这条同时是「耦合探测器」：不 patch `EV` 的前提下若返回 0，说明缓存路径
    又落回了项目真实目录（那里有 3000+ 条真实序列）。
    """
    ev = tmp_path / "evidence"
    ev.mkdir()
    for name in (EV_MD, EV_JSON):
        shutil.copy(FIXTURES / name, ev / name)

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 1
    assert "缺少 ERP 历史序列" in capsys.readouterr().err


@pytest.mark.unit
def test_erp_cache_resolution_follows_ev_dir_not_module_ev(tmp_path, capsys):
    """行为变更验证：ERP 缓存必须跟随 `ev_dir`，而不是模块级 `EV`。

    做法：**不** monkeypatch `EV`（它仍指向项目真实 `wb_analysis/evidence/`），
    同时把夹具目录里的 ERP 序列缩成 3 条 —— 与项目真实缓存的 3000+ 条形成
    可判别差异。若实现仍耦合 `EV`，这里会读到真实缓存并打印「3000+ 个观测」，
    断言必然失败；只有真正跟随 `ev_dir` 时才会打印「3 个观测」。
    """
    ev = tmp_path / "evidence"
    ev.mkdir()
    for name in (EV_MD, EV_JSON):
        shutil.copy(FIXTURES / name, ev / name)
    cache = tmp_path / "_cache"
    cache.mkdir()
    tiny = [{"date": f"2026-{m:02d}-28", "erp_pp": float(m) - 2.0} for m in (1, 2, 3)]
    (cache / ERP).write_text(json.dumps(tiny), encoding="utf-8")

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 0
    out = capsys.readouterr().out

    assert "3 个观测" in out, "未读到夹具缓存（可能回落到项目真实 _cache/）"
    assert "区间 2026-01-28 ~ 2026-03-28" in out


# ── 解析层：证据包结构缺失的可操作报错 ──────────────────────────────────
#
# 此前缺字段抛裸 `KeyError`（如 `KeyError: 'latest_close'`），堆栈只指向内层某次
# 下标，且报告已打印了一半 —— 既不知道是哪一段缺，也不知道该补哪一步。
# 现在统一为 `EvidenceError` → stderr 指明「段.字段」并给出产出通道，返回码 2
# （区别于「证据包不存在」的 1：结构问题 vs 文件没生成，处置方向不同）。

def _pack(tmp_path: Path, mutate=None) -> Path:
    """复制夹具证据包到临时目录，可选地对 JSON 做破坏性修改。"""
    ev = tmp_path / "evidence"
    ev.mkdir()
    shutil.copy(FIXTURES / EV_MD, ev / EV_MD)
    data = json.loads((FIXTURES / EV_JSON).read_text(encoding="utf-8"))
    if mutate:
        mutate(data)
    (ev / EV_JSON).write_text(json.dumps(data), encoding="utf-8")
    cache = tmp_path / "_cache"
    cache.mkdir()
    shutil.copy(FIXTURES / ERP, cache / ERP)
    return ev


@pytest.mark.unit
def test_missing_top_section_reports_which_section(tmp_path, capsys):
    ev = _pack(tmp_path, lambda d: d.pop("valuation"))

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 2
    captured = capsys.readouterr()
    assert "evidence.valuation" in captured.err, "报错必须指明是哪一段缺"
    assert "collect_index.py" in captured.err, "报错必须给出该字段的产出通道"
    assert captured.out == "", "结构缺失应在打印任何内容之前失败，不留半份报告"


@pytest.mark.unit
def test_missing_field_inside_section_is_named(tmp_path, capsys):
    ev = _pack(tmp_path, lambda d: d["price_stats"].pop("latest_close"))

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 2
    captured = capsys.readouterr()
    assert "price_stats.latest_close" in captured.err
    assert captured.out == ""


@pytest.mark.unit
def test_late_section_missing_still_returns_2(tmp_path, capsys):
    """F 段才用到的字段缺失时，错误同样被翻译（此时前面几段已打印，属既有行为）。"""
    ev = _pack(tmp_path, lambda d: d["breadth"].pop("pct_above_200sma"))

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 2
    assert "breadth.pct_above_200sma" in capsys.readouterr().err


@pytest.mark.unit
def test_malformed_json_is_reported_not_traceback(tmp_path, capsys):
    ev = tmp_path / "evidence"
    ev.mkdir()
    shutil.copy(FIXTURES / EV_MD, ev / EV_MD)
    (ev / EV_JSON).write_text("{ not json", encoding="utf-8")

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 2
    captured = capsys.readouterr()
    assert "JSON 解析失败" in captured.err and EV_JSON in captured.err


# ── K 线行解析：必须同时吃两种日期格式 ──────────────────────────────────
#
# ★ 2026-12-03 实跑暴露：指数证据包的 K 线行带时间戳（`2026-12-03 09:30:00`），
#   而个股包是纯日期（`2026-12-03`）。两条正则原先都只认纯日期 ⇒ 指数包一行都
#   匹配不到，`BAR_DATES[-1]` 直接抛 IndexError（裸崩，看不出是格式问题）。

@pytest.mark.unit
@pytest.mark.parametrize("line,expect_date", [
    ("2026-12-01 100.50 101.20 99.80 100.90 123456", "2026-12-01"),
    ("2026-12-01 09:30:00 28085.50 28307.90 28085.50 28180.26 8347090000", "2026-12-01"),
])
def test_bar_row_parser_accepts_both_formats(line, expect_date):
    from wb_analysis._derive_ndx import _bar_dates, _bar_rows

    assert _bar_dates(line) == [expect_date]
    row = _bar_rows(line)[0]
    assert row[0] == expect_date and len(row) == 6, "应抽到 (日期, O, H, L, C, V) 六元组"


@pytest.mark.unit
def test_derive_reports_missing_bars_as_evidence_error(tmp_path, capsys):
    """证据包没有 K 线行时必须给可定位的报错，而不是 IndexError。"""
    ev = _pack(tmp_path)
    (ev / EV_MD).write_text("# 空证据包\n\n没有 K 线行\n", encoding="utf-8")

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 2
    assert "未找到任何 K 线行" in capsys.readouterr().err
