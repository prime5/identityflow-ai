from typing import Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph

from backend.models import CustomerRequest, WorkflowStatus
from backend.workflows import services


class OnboardingInput(TypedDict):
    workflow_id: UUID
    customer: CustomerRequest


class OnboardingStateUpdate(TypedDict, total=False):
    identity_verified: bool
    risk_score: int
    risk_reasons: list[str]
    generated_document: str
    status: WorkflowStatus


class OnboardingState(OnboardingInput, OnboardingStateUpdate):
    pass


def validate_risk_score(score: object) -> int:
    if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100:
        raise ValueError("Invalid onboarding risk score")
    return score


def require_sensitive_step_eligibility(state: OnboardingState) -> None:
    if (
        state.get("identity_verified") is not True
        or state.get("status") is not WorkflowStatus.IN_PROGRESS
        or validate_risk_score(state.get("risk_score")) >= services.HIGH_RISK_THRESHOLD
    ):
        raise ValueError("Onboarding state is ineligible for sensitive steps")


def verify_identity(state: OnboardingState) -> OnboardingStateUpdate:
    verified = services.mock_verify_identity(state["customer"])
    return {
        "identity_verified": verified,
        "status": WorkflowStatus.IN_PROGRESS if verified else WorkflowStatus.REJECTED,
    }


def assess_risk(state: OnboardingState) -> OnboardingStateUpdate:
    score, reasons = services.mock_assess_risk(state["customer"])
    score = validate_risk_score(score)
    return {
        "risk_score": score,
        "risk_reasons": reasons,
        "status": (
            WorkflowStatus.AWAITING_APPROVAL
            if score >= services.HIGH_RISK_THRESHOLD
            else WorkflowStatus.IN_PROGRESS
        ),
    }


def generate_document(state: OnboardingState) -> OnboardingStateUpdate:
    require_sensitive_step_eligibility(state)
    return {"generated_document": services.mock_generate_document(state["workflow_id"])}


def ingest_customer(state: OnboardingState) -> OnboardingStateUpdate:
    require_sensitive_step_eligibility(state)
    document = state.get("generated_document")
    if not isinstance(document, str) or not document.strip():
        raise ValueError("Onboarding requires a generated document before ingestion")
    services.mock_ingest_customer(state["customer"], document)
    return {"status": WorkflowStatus.COMPLETED}


def after_identity(state: OnboardingState) -> Literal["assess_risk", "__end__"]:
    verified = state.get("identity_verified")
    status = state.get("status")
    if verified is True and status is WorkflowStatus.IN_PROGRESS:
        return "assess_risk"
    if verified is False and status is WorkflowStatus.REJECTED:
        return END
    raise ValueError("Inconsistent onboarding identity result")


def after_risk(state: OnboardingState) -> Literal["generate_document", "__end__"]:
    if (
        state.get("identity_verified") is True
        and state.get("status") is WorkflowStatus.AWAITING_APPROVAL
        and validate_risk_score(state.get("risk_score")) >= services.HIGH_RISK_THRESHOLD
    ):
        return END
    require_sensitive_step_eligibility(state)
    return "generate_document"


builder = StateGraph(OnboardingState, input_schema=OnboardingInput)
builder.add_node("verify_identity", verify_identity)
builder.add_node("assess_risk", assess_risk)
builder.add_node("generate_document", generate_document)
builder.add_node("ingest_customer", ingest_customer)
builder.add_edge(START, "verify_identity")
builder.add_conditional_edges("verify_identity", after_identity)
builder.add_conditional_edges("assess_risk", after_risk)
builder.add_edge("generate_document", "ingest_customer")
builder.add_edge("ingest_customer", END)
onboarding_graph = builder.compile()
