"""DoD daily contracts monitor entrypoint.

Polls the Department of War's daily contracts RSS feed, parses each
day's roundup article, matches contracts against the gov watchlist by
contractor name, and alerts using the same market-cap tier thresholds
as the USAspending bot.

Why this exists: USAspending data for DoD has a documented 90-day
publication delay. The defense.gov / war.gov daily contracts page
publishes same-day at 5pm ET. For DoD-heavy watchlist names this
collapses 90+ days of lag to same-day signal.

Usage:  python dod_monitor.py --once
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from typing import Dict, Any, Optional

from config import CONFIG
from watchlist import WATCHLIST
from dod_news import (
    fetch_recent_daily_articles,
    fetch_article_contracts,
    match_contractor_to_watchlist,
)
from market_data import get_market_cap  # reused from gov bot
from state import (
    is_seen_dod_contract,
    mark_seen_dod_contract,
    record_dod_alert,
    record_dod_scan,
    mark_dod_article_parsed, is_dod_article_parsed,
)
import alerts as alerts_mod
import registry


# Max number of daily articles to consider per run. The cron runs daily,
# so 7 covers a week of buffer in case of missed runs or weekend gaps.
_MAX_ARTICLES_PER_RUN = 7

# Absolute-dollar floor that overrides the % rule. A $500M+ DoD contract
# is newsworthy even when it's a small % of a mega-cap prime's value.
_ABSOLUTE_BIG_TICKET_USD = 500_000_000.0


def _classify_tier(ratio_pct: float, amount: float) -> Optional[str]:
    """Return the tier label, or None if below the alert threshold.

    Same % thresholds as the gov bot, plus a separate absolute-size tier:
      >= 4.5%                 -> 'Big Impact'
      >= 3.0%                 -> 'Important'
      >= $500M (and < 3.0%)   -> 'Big Ticket'  (large in dollars, small vs. market cap)
      >= 1.0%                 -> 'Regular'
    """
    big_pct = CONFIG.tier_big_impact_threshold * 100
    imp_pct = CONFIG.tier_important_threshold * 100
    mat_pct = CONFIG.material_ratio_threshold * 100

    if ratio_pct >= big_pct:
        return "Big Impact"
    if ratio_pct >= imp_pct:
        return "Important"
    if amount >= _ABSOLUTE_BIG_TICKET_USD:
        return "Big Ticket"
    if ratio_pct >= mat_pct:
        return "Regular"
    return None


def _dedup_key(c: Dict[str, Any]) -> str:
    """Stable per-contract key. Prefer the canonical contract id when
    present; otherwise fall back to (article_url, contractor, amount)
    which is also stable across re-runs of the same scan.
    """
    if c.get("contract_id"):
        return f"dod::{c['contract_id']}"
    return (
        f"dod::{c.get('article_url','')}::"
        f"{c.get('contractor','')[:60]}::{int(c.get('amount',0))}"
    )


def evaluate_contract(
    contract: Dict[str, Any], watchlist_entry: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Apply market-cap-tier rule. Return an alert dict or None."""
    ticker = watchlist_entry["ticker"]
    company = watchlist_entry["name"]
    amount = float(contract.get("amount") or 0)
    if amount <= 0:
        return None

    # B4: a ceiling or a shared multiple-award pool is not money awarded to
    # this company. Only "award" amounts count; otherwise the money obligated
    # at award (0 when unknown) is what goes against the thresholds.
    amount_type = contract.get("amount_type") or "award"
    obligated = contract.get("obligated_amount")
    tier_amount = amount if amount_type == "award" else float(obligated or 0)

    market_cap = get_market_cap(ticker)
    if not market_cap or market_cap <= 0:
        # Without a market cap we can't apply the % rule, but a very
        # large DoD contract is still alert-worthy on its own.
        if tier_amount >= _ABSOLUTE_BIG_TICKET_USD:
            tier = "Big Ticket"
            ratio_pct = 0.0
        else:
            return None
    else:
        ratio_pct = (tier_amount / market_cap) * 100.0
        tier = _classify_tier(ratio_pct, tier_amount)
        if tier is None:
            # Below 1% of market cap and below $500M: noise, even for
            # include_when_large companies (that flag only widens the
            # cap bands in the USAspending bot, never the thresholds).
            return None

    return {
        "ticker": ticker,
        "company": company,
        "amount": amount,
        "amount_type": amount_type,
        "obligated_amount": obligated,
        "options_value": contract.get("options_value"),
        "contract_kind": contract.get("contract_kind", ""),
        "market_cap": market_cap or 0,
        "ratio_pct": ratio_pct,
        "tier": tier,
        "service": contract.get("service", "UNKNOWN"),
        "contractor_as_announced": contract.get("contractor", ""),
        "contract_id": contract.get("contract_id", ""),
        "announce_date": contract.get("announce_date", ""),
        "award_date": contract.get("award_date", ""),
        "description": contract.get("description", ""),
        "article_url": contract.get("article_url", ""),
        "source": "war.gov daily contracts",
    }


def run_once(articles: Optional[list] = None) -> None:
    started = datetime.now(timezone.utc).isoformat()
    print(f"[{started}] Polling Department of War daily contracts...")

    from_email = articles is not None
    if not from_email:
        try:
            articles = fetch_recent_daily_articles(max_days=_MAX_ARTICLES_PER_RUN)
        except Exception as e:
            print(f"  [error] could not fetch DoD RSS feed: {e}")
            record_dod_scan(0, 0, 0)
            alerts_mod.send_health_alert("DoD", f"Could not fetch the war.gov RSS feed: {str(e)[:300]}")
            return

    print(f"  [progress] {len(articles)} daily-roundup article(s) "
          f"{'from the official email' if from_email else 'in feed'}")

    contracts_seen = 0
    matched = 0
    fired = 0
    unread_old = []        # articles never read, published more than 3 days ago

    for art in articles:
        url = art["url"]
        try:
            entries = fetch_article_contracts(art)
        except Exception as e:
            print(f"  [warn] failed to parse {url}: {e}")
            entries = []
        if entries:
            mark_dod_article_parsed(url, len(entries))
        elif not is_dod_article_parsed(url) and _age_days(art.get("pubdate", "")) > 3:
            unread_old.append(url)
        for contract in entries:
            contracts_seen += 1
            key = _dedup_key(contract)
            if is_seen_dod_contract(key):
                continue
            mark_seen_dod_contract(key)

            wl = match_contractor_to_watchlist(
                contract["contractor"], WATCHLIST
            )
            if not wl and registry.MODE != "off":
                wl = registry.match_company(contract["contractor"])
                if wl and registry.MODE in ("shadow", "notify"):
                    shadow = evaluate_contract(contract, wl)
                    if shadow:
                        shadow["registry"] = wl
                        new = registry.record_shadow_alert(key, "DoD", shadow, wl)
                        if new and registry.MODE == "notify" and registry.sendable(wl):
                            alerts_mod.dispatch_dod(shadow)
                            fired += 1
                    continue
            if not wl:
                continue
            matched += 1
            alert = evaluate_contract(contract, wl)
            if not alert:
                continue
            alerts_mod.dispatch_dod(alert)
            record_dod_alert(alert, signature=key)
            fired += 1

    record_dod_scan(
        articles=len(articles), contracts=contracts_seen, alerts=fired
    )
    print(
        f"  -> {len(articles)} articles, {contracts_seen} contracts seen, "
        f"{matched} matched watchlist, {fired} alerts fired"
    )
    # B5: war.gov blocks GitHub (HTTP 403), so articles are read from the
    # Wayback Machine, which archives them 1-2 days after publication and is
    # sometimes briefly down. A failed run is normal when every article was
    # already read before; alert only when an article stays unread for more
    # than 3 days after publication (a real outage or a page layout change).
    if from_email and contracts_seen == 0:
        alerts_mod.send_health_alert(
            "DoD", "The daily contracts email arrived but no contract could be read from it "
                   "(the email layout may have changed). The regular scan will still pick "
                   "the article up from the archive.")
    elif unread_old:
        alerts_mod.send_health_alert(
            "DoD",
            f"{len(unread_old)} daily contract article(s) published more than 3 days ago "
            "could still not be read (war.gov blocked and Wayback unavailable, or the "
            "page layout changed). Contracts in them have not been checked: "
            + ", ".join(u.rstrip("/").rsplit("/", 1)[-1] for u in unread_old[:5]),
        )
    elif articles and contracts_seen == 0:
        print("  [info] no article could be read this run, but all were read on "
              "earlier runs (or are too new for Wayback): nothing missed")


def _age_days(pubdate: str) -> float:
    try:
        from email.utils import parsedate_to_datetime
        return (datetime.now(timezone.utc) - parsedate_to_datetime(pubdate)).total_seconds() / 86400
    except Exception:
        return 0.0


def main() -> None:
    p = argparse.ArgumentParser(
        description="Monitor Department of War daily contract announcements."
    )
    p.add_argument("--once", action="store_true", help="Run one scan and exit.")
    p.add_argument("--email", action="store_true",
                   help="Parse the official contracts email passed in DOD_EMAIL_* env vars.")
    args = p.parse_args()
    if args.email:
        run_once(articles=[_article_from_email()])
    else:
        run_once()


def _article_from_email() -> Dict[str, Any]:
    """The war.gov 'Contract Announcements' email, forwarded by the Gmail
    Apps Script (tools/dod_email_forwarder.gs) as gzip+base64 plain text."""
    import base64, gzip, os
    body = gzip.decompress(base64.b64decode(os.environ["DOD_EMAIL_BODY_GZ_B64"])).decode("utf-8")
    url = os.environ.get("DOD_EMAIL_URL", "").strip()
    subject = os.environ.get("DOD_EMAIL_SUBJECT", "").strip()
    print(f"  [email] '{subject}' ({len(body)} chars) {url}")
    return {"title": subject, "url": url or f"email:{subject}",
            "pubdate": os.environ.get("DOD_EMAIL_DATE", ""), "body": body, "body_source": "email"}


if __name__ == "__main__":
    main()
    alerts_mod.exit_if_undelivered()
