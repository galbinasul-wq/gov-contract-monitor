"""Company registry: every SEC-registered company listed on NYSE, Nasdaq,
OTC, Cboe or TXSE, used to recognise contractors that are not in the
hand-curated watchlist.

Source: https://www.sec.gov/files/company_tickers_exchange.json (one request
per run, no key; new IPOs appear once they file with the SEC). Market cap is
NOT stored here: it is looked up per matched ticker, as for the watchlist.

Matching, most reliable first:
  1. the curated watchlist (unchanged, always wins);
  2. learned aliases: subsidiary names whose ultimate parent was matched in
     USAspending (recipient_parent_name) -> reused for DoD, which has names only;
  3. the registry itself: exact normalized name, then the longest registry
     name that the contractor name STARTS with ("Parsons Government Services"
     -> "Parsons Corp"). One generic word ("American", "General") never counts.
Overrides (registry_overrides.json) block or force a mapping.

Modes (env REGISTRY_MODE): off | shadow (default) | notify | on.
  shadow: registry matches are evaluated and stored as shadow alerts, never
          sent; the Monday review lists them so wrong mappings are caught.
  notify: same, AND each new one is sent, marked "NEW COMPANY -- not yet
          verified". Kept apart from watchlist alerts in the scorecard.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

from config import CONFIG

_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
_EXCHANGES = {"NYSE", "Nasdaq", "OTC", "CBOE", "TXSE"}
_OVERRIDES_PATH = "registry_overrides.json"

MODE = os.getenv("REGISTRY_MODE", "shadow").strip().lower()

_SUFFIXES = {
    "INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LLC", "L L C",
    "LTD", "LIMITED", "LP", "LLP", "PLC", "NV", "SA", "AG", "SE", "HOLDINGS",
    "HOLDING", "GROUP", "ADR", "THE", "DBA",
}
# One of these alone is never enough to call a match.
_GENERIC = {
    "AMERICAN", "AMERICA", "GENERAL", "NATIONAL", "UNITED", "FIRST", "GLOBAL",
    "INTERNATIONAL", "ADVANCED", "APPLIED", "SYSTEMS", "TECHNOLOGIES", "TECHNOLOGY",
    "SOLUTIONS", "SERVICES", "ENGINEERING", "CONSTRUCTION", "INDUSTRIES", "PACIFIC",
    "ATLANTIC", "NORTHERN", "SOUTHERN", "WESTERN", "EASTERN", "CENTRAL", "FEDERAL",
    "STRATEGIC", "SECURITY", "DYNAMIC", "DYNAMICS", "INTEGRATED", "PREMIER", "PRECISION",
    "PIONEER", "EAGLE", "LIBERTY", "PATRIOT", "SUMMIT", "APEX", "ALPHA", "OMEGA", "DELTA",
    "SIGMA", "VECTOR", "VISION", "MERIDIAN", "COASTAL", "ENTERPRISE", "ENTERPRISES",
    "CAPITAL", "ENERGY", "MEDICAL", "HEALTH", "DATA", "DIGITAL", "SCIENCE", "SCIENTIFIC",
    "RESEARCH", "MANAGEMENT", "CONSULTING", "LOGISTICS", "AVIATION", "AEROSPACE",
    "DEFENSE", "MARINE", "ENVIRONMENTAL", "POWER", "ELECTRIC", "WATER", "NORTH", "SOUTH",
    "WEST", "EAST", "US", "USA", "PHOENIX", "ATLAS", "TITAN", "APOLLO", "ORION", "TRIDENT",
    "SPARTAN", "SENTINEL", "GUARDIAN", "NAVIGATOR", "MERCURY", "STANDARD", "UNIVERSAL",
    "SPECTRUM", "PARAGON", "PINNACLE", "ALLIED", "CONTINENTAL", "MIDWEST", "INNOVATIVE",
}
_MIN_SINGLE_WORD = 5
# A one-word listed name ("Parsons", "Amentum") only matches a longer
# contractor name when the next word reads like a division of it
# ("Parsons GOVERNMENT Services", "Amentum SERVICES"), not like another
# business ("Dixie LILY Foods" is not Dixie Group, the carpet maker).
_DIVISION_WORDS = {
    "GOVERNMENT", "GOVT", "SERVICES", "SERVICE", "SYSTEMS", "SYSTEM", "TECHNOLOGIES",
    "TECHNOLOGY", "SOLUTIONS", "FEDERAL", "DEFENSE", "INTERNATIONAL", "MISSION",
    "AEROSPACE", "US", "USA", "AMERICA", "AMERICAS", "NORTH", "ENGINEERING", "OPERATIONS",
    "GLOBAL", "ENTERPRISES", "SPACE", "INTEGRATED", "WORLDWIDE", "PUBLIC", "DIGITAL",
    "CONSTRUCTORS", "NUCLEAR", "ELECTRONICS", "MANUFACTURING", "LABS", "LABORATORIES",
    "SCIENCES", "RESEARCH", "SUPPORT", "LOGISTICS", "TRAINING", "SECURITY", "CONSULTING",
    "CYBER", "NATIONAL", "SPECIAL", "ADVANCED",
}


def normalize(name: str) -> str:
    """'NORTHROP GRUMMAN CORP /DE/' -> 'NORTHROP GRUMMAN'."""
    s = (name or "").upper().replace("&", " AND ")
    s = re.sub(r"/[A-Z]{2,3}/", " ", s)            # state tags like /DE/
    s = re.sub(r"\bD/?B/?A\b.*$", " ", s)          # "doing business as ..." tail
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    tokens = s.split()
    while tokens and tokens[0] == "THE":
        tokens.pop(0)
    while tokens and tokens[-1] in _SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


class Registry:
    def __init__(self, rows: List[List[Any]], overrides: Optional[Dict[str, Any]] = None):
        self.by_core: Dict[str, Dict[str, Any]] = {}
        ambiguous = set()
        seen_cik = set()
        for cik, name, ticker, exchange in rows:
            if exchange not in _EXCHANGES or not ticker or cik in seen_cik:
                continue                        # first row per CIK = common stock
            seen_cik.add(cik)
            core = normalize(name)
            if not core:
                continue
            entry = {"ticker": str(ticker).upper(), "name": name, "cik": str(cik).zfill(10),
                     "exchange": exchange, "match_terms": [], "include_when_large": False,
                     "source": "registry"}
            if core in self.by_core and self.by_core[core]["cik"] != entry["cik"]:
                ambiguous.add(core)
            self.by_core.setdefault(core, entry)
        for core in ambiguous:                  # two different companies, same name
            self.by_core.pop(core, None)
        ov = overrides or {}
        self.blocked = {normalize(n) for n in ov.get("block", [])}
        self.forced = {normalize(n): t.upper() for n, t in (ov.get("map") or {}).items()}
        self.by_ticker = {e["ticker"]: e for e in self.by_core.values()}

    def __len__(self) -> int:
        return len(self.by_core)

    def match(self, name: str) -> Optional[Dict[str, Any]]:
        core = normalize(name)
        if not core or core in self.blocked:
            return None
        if core in self.forced:
            e = self.by_ticker.get(self.forced[core])
            return dict(e, matched_as=name, rule="override") if e else None
        if core in self.by_core:
            return dict(self.by_core[core], matched_as=name, rule="exact")
        tokens = core.split()
        for n in range(len(tokens) - 1, 0, -1):     # longest registry name first
            prefix = " ".join(tokens[:n])
            if prefix in self.forced:               # a corrected brand covers its subsidiaries
                e = self.by_ticker.get(self.forced[prefix])
                return dict(e, matched_as=name, rule="override") if e else None
            if n == 1 and (prefix in _GENERIC or len(prefix) < _MIN_SINGLE_WORD
                           or tokens[1] not in _DIVISION_WORDS):
                break
            if prefix in self.blocked:
                return None
            if prefix in self.by_core:
                return dict(self.by_core[prefix], matched_as=name, rule="prefix")
        return None


_registry: Optional[Registry] = None
_load_error: Optional[str] = None


def get_registry() -> Optional[Registry]:
    """Load once per run. None if the SEC file can't be fetched (the run then
    falls back to the watchlist only)."""
    global _registry, _load_error
    if _registry is not None or _load_error is not None:
        return _registry
    try:
        from sec_edgar import DEFAULT_HEADERS
        r = requests.get(_URL, headers=DEFAULT_HEADERS, timeout=CONFIG.request_timeout_seconds)
        r.raise_for_status()
        rows = r.json()["data"]
        overrides = {}
        if os.path.exists(_OVERRIDES_PATH):
            with open(_OVERRIDES_PATH, encoding="utf-8") as f:
                overrides = json.load(f)
        _registry = Registry(rows, overrides)
        print(f"  [registry] {len(_registry)} listed companies loaded (mode: {MODE})")
        _correct_history(_registry)
    except Exception as e:
        _load_error = str(e)[:300]
        print(f"::warning::[registry] could not load SEC company list: {_load_error}")
    return _registry


def _history_tier(source: str, amount: float, ratio_pct: float) -> Optional[str]:
    """Same thresholds as the pipelines; None = would not have alerted."""
    if ratio_pct >= CONFIG.tier_big_impact_threshold * 100:
        return "Big Impact"
    if ratio_pct >= CONFIG.tier_important_threshold * 100:
        return "Important"
    if source == "DoD" and amount >= 500_000_000:
        return "Big Ticket"
    if ratio_pct >= CONFIG.material_ratio_threshold * 100:
        return "Regular"
    return None


def _correct_history(reg: "Registry") -> None:
    """Apply registry_overrides.json to alerts already recorded: a blocked
    name's alerts are dropped; a re-mapped name's alerts move to the right
    company, re-measured against its market cap (dropped if below threshold)."""
    if not (reg.blocked or reg.forced):
        return
    try:
        with _db() as con:
            for core, ticker in con.execute("SELECT name_core, ticker FROM entity_aliases").fetchall():
                hit = reg.match(core)
                if core in reg.blocked:
                    con.execute("DELETE FROM entity_aliases WHERE name_core = ?", (core,))
                    print(f"  [registry] correction: dropped learned link '{core}' (blocked)")
                elif hit and hit.get("rule") == "override" and hit["ticker"] != ticker:
                    con.execute("UPDATE entity_aliases SET ticker = ?, company = ? WHERE name_core = ?",
                                (hit["ticker"], hit["name"], core))
                    print(f"  [registry] correction: learned link '{core}' {ticker} -> {hit['ticker']}")
            rows = con.execute("SELECT key, source, ticker, matched_as, amount "
                               "FROM registry_shadow_alerts").fetchall()
            for key, source, ticker, as_name, amount in rows:
                core = normalize(as_name or "")
                hit = reg.match(as_name or "")
                if core in reg.blocked or (hit is None and any(
                        " ".join(core.split()[:n]) in reg.blocked for n in range(1, len(core.split())))):
                    con.execute("DELETE FROM registry_shadow_alerts WHERE key = ?", (key,))
                    print(f"  [registry] correction: dropped past alert {key} ('{as_name}' is blocked)")
                    continue
                if not hit or hit.get("rule") != "override" or hit["ticker"] == ticker:
                    continue
                from market_data import get_market_cap
                cap = get_market_cap(hit["ticker"])
                if not cap:
                    continue                     # retry on a later run
                ratio = float(amount or 0) / cap * 100
                tier = _history_tier(source, float(amount or 0), ratio)
                if tier is None:
                    con.execute("DELETE FROM registry_shadow_alerts WHERE key = ?", (key,))
                else:
                    con.execute("UPDATE registry_shadow_alerts SET ticker=?, company=?, rule='override', "
                                "tier=?, ratio_pct=? WHERE key=?", (hit["ticker"], hit["name"], tier, ratio, key))
                print(f"  [registry] correction: past alert {key} '{as_name}' {ticker} -> "
                      f"{hit['ticker']} ({tier or 'below threshold, dropped'}, {ratio:.2f}%)")
    except Exception as e:
        print(f"::warning::[registry] could not apply corrections to past alerts: {e}")


# ---------- learned aliases + shadow alerts (state DB) ----------

def _db() -> sqlite3.Connection:
    con = sqlite3.connect(CONFIG.state_db_path)
    con.execute("""CREATE TABLE IF NOT EXISTS entity_aliases (
        name_core TEXT PRIMARY KEY, ticker TEXT NOT NULL, company TEXT,
        source TEXT, first_seen TEXT NOT NULL, times_seen INTEGER NOT NULL DEFAULT 1)""")
    con.execute("""CREATE TABLE IF NOT EXISTS registry_shadow_alerts (
        key TEXT PRIMARY KEY, fired_at TEXT NOT NULL, source TEXT, ticker TEXT,
        company TEXT, matched_as TEXT, rule TEXT, tier TEXT, amount REAL,
        ratio_pct REAL, description TEXT)""")
    return con


_aliases: Optional[Dict[str, str]] = None


def _alias_map() -> Dict[str, str]:
    global _aliases
    if _aliases is None:
        with _db() as con:
            _aliases = dict(con.execute("SELECT name_core, ticker FROM entity_aliases"))
    return _aliases


def learn_alias(subsidiary_name: str, entry: Dict[str, Any], source: str) -> None:
    core = normalize(subsidiary_name)
    if not core:
        return
    _alias_map()[core] = entry["ticker"]
    with _db() as con:
        con.execute(
            "INSERT INTO entity_aliases (name_core, ticker, company, source, first_seen) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(name_core) DO UPDATE SET times_seen = times_seen + 1",
            (core, entry["ticker"], entry["name"], source, datetime.now(timezone.utc).isoformat()))


def alias_match(name: str) -> Optional[Dict[str, Any]]:
    core = normalize(name)
    reg = get_registry()
    if not core or reg is None:
        return None
    ticker = _alias_map().get(core)
    if not ticker or core in reg.blocked:
        return None
    forced = reg.match(name)
    if forced and forced.get("rule") == "override":
        return forced                            # a correction beats a learned alias
    e = reg.by_ticker.get(ticker)
    return dict(e, matched_as=name, rule="alias") if e else None


def match_company(*names: str) -> Optional[Dict[str, Any]]:
    """Registry match for the first name that resolves (alias, then registry)."""
    reg = get_registry()
    if reg is None:
        return None
    for n in names:
        if not n:
            continue
        hit = alias_match(n) or reg.match(n)
        if hit:
            return hit
    return None


def record_shadow_alert(key: str, source: str, alert: Dict[str, Any], entry: Dict[str, Any]) -> bool:
    """Store a registry alert; True if it is new (not recorded in an earlier run)."""
    with _db() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO registry_shadow_alerts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (key, datetime.now(timezone.utc).isoformat(), source, entry["ticker"], entry["name"],
             entry.get("matched_as", ""), entry.get("rule", ""), alert.get("tier"),
             float(alert.get("modification_amount") or alert.get("amount") or 0),
             float(alert.get("ratio_pct") or 0), (alert.get("description") or "")[:500]))
    if cur.rowcount == 0:
        return False                             # already recorded in an earlier run
    print(f"  [registry-shadow] would alert: {source} [{entry['ticker']}] {entry['name']} "
          f"<- '{entry.get('matched_as','')}' ({entry.get('rule')}) {alert.get('tier')} "
          f"{float(alert.get('ratio_pct') or 0):.2f}%")
    return True


# ---------- Monday review ----------

def sendable(hit: Dict[str, Any]) -> bool:
    """Prefix matches ('Merlin International' -> Merlin, Inc.) were wrong 3 times
    out of 3 by Dec 2026, so they are recorded for the weekly review but not
    sent. Confirming one in registry_overrides.json ('map') makes it sendable."""
    return (hit or {}).get("rule") != "prefix"


def weekly_review(days: int = 7) -> tuple:
    """New company mappings and would-be alerts, for a human to check."""
    since = (datetime.now(timezone.utc).timestamp() - days * 86400)
    since_iso = datetime.fromtimestamp(since, timezone.utc).isoformat()
    with _db() as con:
        shadow = con.execute(
            "SELECT fired_at, source, ticker, company, matched_as, rule, tier, amount, ratio_pct "
            "FROM registry_shadow_alerts WHERE fired_at >= ? ORDER BY fired_at", (since_iso,)).fetchall()
        aliases = con.execute(
            "SELECT name_core, ticker, company, times_seen FROM entity_aliases "
            "WHERE first_seen >= ? ORDER BY times_seen DESC", (since_iso,)).fetchall()
        total_aliases = con.execute("SELECT COUNT(*) FROM entity_aliases").fetchone()[0]
    sent_note = ("These were sent to you marked NEW COMPANY, except the ones marked "
                 "'partial name, not sent': confirm those before they count." if MODE == "notify"
                 else "None of these were sent as alerts.")
    lines = ["Companies outside our hand-picked list, recognised automatically from the SEC list "
             "of all companies on NYSE, Nasdaq and OTC. Please check that each company name below "
             f"really belongs to the stock it was linked to. {sent_note}", ""]
    lines.append(f"Alerts for these companies, last {days} days: {len(shadow)}"
                 + (" (showing the latest 25)" if len(shadow) > 25 else ""))
    for fired, src, tkr, comp, as_name, rule, tier, amt, ratio in shadow[-25:]:
        lines.append(f"  {fired[:10]} {src:<11} [{tkr}] {comp[:30]}  ${float(amt or 0):,.0f} "
                     f"{float(ratio or 0):.2f}% {tier}")
        how = "partial name, not sent" if rule == "prefix" else rule
        lines.append(f"      matched '{as_name[:60]}' ({how})")
    lines.append("")
    lines.append(f"New links 'subsidiary name -> listed parent company' learned this week: "
                 f"{len(aliases)} (total {total_aliases})")
    for core, tkr, comp, n in aliases[:50]:
        lines.append(f"  {core[:45]:<45} -> {tkr} ({(comp or '')[:30]})")
    if len(aliases) > 50:
        lines.append(f"  ... and {len(aliases) - 50} more (showing the 50 seen most often)")
    lines += ["", "A wrong match? Tell Claude the name; it goes into registry_overrides.json."]
    subject = f"Registry review -- {len(shadow)} would-be alerts, {len(aliases)} new links"
    return subject, "\n".join(lines)
