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
import shutil
from pathlib import Path

import pytest

from wb_analysis import _derive_ndx as deriv_mod
from wb_analysis._derive_ndx import derive

FIXTURES = Path(__file__).parent / "fixtures" / "derive_ndx_baseline"
EV_MD = "NDX_2026-11-09.md"
EV_JSON = "NDX_2026-11-09.json"
ERP = "erp_history_sp500.json"
GOLDEN = FIXTURES / "expected_stdout.txt"


@pytest.fixture()
def evidence_tree(tmp_path, monkeypatch) -> Path:
    """搭出 derive() 期望的目录形状：evidence/ 与同级 _cache/。

    ⚠️ 必须同时 patch 模块常量 `EV`：`derive()` 里 ERP 缓存路径用的是
    `EV.parent / "_cache"`（共享缓存的设计选择），**不跟随 `ev_dir` 参数**。
    只传 `ev_dir` 而不改 `EV`，测试会去读项目真实的 `wb_analysis/_cache/`，
    于是基准会随真实缓存按月增长而无征兆变红 —— 正是本文件要避免的事。
    """
    ev = tmp_path / "evidence"
    ev.mkdir()
    for name in (EV_MD, EV_JSON):
        shutil.copy(FIXTURES / name, ev / name)
    cache = tmp_path / "_cache"
    cache.mkdir()
    shutil.copy(FIXTURES / ERP, cache / ERP)
    monkeypatch.setattr(deriv_mod, "EV", ev)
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
def test_missing_erp_cache_returns_1_and_never_reads_project_cache(tmp_path, monkeypatch, capsys):
    """证明本测试只用夹具快照：临时目录无缓存时，必须报错而不是去读项目 `_cache/`。"""
    ev = tmp_path / "evidence"
    ev.mkdir()
    for name in (EV_MD, EV_JSON):
        shutil.copy(FIXTURES / name, ev / name)
    monkeypatch.setattr(deriv_mod, "EV", ev)

    assert derive("NDX", "2026-11-09", ev_dir=ev) == 1
    assert "缺少 ERP 历史序列" in capsys.readouterr().err
