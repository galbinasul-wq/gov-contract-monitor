"""B11: how good is the 8-K contract classifier?

Runs the classifier on a hand-labelled set of real 8-K filings
(sec_eval_labels.csv) and reports precision, recall and the confusion
matrix for the current RULES_VERSION, plus every miss, so a rule change can
be judged before it ships.

Label meaning: 1 = the filing discloses a NEW customer / supply / sales
contract or order that an investor could treat as a contract win;
0 = anything else (earnings, financing, M&A, leadership, guidance, ...).

Usage:
    python sec_eval.py                    # cover page only (what the live bot reads)
    python sec_eval.py --with-exhibits    # cover page + EX-99 exhibits, for comparison
    python sec_eval.py --send             # also deliver the report
"""
from __future__ import annotations

import argparse
import csv
import time
from typing import Any, Dict, List

from sec_edgar import (RULES_VERSION, fetch_filing_texts, parse_filing_for_signals)

LABELS = "sec_eval_labels.csv"


def load_labels(path: str = LABELS) -> List[Dict[str, Any]]:
    with open(path, newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r.get("label") in ("0", "1")]


def evaluate(rows: List[Dict[str, Any]], with_exhibits: bool) -> Dict[str, Any]:
    tp = fp = fn = tn = 0
    misses: List[str] = []
    errors = 0
    for r in rows:
        try:
            html = fetch_filing_texts(r["cik"], r["accession"], r["primary_document"],
                                      with_exhibits=with_exhibits)
        except Exception as e:
            errors += 1
            print(f"  [error] {r['accession']}: {e}")
            continue
        sig = parse_filing_for_signals(html)
        pred = bool(sig["classification"].get("is_contract"))
        truth = r["label"] == "1"
        if pred and truth:
            tp += 1
        elif pred and not truth:
            fp += 1
            misses.append(f"  false alarm  {r['ticker']:<5} {r['filing_date']} {r['accession']}  "
                          f"({sig['classification'].get('reason', '')[:90]})  -- {r.get('note', '')[:80]}")
        elif truth:
            fn += 1
            misses.append(f"  missed       {r['ticker']:<5} {r['filing_date']} {r['accession']}  "
                          f"({sig['classification'].get('reason', '')[:90]})  -- {r.get('note', '')[:80]}")
        else:
            tn += 1
        time.sleep(0.15)          # SEC fair access: stay well under 10 requests/second
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn, "precision": precision,
            "recall": recall, "misses": misses, "errors": errors}


def report(res: Dict[str, Any], n: int, with_exhibits: bool) -> tuple:
    text = "cover page + EX-99 exhibits" if with_exhibits else "cover page only"
    lines = [
        f"Rules version: {RULES_VERSION}; text read: {text}",
        f"Labelled filings: {n} ({res['tp'] + res['fn']} real contract wins, "
        f"{res['fp'] + res['tn']} other). Fetch errors: {res['errors']}.",
        "",
        "How to read: precision = of the filings the bot would alert on, the share that "
        "really are contract wins. Recall = of the real contract wins, the share the bot catches.",
        "",
        f"Precision: {res['precision']:.0%}   Recall: {res['recall']:.0%}",
        "",
        "                      labelled win   labelled other",
        f"  bot alerts               {res['tp']:>4}            {res['fp']:>4}",
        f"  bot stays silent         {res['fn']:>4}            {res['tn']:>4}",
        "",
        "Every miss:" if res["misses"] else "No misses.",
        *res["misses"],
    ]
    subject = f"8-K classifier check -- precision {res['precision']:.0%}, recall {res['recall']:.0%}"
    return subject, "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--with-exhibits", action="store_true")
    p.add_argument("--send", action="store_true")
    args = p.parse_args()
    rows = load_labels()
    res = evaluate(rows, with_exhibits=args.with_exhibits)
    subject, body = report(res, len(rows), args.with_exhibits)
    print(subject)
    print(body)
    with open("sec_eval_report.txt", "w", encoding="utf-8") as f:
        f.write(subject + "\n\n" + body + "\n")
    if args.send:
        import alerts
        alerts._deliver(subject, body)
        alerts.exit_if_undelivered()


if __name__ == "__main__":
    main()
