"""Alert scorecard: how did the stock move after each alert?

For every alert any pipeline has fired (USAspending, DoD, SEC 8-K, Form 4),
this measures the share price reaction after the alert went out, against
the S&P 500 (SPY):

    base   = last US close at or before the moment the alert fired
             (what you could still act on when the alert arrived)
    +1d / +5d / +20d = close N trading days later
    excess = stock return - SPY return over the same days

Nothing is stored: the scorecard is recomputed from the alert history every
time, so it always reflects the full record. It is sent weekly (scorecard.yml)
and writes every measured alert to scorecard_alerts.csv for download.

For DoD it also reports the lag between the war.gov announcement and the
alert (Wayback fetches can add 1-3 days).

Usage:
    python scorecard.py --print          # print only
    python scorecard.py --send           # print + Telegram/email
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import statistics
from datetime import datetime, timezone, timedelta, date, time
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from config import CONFIG

_NY = ZoneInfo("America/New_York")
_HORIZONS = (1, 5, 20)
_MIN_N_FOR_AVERAGE = 5          # fewer measured alerts -> "too few to judge"
_CSV_PATH = "scorecard_alerts.csv"
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "march", "april", "may", "june", "july", "aug", "sept", "oct", "nov", "dec"], 1)}


# ---------- alert history ----------

def _parse_ts(s: str) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _dod_announce_date(url: str) -> Optional[date]:
    """'.../contracts-for-dec-2-2026/' -> 2026-12-02."""
    m = re.search(r"contracts-for-([a-z]+)-(\d{1,2})-(\d{4})", url or "", re.IGNORECASE)
    if not m:
        return None
    mon = m.group(1).lower()
    month = _MONTHS.get(mon) or next((v for k, v in _MONTHS.items() if k.startswith(mon[:3])), None)
    try:
        return date(int(m.group(3)), month, int(m.group(2))) if month else None
    except ValueError:
        return None


def _dod_amount_kind(row: Dict[str, Any]) -> str:
    if row.get("amount_type"):
        return row["amount_type"]
    # Alerts fired before B4 have no amount_type: classify the stored text.
    try:
        import dod_news
        text = row.get("description") or ""
        return dod_news.classify_amount(text, dod_news._DOLLAR_RE.search(text))
    except Exception:
        return "award"


def load_alerts(since: datetime, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    con = sqlite3.connect(db_path or CONFIG.state_db_path)
    con.row_factory = sqlite3.Row
    out: List[Dict[str, Any]] = []

    def rows(sql: str):
        try:
            return [dict(r) for r in con.execute(sql)]
        except sqlite3.OperationalError:
            return []          # table not created yet

    for r in rows("SELECT * FROM alert_history"):
        out.append({"source": "USAspending", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": r.get("tier") or "",
                    "amount": r.get("modification_amount")})
    for r in rows("SELECT * FROM dod_alert_history"):
        ann = _dod_announce_date(r.get("article_url") or "")
        out.append({"source": "DoD", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": r.get("tier") or "",
                    "amount": r.get("amount"), "kind": _dod_amount_kind(r),
                    "announced": ann.isoformat() if ann else ""})
    for r in rows("SELECT * FROM sec_alert_history"):
        out.append({"source": "SEC 8-K", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"],
                    "label": "1.01" if r.get("is_material_agreement") else "other item",
                    "amount": r.get("max_amount")})
    for r in rows("SELECT * FROM registry_shadow_alerts"):
        out.append({"source": "Registry", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": f"{r.get('source','')} {r.get('tier','')}",
                    "amount": r.get("amount")})
    for r in rows("SELECT * FROM form4_alert_history"):
        out.append({"source": "Form 4", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": r.get("signal_type") or "",
                    "amount": r.get("total_value")})
    con.close()

    kept = []
    for a in out:
        ts = _parse_ts(a["fired_at"])
        if ts and ts >= since and a.get("ticker"):
            a["fired_dt"] = ts
            kept.append(a)
    return sorted(kept, key=lambda a: a["fired_dt"])


# ---------- prices ----------

def _yahoo_symbol(ticker: str) -> str:
    return ticker.strip().upper().replace(".", "-")


def fetch_closes(tickers: List[str], start: date) -> Dict[str, Dict[date, float]]:
    """Daily adjusted closes {ticker: {date: close}} for tickers + SPY."""
    import yfinance as yf
    symbols = sorted({_yahoo_symbol(t) for t in tickers} | {"SPY"})
    data = yf.download(symbols, start=start.isoformat(), auto_adjust=True,
                       progress=False, threads=True, group_by="column")
    closes = data["Close"] if "Close" in data else data
    out: Dict[str, Dict[date, float]] = {}
    for sym in symbols:
        if sym not in getattr(closes, "columns", []):
            continue
        series = closes[sym].dropna()
        out[sym] = {ts.date(): float(v) for ts, v in series.items()}
    return out


# ---------- measurement ----------

def _base_index(trading_days: List[date], fired: datetime) -> Optional[int]:
    """Index of the last trading day whose 16:00 New York close is at or
    before the moment the alert fired."""
    best = None
    for i, d in enumerate(trading_days):
        close_at = datetime.combine(d, time(16, 0), tzinfo=_NY)
        if close_at <= fired:
            best = i
        else:
            break
    return best


def measure(alerts: List[Dict[str, Any]], closes: Dict[str, Dict[date, float]]) -> None:
    """Adds ret_Nd / spy_Nd / excess_Nd (in %) to each alert in place."""
    spy = closes.get("SPY", {})
    days = sorted(spy)
    for a in alerts:
        px = closes.get(_yahoo_symbol(a["ticker"]), {})
        a["priced"] = bool(px)
        b = _base_index(days, a["fired_dt"])
        if b is None or not px:
            continue
        base_day = days[b]
        a["base_day"] = base_day.isoformat()
        if a.get("announced"):
            a["lag_days"] = (a["fired_dt"].date() - date.fromisoformat(a["announced"])).days
        p0, s0 = px.get(base_day), spy.get(base_day)
        if not p0 or not s0:
            continue
        for h in _HORIZONS:
            if b + h >= len(days):
                break
            d = days[b + h]
            p, s = px.get(d), spy.get(d)
            if not p or not s:
                continue
            r, sr = (p / p0 - 1) * 100, (s / s0 - 1) * 100
            a[f"ret_{h}d"], a[f"spy_{h}d"], a[f"excess_{h}d"] = r, sr, r - sr


# ---------- report ----------

def _stats(group: List[Dict[str, Any]], h: int) -> str:
    vals = [a[f"excess_{h}d"] for a in group if f"excess_{h}d" in a]
    if len(vals) < _MIN_N_FOR_AVERAGE:
        return f"+{h}d: n={len(vals)} (too few)"
    hit = sum(v > 0 for v in vals) / len(vals) * 100
    return (f"+{h}d: n={len(vals)}  avg {statistics.mean(vals):+.2f}%  "
            f"median {statistics.median(vals):+.2f}%  beat SPY {hit:.0f}%")


def build_report(alerts: List[Dict[str, Any]], since: datetime) -> tuple:
    now = datetime.now(timezone.utc)
    lines = [f"Excess return vs SPY after each alert, measured from the last US close "
             f"before the alert. Alerts since {since.date().isoformat()}.", ""]

    groups: List[tuple] = [
        ("USAspending", lambda a: a["source"] == "USAspending"),
        ("DoD - money awarded", lambda a: a["source"] == "DoD" and a.get("kind", "award") == "award"),
        ("DoD - ceiling / shared pool", lambda a: a["source"] == "DoD" and a.get("kind", "award") != "award"),
        ("SEC 8-K", lambda a: a["source"] == "SEC 8-K"),
        ("Form 4", lambda a: a["source"] == "Form 4"),
        ("Registry matches (shadow, not sent)", lambda a: a["source"] == "Registry"),
    ]
    for name, pred in groups:
        g = [a for a in alerts if pred(a)]
        if not g:
            lines.append(f"{name}: no alerts")
            continue
        unpriced = sum(not a.get("priced") for a in g)
        lines.append(f"{name}  ({len(g)} alerts" + (f", {unpriced} without price data" if unpriced else "") + ")")
        for h in (1, 5):
            lines.append("  " + _stats(g, h))
        lines.append("")

    dod_big = [a for a in alerts if a["source"] == "DoD" and a.get("label") in ("Big Impact", "Important")
               and a.get("kind", "award") == "award"]
    if dod_big:
        lines.append("DoD Big Impact + Important (money awarded)")
        for h in (1, 5):
            lines.append("  " + _stats(dod_big, h))
        lines.append("")

    lags = [a["lag_days"] for a in alerts if "lag_days" in a]
    if lags:
        lines.append(f"DoD delay announcement -> alert: median {statistics.median(lags):.0f} days, "
                     f"max {max(lags)} days")
        lines.append("")

    recent = [a for a in alerts if a["fired_dt"] >= now - timedelta(days=7)]
    lines.append(f"Last 7 days ({len(recent)} alerts):")
    for a in sorted(recent, key=lambda a: a["fired_dt"])[-12:]:
        r1 = f"{a['excess_1d']:+.1f}%" if "excess_1d" in a else "pending"
        r5 = f"{a['excess_5d']:+.1f}%" if "excess_5d" in a else "pending"
        lines.append(f"  {a['fired_dt'].date()} {a['source']:<11} {a['ticker']:<6} "
                     f"{a.get('label','')[:14]:<14} +1d {r1:>7}  +5d {r5:>7}")
    lines += ["", "Past reactions are a measurement of this tool, not a forecast or advice. "
              "Full per-alert data: scorecard_alerts.csv in the workflow run."]

    measured = sum("excess_1d" in a for a in alerts)
    subject = f"Alert scorecard -- {measured} of {len(alerts)} alerts measured ({now.date().isoformat()})"
    return subject, "\n".join(lines)


def write_csv(alerts: List[Dict[str, Any]], path: str = _CSV_PATH) -> None:
    cols = ["fired_at", "source", "ticker", "company", "label", "kind", "amount", "announced",
            "lag_days", "base_day"] + [f"{k}_{h}d" for h in _HORIZONS for k in ("ret", "spy", "excess")]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for a in alerts:
            w.writerow({k: (round(v, 4) if isinstance(v, float) else v) for k, v in a.items()})


def main() -> None:
    p = argparse.ArgumentParser(description="Price reaction after every alert.")
    p.add_argument("--days", type=int, default=400, help="Alerts fired in the last N days.")
    p.add_argument("--send", action="store_true", help="Also send via Telegram/email.")
    p.add_argument("--print", dest="print_only", action="store_true")
    args = p.parse_args()

    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    alerts = load_alerts(since)
    if alerts:
        closes = fetch_closes([a["ticker"] for a in alerts],
                              start=min(a["fired_dt"] for a in alerts).date() - timedelta(days=10))
        measure(alerts, closes)
    write_csv(alerts)
    subject, body = build_report(alerts, since)
    print(subject)
    print(body)
    import registry
    r_subject, r_body = registry.weekly_review()
    print(r_subject)
    print(r_body)
    if args.send:
        import alerts as alerts_mod
        alerts_mod._deliver(subject, body)
        alerts_mod._deliver(r_subject, r_body)
        alerts_mod.exit_if_undelivered()


if __name__ == "__main__":
    main()
