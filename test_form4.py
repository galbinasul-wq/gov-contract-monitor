"""B10 acceptance test: 20 Form 4 cases classified correctly.

Cases 1-7 rebuild real filings field by field (values read from EDGAR on
2026-12-03); cases 8-20 cover the remaining rules. Run: python test_form4.py
"""
from __future__ import annotations

import sys

from form4_monitor import parse_form4, aggregate_buyers

MIN_BUY = 25_000.0


def form4(owners, txns, doc_type="4", planned=False, ns=False):
    """owners: [(cik, name, director, officer_title, ten_pct)]
    txns: [(code, acq_disp, shares, price, date, direct_or_indirect, nature)]"""
    o_xml = ""
    for cik, name, director, officer, ten in owners:
        o_xml += (
            "<reportingOwner><reportingOwnerId>"
            f"<rptOwnerCik>{cik}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName>"
            "</reportingOwnerId><reportingOwnerRelationship>"
            f"<isDirector>{1 if director else 0}</isDirector>"
            f"<isOfficer>{1 if officer else 0}</isOfficer>"
            f"<officerTitle>{officer or ''}</officerTitle>"
            f"<isTenPercentOwner>{1 if ten else 0}</isTenPercentOwner>"
            "</reportingOwnerRelationship></reportingOwner>")
    t_xml = ""
    for code, ad, sh, px, dt, di, nat in txns:
        t_xml += (
            "<nonDerivativeTransaction><securityTitle><value>Common Stock</value></securityTitle>"
            f"<transactionDate><value>{dt}</value></transactionDate>"
            f"<transactionCoding><transactionFormType>4</transactionFormType>"
            f"<transactionCode>{code}</transactionCode></transactionCoding>"
            f"<transactionAmounts><transactionShares><value>{sh}</value></transactionShares>"
            f"<transactionPricePerShare><value>{px}</value></transactionPricePerShare>"
            f"<transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode>"
            "</transactionAmounts><ownershipNature>"
            f"<directOrIndirectOwnership><value>{di}</value></directOrIndirectOwnership>"
            + (f"<natureOfOwnership><value>{nat}</value></natureOfOwnership>" if nat else "")
            + "</ownershipNature></nonDerivativeTransaction>")
    xmlns = ' xmlns="http://www.sec.gov/edgar/ownership"' if ns else ""
    return (f"<?xml version=\"1.0\"?><ownershipDocument{xmlns}><schemaVersion>X0609</schemaVersion>"
            f"<documentType>{doc_type}</documentType>"
            "<issuer><issuerCik>1</issuerCik><issuerName>Test Co</issuerName>"
            "<issuerTradingSymbol>TST</issuerTradingSymbol></issuer>"
            f"{o_xml}<aff10b5One>{1 if planned else 0}</aff10b5One>"
            f"<nonDerivativeTable>{t_xml}</nonDerivativeTable></ownershipDocument>")


def buyers(*filings):
    """filings: (xml, filed, accession) oldest first -> buyers >= MIN_BUY."""
    parsed = []
    for xml, filed, acc in filings:
        p = parse_form4(xml)
        if p:
            p["filed"], p["accession"] = filed, acc
            parsed.append(p)
    return {n: b for n, b in aggregate_buyers(parsed).items() if b["value"] >= MIN_BUY}


CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


# ---- real filings (EDGAR) ----
@case("1 PLTR Thiel 0001211060-26-000012: 3 indirect buys, 10b5-1 box ticked -> one pre-planned buyer")
def _():
    x = form4([("1211060", "THIEL PETER", True, None, False)],
              [("P", "A", 213437, 142.9122, "2026-11-20", "I", "See Footnote"),
               ("P", "A", 341423, 143.6841, "2026-11-20", "I", "See Footnote"),
               ("P", "A", 295240, 144.6068, "2026-11-20", "I", "See Footnote")], planned=True)
    b = buyers((x, "2026-11-24", "a1"))
    v = list(b.values())[0]
    return len(b) == 1 and v["planned"] and abs(v["value"] - 122_253_519) < 1 and v["indirect"] == ["See Footnote"]


@case("2 SANM Loparco 0001104659-26-132051: one direct buy $148,686")
def _():
    x = form4([("2", "Loparco Michael J", True, None, False)],
              [("P", "A", 1066, 139.48, "2026-11-24", "D", "")])
    v = list(buyers((x, "2026-11-25", "a2")).values())[0]
    return abs(v["value"] - 148_685.68) < 1 and not v["planned"] and not v["indirect"]


@case("3 SANM Trivedi 0001104659-26-129042: 3 buys counted, the stock award (A) ignored")
def _():
    x = form4([("3", "Trivedi Shanker", True, None, False)],
              [("P", "A", 100, 157.62, "2026-11-13", "D", ""), ("P", "A", 90, 157.64, "2026-11-13", "D", ""),
               ("P", "A", 150, 154.40, "2026-11-16", "D", ""), ("A", "A", 618, 153.82, "2026-11-16", "D", "")])
    p = parse_form4(x)
    return len(p["purchases"]) == 3 and abs(p["total_value"] - 53_109.6) < 1


@case("4 IESC Fouts 0001048268-26-000202: buy held by spouse -> indirect, nature kept")
def _():
    x = form4([("4", "Fouts John Louis", True, None, False)],
              [("P", "A", 2500, 194.19, "2026-11-30", "I", "By Spouse")])
    v = list(buyers((x, "2026-12-02", "a4")).values())[0]
    return v["indirect"] == ["By Spouse"] and abs(v["value"] - 485_475) < 1


@case("5 IESC Simmes 0001048268-26-000200: CEO buy $41,150, grant ignored, filed date kept")
def _():
    x = form4([("5", "Simmes Matthew J", False, "President and CEO", False)],
              [("A", "A", 1931, 0, "2026-11-25", "D", ""), ("P", "A", 247, 166.60, "2026-11-24", "D", "")])
    v = list(buyers((x, "2026-11-26", "a5")).values())[0]
    return v["dates"] == {"2026-11-24"} and v["filed"] == {"2026-11-26"} and v["role"] == "President and CEO"


@case("6 IESC Gendell 0001048268-26-000191: two IRA buys -> one buyer, $653,000")
def _():
    x = form4([("6", "Gendell David B.", True, None, False)],
              [("P", "A", 3000, 163, "2026-11-24", "I", "Held in IRA"),
               ("P", "A", 1000, 164, "2026-11-24", "I", "Held in IRA")])
    b = buyers((x, "2026-11-26", "a6"))
    return len(b) == 1 and abs(list(b.values())[0]["value"] - 653_000) < 1


@case("7 DLHC Mink Brook 0001628280-26-064396: fund-to-fund transfer (same shares, price, day) -> no buy")
def _():
    x = form4([("7", "Mink Brook Asset Management LLC", False, None, True)],
              [("S", "D", 199099, 3.70, "2026-10-01", "I", "By Mink Brook Partners LP"),
               ("P", "A", 199099, 3.70, "2026-10-01", "I", "By Mink Brook Opportunity Fund LP")])
    p = parse_form4(x)
    return p["purchases"] == [] and p["offset_transfers"] == 1 and buyers((x, "2026-10-02", "a7")) == {}


# ---- rules ----
@case("8 sale only -> nothing")
def _():
    return parse_form4(form4([("8", "A", True, None, False)], [("S", "D", 1000, 50, "2026-11-01", "D", "")])) is None


@case("9 option exercise (M) and award (A) -> nothing")
def _():
    return parse_form4(form4([("9", "B", True, None, False)],
                             [("M", "A", 1000, 10, "2026-11-01", "D", ""), ("A", "A", 500, 0, "2026-11-01", "D", "")])) is None


@case("10 gift (G) -> nothing")
def _():
    return parse_form4(form4([("10", "C", True, None, False)], [("G", "D", 1000, 0, "2026-11-01", "D", "")])) is None


@case("11 4/A corrects the shares -> amended value replaces the original")
def _():
    orig = form4([("11", "D", True, None, False)], [("P", "A", 1000, 50, "2026-11-02", "D", "")])
    amend = form4([("11", "D", True, None, False)], [("P", "A", 2000, 50, "2026-11-02", "D", "")], doc_type="4/A")
    v = list(buyers((orig, "2026-11-03", "o"), (amend, "2026-11-05", "x")).values())[0]
    return abs(v["value"] - 100_000) < 1 and v["accessions"] == {"x"}


@case("12 4/A without purchases is still read (so it can amend)")
def _():
    p = parse_form4(form4([("12", "E", True, None, False)], [], doc_type="4/A"))
    return p is not None and p["doc_type"] == "4/A"


@case("13 joint filing: fund, its manager and the person -> one buyer")
def _():
    x = form4([("131", "Fund LP", False, None, True), ("132", "Fund GP LLC", False, None, True),
               ("133", "Jane Doe", True, None, False)],
              [("P", "A", 10000, 20, "2026-11-04", "I", "By Fund LP")])
    return len(buyers((x, "2026-11-05", "a13"))) == 1


@case("14 related entities file the same purchase separately -> merged, counted once")
def _():
    a = form4([("141", "Capital Partners LP", False, None, True)], [("P", "A", 5000, 30, "2026-11-04", "I", "By LP")])
    b = form4([("142", "John Smith", True, None, False)], [("P", "A", 5000, 30, "2026-11-04", "I", "By LP")])
    bs = buyers((a, "2026-11-05", "x1"), (b, "2026-11-05", "x2"))
    return len(bs) == 1 and abs(list(bs.values())[0]["value"] - 150_000) < 1


@case("15 two unrelated directors buy -> two independent buyers (cluster)")
def _():
    a = form4([("151", "Dir One", True, None, False)], [("P", "A", 1000, 40, "2026-11-04", "D", "")])
    b = form4([("152", "Dir Two", True, None, False)], [("P", "A", 1500, 40, "2026-11-04", "D", "")])
    bs = buyers((a, "2026-11-05", "y1"), (b, "2026-11-05", "y2"))
    return len([v for v in bs.values() if not v["planned"]]) == 2


@case("16 one planned (10b5-1) + one real buyer -> only 1 independent, no cluster")
def _():
    a = form4([("161", "Planner", True, None, False)], [("P", "A", 1000, 40, "2026-11-04", "D", "")], planned=True)
    b = form4([("162", "Real", True, None, False)], [("P", "A", 1000, 41, "2026-11-04", "D", "")])
    bs = buyers((a, "2026-11-05", "z1"), (b, "2026-11-05", "z2"))
    return len(bs) == 2 and len([v for v in bs.values() if not v["planned"]]) == 1


@case("17 code P but marked disposed (D) -> ignored")
def _():
    return parse_form4(form4([("17", "F", True, None, False)], [("P", "D", 1000, 40, "2026-11-04", "D", "")])) is None


@case("18 buy below $25,000 -> not counted")
def _():
    x = form4([("18", "G", True, None, False)], [("P", "A", 100, 40, "2026-11-04", "D", "")])
    return parse_form4(x) is not None and buyers((x, "2026-11-05", "s")) == {}


@case("19 XML with the SEC namespace -> parsed the same")
def _():
    p = parse_form4(form4([("19", "H", True, None, False)], [("P", "A", 1000, 40, "2026-11-04", "D", "")], ns=True))
    return p is not None and abs(p["total_value"] - 40_000) < 1


@case("20 same-day sale of a DIFFERENT size -> the buy stays")
def _():
    p = parse_form4(form4([("20", "I", True, None, False)],
                          [("S", "D", 300, 40, "2026-11-04", "D", ""), ("P", "A", 1000, 40, "2026-11-04", "D", "")]))
    return len(p["purchases"]) == 1 and p["offset_transfers"] == 0


if __name__ == "__main__":
    failed = 0
    for name, fn in CASES:
        try:
            ok = bool(fn())
        except Exception as e:      # a crash is a failure too
            ok, name = False, f"{name}  [{type(e).__name__}: {e}]"
        failed += not ok
        print(("PASS " if ok else "FAIL ") + name)
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    sys.exit(1 if failed else 0)
