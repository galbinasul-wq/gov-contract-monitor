"""Department of War (formerly DoD) daily contracts client.

The Department of War publishes every contract award valued at $7.5M+
each business day at ~5pm ET. This is the FASTEST public source for
DoD contract awards -- USAspending has a documented 90-day delay for
DoD procurement data.

Architecture for the fetch:
  1. Pull the daily-roundup index from war.gov's RSS endpoint (this
     endpoint accepts automated requests freely).
  2. For each article, TRY to fetch directly from war.gov first.
  3. If the direct fetch fails (war.gov's CloudFront WAF actively
     blocks scrapers from cloud-provider IP ranges), FALL BACK to
     the Internet Archive's Wayback Machine, which caches war.gov
     pages and is reachable from anywhere.

Honest trade-off: the Wayback fallback path introduces a 1-3 day lag
(sometimes more, sometimes less, depending on how recently archive.org
crawled the target URL). We check the snapshot timestamp against the
article's RSS pubDate and only accept snapshots taken AFTER the article
was published, so we never parse stale content -- but we may legitimately
have to skip articles for which no fresh-enough snapshot yet exists.

Sources:
  https://www.war.gov/News/Contracts/
  https://www.war.gov/DesktopModules/ArticleCS/RSS.ashx?ContentType=400&Site=945
  https://archive.org/wayback/available?url=...   (lookup)
  https://web.archive.org/web/{TS}id_/{URL}       (raw content fetch)
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Iterator, Dict, Any, List, Optional, Tuple

import requests

try:
    from bs4 import BeautifulSoup
    _HAVE_BS4 = True
except Exception:
    _HAVE_BS4 = False

from config import CONFIG


# Browser-realistic headers (used for the direct attempt; cheap to keep in
# case war.gov ever stops blocking obvious automation).
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/121.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}

# Module-level session for connection reuse on both war.gov and archive.org.
_session: Optional[requests.Session] = None


def _get_session() -> requests.Session:
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(_HEADERS)
    return _session

_RSS_URL = (
    "https://www.war.gov/DesktopModules/ArticleCS/RSS.ashx"
    "?ContentType=400&Site=945&max={max}"
)

# Service-branch headers we expect inside each daily-roundup article.
# The page renders these as bold standalone lines.
_SERVICE_HEADERS = {
    "AIR FORCE", "ARMY", "NAVY", "MARINE CORPS", "SPACE FORCE",
    "DEFENSE LOGISTICS AGENCY", "MISSILE DEFENSE AGENCY",
    "DEFENSE INFORMATION SYSTEMS AGENCY",
    "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY",
    "DEFENSE FINANCE AND ACCOUNTING SERVICE",
    "DEFENSE THREAT REDUCTION AGENCY",
    "DEFENSE HEALTH AGENCY",
    "WASHINGTON HEADQUARTERS SERVICES",
    "U.S. SPECIAL OPERATIONS COMMAND",
    "U.S. TRANSPORTATION COMMAND",
    "U.S. CYBER COMMAND",
}

# Dollar amount with optional magnitude word.
_DOLLAR_RE = re.compile(
    r"\$\s?([\d,]+(?:\.\d+)?)\s?(billion|million|thousand)?",
    re.IGNORECASE,
)
# Last parenthesized contract-id-looking string in a paragraph.
# Examples: (FA8820-24-D-B001), (N00189-26-D-L003), (W9128Z-26-D-A012)
_CONTRACT_ID_RE = re.compile(r"\(([A-Z][A-Z0-9-]{6,})\)")

# Optional override: some contract paragraphs end with "(Awarded on May 1,
# 2026)." which is the real signing date when the announcement was batched
# (typical for Foreign Military Sales).
_AWARDED_ON_RE = re.compile(
    r"Awarded\s+on\s+([A-Z][a-z]+\.?\s+\d{1,2},?\s*\d{4})",
    re.IGNORECASE,
)


def _parse_month_day_year(s: str) -> Optional[str]:
    """Parse 'May 1, 2026' or 'Apr. 30 2026' -> 'YYYY-MM-DD'. None on failure."""
    if not s:
        return None
    s = s.strip().replace(".", "")
    for fmt in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _format_pubdate(pubdate_str: str) -> str:
    """RFC822 'Fri, 22 May 2026 21:00:00 GMT' -> '2026-05-22 (Fri)'.
    Returns the input unchanged on parse failure so we always show *something*.
    """
    if not pubdate_str:
        return ""
    try:
        dt = parsedate_to_datetime(pubdate_str)
        return dt.strftime("%Y-%m-%d (%a)")
    except Exception:
        return pubdate_str


def _strip_html(html_text: str) -> str:
    if _HAVE_BS4:
        try:
            soup = BeautifulSoup(html_text, "html.parser")
            # Drop nav/footer noise -- the article body is usually inside
            # a main / article / content region but selectors vary, so we
            # just remove obvious chrome.
            for tag in soup(["nav", "footer", "header", "script", "style", "aside"]):
                tag.decompose()
            return soup.get_text(separator="\n", strip=True)
        except Exception:
            pass
    return re.sub(r"<[^>]+>", "\n", html_text)


# ---------- RSS feed ---------------------------------------------------------

def fetch_recent_daily_articles(max_days: int = 20) -> List[Dict[str, Any]]:
    """Return up to `max_days` recent daily contract-roundup articles."""
    url = _RSS_URL.format(max=max_days)
    r = _get_session().get(url, timeout=CONFIG.request_timeout_seconds)
    r.raise_for_status()
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as e:
        print(f"  [warn] DoD RSS parse failed: {e}")
        return []

    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link  = (item.findtext("link") or "").strip()
        pub   = (item.findtext("pubDate") or "").strip()
        if not link:
            continue
        # Some feeds carry the whole article: in <description> or in
        # <content:encoded>. When present, it is the same-day text.
        body = ""
        for child in item:
            if child.tag == "description" or child.tag.endswith("}encoded"):
                if len(child.text or "") > len(body):
                    body = child.text or ""
        items.append({"title": title, "url": link, "pubdate": pub, "body": body})
    if items:
        print(f"  [info] RSS item text length: {', '.join(str(len(i['body'])) for i in items[:7])}")
    return items


# ---------- Article parsing --------------------------------------------------

def _parse_dollar(match: re.Match) -> float:
    try:
        val = float(match.group(1).replace(",", ""))
    except ValueError:
        return 0.0
    mag = (match.group(2) or "").lower()
    if mag == "billion":
        val *= 1_000_000_000
    elif mag == "million":
        val *= 1_000_000
    elif mag == "thousand":
        val *= 1_000
    return val


# ---------- What the headline amount actually is (B4) ----------
#
# DoD paragraphs lead with one dollar figure, but it is not always money
# awarded to the named company:
#   "award"           -- contract value, order or modification amount. Also
#                        undefinitized actions "not-to-exceed $X" (letter
#                        contracts / UCAs): the cap of a real production award.
#   "ceiling"         -- maximum / ceiling / ordering value of an IDIQ, BOA, BPA,
#                        or a modification that only raises a ceiling.
#   "multiple_award"  -- one shared pool for several companies
#                        ("combined $X", "multiple award", "each").
# Only "award" amounts count toward the % tiers and the $500M Big Ticket
# rule; for the other two the money obligated at award is used instead.

# Contract TYPES that contain the word "ceiling" but say nothing about the
# amount ("fixed-ceiling incentive", "ceiling-priced order").
_CEILING_TYPE_RE = re.compile(r"fixed[- ]ceiling|ceiling[- ]pric(?:e|ed)", re.IGNORECASE)
_CEILING_RE = re.compile(
    r"\bceiling\b|\bmaximum\b|ordering value|blanket purchase agreement|\bBPA\b"
    r"|ordering period|not[- ]to[- ]exceed|\bNTE\b|\bnot to exceed\b",
    re.IGNORECASE,
)
# A "maximum" DLA delivery order for a definite quantity is real money.
_DEFINITE_ORDER_RE = re.compile(r"(?<!in)definite[- ]quantity|one[- ]time[- ]buy", re.IGNORECASE)
# Undefinitized actions: "not-to-exceed" is the cap of a real award.
_UNDEFINITIZED_RE = re.compile(r"undefinitized|letter contract|un-priced|unpriced", re.IGNORECASE)
_MULTI_AWARD_RE = re.compile(
    r"multiple[- ]award|\bcombined\b|\bshared\b|\beach\b|added as an awardee",
    re.IGNORECASE,
)
_OPTIONS_RE = re.compile(
    r"(?:would|will)\s+bring\s+the\s+(?:total\s+)?cumulative\s+(?:face\s+)?value[^$]{0,80}"
    r"(\$\s?[\d,]+(?:\.\d+)?\s?(?:billion|million|thousand)?)",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.;])\s+(?=[A-Z])")


def _headline_text(paragraph: str, headline: re.Match) -> str:
    """First sentence of the paragraph plus the sentence holding the headline $."""
    sentences = _SENTENCE_SPLIT_RE.split(paragraph)
    first = sentences[0] if sentences else paragraph
    pos, own = 0, first
    for s in sentences:
        if pos <= headline.start() < pos + len(s) + 1:
            own = s
            break
        pos += len(s) + 1
    return first if own == first else f"{first} {own}"


def classify_amount(paragraph: str, headline: Optional[re.Match]) -> str:
    """Return 'award', 'ceiling' or 'multiple_award' for the headline amount."""
    if headline is None:
        return "award"
    text = _headline_text(paragraph, headline)
    # Several companies listed before "awarded" = one shared pool.
    before_awarded = re.split(r"\bawarded\b", paragraph, maxsplit=1, flags=re.IGNORECASE)[0]
    if _MULTI_AWARD_RE.search(text) or before_awarded.count(";") >= 1:
        return "multiple_award"
    clean = _CEILING_TYPE_RE.sub(" ", text)
    if _CEILING_RE.search(clean):
        if _UNDEFINITIZED_RE.search(clean) and not re.search(
                r"\bceiling\b|\bmaximum\b|ordering value|ordering period", clean, re.IGNORECASE):
            return "award"          # NTE cap of an undefinitized award
        if re.search(r"\bmaximum\b", clean, re.IGNORECASE) and _DEFINITE_ORDER_RE.search(clean) \
                and not re.search(r"\bceiling\b", clean, re.IGNORECASE):
            return "award"          # DLA "maximum" definite-quantity order
        return "ceiling"
    return "award"


def extract_obligated(paragraph: str) -> Optional[float]:
    """Money obligated at award, summed over the funding lines of the first
    sentence that says "obligated". 0.0 for "No funds will be obligated";
    None when the paragraph doesn't say."""
    for s in _SENTENCE_SPLIT_RE.split(paragraph):
        low = s.lower()
        idx = low.find("obligated")
        if idx < 0:
            continue
        if re.search(r"\bno funds\b|\bnone\b.*obligated", low[:idx + 9]):
            return 0.0
        total = sum(_parse_dollar(m) for m in _DOLLAR_RE.finditer(s[:idx]))
        return total if total > 0 else None
    return None


def extract_options_value(paragraph: str) -> Optional[float]:
    m = _OPTIONS_RE.search(paragraph)
    if not m:
        return None
    inner = _DOLLAR_RE.search(m.group(1))
    return _parse_dollar(inner) if inner else None


_ORDINALS = {w: i for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(), 1)}
_NUMBERS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}


def _count(word: str, table: Dict[str, int]) -> Optional[int]:
    word = word.lower()
    if word in table:
        return table[word]
    m = re.match(r"(\d+)", word)
    return int(m.group(1)) if m else None


_OPTION_YEAR_RE = re.compile(
    r"exercis\w*\s+(?:the\s+|an?\s+)?(\w+)\s+of\s+(\w+)\s+(?:[\w-]+\s+){0,3}options?", re.I)
_OPTION_NUM_RE = re.compile(r"option\s+(?:year|period)\s+(\w+)", re.I)


def classify_contract_kind(paragraph: str) -> str:
    """What kind of deal the announcement is, in plain words.

    New money vs. an expected continuation matters for trading: a yearly
    option renewal of a long-running contract is usually already priced in.
    """
    low = paragraph.lower()
    if re.search(r"exercis\w*\s+(?:[\w-]+\s+){0,6}options?", low):   # a new contract also
        # *mentions* option periods; only an exercise is a renewal
        m = _OPTION_YEAR_RE.search(paragraph)
        if m:
            n, total = _count(m.group(1), _ORDINALS), _count(m.group(2), _NUMBERS)
            if n and total:
                return (f"RENEWAL -- option {n} of {total} on an existing contract "
                        "(recurring, usually expected)")
        m = _OPTION_NUM_RE.search(paragraph)
        if m and (_count(m.group(1), _NUMBERS) or _count(m.group(1), _ORDINALS)):
            n = _count(m.group(1), _NUMBERS) or _count(m.group(1), _ORDINALS)
            return f"RENEWAL -- option {n} on an existing contract (recurring, usually expected)"
        return "RENEWAL -- option exercised on an existing contract (usually expected)"
    if "definitiz" in low:
        return "DEFINITIZATION -- final price for work already under way"
    if re.search(r"\bextend(?:s|ed|ing)?\s+(?:the\s+)?(?:[\w-]+\s+){0,2}(?:period|contract|services?)\b", low) \
            or re.search(r"\bbridge\s+(?:contract|extension|award|action)|\b\w+\s+bridge\s+for\b", low) \
            or re.search(r"\bextension\s+of\s+(?:the\s+)?(?:contract|period|services?)\b|\b[\w-]+-month\s+extension\b", low):
        return "EXTENSION of an existing contract (usually expected)"
    if "follow-on" in low:
        return "FOLLOW-ON -- successor to an earlier contract"
    if re.search(r"\b(?:task|delivery|call)\s+order\b", low) or "basic ordering agreement" in low \
            or re.search(r"awarded an?\s+(?:estimated\s+)?(?:\$[\d,.]+\s+)?(?:[\w-]+\s+){0,3}order\b", low):
        return "ORDER under an existing contract"
    if "modification" in low or "previously awarded" in low:
        return "ADD-ON -- change to an existing contract"
    return "NEW contract"


def _extract_contractor(paragraph: str) -> str:
    """Best-effort contractor name = text up to the first comma.

    DoD format reliably starts with: "ContractorName, City, State, has been
    awarded ..." or "ContractorName, City, State, is awarded ...". The first
    comma-separated chunk is the legal entity name.
    """
    head = paragraph.split(",", 1)[0].strip()
    # Strip leading bullet/asterisk decorations sometimes left by HTML
    return re.sub(r"^[\s\*\-]+", "", head)[:160]


def _is_contract_paragraph(p: str) -> bool:
    """Heuristic: looks like one of the DoD contract entries."""
    low = p.lower()
    if "awarded" not in low:
        return False
    if not _DOLLAR_RE.search(p):
        return False
    # Skip very short or obvious chrome paragraphs
    return 80 <= len(p) <= 4000


def parse_dod_article(html_text: str, article_url: str) -> List[Dict[str, Any]]:
    """Parse a daily contracts article into individual contract entries."""
    text = _strip_html(html_text)
    contracts: List[Dict[str, Any]] = []
    current_service = "UNKNOWN"

    # Paragraphs come out blank-line-delimited after BeautifulSoup separator.
    # Re-split on blank lines OR on tag-bracket markers, then strip.
    paragraphs = [p.strip() for p in re.split(r"\n{1,}", text) if p.strip()]

    for p in paragraphs:
        upper = p.upper().strip(":* ")
        if upper in _SERVICE_HEADERS:
            current_service = upper
            continue
        if not _is_contract_paragraph(p):
            continue

        dollar_match = _DOLLAR_RE.search(p)
        amount = _parse_dollar(dollar_match) if dollar_match else 0.0
        if amount < 1_000_000:  # safety net; DoD floor is $7.5M
            continue

        contractor = _extract_contractor(p)
        # Pick the LAST contract-id-looking token; tends to be canonical.
        cid_matches = list(_CONTRACT_ID_RE.finditer(p))
        contract_id = cid_matches[-1].group(1) if cid_matches else ""

        # Optional "Awarded on May 1, 2026" override (FMS / batched announcements)
        award_match = _AWARDED_ON_RE.search(p)
        award_date = _parse_month_day_year(award_match.group(1)) if award_match else ""

        contracts.append({
            "service": current_service,
            "contractor": contractor,
            "amount": amount,                       # headline figure, as announced
            "amount_type": classify_amount(p, dollar_match),
            "obligated_amount": extract_obligated(p),
            "options_value": extract_options_value(p),
            "contract_kind": classify_contract_kind(p),
            "contract_id": contract_id,
            "award_date": award_date,
            "description": p[:1200],
            "article_url": article_url,
        })

    return contracts


# ---------- Wayback Machine fallback ----------------------------------------
# When war.gov's WAF blocks our direct fetches (it currently does from
# cloud-provider IPs), we look up the article in the Internet Archive's
# Wayback Machine and fetch the most recent cached copy.

_WAYBACK_AVAIL_URL = "https://archive.org/wayback/available"


def _pubdate_to_wayback_ts(pubdate_str: str) -> Optional[str]:
    """RFC822 pubDate ('Thu, 22 May 2026 21:00:00 GMT') -> 'YYYYMMDDhhmmss'."""
    if not pubdate_str:
        return None
    try:
        dt = parsedate_to_datetime(pubdate_str)
        return dt.strftime("%Y%m%d%H%M%S")
    except Exception:
        return None


def _fetch_wayback_snapshot(
    article_url: str,
    min_timestamp: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Find the most recent Wayback snapshot of `article_url` and return its
    raw HTML content + the snapshot timestamp.

    If `min_timestamp` (Wayback YYYYMMDDhhmmss) is provided, snapshots taken
    BEFORE that time are rejected -- this prevents us from parsing a stale
    capture from before the article was even published.

    Returns (text, timestamp) on success, (None, None) on any failure.
    """
    # Use a plain requests session (NOT _get_session) so the browser-realistic
    # headers used for war.gov don't leak into archive.org calls.
    headers = {"User-Agent": "GovContractMonitor/1.0 (archive.org fallback)"}
    try:
        r = requests.get(
            _WAYBACK_AVAIL_URL,
            params={"url": article_url},
            headers=headers,
            timeout=CONFIG.request_timeout_seconds,
        )
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"  [warn] Wayback availability lookup failed: {e}; trying the archive directly")
        return _fetch_wayback_direct(article_url, min_timestamp, headers)

    closest = (data.get("archived_snapshots") or {}).get("closest") or {}
    if not closest.get("available"):
        print(f"  [info] no Wayback snapshot exists for {article_url}")
        return None, None

    snap_ts = str(closest.get("timestamp", ""))
    if min_timestamp and snap_ts and snap_ts < min_timestamp:
        print(
            f"  [info] Wayback snapshot {snap_ts} is older than article pub "
            f"{min_timestamp}; skipping (would parse stale content)"
        )
        return None, None

    # `id_` flag -> identity, returns original HTML as captured, no toolbar.
    raw_url = f"https://web.archive.org/web/{snap_ts}id_/{article_url}"
    try:
        r = requests.get(
            raw_url, headers=headers,
            timeout=CONFIG.request_timeout_seconds,
        )
        if r.status_code != 200:
            print(f"  [warn] Wayback raw fetch returned HTTP {r.status_code}")
            return None, None
        if len(r.text) < 1000:
            print(f"  [warn] Wayback content suspiciously small ({len(r.text)} bytes); skipping")
            return None, None
        return r.text, snap_ts
    except Exception as e:
        print(f"  [warn] Wayback raw fetch failed: {e}")
        return None, None


def _fetch_wayback_direct(article_url: str, min_timestamp: Optional[str],
                          headers: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """Second route when the availability API is down: web.archive.org itself
    redirects a request for 'now' to the newest snapshot."""
    now_ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    try:
        r = requests.get(f"https://web.archive.org/web/{now_ts}id_/{article_url}",
                         headers=headers, timeout=CONFIG.request_timeout_seconds)
    except Exception as e:
        print(f"  [warn] Wayback direct fetch failed: {e}")
        return None, None
    m = re.search(r"/web/(\d{14})", r.url)
    snap_ts = m.group(1) if m else None
    if r.status_code != 200 or not snap_ts or len(r.text) < 1000:
        print(f"  [warn] Wayback direct fetch returned HTTP {r.status_code}")
        return None, None
    if min_timestamp and snap_ts < min_timestamp:
        print(f"  [info] Wayback snapshot {snap_ts} predates the article; skipping")
        return None, None
    return r.text, snap_ts


# ---------- Public fetch (direct + fallback) --------------------------------

def fetch_article_contracts(article: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch and parse one daily-roundup article.

    `article` is the dict returned by fetch_recent_daily_articles() with at
    least 'url' and 'pubdate' keys. Tries war.gov directly, then falls back
    to the Wayback Machine if direct fetch fails.
    """
    article_url = article.get("url", "")
    pubdate = article.get("pubdate", "")
    if not article_url:
        return []

    text: Optional[str] = None
    source = "failed"

    # --- Path 0: the article text carried in the official RSS feed ---
    body = article.get("body") or ""
    # The RSS teaser is ~90 chars; a real article is longer. Email text is
    # always the whole article, whatever its length.
    if len(body) > 200 or (body and article.get("body_source") == "email"):
        rss_contracts = parse_dod_article(body, article_url)
        if rss_contracts:
            text, source = body, article.get("body_source", "rss")

    # --- Path 1: direct from war.gov ---
    if text is None and not article_url.startswith("http"):
        print(f"  [warn] no contract found in the text of {article_url}")
        return []
    if text is None:
        try:
            r = _get_session().get(
                article_url, timeout=CONFIG.request_timeout_seconds
            )
            if r.status_code == 200 and len(r.text) > 1000:
                text = r.text
                source = "direct"
            else:
                print(
                    f"  [info] direct fetch from war.gov returned "
                    f"HTTP {r.status_code} for {article_url}; trying Wayback"
                )
        except Exception as e:
            print(f"  [info] direct fetch from war.gov failed ({e}); trying Wayback")

    # --- Path 2: Wayback Machine fallback ---
    if text is None:
        min_ts = _pubdate_to_wayback_ts(pubdate)
        text, snap_ts = _fetch_wayback_snapshot(article_url, min_timestamp=min_ts)
        if text and snap_ts:
            source = f"wayback@{snap_ts}"

    if text is None:
        print(f"  [warn] article fetch failed (all paths) {article_url}")
        return []

    contracts = parse_dod_article(text, article_url)
    announce_date = _format_pubdate(pubdate)
    if contracts:
        print(f"  [info] {article_url} -> {len(contracts)} contracts via {source}")
        # Stamp the source AND the announcement date onto each contract.
        # `announce_date` = day war.gov published the daily roundup.
        # `award_date` (set in parse_dod_article) = override from "Awarded
        # on DATE" tail when the announcement was batched (FMS, etc.).
        for c in contracts:
            c["fetch_source"] = source
            c["announce_date"] = announce_date
    else:
        print(f"  [info] {article_url} -> 0 contracts parsed (via {source})")
    return contracts


# ---------- Matching against the gov watchlist ------------------------------

def match_contractor_to_watchlist(
    contractor_text: str, watchlist: List[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """Return the watchlist entry whose match_terms appear in the contractor
    text (case-insensitive substring), or None.

    Reuses the same legal-name match_terms the gov bot already uses, so a
    single watchlist drives both pipelines.
    """
    up = contractor_text.upper()
    for entry in watchlist:
        terms = entry.get("match_terms") or [entry["name"].upper()]
        for t in terms:
            if t.upper() in up:
                return entry
    return None
