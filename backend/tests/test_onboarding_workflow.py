from typing import cast
from unittest.mock import Mock
from uuid import UUID

import pytest
from langgraph.graph import END

from backend.models import CustomerRequest, WorkflowStatus
from backend.workflows import services
from backend.workflows.onboarding import (
    OnboardingInput,
    OnboardingState,
    after_identity,
    after_risk,
    generate_document,
    ingest_customer,
    onboarding_graph,
)

WORKFLOW_ID = UUID("12345678-1234-4234-8234-123456789abc")
CUSTOMER = CustomerRequest(
    full_name="Test Customer", email="customer@example.test", country="GB"
)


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
) -> None:
    customer = CustomerRequest(full_name="Test Customer", email=email, country="GB")
    inputs: OnboardingInput = {"workflow_id": WORKFLOW_ID, "customer": customer}

    generate = Mock(wraps=services.mock_generate_document)
    ingest = Mock(wraps=services.mock_ingest_customer)
    monkeypatch.setattr(services, "mock_generate_document", generate)
    monkeypatch.setattr(services, "mock_ingest_customer", ingest)

    events = list(onboarding_graph.stream(inputs, stream_mode=["updates", "values"]))
    executed_nodes = [node for mode, event in events if mode == "updates" for node in event]
    final_state = [event for mode, event in events if mode == "values"][-1]

    assert executed_nodes == expected_nodes
    assert final_state["workflow_id"] == WORKFLOW_ID
    assert final_state["customer"] == customer
    assert final_state["identity_verified"] is (status != WorkflowStatus.REJECTED)
    assert final_state["status"] == status
    if risk_score is None:
        assert "risk_score" not in final_state
        assert "risk_reasons" not in final_state
    else:
        assert final_state["risk_score"] == risk_score
        assert final_state["risk_reasons"] == risk_reasons
    if status == WorkflowStatus.COMPLETED:
        assert final_state["generated_document"] == (
            f"Mock onboarding document for workflow {WORKFLOW_ID}"
        )
        generate.assert_called_once_with(WORKFLOW_ID)
        ingest.assert_called_once_with(customer, final_state["generated_document"])
    else:
        assert "generated_document" not in final_state
        generate.assert_not_called()
        ingest.assert_not_called()


@pytest.mark.parametrize(
    ("score", "status"),
    [(69, WorkflowStatus.COMPLETED), (70, WorkflowStatus.AWAITING_APPROVAL)],
)
def test_risk_threshold_routing(
    score: int, status: WorkflowStatus, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(services, "mock_assess_risk", Mock(return_value=(score, [])))

    result = onboarding_graph.invoke({"workflow_id": WORKFLOW_ID, "customer": CUSTOMER})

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
    state = {"workflow_id": WORKFLOW_ID, "customer": CUSTOMER, "status": status}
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
        "customer": CUSTOMER,
        "identity_verified": True,
        "status": WorkflowStatus.IN_PROGRESS,
        "generated_document": "Mock document",
        **overrides,
    }
    generate = Mock()
    ingest = Mock()
    monkeypatch.setattr(services, "mock_generate_document", generate)
    monkeypatch.setattr(services, "mock_ingest_customer", ingest)

    for step in (after_risk, generate_document, ingest_customer):
        with pytest.raises(ValueError):
            step(cast(OnboardingState, state))

    generate.assert_not_called()
    ingest.assert_not_called()


def test_awaiting_approval_ends_but_cannot_run_sensitive_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = OnboardingState(
        workflow_id=WORKFLOW_ID,
        customer=CUSTOMER,
        identity_verified=True,
        status=WorkflowStatus.AWAITING_APPROVAL,
        risk_score=100,
        generated_document="Mock document",
    )
    generate = Mock()
    ingest = Mock()
    monkeypatch.setattr(services, "mock_generate_document", generate)
    monkeypatch.setattr(services, "mock_ingest_customer", ingest)

    assert after_risk(state) == END
    for step in (generate_document, ingest_customer):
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
        "customer": CUSTOMER,
        "identity_verified": True,
        "status": WorkflowStatus.IN_PROGRESS,
        "risk_score": 0,
    }
    if document is not None:
        state["generated_document"] = document
    ingest = Mock()
    monkeypatch.setattr(services, "mock_ingest_customer", ingest)

    with pytest.raises(ValueError, match="requires a generated document"):
        ingest_customer(cast(OnboardingState, state))
    ingest.assert_not_called()
