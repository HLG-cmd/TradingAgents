# lifecycle: reusable
# created: 2026-12-25
# usage: from wb_analysis._sec_form4 import fetch_form4_csv, parse_form4_xml
"""SEC EDGAR Form 4 内部人交易兜底读取（yfinance `insider_transactions` 返回空时）。

为什么需要它（2026-12-25 ANT 轮实测）：
- yfinance `Ticker("ANT").insider_transactions` 直查返回 `(0,0)` 空 DataFrame；
- 同一时刻 SEC EDGAR 上 ANT 已有 **5 份 Form 4**（2026-11-23×4、2026-12-01×1）与 8 份
  Form 3 —— 也就是说「空表」是 vendor 覆盖缺口，不是「无内部人交易」；
- 现有采集只接 yfinance 一条路，缺口台账只能标 `insider_transactions` 为决定性缺失。

本模块只做「兜底第二信源」：直接读 data.sec.gov submissions 找 `form in ("4","4/A")`
且 `filingDate <= as_of` 的申报，再取每份申报的原始 Form 4 XML（非 XSL 渲染 HTML），
解析非衍生/衍生交易表，输出与 yfinance `insider_transactions.to_csv()` **同列名**的
CSV 文本，供 `collect.py` 在空表/缺失标记出现时替换 §8 内容。

解析约定（与 `_insider_agg.py` 消费契约对齐）：
- 列：`,Shares,Value,URL,Text,Insider,Position,Transaction,Start Date,Ownership`
- `Text` 以 `Sale` / `Purchase` / `Stock Award(Grant)` / `Stock Gift` 开头，供聚合脚本
  按前缀分类；`Value` 仅对 `P`/`S` 用 `shares × price` 计算，其它交易记 `0`
  （与 yfinance 对授予/赠与的展示一致）。
- 不推断未申报内容；XML 字段缺失时如实留空，不补 0 假值（`shares <= 0` 的交易跳过）。
"""
from __future__ import annotations

import csv
import io
import xml.etree.ElementTree as ET
from typing import Any

from quant import edgar_fundamentals as ef
from wb_analysis import _clock
from wb_analysis._sec_filings import _sec_get

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}"

CSV_HEADER = ["", "Shares", "Value", "URL", "Text", "Insider", "Position", "Transaction", "Start Date", "Ownership"]

_LABELS = {
    "P": "Purchase",
    "S": "Sale",
    "A": "Stock Award(Grant)",
    "G": "Stock Gift",
    "M": "Option Exercise",
    "F": "Tax Withholding",
    "D": "Disposition to Issuer",
    "C": "Conversion",
    "J": "Other",
}


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _first_local(el: ET.Element, name: str) -> ET.Element | None:
    for node in el.iter():
        if _local(node.tag) == name:
            return node
    return None


def _text_of(el: ET.Element | None, name: str) -> str:
    if el is None:
        return ""
    node = _first_local(el, name)
    if node is None:
        return ""
    return " ".join((node.text or "").split())


def _value_of(el: ET.Element | None, name: str) -> str:
    """取 `<name><value>…</value></name>`；无 `<value>` 包裹时退回节点自身文本。"""
    if el is None:
        return ""
    node = _first_local(el, name)
    if node is None:
        return ""
    val = _first_local(node, "value")
    raw = (val.text if val is not None else node.text) or ""
    return " ".join(raw.split())


def _to_float(text: str) -> float | None:
    try:
        cleaned = text.replace(",", "").replace("$", "").strip()
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


def _fmt_price(price: float) -> str:
    txt = f"{price:.4f}".rstrip("0").rstrip(".")
    return txt or "0"


def _owner_position(owner: ET.Element | None) -> str:
    rel = _first_local(owner, "reportingOwnerRelationship") if owner is not None else None
    is_officer = _text_of(rel, "isOfficer").lower() in ("1", "true", "y")
    is_director = _text_of(rel, "isDirector").lower() in ("1", "true", "y")
    is_ten = _text_of(rel, "isTenPercentOwner").lower() in ("1", "true", "y")
    is_other = _text_of(rel, "isOther").lower() in ("1", "true", "y")
    title = _text_of(rel, "officerTitle")
    if is_officer and title:
        return title
    if is_director:
        return "Director"
    if is_ten:
        return "10% Owner"
    if is_other:
        return _text_of(rel, "otherText") or "Other"
    return title


def _transaction_text(code: str, price: float | None) -> str:
    label = _LABELS.get(code, f"Code {code} transaction" if code else "Transaction")
    if price is not None and price > 0:
        return f"{label} at price {_fmt_price(price)} per share."
    return f"{label} at price 0.00 per share."


def parse_form4_xml(xml_text: str) -> list[dict[str, Any]]:
    """把单个 Form 4/4A XML 解析为交易行列表（纯函数，无网络）。

    每行键：shares / value / text / insider / position / transaction / start_date / ownership。
    无法解析/非 ownershipDocument XML 时返回 []（不抛异常，由调用方按无结果处理）。
    """
    if not xml_text or "<ownershipDocument" not in xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    owner = _first_local(root, "reportingOwner")
    insider = _text_of(owner, "rptOwnerName")
    position = _owner_position(owner)
    period = _value_of(root, "periodOfReport")

    rows: list[dict[str, Any]] = []
    tx_tags = {"nonDerivativeTransaction", "derivativeTransaction"}
    for tx in root.iter():
        if _local(tx.tag) not in tx_tags:
            continue
        code = _value_of(tx, "transactionCode").upper()
        shares_f = _to_float(_value_of(tx, "transactionShares"))
        if shares_f is None or shares_f <= 0:
            continue
        price_f = _to_float(_value_of(tx, "transactionPricePerShare"))
        date = _value_of(tx, "transactionDate") or period
        ownership = _value_of(tx, "directOrIndirectOwnership")
        shares = int(shares_f) if shares_f == int(shares_f) else shares_f
        value = int(round(shares_f * price_f)) if code in ("P", "S") and price_f and price_f > 0 else 0
        rows.append({
            "shares": shares,
            "value": value,
            "text": _transaction_text(code, price_f),
            "insider": insider,
            "position": position,
            "transaction": code,
            "start_date": date,
            "ownership": ownership,
        })
    return rows


def _dedupe_and_sort(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for r in sorted(rows, key=lambda x: str(x.get("start_date") or ""), reverse=True):
        key = (
            r.get("start_date"), r.get("insider"), r.get("shares"),
            r.get("value"), r.get("text"), r.get("ownership"),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def format_insider_transactions(
    ticker: str,
    rows: list[dict[str, Any]],
    source: str = "SEC EDGAR Form 4 (fallback; yfinance returned empty)",
) -> str:
    """按 yfinance `insider_transactions` CSV 同列名渲染（含首部注释与序号列）。"""
    buf = io.StringIO()
    stamp = _clock.now().strftime("%Y-%m-%d %H:%M:%S")
    buf.write(f"# Insider Transactions data for {ticker}\n")
    buf.write(f"# Data retrieved on: {stamp}\n")
    buf.write(f"# Source: {source}\n\n")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for idx, r in enumerate(rows):
        writer.writerow([
            idx,
            r.get("shares", ""),
            r.get("value", ""),
            "",
            r.get("text", ""),
            r.get("insider", ""),
            r.get("position", ""),
            r.get("transaction", ""),
            r.get("start_date", ""),
            r.get("ownership", ""),
        ])
    return buf.getvalue()


def _fetch_index_xml_name(index_json: dict[str, Any]) -> str | None:
    items = ((index_json.get("directory") or {}).get("item") or [])
    names = [str(i.get("name") or "") for i in items]
    # 优先真实 XML；排除 XSL 渲染目录与 .xsd/.json 等
    for n in names:
        if n.lower().endswith(".xml") and "_index" not in n.lower():
            return n
    return None


def fetch_form4_csv(
    ticker: str,
    as_of: str | None = None,
    max_filings: int = 30,
) -> tuple[str, str]:
    """读取 SEC EDGAR Form 4 并返回 (status, csv_text)。

    status: ``ok``（拿到至少 1 行）/ ``empty``（无 Form 4 或解析为空）/
    ``error``（CIK 取不到或网络失败且无可用行）。
    """
    symbol = ticker.strip().upper()
    try:
        cik = ef.cik_for(symbol)
    except Exception as exc:  # noqa: BLE001 — 兜底失败由调用方保留原 vendor 文本
        return "error", f"SEC Form 4 fallback: CIK lookup failed: {type(exc).__name__}: {exc}"
    if not cik:
        return "error", f"SEC Form 4 fallback: no CIK found for {symbol}"

    cik_str = str(cik).zfill(10)
    cik_int = int(cik)
    try:
        submissions = _sec_get(SUBMISSIONS_URL.format(cik10=cik_str), as_json=True)
    except Exception as exc:  # noqa: BLE001
        return "error", f"SEC Form 4 fallback: submissions fetch failed: {type(exc).__name__}: {exc}"

    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accs = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []

    targets: list[tuple[str, str, str]] = []
    for form, filed, acc, doc in zip(forms, dates, accs, docs):
        if str(form) not in ("4", "4/A"):
            continue
        if as_of and str(filed) > as_of:
            continue
        targets.append((str(filed), str(acc), str(doc)))
    # submissions.recent 为时间倒序；仍按申报日稳定降序，最多读取 max_filings 份
    targets.sort(key=lambda x: x[0], reverse=True)
    targets = targets[:max(0, max_filings)]

    rows: list[dict[str, Any]] = []
    errors = 0
    for _filed, acc, doc in targets:
        try:
            base = ARCHIVE_BASE.format(cik_int=cik_int, acc_nodash=acc.replace("-", ""))
            raw_name = (doc or "").rsplit("/", 1)[-1]
            xml_text = ""
            if raw_name.lower().endswith(".xml"):
                try:
                    xml_text = _sec_get(f"{base}/{raw_name}")
                except Exception:  # noqa: BLE001 — 回退到 index.json 找 XML
                    xml_text = ""
            if "<ownershipDocument" not in xml_text:
                idx = _sec_get(f"{base}/{acc}-index.json", as_json=True)
                name = _fetch_index_xml_name(idx)
                if not name:
                    continue
                xml_text = _sec_get(f"{base}/{name}")
            rows.extend(parse_form4_xml(xml_text))
        except Exception:  # noqa: BLE001 — 单份申报失败不影响其它申报
            errors += 1
            continue

    deduped = _dedupe_and_sort(rows)
    if deduped:
        src = f"SEC EDGAR Form 4 (fallback; yfinance returned empty; {len(targets)} filings scanned)"
        return "ok", format_insider_transactions(symbol, deduped, source=src)
    if errors and errors >= len(targets):
        return "error", "SEC Form 4 fallback: all filing fetches failed"
    return "empty", f"SEC Form 4 fallback: no transactions parsed from {len(targets)} filings"


__all__ = ["CSV_HEADER", "fetch_form4_csv", "format_insider_transactions", "parse_form4_xml"]
