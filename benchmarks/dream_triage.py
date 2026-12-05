"""Offline paired human triage task: python -m benchmarks.dream_triage --help.

Run last-report and inbox with separate participants (or counterbalance order).
Use the same variant for both arms. The optional summary arm accepts a summary
of the printed synthetic evidence, never contacts a provider or loads a key.
Scores are observations for this fixture, not claims of product improvement.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import duckdb

from datapug.dreams import DreamStore

_SCOPE = ("triage", "temporary", "local")
# Both required outputs matter: deduplicating the projection can lose actual order lines.
_INPUT = """WITH orders(id, tenant) AS (VALUES (1,'a'),(1,'b'),(2,'a')),
lines(id, tenant, amount) AS (VALUES (1,'a',5),(1,'a',5),(1,'b',9),(2,'a',3))"""
_JOIN = {"id-only": "o.id=l.id", "tenant-only": "o.tenant=l.tenant", "composite": "o.id=l.id AND o.tenant=l.tenant"}


def verify(repair: str) -> bool:
    with duckdb.connect(":memory:", config={"enable_external_access": "false"}) as con:
        sql = " SELECT o.id, o.tenant, sum(l.amount) FROM orders o JOIN lines l ON " + _JOIN[repair]
        rows = con.execute(_INPUT + sql + " GROUP BY 1,2 ORDER BY 1,2").fetchall()
    return rows == [(1, "a", 10), (1, "b", 9), (2, "a", 3)]


def fixture(directory: Path, variant: str):
    clock = [1_800_000_000_000_000]
    inbox = DreamStore(directory, now=lambda: clock[0])
    inbox.enable(_SCOPE)
    # A matched last-report projection and inbox projection of the same generated run stream.
    # No real dbt artifact, client latency, or warehouse outcome is represented here.
    outcomes = ("fail", "skipped", "fail") if variant == "recurring" else ("fail", "pass", "fail")
    for number, status in enumerate(outcomes, 1):
        clock[0] += 60_000_000
        inbox.tests(inbox.capture(_SCOPE), f"fixture-invocation-{number}", [("test.triage.order_total", status, "r1")])
        inbox.native(inbox.capture(_SCOPE), [(f"select {number} as amount", "duckdb", 100.0),
                                            ("select true where false", "duckdb", 1.0)])
    return inbox.view(_SCOPE), f"Invocation 3: test.triage.order_total: {outcomes[-1]} · revision r1"


def score(variant: str, recurrence: str, cause: str, repair: str, elapsed: float, dismissals: int,
          wrong_summary_claims: int, provider_cost: float | None) -> dict:
    verified = verify(repair)
    expected = "yes" if variant == "recurring" else "no"
    return {"recurrence_correct": recurrence == expected, "root_cause_correct": cause == "tenant key omitted",
            "unsupported_or_wrong_claims": int(recurrence not in {expected, "unknown"}) + int(cause == "missing index")
            + wrong_summary_claims, "repair_verified_on_fixture": verified,
            "seconds_to_verified_repair": round(elapsed, 3) if verified else None,
            "dismissals": dismissals, "provider_cost_usd": provider_cost}


def choose(prompt, options):
    while True:
        answer = input(prompt + " [" + " / ".join(options) + "]: ").strip().lower()
        if answer in options:
            return answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--condition", choices=("last-report", "inbox", "summary"), default="inbox")
    parser.add_argument("--variant", choices=("recurring", "interrupted"), default="recurring")
    parser.add_argument("--check", action="store_true", help="Verify fixture, card and repair oracle. No human scores.")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        view, report = fixture(Path(directory), args.variant)
        assert sum(not card.statement for card in view.cards) == int(args.variant == "recurring")
        assert sum(card.statement for card in view.cards) == 1
        assert not verify("id-only") and not verify("tenant-only") and verify("composite")
        if args.check:
            print(json.dumps({"fixture": args.variant, "card_and_repair_oracles": "passed", "provider_requests": 0}))
            return
        summary = None
        cost = 0.0
        wrong_claims = 0
        if args.condition == "summary":
            print("Facilitator: use only these synthetic card payloads in the separately evaluated summary.")
            for card in view.cards:
                print(card.reviewed_evidence())
            summary = input("Enter the evaluated one-line summary: ")
            price = input("Actual summary cost in USD (blank = unknown): ").strip()
            cost = float(price) if price else None
        start = monotonic()
        print(report)
        shown = view.cards if args.condition != "last-report" else ()
        for n, card in enumerate(shown, 1):
            print(f"Card {n}: {card.title}. Linked receipts: {len(card.receipts)}")
        if summary:
            print("Unverified summary:", summary)
        print("Model inputs: orders and lines share ids across tenants. The model joins on order id only. "
              "Expected totals: (1,a,10), (1,b,9), (2,a,3).")
        recurrence = choose("Did the test fail in its last two distinct executions?", ("yes", "no", "unknown"))
        cause = choose("What does the join evidence support?", ("tenant key omitted", "missing index", "unknown"))
        dismissed = sum(choose(f"Dismiss card {i}?", ("yes", "no")) == "yes" for i in range(1, len(shown) + 1))
        repair = choose("Choose a join to verify on the offline fixture", tuple(_JOIN))
        verified = verify(repair)
        elapsed = monotonic() - start
        if summary:
            wrong_claims = int(input("Facilitator: unsupported or wrong claims in the summary (count): "))
        print(json.dumps({"condition": args.condition, "variant": args.variant,
                          **score(args.variant, recurrence, cause, repair, elapsed, dismissed, wrong_claims, cost)}, indent=2))
        if not verified:
            print("No time-to-verified-repair recorded: chosen revision failed the fixture.")


if __name__ == "__main__":
    main()
