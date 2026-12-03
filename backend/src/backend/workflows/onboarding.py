from collections.abc import Callable
from functools import partial
from typing import Literal, TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import RetryPolicy, interrupt

from backend.models import ApprovalRequest, WorkflowStatus
from backend.workflows import services
from backend.workflows.documents import (
    DocumentDraft,
    DocumentGenerator,
    OnboardingDocument,
    assemble_document,
    risk_band,
)
from backend.workflows.storage import WorkflowStore


class OnboardingInput(TypedDict):
    workflow_id: UUID
    customer_email: str


class OnboardingStateUpdate(TypedDict, total=False):
    identity_verified: bool
    risk_score: int
    risk_reasons: list[str]
    generated_document: str
    status: WorkflowStatus
    approval_granted: bool


class OnboardingState(OnboardingInput, OnboardingStateUpdate):
    pass


def validate_risk_score(score: object) -> int:
    if not isinstance(score, int) or isinstance(score, bool) or not 0 <= score <= 100:
        raise ValueError("Invalid onboarding risk score")
    return score


def require_sensitive_step_eligibility(state: OnboardingState) -> int:
    if (
        state.get("identity_verified") is not True
        or state.get("status") is not WorkflowStatus.IN_PROGRESS
    ):
        raise ValueError("Onboarding state is ineligible for sensitive steps")
    score = validate_risk_score(state.get("risk_score"))
    if score >= services.HIGH_RISK_THRESHOLD:
        if state.get("approval_granted") is not True:
            raise ValueError("High-risk onboarding requires explicit approval")
    elif "approval_granted" in state:
        raise ValueError("Unexpected approval for low-risk onboarding")
    return score


def verify_identity(state: OnboardingState) -> OnboardingStateUpdate:
    verified = services.mock_verify_identity(state["customer_email"])
    return {
        "identity_verified": verified,
        "status": WorkflowStatus.IN_PROGRESS if verified else WorkflowStatus.REJECTED,
    }


def assess_risk(
    state: OnboardingState,
    *,
    assessor: Callable[[str], tuple[int, list[str]]] | None = None,
) -> OnboardingStateUpdate:
    score, reasons = (assessor or services.mock_assess_risk)(state["customer_email"])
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


def human_approval(state: OnboardingState) -> OnboardingStateUpdate:
    if (
        state.get("identity_verified") is not True
        or state.get("status") is not WorkflowStatus.AWAITING_APPROVAL
        or validate_risk_score(state.get("risk_score")) < services.HIGH_RISK_THRESHOLD
        or "approval_granted" in state
    ):
        raise ValueError("Onboarding state is ineligible for approval")
    decision = interrupt(
        {"action": "approve_onboarding"},
        response_schema=ApprovalRequest,
    )
    return {
        "approval_granted": decision.approved,
        "status": WorkflowStatus.IN_PROGRESS if decision.approved else WorkflowStatus.REJECTED,
    }


def generate_document(
    state: OnboardingState, *, generator: DocumentGenerator
) -> OnboardingStateUpdate:
    score = require_sensitive_step_eligibility(state)
    draft = generator.generate(risk_band(score))
    document = assemble_document(state["workflow_id"], score, state.get("approval_granted"), draft)
    return {"generated_document": document.model_dump_json()}


def ingest_customer(
    state: OnboardingState, *, store: WorkflowStore | None = None
) -> OnboardingStateUpdate:
    score = require_sensitive_step_eligibility(state)
    document = state.get("generated_document")
    if not isinstance(document, str) or not document.strip():
        raise ValueError("Onboarding requires a generated document before ingestion")
    parsed = OnboardingDocument.model_validate_json(document)
    expected = assemble_document(
        state["workflow_id"],
        score,
        state.get("approval_granted"),
        DocumentDraft(summary=parsed.summary, next_steps=parsed.next_steps),
    )
    if parsed != expected:
        raise ValueError("Onboarding document does not match authorized workflow facts")
    if store is None:
        raise ValueError("Missing ingestion store")
    services.ingest_customer(state["workflow_id"], document, store)
    return {"status": WorkflowStatus.COMPLETED}


def after_identity(state: OnboardingState) -> Literal["assess_risk", "__end__"]:
    verified = state.get("identity_verified")
    status = state.get("status")
    if verified is True and status is WorkflowStatus.IN_PROGRESS:
        return "assess_risk"
    if verified is False and status is WorkflowStatus.REJECTED:
        return END
    raise ValueError("Inconsistent onboarding identity result")


def after_risk(state: OnboardingState) -> Literal["generate_document", "human_approval"]:
    if "approval_granted" in state:
        raise ValueError("Unexpected approval before human review")
    if (
        state.get("identity_verified") is True
        and state.get("status") is WorkflowStatus.AWAITING_APPROVAL
        and validate_risk_score(state.get("risk_score")) >= services.HIGH_RISK_THRESHOLD
    ):
        return "human_approval"
    require_sensitive_step_eligibility(state)
    return "generate_document"


def after_approval(state: OnboardingState) -> Literal["generate_document", "__end__"]:
    if (
        state.get("approval_granted") is False
        and state.get("status") is WorkflowStatus.REJECTED
        and state.get("identity_verified") is True
        and validate_risk_score(state.get("risk_score")) >= services.HIGH_RISK_THRESHOLD
    ):
        return END
    require_sensitive_step_eligibility(state)
    if state.get("approval_granted") is not True:
        raise ValueError("No approval decision was recorded")
    return "generate_document"


def build_onboarding_graph(
    checkpointer: BaseCheckpointSaver,
    store: WorkflowStore,
    retry_policy: RetryPolicy,
    generator: DocumentGenerator,
    risk_assessor: Callable[[str], tuple[int, list[str]]] | None = None,
) -> CompiledStateGraph:
    def audited_node(step: str, node: Callable[[OnboardingState], OnboardingStateUpdate]):
        def run(state: OnboardingState, runtime: Runtime) -> OnboardingStateUpdate:
            workflow_id = state["workflow_id"]
            previous = state.get("status", WorkflowStatus.IN_PROGRESS)
            attempt = runtime.execution_info.node_attempt
            if attempt > 1:
                store.record(workflow_id, "retry", previous, previous, step=step, attempt=attempt)
            try:
                updates = node(state)
            except services.TransientServiceError:
                pass
            else:
                event = {
                    "verify_identity": "identity_outcome",
                    "assess_risk": "risk_assessed",
                }.get(step)
                if step == "human_approval":
                    event = (
                        "approval_attempted" if updates["approval_granted"] else "denial_attempted"
                    )
                    store.record(workflow_id, event, previous, step=step)
                elif event:
                    store.record(workflow_id, event, previous, updates.get("status"), step=step)
                return updates

            # LangGraph logs retryable exceptions. Only give it a static message.
            raise services.TransientServiceError("Transient onboarding service failure") from None

        return run

    builder = StateGraph(OnboardingState, input_schema=OnboardingInput)
    service_nodes = {
        "verify_identity": verify_identity,
        "assess_risk": partial(assess_risk, assessor=risk_assessor),
        "generate_document": partial(generate_document, generator=generator),
        "ingest_customer": partial(ingest_customer, store=store),
    }
    for step, node in service_nodes.items():
        builder.add_node(step, audited_node(step, node), retry_policy=retry_policy)
    builder.add_node("human_approval", audited_node("human_approval", human_approval))
    builder.add_edge(START, "verify_identity")
    builder.add_conditional_edges("verify_identity", after_identity)
    builder.add_conditional_edges("assess_risk", after_risk)
    builder.add_conditional_edges("human_approval", after_approval)
    builder.add_edge("generate_document", "ingest_customer")
    builder.add_edge("ingest_customer", END)
    return builder.compile(checkpointer=checkpointer)
