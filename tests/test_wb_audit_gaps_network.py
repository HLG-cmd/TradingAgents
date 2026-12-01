"""`_audit_gaps.audit_macro` 的网络对照分支 —— 离线测试。

已有 `test_wb_audit_gaps.py` 覆盖了「无 API key 时降级」这一条；
本文件补**有 key 时的四种判定**，这是真正决定结论的部分：

  `OK`  证据包与上游同日
  `A`   上游更新（正常发布滞后，不是 bug）/ 或审计时网络不可达
  `C`   上游反而更旧或对不上 ⇒ 解析逻辑有问题，必须人工核对

把「发布滞后」判成 `C`（或反过来）会直接误导使用者：
前者是数据源节奏，后者是自己的 bug，处置完全不同。

全部离线：`requests.get` 被替换，不发真实请求。
"""
from __future__ import annotations

import pytest

from wb_analysis import _audit_gaps as ag

ALIASES = ["fed_funds_rate", "10y_treasury", "cpi", "unemployment", "vix"]


def _md(ev_date: str = "2026-09-15", ev_val: str = "4.33") -> str:
    return "".join(f"### {a}\n**Latest:** {ev_val} ({ev_date})\n\n" for a in ALIASES)


class _Resp:
    def __init__(self, date: str, value: str = "4.40"):
        self._d, self._v = date, value

    def raise_for_status(self):
        return None

    def json(self):
        return {"observations": [{"date": self._d, "value": self._v}]}


@pytest.fixture()
def with_key(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "test-key")


def _patch_get(monkeypatch, resp_or_exc):
    def _get(*a, **k):
        if isinstance(resp_or_exc, Exception):
            raise resp_or_exc
        return resp_or_exc

    monkeypatch.setattr("requests.get", _get)


@pytest.mark.unit
def test_same_date_is_ok(monkeypatch, with_key):
    _patch_get(monkeypatch, _Resp("2026-09-15"))
    out = ag.audit_macro(_md(), "2026-09-16")

    assert len(out) == 5
    assert {r["verdict"] for r in out} == {"OK"}
    assert all(r["channel"].startswith("macro:") for r in out)
    assert "一致" in out[0]["note"]


@pytest.mark.unit
def test_upstream_newer_is_a_with_lag_days(monkeypatch, with_key):
    """上游更新属正常发布滞后，判 A 并给出落后天数。"""
    _patch_get(monkeypatch, _Resp("2026-09-18"))
    out = ag.audit_macro(_md("2026-09-15"), "2026-09-19")

    assert {r["verdict"] for r in out} == {"A"}
    assert "落后 3 个自然日" in out[0]["note"]


@pytest.mark.unit
def test_upstream_older_is_c(monkeypatch, with_key):
    """上游比证据包还旧/对不上 ⇒ 判 C（解析或取数逻辑可疑）。"""
    _patch_get(monkeypatch, _Resp("2026-09-10"))
    out = ag.audit_macro(_md("2026-09-15"), "2026-09-16")

    assert {r["verdict"] for r in out} == {"C"}
    assert "需人工核对" in out[0]["note"]


@pytest.mark.unit
def test_network_failure_degrades_to_a_with_reason(monkeypatch, with_key):
    """审计时取不到 FRED 不算 C —— 是「没审到」，措辞必须点明原因。"""
    _patch_get(monkeypatch, TimeoutError("read timed out"))
    out = ag.audit_macro(_md(), "2026-09-16")

    assert {r["verdict"] for r in out} == {"A"}
    assert "无法访问 FRED" in out[0]["note"]
    assert "TimeoutError" in out[0]["note"]


@pytest.mark.unit
def test_empty_observations_is_not_treated_as_match(monkeypatch, with_key):
    """上游返回全为 "." 的空观测时，不能当成「一致」放行。"""
    class _Empty:
        def raise_for_status(self):
            return None

        def json(self):
            return {"observations": [{"date": "2026-09-15", "value": "."}]}

    _patch_get(monkeypatch, _Empty())
    out = ag.audit_macro(_md(), "2026-09-16")

    assert {r["verdict"] for r in out} == {"C"}, "空观测不得判 OK"
    assert out[0]["upstream_now"] == "(不可得)"
