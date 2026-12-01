"""wb_analysis/_insider_agg.py 的单元测试。

覆盖率缺口补充(P2)——该模块此前零测试覆盖。`main()` 本身是纯文件读取 +
正则 + CSV 解析（无网络调用），按"喂 argv、断言退出码/输出"的项目既有
模式测试（与 test_wb_verify_ratings.py / test_wb_verify_report.py 一致）。

★ 所有分类/统计逻辑的预期值都已用转录自源码的真实逻辑在沙箱里跑过核对
  （2026-12-01），而不是凭读代码猜测。
"""
from __future__ import annotations

from pathlib import Path

from wb_analysis import _insider_agg as ia


def _write_evidence(root: Path, ticker: str, date: str, body: str) -> Path:
    ev_dir = root / "wb_analysis" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    p = ev_dir / f"{ticker}_{date}.md"
    p.write_text(body, encoding="utf-8")
    return p


_FULL_CSV_BLOCK = (
    "Insider,Text,Start Date,Shares,Value\n"
    "Alice,Sale,2026-09-10,1000,50000\n"
    "Bob,Purchase,2026-09-11,500,25000\n"
    "Carol,Stock Gift,2026-09-12,200,10000\n"
    "Dave,Stock Award(Grant),2026-09-13,300,15000\n"
)


def test_main_classifies_all_four_transaction_kinds(tmp_path, monkeypatch, capsys):
    """Sale/Purchase/Stock Gift/Stock Award(Grant) 四类前缀各归入 Sale/Buy/Gift/Award 一桶。"""
    monkeypatch.setattr(ia, "ROOT", tmp_path)
    body = (
        "# GOOG 证据包\n\nMarket Cap: 1,500,000,000\n\n"
        f"## 8. 内部人交易\n```\n{_FULL_CSV_BLOCK}```\n"
    )
    _write_evidence(tmp_path, "GOOG", "2026-09-21", body)
    monkeypatch.setattr(ia.sys, "argv", ["_insider_agg.py", "GOOG", "2026-09-21"])

    rc = ia.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "GOOG §8 共 4 条记录" in out
    # 四类分桶都应出现在输出的逐桶汇总里
    for label in ("Buy", "Sale", "Gift", "Award"):
        assert label in out
    # Sale/市值比例：50000 / 1,500,000,000 * 100 = 0.0033...%
    assert "0.0033" in out


def test_main_zero_records_is_data_gap_not_no_trading(tmp_path, monkeypatch, capsys):
    """§8 代码块为空 → 必须报"数据缺失"，不能当成"无内部人交易"静默通过。"""
    monkeypatch.setattr(ia, "ROOT", tmp_path)
    body = (
        "# NFLX 证据包\n\n## 8. 内部人交易\n```\n"
        "Insider,Text,Start Date,Shares,Value\n```\n"
    )
    _write_evidence(tmp_path, "NFLX", "2026-09-21", body)
    monkeypatch.setattr(ia.sys, "argv", ["_insider_agg.py", "NFLX", "2026-09-21"])

    rc = ia.main()
    out = capsys.readouterr().out

    assert rc == 0
    # 真实文案："这是**数据缺失**，不是「无内部人交易」。" —— 必须明确区分二者，
    # 不能把"空记录"误判为"无内部人交易"静默放过。
    assert "数据缺失" in out and "不是" in out


def test_main_returns_1_when_section_8_block_missing(tmp_path, monkeypatch, capsys):
    """证据包里压根没有 §8 代码块（格式错误/采集异常）→ 返回 1。"""
    monkeypatch.setattr(ia, "ROOT", tmp_path)
    body = "# TICKER 证据包\n\n没有第8节内容。\n"
    _write_evidence(tmp_path, "TICKER", "2026-09-21", body)
    monkeypatch.setattr(ia.sys, "argv", ["_insider_agg.py", "TICKER", "2026-09-21"])

    rc = ia.main()
    out = capsys.readouterr().out

    assert rc == 1
    assert "未找到 §8 代码块" in out


def test_main_sale_without_market_cap_does_not_fabricate_ratio(tmp_path, monkeypatch, capsys):
    """★ 2026-10-26 契约：市值缺失时不得硬编码/瞎算卖出比例，必须显式声明"市值缺失"。"""
    monkeypatch.setattr(ia, "ROOT", tmp_path)
    body = (
        "# TICKER 证据包\n\n"  # 没有 Market Cap 行
        f"## 8. 内部人交易\n```\n{_FULL_CSV_BLOCK}```\n"
    )
    _write_evidence(tmp_path, "TICKER", "2026-09-21", body)
    monkeypatch.setattr(ia.sys, "argv", ["_insider_agg.py", "TICKER", "2026-09-21"])

    rc = ia.main()
    out = capsys.readouterr().out

    assert rc == 0
    assert "卖出金额 / 市值 = **市值缺失**（证据包未给 Market Cap，不估算）" in out
