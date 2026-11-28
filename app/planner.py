"""Pure planning logic for the recall decision.

The planner is deliberately kept free of FastAPI / SQLite so that its
worst-case and fee-minimisation rules can be tested in isolation.

Key semantics
-------------
* ``available_shares`` is the latest book: stock on hand plus every batch
  already confirmed as arrived, less every return already settled.
* A batch in status ``recalled`` is already committed: its expected shares
  count towards the projection and its fee is *not* charged again.
* A batch in status ``pending`` is optional.  Selecting it models sending a
  new recall letter and charges its whole-batch fee.
* A batch in status ``arrived`` is already inside ``available_shares`` and is
  never counted a second time.
* A batch contributes on its expected arrival date itself and on every later
  due date.
* Robustness: for every single borrower, all of that borrower's *unarrived*
  batches may fail together, and the cumulative available stock must still
  meet every cumulative return deadline.  Only one borrower can be in that
  state at a time.  For a fixed date the binding scenario is therefore the
  borrower with the largest unarrived contribution on that date, so
  feasibility is one ``base - max_contribution >= required`` test per date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Iterable, Sequence


@dataclass(frozen=True)
class PlanObligation:
    """An open return obligation (settled rows must be filtered out)."""

    id: int
    due_date: date
    shares: int


class BudgetExhausted(Exception):
    """Raised internally when the coverage-check budget is spent."""


@dataclass(frozen=True)
class PlanBatch:
    id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int
    status: str  # pending | recalled | arrived


@dataclass(frozen=True)
class _Candidate:
    """A pending batch that may receive a new letter."""

    batch_id: int
    shares: int
    recall_fee: int
    borrower_index: int
    start_index: int


def _requirements(
    obligations: Iterable[PlanObligation],
) -> tuple[list[date], list[int], int]:
    by_date: dict[date, int] = {}
    for obligation in obligations:
        by_date[obligation.due_date] = (
            by_date.get(obligation.due_date, 0) + obligation.shares
        )
    dates = sorted(by_date)
    cumulative: list[int] = []
    running = 0
    for due_date in dates:
        running += by_date[due_date]
        cumulative.append(running)
    return dates, cumulative, running


def _worst_contribution(values: Sequence[int], borrowers: Sequence[str]) -> tuple[int, str | None]:
    if not borrowers:
        return 0, None
    maximum = max(values)
    if maximum == 0:
        return 0, None
    failed = min(
        borrowers[index] for index, value in enumerate(values) if value == maximum
    )
    return maximum, failed


class _SelectionState:
    """Incrementally maintained projection for a subset of pending batches."""

    def __init__(
        self,
        *,
        dates: Sequence[date],
        available_shares: int,
        fixed_batches: Sequence[PlanBatch],
        borrowers: Sequence[str],
    ) -> None:
        self.dates = dates
        self.borrowers = borrowers
        self.borrower_index = {name: index for index, name in enumerate(borrowers)}
        # base[i]: cumulative shares from the book plus all committed recalls
        #          on due date i.
        self.base: list[int] = [available_shares] * len(dates)
        # contributions[i][b]: unarrived shares from borrower b by date i.
        self.contributions: list[list[int]] = [[0] * len(borrowers) for _ in dates]
        for batch in fixed_batches:
            self.add_fixed(batch)
        # Later deadlines carry the largest cumulative requirement and are
        # usually the binding ones; checking them first speeds up the
        # exhaustive subset scan without changing the result.
        self.check_order = list(range(len(dates) - 1, -1, -1))
        self.cost = 0
        # Every feasibility call is one "coverage check": this counter backs
        # both the unlimited plan's checks_used figure and the bounded plan's
        # budget enforcement.
        self.checks_used = 0

    def add_fixed(self, batch: PlanBatch) -> None:
        index = self.borrower_index[batch.borrower]
        for date_index, due_date in enumerate(self.dates):
            if batch.expected_arrival <= due_date:
                self.base[date_index] += batch.shares
                self.contributions[date_index][index] += batch.shares

    def apply(self, candidate: _Candidate, sign: int) -> None:
        self.cost += sign * candidate.recall_fee
        for date_index in range(candidate.start_index, len(self.dates)):
            delta = sign * candidate.shares
            self.base[date_index] += delta
            self.contributions[date_index][candidate.borrower_index] += delta

    def feasible(self, required: Sequence[int], limit: int | None = None) -> bool:
        """Run one coverage check against every due date.

        A single call always counts as exactly one check, even when the first
        due date already fails.  When ``limit`` is given and the budget is
        already spent, ``BudgetExhausted`` is raised instead.
        """
        self.checks_used += 1
        if limit is not None and self.checks_used > limit:
            self.checks_used -= 1
            raise BudgetExhausted
        for date_index in self.check_order:
            contributions = self.contributions[date_index]
            if self.base[date_index] - max(contributions, default=0) < required[date_index]:
                return False
        return True

    def projection_rows(self, required: Sequence[int]) -> list[dict]:
        rows: list[dict] = []
        for date_index, due_date in enumerate(self.dates):
            worst, failed = _worst_contribution(
                self.contributions[date_index], self.borrowers
            )
            worst_available = self.base[date_index] - worst
            rows.append(
                {
                    "due_date": due_date,
                    "required_cumulative": required[date_index],
                    "all_batches_available_cumulative": self.base[date_index],
                    "worst_case_available_cumulative": worst_available,
                    "worst_case_failed_borrower": failed,
                    "buffer": worst_available - required[date_index],
                }
            )
        return rows


def _candidate_for(
    batch: PlanBatch, dates: Sequence[date], borrower_index: dict[str, int]
) -> _Candidate:
    start = len(dates)
    for index, due_date in enumerate(dates):
        if batch.expected_arrival <= due_date:
            start = index
            break
    return _Candidate(
        batch_id=batch.id,
        shares=batch.shares,
        recall_fee=batch.recall_fee,
        borrower_index=borrower_index[batch.borrower],
        start_index=start,
    )


def _selected_ids(mask: int, candidates: Sequence[_Candidate]) -> tuple[int, ...]:
    return tuple(
        sorted(
            candidate.batch_id
            for index, candidate in enumerate(candidates)
            if mask & (1 << index)
        )
    )


def _plan_meta(
    check_budget: int | None, checks_used: int, optimal_proven: bool | None
) -> dict:
    return {
        "check_budget": check_budget,
        "checks_used": checks_used,
        "optimal_proven": optimal_proven,
    }


def _feasible_result(
    *,
    available_shares: int,
    open_requirement: int,
    mask: int,
    candidates: Sequence[_Candidate],
    candidate_by_id: dict[int, _Candidate],
    fixed_ids: Sequence[int],
    fee: int,
    state: "_SelectionState",
    required: Sequence[int],
    meta: dict,
) -> dict:
    ids = _selected_ids(mask, candidates)
    return {
        "feasible": True,
        "current_available_shares": available_shares,
        "open_requirement_shares": open_requirement,
        "new_recalls": list(ids),
        "new_recall_letters": [],
        "new_recall_shares": sum(candidate_by_id[i].shares for i in ids),
        "new_fee_total": fee,
        "already_recalled": list(fixed_ids),
        "projection": state.projection_rows(required),
        "no_solution": None,
        **meta,
    }


def _prepare_context(
    *,
    available_shares: int,
    obligations: Sequence[PlanObligation],
    batches: Sequence[PlanBatch],
) -> dict:
    """Build the shared dates/requirements/candidate context used by every plan."""
    dates, required, open_requirement = _requirements(obligations)
    fixed_batches = [batch for batch in batches if batch.status == "recalled"]
    pending_batches = [batch for batch in batches if batch.status == "pending"]
    fixed_ids = sorted(batch.id for batch in fixed_batches)
    # "Letter every remaining batch" is the no-solution report's scenario.  It
    # includes pending batches that arrive too late to help any deadline,
    # because the trader would still have sent those letters.
    all_pending_fee = sum(batch.recall_fee for batch in pending_batches)
    borrowers = sorted({batch.borrower for batch in fixed_batches + pending_batches})
    state = _SelectionState(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=fixed_batches,
        borrowers=borrowers,
    )
    # A letter whose stock cannot arrive by the last due date can never help
    # any deadline and only adds fee, so it is not a candidate at all.
    candidates = [
        candidate
        for candidate in (
            _candidate_for(batch, dates, state.borrower_index)
            for batch in pending_batches
        )
        if candidate.start_index < len(dates)
    ]
    return {
        "dates": dates,
        "required": required,
        "open_requirement": open_requirement,
        "fixed_batches": fixed_batches,
        "pending_batches": pending_batches,
        "fixed_ids": fixed_ids,
        "all_pending_fee": all_pending_fee,
        "borrowers": borrowers,
        "state": state,
        "candidates": candidates,
        "candidate_by_id": {c.batch_id: c for c in candidates},
        "all_mask": (1 << len(candidates)) - 1,
    }


def _empty_calendar_result(
    *, available_shares: int, fixed_ids: Sequence[int], check_budget: int | None
) -> dict:
    return {
        "feasible": True,
        "current_available_shares": available_shares,
        "open_requirement_shares": 0,
        "new_recalls": [],
        "new_recall_letters": [],
        "new_recall_shares": 0,
        "new_fee_total": 0,
        "already_recalled": list(fixed_ids),
        "projection": [],
        "no_solution": None,
        **_plan_meta(check_budget, checks_used=0, optimal_proven=True),
    }


def _rebuild_state(
    *,
    dates: Sequence[date],
    available_shares: int,
    fixed_batches: Sequence[PlanBatch],
    borrowers: Sequence[str],
    candidates: Sequence[_Candidate],
    mask: int,
) -> "_SelectionState":
    final_state = _SelectionState(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=fixed_batches,
        borrowers=borrowers,
    )
    for index, candidate in enumerate(candidates):
        if mask & (1 << index):
            final_state.apply(candidate, 1)
    return final_state


def build_plan(
    *,
    available_shares: int,
    obligations: Sequence[PlanObligation],
    batches: Sequence[PlanBatch],
) -> dict:
    """Return the cheapest set of new recall letters, or the worst gaps.

    ``obligations`` must contain open obligations only.  The search is
    unbounded: every subset is enumerated, so a feasible answer is always
    proven globally optimal under the (fee, letter count, ids) rule.
    """

    context = _prepare_context(
        available_shares=available_shares, obligations=obligations, batches=batches
    )
    dates = context["dates"]
    required = context["required"]
    open_requirement = context["open_requirement"]
    fixed_ids = context["fixed_ids"]
    all_pending_fee = context["all_pending_fee"]
    state: _SelectionState = context["state"]
    candidates = context["candidates"]
    candidate_by_id = context["candidate_by_id"]
    all_mask = context["all_mask"]

    if not dates:
        return _empty_calendar_result(
            available_shares=available_shares,
            fixed_ids=fixed_ids,
            check_budget=None,
        )

    if not candidates:
        if state.feasible(required):
            return _feasible_result(
                available_shares=available_shares,
                open_requirement=open_requirement,
                mask=0,
                candidates=candidates,
                candidate_by_id=candidate_by_id,
                fixed_ids=fixed_ids,
                fee=0,
                state=state,
                required=required,
                meta=_plan_meta(None, state.checks_used, True),
            )
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
            meta=_plan_meta(None, state.checks_used, None),
        )

    # Feasibility is monotone in the selected set.  If even every pending
    # letter is not enough, no subset can be, so report the requested
    # all-letters worst gaps without enumerating subsets.
    for candidate in candidates:
        state.apply(candidate, 1)
    if not state.feasible(required):
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
            meta=_plan_meta(None, state.checks_used, None),
        )

    # A greedy pass over the full set yields a cheap, feasible upper bound:
    # drop the most expensive letters first whenever robustness is retained.
    best_key: tuple[int, int, tuple[int, ...]] = (
        state.cost,
        len(candidates),
        _selected_ids(all_mask, candidates),
    )
    best_mask = all_mask
    kept = [True] * len(candidates)
    for index in sorted(
        range(len(candidates)),
        key=lambda i: (-candidates[i].recall_fee, -candidates[i].shares, candidates[i].batch_id),
    ):
        state.apply(candidates[index], -1)
        if state.feasible(required):
            kept[index] = False
        else:
            state.apply(candidates[index], 1)
    greedy_mask = sum(1 << index for index, keep in enumerate(kept) if keep)
    greedy_ids = _selected_ids(greedy_mask, candidates)
    greedy_key = (state.cost, len(greedy_ids), greedy_ids)
    if greedy_key < best_key:
        best_key, best_mask = greedy_key, greedy_mask

    # Exhaustive Gray-code enumeration of every subset.  Each step changes
    # one batch, so the projection updates in O(number of due dates).  Costs
    # are non-negative: any subset already at or above the best fee cannot
    # win, but equal-fee subsets still need the count/id tie-breaks.
    for index in range(len(candidates)):
        if kept[index]:
            state.apply(candidates[index], -1)
    previous_mask = 0
    if state.feasible(required):
        best_key, best_mask = (0, 0, ()), 0
    for gray in range(1, 1 << len(candidates)):
        if best_key[0] == 0 and best_key[1] == 0:
            # Empty (or fee-free, letter-free) plan: nothing can beat it.
            break
        mask = gray ^ (gray >> 1)
        changed = mask ^ previous_mask
        changed_index = (changed & -changed).bit_length() - 1
        state.apply(candidates[changed_index], 1 if mask & changed else -1)
        previous_mask = mask
        if state.cost > best_key[0] or not state.feasible(required):
            continue
        ids = _selected_ids(mask, candidates)
        key = (state.cost, len(ids), ids)
        if key < best_key:
            best_key, best_mask = key, mask

    checks_used = state.checks_used
    # Rebuild the winning projection from the book.
    final_state = _rebuild_state(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=context["fixed_batches"],
        borrowers=context["borrowers"],
        candidates=candidates,
        mask=best_mask,
    )
    return _feasible_result(
        available_shares=available_shares,
        open_requirement=open_requirement,
        mask=best_mask,
        candidates=candidates,
        candidate_by_id=candidate_by_id,
        fixed_ids=fixed_ids,
        fee=best_key[0],
        state=final_state,
        required=required,
        meta=_plan_meta(None, checks_used, True),
    )


def build_plan_budgeted(
    *,
    available_shares: int,
    obligations: Sequence[PlanObligation],
    batches: Sequence[PlanBatch],
    check_budget: int,
) -> dict:
    """Plan with at most ``check_budget`` coverage checks.

    Candidate subsets are generated on demand by a depth-first branch-and-
    bound search.  Every feasibility evaluation, including the ones used to
    prune a branch, counts as one check and is charged to the budget.  When
    the budget runs out the best feasible list found so far is returned with
    ``optimal_proven=false``.  A no-solution answer is only returned when the
    all-letters scenario itself fails the single-borrower-default rule.
    """

    context = _prepare_context(
        available_shares=available_shares, obligations=obligations, batches=batches
    )
    dates = context["dates"]
    required = context["required"]
    open_requirement = context["open_requirement"]
    fixed_ids = context["fixed_ids"]
    all_pending_fee = context["all_pending_fee"]
    state: _SelectionState = context["state"]
    candidates = context["candidates"]
    candidate_by_id = context["candidate_by_id"]
    all_mask = context["all_mask"]

    if not dates:
        return _empty_calendar_result(
            available_shares=available_shares,
            fixed_ids=fixed_ids,
            check_budget=check_budget,
        )

    if not candidates:
        try:
            feasible = state.feasible(required, limit=check_budget)
        except BudgetExhausted:
            # The budget never allowed a single check: nothing has been
            # proven, so return the empty list as an unproven candidate
            # rather than declaring no solution.
            return _feasible_result(
                available_shares=available_shares,
                open_requirement=open_requirement,
                mask=0,
                candidates=candidates,
                candidate_by_id=candidate_by_id,
                fixed_ids=fixed_ids,
                fee=0,
                state=state,
                required=required,
                meta=_plan_meta(check_budget, state.checks_used, False),
            )
        if feasible:
            return _feasible_result(
                available_shares=available_shares,
                open_requirement=open_requirement,
                mask=0,
                candidates=candidates,
                candidate_by_id=candidate_by_id,
                fixed_ids=fixed_ids,
                fee=0,
                state=state,
                required=required,
                meta=_plan_meta(check_budget, state.checks_used, True),
            )
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
            meta=_plan_meta(check_budget, state.checks_used, None),
        )

    # Check 1 (at the latest): the full letter set.  If it fails, no subset
    # can be feasible, so the original all-letters no-solution report applies.
    for candidate in candidates:
        state.apply(candidate, 1)
    try:
        full_set_feasible = state.feasible(required, limit=check_budget)
    except BudgetExhausted:
        # Budget spent before the all-letters check could run: keep the
        # all-letters incumbent (feasibility unproven) instead of reporting
        # no solution.
        final_state = _rebuild_state(
            dates=dates,
            available_shares=available_shares,
            fixed_batches=context["fixed_batches"],
            borrowers=context["borrowers"],
            candidates=candidates,
            mask=all_mask,
        )
        return _feasible_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            mask=all_mask,
            candidates=candidates,
            candidate_by_id=candidate_by_id,
            fixed_ids=fixed_ids,
            fee=sum(candidate.recall_fee for candidate in candidates),
            state=final_state,
            required=required,
            meta=_plan_meta(check_budget, state.checks_used, False),
        )
    if not full_set_feasible:
        return _no_solution_result(
            available_shares=available_shares,
            open_requirement=open_requirement,
            required=required,
            state=state,
            fixed_ids=fixed_ids,
            pending_fee=all_pending_fee,
            meta=_plan_meta(check_budget, state.checks_used, None),
        )

    # The all-letters set is the always-available incumbent.
    best_key: tuple[int, int, tuple[int, ...]] = (
        state.cost,
        len(candidates),
        _selected_ids(all_mask, candidates),
    )
    best_mask = all_mask
    for candidate in candidates:
        state.apply(candidate, -1)

    # Expensive letters are decided first: the exclude branch then removes the
    # biggest cost and good incumbents appear early, which makes the fee
    # pruning below effective.
    order = sorted(
        range(len(candidates)),
        key=lambda i: (-candidates[i].recall_fee, -candidates[i].shares, candidates[i].batch_id),
    )
    current_mask = 0
    exhausted = False

    def consider() -> None:
        nonlocal best_key, best_mask
        ids = _selected_ids(current_mask, candidates)
        key = (state.cost, len(ids), ids)
        if key < best_key:
            best_key, best_mask = key, current_mask

    def dfs(position: int) -> None:
        nonlocal current_mask, exhausted
        # Non-negative fees: a strictly costlier branch can never win, and it
        # is pruned without spending a coverage check.
        if state.cost > best_key[0]:
            return
        try:
            feasible = state.feasible(required, limit=check_budget)
        except BudgetExhausted:
            exhausted = True
            return
        if feasible:
            consider()
            # Feasibility is monotone: every superset costs at least as much
            # and loses the count/id tie-breaks, so the include subtree is
            # dominated by the current selection.
            return
        if position == len(order):
            return
        index = order[position]
        # Exclude branch first.
        dfs(position + 1)
        if exhausted:
            return
        state.apply(candidates[index], 1)
        current_mask |= 1 << index
        dfs(position + 1)
        state.apply(candidates[index], -1)
        current_mask &= ~(1 << index)

    dfs(0)
    checks_used = state.checks_used
    final_state = _rebuild_state(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=context["fixed_batches"],
        borrowers=context["borrowers"],
        candidates=candidates,
        mask=best_mask,
    )
    return _feasible_result(
        available_shares=available_shares,
        open_requirement=open_requirement,
        mask=best_mask,
        candidates=candidates,
        candidate_by_id=candidate_by_id,
        fixed_ids=fixed_ids,
        fee=best_key[0],
        state=final_state,
        required=required,
        meta=_plan_meta(check_budget, checks_used, not exhausted),
    )


def evaluate_recall_selection(
    *,
    available_shares: int,
    obligations: Sequence[PlanObligation],
    batches: Sequence[PlanBatch],
    selected_batch_ids: Sequence[int],
) -> dict:
    """Re-check a recall commit against the current book, using one check.

    Already recalled batches stay fixed; pending batches whose id is in
    ``selected_batch_ids`` are treated as freshly committed.  The same
    single-borrower-default rule as :func:`build_plan` is applied, and the
    projection is derived from the very state that was checked, so the
    re-check and the post-letter receipt together cost exactly one coverage
    check.
    """

    dates, required, open_requirement = _requirements(obligations)
    fixed_batches = [batch for batch in batches if batch.status == "recalled"]
    pending_batches = [batch for batch in batches if batch.status == "pending"]
    selected_set = set(selected_batch_ids)
    committed = [batch for batch in pending_batches if batch.id in selected_set]
    fixed_ids = sorted({batch.id for batch in fixed_batches} | {batch.id for batch in committed})
    borrowers = sorted({batch.borrower for batch in fixed_batches + committed})
    state = _SelectionState(
        dates=dates,
        available_shares=available_shares,
        fixed_batches=fixed_batches + committed,
        borrowers=borrowers,
    )

    if not dates:
        return {
            "feasible": True,
            "current_available_shares": available_shares,
            "open_requirement_shares": 0,
            "new_recalls": [],
            "new_recall_letters": [],
            "new_recall_shares": 0,
            "new_fee_total": 0,
            "already_recalled": fixed_ids,
            "projection": [],
            "no_solution": None,
            **_plan_meta(None, checks_used=0, optimal_proven=True),
            "shortfalls": [],
        }

    # The one and only coverage check for this commit.
    feasible = state.feasible(required)
    shortfalls: list[dict] = []
    for date_index, due_date in enumerate(dates):
        worst, failed = _worst_contribution(
            state.contributions[date_index], state.borrowers
        )
        worst_available = state.base[date_index] - worst
        gap = required[date_index] - worst_available
        if gap > 0:
            shortfalls.append(
                {
                    "due_date": due_date,
                    "required_cumulative": required[date_index],
                    "worst_case_available_cumulative": worst_available,
                    "worst_case_failed_borrower": failed,
                    "gap": gap,
                }
            )
    return {
        "feasible": feasible,
        "current_available_shares": available_shares,
        "open_requirement_shares": open_requirement,
        "new_recalls": [],
        "new_recall_letters": [],
        "new_recall_shares": 0,
        "new_fee_total": 0,
        "already_recalled": fixed_ids,
        # The receipt reuses the checked projection; no second check is run.
        "projection": state.projection_rows(required) if feasible else [],
        "no_solution": None,
        **_plan_meta(None, checks_used=state.checks_used, optimal_proven=True),
        "shortfalls": shortfalls,
    }


def _no_solution_result(
    *,
    available_shares: int,
    open_requirement: int,
    required: Sequence[int],
    state: _SelectionState,
    fixed_ids: Sequence[int],
    pending_fee: int,
    meta: dict,
) -> dict:
    rows: list[dict] = []
    for date_index, due_date in enumerate(state.dates):
        worst, failed = _worst_contribution(
            state.contributions[date_index], state.borrowers
        )
        all_available = state.base[date_index]
        worst_available = all_available - worst
        rows.append(
            {
                "due_date": due_date,
                "required_cumulative": required[date_index],
                "all_batches_available_cumulative": all_available,
                "worst_case_available_cumulative": worst_available,
                "worst_case_failed_borrower": failed,
                "gap": max(0, required[date_index] - worst_available),
                "all_batches_gap": max(0, required[date_index] - all_available),
            }
        )
    return {
        "feasible": False,
        "current_available_shares": available_shares,
        "open_requirement_shares": open_requirement,
        "new_recalls": [],
        "new_recall_letters": [],
        "new_recall_shares": 0,
        "new_fee_total": 0,
        "already_recalled": list(fixed_ids),
        "projection": [],
        "no_solution": {
            "reason": (
                "即使对所有剩余批次发函，在任一借券方的全部未到账批次都落空时，"
                "仍无法满足各到期日的累计还券要求"
            ),
            "all_batches_new_fee_total": pending_fee,
            "dates": rows,
            "worst_gap_total": sum(row["gap"] for row in rows),
        },
        **meta,
    }
