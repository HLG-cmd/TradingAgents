"""Reddit feed fetcher for ticker-specific discussion posts.

Default path uses Reddit's public Atom ``/new.rss`` feed
(``reddit.com/r/{sub}/new.rss``, or multireddit ``r/s1+s2/new.rss`` to span
all default subreddits in a single HTTP request) and filters entries client-side
by standalone ticker token. Both ``/search.json`` (#862) and ``/search.rss``
now return ``HTTP 403`` for unauthenticated clients while consuming the IP
rate-limit bucket, so neither is probed by default. On a 429 we back off once
(honouring ``Retry-After`` or ``x-ratelimit-reset``). RSS lacks score / comment
counts, so those posts are marked and the formatter omits the metrics rather
than printing fake zeros.

A fetch that fails is reported as ``<unavailable>``, never as "no posts found":
the two are different claims, and passing a rate-limited fetch off as silence
hands the sentiment analyst a signal that was never observed (#1295).

No API key required. Returns formatted plaintext blocks ready for prompt
injection and degrades gracefully — returns a placeholder string rather than
raising, so callers never special-case missing data.
"""

from __future__ import annotations

import html
import http.client
import json
import logging
import random
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .date_window import in_window
from .symbol_utils import crypto_base

logger = logging.getLogger(__name__)


def _within_window(posts, start_date, end_date):
    """Keep only posts published in [start_date, end_date] (look-ahead safe).

    No window (both None) leaves the list untouched for live callers. A post with
    no ``created_utc`` epoch is dropped in a historical window (#1220).
    """
    if not (start_date and end_date):
        return posts
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo("America/New_York")
    except Exception:
        tz = None
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=tz)
    end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=tz)
    kept = []
    for p in posts:
        ts = p.get("created_utc")
        created = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else None
        if in_window(created, start_dt, end_dt):
            kept.append(p)
    return kept

_API = "https://www.reddit.com/r/{sub}/search.json?{qs}"
# Reddit now returns HTTP 403 ("reddit.com: forbidden") on unauthenticated
# /search.rss as well as /search.json, while still burning the per-IP rate-limit
# budget. Public /new.rss feeds remain open (both per-subreddit and
# multireddit `+` form), so fetch /new.rss and filter client-side by ticker.
_NEW_RSS = "https://www.reddit.com/r/{sub}/new.rss?limit={limit}"
_FEED_LIMIT = 100
# A descriptive, identified User-Agent (per Reddit's API etiquette). Reddit
# blocks generic/anonymous tokens like bare "Mozilla/5.0" or "curl/…" but
# serves /new.rss cleanly to this identified UA.
_UA = "tradingagents/0.2 (+https://github.com/TauricResearch/TradingAgents)"
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def _ticker_pattern(ticker: str) -> re.Pattern[str]:
    """Match ``$TICKER`` or ``TICKER`` as a standalone token (case-insensitive)."""
    return re.compile(
        rf"(?<![A-Za-z0-9])\$?{re.escape(ticker)}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )

# Default subreddits ordered roughly by signal density for ticker-specific
# discussion. wallstreetbets has the most volume but most noise; stocks /
# investing trend more measured. Caller can override.
DEFAULT_SUBREDDITS = ("wallstreetbets", "stocks", "investing")


def _search_qs(ticker: str, limit: int) -> str:
    return urlencode({
        "q": ticker,
        "restrict_sr": "on",
        "sort": "new",
        "t": "week",  # last 7 days
        "limit": limit,
    })


def _iso_to_timestamp(iso_str: str | None) -> float | None:
    """Parse an Atom ``published`` timestamp to a UTC epoch, or None."""
    if not iso_str:
        return None
    try:
        normalized = iso_str[:-1] + "+00:00" if iso_str.endswith("Z") else iso_str
        return datetime.fromisoformat(normalized).timestamp()
    except (ValueError, TypeError):
        return None


def _strip_html(content: str) -> str:
    """Reduce the HTML body Reddit embeds in an Atom entry to plain text."""
    if not content:
        return ""
    # Reddit wraps the real selftext between SC_OFF / SC_ON markers.
    if "<!-- SC_OFF -->" in content and "<!-- SC_ON -->" in content:
        content = content.split("<!-- SC_OFF -->")[1].split("<!-- SC_ON -->")[0]
    text = re.sub(r"<[^>]+>", " ", content)
    return " ".join(html.unescape(text).split())


# Headerless-429 backoff when Reddit gives no Retry-After. Measured against
# /r/{sub}/search.rss, a retry still 429s at 8s, 10s and 30s of spacing and
# succeeds at 60s, so a shorter wait spends the one retry on a request that
# cannot succeed (#1295). Jittered so several analyses sharing an IP don't
# retry in lockstep and re-collide on the limit.
_RETRY_FALLBACK_SECONDS = 60.0

# Deferred retry, paid at the END of the run to subreddits that failed — not the
# 60s in-request backoff above. Measured 2026-11-09 against /r/stocks/search.rss:
# back-to-back requests 429 on the 4th and the 5th returns 200 within ~1s, so a
# 429 is a *shallow* burst limit, not an exhausted per-IP budget. The previous
# "one failure ⇒ retry nothing further" rule therefore threw away two of the
# three subreddits on a single transient 429 (NVDA 2026-11-09: wallstreetbets
# ok, stocks + investing marked unavailable). A short deferred pass recovers
# them without spending the expensive 60s backoff twice.
_DEFERRED_RETRY_SECONDS = 3.0


def _render_sub_block(sub: str, ticker: str, posts: list[dict]) -> str:
    """Format one subreddit's posts as a plaintext block."""
    via_rss = any(p.get("source") == "rss" for p in posts)
    header = f"r/{sub} — {len(posts)} recent posts mentioning {ticker.upper()}"
    header += " (via RSS feed; scores/comments unavailable):" if via_rss else ":"
    lines = [header]
    for p in posts:
        title = (p.get("title") or "").replace("\n", " ").strip()
        score = p.get("score")
        comments = p.get("num_comments")
        created = p.get("created_utc")
        created_str = (
            time.strftime("%Y-%m-%d", time.gmtime(created)) if created else "?"
        )
        # Score / comment counts are absent on the RSS fallback path —
        # show them only when present rather than printing fake zeros.
        meta = created_str
        if score is not None and comments is not None:
            meta += f" · {score:>4}↑ · {comments:>3}c"
        selftext = (p.get("selftext") or "").replace("\n", " ").strip()
        if len(selftext) > 240:
            selftext = selftext[:240] + "…"
        lines.append(
            f"  [{meta}] {title}"
            + (f"\n    body excerpt: {selftext}" if selftext else "")
        )
    return "\n".join(lines)


def _jitter(seconds: float, frac: float = 0.2) -> float:
    """Return ``seconds`` with +/-``frac`` random jitter, to desynchronize
    concurrent runs pacing against the same per-IP limit."""
    return seconds * (1.0 + random.uniform(-frac, frac))


def _retry_after_seconds(exc: HTTPError) -> float | None:
    """Seconds to wait from a 429's ``Retry-After`` or ``x-ratelimit-reset``.

    Capped at 60s to match ``_RETRY_FALLBACK_SECONDS``. Returns ``None`` only
    when neither header is present and parseable; ``0`` returns ``0.0``.
    """
    headers = getattr(exc, "headers", None)
    if not headers:
        return None
    try:
        val = headers.get("Retry-After")
        if val is not None:
            return min(float(val), 60.0)
        reset = headers.get("x-ratelimit-reset")
        if reset is not None:
            secs = float(reset)
            return min(secs + 1.0 if secs > 0 else 0.0, 60.0)
        return None
    except (ValueError, TypeError, AttributeError):
        return None


# Reddit search feeds are small (a page of results); cap the read so a
# compromised or misbehaving endpoint can't stream an unbounded body into
# memory before we parse it. Overflow raises http.client.HTTPException, which
# both fetch paths already treat as a failed fetch (degrade to empty / RSS).
_MAX_FEED_BYTES = 5 * 1024 * 1024


def _read_capped(resp) -> bytes:
    """Read a response body bounded to ``_MAX_FEED_BYTES``, raising on overflow."""
    data = resp.read(_MAX_FEED_BYTES + 1)
    if len(data) > _MAX_FEED_BYTES:
        raise http.client.HTTPException(
            f"Reddit feed exceeded {_MAX_FEED_BYTES} bytes; refusing to parse"
        )
    return data


def _extract_entry_post(entry: ET.Element) -> tuple[str, dict]:
    """Extract normalized ``(subreddit_lower, post_dict)`` from an Atom entry."""
    cat_el = entry.find("atom:category", _ATOM_NS)
    sub_name = (cat_el.attrib.get("term", "") if cat_el is not None else "").strip().lower()
    title_el = entry.find("atom:title", _ATOM_NS)
    published_el = entry.find("atom:published", _ATOM_NS)
    content_el = entry.find("atom:content", _ATOM_NS)
    return sub_name, {
        "title": (title_el.text if title_el is not None else "") or "",
        "score": None,
        "num_comments": None,
        "created_utc": _iso_to_timestamp(
            published_el.text if published_el is not None else None
        ),
        "selftext": _strip_html(content_el.text if content_el is not None else ""),
        "source": "rss",
    }


def _fetch_atom_root(
    url: str,
    label: str,
    timeout: float,
    _retry: bool = True,
) -> ET.Element | None:
    """Fetch an Atom feed URL once, retrying 429s with header/fallback backoff."""
    req = Request(url, headers={"User-Agent": _UA})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return ET.fromstring(_read_capped(resp))
    except HTTPError as exc:
        if exc.code == 429 and _retry:
            retry_after = _retry_after_seconds(exc)
            wait = retry_after if retry_after is not None else _jitter(_RETRY_FALLBACK_SECONDS)
            logger.warning(
                "Reddit RSS 429 for %s — backing off %.1fs then retrying once",
                label, wait,
            )
            time.sleep(wait)
            return _fetch_atom_root(url, label, timeout, _retry=False)
        logger.warning("Reddit RSS fetch failed for %s: %s", label, exc)
        return None
    except (OSError, http.client.HTTPException, ET.ParseError) as exc:
        # OSError covers URLError/TimeoutError/connection resets; HTTPException
        # covers chunked-transfer errors (IncompleteRead/BadStatusLine, #1024).
        logger.warning("Reddit RSS fetch failed for %s: %s", label, exc)
        return None


def _post_matches(pattern: re.Pattern[str], post: dict) -> bool:
    return bool(pattern.search(post["title"]) or pattern.search(post["selftext"]))


def _fetch_subreddit_rss(
    ticker: str,
    sub: str,
    limit: int,
    timeout: float,
    _retry: bool = True,
) -> list[dict] | None:
    """Default path: parse public ``/new.rss`` for a subreddit and filter by ticker.

    Uses ``/r/{sub}/new.rss`` rather than ``/search.rss`` because Reddit now
    returns ``HTTP 403 Forbidden`` on unauthenticated ``/search.rss`` while
    still deducting from the per-IP rate-limit quota. Returns ``[]`` on empty
    match and ``None`` on fetch failure (#1295).
    """
    url = _NEW_RSS.format(sub=sub, limit=_FEED_LIMIT)
    root = _fetch_atom_root(url, f"r/{sub} · {ticker}", timeout, _retry=_retry)
    if root is None:
        return None
    pat = _ticker_pattern(ticker)
    posts = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        _, post = _extract_entry_post(entry)
        if _post_matches(pat, post):
            posts.append(post)
            if len(posts) >= limit:
                break
    return posts


def _fetch_multireddit_rss(
    ticker: str,
    subreddits: list[str],
    limit_per_sub: int,
    timeout: float,
    _retry: bool = True,
) -> dict[str, list[dict]] | None:
    """Fetch multiple subreddits in one ``r/s1+s2/new.rss`` Atom request."""
    joined = "+".join(subreddits)
    url = _NEW_RSS.format(sub=joined, limit=_FEED_LIMIT)
    root = _fetch_atom_root(url, f"r/{joined} · {ticker}", timeout, _retry=_retry)
    if root is None:
        return None
    pat = _ticker_pattern(ticker)
    buckets: dict[str, list[dict]] = {s.lower(): [] for s in subreddits}
    for entry in root.findall("atom:entry", _ATOM_NS):
        sub_name, post = _extract_entry_post(entry)
        bucket = buckets.get(sub_name)
        if bucket is not None and len(bucket) < limit_per_sub and _post_matches(pat, post):
            bucket.append(post)
    return buckets


def _fetch_subreddit_json(
    ticker: str,
    sub: str,
    limit: int,
    timeout: float,
) -> list[dict]:
    """Richer JSON search path (carries score / comment counts).

    Reddit's WAF currently returns ``403 Blocked`` on this endpoint for
    non-OAuth clients (issue #862), so it is NOT used by default — calling it on
    every request only doubled our volume against the per-IP rate limit and
    triggered 429s on the RSS fallback. Kept for the day the WAF relaxes or an
    OAuth token is wired in; degrades to RSS on failure.
    """
    url = _API.format(sub=sub, qs=_search_qs(ticker, limit))
    req = Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            payload = json.loads(_read_capped(resp))
        children = (payload.get("data") or {}).get("children") or []
        return [c.get("data", {}) for c in children if isinstance(c, dict)]
    except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
        logger.warning(
            "Reddit JSON fetch failed for r/%s · %s: %s — falling back to RSS feed.",
            sub, ticker, exc,
        )
        return _fetch_subreddit_rss(ticker, sub, limit, timeout)


def _fetch_subreddit(
    ticker: str,
    sub: str,
    limit: int,
    timeout: float,
    _retry: bool = True,
) -> list[dict] | None:
    """Fetch one subreddit, RSS-first. ``None`` means the fetch failed.

    The JSON search endpoint is reliably WAF-blocked (403) for public clients,
    so we go straight to the RSS feed — which serves our identified User-Agent
    reliably — halving our request volume against Reddit's per-IP rate limit.
    """
    return _fetch_subreddit_rss(ticker, sub, limit, timeout, _retry=_retry)


_DEFAULT_FETCH_SUBREDDIT = _fetch_subreddit


def _summarize_empty_total(
    ticker: str,
    subreddits: list[str],
    unavailable: list[str],
) -> str:
    """Format the summary when zero posts qualified across all subreddits."""
    searched = [s for s in subreddits if s not in unavailable]
    if not searched:
        return (
            f"<Reddit unavailable: every source failed to fetch "
            f"({', '.join(f'r/{s}' for s in unavailable)}); this is not an "
            f"absence of discussion>"
        )
    summary = (
        f"<no Reddit posts found mentioning {ticker.upper()} across "
        f"{', '.join(f'r/{s}' for s in searched)} in the past 7 days>"
    )
    if unavailable:
        summary += (
            f"\n<unavailable (fetch failed): "
            f"{', '.join(f'r/{s}' for s in unavailable)}>"
        )
    return summary


def _render_sub_entries(
    sub: str,
    ticker: str,
    fetched: list[dict],
    start_date: str | None,
    end_date: str | None,
) -> tuple[str, int]:
    """Window-filter and render one subreddit's fetched posts."""
    posts = _within_window(fetched, start_date, end_date)
    block = (
        _render_sub_block(sub, ticker, posts)
        if posts
        else f"r/{sub}: <no posts found mentioning {ticker.upper()} in the past 7 days>"
    )
    return block, len(posts)


def fetch_reddit_posts(
    ticker: str,
    subreddits: Iterable[str] = DEFAULT_SUBREDDITS,
    limit_per_sub: int = 5,
    timeout: float = 10.0,
    inter_request_delay: float = 1.0,
    start_date: str | None = None,
    end_date: str | None = None,
) -> str:
    """Fetch recent Reddit posts mentioning ``ticker`` across finance
    subreddits and return them as a formatted plaintext block.

    ``inter_request_delay`` paces the (now RSS-only) per-subreddit requests to
    stay under Reddit's public per-IP rate limit; combined with the RSS-first
    path it makes 429s rare even when several analyses run back-to-back.

    When ``start_date``/``end_date`` (yyyy-mm-dd) are given, posts are trimmed to
    that window so a historical run does not leak current discussion into a
    backtest (#1220).
    """
    # Crypto reaches us as a Yahoo pair (BTC-USD); search Reddit for the base
    # ("BTC") so the query actually matches discussion instead of near-nothing.
    ticker = crypto_base(ticker) or ticker
    subreddits = list(subreddits)

    if len(subreddits) > 1 and _fetch_subreddit is _DEFAULT_FETCH_SUBREDDIT:
        multi = _fetch_multireddit_rss(ticker, subreddits, limit_per_sub, timeout, _retry=True)
        if multi is not None:
            blocks = []
            total_posts = 0
            for sub in subreddits:
                block, count = _render_sub_entries(
                    sub, ticker, multi.get(sub.lower(), []), start_date, end_date
                )
                blocks.append(block)
                total_posts += count
            if total_posts == 0:
                return _summarize_empty_total(ticker, subreddits, [])
            return "\n\n".join(blocks)

    blocks = []
    total_posts = 0
    unavailable = []
    allow_retry = True
    pending: list[tuple[int, str]] = []
    for i, sub in enumerate(subreddits):
        if i > 0 and inter_request_delay:
            time.sleep(_jitter(inter_request_delay))
        fetched = _fetch_subreddit(ticker, sub, limit_per_sub, timeout, _retry=allow_retry)
        if fetched is None:
            allow_retry = False
            unavailable.append(sub)
            blocks.append(f"r/{sub}: <unavailable: fetch failed, not an absence of posts>")
            pending.append((len(blocks) - 1, sub))
            continue
        block, count = _render_sub_entries(sub, ticker, fetched, start_date, end_date)
        total_posts += count
        blocks.append(block)

    for idx, name in pending:
        time.sleep(_jitter(_DEFERRED_RETRY_SECONDS))
        retried = _fetch_subreddit(ticker, name, limit_per_sub, timeout, _retry=False)
        if retried is None:
            continue
        if name in unavailable:
            unavailable.remove(name)
        block, count = _render_sub_entries(name, ticker, retried, start_date, end_date)
        total_posts += count
        blocks[idx] = block

    if total_posts == 0:
        return _summarize_empty_total(ticker, subreddits, unavailable)
    return "\n\n".join(blocks)
