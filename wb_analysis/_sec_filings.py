# lifecycle: reusable
# created: 2026-11-18
# usage: ./.venv/Scripts/python.exe wb_analysis/_sec_filings.py NVDA 2026-11-17
"""SEC EDGAR 最新官方财报与业绩公告抓取器（`8-K Item 2.02` / `10-Q` / `10-K` / `8-K Item 5.02`）。

为什么需要它（2026-11-18 NVDA 实测补缺）：
yfinance 的年度报表（`2026-01-31`）甚至季度明细表（`2026-07-31`）在财报刚发布的数日内
往往尚未同步最新一季；且上市公司业绩发布当晚通常先向 SEC 递交 ``Form 8-K``（Item 2.02，
附带新闻稿 `EX-99.1`、CFO 评述 `EX-99.2`、补充财务表 `EX-99.3`），正式 ``Form 10-Q``
则在数日后才提交。本模块直连 SEC EDGAR 官方接口补全：
1. 截至 ``as_of``（严禁未来申报穿透）的近期 `10-K`/`10-Q`/`8-K` 申报状态清单；
2. 最新 `8-K (Item 2.02)` 及其全部 `EX-99.*` 业绩公告与财务附表原文；
3. 最新 `10-Q`（或 `10-K`）经 `FilingSummary.xml` 提取的核心 GAAP 财务报表原表；
4. 近 30 日内重大高管/治理变更 `8-K (Item 5.02)` 公告正文。
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant import edgar_fundamentals as ef  # noqa: E402

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}"
_RETRY_CODES = frozenset({429, 500, 502, 503, 504})
_SKIP_STMT_KW = ("parenthetical", "cover")
_MAX_EXHIBIT_CHARS = 120000
_MAX_STMT_CHARS = 35000


def _sec_get(url: str, timeout: int = 20, as_json: bool = False):
    """带 SEC User-Agent 与礼貌限速重试的 HTTP GET。"""
    headers = {"User-Agent": ef.SEC_USER_AGENT}
    last_exc: Exception | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.5 * attempt)
        try:
            time.sleep(0.15)
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code in _RETRY_CODES and attempt < 2:
                continue
            resp.raise_for_status()
            return resp.json() if as_json else resp.text
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    raise RuntimeError(f"SEC fetch failed for {url}: {last_exc}")


_INLINE_TAG_RE = re.compile(
    r"</?(?:span|b|strong|i|em|u|font|a|sup|sub|small|ix:[^\s>]+)[^>]*>",
    re.I,
)


def _clean_cells(raw_cells: list[str]) -> list[str]:
    """清洗单个 <tr> 内的单元格文本：剔除纯空格占位列并合并独立货币/百分号列。"""
    out: list[str] = []
    pending_prefix = ""
    for cell in raw_cells:
        txt = _INLINE_TAG_RE.sub("", cell)
        txt = re.sub(r"<[^>]+>", " ", txt)
        txt = " ".join(html.unescape(txt).replace("\xa0", " ").split())
        if not txt:
            continue
        if txt in ("$", "€", "£", "¥"):
            pending_prefix = txt
            continue
        if txt in ("%", "pts", "bps") and out:
            out[-1] = f"{out[-1]}{txt}" if txt == "%" else f"{out[-1]} {txt}"
            continue
        if pending_prefix:
            txt = pending_prefix + txt
            pending_prefix = ""
        out.append(txt)
    if pending_prefix:
        out.append(pending_prefix)
    return out


def html_to_clean_markdown(raw_html: str) -> str:
    """将 SEC EDGAR HTML（含 8-K 附件与 R*.htm 报表）转为干净可读的文本与 Markdown 表格。"""
    if not raw_html:
        return ""
    s = re.sub(r"<(script|style|ix:header|ix:hidden)[^>]*>.*?</\1>", " ", raw_html, flags=re.S | re.I)
    s = re.sub(r"<div[^>]*display\s*:\s*none[^>]*>.*?</div>", " ", s, flags=re.S | re.I)
    s = _INLINE_TAG_RE.sub("", s)

    def _render_tr(match: re.Match[str]) -> str:
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", match.group(1), flags=re.S | re.I)
        cleaned = _clean_cells(cells)
        return ("\n| " + " | ".join(cleaned) + " |\n") if cleaned else "\n"

    s = re.sub(r"<tr[^>]*>(.*?)</tr>", _render_tr, s, flags=re.S | re.I)
    s = re.sub(r"</(p|div|h[1-6]|li|br|table)\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s)).replace("\xa0", " ")

    lines: list[str] = []
    for ln in s.splitlines():
        norm = " ".join(ln.split())
        if norm and norm != "|":
            lines.append(norm)
    return "\n".join(lines)


def select_recent_filings(submissions: dict, as_of: str) -> dict:
    """从 SEC submissions JSON 中按 `filingDate <= as_of` 无前视筛选关键申报。"""
    rec = (submissions.get("filings") or {}).get("recent") or {}
    forms = rec.get("form") or []
    fdates = rec.get("filingDate") or []
    rdates = rec.get("reportDate") or []
    items_list = rec.get("items") or []
    accs = rec.get("accessionNumber") or []
    docs = rec.get("primaryDocument") or []
    descs = rec.get("primaryDocDescription") or []

    rows: list[dict] = []
    for i, form in enumerate(forms):
        fdate = fdates[i] if i < len(fdates) else ""
        if not fdate or fdate > as_of or form not in ("10-K", "10-Q", "8-K"):
            continue
        raw_items = items_list[i] if i < len(items_list) else ""
        items = [x.strip() for x in raw_items.split(",")] if isinstance(raw_items, str) else list(raw_items or [])
        rows.append({
            "form": form,
            "filingDate": fdate,
            "reportDate": rdates[i] if i < len(rdates) else "",
            "items": [x for x in items if x],
            "accessionNumber": accs[i] if i < len(accs) else "",
            "primaryDocument": docs[i] if i < len(docs) else "",
            "description": descs[i] if i < len(descs) else "",
        })

    latest_10q = next((r for r in rows if r["form"] == "10-Q"), None)
    latest_10k = next((r for r in rows if r["form"] == "10-K"), None)
    latest_8k_202 = next((r for r in rows if r["form"] == "8-K" and "2.02" in r["items"]), None)

    cutoff_30d = (dt.date.fromisoformat(as_of) - dt.timedelta(days=30)).isoformat()
    recent_8k_502 = next(
        (r for r in rows
         if r["form"] == "8-K" and "5.02" in r["items"] and r["filingDate"] >= cutoff_30d),
        None,
    )
    periodic_dates = [r["filingDate"] for r in (latest_10q, latest_10k) if r]
    latest_periodic_date = max(periodic_dates) if periodic_dates else ""
    has_unfiled_10q = bool(
        latest_8k_202 and latest_8k_202["filingDate"] > latest_periodic_date
    )
    return {
        "recent_list": rows[:12],
        "latest_10q": latest_10q,
        "latest_10k": latest_10k,
        "latest_8k_202": latest_8k_202,
        "recent_8k_502": recent_8k_502,
        "has_unfiled_10q": has_unfiled_10q,
    }


def parse_index_exhibits(index_html: str) -> list[dict]:
    """解析 SEC `-index.html` 文件表，抽取正文及 `EX-99.*` 等可读 `.htm` 附件。"""
    out: list[dict] = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", index_html, flags=re.S | re.I):
        raw_cols = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.S | re.I)
        cols = [" ".join(html.unescape(re.sub(r"<[^>]+>", " ", c)).split()) for c in raw_cols]
        if len(cols) < 4 or cols[0] == "Seq":
            continue
        doc = cols[2].split()[0] if cols[2] else ""
        ftype = cols[3].upper()
        if not doc.lower().endswith((".htm", ".html", ".txt")):
            continue
        if ftype.startswith("EX-101") or doc.endswith("-index.html") or ftype in ("GRAPHIC", "XML"):
            continue
        if ftype in ("8-K", "10-Q", "10-K") or ftype.startswith("EX-99") or ftype.startswith("EX-13"):
            out.append({"seq": cols[0], "desc": cols[1], "doc": doc, "type": ftype})
    return out


def parse_filing_summary_reports(xml_text: str) -> list[tuple[str, str]]:
    """从 SEC `FilingSummary.xml` 提取核心合并财务报表（`Statements` 类 `(ShortName, HtmlFileName)`）。"""
    if not xml_text:
        return []
    root = ET.fromstring(xml_text)
    out: list[tuple[str, str]] = []
    for rep in root.findall(".//Report"):
        cat = (rep.findtext("MenuCategory") or "").strip().lower()
        name = (rep.findtext("ShortName") or "").strip()
        hfile = (rep.findtext("HtmlFileName") or "").strip()
        if cat != "statements" or not hfile:
            continue
        low = name.lower()
        if any(kw in low for kw in _SKIP_STMT_KW):
            continue
        out.append((name, hfile))
    return out


def _cap_text(txt: str, limit: int) -> str:
    if len(txt) <= limit:
        return txt
    return txt[:limit] + f"\n\n... [TRUNCATED: 原文共 {len(txt)} 字符，已按上限 {limit} 截取]"


def _fetch_8k_documents(cik_int: int, filing: dict) -> list[tuple[str, str]]:
    """拉取一份 8-K 主文与全部 EX-99.* 附件并转为干净 Markdown。"""
    acc = filing["accessionNumber"]
    acc_nodash = acc.replace("-", "")
    base = ARCHIVE_BASE.format(cik_int=cik_int, acc_nodash=acc_nodash)
    idx_url = f"{base}/{acc}-index.html"
    docs: list[dict] = []
    try:
        docs = parse_index_exhibits(_sec_get(idx_url))
    except Exception:  # noqa: BLE001
        docs = []
    if not docs and filing.get("primaryDocument"):
        docs = [{"type": filing["form"], "desc": filing["form"], "doc": filing["primaryDocument"]}]

    results: list[tuple[str, str]] = []
    for item in docs:
        raw = _sec_get(f"{base}/{item['doc']}")
        clean = _cap_text(html_to_clean_markdown(raw), _MAX_EXHIBIT_CHARS)
        title = f"{item['type']} · {item['doc']}"
        if clean:
            results.append((title, clean))
    return results


def _fetch_periodic_statements(cik_int: int, filing: dict) -> list[tuple[str, str]]:
    """拉取最新 10-Q / 10-K 的核心财务报表原表（Statements）。"""
    acc_nodash = filing["accessionNumber"].replace("-", "")
    base = ARCHIVE_BASE.format(cik_int=cik_int, acc_nodash=acc_nodash)
    summary_xml = _sec_get(f"{base}/FilingSummary.xml")
    reports = parse_filing_summary_reports(summary_xml)
    out: list[tuple[str, str]] = []
    for name, hfile in reports[:5]:
        raw = _sec_get(f"{base}/{hfile}")
        clean = _cap_text(html_to_clean_markdown(raw), _MAX_STMT_CHARS)
        if clean:
            out.append((f"{filing['form']} ({filing['reportDate']}) · {name}", clean))
    return out


def _render_filings_header(ticker: str, cik_str: str, sel: dict) -> list[str]:
    lines = [
        f"- SEC 实体：`{ticker}`（CIK `{cik_str}`）",
    ]
    if sel["has_unfiled_10q"]:
        f8 = sel["latest_8k_202"]
        lines.append(
            f"- 📌 **最新季度申报状态**：最新业绩已于 **{f8['filingDate']}** 通过 `Form 8-K (Item 2.02)` "
            f"官方披露；正式 `Form 10-Q` 尚在法定申报窗口内（上次周期性报表为 "
            f"`{(sel['latest_10q'] or sel['latest_10k'] or {}).get('form', '—')}` "
            f"@ `{(sel['latest_10q'] or sel['latest_10k'] or {}).get('filingDate', '—')}`）。"
            "以下已完整抓取官方 8-K 业绩新闻稿、CFO 评述及补充财务表原文。"
        )
    lines.append("\n### 近期 SEC 法定申报清单（filingDate <= 基准日）\n")
    lines.append("| 申报日 | 报告期 | 表格 | Items | 编号 |")
    lines.append("|---|---|---|---|---|")
    for r in sel["recent_list"]:
        items_s = ",".join(r["items"]) or "—"
        lines.append(
            f"| {r['filingDate']} | {r['reportDate'] or '—'} | {r['form']} | {items_s} | `{r['accessionNumber']}` |"
        )
    return lines


def collect_sec_filings_block(ticker: str, as_of: str) -> tuple[str, dict]:
    """为美股标的采集 SEC EDGAR 最新 8-K (Item 2.02 / 5.02) 与 10-Q/10-K 财报原文。"""
    cik = ef.cik_for(ticker)
    if not cik:
        return "", {"applicable": False, "status": "not_applicable"}
    cik_str = str(cik).zfill(10)
    cik_int = int(cik)

    submissions = _sec_get(SUBMISSIONS_URL.format(cik=cik_str), as_json=True)
    sel = select_recent_filings(submissions, as_of)
    parts = _render_filings_header(ticker, cik_str, sel)

    if sel["latest_8k_202"]:
        f8 = sel["latest_8k_202"]
        parts.append(f"\n### 最新业绩公告原文：8-K (Item 2.02) · 申报日 {f8['filingDate']}（`{f8['accessionNumber']}`）")
        for title, body in _fetch_8k_documents(cik_int, f8):
            parts.append(f"\n#### {title}\n\n{body}")

    if sel["recent_8k_502"] and (
        not sel["latest_8k_202"]
        or sel["recent_8k_502"]["accessionNumber"] != sel["latest_8k_202"]["accessionNumber"]
    ):
        f5 = sel["recent_8k_502"]
        parts.append(f"\n### 近期重大治理/高管变动公告：8-K (Item 5.02) · 申报日 {f5['filingDate']}（`{f5['accessionNumber']}`）")
        for title, body in _fetch_8k_documents(cik_int, f5):
            parts.append(f"\n#### {title}\n\n{body}")

    periodic = sel["latest_10q"] or sel["latest_10k"]
    if sel["latest_10q"] and sel["latest_10k"] and sel["latest_10k"]["filingDate"] > sel["latest_10q"]["filingDate"]:
        periodic = sel["latest_10k"]
    if periodic:
        parts.append(
            f"\n### 最新正式周期财报核心原表：{periodic['form']}（报告期 {periodic['reportDate']} · 申报日 {periodic['filingDate']}）"
        )
        for title, body in _fetch_periodic_statements(cik_int, periodic):
            parts.append(f"\n#### {title}\n\n{body}")

    return "\n".join(parts), {
        "applicable": True,
        "status": "ok",
        "cik": cik_str,
        "has_unfiled_10q": sel["has_unfiled_10q"],
        "latest_8k_202_date": (sel["latest_8k_202"] or {}).get("filingDate"),
        "latest_periodic_form": (periodic or {}).get("form"),
        "latest_periodic_date": (periodic or {}).get("filingDate"),
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 1:
        print("usage: python wb_analysis/_sec_filings.py TICKER [YYYY-MM-DD]")
        return 2
    from wb_analysis import _clock

    tk = args[0].upper()
    as_of = args[1] if len(args) >= 2 else _clock.iso_today()
    md, meta = collect_sec_filings_block(tk, as_of)
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"Markdown length: {len(md)} chars")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
