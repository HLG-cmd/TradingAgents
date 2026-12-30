# lifecycle: reusable
# created: 2026-12-30
# usage: from quant.value_radar_events import EventAudit, fetch_events_for_candidates   （库；由 quant/value_radar.py 调用）
"""双市场新闻与官方公告事件排雷层（CN 东财公告 ｜ US SEC 8-K + Yahoo RSS）。

设计纪律：
1. **只审候选幸存者**：仅对通过财务排雷漏斗的 ~30–70 只候选（含金融板块递补位）运行，
   耗时 ~5 秒，按日原子缓存，绝不拖慢全市场扫描，也绝不进入历史 PIT 回测（杜绝未来函数）。
2. **红黄牌分层 + 严防否定句误杀**：
   - 🔴 `RED`（硬否决）：立案调查、行政处罚决定/事先告知、实控人留置/逮捕、重大安全事故/停产、
     财务造假/退市警示、SEC 8-K Item `4.02`（财报不可依赖/重述）/ `1.03`（破产）/ `3.01`（退市）/ `2.04`（债务违约）、
     美股 SEC/DOJ 欺诈调查或破产；
   - 🟡 `YELLOW`（显式警示徽章，不淘汰）：问询函/监管函/警示函、业绩预减/商誉减值、重大诉讼、
     大股东减持计划、SEC 8-K Item `4.01`（换审计师）/ `2.05`（重组）/ `2.06`（重大减值）/ `1.02` / `1.05`（网安事故）、
     美股诉讼/召回/高管突然离职或抛售；
   - 显式排除常规免责/正面公告（如 `"未受行政处罚"`、`"不构成重大诉讼"`、`"获.*核准"`、`"减持计划实施完毕"`、`"终止减持"`、`"不减持"`、`"lawsuit dismissed"`）。
"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import os
import re
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from quant.edgar_fundamentals import SEC_USER_AGENT, cik_for
from wb_analysis._log import log_gap

CACHE_DIR = Path(os.path.expanduser("~")) / ".tradingagents" / "cache"
EVENTS_CACHE_VER = 1
_SEC_LOCK = threading.Lock()
_SEC_LAST_TS = [0.0]


def _sec_throttle() -> None:
    import time
    with _SEC_LOCK:
        gap = time.monotonic() - _SEC_LAST_TS[0]
        if gap < 0.16:
            time.sleep(0.16 - gap)
        _SEC_LAST_TS[0] = time.monotonic()

# ── A 股官方公告红/黄牌规则与否定词护栏 ──────────────────────────────────────
_CN_RED_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("监管立案调查", re.compile(r"立案调查|立案告知书|涉嫌信息披露违法违规|涉嫌违法违规")),
    ("行政处罚", re.compile(r"行政处罚决定书|行政处罚事先告知书|市场禁入")),
    ("实控人/高管留置调查", re.compile(r"(?:实控人|实际控制人|董事长|总经理|董事|总裁).{0,8}(?:留置|逮捕|刑事拘留|被调查|立案)")),
    ("重大安全事故/停产", re.compile(r"重大安全事故|火灾事故|爆炸事故|矿难|停产整顿|责令停产")),
    ("造假/占用/退市破产", re.compile(r"财务造假|非经营性资金占用|违规担保|退市风险警示|破产清算|申请重整|被申请重整")),
)
_CN_RED_NEG = re.compile(
    r"未受|不存在|不涉及|无行政处罚|无违法违规|撤回|撤销立案|撤销.{0,8}处罚|结案|解除留置|获.{0,12}核准|恢复生产|复产|不构成"
)

_CN_YELLOW_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("监管问询/警示函", re.compile(r"监管函|关注函|问询函|警示函|通报批评|监管措施|责令改正")),
    ("业绩预减/大额减值", re.compile(r"业绩预减|业绩预亏|业绩预告修正|商誉减值|计提.{0,6}资产减值")),
    ("重大诉讼/仲裁", re.compile(r"重大诉讼|重大仲裁|被起诉|涉诉")),
    ("股东减持计划", re.compile(r"减持股份计划|减持计划预披露|减持预披露|大股东减持|拟减持")),
)
_CN_YELLOW_NEG: dict[str, re.Pattern[str]] = {
    "监管问询/警示函": re.compile(r"未受|无监管|核准|批准|批复"),
    "业绩预减/大额减值": re.compile(r"业绩预增|扭亏|向上修正|无需计提"),
    "重大诉讼/仲裁": re.compile(r"不构成重大诉讼|无重大诉讼|胜诉|撤诉|已结案|和解"),
    "股东减持计划": re.compile(r"实施完毕|实施完成|提前终止|终止减持|不减持|承诺不减持|增持|未减持"),
}

# ── 美股 SEC 8-K 官方 Item 映射 ──────────────────────────────────────────────
_SEC_8K_RED_ITEMS: dict[str, str] = {
    "4.02": "SEC 8-K 4.02 财报重述/审计不可依赖",
    "1.03": "SEC 8-K 1.03 破产或接管",
    "3.01": "SEC 8-K 3.01 退市警示/不符上市标准",
    "2.04": "SEC 8-K 2.04 债务违约/加速到期",
}
_SEC_8K_YELLOW_ITEMS: dict[str, str] = {
    "4.01": "SEC 8-K 4.01 更换审计师(核查原因)",
    "2.05": "SEC 8-K 2.05 重大重组/退出处置成本",
    "2.06": "SEC 8-K 2.06 重大资产减值",
    "1.02": "SEC 8-K 1.02 重大合同终止",
    "1.05": "SEC 8-K 1.05 重大网络安全事件",
}

# ── 美股新闻标题红/黄牌规则与否定词护栏 ──────────────────────────────────────
_US_NEWS_RED_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SEC/DOJ调查或起诉", re.compile(r"\b(?:sec|doj|ftc)\s+(?:investigati|probe|sues|charges|indict)|\bindicted\b|\bcriminal\s+charges\b", re.I)),
    ("财务造假/重述", re.compile(r"\baccounting\s+(?:fraud|scandal|irregularit)|\bfinancial\s+restatement\b|\brestate[ds]?\s+(?:its\s+)?(?:financial|earnings)", re.I)),
    ("破产重组", re.compile(r"\bchapter\s+11\b|\bfiles?\s+for\s+bankruptcy\b|\bbankruptcy\s+filing\b", re.I)),
)
_US_NEWS_RED_NEG = re.compile(
    r"\b(?:dismissed|dropped|cleared|closed\s+investigation|ends?\s+probe|no\s+wrongdoing|avoids?\s+bankruptcy|not\s+bankrupt|settled)\b",
    re.I,
)
_US_NEWS_YELLOW_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("集体诉讼/反垄断", re.compile(r"\bclass\s+action\b|\bantitrust\s+(?:suit|lawsuit|probe|action)|\bsubpoena\b|\bshareholder\s+lawsuit\b", re.I)),
    ("高管异动/大额抛售", re.compile(r"\b(?:ceo|cfo)\s+(?:resigns?|steps?\s+down|ousted|fired|exits?|sells?\s+\d+%)|\binsider\s+dumps?\b", re.I)),
    ("产品召回/安全事故", re.compile(r"\bmassive\s+recall\b|\bfda\s+(?:warning|recall)\b|\bdata\s+breach\b|\bcyberattack\b|\bplant\s+explosion\b", re.I)),
)
_US_NEWS_YELLOW_NEG = re.compile(
    r"\b(?:dismissed|wins?\s+lawsuit|settled|resolves?|no\s+material|routine\s+10b5-1|planned\s+retirement)\b",
    re.I,
)


@dataclass(frozen=True)
class EventAudit:
    """单只标的近 90 天事件排雷结论（纯数据对象）。"""

    status: str                             # "CLEAR" | "YELLOW" | "RED" | "UNCHECKED"
    red_flags: tuple[str, ...] = ()
    yellow_flags: tuple[str, ...] = ()
    checked_sources: tuple[str, ...] = ()
    checked_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EventAudit:
        return cls(
            status=str(d.get("status") or "UNCHECKED"),
            red_flags=tuple(d.get("red_flags") or ()),
            yellow_flags=tuple(d.get("yellow_flags") or ()),
            checked_sources=tuple(d.get("checked_sources") or ()),
            checked_count=int(d.get("checked_count") or 0),
        )


def _in_window(date_str: str, as_of: str, lookback_days: int) -> bool:
    """严格日期窗口校验：`as_of - lookback_days <= date_str <= as_of`（纯函数，杜绝未来信息）。"""
    if not date_str or len(date_str) < 10:
        return False
    try:
        d = dt.date.fromisoformat(date_str[:10])
        ref = dt.date.fromisoformat(as_of[:10])
        return (ref - dt.timedelta(days=lookback_days)) <= d <= ref
    except ValueError:
        return False


def classify_cn_announcements(
    items: list[dict[str, Any]], as_of: str, *, lookback_days: int = 90
) -> EventAudit:
    """纯函数：对东财 A 股官方公告列表执行红/黄牌事件分类（含否定词护栏）。"""
    reds: list[str] = []
    yellows: list[str] = []
    checked = 0
    for it in items or []:
        nd = str(it.get("notice_date") or "")[:10]
        if not _in_window(nd, as_of, lookback_days):
            continue
        checked += 1
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        short_t = title if len(title) <= 44 else title[:42] + "…"
        matched_red = False
        if not _CN_RED_NEG.search(title):
            for label, pat in _CN_RED_RULES:
                if pat.search(title):
                    reds.append(f"[{nd}] {label}: {short_t}")
                    matched_red = True
                    break
        if matched_red:
            continue
        for label, pat in _CN_YELLOW_RULES:
            if pat.search(title):
                neg = _CN_YELLOW_NEG.get(label)
                if neg and neg.search(title):
                    continue
                yellows.append(f"[{nd}] {label}: {short_t}")
                break

    reds = list(dict.fromkeys(reds))[:4]
    yellows = list(dict.fromkeys(yellows))[:4]
    status = "RED" if reds else ("YELLOW" if yellows else "CLEAR")
    return EventAudit(
        status=status,
        red_flags=tuple(reds),
        yellow_flags=tuple(yellows),
        checked_sources=("eastmoney_ann",),
        checked_count=checked,
    )


def classify_us_events(
    sec_8k_items: list[tuple[str, str]],
    news_items: list[tuple[str, str]],
    as_of: str,
    *,
    lookback_days: int = 90,
    news_days: int = 30,
    sources: tuple[str, ...] = ("sec_8k", "yahoo_rss"),
) -> EventAudit:
    """纯函数：合并美股 SEC 8-K 官方条目与近 30 天新闻标题进行红/黄牌事件分类。"""
    reds: list[str] = []
    yellows: list[str] = []
    checked = 0

    for fdate, raw_items in sec_8k_items or []:
        if not _in_window(fdate, as_of, lookback_days):
            continue
        checked += 1
        tokens = [t.strip() for t in re.split(r"[,;\s]+", str(raw_items or "")) if t.strip()]
        for code in tokens:
            if code in _SEC_8K_RED_ITEMS:
                reds.append(f"[{fdate[:10]}] {_SEC_8K_RED_ITEMS[code]}")
            elif code in _SEC_8K_YELLOW_ITEMS:
                yellows.append(f"[{fdate[:10]}] {_SEC_8K_YELLOW_ITEMS[code]}")

    for pdate, title in news_items or []:
        if not _in_window(pdate, as_of, news_days):
            continue
        checked += 1
        clean_t = str(title or "").strip()
        if not clean_t:
            continue
        short_t = clean_t if len(clean_t) <= 64 else clean_t[:62] + "…"
        matched_red = False
        if not _US_NEWS_RED_NEG.search(clean_t):
            for label, pat in _US_NEWS_RED_RULES:
                if pat.search(clean_t):
                    reds.append(f"[{pdate[:10]}] {label}: {short_t}")
                    matched_red = True
                    break
        if matched_red:
            continue
        if not _US_NEWS_YELLOW_NEG.search(clean_t):
            for label, pat in _US_NEWS_YELLOW_RULES:
                if pat.search(clean_t):
                    yellows.append(f"[{pdate[:10]}] {label}: {short_t}")
                    break

    reds = list(dict.fromkeys(reds))[:4]
    yellows = list(dict.fromkeys(yellows))[:4]
    status = "RED" if reds else ("YELLOW" if yellows else ("CLEAR" if sources else "UNCHECKED"))
    return EventAudit(
        status=status,
        red_flags=tuple(reds),
        yellow_flags=tuple(yellows),
        checked_sources=sources,
        checked_count=checked,
    )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError as exc:
                log_gap("value_radar_events.tmp_cleanup", exc)


def _fetch_cn_event_one(ticker: str, as_of: str) -> EventAudit:
    """拉取单只 A 股近 90 天东财官方交易所公告并判定红/黄牌。"""
    code6 = re.sub(r"\D", "", ticker)[:6]
    if len(code6) != 6:
        return EventAudit(status="UNCHECKED")
    url = (
        "https://np-anotice-stock.eastmoney.com/api/security/ann?"
        + urllib.parse.urlencode({
            "sr": "-1", "page_size": "30", "page_index": "1",
            "ann_type": "A", "stock_list": code6,
        })
    )
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"}
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        items = (data.get("data") or {}).get("list") or []
        return classify_cn_announcements(items, as_of)
    except (OSError, ValueError, TypeError) as exc:
        log_gap(f"value_radar_events.cn_ann.{ticker}", exc)
        return EventAudit(status="UNCHECKED")


def _parse_rss_pubdate(raw: str) -> str:
    if not raw:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        return parsed.date().isoformat()
    except (ValueError, TypeError):
        return raw[:10] if len(raw) >= 10 else ""


def _fetch_us_event_one(ticker: str, as_of: str) -> EventAudit:
    """拉取单只美股 SEC EDGAR 8-K 官方条目 + Yahoo Finance RSS 标题并判定红/黄牌。"""
    sec_rows: list[tuple[str, str]] = []
    news_rows: list[tuple[str, str]] = []
    sources: list[str] = []

    cik = cik_for(ticker)
    if cik:
        cik10 = str(cik).zfill(10)
        url = f"https://data.sec.gov/submissions/CIK{cik10}.json"
        req = urllib.request.Request(url, headers={"User-Agent": SEC_USER_AGENT})
        try:
            _sec_throttle()
            with urllib.request.urlopen(req, timeout=12) as resp:
                sub = json.loads(resp.read().decode("utf-8", errors="replace"))
            rec = (sub.get("filings") or {}).get("recent") or {}
            forms = rec.get("form") or []
            dates = rec.get("filingDate") or []
            items_arr = rec.get("items") or []
            for i, f in enumerate(forms):
                if f in ("8-K", "8-K/A") and i < len(dates):
                    raw_it = items_arr[i] if i < len(items_arr) else ""
                    if isinstance(raw_it, list):
                        raw_it = ",".join(str(x) for x in raw_it)
                    sec_rows.append((str(dates[i])[:10], str(raw_it or "")))
            sources.append("sec_8k")
        except (OSError, ValueError, TypeError) as exc:
            log_gap(f"value_radar_events.sec_8k.{ticker}", exc)

    rss_url = (
        "https://feeds.finance.yahoo.com/rss/2.0/headline?"
        + urllib.parse.urlencode({"s": ticker, "region": "US", "lang": "en-US"})
    )
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            root = ET.fromstring(resp.read().decode("utf-8", errors="replace"))
        for it in root.findall(".//item")[:25]:
            pd_s = _parse_rss_pubdate(it.findtext("pubDate") or "")
            tt = (it.findtext("title") or "").strip()
            if pd_s and tt:
                news_rows.append((pd_s, tt))
        sources.append("yahoo_rss")
    except (OSError, ET.ParseError, ValueError) as exc:
        log_gap(f"value_radar_events.us_rss.{ticker}", exc)

    if not sources:
        return EventAudit(status="UNCHECKED")
    return classify_us_events(sec_rows, news_rows, as_of, sources=tuple(sources))


def _events_cache_path(as_of: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / f"radar_events_{as_of}.json"


def _prune_old_event_caches(keep_name: str) -> None:
    if not CACHE_DIR.is_dir():
        return
    import time
    cutoff = time.time() - 7 * 86400
    removed = 0
    for f in sorted(CACHE_DIR.glob("radar_events_*.json")):
        if f.name == keep_name or removed >= 15:
            continue
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError as exc:
            log_gap("value_radar_events.prune", exc)


def fetch_events_for_candidates(
    candidates: list[tuple[str, str]],
    as_of: str,
    *,
    refresh: bool = False,
) -> dict[tuple[str, str], EventAudit]:
    """为候选列表 `[(market, ticker), ...]` 并发执行官方公告/8-K/新闻事件排雷（按日缓存）。"""
    unique = list(dict.fromkeys((m.upper(), t) for m, t in candidates))
    if not unique:
        return {}
    cpath = _events_cache_path(as_of)
    cached_map: dict[str, dict[str, Any]] = {}
    if not refresh and cpath.is_file():
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if raw.get("ver") == EVENTS_CACHE_VER and raw.get("as_of") == as_of:
                cached_map = dict(raw.get("items") or {})
        except (OSError, ValueError, TypeError) as exc:
            log_gap("value_radar_events.cache_read", exc)

    out: dict[tuple[str, str], EventAudit] = {}
    missing: list[tuple[str, str]] = []
    for mkt, tk in unique:
        k = f"{mkt}:{tk}"
        if k in cached_map and cached_map[k].get("status") != "UNCHECKED":
            out[(mkt, tk)] = EventAudit.from_dict(cached_map[k])
        else:
            missing.append((mkt, tk))

    if missing:
        print(f"  [事件排雷] 核验 {len(missing)} 只候选近90天公告/SEC 8-K/新闻...", flush=True)
        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = {
                ex.submit(_fetch_cn_event_one if mkt == "CN" else _fetch_us_event_one, tk, as_of): (mkt, tk)
                for mkt, tk in missing
            }
            for fut in as_completed(futs):
                mkt, tk = futs[fut]
                audit = fut.result()
                out[(mkt, tk)] = audit
                if audit.status != "UNCHECKED":
                    cached_map[f"{mkt}:{tk}"] = audit.to_dict()
        try:
            _prune_old_event_caches(cpath.name)
            _atomic_write_json(cpath, {"ver": EVENTS_CACHE_VER, "as_of": as_of, "items": cached_map})
        except OSError as exc:
            log_gap("value_radar_events.cache_save", exc)
    return out
