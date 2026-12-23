"""Alert scorecard: how did the stock move after each alert?

For every alert any pipeline has fired (USAspending, DoD, SEC 8-K, Form 4),
this measures the share price reaction after the alert went out. Reports
show the stock's own price change (a trading strategy, not judged against
the market); the S&P 500 (SPY) figures are kept only in the CSV:

    base   = last US close at or before the moment the alert fired
             (what you could still act on when the alert arrived)
    +1d / +5d / +20d = close N trading days later
    ret    = stock price change since base
    excess = stock return - SPY return over the same days (CSV only)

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
_HORIZONS = (1, 2, 3, 4, 5, 20)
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


def _dod_tier(r: Dict[str, Any], kind: str) -> Optional[str]:
    """Today's DoD tier rules applied to stored alerts, so alerts fired before
    the Big Ticket split (3 Dec 2026) are grouped the same way as new ones.
    None = the alert would not fire today (below 1% and not a $500M award)."""
    ratio = float(r.get("ratio_pct") or 0)
    if ratio >= CONFIG.tier_big_impact_threshold * 100:
        return "Big Impact"
    if ratio >= CONFIG.tier_important_threshold * 100:
        return "Important"
    if kind == "award" and float(r.get("amount") or 0) >= 500_000_000:
        return "Big Ticket"
    if ratio >= CONFIG.material_ratio_threshold * 100:
        return "Regular"
    return None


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
                    "tier": r.get("tier") or "Regular",
                    "amount": r.get("modification_amount")})
    for r in rows("SELECT * FROM dod_alert_history"):
        ann = _dod_announce_date(r.get("article_url") or "")
        kind = _dod_amount_kind(r)
        tier = _dod_tier(r, kind)
        if tier is None:
            continue          # sub-1% alerts sent before 4 Dec 2026: not counted
        out.append({"source": "DoD", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": r.get("tier") or "",
                    "tier": tier,
                    "amount": r.get("amount"), "kind": kind,
                    "announced": ann.isoformat() if ann else ""})
    for r in rows("SELECT * FROM sec_alert_history"):
        out.append({"source": "SEC 8-K", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"],
                    "label": "1.01" if r.get("is_material_agreement") else "other item",
                    "amount": r.get("max_amount")})
    for r in rows("SELECT * FROM registry_shadow_alerts WHERE rule != 'prefix'"):  # unconfirmed partial-name matches are not sent
        out.append({"source": "Registry", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": f"{r.get('source','')} {r.get('tier','')}",
                    "tier": r.get("tier") or "Regular",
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


# ---------- report (plain language) ----------

_INTRO = (
    "How to read: each result is the % change of the stock's own price since the last "
    "market close before the alert (no market comparison).\n"
    "  Went up = share of alerts where the stock price was higher than at the alert\n"
    "  Avg if all trades executed = mean % change if every alert had been traded\n"
    "  Too few = fewer than 5 alerts measured, no figures yet\n"
    "Several alerts for the same company on the same day count once (the largest)."
)

_GROUPS = [
    ("USAspending federal payments", lambda a: a["source"] == "USAspending"),
    ("DoD contracts, money awarded", lambda a: a["source"] == "DoD" and a.get("kind", "award") == "award"),
    ("DoD ceilings and shared pools, no money awarded yet",
     lambda a: a["source"] == "DoD" and a.get("kind", "award") != "award"),
    ("SEC 8-K contract announcements", lambda a: a["source"] == "SEC 8-K"),
    ("Form 4 insider buying", lambda a: a["source"] == "Form 4"),
    ("New companies, auto-matched (unverified)", lambda a: a["source"] == "Registry"),
]

# Impact levels, biggest first: the overall average mixes small and large
# contracts; what matters is whether the BIG ones move the stock.
_TIERS = [
    ("Big Impact", "4.5%+ of company value"),
    ("Important", "3-4.5%"),
    ("Big Ticket", "$500M+, under 3%"),
    ("Regular", "1-3% of company value"),
]
_TIERED_SOURCES = {"USAspending", "DoD", "Registry"}


def _stat(vals: List[float]) -> str:
    if len(vals) < _MIN_N_FOR_AVERAGE:
        return "too few"
    up = round(100 * sum(v > 0 for v in vals) / len(vals))
    return f"went up {up}%, avg if all trades executed {statistics.mean(vals):+.1f}%"


_TIER_RANK = {"Big Impact": 0, "Important": 1, "Big Ticket": 2, "Regular": 3}


def _one_per_company_day(g: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Three Lockheed contracts on one day are one stock move: keep the
    largest alert per company and base day, so busy names don't dominate."""
    best: Dict[tuple, Dict[str, Any]] = {}
    for a in g:
        key = (a["ticker"], a.get("base_day") or a["fired_dt"].date().isoformat())
        cur = best.get(key)
        if cur is None or float(a.get("amount") or 0) > float(cur.get("amount") or 0):
            best[key] = a
    return list(best.values())


def _vals(g: List[Dict[str, Any]], h: int) -> List[float]:
    return [a[f"ret_{h}d"] for a in g if f"ret_{h}d" in a]


def _amount_str(a: Dict[str, Any]) -> str:
    amt = float(a.get("amount") or 0)
    return f"${amt / 1e9:,.1f}B" if amt >= 1e9 else (f"${amt / 1e6:,.0f}M" if amt >= 1e6 else "")


def build_report(alerts: List[Dict[str, Any]], since: datetime) -> tuple:
    now = datetime.now(timezone.utc)
    measured = sum("ret_1d" in a for a in alerts)
    lines = [_INTRO, "", f"Alerts since {since.date().isoformat()}: {len(alerts)} ({measured} measured)", ""]
    for title, pred in _GROUPS:
        raw = [a for a in alerts if pred(a)]
        g = _one_per_company_day(raw)
        lines.append(f"{title} ({len(raw)} alerts, {len(g)} company-days)" if raw else f"{title} (0)")
        if not g:
            lines.append("")
            continue
        for h, label in ((1, "After 1 day:  "), (5, "After 5 days: "), (20, "After 20 days:")):
            lines.append(f"  {label} {_stat(_vals(g, h))}")
        if g[0]["source"] in _TIERED_SOURCES and "ceilings" not in title:
            lines.append("  By impact:")
            for tier, meaning in _TIERS:
                t = [a for a in g if a.get("tier") == tier]
                if t:
                    lines.append(f"    {tier} ({meaning}), {len(t)}:")
                    lines.append(f"      5 days: {_stat(_vals(t, 5))}")
                    lines.append(f"      20 days: {_stat(_vals(t, 20))}")
        lines.append("")

    # Every large alert by name, so single cases can be checked by eye.
    big, seen = [], set()
    for a in alerts:   # the same contract repeated in two daily articles counts once
        key = (a["ticker"], round(float(a.get("amount") or 0)), a.get("base_day"))
        if a.get("tier") in ("Big Impact", "Big Ticket") and key not in seen:
            seen.add(key)
            big.append(a)
    if big:
        lines.append("All Big Impact and Big Ticket alerts (% price change after 5 and 20 days):")
        for a in sorted(big, key=lambda a: a["fired_dt"], reverse=True):
            kind = " ceiling" if a.get("kind") not in (None, "award") else ""
            r5 = f"{a['ret_5d']:+.1f}%" if "ret_5d" in a else "..."
            r20 = f"{a['ret_20d']:+.1f}%" if "ret_20d" in a else "..."
            lines.append(f"  {a['fired_dt']:%b %d %Y} {a['ticker']} {_amount_str(a)}{kind} "
                         f"({a['tier']}, {a['source']}): 5d {r5} | 20d {r20}")
        lines.append("")
    lags = [a["lag_days"] for a in alerts if "lag_days" in a]
    if lags:
        lines.append(f"DoD delay from announcement to alert: usually {statistics.median(lags):.0f} day(s), "
                     f"at most {max(lags)}.")
    lines.append("A measurement of the tool, not investment advice.")
    subject = f"Weekly alert scorecard ({now.date().isoformat()})"
    return subject, "\n".join(lines)


def build_followup(alerts: List[Dict[str, Any]], days: int = 10) -> tuple:
    """Day-by-day: how much each recent alert's stock price has changed."""
    now = datetime.now(timezone.utc)
    recent = [a for a in alerts if a["fired_dt"] >= now - timedelta(days=days)]
    lines = ["How the stock price moved after each recent alert. Each number is the % change "
             "of the stock's own price since the last market close before the alert "
             "(no market comparison). Day 1 = the first trading day after the alert; "
             "'...' = that day has not closed yet.", ""]
    if not recent:
        lines.append(f"No alerts in the last {days} days.")
    for a in sorted(recent, key=lambda a: a["fired_dt"], reverse=True):
        amt = float(a.get("amount") or 0)
        amt_s = f"${amt / 1e6:,.0f}M" if amt >= 1e6 else (f"${amt:,.0f}" if amt else "")
        what = {"DoD": "War Dept. contract", "USAspending": "federal payment",
                "SEC 8-K": "contract filing", "Form 4": "insider buying",
                "Registry": "NEW COMPANY (unverified)"}.get(a["source"], a["source"])
        lines.append(f"{a['company']} ({a['ticker']}) -- {what} {amt_s}, alert {a['fired_dt']:%b %d}")
        if not a.get("priced"):
            lines.append("   no price data for this stock")
            continue
        cells = [f"day {h}: {a[f'ret_{h}d']:+.1f}%" if f"ret_{h}d" in a else f"day {h}: ..."
                 for h in (1, 2, 3, 4, 5)]
        lines.append("   " + " | ".join(cells))
    subject = f"Weekly follow-up: how stocks moved after each alert ({now.date().isoformat()})"
    return subject, "\n".join(lines)


def recent_followup(days: int = 10) -> Optional[tuple]:
    """Follow-up for an ad-hoc run. None if there is nothing to report."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    alerts = load_alerts(since)
    if not alerts:
        return None
    closes = fetch_closes([a["ticker"] for a in alerts], start=since.date() - timedelta(days=10))
    measure(alerts, closes)
    return build_followup(alerts, days)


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
    # Day-by-day moves of the last two weeks' alerts: last week's are complete
    # (days 1-5), this week's show the days that have closed so far.
    f_subject, f_body = build_followup(alerts, days=14)
    print(f_subject)
    print(f_body)
    import registry
    r_subject, r_body = registry.weekly_review()
    print(r_subject)
    print(r_body)
    if args.send:
        import alerts as alerts_mod
        alerts_mod._deliver(subject, body)
        alerts_mod._deliver(f_subject, f_body)
        alerts_mod._deliver(r_subject, r_body)
        alerts_mod.exit_if_undelivered()


if __name__ == "__main__":
    main()
