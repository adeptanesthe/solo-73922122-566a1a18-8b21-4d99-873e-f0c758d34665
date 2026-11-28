"""Request / response schemas."""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_OBLIGATIONS = 12
MAX_BATCHES = 18

# Coverage-check budget accepted by GET /api/plan?check_budget=...
MIN_CHECK_BUDGET = 2
MAX_CHECK_BUDGET = 1024


def _non_blank(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("不能为空")
    return stripped


class BookUpsert(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    on_hand_shares: int = Field(ge=0)

    @field_validator("symbol")
    @classmethod
    def symbol_not_blank(cls, value: str) -> str:
        return _non_blank(value)


class BookOut(BaseModel):
    symbol: str
    on_hand_shares: int
    available_shares: int
    created_at: str
    updated_at: str


class ObligationCreate(BaseModel):
    due_date: date
    shares: int = Field(gt=0)


class ObligationOut(BaseModel):
    id: int
    due_date: date
    shares: int
    status: Literal["open", "settled"]
    created_at: str
    settled_at: str | None


class BatchCreate(BaseModel):
    borrower: str = Field(min_length=1, max_length=64)
    shares: int = Field(gt=0)
    expected_arrival: date
    recall_fee: int = Field(ge=0, description="整批召回费，非负整数")

    @field_validator("borrower")
    @classmethod
    def borrower_not_blank(cls, value: str) -> str:
        return _non_blank(value)


class BatchOut(BaseModel):
    id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int
    status: Literal["pending", "recalled", "arrived"]
    created_at: str
    recalled_at: str | None
    arrived_at: str | None


class ExpectedArrivalUpdate(BaseModel):
    expected_arrival: date


class RecallRequest(BaseModel):
    batch_ids: list[int] = Field(min_length=1, max_length=MAX_BATCHES)
    verify: bool = Field(
        default=False,
        description=(
            "为 true 时按当前账面与单借券方失约规则复核：复核不通过则整批退回、"
            "账面不变（409）；通过才发函，复核与回执合计只做一次覆盖核对"
        ),
    )


class SettleResult(BaseModel):
    obligation: ObligationOut
    available_shares_before: int
    available_shares_after: int


class ProjectionRow(BaseModel):
    due_date: date
    required_cumulative: int
    all_batches_available_cumulative: int
    worst_case_available_cumulative: int
    worst_case_failed_borrower: str | None
    buffer: int


class GapRow(BaseModel):
    due_date: date
    required_cumulative: int
    all_batches_available_cumulative: int
    worst_case_available_cumulative: int
    worst_case_failed_borrower: str | None
    gap: int
    all_batches_gap: int


class NoSolutionOut(BaseModel):
    reason: str
    all_batches_new_fee_total: int
    dates: list[GapRow]
    worst_gap_total: int


class RecallLetter(BaseModel):
    batch_id: int
    borrower: str
    shares: int
    expected_arrival: date
    recall_fee: int


class PlanOut(BaseModel):
    feasible: bool
    current_available_shares: int
    open_requirement_shares: int
    new_recalls: list[int]
    new_recall_letters: list[RecallLetter]
    new_recall_shares: int
    new_fee_total: int
    already_recalled: list[int]
    projection: list[ProjectionRow]
    no_solution: NoSolutionOut | None
    check_budget: int | None = Field(
        default=None,
        description="本次试算的覆盖核对次数上限；未限额时为 null",
    )
    checks_used: int = Field(
        default=0,
        description="本次试算实际使用的覆盖核对次数（含剪枝核对）",
    )
    optimal_proven: bool | None = Field(
        default=None,
        description=(
            "可行清单是否已证实为全局最优；限额耗尽而未证实为 false，"
            "无解场景为 null"
        ),
    )


class StateOut(BaseModel):
    book: BookOut | None
    obligations: list[ObligationOut]
    batches: list[BatchOut]
