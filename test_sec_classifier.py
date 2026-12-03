"""Offline checks for the 8-K contract classifier (B11). Run: python test_sec_classifier.py"""
from sec_edgar import classify_filing

CASES = [
    ("receivables facility amendment is financing (VST 2026-07-16)",
     "On July 10, 2026, TXU Energy Retail entered into an amendment (the RPA Amendment) to the "
     "Receivables Purchase Agreement. The framework agreement among the originators ...", [], False),
    ("credit agreement is financing",
     "On May 8, 2026, Acuity Inc. entered into a Credit Agreement with the lenders party thereto.", [], False),
    ("supply agreement with a named buyer is a win",
     "On July 29, 2026, the Company and Google LLC entered into a commercial agreement and a long-term "
     "supply agreement for custom silicon.", ["Google/Alphabet"], True),
    ("power purchase agreement is a win (VST 2025-09-29)",
     "Vistra announced that it has entered into a 20-year power purchase agreement with a customer.", [], True),
]

fails = 0
for name, text, buyers, want in CASES:
    got = classify_filing(text, buyers)["is_contract"]
    ok = got == want
    fails += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
print(f"{len(CASES) - fails}/{len(CASES)} passed")
raise SystemExit(1 if fails else 0)
