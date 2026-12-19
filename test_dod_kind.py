"""Offline checks for the DoD contract-type label. Run: python test_dod_kind.py"""
from dod_news import classify_contract_kind as k

CASES = [
    ("is awarded a $940,744,094 modification (P00136) to exercise the fifth of seven one-year "
     "option periods of a previously awarded contract (HT940221C0007)", "RENEWAL -- option 5 of 7"),
    ("is awarded an $827,230,519 indefinite-delivery/indefinite-quantity contract (N6833527D1011) "
     "for 200 systems. The contract includes three option periods.", "NEW contract"),
    ("is awarded a $31,077,299 delivery order (N0013527F6242) under a previously awarded "
     "indefinite-delivery/indefinite-quantity contract", "ORDER"),
    ("has been awarded a $9,412,582 modification (P00012) to previously awarded FA7014-25-F-0019",
     "ADD-ON"),
    ("was awarded a $24,251,590 contract for a six-month extension of contract W52P1J-21-C-0025",
     "EXTENSION"),
    ("was awarded $22,985,844 for parts for the Integrated Bridge Navigation System", "NEW contract"),
    ("was awarded a $70,000,000 modification definitizing an undefinitized contract action",
     "DEFINITIZATION"),
]
fails = 0
for text, want in CASES:
    got = k(text)
    ok = got.startswith(want)
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {want:<25} <- {got}")
print(f"{len(CASES) - fails}/{len(CASES)} passed")
raise SystemExit(1 if fails else 0)
