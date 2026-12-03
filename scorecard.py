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


def _dod_tier(r: Dict[str, Any], kind: str) -> str:
    """Today's DoD tier rules applied to stored alerts, so alerts fired before
    the Big Ticket split (3 Dec 2026) are grouped the same way as new ones."""
    ratio = float(r.get("ratio_pct") or 0)
    if ratio >= CONFIG.tier_big_impact_threshold * 100:
        return "Big Impact"
    if ratio >= CONFIG.tier_important_threshold * 100:
        return "Important"
    if kind == "award" and float(r.get("amount") or 0) >= 500_000_000:
        return "Big Ticket"
    return "Regular"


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
        out.append({"source": "DoD", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"], "label": r.get("tier") or "",
                    "tier": _dod_tier(r, kind),
                    "amount": r.get("amount"), "kind": kind,
                    "announced": ann.isoformat() if ann else ""})
    for r in rows("SELECT * FROM sec_alert_history"):
        out.append({"source": "SEC 8-K", "ticker": r["ticker"], "company": r["company"],
                    "fired_at": r["fired_at"],
                    "label": "1.01" if r.get("is_material_agreement") else "other item",
                    "amount": r.get("max_amount")})
    for r in rows("SELECT * FROM registry_shadow_alerts"):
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
    "The question: when the bot sends an alert, does that company's stock then do better "
    "than the US stock market as a whole?\n"
    "How it is measured: we take the share price at the last market close before the alert "
    "and compare the stock's move with the S&P 500 index (the SPY fund) over the next "
    "trading days. 'Ahead of the market' means the stock rose more, or fell less, than the "
    "market over the same days. A 'typical alert' is the middle result: half of the alerts "
    "did better than it, half did worse."
)

_GROUPS = [
    ("Federal contract payments (USAspending.gov)",
     "Payments worth at least 1% of the company's stock market value.",
     lambda a: a["source"] == "USAspending"),
    ("Department of War contracts, money awarded",
     "Daily contract announcements where the company actually won the money.",
     lambda a: a["source"] == "DoD" and a.get("kind", "award") == "award"),
    ("Department of War, ceilings and shared pools",
     "Maximum values or pools shared by several companies; no money won yet.",
     lambda a: a["source"] == "DoD" and a.get("kind", "award") != "award"),
    ("New customer contracts announced to the SEC (8-K)",
     "Companies telling investors about a new contract.",
     lambda a: a["source"] == "SEC 8-K"),
    ("Insider buying (Form 4)",
     "Directors or managers buying their own company's shares.",
     lambda a: a["source"] == "Form 4"),
    ("New companies, matched automatically",
     "Companies outside the hand-picked list; still being verified.",
     lambda a: a["source"] == "Registry"),
]
_MIN_FOR_VERDICT = 20

# Impact levels, biggest first. The overall average mixes small and large
# contracts; the useful question is whether the BIG ones move the stock.
_TIERS = [
    ("Big Impact", "contract worth 4.5% or more of the company's stock market value"),
    ("Important", "3% to 4.5% of the company's value"),
    ("Big Ticket", "$500 million or more, but under 3% of the company's value"),
    ("Regular", "1% to 3% of the company's value, or a hand-picked large company"),
]
_TIERED_SOURCES = {"USAspending", "DoD", "Registry"}


def _tier_lines(g: List[Dict[str, Any]]) -> List[str]:
    out = ["  By impact:"]
    for tier, meaning in _TIERS:
        t = [a for a in g if a.get("tier") == tier]
        if not t:
            continue
        vals = [a["excess_5d"] for a in t if "excess_5d" in a]
        if len(vals) < _MIN_N_FOR_AVERAGE:
            stat = f"only {len(vals)} measured after 5 days"
        else:
            beat = round(100 * sum(v > 0 for v in vals) / len(vals))
            stat = (f"after 5 days ahead of the market in {beat} of every 100; "
                    f"typical alert {_pts(statistics.median(vals))}, "
                    f"average {statistics.mean(vals):+.1f} points")
        out.append(f"   - {tier} ({meaning}): {len(t)} alert{'' if len(t) == 1 else 's'} -- {stat}.")
    return out


def _pts(v: float) -> str:
    return f"{abs(v):.1f} percentage points {'ahead of' if v >= 0 else 'behind'} the market"


def _group_lines(title: str, desc: str, g: List[Dict[str, Any]]) -> List[str]:
    out = [f"{title}: {len(g)} alerts"]
    if desc:
        out.append(f"  ({desc})")
    if not g:
        return out
    for h in (1, 5):
        vals = [a[f"excess_{h}d"] for a in g if f"excess_{h}d" in a]
        day = "1 trading day" if h == 1 else f"{h} trading days"
        if len(vals) < _MIN_N_FOR_AVERAGE:
            out.append(f"  After {day}: only {len(vals)} measured so far.")
            continue
        beat = round(100 * sum(v > 0 for v in vals) / len(vals))
        out.append(f"  After {day}: ahead of the market in {beat} of every 100 alerts; "
                   f"typical alert {_pts(statistics.median(vals))}.")
    vals5 = [a["excess_5d"] for a in g if "excess_5d" in a]
    if len(vals5) < _MIN_FOR_VERDICT:
        out.append(f"  Verdict: too early to judge (fewer than {_MIN_FOR_VERDICT} alerts measured).")
    else:
        beat = sum(v > 0 for v in vals5) / len(vals5)
        med = statistics.median(vals5)
        if beat >= 0.55 and med > 0:
            out.append("  Verdict: encouraging -- after these alerts the stock more often beat the market.")
        elif beat <= 0.45 and med < 0:
            out.append("  Verdict: no edge -- after these alerts the stock more often lagged the market.")
        else:
            out.append("  Verdict: unclear so far -- no consistent pattern.")
    return out


def build_report(alerts: List[Dict[str, Any]], since: datetime) -> tuple:
    now = datetime.now(timezone.utc)
    measured = sum("excess_1d" in a for a in alerts)
    lines = [_INTRO, "",
             f"Alerts since {since.date().isoformat()}: {len(alerts)}, of which {measured} "
             f"could be measured so far.", ""]
    for title, desc, pred in _GROUPS:
        g = [a for a in alerts if pred(a)]
        lines += _group_lines(title, desc, g)
        if g and g[0]["source"] in _TIERED_SOURCES and "ceiling" not in title:
            lines += _tier_lines(g)
        lines.append("")
    lags = [a["lag_days"] for a in alerts if "lag_days" in a]
    if lags:
        lines.append(f"Speed: a Department of War announcement usually reaches you "
                     f"{statistics.median(lags):.0f} day(s) after it was published "
                     f"(slowest: {max(lags)} days).")
        lines.append("")
    lines.append("You get a day-by-day follow-up of every recent alert with the daily summary. "
                 "This measures the tool; it is not investment advice, and past results do not "
                 "predict future ones.")
    subject = f"Weekly check: do our alerts come before stock moves? ({now.date().isoformat()})"
    return subject, "\n".join(lines)


def build_followup(alerts: List[Dict[str, Any]], days: int = 10) -> tuple:
    """Day-by-day: how far ahead of / behind the market each recent alert is."""
    now = datetime.now(timezone.utc)
    recent = [a for a in alerts if a["fired_dt"] >= now - timedelta(days=days)]
    lines = ["How the stock moved after each recent alert, compared with the whole US market "
             "(S&P 500). Each number is percentage points ahead (+) or behind (-) the market, "
             "counted from the last market close before the alert. Day 1 = the first trading "
             "day after the alert; '...' = that day has not closed yet.", ""]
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
        cells = [f"day {h}: {a[f'excess_{h}d']:+.1f}" if f"excess_{h}d" in a else f"day {h}: ..."
                 for h in (1, 2, 3, 4, 5)]
        lines.append("   " + " | ".join(cells))
    subject = f"Follow-up: how stocks moved after recent alerts ({now.date().isoformat()})"
    return subject, "\n".join(lines)


def recent_followup(days: int = 10) -> Optional[tuple]:
    """Used by the daily summary. None if there is nothing to report."""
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
