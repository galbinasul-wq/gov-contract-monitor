"""SQLite-backed state for the monitor.

Three tables:
- seen_awards    : dedup keys so we don't re-alert on the same transaction
- alert_history  : every alert we've ever fired (used by the daily summary)
- scan_log       : a record of each scan run (used by the daily summary)
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any

from config import CONFIG


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(CONFIG.state_db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_awards (
            award_id TEXT PRIMARY KEY,
            seen_at  TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_history (
            transaction_id      TEXT PRIMARY KEY,
            fired_at            TEXT NOT NULL,
            ticker              TEXT,
            company             TEXT,
            tier                TEXT,
            modification_amount REAL,
            total_award_amount  REAL,
            market_cap          REAL,
            cap_band            TEXT,
            ratio_pct           REAL,
            agency              TEXT,
            description         TEXT,
            action_date         TEXT,
            award_id            TEXT,
            recipient_name      TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS scan_log (
            scan_at            TEXT PRIMARY KEY,
            candidates_scanned INTEGER NOT NULL,
            alerts_fired       INTEGER NOT NULL
        )
    """)
    # B5: why candidates were rejected, as JSON {reason: count}. Added in place.
    if "rejections" not in {r[1] for r in conn.execute("PRAGMA table_info(scan_log)")}:
        conn.execute("ALTER TABLE scan_log ADD COLUMN rejections TEXT")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sec_seen_filings (
            accession_number TEXT PRIMARY KEY,
            seen_at          TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sec_alert_history (
            accession_number      TEXT PRIMARY KEY,
            fired_at              TEXT NOT NULL,
            ticker                TEXT,
            company               TEXT,
            filing_date           TEXT,
            items                 TEXT,
            is_material_agreement INTEGER,
            hyperscalers          TEXT,
            max_amount            REAL,
            filing_url            TEXT,
            snippet               TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sec_scan_log (
            scan_at         TEXT PRIMARY KEY,
            filings_scanned INTEGER NOT NULL,
            alerts_fired    INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS form4_seen_filings (
            accession_number TEXT PRIMARY KEY,
            seen_at          TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS form4_alert_history (
            signature        TEXT PRIMARY KEY,
            fired_at         TEXT NOT NULL,
            ticker           TEXT,
            company          TEXT,
            signal_type      TEXT,
            insiders_count   INTEGER,
            total_value      REAL,
            detail           TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS form4_scan_log (
            scan_at           TEXT PRIMARY KEY,
            companies_scanned INTEGER NOT NULL,
            filings_seen      INTEGER NOT NULL,
            alerts_fired      INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dod_seen_contracts (
            signature TEXT PRIMARY KEY,
            seen_at   TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dod_alert_history (
            signature   TEXT PRIMARY KEY,
            fired_at    TEXT NOT NULL,
            ticker      TEXT,
            company     TEXT,
            amount      REAL,
            ratio_pct   REAL,
            tier        TEXT,
            service     TEXT,
            contract_id TEXT,
            article_url TEXT,
            description TEXT
        )
    """)
    # B4: what the headline amount is (award / ceiling / multiple_award) and
    # the money obligated at award. Added in place to existing databases.
    _dod_cols = {r[1] for r in conn.execute("PRAGMA table_info(dod_alert_history)")}
    for _col, _typ in (("amount_type", "TEXT"), ("obligated_amount", "REAL")):
        if _col not in _dod_cols:
            conn.execute(f"ALTER TABLE dod_alert_history ADD COLUMN {_col} {_typ}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dod_parsed_articles (
            url        TEXT PRIMARY KEY,
            contracts  INTEGER NOT NULL,
            parsed_at  TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS dod_scan_log (
            scan_at        TEXT PRIMARY KEY,
            articles       INTEGER NOT NULL,
            contracts_seen INTEGER NOT NULL,
            alerts_fired   INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bulk_download_log (
            started_at       TEXT PRIMARY KEY,
            ended_at         TEXT,
            success          INTEGER NOT NULL,
            file_name        TEXT,
            zip_size_bytes   INTEGER,
            rows_scanned     INTEGER,
            rows_matched     INTEGER,
            error_message    TEXT
        )
    """)
    return conn


# ---------- dedup ----------

def is_seen(award_id: str) -> bool:
    with _conn() as c:
        cur = c.execute("SELECT 1 FROM seen_awards WHERE award_id = ?", (award_id,))
        return cur.fetchone() is not None


def mark_seen(award_id: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO seen_awards (award_id, seen_at) VALUES (?, ?)",
            (award_id, datetime.now(timezone.utc).isoformat()),
        )


# ---------- alert history ----------

def record_alert(alert: Dict[str, Any]) -> None:
    """Append an alert to the history table (idempotent on transaction_id)."""
    with _conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO alert_history (
                transaction_id, fired_at, ticker, company, tier,
                modification_amount, total_award_amount, market_cap, cap_band,
                ratio_pct, agency, description, action_date, award_id, recipient_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alert.get("transaction_id") or alert.get("award_id"),
                datetime.now(timezone.utc).isoformat(),
                alert.get("ticker"),
                alert.get("company"),
                alert.get("tier"),
                alert.get("modification_amount"),
                alert.get("total_award_amount"),
                alert.get("market_cap"),
                alert.get("cap_band"),
                alert.get("ratio_pct"),
                alert.get("agency"),
                (alert.get("description") or "")[:500],
                alert.get("action_date"),
                alert.get("award_id"),
                alert.get("recipient_name"),
            ),
        )


def recent_alerts(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM alert_history WHERE fired_at >= ? ORDER BY ratio_pct DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- scan log ----------

def record_scan(candidates: int, alerts: int, rejections: Dict[str, int] = None) -> None:
    import json
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO scan_log (scan_at, candidates_scanned, alerts_fired, rejections) "
            "VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), candidates, alerts,
             json.dumps(rejections or {}, sort_keys=True)),
        )


def recent_scans(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM scan_log WHERE scan_at >= ? ORDER BY scan_at DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- SEC: dedup ----------

def is_seen_sec_filing(accession: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "SELECT 1 FROM sec_seen_filings WHERE accession_number = ?", (accession,)
        )
        return cur.fetchone() is not None


def mark_seen_sec_filing(accession: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO sec_seen_filings (accession_number, seen_at) VALUES (?, ?)",
            (accession, datetime.now(timezone.utc).isoformat()),
        )


# ---------- SEC: alert history ----------

def record_sec_alert(alert: Dict[str, Any]) -> None:
    with _conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO sec_alert_history (
                accession_number, fired_at, ticker, company, filing_date,
                items, is_material_agreement, hyperscalers, max_amount,
                filing_url, snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alert.get("accession_number"),
                datetime.now(timezone.utc).isoformat(),
                alert.get("ticker"),
                alert.get("company"),
                alert.get("filing_date"),
                alert.get("items"),
                1 if alert.get("is_material_agreement") else 0,
                ",".join(alert.get("hyperscalers", [])),
                alert.get("max_amount") or 0,
                alert.get("filing_url"),
                (alert.get("snippet") or "")[:1000],
            ),
        )


def recent_sec_alerts(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM sec_alert_history WHERE fired_at >= ? ORDER BY filing_date DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- SEC: scan log ----------

def record_sec_scan(filings: int, alerts: int) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO sec_scan_log (scan_at, filings_scanned, alerts_fired) VALUES (?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), filings, alerts),
        )


def recent_sec_scans(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM sec_scan_log WHERE scan_at >= ? ORDER BY scan_at DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- Form 4: dedup + alert history ----------

def is_seen_form4(accession: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "SELECT 1 FROM form4_seen_filings WHERE accession_number = ?", (accession,)
        )
        return cur.fetchone() is not None


def mark_seen_form4(accession: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO form4_seen_filings (accession_number, seen_at) VALUES (?, ?)",
            (accession, datetime.now(timezone.utc).isoformat()),
        )


def form4_alert_already_fired(signature: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "SELECT 1 FROM form4_alert_history WHERE signature = ?", (signature,)
        )
        return cur.fetchone() is not None


def record_form4_alert(alert: Dict[str, Any]) -> None:
    with _conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO form4_alert_history (
                signature, fired_at, ticker, company, signal_type,
                insiders_count, total_value, detail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                alert.get("signature"),
                datetime.now(timezone.utc).isoformat(),
                alert.get("ticker"),
                alert.get("company"),
                alert.get("signal_type"),
                alert.get("insiders_count"),
                alert.get("total_value") or 0,
                (alert.get("detail") or "")[:2000],
            ),
        )


def recent_form4_alerts(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM form4_alert_history WHERE fired_at >= ? ORDER BY total_value DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


def record_form4_scan(companies: int, filings: int, alerts: int) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO form4_scan_log "
            "(scan_at, companies_scanned, filings_seen, alerts_fired) VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), companies, filings, alerts),
        )


def recent_form4_scans(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM form4_scan_log WHERE scan_at >= ? ORDER BY scan_at DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- DoD: dedup + alert history + scan log ----------

def is_seen_dod_contract(signature: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "SELECT 1 FROM dod_seen_contracts WHERE signature = ?", (signature,)
        )
        return cur.fetchone() is not None


def mark_seen_dod_contract(signature: str) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO dod_seen_contracts (signature, seen_at) VALUES (?, ?)",
            (signature, datetime.now(timezone.utc).isoformat()),
        )


def record_dod_alert(alert: Dict[str, Any], signature: str) -> None:
    with _conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO dod_alert_history (
                signature, fired_at, ticker, company, amount, ratio_pct,
                tier, service, contract_id, article_url, description,
                amount_type, obligated_amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signature,
                datetime.now(timezone.utc).isoformat(),
                alert.get("ticker"),
                alert.get("company"),
                float(alert.get("amount") or 0),
                float(alert.get("ratio_pct") or 0),
                alert.get("tier"),
                alert.get("service"),
                alert.get("contract_id"),
                alert.get("article_url"),
                (alert.get("description") or "")[:1500],
                alert.get("amount_type") or "award",
                alert.get("obligated_amount"),
            ),
        )


def recent_dod_alerts(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM dod_alert_history WHERE fired_at >= ? ORDER BY amount DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


def mark_dod_article_parsed(url: str, contracts: int) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO dod_parsed_articles (url, contracts, parsed_at) VALUES (?, ?, ?)",
            (url, contracts, datetime.now(timezone.utc).isoformat()),
        )


def is_dod_article_parsed(url: str) -> bool:
    with _conn() as c:
        return c.execute("SELECT 1 FROM dod_parsed_articles WHERE url = ?", (url,)).fetchone() is not None


def record_dod_scan(articles: int, contracts: int, alerts: int) -> None:
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO dod_scan_log "
            "(scan_at, articles, contracts_seen, alerts_fired) VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), articles, contracts, alerts),
        )


def recent_dod_scans(hours: int = 24) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM dod_scan_log WHERE scan_at >= ? ORDER BY scan_at DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]


# ---------- Bulk download diagnostics ----------

def record_bulk_download(
    started_at: str, ended_at: str, success: bool,
    file_name: str = "", zip_size_bytes: int = 0,
    rows_scanned: int = 0, rows_matched: int = 0,
    error_message: str = "",
) -> None:
    """Log one bulk-download attempt so we can see timing/size trends over weeks."""
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO bulk_download_log "
            "(started_at, ended_at, success, file_name, zip_size_bytes, "
            " rows_scanned, rows_matched, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (started_at, ended_at, 1 if success else 0, file_name,
             zip_size_bytes, rows_scanned, rows_matched, error_message),
        )


def recent_bulk_downloads(hours: int = 168) -> List[Dict[str, Any]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with _conn() as c:
        c.row_factory = sqlite3.Row
        cur = c.execute(
            "SELECT * FROM bulk_download_log WHERE started_at >= ? ORDER BY started_at DESC",
            (cutoff,),
        )
        return [dict(r) for r in cur.fetchall()]
