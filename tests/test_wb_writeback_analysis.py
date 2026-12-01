"""wb_analysis/_writeback_analysis.py 的单元测试。

覆盖率缺口补充(P2收尾/P3候选)——纯文件 IO + JSON 组装，零网络依赖，
按"喂 argv、断言退出码/产物"的项目既有模式测试。

★ 契约核对（转录自源码逐行确认，2026-12-01）：
  - MAP 枚举的 12 个角色文件（analysts×4 + research×3 + trading×1 + risk×4）
    缺一个都会被记入 missing，整次写回被拒绝（不写出任何半成品 JSON）。
  - 写回成功但某个角色文件内容为空字符串（exists 但 strip() 后为空）时，
    仍会落盘 JSON，但 main() 的返回码是 1——"存在但空" 与 "文件缺失" 是
    两条不同的失败路径，不能用同一个判断覆盖。
"""
from __future__ import annotations

import json
from pathlib import Path

from wb_analysis import _writeback_analysis as wa

_ALL_12_RELS = [rel for files in wa.MAP.values() for rel in files.values()]


def _make_draft(root: Path, ticker: str, date: str, *, omit: list[str] | None = None,
                 blank: list[str] | None = None, ratings: dict | None = None,
                 notes: str = "") -> Path:
    """构造一份草稿目录；omit 跳过不写该文件（制造缺失），blank 写入空字符串。"""
    omit = set(omit or [])
    blank = set(blank or [])
    draft = root / "wb_analysis" / "drafts" / f"{ticker}_{date}"
    draft.mkdir(parents=True, exist_ok=True)
    for rel in _ALL_12_RELS:
        if rel in omit:
            continue
        p = draft / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("" if rel in blank else f"{rel} 的正文内容。\n", encoding="utf-8")
    meta = {"ratings": ratings or {}, "notes": notes}
    (draft / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return draft


def test_write_one_succeeds_when_all_12_files_present(tmp_path, monkeypatch):
    monkeypatch.setattr(wa, "ROOT", tmp_path)
    _make_draft(tmp_path, "NVDA", "2026-11-01", ratings={"manager": "Buy"}, notes="备注文本")

    rc = wa.write_one("NVDA", "2026-11-01")

    assert rc == 0
    out_path = tmp_path / "wb_analysis" / "analysis" / "NVDA_2026-11-01.json"
    assert out_path.exists()
    obj = json.loads(out_path.read_text(encoding="utf-8"))
    assert obj["ticker"] == "NVDA"
    assert obj["ratings"] == {"manager": "Buy"}
    assert obj["notes"] == "备注文本"
    # 四个分节键齐全
    assert set(obj.keys()) >= {"analysts", "research", "trading", "risk"}
    assert obj["analysts"]["market"].strip()


def test_write_one_rejects_when_any_role_file_missing(tmp_path, monkeypatch, capsys):
    """缺一个角色文件（这里缺 market.md）→ 拒绝回写，不留下半成品 JSON。"""
    monkeypatch.setattr(wa, "ROOT", tmp_path)
    _make_draft(tmp_path, "NVDA", "2026-11-01", omit=["1_analysts/market.md"])

    rc = wa.write_one("NVDA", "2026-11-01")
    out = capsys.readouterr().out

    assert rc == 1
    assert "缺文件" in out
    out_path = tmp_path / "wb_analysis" / "analysis" / "NVDA_2026-11-01.json"
    assert not out_path.exists()


def test_write_one_returns_1_when_section_exists_but_blank(tmp_path, monkeypatch, capsys):
    """文件存在但内容为空字符串 → 仍落盘 JSON，但返回码必须是 1（与"缺失"是两条独立路径）。"""
    monkeypatch.setattr(wa, "ROOT", tmp_path)
    _make_draft(tmp_path, "NVDA", "2026-11-01", blank=["2_research/bear.md"])

    rc = wa.write_one("NVDA", "2026-11-01")
    out = capsys.readouterr().out

    assert rc == 1
    out_path = tmp_path / "wb_analysis" / "analysis" / "NVDA_2026-11-01.json"
    assert out_path.exists()  # 和"缺失"路径的关键区别：这里确实落盘了
    obj = json.loads(out_path.read_text(encoding="utf-8"))
    assert obj["research"]["bear"] == ""
    assert "research.bear" in out  # 空小节在输出里具名列出


def test_main_processes_multiple_tickers_and_ors_return_codes(tmp_path, monkeypatch):
    """main() 用 |= 累积每个 ticker 的返回码——任意一个失败，整体就非零。"""
    monkeypatch.setattr(wa, "ROOT", tmp_path)
    _make_draft(tmp_path, "NVDA", "2026-11-01")  # 完整，会成功
    _make_draft(tmp_path, "AMD", "2026-11-01", omit=["3_trading/trader.md"])  # 缺文件，会失败
    monkeypatch.setattr(
        wa.sys, "argv",
        ["_writeback_analysis.py", "NVDA", "2026-11-01", "AMD", "2026-11-01"],
    )

    rc = wa.main()

    assert rc == 1  # 0 | 1 == 1
    assert (tmp_path / "wb_analysis" / "analysis" / "NVDA_2026-11-01.json").exists()
    assert not (tmp_path / "wb_analysis" / "analysis" / "AMD_2026-11-01.json").exists()


def test_main_returns_2_on_odd_argument_count(monkeypatch):
    """ticker/date 必须成对出现；奇数个参数是用法错误，返回 2（不是 0/1）。"""
    monkeypatch.setattr(wa.sys, "argv", ["_writeback_analysis.py", "NVDA"])
    assert wa.main() == 2
