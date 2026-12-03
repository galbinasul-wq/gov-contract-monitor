"""Form 4 insider-cluster monitor.

Polls SEC EDGAR for recent Form 4 filings from the watchlist, parses the
(structured) XML, and alerts when either:
  - >=N distinct insiders made OPEN-MARKET PURCHASES of the same company
    within the lookback window (cluster), or
  - any single insider's open-market purchase >= the big-buy threshold.

Only transaction code 'P' with acquired/disposed code 'A' counts. Sales,
option exercises, grants, gifts, and tax withholding are deliberately ignored.

Usage:  python form4_monitor.py --once
"""
from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

import requests

from config import CONFIG
from form4_watchlist import WATCHLIST
from sec_edgar import fetch_ticker_to_cik_map, fetch_recent_filings, DEFAULT_HEADERS
from state import (
    is_seen_form4,
    mark_seen_form4,
    form4_alert_already_fired,
    record_form4_alert,
    record_form4_scan,
)
import alerts as alerts_mod


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _find_text(el: Optional[ET.Element], path: str) -> str:
    """Find nested text, namespace-agnostic. path uses '/'-separated tag names."""
    if el is None:
        return ""
    cur = el
    for part in path.split("/"):
        nxt = None
        for child in list(cur):
            if _strip_ns(child.tag) == part:
                nxt = child
                break
        if nxt is None:
            return ""
        cur = nxt
    return (cur.text or "").strip()


def _children(el: Optional[ET.Element], name: str) -> List[ET.Element]:
    if el is None:
        return []
    return [c for c in list(el) if _strip_ns(c.tag) == name]


def _form4_xml_url(cik: str, accession: str, primary_document: str) -> str:
    acc_nodash = accession.replace("-", "")
    cik_int = int(str(cik).lstrip("0") or "0")
    # The raw XML is the last path component at the accession folder root
    # (primary_document is often an XSL wrapper like "xslF345X05/...xml").
    raw = primary_document.split("/")[-1] if "/" in primary_document else primary_document
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{raw}"


def _is_true(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true")


def _num(s: str) -> float:
    try:
        return float(s.replace(",", "")) if s else 0.0
    except ValueError:
        return 0.0


def parse_form4(xml_text: str) -> Optional[Dict[str, Any]]:
    """Parse a Form 4 / 4/A into owners + open-market purchases (B10).

    Captures what the plain purchase total missed:
      - every reporting owner (joint filings: fund + manager + person) with a
        stable key (their CIKs), so related filers can be grouped;
      - direct (D) or indirect (I) ownership and its nature ("By Spouse",
        "Held in IRA", "By Fund LP");
      - the Rule 10b5-1 box (aff10b5One): a purchase pre-planned under a plan;
      - same-day sales of the same shares at the same price inside the filing
        (an internal transfer between affiliated funds, not a real buy) cancel
        the purchase.
    Returns None for a plain Form 4 without purchases; a 4/A is always
    returned so it can replace the original.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    issuer = next((c for c in list(root) if _strip_ns(c.tag) == "issuer"), None)
    doc_type = _find_text(root, "documentType") or "4"
    planned = _is_true(_find_text(root, "aff10b5One"))

    owners = []
    for o in _children(root, "reportingOwner"):
        rel = next((c for c in list(o) if _strip_ns(c.tag) == "reportingOwnerRelationship"), None)
        roles = []
        if rel is not None:
            if _is_true(_find_text(rel, "isDirector")):
                roles.append("Director")
            if _is_true(_find_text(rel, "isOfficer")):
                roles.append(_find_text(rel, "officerTitle") or "Officer")
            if _is_true(_find_text(rel, "isTenPercentOwner")):
                roles.append("10% Owner")
        owners.append({
            "cik": _find_text(o, "reportingOwnerId/rptOwnerCik"),
            "name": _find_text(o, "reportingOwnerId/rptOwnerName"),
            "role": ", ".join(roles) if roles else "Insider",
        })

    nd_table = next((c for c in list(root) if _strip_ns(c.tag) == "nonDerivativeTable"), None)
    purchases, sales = [], []
    for txn in _children(nd_table, "nonDerivativeTransaction"):
        coding = next((c for c in list(txn) if _strip_ns(c.tag) == "transactionCoding"), None)
        code = _find_text(coding, "transactionCode")
        amounts = next((c for c in list(txn) if _strip_ns(c.tag) == "transactionAmounts"), None)
        ad = _find_text(amounts, "transactionAcquiredDisposedCode/value") \
            or _find_text(amounts, "transactionAcquiredDisposedCode")
        nature = next((c for c in list(txn) if _strip_ns(c.tag) == "ownershipNature"), None)
        rec = {
            "date": _find_text(txn, "transactionDate/value") or _find_text(txn, "transactionDate"),
            "shares": _num(_find_text(amounts, "transactionShares/value")
                           or _find_text(amounts, "transactionShares")),
            "price": _num(_find_text(amounts, "transactionPricePerShare/value")
                          or _find_text(amounts, "transactionPricePerShare")),
            "direct": (_find_text(nature, "directOrIndirectOwnership/value") or "D") != "I",
            "nature": _find_text(nature, "natureOfOwnership/value"),
        }
        rec["value"] = rec["shares"] * rec["price"]
        if code == "P" and ad == "A":
            purchases.append(rec)            # open-market / private purchase
        elif code == "S" and ad == "D":
            sales.append(rec)

    # Internal transfers: a sale of the same shares, same price, same day.
    open_sales = [(s_["date"], s_["shares"], s_["price"]) for s_ in sales]
    kept, offset = [], 0
    for rec in purchases:
        k = (rec["date"], rec["shares"], rec["price"])
        if k in open_sales:
            open_sales.remove(k)
            offset += 1
            continue
        kept.append(rec)

    if not purchases and doc_type != "4/A":
        return None

    owner_key = "+".join(sorted(o["cik"] or o["name"] for o in owners)) or "(unknown)"
    return {
        "symbol": _find_text(issuer, "issuerTradingSymbol").upper(),
        "issuer_name": _find_text(issuer, "issuerName"),
        "doc_type": doc_type,
        "planned": planned,
        "owners": owners,
        "owner_key": owner_key,
        "owner_name": " / ".join(o["name"] for o in owners) or "(unknown insider)",
        "role": owners[0]["role"] if owners else "Insider",
        "purchases": kept,
        "offset_transfers": offset,
        "total_value": sum(p["value"] for p in kept),
        "total_shares": sum(p["shares"] for p in kept),
    }


def aggregate_buyers(parsed_filings: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Turn parsed filings (oldest first, each with 'filed' and 'accession')
    into independent buyer groups (B10):
      - a 4/A replaces the original's purchases for the same owner and dates;
      - owners reporting the very same purchase (date, shares, price) are one
        group (a fund, its manager and the person behind them);
      - each purchase is counted once per group.
    """
    entries: Dict[tuple, List[Dict[str, Any]]] = {}
    info: Dict[str, Dict[str, Any]] = {}
    for pf in parsed_filings:
        info.setdefault(pf["owner_key"], {"name": pf["owner_name"], "role": pf["role"]})
        by_date: Dict[str, List[Dict[str, Any]]] = {}
        for p in pf["purchases"]:
            by_date.setdefault(p["date"], []).append(dict(
                p, planned=pf["planned"], filed=pf["filed"], accession=pf["accession"]))
        for d, ps in by_date.items():
            if pf["doc_type"] == "4/A":
                entries[(pf["owner_key"], d)] = ps          # amendment wins
            else:
                entries.setdefault((pf["owner_key"], d), []).extend(ps)

    # Union owners that share an identical purchase.
    parent = {k: k for k in info}

    def find(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    seen_tx: Dict[tuple, str] = {}
    for (owner, _d), ps in entries.items():
        for p in ps:
            sig = (p["date"], p["shares"], p["price"])
            if sig in seen_tx and find(seen_tx[sig]) != find(owner):
                parent[find(owner)] = find(seen_tx[sig])
            seen_tx.setdefault(sig, owner)

    groups: Dict[str, Dict[str, Any]] = {}
    for (owner, _d), ps in entries.items():
        g = groups.setdefault(find(owner), {"members": set(), "tx": {}})
        g["members"].add(owner)
        for p in ps:
            g["tx"].setdefault((p["date"], p["shares"], p["price"]), p)

    buyers: Dict[str, Dict[str, Any]] = {}
    for root_key, g in groups.items():
        tx = list(g["tx"].values())
        if not tx:
            continue
        names = [info[m]["name"] for m in sorted(g["members"])]
        indirect = sorted({p["nature"] or "indirect" for p in tx if not p["direct"]})
        buyers[" / ".join(names)] = {
            "role": info[sorted(g["members"])[0]]["role"],
            "value": sum(p["value"] for p in tx),
            "shares": sum(p["shares"] for p in tx),
            "dates": {p["date"] for p in tx if p["date"]},
            "filed": {p["filed"] for p in tx if p.get("filed")},
            "accessions": {p["accession"] for p in tx},
            "planned": all(p["planned"] for p in tx),
            "indirect": indirect,
        }
    return buyers


def _fetch_form4_xml(cik: str, accession: str, primary_document: str) -> Optional[str]:
    url = _form4_xml_url(cik, accession, primary_document)
    try:
        r = requests.get(url, headers=DEFAULT_HEADERS,
                          timeout=CONFIG.request_timeout_seconds)
        if r.status_code == 200 and "<ownershipDocument" in r.text:
            return r.text
    except Exception:
        pass
    return None


def run_once() -> None:
    started = datetime.now(timezone.utc).isoformat()
    print(f"[{started}] Polling SEC EDGAR Form 4 (last {CONFIG.form4_lookback_days} days)...")

    try:
        ticker_to_cik = fetch_ticker_to_cik_map()
    except Exception as e:
        print(f"  [error] could not fetch SEC ticker map: {e}")
        return

    cutoff = (datetime.now(timezone.utc).date()
              - timedelta(days=CONFIG.form4_lookback_days)).isoformat()

    companies = 0
    filings_seen = 0
    fired = 0

    for entry in WATCHLIST:
        ticker = entry["ticker"]
        cik = entry.get("cik") or ticker_to_cik.get(ticker.upper())
        if not cik:
            print(f"  [warn] no CIK for {ticker}")
            continue
        companies += 1

        try:
            filings = fetch_recent_filings(cik)
        except Exception as e:
            print(f"  [warn] filings fetch failed for {ticker}: {e}")
            continue

        recent_form4s = sorted(
            [f for f in filings
             if f.get("form") in ("4", "4/A") and f.get("filing_date", "") >= cutoff],
            key=lambda f: f.get("filing_date", ""))
        if not recent_form4s:
            continue

        parsed_filings: List[Dict[str, Any]] = []
        for f in recent_form4s:
            acc = f.get("accession_number")
            if not acc:
                continue
            filings_seen += 1
            xml_text = _fetch_form4_xml(cik, acc, f.get("primary_document", ""))
            if not xml_text:
                continue
            parsed = parse_form4(xml_text)
            if not parsed:
                continue
            parsed["filed"] = f.get("filing_date", "")
            parsed["accession"] = acc
            parsed_filings.append(parsed)

        buyers = {name: b for name, b in aggregate_buyers(parsed_filings).items()
                  if b["value"] >= CONFIG.form4_min_buy_usd}
        if not buyers:
            continue
        accessions_in_window = sorted({a for b in buyers.values() for a in b["accessions"]})

        # Pre-planned (10b5-1) buyers don't count as independent conviction.
        independent = [b for b in buyers.values() if not b["planned"]]
        n_insiders = len(independent)
        total_value = sum(b["value"] for b in buyers.values())
        biggest_single = max(b["value"] for b in buyers.values())
        biggest_planned = max(buyers.values(), key=lambda b: b["value"])["planned"]

        is_cluster = n_insiders >= CONFIG.form4_min_cluster_insiders
        is_big_single = biggest_single >= CONFIG.form4_big_single_buy_usd
        if not (is_cluster or is_big_single):
            # Remember filings so we don't keep refetching them forever.
            for acc in accessions_in_window:
                mark_seen_form4(acc)
            continue

        signature = ticker + "|" + "|".join(sorted(accessions_in_window))
        if form4_alert_already_fired(signature):
            continue

        if is_cluster and is_big_single:
            signal_type = f"CLUSTER ({n_insiders} insiders) + LARGE BUY"
        elif is_cluster:
            signal_type = f"CLUSTER ({n_insiders} insiders)"
        else:
            signal_type = "LARGE SINGLE BUY" + (" (pre-planned 10b5-1)" if biggest_planned else "")

        detail_lines = []
        for name, b in sorted(buyers.items(), key=lambda kv: -kv[1]["value"]):
            dates = ", ".join(sorted(b["dates"])) or "?"
            filed = ", ".join(sorted(b["filed"])) or "?"
            notes = []
            if b["indirect"]:
                notes.append("indirect: " + "; ".join(b["indirect"]))
            if b["planned"]:
                notes.append("pre-planned under a 10b5-1 plan")
            detail_lines.append(
                f"  - {name} ({b['role']}): "
                f"{b['shares']:,.0f} sh, ${b['value']:,.0f}  [bought {dates}; filed {filed}]"
                + (f"  ({'; '.join(notes)})" if notes else "")
            )
        detail = "\n".join(detail_lines)

        alert = {
            "ticker": ticker,
            "company": entry["name"],
            "signal_type": signal_type,
            "insiders_count": n_insiders,
            "total_value": total_value,
            "biggest_single": biggest_single,
            "detail": detail,
            "signature": signature,
            "filings_url": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type=4&dateb=&owner=include&count=40",
        }
        alerts_mod.dispatch_form4(alert)
        record_form4_alert(alert)
        for acc in accessions_in_window:
            mark_seen_form4(acc)
        fired += 1

    record_form4_scan(companies, filings_seen, fired)
    print(f"  -> {companies} companies, {filings_seen} Form 4s inspected, {fired} alerts")


def main() -> None:
    p = argparse.ArgumentParser(
        description="Monitor SEC Form 4 filings for insider open-market buying clusters."
    )
    p.add_argument("--once", action="store_true", help="Run one scan and exit.")
    p.parse_args()
    run_once()


if __name__ == "__main__":
    main()
    alerts_mod.exit_if_undelivered()
