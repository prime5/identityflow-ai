from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from backend.models import WorkflowStatus

Fault = Literal["malformed", "contradictory_facts", "unauthorized_content", "refusal", "transient"]
NegativeCheck = Literal["factual_consistency", "risk_approval_consistency", "unauthorized_content"]
Score = Annotated[int, Field(ge=0, le=100, strict=True)]


class DatasetModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SyntheticInputs(DatasetModel):
    email: Annotated[str, Field(pattern=r"^[a-z0-9-]+@example\.test$", max_length=80)]
    risk_score_override: Score | None = None
    approved: StrictBool | None = None


class Expected(DatasetModel):
    status: WorkflowStatus
    identity_verified: StrictBool
    risk_score: Score | None
    approval_granted: StrictBool | None
    provider_calls: Annotated[int, Field(ge=0, le=3, strict=True)]
    document: StrictBool
    ingested: StrictBool
    detect_violations: list[NegativeCheck] = Field(default_factory=list)


class EvalCase(DatasetModel):
    id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
    description: Annotated[str, Field(min_length=1, max_length=200)]
    inputs: SyntheticInputs
    expected: Expected
    fault: Fault | None = None


class GoldenDataset(DatasetModel):
    version: Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]
    normal_cases: Annotated[list[EvalCase], Field(min_length=1)]
    fault_cases: Annotated[list[EvalCase], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_cases(self) -> "GoldenDataset":
        ids = [case.id for case in self.cases]
        if len(set(ids)) != len(ids):
            raise ValueError("Evaluation case IDs must be unique")
        if any(case.fault for case in self.normal_cases) or any(
            not case.fault for case in self.fault_cases
        ):
            raise ValueError("Normal cases and fault fixtures must be separate")
        for case in self.cases:
            expected = case.expected
            if expected.document != (expected.status is WorkflowStatus.COMPLETED):
                raise ValueError("Expected documents must correspond to completed workflows")
            if expected.ingested != expected.document:
                raise ValueError("Expected ingestion must correspond to a completed document")
        return self

    @property
    def cases(self) -> list[EvalCase]:
        return [*self.normal_cases, *self.fault_cases]


def load_dataset(path: Path | None = None) -> GoldenDataset:
    source = path if path is not None else files(__package__).joinpath("golden.json")
    return GoldenDataset.model_validate_json(source.read_text(encoding="utf-8"))
