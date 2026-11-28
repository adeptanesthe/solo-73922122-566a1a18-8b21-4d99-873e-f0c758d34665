"""Random cross-validation: bounded branch-and-bound vs exhaustive optimum.

Run with: python3 -I selftest/crosscheck_planner.py
"""

from __future__ import annotations

import random
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.planner import (  # noqa: E402
    PlanBatch,
    PlanObligation,
    build_plan,
    build_plan_budgeted,
    evaluate_recall_selection,
)

D0 = date(2026, 12, 1)


def make_case(rng: random.Random) -> tuple[list[PlanObligation], list[PlanBatch], int]:
    n_obligations = rng.randint(1, 4)
    obligations = []
    for i in range(n_obligations):
        obligations.append(
            PlanObligation(
                id=i + 1,
                due_date=D0 + timedelta(days=rng.randint(2, 20)),
                shares=rng.randint(10, 200),
            )
        )
    n_batches = rng.randint(1, 10)
    borrowers = ["A", "B", "C", "D"]
    batches = []
    for i in range(n_batches):
        batches.append(
            PlanBatch(
                id=i + 1,
                borrower=rng.choice(borrowers),
                shares=rng.randint(10, 120),
                expected_arrival=D0 + timedelta(days=rng.randint(0, 22)),
                recall_fee=rng.randint(0, 20),
                status="pending",
            )
        )
    available = rng.choice([0, 0, 20, 60, 150])
    return obligations, batches, available


def key_of(plan: dict) -> tuple[int, int, tuple[int, ...]]:
    return (
        plan["new_fee_total"],
        len(plan["new_recalls"]),
        tuple(plan["new_recalls"]),
    )


def main() -> int:
    rng = random.Random(20261128)
    failures = 0
    for trial in range(400):
        obligations, batches, available = make_case(rng)
        full = build_plan(
            available_shares=available, obligations=obligations, batches=batches
        )
        bounded = build_plan_budgeted(
            available_shares=available,
            obligations=obligations,
            batches=batches,
            check_budget=1024,
        )
        if full["feasible"] != bounded["feasible"]:
            failures += 1
            print(f"trial {trial}: feasibility mismatch")
            continue
        if not full["feasible"]:
            if bounded["optimal_proven"] is not None:
                failures += 1
                print(f"trial {trial}: no-solution optimal_proven must be None")
            continue
        # With a generous budget the bounded search must prove and reach the
        # exact same optimum (fee, letter count, ids).
        if not bounded["optimal_proven"]:
            failures += 1
            print(
                f"trial {trial}: budget 1024 did not prove optimum "
                f"(checks={bounded['checks_used']}, n={len(batches)})"
            )
            continue
        if key_of(full) != key_of(bounded):
            failures += 1
            print(
                f"trial {trial}: key mismatch full={key_of(full)} "
                f"bounded={key_of(bounded)}"
            )
        if bounded["checks_used"] > 1024:
            failures += 1
            print(f"trial {trial}: budget exceeded {bounded['checks_used']}")
        # Projections must agree.
        if full["projection"] != bounded["projection"]:
            failures += 1
            print(f"trial {trial}: projection mismatch")

    # Tight budgets: never exceed the cap, answer stays feasible when the full
    # set is feasible, and the reported key is never better than the true
    # optimum (it must be an actually feasible, possibly costlier list).
    for trial in range(400):
        obligations, batches, available = make_case(rng)
        full = build_plan(
            available_shares=available, obligations=obligations, batches=batches
        )
        budget = rng.randint(2, 64)
        bounded = build_plan_budgeted(
            available_shares=available,
            obligations=obligations,
            batches=batches,
            check_budget=budget,
        )
        if bounded["checks_used"] > budget:
            failures += 1
            print(f"tight trial {trial}: over budget {bounded['checks_used']}>{budget}")
        if full["feasible"]:
            if not bounded["feasible"]:
                failures += 1
                print(f"tight trial {trial}: feasible case reported infeasible")
                continue
            if key_of(bounded) < key_of(full):
                failures += 1
                print(f"tight trial {trial}: bounded beat true optimum")
            # Independently re-check the returned list's feasibility using
            # evaluate_recall_selection (one coverage check).
            check = evaluate_recall_selection(
                available_shares=available,
                obligations=obligations,
                batches=batches,
                selected_batch_ids=bounded["new_recalls"],
            )
            if not check["feasible"]:
                failures += 1
                print(f"tight trial {trial}: returned list fails re-check")
            if check["checks_used"] != 1:
                failures += 1
                print(
                    f"tight trial {trial}: verify used {check['checks_used']} checks"
                )

    # Unbounded checks_used sanity: every feasible() call counted.
    obligations = [PlanObligation(1, D0 + timedelta(days=5), 100)]
    batches = [
        PlanBatch(1, "A", 100, D0 + timedelta(days=1), 1, "pending"),
        PlanBatch(2, "B", 100, D0 + timedelta(days=1), 1, "pending"),
    ]
    plan = build_plan(available_shares=0, obligations=obligations, batches=batches)
    if plan["checks_used"] <= 0 or plan["optimal_proven"] is not True:
        failures += 1
        print("unbounded meta broken", plan["checks_used"], plan["optimal_proven"])

    if failures:
        print(f"CROSSCHECK FAILED: {failures}")
        return 1
    print("CROSSCHECK OK: 800 random cases, bounded == exhaustive optimum at 1024")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
