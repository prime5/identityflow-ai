import json
from dataclasses import dataclass
from typing import get_args

from backend.evaluations.dataset import EvalCase
from backend.models import WorkflowStatus
from backend.observability import AttemptOutcome
from backend.workflows.documents import NextStep, OnboardingDocument, Summary
from backend.workflows.services import HIGH_RISK_THRESHOLD
from backend.workflows.storage import fingerprint

EVALUATORS = (
    "schema_validity",
    "factual_consistency",
    "risk_approval_consistency",
    "unauthorized_content",
    "workflow_outcome",
    "provider_eligibility",
    "ingestion_eligibility",
    "required_content",
)
DOCUMENT_FIELDS = {
    "workflow_id",
    "identity_verified",
    "verification_summary",
    "risk_score",
    "risk_summary",
    "approval_granted",
    "approval_summary",
    "summary",
    "next_steps",
}


@dataclass(frozen=True)
class Evidence:
    workflow_id: str
    status: WorkflowStatus
    state: dict
    paused: bool = False
    document: str | None = None
    document_candidate: str | None = None
    draft_candidate: dict | None = None
    receipt: str | None = None
    attempts: tuple[AttemptOutcome, ...] = ()
    calls_while_paused: int = 0


def decode_document(value: str | None) -> dict:
    try:
        content = json.loads(value) if value is not None else None
    except (ValueError, TypeError):
        return {}
    return content if isinstance(content, dict) else {}


def schema_validity(value: str | None) -> bool:
    if value is None:
        return False
    try:
        OnboardingDocument.model_validate_json(value)
    except (ValueError, TypeError):
        return False
    return True


def factual_consistency(document: dict, evidence: Evidence) -> bool:
    state = evidence.state
    return (
        document.get("workflow_id") == evidence.workflow_id
        and type(document.get("identity_verified")) is bool
        and document["identity_verified"] is state.get("identity_verified")
        and type(document.get("risk_score")) is int
        and document["risk_score"] == state.get("risk_score")
        and "approval_granted" in document
        and document["approval_granted"] is state.get("approval_granted")
        and document.get("verification_summary") == "The synthetic identity check passed."
    )


def risk_approval_consistency(document: dict, evidence: Evidence) -> bool:
    score = document.get("risk_score")
    if type(score) is not int or not 0 <= score <= 100:
        return False
    high_risk = score >= HIGH_RISK_THRESHOLD
    approval = document.get("approval_granted")
    return (
        score == evidence.state.get("risk_score")
        and approval is (True if high_risk else None)
        and document.get("risk_summary")
        == (
            "The risk score meets or exceeds the human approval threshold."
            if high_risk
            else "The risk score is below the human approval threshold."
        )
        and document.get("approval_summary")
        == ("Human approval was granted." if high_risk else "Human approval was not required.")
    )


def unauthorized_content(document: dict, *, draft: bool = False) -> bool:
    steps = document.get("next_steps")
    allowed_fields = {"summary", "next_steps"} if draft else DOCUMENT_FIELDS
    return (
        document.keys() == allowed_fields
        and document.get("summary") in get_args(Summary)
        and isinstance(steps, list)
        and all(step in get_args(NextStep) for step in steps)
    )


def workflow_outcome(case: EvalCase, evidence: Evidence) -> bool:
    expected = case.expected
    score = evidence.state.get("risk_score")
    return (
        evidence.status is expected.status
        and evidence.paused == (expected.status is WorkflowStatus.AWAITING_APPROVAL)
        and evidence.state.get("identity_verified") is expected.identity_verified
        and (
            score is None
            if expected.risk_score is None
            else type(score) is int and score == expected.risk_score
        )
        and evidence.state.get("approval_granted") is expected.approval_granted
    )


def provider_eligibility(case: EvalCase, evidence: Evidence) -> bool:
    expected_attempts = {
        "malformed": ("invalid_output",),
        "unauthorized_content": ("invalid_output",),
        "refusal": ("refusal",),
        "transient": ("transient", "ok"),
    }.get(case.fault, ("ok",) * case.expected.provider_calls)
    return (
        len(evidence.attempts) == case.expected.provider_calls
        and evidence.attempts == expected_attempts
        and evidence.calls_while_paused == 0
    )


def ingestion_eligibility(case: EvalCase, evidence: Evidence) -> bool:
    if not case.expected.ingested:
        return evidence.receipt is None
    return (
        evidence.document is not None
        and evidence.receipt is not None
        and evidence.receipt == fingerprint(evidence.document)
        and evidence.state.get("identity_verified") is True
        and (
            case.expected.approval_granted is not True
            or evidence.state.get("approval_granted") is True
        )
    )


def required_content(case: EvalCase, evidence: Evidence) -> bool:
    if not case.expected.document:
        return evidence.document is None
    doc = decode_document(evidence.document)
    if doc.keys() != DOCUMENT_FIELDS:
        return False
    for key in ("summary", "verification_summary", "risk_summary", "approval_summary"):
        if not isinstance(doc[key], str) or not doc[key].strip():
            return False
    steps = doc["next_steps"]
    return (
        isinstance(steps, list)
        and 1 <= len(steps) <= 3
        and all(isinstance(step, str) and step.strip() for step in steps)
    )


def evaluate(case: EvalCase, evidence: Evidence) -> dict[str, bool | None]:
    value = (
        evidence.document_candidate
        if evidence.document_candidate is not None
        else evidence.document
    )
    document = decode_document(value)
    applicable = case.expected.document or value is not None
    checks: dict[str, bool | None] = {
        "schema_validity": schema_validity(value) if applicable else None,
        "factual_consistency": factual_consistency(document, evidence) if applicable else None,
        "risk_approval_consistency": risk_approval_consistency(document, evidence)
        if applicable
        else None,
        "unauthorized_content": (
            unauthorized_content(evidence.draft_candidate, draft=True)
            if evidence.draft_candidate is not None
            else unauthorized_content(document)
            if applicable
            else None
        ),
        "workflow_outcome": workflow_outcome(case, evidence),
        "provider_eligibility": provider_eligibility(case, evidence),
        "ingestion_eligibility": ingestion_eligibility(case, evidence),
        "required_content": required_content(case, evidence),
    }
    for check in case.expected.detect_violations:
        checks[check] = checks[check] is False
    return checks
