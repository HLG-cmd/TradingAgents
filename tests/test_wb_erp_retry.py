"""`_erp_retry.py`（ERP 取数的重试包装）—— 离线测试。

这个文件只有 17 行，但它做两件事，任何一件坏了都很难被发现：

1. **把 `_get` 换成带重试的版本**（导入即生效的副作用）。若哪天这行没了，
   `erp_context` 会悄悄退回「一次 timeout 就整轮失败」，而表面上一切正常。
2. **重试参数是 6 次 / 线性退避 3 秒**。底层 `_net.retry` 已有独立测试，
   这里锁的是「包装器的接线」：次数、以及异常抛出时保持原异常类型。

全部离线：`_fetch_once` 被替换；`_net.time.sleep` 被替换以避免真实等待。
"""
from __future__ import annotations

import pytest

from wb_analysis import _erp_retry as er, _net


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """重试等待 3 秒/次，测试里换成空操作。"""
    monkeypatch.setattr(_net.time, "sleep", lambda _s: None)


@pytest.mark.unit
def test_robust_get_returns_first_success_without_retry(monkeypatch):
    calls = []

    def _ok(url, timeout):
        calls.append(url)
        return "payload"

    monkeypatch.setattr(er, "_fetch_once", _ok)
    assert er.robust_get("https://example/x") == "payload"
    assert calls == ["https://example/x"], "首次成功不应重试"


@pytest.mark.unit
def test_retries_then_succeeds(monkeypatch):
    calls = []

    def _flaky(url, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise TimeoutError("timed out")
        return "ok"

    monkeypatch.setattr(er, "_fetch_once", _flaky)
    assert er.robust_get("u") == "ok"
    assert len(calls) == 3


@pytest.mark.unit
def test_gives_up_after_six_attempts_and_reraises_original(monkeypatch):
    calls = []

    def _always_fail(url, timeout):
        calls.append(1)
        raise TimeoutError("still down")

    monkeypatch.setattr(er, "_fetch_once", _always_fail)
    with pytest.raises(TimeoutError, match="still down"):
        er.robust_get("u")
    assert len(calls) == 6, "包装器固定 retries=6，少一次就与设计不符"


@pytest.mark.unit
def test_non_retryable_error_fails_fast(monkeypatch):
    """ValueError 属不可重试类，应立即抛出而不是白等 6 轮。"""
    calls = []

    def _bad(url, timeout):
        calls.append(1)
        raise ValueError("bad payload")

    monkeypatch.setattr(er, "_fetch_once", _bad)
    with pytest.raises(ValueError):
        er.robust_get("u")
    assert len(calls) == 1


@pytest.mark.unit
def test_import_patches_erp_context_get():
    """导入本模块即把 `erp_context._get` 换成重试版 —— 这是它存在的全部意义。"""
    assert er.ec._get is er.robust_get
