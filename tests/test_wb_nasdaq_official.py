"""wb_analysis/_nasdaq_official.py 的单元测试。

覆盖率缺口补充(P2)——`main()` 把网络调用内联在函数体里（没有像
`_insider_agg.py`/`collect_treasury.py` 那样拆出独立的取数函数），
所以直接 mock `urllib.request.urlopen` 本身。

★ 构造的 mock 响应对象必须支持上下文管理器协议（``with ... as resp:``），
  这是源码里 ``with urllib.request.urlopen(req, timeout=30) as resp:`` 的
  真实用法，忘记这一点会让 mock 在 ``__enter__`` 上直接报错而不是在断言处
  失败——用 contextlib 的最小 fake 类而不是裸 MagicMock，更贴近真实行为。
"""
from __future__ import annotations

import json

from wb_analysis import _nasdaq_official as no


class _FakeResponse:
    """最小的 urlopen 返回值替身：支持 `with ... as resp:` 和 `.read()`。"""

    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _patch_urlopen(monkeypatch, payload=None, raises=None, capture: list | None = None):
    def _fake_urlopen(req, timeout=30):
        if capture is not None:
            capture.append(req)
        if raises:
            raise raises
        return _FakeResponse(payload)

    monkeypatch.setattr(no.urllib.request, "urlopen", _fake_urlopen)


def test_main_prints_rows_when_data_present(monkeypatch, capsys):
    payload = {
        "data": {
            "tradesTable": {
                "rows": [
                    {"date": "09/17/2026", "close": "150.20", "open": "148.00",
                     "high": "151.00", "low": "147.50", "volume": "12,345,678"},
                ],
            },
        },
        "status": {"rCode": 200},
    }
    _patch_urlopen(monkeypatch, payload=payload)
    monkeypatch.setattr(no.sys, "argv", ["_nasdaq_official.py", "NDX", "indexes", "2026-08-15", "2026-09-25"])

    rc = no.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "status=200" in out
    assert "rows=1" in out
    assert "09/17/2026" in out


def test_main_zero_rows_reports_no_data_not_error(monkeypatch, capsys):
    """空 rows 不是异常，是"该 symbol 可能不在官方历史接口覆盖内"——必须返回 0，不是 1。"""
    payload = {"data": {"tradesTable": {"rows": []}}, "status": {"rCode": 200}}
    _patch_urlopen(monkeypatch, payload=payload)
    monkeypatch.setattr(no.sys, "argv", ["_nasdaq_official.py", "FAKESYM"])

    rc = no.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "rows=0" in out
    assert "无数据" in out


def test_main_returns_1_on_network_exception(monkeypatch, capsys):
    _patch_urlopen(monkeypatch, raises=TimeoutError("read timed out"))
    monkeypatch.setattr(no.sys, "argv", ["_nasdaq_official.py", "NDX"])

    rc = no.main()
    out = capsys.readouterr().out

    assert rc == 1
    assert "拉取失败" in out
    assert "TimeoutError" in out


def test_main_uses_documented_defaults_when_args_omitted(monkeypatch):
    """只给 symbol 时，assetclass/frm/to 应落到 docstring 里写明的默认值。"""
    captured: list = []
    payload = {"data": {"tradesTable": {"rows": []}}, "status": {"rCode": 200}}
    _patch_urlopen(monkeypatch, payload=payload, capture=captured)
    monkeypatch.setattr(no.sys, "argv", ["_nasdaq_official.py", "QQQ"])

    no.main()

    assert len(captured) == 1
    url = captured[0].full_url
    assert "assetclass=stocks" in url
    assert "fromdate=2026-08-15" in url
    assert "todate=2026-09-25" in url
