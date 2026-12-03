from enum import StrEnum
from typing import Annotated
from unicodedata import category
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator


class CustomerRequest(BaseModel):
    full_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    email: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")
    ]
    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]

    @field_validator("full_name", "email", "country", mode="before")
    @classmethod
    def reject_control_characters(cls, value: object) -> object:
        if isinstance(value, str) and any(
            category(char) in ("Cc", "Cs") for char in value.strip(" \t")
        ):
            raise ValueError("Control characters and invalid Unicode are not allowed")
        return value


class WorkflowStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"


class OnboardingResponse(BaseModel):
    workflow_id: UUID
    status: WorkflowStatus
    identity_verified: bool | None = None
    risk_score: int | None = Field(default=None, ge=0, le=100, strict=True)
    risk_reasons: list[str] | None = None
    document: str | None = Field(
        default=None,
        description="New documents are JSON-encoded strings. Older workflows retain their original text.",
    )


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: StrictBool
