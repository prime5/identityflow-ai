from functools import partial
from pathlib import Path
from typing import cast
from unittest.mock import ANY, Mock
from uuid import UUID

import pytest
from langgraph.types import Command
from langsmith import get_tracing_context

from backend.models import WorkflowStatus
from backend.workflows import services
from backend.workflows.checkpoints import open_onboarding_graph
from backend.workflows.documents import FakeDocumentGenerator, OnboardingDocument
from backend.workflows.onboarding import (
    OnboardingInput,
    OnboardingState,
    after_approval,
    after_identity,
    after_risk,
    generate_document,
    human_approval,
    ingest_customer,
)

WORKFLOW_ID = UUID("12345678-1234-4234-8234-123456789abc")
CUSTOMER_EMAIL = "customer@example.test"
CONFIG = {"configurable": {"thread_id": str(WORKFLOW_ID)}}


@pytest.fixture
def onboarding_graph(tmp_path: Path):
    with open_onboarding_graph(tmp_path / "graph.sqlite3") as graph:
        yield graph


@pytest.mark.parametrize(
    ("email", "status", "expected_nodes", "risk_score", "risk_reasons"),
    [
        (
            "customer@example.test",
            WorkflowStatus.COMPLETED,
            ["verify_identity", "assess_risk", "generate_document", "ingest_customer"],
            10,
            [],
        ),
        (
            "unverified@example.test",
            WorkflowStatus.REJECTED,
            ["verify_identity"],
            None,
            None,
        ),
        (
            "high-risk@example.test",
            WorkflowStatus.AWAITING_APPROVAL,
            ["verify_identity", "assess_risk"],
            90,
            ["Synthetic high-risk scenario"],
        ),
    ],
)
def test_onboarding_workflow(
    email: str,
    status: WorkflowStatus,
    expected_nodes: list[str],
    risk_score: int | None,
    risk_reasons: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
    onboarding_graph,
) -> None:
    inputs: OnboardingInput = {"workflow_id": WORKFLOW_ID, "customer_email": email}

    generate = Mock(wraps=FakeDocumentGenerator().generate)
    ingest = Mock(wraps=services.ingest_customer)
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)

    events = list(onboarding_graph.stream(inputs, CONFIG, stream_mode=["updates", "values"]))
    updates = [event for mode, event in events if mode == "updates"]
    executed_nodes = [node for event in updates for node in event if node != "__interrupt__"]
    final_state = [event for mode, event in events if mode == "values"][-1]

    assert executed_nodes == expected_nodes
    assert final_state["workflow_id"] == WORKFLOW_ID
    assert final_state["customer_email"] == email
    assert final_state["identity_verified"] is (status != WorkflowStatus.REJECTED)
    assert final_state["status"] == status
    assert any("__interrupt__" in event for event in updates) is (
        status is WorkflowStatus.AWAITING_APPROVAL
    )
    if risk_score is None:
        assert "risk_score" not in final_state
        assert "risk_reasons" not in final_state
    else:
        assert final_state["risk_score"] == risk_score
        assert final_state["risk_reasons"] == risk_reasons
    if status == WorkflowStatus.COMPLETED:
        document = OnboardingDocument.model_validate_json(final_state["generated_document"])
        assert document.workflow_id == WORKFLOW_ID
        assert document.risk_score == risk_score
        generate.assert_called_once_with("low")
        ingest.assert_called_once_with(WORKFLOW_ID, final_state["generated_document"], ANY)
    else:
        assert "generated_document" not in final_state
        generate.assert_not_called()
        ingest.assert_not_called()


@pytest.mark.parametrize(
    ("score", "status"),
    [(69, WorkflowStatus.COMPLETED), (70, WorkflowStatus.AWAITING_APPROVAL)],
)
def test_risk_threshold_routing(
    score: int, status: WorkflowStatus, monkeypatch: pytest.MonkeyPatch, onboarding_graph
) -> None:
    monkeypatch.setattr(services, "mock_assess_risk", Mock(return_value=(score, [])))

    result = onboarding_graph.invoke(
        {"workflow_id": WORKFLOW_ID, "customer_email": CUSTOMER_EMAIL}, CONFIG
    )

    assert result["risk_score"] == score
    assert result["status"] == status
    assert ("generated_document" in result) is (status is WorkflowStatus.COMPLETED)


@pytest.mark.parametrize(
    ("verified", "status"),
    [
        (True, WorkflowStatus.REJECTED),
        (True, WorkflowStatus.FAILED),
        (True, WorkflowStatus.PENDING),
        (True, "unexpected"),
        (False, WorkflowStatus.IN_PROGRESS),
        (1, WorkflowStatus.IN_PROGRESS),
        (None, WorkflowStatus.IN_PROGRESS),
    ],
)
def test_after_identity_fails_closed(verified: object, status: object) -> None:
    state = {"workflow_id": WORKFLOW_ID, "customer_email": CUSTOMER_EMAIL, "status": status}
    if verified is not None:
        state["identity_verified"] = verified

    with pytest.raises(ValueError, match="Inconsistent onboarding identity"):
        after_identity(cast(OnboardingState, state))


@pytest.mark.parametrize(
    "overrides",
    [
        {"risk_score": -1},
        {"risk_score": 101},
        {"risk_score": True},
        {"risk_score": False},
        {"risk_score": 10.0},
        {"risk_score": "10"},
        {},  # Missing score
        {"risk_score": 70},
        {"risk_score": 10, "status": WorkflowStatus.AWAITING_APPROVAL},
        {"risk_score": 10, "status": WorkflowStatus.REJECTED},
        {"risk_score": 10, "status": WorkflowStatus.FAILED},
        {"risk_score": 10, "status": WorkflowStatus.PENDING},
        {"risk_score": 10, "status": "unexpected"},
        {"risk_score": 10, "identity_verified": False},
        {"risk_score": 90, "identity_verified": False, "status": WorkflowStatus.AWAITING_APPROVAL},
    ],
)
def test_risk_routing_and_sensitive_nodes_fail_closed(
    overrides: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {
        "workflow_id": WORKFLOW_ID,
        "customer_email": CUSTOMER_EMAIL,
        "identity_verified": True,
        "status": WorkflowStatus.IN_PROGRESS,
        "generated_document": "Mock document",
        **overrides,
    }
    generate = Mock()
    ingest = Mock()
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)

    steps = (
        after_risk,
        partial(generate_document, generator=FakeDocumentGenerator()),
        ingest_customer,
    )
    for step in steps:
        with pytest.raises(ValueError):
            step(cast(OnboardingState, state))

    generate.assert_not_called()
    ingest.assert_not_called()


def test_awaiting_approval_routes_to_human_but_cannot_run_sensitive_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = OnboardingState(
        workflow_id=WORKFLOW_ID,
        customer_email=CUSTOMER_EMAIL,
        identity_verified=True,
        status=WorkflowStatus.AWAITING_APPROVAL,
        risk_score=100,
        generated_document="Mock document",
    )
    generate = Mock()
    ingest = Mock()
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)

    assert after_risk(state) == "human_approval"
    for step in (partial(generate_document, generator=FakeDocumentGenerator()), ingest_customer):
        with pytest.raises(ValueError):
            step(state)

    generate.assert_not_called()
    ingest.assert_not_called()


@pytest.mark.parametrize("document", [None, "", " \t ", 42])
def test_ingestion_requires_a_valid_document(
    document: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {
        "workflow_id": WORKFLOW_ID,
        "customer_email": CUSTOMER_EMAIL,
        "identity_verified": True,
        "status": WorkflowStatus.IN_PROGRESS,
        "risk_score": 0,
    }
    if document is not None:
        state["generated_document"] = document
    ingest = Mock()
    monkeypatch.setattr(services, "ingest_customer", ingest)

    with pytest.raises(ValueError, match="requires a generated document"):
        ingest_customer(cast(OnboardingState, state))
    ingest.assert_not_called()


def test_checkpoint_recovery_resumes_only_pending_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "restart.sqlite3"
    verify = Mock(wraps=services.mock_verify_identity)
    assess = Mock(wraps=services.mock_assess_risk)
    generate = Mock(wraps=FakeDocumentGenerator().generate)
    ingest = Mock(wraps=services.ingest_customer)
    monkeypatch.setattr(services, "mock_verify_identity", verify)
    monkeypatch.setattr(services, "mock_assess_risk", assess)
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)
    email = "high-risk@example.test"

    with open_onboarding_graph(database) as graph:
        result = graph.invoke(
            {"workflow_id": WORKFLOW_ID, "customer_email": email, "approval_granted": True},
            CONFIG,
        )
        assert result["status"] is WorkflowStatus.AWAITING_APPROVAL
        assert "approval_granted" not in result
        assert result["__interrupt__"][0].value == {"action": "approve_onboarding"}
        generate.assert_not_called()
        ingest.assert_not_called()

    with open_onboarding_graph(database) as graph:
        snapshot = graph.get_state(CONFIG)
        assert snapshot.next == ("human_approval",)
        assert snapshot.interrupts
        result = graph.invoke(Command(resume={"approved": True}), CONFIG)
        assert result["status"] is WorkflowStatus.COMPLETED
        assert result["approval_granted"] is True
        assert result["risk_score"] == 90
        assert result["risk_reasons"] == ["Synthetic high-risk scenario"]
        assert not graph.get_state(CONFIG).interrupts

    verify.assert_called_once_with(email)
    assess.assert_called_once_with(email)
    generate.assert_called_once_with("high")
    ingest.assert_called_once_with(WORKFLOW_ID, result["generated_document"], ANY)


def test_invalid_direct_resume_cannot_reach_sensitive_services(
    onboarding_graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    generate = Mock()
    ingest = Mock()
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)
    onboarding_graph.invoke(
        {"workflow_id": WORKFLOW_ID, "customer_email": "high-risk@example.test"}, CONFIG
    )

    with pytest.raises(ValueError):
        onboarding_graph.invoke(Command(resume={"approved": "true"}), CONFIG)

    generate.assert_not_called()
    ingest.assert_not_called()


@pytest.mark.parametrize(
    ("route", "status", "score", "message"),
    [
        (after_risk, WorkflowStatus.IN_PROGRESS, 10, "Unexpected approval before human review"),
        (after_approval, WorkflowStatus.IN_PROGRESS, 10, "No approval decision was recorded"),
        (human_approval, WorkflowStatus.AWAITING_APPROVAL, 10, "ineligible for approval"),
    ],
)
def test_invalid_approval_routing_cannot_reach_sensitive_steps(
    route, status, score, message
) -> None:
    state = OnboardingState(
        workflow_id=WORKFLOW_ID,
        customer_email=CUSTOMER_EMAIL,
        status=status,
        identity_verified=True,
        risk_score=score,
    )
    if route is after_risk:
        state["approval_granted"] = True
    with pytest.raises(ValueError, match=message):
        route(state)


def test_direct_graph_context_disables_ambient_langsmith_tracing(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    monkeypatch.delenv("LANGCHAIN_API_KEY", raising=False)
    verifier = services.mock_verify_identity

    def check_context(email):
        assert get_tracing_context()["enabled"] is False
        return verifier(email)

    monkeypatch.setattr(services, "mock_verify_identity", check_context)
    with open_onboarding_graph(tmp_path / "direct.sqlite3") as graph:
        result = graph.invoke(
            {"workflow_id": WORKFLOW_ID, "customer_email": CUSTOMER_EMAIL}, CONFIG
        )
    assert result["status"] is WorkflowStatus.COMPLETED
