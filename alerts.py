"""Alert sinks with 3-tier classification.

Tiers (based on modification / market_cap):
  Regular     : 1%   -- 3%   --> 🟢
  Important   : 3%   -- 4.5% --> 🟡
  Big Impact  : 4.5%+         --> 🔴
"""
from __future__ import annotations

import hashlib
import json
import re
import smtplib
import sys
from email.message import EmailMessage
from datetime import datetime, timezone
from typing import Tuple

import requests

from config import CONFIG


# ---------- delivery layer: Telegram + email (Resend, or Gmail SMTP fallback) ----------
# Every alert / summary goes through _deliver(). It reports per channel and
# remembers alerts that reached NO channel; exit_if_undelivered() then makes
# the workflow fail, so state is not committed and the next run retries.

_TELEGRAM_MAX = 4000          # Telegram's hard limit is 4096 characters
_undelivered: list = []       # subjects that reached no channel this run


def _channels_configured() -> bool:
    return bool(
        (CONFIG.telegram_bot_token and CONFIG.telegram_chat_id)
        or (CONFIG.resend_api_key and CONFIG.email_to)
        or (CONFIG.email_username and CONFIG.email_password and CONFIG.email_to)
    )


def _send_telegram(text: str) -> bool:
    if not (CONFIG.telegram_bot_token and CONFIG.telegram_chat_id):
        return False
    if len(text) > _TELEGRAM_MAX:
        text = text[: _TELEGRAM_MAX - 20] + "\n\n[...truncated]"
    url = f"https://api.telegram.org/bot{CONFIG.telegram_bot_token}/sendMessage"
    payload = {"chat_id": CONFIG.telegram_chat_id, "text": text,
               "disable_web_page_preview": True}
    for attempt in (1, 2):
        try:
            r = requests.post(url, json=payload, timeout=20)
            if r.ok and r.json().get("ok"):
                return True
            print(f"[alerts] Telegram send failed (HTTP {r.status_code}): {r.text[:200]}")
        except Exception as e:
            print(f"[alerts] Telegram send failed: {e}")
    return False


def _send_email(subject: str, body: str) -> bool:
    if CONFIG.resend_api_key and CONFIG.email_to:
        to = [a.strip() for a in CONFIG.email_to.split(",") if a.strip()]
        key = hashlib.sha256((subject + "\n" + body).encode("utf-8")).hexdigest()[:64]
        headers = {"Authorization": f"Bearer {CONFIG.resend_api_key}",
                   "Content-Type": "application/json",
                   "Idempotency-Key": f"alert/{key}"}
        payload = {"from": CONFIG.resend_from, "to": to,
                   "subject": subject, "text": body}
        for attempt in (1, 2):
            try:
                r = requests.post("https://api.resend.com/emails", json=payload,
                                  headers=headers, timeout=20)
                if r.ok:
                    return True
                print(f"[alerts] Resend send failed (HTTP {r.status_code}): {r.text[:200]}")
            except Exception as e:
                print(f"[alerts] Resend send failed: {e}")
        return False
    if CONFIG.email_username and CONFIG.email_password and CONFIG.email_to:
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = CONFIG.email_from or CONFIG.email_username
            msg["To"] = CONFIG.email_to
            msg.set_content(body)
            with smtplib.SMTP(CONFIG.email_smtp_host, CONFIG.email_smtp_port, timeout=20) as s:
                s.starttls()
                s.login(CONFIG.email_username, CONFIG.email_password)
                s.send_message(msg)
            return True
        except Exception as e:
            print(f"[alerts] Gmail SMTP send failed: {e}")
    return False


def _telegram_chunks(text: str, limit: int = 3900) -> list:
    """Split a long message on line breaks instead of cutting it off."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line[:limit]
    if cur:
        chunks.append(cur)
    n = len(chunks)
    return [c if i == 0 else f"(part {i + 1}/{n})\n{c}" for i, c in enumerate(chunks)]


def _deliver(subject: str, body: str) -> None:
    """Send to every configured channel; remember it if none succeeded.
    Long texts go to Telegram as several messages (1 per second)."""
    import time as _time
    tg_results = []
    for i, chunk in enumerate(_telegram_chunks(f"{subject}\n\n{body}")):
        if i:
            _time.sleep(1.1)        # Telegram: max 1 message/second per chat
        tg_results.append(_send_telegram(chunk))
    tg = bool(tg_results) and all(tg_results)
    em = _send_email(subject, body)
    if tg or em:
        if CONFIG.telegram_bot_token and not tg:
            print(f"::warning::Telegram failed, email OK: {subject}")
        if (CONFIG.resend_api_key or CONFIG.email_password) and not em:
            print(f"::warning::Email failed, Telegram OK: {subject}")
        return
    _undelivered.append(subject)
    print(f"::error::Alert reached no channel: {subject}")


def send_health_alert(source: str, problem: str) -> None:
    """B5: a pipeline that runs but cannot produce alerts must say so loudly,
    instead of looking like a quiet week."""
    subject = f"⚠️ [HEALTH] {source}: pipeline check failed"
    body = (
        f"{problem}\n\n"
        "The run finished, but this pattern usually means a broken input or a "
        "code bug, not a quiet market. Check the latest workflow log in GitHub Actions."
    )
    print(f"::warning::[health] {source}: {problem}")
    if _channels_configured():
        _deliver(subject, body)


def exit_if_undelivered() -> None:
    """Call at the end of a run. Fails the workflow if any alert reached no
    channel, so the state commit is skipped and the next run retries it."""
    if _undelivered:
        print(f"::error::{len(_undelivered)} alert(s) were not delivered; failing the run.")
        sys.exit(1)


# ---------- tier classification ----------

def classify_tier(ratio: float) -> Tuple[str, str]:
    """Return (tier_name, emoji) for a given materiality ratio (0.05 == 5%)."""
    if ratio >= CONFIG.tier_big_impact_threshold:
        return ("Big Impact", "🔴")
    if ratio >= CONFIG.tier_important_threshold:
        return ("Important", "🟡")
    return ("Regular", "🟢")


# ---------- formatting ----------

def _award_url(award_id: str) -> str:
    return f"https://www.usaspending.gov/award/{award_id}"


def _registry_note(alert: dict) -> str:
    """Alerts for companies outside the hand-picked watchlist say so plainly."""
    r = alert.get("registry")
    if not r:
        return ""
    return (
        "🔎 NEW COMPANY -- matched automatically, not yet verified\n"
        f"   '{r.get('matched_as', '')}' was linked to {r.get('name', '')} "
        f"({r.get('ticker', '')}, {r.get('exchange', '')}). If this link is wrong, say so.\n\n"
    )


# FPDS action type codes for contract modifications -> (short label, meaning)
_USA_KIND = {
    "C": ("funding mod", "money added to work already under contract; usually routine"),
    "G": ("option exercised", "the government used an option already in the contract; planned in advance"),
    "B": ("add-on", "extra work within the scope of the existing contract"),
    "A": ("add-on", "additional work added to the existing contract"),
    "D": ("change order", "a change to the existing contract's work"),
    "L": ("change order", "final terms agreed for an earlier change"),
    "H": ("definitization", "final price for work already under way"),
}


def usaspending_kind(alert: dict) -> tuple:
    """(short label, meaning) for a USAspending transaction: a new award or
    which kind of modification. Used in the subject and the message."""
    mod = (alert.get("modification_number") or "").strip().upper()
    code = (alert.get("action_type_code") or "").strip().upper()[:1]
    text = (alert.get("action_type") or "").upper()
    desc = (alert.get("description") or "").upper()
    if mod in ("", "0", "00", "000", "-NONE-") and not code:
        return ("new award", "a newly awarded contract")
    if code in _USA_KIND:
        return _USA_KIND[code]
    for word, key in (("FUNDING", "C"), ("OPTION", "G"), ("SUPPLEMENTAL", "B"),
                      ("CHANGE ORDER", "D"), ("DEFINITIZ", "H")):
        if word in text:
            return _USA_KIND[key]
    if re.search(r"INCREASE[A-Z ]{0,20}FUNDING|INCREMENTAL(LY)? FUND|ADD(ING)? FUNDS", desc):
        return _USA_KIND["C"]
    if re.search(r"EXERCISE[A-Z ]{0,30}OPTION", desc):
        return _USA_KIND["G"]
    return ("modification", "a change to an existing contract")


def _desc_amount_note(alert: dict) -> str:
    """When the description names a different 'by $X' amount than the
    obligation USAspending recorded, show both instead of leaving it unexplained."""
    m = re.search(r"\bBY\s+\$\s?([\d,]+(?:\.\d+)?)", (alert.get("description") or "").upper())
    if not m:
        return ""
    stated = float(m.group(1).replace(",", ""))
    recorded = float(alert.get("modification_amount") or 0)
    if not recorded or abs(stated - recorded) / recorded < 0.01:
        return ""
    return (f"  Note:               the description says ${stated:,.0f}; USAspending records "
            f"${recorded:,.0f} as this modification's obligation; the ratio uses the recorded "
            f"figure (USAspending does not say why the two differ)\n")


def _cut(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + " ..."


def format_message(alert: dict) -> str:
    tier = alert.get("tier") or "Regular"
    emoji = alert.get("tier_emoji") or "🟢"
    kind, meaning = usaspending_kind(alert)
    agency = alert.get("agency") or ""
    sub = alert.get("sub_agency") or ""
    agency_line = agency if not sub or sub.upper() == agency.upper() else f"{agency}  /  {sub}"
    lines = [
        f"{emoji} {tier.upper()} -- {kind.upper()}  [{alert['ticker']}]  {alert['company']}",
        f"  What it is:         {meaning}",
        f"  Recipient on file:  {alert['recipient_name']}",
        f"  Date:               {alert['action_date']}   (mod #{alert.get('modification_number') or '-'}"
        + (f", {alert['action_type'].lower()}" if alert.get("action_type") else "") + ")",
        f"  This obligation:    ${alert['modification_amount']:>15,.0f}   <-- money added by this action",
    ]
    if alert.get("obligated_to_date"):
        lines.append(f"  Obligated to date:  ${alert['obligated_to_date']:>15,.0f}   (all actions on this contract)")
    ceiling = alert.get("ceiling") or 0
    if ceiling:
        lines.append(f"  Contract ceiling:   ${ceiling:>15,.0f}   (maximum incl. all options, not money paid)")
    lines += [
        f"  Market cap:         ${alert['market_cap']:>15,.0f}   ({alert['cap_band']}-cap)",
        f"  Material ratio:     {alert['ratio_pct']:.2f}% of market cap  [{tier} tier]",
        f"  Awarding agency:    {agency_line}",
    ]
    if alert.get("start_date") or alert.get("end_date"):
        lines.append(f"  Period of work:     {alert.get('start_date') or '?'} -> {alert.get('end_date') or '?'}")
    base = alert.get("award_description") or ""
    if base and base.strip().upper() != (alert.get("description") or "").strip().upper():
        lines.append(f"  Contract is for:    {_cut(base, 300)}")
    lines.append(f"  This action:        {_cut(alert.get('description') or '', 500)}")
    note = _desc_amount_note(alert)
    return _registry_note(alert) + "\n".join(lines) + "\n" + note + f"  Award URL:          {_award_url(alert['award_id'])}"


# ---------- sinks ----------

def send_console(alert: dict) -> None:
    bar = "=" * 78
    print("\n" + bar)
    print(format_message(alert))
    print(bar)


def send_discord(alert: dict) -> None:
    if not CONFIG.discord_webhook_url:
        return
    try:
        requests.post(
            CONFIG.discord_webhook_url,
            json={"content": "```\n" + format_message(alert) + "\n```"},
            timeout=10,
        )
    except Exception as e:
        print(f"[alerts] Discord send failed: {e}")


def send_slack(alert: dict) -> None:
    if not CONFIG.slack_webhook_url:
        return
    try:
        requests.post(
            CONFIG.slack_webhook_url,
            json={"text": "```\n" + format_message(alert) + "\n```"},
            timeout=10,
        )
    except Exception as e:
        print(f"[alerts] Slack send failed: {e}")


def send_email(alert: dict) -> None:
    if not _channels_configured():
        return
    try:
        tier = alert.get("tier") or "Regular"
        emoji = alert.get("tier_emoji") or "🟢"
        msg = EmailMessage()
        msg["Subject"] = (
            ("🔎 NEW COMPANY " if alert.get("registry") else "")
            + f"{emoji} [{tier}] [{alert['ticker']}] "
            f"${alert['modification_amount'] / 1e6:,.1f}M {usaspending_kind(alert)[0]} "
            f"({alert['ratio_pct']:.1f}% of market cap)"
        )
        msg["From"] = CONFIG.email_from or CONFIG.email_username
        msg["To"] = CONFIG.email_to
        body = format_message(alert) + "\n\n--\nSent by your USAspending contract monitor."
        msg.set_content(body)

        _deliver(str(msg["Subject"]), body)
    except Exception as e:
        print(f"::error::[alerts] Email send failed: {e}")
        _undelivered.append(str(e))


def append_log(alert: dict) -> None:
    record = {**alert, "logged_at": datetime.now(timezone.utc).isoformat()}
    with open(CONFIG.log_file, "a") as f:
        f.write(json.dumps(record) + "\n")


def dispatch(alert: dict) -> None:
    send_console(alert)
    append_log(alert)
    send_discord(alert)
    send_slack(alert)
    send_email(alert)


# ---------- daily summary email (separate from per-alert dispatch) ----------

def send_summary_email(subject: str, body: str) -> None:
    if not _channels_configured():
        print("[alerts] Email not configured; skipping summary.")
        return
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = CONFIG.email_from or CONFIG.email_username
        msg["To"] = CONFIG.email_to
        msg.set_content(body)
        _deliver(subject, body)
        print("[alerts] Daily summary dispatched.")
    except Exception as e:
        print(f"::error::[alerts] Summary send failed: {e}")
        _undelivered.append(str(e))


# ---------- SEC 8-K alerts ----------

def _format_sec_message(alert: dict) -> str:
    badge = ("📜 MATERIAL AGREEMENT (Item 1.01)"
             if alert.get("is_material_agreement")
             else "📰 8-K DISCLOSURE")
    conf = alert.get("confidence", "Medium")
    conf_emoji = {"High": "🟢", "Medium": "🟡", "Low": "⚪"}.get(conf, "🟡")
    hyperscalers = alert.get("hyperscalers") or []
    hyper_str = ", ".join(hyperscalers) if hyperscalers else "(none detected)"
    max_amount = alert.get("max_amount") or 0
    amt_str = f"${max_amount:,.0f}" if max_amount else "(no contract-context amount found)"
    return (
        f"SEC 8-K ALERT  {badge}\n"
        f"  Company:            [{alert['ticker']}]  {alert['company']}\n"
        f"  Confidence:         {conf_emoji} {conf}\n"
        f"  Looks like:         {alert.get('agreement_type') or '(unspecified agreement)'}\n"
        f"  Why flagged:        {alert.get('reason','')}\n"
        f"  Filed:              {alert.get('filing_date','')}   "
            f"(items: {alert.get('items','')})\n"
        f"  Buyers detected:    {hyper_str}\n"
        f"  Contract $ (approx):{amt_str}\n"
        f"  Filing URL:         {alert.get('filing_url','')}\n"
        f"  Excerpt:            {(alert.get('snippet') or '')[:420]}"
    )


def send_sec_console(alert: dict) -> None:
    bar = "=" * 78
    print("\n" + bar)
    print(_format_sec_message(alert))
    print(bar)


def append_sec_log(alert: dict) -> None:
    record = {**alert, "logged_at": datetime.now(timezone.utc).isoformat()}
    with open("sec_alerts.jsonl", "a") as f:
        f.write(json.dumps(record, default=str) + "\n")


def send_sec_email(alert: dict) -> None:
    if not _channels_configured():
        return
    try:
        prefix = ("📜 [Material Agreement]"
                  if alert.get("is_material_agreement")
                  else "📰 [SEC 8-K]")
        conf = alert.get("confidence", "Medium")
        hyperscalers = alert.get("hyperscalers") or []
        hyper_str = f" w/ {'/'.join(hyperscalers)}" if hyperscalers else ""
        max_amount = alert.get("max_amount") or 0
        amt_str = (f" ~${max_amount/1_000_000:.0f}M"
                   if max_amount >= 1_000_000 else "")

        msg = EmailMessage()
        msg["Subject"] = (
            f"{prefix} [{conf}] [{alert['ticker']}] "
            f"{alert['company']}{hyper_str}{amt_str}"
        )
        msg["From"] = CONFIG.email_from or CONFIG.email_username
        msg["To"] = CONFIG.email_to
        body = _format_sec_message(alert) + "\n\n--\nSent by your SEC 8-K monitor."
        msg.set_content(body)

        _deliver(str(msg["Subject"]), body)
    except Exception as e:
        print(f"::error::[alerts] SEC email send failed: {e}")
        _undelivered.append(str(e))


# ---------- Form 4 insider-cluster alerts ----------

def _format_form4_message(alert: dict) -> str:
    return (
        f"💰 INSIDER BUYING  [{alert['ticker']}]  {alert['company']}\n"
        f"  Signal:        {alert.get('signal_type','')}\n"
        f"  Insiders:      {alert.get('insiders_count',0)} distinct buyer(s)\n"
        f"  Total bought:  ${alert.get('total_value',0):,.0f}  "
            f"(largest single: ${alert.get('biggest_single',0):,.0f})\n"
        f"  Who bought:\n{alert.get('detail','')}\n"
        f"  All Form 4s:   {alert.get('filings_url','')}\n"
        f"  Note: only open-market purchases (code P) counted; "
            f"sales/grants/option exercises excluded."
    )


def send_form4_console(alert: dict) -> None:
    bar = "=" * 78
    print("\n" + bar)
    print(_format_form4_message(alert))
    print(bar)


def append_form4_log(alert: dict) -> None:
    record = {**alert, "logged_at": datetime.now(timezone.utc).isoformat()}
    with open("form4_alerts.jsonl", "a") as f:
        f.write(json.dumps(record, default=str) + "\n")


def send_form4_email(alert: dict) -> None:
    if not _channels_configured():
        return
    try:
        total = alert.get("total_value", 0) or 0
        amt_str = f" ${total/1_000_000:.1f}M" if total >= 1_000_000 else f" ${total:,.0f}"
        msg = EmailMessage()
        msg["Subject"] = (
            f"💰 [Insider Buy] [{alert['ticker']}] {alert['company']} "
            f"-- {alert.get('signal_type','')}{amt_str}"
        )
        msg["From"] = CONFIG.email_from or CONFIG.email_username
        msg["To"] = CONFIG.email_to
        body = _format_form4_message(alert) + "\n\n--\nSent by your Form 4 insider monitor."
        msg.set_content(body)
        _deliver(str(msg["Subject"]), body)
    except Exception as e:
        print(f"::error::[alerts] Form 4 email send failed: {e}")
        _undelivered.append(str(e))


def dispatch_form4(alert: dict) -> None:
    send_form4_console(alert)
    append_form4_log(alert)
    send_form4_email(alert)


# ---------- DoD daily-contracts alerts ----------

_DOD_TIER_NOTE = {
    "Big Impact": "(>=4.5% of market cap)",
    "Important":  "(>=3% of market cap)",
    "Big Ticket": "(contract >=$500M, but <3% of market cap)",
    "Regular":    "(>=1% of market cap)",
}

_DOD_AMOUNT_NOTE = {
    "ceiling":        "CEILING -- maximum value, not money awarded",
    "multiple_award": "SHARED -- one pool for several companies",
}

# Plain-language meaning of each contract-type label (dod_news.classify_contract_kind).
_DOD_KIND_MEANING = {
    "NEW": "a newly awarded contract -- the most likely to be news to the market",
    "RENEWAL": "the government used an option already written into an existing contract "
               "(for example the next year of a multi-year deal); planned in advance",
    "ORDER": "a purchase placed under a contract the company already holds; the framework "
             "was announced earlier, this is the actual order",
    "ADD-ON": "a change to an existing contract: more work, more quantity or more money",
    "EXTENSION": "more time added to an existing contract so the work continues",
    "DEFINITIZATION": "the final price agreed for work that started before the price was "
                      "fixed; the work itself is not new",
    "FOLLOW-ON": "a new contract that continues the work of an earlier one",
}


def _dod_kind_meaning(kind: str) -> str:
    first = (kind or "").split()[0] if kind else ""
    return _DOD_KIND_MEANING.get(first, "")


def _format_dod_message(alert: dict) -> str:
    tier = alert.get("tier", "Regular")
    tier_emoji = {"Big Impact": "🔴", "Important": "🟡", "Big Ticket": "🔵",
                  "Regular": "🟢"}.get(tier, "🟢")
    tier_note = _DOD_TIER_NOTE.get(tier, "")
    amt = float(alert.get("amount") or 0)
    mc = float(alert.get("market_cap") or 0)
    ratio = float(alert.get("ratio_pct") or 0)
    mc_str = f"${mc:,.0f}" if mc else "(market cap unavailable)"
    amount_type = alert.get("amount_type") or "award"
    amount_note = _DOD_AMOUNT_NOTE.get(amount_type, "")
    obligated = alert.get("obligated_amount")
    obligated_str = (f"${float(obligated):,.0f}" if obligated is not None
                     else "(not stated)")
    ratio_basis = "" if amount_type == "award" else "  (on the obligated amount)"
    options = alert.get("options_value")
    options_line = (f"  With all options:  ${float(options):,.0f}\n" if options else "")

    # Date lines: always show the announcement date (= day war.gov posted
    # the daily roundup). Show the award date too when it's an explicit
    # override from "Awarded on DATE" in the contract paragraph (this
    # happens on batched FMS announcements where the real signing was
    # earlier than the announcement).
    announce_date = alert.get("announce_date") or "(date unknown)"
    award_date = alert.get("award_date") or ""
    date_lines = f"  Announced:        {announce_date}\n"
    if award_date:
        date_lines += f"  Awarded on:       {award_date}  (per contract text)\n"

    return _registry_note(alert) + (
        f"DoD DAILY CONTRACT  {tier_emoji} {tier.upper()}  {tier_note}\n"
        f"  Company:          [{alert['ticker']}]  {alert['company']}\n"
        f"  Announced as:     {alert.get('contractor_as_announced','')}\n"
        f"  Service:          {alert.get('service','UNKNOWN')}\n"
        f"  Contract type:    {alert.get('contract_kind') or '(not recognised)'}\n"
        + (f"  What it means:    {_dod_kind_meaning(alert.get('contract_kind'))}\n"
           if _dod_kind_meaning(alert.get('contract_kind')) else "") +
        f"{date_lines}"
        f"  Contract amount:  ${amt:,.0f}{'   ' + amount_note if amount_note else ''}\n"
        f"  Obligated now:    {obligated_str}\n"
        f"{options_line}"
        f"  Market cap:       {mc_str}\n"
        f"  Material ratio:   {ratio:.2f}% of market cap{ratio_basis}\n"
        f"  Contract ID:      {alert.get('contract_id') or '(none parsed)'}\n"
        f"  Article URL:      {alert.get('article_url','')}\n"
        f"  Source:           {alert.get('source','war.gov daily contracts')}\n"
        f"  Excerpt:          {(alert.get('description') or '')[:400]}"
    )


def send_dod_console(alert: dict) -> None:
    bar = "=" * 78
    print("\n" + bar)
    print(_format_dod_message(alert))
    print(bar)


def append_dod_log(alert: dict) -> None:
    record = {**alert, "logged_at": datetime.now(timezone.utc).isoformat()}
    with open("dod_alerts.jsonl", "a") as f:
        f.write(json.dumps(record, default=str) + "\n")


def send_dod_email(alert: dict) -> None:
    if not _channels_configured():
        return
    try:
        tier = alert.get("tier", "Regular")
        tier_emoji = {"Big Impact": "🔴", "Important": "🟡", "Big Ticket": "🔵",
                      "Regular": "🟢"}.get(tier, "🟢")
        amt = float(alert.get("amount") or 0)
        amt_str = (f" ~${amt/1_000_000:.0f}M"
                   if amt >= 1_000_000 else f" ${amt:,.0f}")
        amt_str += {"ceiling": " ceiling", "multiple_award": " shared pool"}.get(
            alert.get("amount_type") or "award", "")

        msg = EmailMessage()
        msg["Subject"] = (
            ("🔎 NEW COMPANY " if alert.get("registry") else "")
            + f"{tier_emoji} [DoD {tier}] [{alert['ticker']}] "
            f"{alert['company']}{amt_str}"
        )
        msg["From"] = CONFIG.email_from or CONFIG.email_username
        msg["To"] = CONFIG.email_to
        body = (
            _format_dod_message(alert)
            + "\n\n--\nSent by your DoD daily-contracts monitor."
            + "\nSource publishes same-day at 5pm ET; USAspending lags this by ~90 days for DoD."
        )
        msg.set_content(body)
        _deliver(str(msg["Subject"]), body)
    except Exception as e:
        print(f"::error::[alerts] DoD email send failed: {e}")
        _undelivered.append(str(e))


def dispatch_dod(alert: dict) -> None:
    send_dod_console(alert)
    append_dod_log(alert)
    send_dod_email(alert)
