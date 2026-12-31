"""Main entrypoint.

Usage:
    python monitor.py --once         # one scan, then exit
    python monitor.py                # continuous loop
    python monitor.py --dry-run      # alerts to console+log only (no webhooks)
    python monitor.py --test-api     # quick API connectivity / matching check
    python monitor.py --backfill 30  # one-shot scan over the last N days, no
                                       state writes (good for tuning)
"""
from __future__ import annotations

import argparse
import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

from config import CONFIG
from watchlist import WATCHLIST
from usaspending import fetch_recent_contracts, fetch_transactions_for_award, chunked
from usaspending_bulk import fetch_recent_contracts_bulk
from market_data import get_market_cap, cap_band
from state import is_seen, mark_seen, record_alert, record_scan, recent_scans
import alerts as alerts_mod
import registry
from alerts import classify_tier


# ---------- Watchlist matching ----------

def _normalize(s: str) -> str:
    s = (s or "").upper()
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


_NORMALIZED_WATCHLIST = [
    {
        **c,
        "match_terms_norm": [_normalize(t) for t in c.get("match_terms", [])],
        "exclude_terms_norm": [_normalize(t) for t in c.get("exclude_terms", [])],
    }
    for c in WATCHLIST
]


def match_watchlist(recipient_name: str) -> Optional[Dict[str, Any]]:
    norm = _normalize(recipient_name)
    if not norm:
        return None
    for c in _NORMALIZED_WATCHLIST:
        if any(t in norm for t in c["match_terms_norm"]):
            if any(x in norm for x in c["exclude_terms_norm"]):
                continue
            return c
    return None


def all_search_terms() -> List[str]:
    """Flatten every match_term across the watchlist for server-side filtering."""
    seen = set()
    out: List[str] = []
    for c in WATCHLIST:
        for t in c.get("match_terms", []):
            key = t.upper()
            if key not in seen:
                seen.add(key)
                out.append(t)
    return out


# ---------- Rejection counters (B5) ----------
# Every candidate that does not become an alert is counted under a reason.
# If ONE structural reason rejects every candidate of a scan, the pipeline is
# probably broken (the May-December 2026 silence was 100% "zero_amount"
# because the amount field was missing), so a health alert goes out.

_REJECTED: Counter = Counter()
_SCAN_ERROR: Optional[str] = None
# Reasons that can legitimately cover a whole scan on a quiet day.
# (A real scan on 2026-12-03: below_min_value 278, below_material_threshold 33.)
_QUIET_DAY_REASONS = {"below_material_threshold", "cap_band_excluded", "below_min_value",
                      "already_alerted", "registry_not_sent"}
_MIN_CANDIDATES_FOR_HEALTH_CHECK = 20


def _reject(reason: str) -> List[Dict[str, Any]]:
    _REJECTED[reason] += 1
    return []


def _check_scan_health(scanned: int, fired: int) -> Optional[str]:
    """Return the problem found (and send a health alert), or None."""
    problem = None
    if _SCAN_ERROR and "did not finish within" in _SCAN_ERROR:
        # USAspending's queue was slow: their side, and the next run (7-day
        # lookback) catches up. Only alert when it has lasted a whole day.
        if any(s.get("candidates_scanned", 0) > 0 for s in recent_scans(24)):
            print("  [info]  USAspending queue slow this run; a scan succeeded in the "
                  "last 24h, so no health alert. Next run retries.")
            return None
        problem = ("USAspending has not delivered a download for over 24 hours "
                   f"({_SCAN_ERROR}). Their download queue is down or very slow; "
                   "each run retries and nothing is lost while the outage lasts "
                   "less than 7 days.")
    elif _SCAN_ERROR:
        problem = f"USAspending bulk download failed: {_SCAN_ERROR}"
    elif fired == 0 and scanned >= _MIN_CANDIDATES_FOR_HEALTH_CHECK:
        for reason, n in _REJECTED.items():
            if n == scanned and reason not in _QUIET_DAY_REASONS:
                problem = (f"All {scanned} candidates of this scan were rejected for the "
                           f"same reason: '{reason}'.")
                break
    if problem:
        alerts_mod.send_health_alert("USAspending", problem)
    return problem


# ---------- Per-award evaluation ----------

def evaluate_award(award: Dict[str, Any], days_back: int) -> List[Dict[str, Any]]:
    """Return a list of alert dicts (one per material recent transaction).

    A "material transaction" is a single modification on this award whose
    own dollar amount (NOT the cumulative award total) is >= the configured
    threshold percentage of the company's market cap.

    Does NOT touch state -- caller decides whether to mark_seen.
    """
    recipient = award.get("Recipient Name") or ""
    company = match_watchlist(recipient)
    if not company and registry.MODE != "off":
        # Not curated: try the full SEC registry, ultimate parent first.
        parent = award.get("recipient_parent_name") or ""
        company = registry.match_company(parent, recipient)
        if company and parent and company.get("matched_as") == parent \
                and registry.normalize(recipient) != registry.normalize(parent):
            registry.learn_alias(recipient, company, "usaspending-parent")
    if not company:
        return _reject("no_watchlist_match")

    if award.get("source") == "usaspending bulk download":
        # Bulk rows are already single transactions: evaluate the row itself.
        return _evaluate_bulk_transaction(award, company)

    cumulative_amount = float(award.get("Award Amount") or 0)
    if cumulative_amount < CONFIG.min_contract_value:
        # Recent transactions can't exceed the cumulative total, so no point
        # paying for the transactions API call.
        return []

    market_cap = get_market_cap(company["ticker"])
    if not market_cap:
        return []  # try again later

    band = cap_band(market_cap)
    allowed_bands = set(CONFIG.target_cap_bands)
    if company.get("include_when_large"):
        allowed_bands.update({"large", "mega"})
    if band not in allowed_bands:
        return []

    award_id = award.get("generated_internal_id") or award.get("Award ID") or ""
    if not award_id:
        return []

    # Fetch individual transactions on this award within the lookback window
    recent_txs = fetch_transactions_for_award(award_id, days_back=days_back)
    if not recent_txs:
        return []

    threshold_dollars = CONFIG.material_ratio_threshold * market_cap
    alerts_out: List[Dict[str, Any]] = []

    for tx in recent_txs:
        tx_amount = float(tx.get("federal_action_obligation") or 0)
        # Only positive new obligations (de-obligations are negative; ignore them)
        if tx_amount < CONFIG.min_contract_value:
            continue
        if tx_amount < threshold_dollars:
            continue

        ratio = tx_amount / market_cap
        tier_name, tier_emoji = classify_tier(ratio)
        alerts_out.append({
            "ticker": company["ticker"],
            "company": company["name"],
            "recipient_name": recipient,
            "modification_amount": tx_amount,           # actual new $ in this mod
            "total_award_amount": cumulative_amount,    # cumulative for context
            "obligated_to_date": cumulative_amount,
            "market_cap": market_cap,
            "cap_band": band,
            "ratio_pct": ratio * 100,
            "tier": tier_name,
            "tier_emoji": tier_emoji,
            "agency": award.get("Awarding Agency") or "",
            "sub_agency": award.get("Awarding Sub Agency") or "",
            "description": tx.get("description") or award.get("Description") or "",
            "action_date": tx.get("action_date") or "",
            "modification_number": tx.get("modification_number") or "",
            "action_type": tx.get("action_type_description") or tx.get("action_type") or "",
            "start_date": award.get("Start Date") or "",
            "end_date": award.get("End Date") or "",
            "award_id": award_id,
            "transaction_id": tx.get("id") or "",
        })

    return alerts_out


def _evaluate_bulk_transaction(tx: Dict[str, Any], company: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Bulk-download path. The row IS one transaction (one modification), so
    its own federal_action_obligation is compared with the market cap
    directly -- no Award Amount field and no per-award API call needed."""
    tx_amount = float(tx.get("amount") or 0)
    if tx_amount == 0:
        # Missing or $0 obligation. Normal for some admin mods, but if EVERY
        # row is 0 the amount column is not being read (the B2 defect).
        return _reject("zero_amount")
    # Only positive new obligations (de-obligations are negative; ignore them)
    if tx_amount < CONFIG.min_contract_value:
        return _reject("below_min_value")

    market_cap = get_market_cap(company["ticker"])
    if not market_cap:
        return _reject("no_market_cap")  # try again later

    band = cap_band(market_cap)
    allowed_bands = set(CONFIG.target_cap_bands)
    if company.get("include_when_large"):
        allowed_bands.update({"large", "mega"})
    if band not in allowed_bands:
        return _reject("cap_band_excluded")

    if tx_amount < CONFIG.material_ratio_threshold * market_cap:
        return _reject("below_material_threshold")

    award_id = tx.get("generated_internal_id") or tx.get("Award ID") or ""
    if not award_id:
        return _reject("no_award_id")
    transaction_id = tx.get("transaction_id") or (
        f"{award_id}::{tx.get('modification_number') or '-'}::{tx.get('action_date') or '-'}"
    )

    ratio = tx_amount / market_cap
    tier_name, tier_emoji = classify_tier(ratio)
    return [{
        "registry": company if company.get("source") == "registry" else None,
        "ticker": company["ticker"],
        "company": company["name"],
        "recipient_name": tx.get("Recipient Name") or "",
        "modification_amount": tx_amount,
        "total_award_amount": float(tx.get("base_and_all_options_value") or 0),
        "market_cap": market_cap,
        "cap_band": band,
        "ratio_pct": ratio * 100,
        "tier": tier_name,
        "tier_emoji": tier_emoji,
        "agency": tx.get("Awarding Agency") or "",
        "sub_agency": tx.get("Awarding Sub Agency") or "",
        "description": tx.get("Description") or "",
        "action_date": tx.get("action_date") or "",
        "modification_number": tx.get("modification_number") or "",
        "action_type": tx.get("action_type") or "",
        "action_type_code": tx.get("action_type_code") or "",
        "start_date": tx.get("pop_start") or "",
        "end_date": tx.get("pop_end") or "",
        "ceiling": float(tx.get("ceiling") or 0),
        "obligated_to_date": float(tx.get("obligated_to_date") or 0),
        "award_description": tx.get("award_description") or "",
        "award_id": award_id,
        "transaction_id": transaction_id,
    }]


# ---------- Scan modes ----------

def _iter_matching_awards(days_back: int):
    """Stream awards that the API thinks match our watchlist names.

    Two implementations selectable via CONFIG.use_bulk_download:

    BULK PATH (default, SaaS-ready):
        Issues ONE bulk-download request per scan to /bulk_download/awards/.
        USAspending generates a ZIP containing every federal award in the
        window; we filter rows client-side against the watchlist. ~5-10
        HTTP calls per scan instead of 860, no CloudFront rate-limit risk.

    PER-COMPANY PATH (fallback, set use_bulk_download=False):
        Issues one /search/spending_by_award request per watchlist term.
        Used to be the only mode; kept as a safety net in case the bulk
        endpoint is down for an extended period.

    Both paths yield the same shape of transaction dict and dedup by
    award_id within a single scan.
    """
    if CONFIG.use_bulk_download:
        yield from _iter_matching_awards_bulk(days_back)
    else:
        yield from _iter_matching_awards_per_company(days_back)


def _iter_matching_awards_bulk(days_back: int, start_date=None, end_date=None):
    """SaaS-ready path: one bulk download, client-side watchlist filter."""
    terms = [t.upper() for t in all_search_terms()]
    print(f"  [bulk] matching against {len(terms)} watchlist search terms")
    row_filter = None
    if registry.MODE != "off" and registry.get_registry() is not None:
        def row_filter(tx):
            up = (tx.get("Recipient Name") or "").upper()
            return any(t in up for t in terms) or registry.match_company(
                tx.get("recipient_parent_name") or "", tx.get("Recipient Name") or "") is not None
    seen_in_scan = set()
    try:
        for tx in fetch_recent_contracts_bulk(
            days_back=days_back,
            min_amount=CONFIG.min_contract_value,
            watchlist_match_terms=terms,
            start_date=start_date,
            end_date=end_date,
            row_filter=row_filter,
        ):
            # Dedup per TRANSACTION, not per award: every modification of an
            # award is its own row and its own potential signal.
            aid = tx.get("generated_internal_id") or tx.get("Award ID")
            key = (aid, tx.get("transaction_id") or tx.get("modification_number"),
                   tx.get("action_date"))
            if not aid or key in seen_in_scan:
                continue
            seen_in_scan.add(key)
            yield tx
    except Exception as e:
        global _SCAN_ERROR
        _SCAN_ERROR = str(e)[:300]
        print(f"  [error] bulk download failed: {e}")
        print(f"  [info]  no candidates yielded this scan; next cron retries.")


def _iter_matching_awards_per_company(days_back: int):
    """Legacy path: one /search request per term. Kept as fallback."""
    seen_in_scan = set()
    terms = list(all_search_terms())
    # Shuffle the iteration order each run. CloudFront's burst budget gets
    # exhausted partway through any long scan, after which a chunk of the
    # later requests hit transient failures. Without shuffling, the SAME
    # companies in the middle of the watchlist would fail every single run
    # (their term position always lands in the throttled window). Random
    # ordering spreads that failure across the whole watchlist so every
    # company gets cleanly scanned some hours of the day, and the 7-day
    # lookback ensures we never lose a material signal entirely.
    import random
    random.shuffle(terms)
    total = len(terms)
    print(f"  [progress] scanning {total} search terms (randomized order)...")
    for i, term in enumerate(terms, start=1):
        if i % 25 == 0 or i == total:
            print(f"  [progress] {i}/{total} terms scanned, {len(seen_in_scan)} candidate awards so far")
        try:
            for award in fetch_recent_contracts(
                days_back=days_back,
                min_amount=CONFIG.min_contract_value,
                recipient_search_terms=[term],
            ):
                aid = award.get("generated_internal_id") or award.get("Award ID")
                if not aid or aid in seen_in_scan:
                    continue
                seen_in_scan.add(aid)
                yield award
        except Exception as e:
            print(f"  [warn] search '{term}' failed: {e}")


def _dedup_key(alert: Dict[str, Any]) -> str:
    """Each material modification gets its own dedup key so we re-alert
    only when a new transaction appears."""
    tx = alert.get("transaction_id") or "no-tx"
    return f"tx::{alert['award_id']}::{tx}"


def run_once() -> None:
    started = datetime.now(timezone.utc).isoformat()
    print(f"[{started}] Polling USAspending (last {CONFIG.lookback_days} days)...")
    global _SCAN_ERROR
    _REJECTED.clear()
    _SCAN_ERROR = None
    scanned = 0
    fired = 0
    for award in _iter_matching_awards(CONFIG.lookback_days):
        scanned += 1
        for alert in evaluate_award(award, days_back=CONFIG.lookback_days):
            key = _dedup_key(alert)
            if alert.get("registry") and registry.MODE in ("shadow", "notify"):
                new = registry.record_shadow_alert(key, "USAspending", alert, alert["registry"])
                if new and registry.MODE == "notify" and registry.sendable(alert["registry"]):
                    alerts_mod.dispatch(alert)
                    fired += 1
                else:
                    _reject("already_alerted" if not new else "registry_not_sent")
                continue
            if is_seen(key):
                # Material, but alerted on an earlier run (7-day lookback):
                # counted so candidates = rejections + alerts adds up.
                _reject("already_alerted")
                continue
            alerts_mod.dispatch(alert)
            record_alert(alert)
            mark_seen(key)
            fired += 1
    record_scan(scanned, fired, dict(_REJECTED))
    print(f"  -> scanned {scanned} candidate awards, fired {fired} alerts")
    if _REJECTED:
        print("  -> rejected by reason: " + ", ".join(
            f"{r} {n}" for r, n in _REJECTED.most_common()))
    _check_scan_health(scanned, fired)


def test_api() -> None:
    print("Testing USAspending API connectivity and watchlist matching...")
    print(f"Watchlist size: {len(WATCHLIST)} companies")
    print(f"Search terms:   {len(all_search_terms())} unique terms\n")
    found = 0
    for award in _iter_matching_awards(days_back=30):
        found += 1
        recipient = award.get("Recipient Name") or ""
        company = match_watchlist(recipient)
        amt = float(award.get("Award Amount") or 0)
        marker = f"[{company['ticker']}]" if company else "[no match]"
        print(f"  {marker:10s} ${amt:>14,.0f}  {recipient[:60]}")
        if found >= 25:
            print("  ... (truncated to 25 sample awards)")
            break
    if found == 0:
        print("  No candidate awards returned. Either the API is unreachable")
        print("  or no watchlist company received a contract in the last 30 days.")


def backfill(days_back: int, dry_run: bool = True) -> None:
    """Scan a custom lookback window and report what *would* alert.

    Doesn't write to seen-awards state, so you can iterate on thresholds.
    """
    print(f"Backfilling last {days_back} days (dry_run={dry_run})...")
    scanned = 0
    fired = 0
    seen_in_run = set()
    for award in _iter_matching_awards(days_back):
        scanned += 1
        for alert in evaluate_award(award, days_back=days_back):
            key = _dedup_key(alert)
            if key in seen_in_run:
                continue
            seen_in_run.add(key)
            fired += 1
            if dry_run:
                alerts_mod.send_console(alert)
            else:
                alerts_mod.dispatch(alert)
    print(f"\n  -> scanned {scanned} candidates, would have fired {fired} alerts")


def replay(start: str, end: str) -> None:
    """Re-run the bulk path over a fixed past window (YYYY-MM-DD, inclusive)
    and print what WOULD alert. No state writes, nothing delivered.
    Regression check: `--replay 2026-05-20 2026-05-22` must show Textron."""
    from datetime import date
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    print(f"Replaying bulk window {s} -> {e} (dry run)...")
    scanned = fired = 0
    seen_in_run = set()
    for tx in _iter_matching_awards_bulk((e - s).days, start_date=s, end_date=e):
        scanned += 1
        for alert in evaluate_award(tx, days_back=(e - s).days):
            key = _dedup_key(alert)
            if key in seen_in_run:
                continue
            seen_in_run.add(key)
            fired += 1
            if alert.get("registry"):
                r = alert["registry"]
                print(f"  [registry match] '{r.get('matched_as','')}' -> {r['ticker']} "
                      f"{r['name']} ({r.get('exchange','')}, {r.get('rule','')})")
            alerts_mod.send_console(alert)
    print(f"\n  -> replay scanned {scanned} candidate transactions, would have fired {fired} alerts")


# ---------- Entrypoint ----------

def main() -> None:
    p = argparse.ArgumentParser(
        description="Monitor USAspending for material contracts to small/mid-cap public companies."
    )
    p.add_argument("--once", action="store_true", help="Run one scan and exit.")
    p.add_argument("--dry-run", action="store_true",
                   help="Suppress webhook sends; alerts still go to console + log.")
    p.add_argument("--test-api", action="store_true",
                   help="Print a sample of recent watchlist-matching awards and exit.")
    p.add_argument("--backfill", type=int, metavar="DAYS",
                   help="Scan last N days and print would-be alerts (no state writes).")
    p.add_argument("--replay", nargs=2, metavar=("START", "END"),
                   help="Re-run the bulk path over START..END (YYYY-MM-DD), print would-be alerts.")
    args = p.parse_args()

    if args.dry_run:
        alerts_mod.send_discord = lambda a: None  # type: ignore
        alerts_mod.send_slack = lambda a: None    # type: ignore

    if args.test_api:
        test_api()
        return

    if args.backfill is not None:
        backfill(args.backfill, dry_run=True)
        return

    if args.replay:
        replay(*args.replay)
        return

    if args.once:
        run_once()
        return

    print(f"Starting continuous loop (interval = {CONFIG.poll_interval_minutes} min)")
    while True:
        try:
            run_once()
        except Exception as e:
            print(f"[monitor] scan failed: {e}")
        time.sleep(CONFIG.poll_interval_minutes * 60)


if __name__ == "__main__":
    main()
    alerts_mod.exit_if_undelivered()
