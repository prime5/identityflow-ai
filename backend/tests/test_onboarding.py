from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend.api.onboarding import onboarding_graph
from backend.main import app
from backend.models import CustomerRequest, WorkflowStatus
from backend.workflows import services

CUSTOMER = {"full_name": "Ada Lovelace", "email": "customer@example.test", "country": "GB"}


def test_create_onboarding_completes_low_risk_customer() -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 200
    body = response.json()
    workflow_id = UUID(body["workflow_id"])
    assert workflow_id.version == 4
    assert body == {
        "workflow_id": str(workflow_id),
        "status": "completed",
        "identity_verified": True,
        "risk_score": 10,
        "risk_reasons": [],
        "document": f"Mock onboarding document for workflow {workflow_id}",
    }


@pytest.mark.parametrize(
    ("email", "expected_results"),
    [
        (
            " \tUnverified@EXAMPLE.TEST  ",
            {
                "status": "rejected",
                "identity_verified": False,
                "risk_score": None,
                "risk_reasons": None,
                "document": None,
            },
        ),
        (
            "  HIGH-RISK@example.test\t ",
            {
                "status": "awaiting_approval",
                "identity_verified": True,
                "risk_score": 90,
                "risk_reasons": ["Synthetic high-risk scenario"],
                "document": None,
            },
        ),
    ],
)
def test_create_onboarding_returns_early_workflow_outcomes(
    email: str, expected_results: dict[str, object]
) -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json={**CUSTOMER, "email": email})

    assert response.status_code == 200
    body = response.json()
    workflow_id = UUID(body["workflow_id"])
    assert workflow_id.version == 4
    assert body == {"workflow_id": str(workflow_id), **expected_results}


def test_create_onboarding_handles_unexpected_workflow_exception(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    error = RuntimeError("internal workflow error")
    invoke = Mock(side_effect=error)
    monkeypatch.setattr(onboarding_graph, "invoke", invoke)

    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 500
    assert response.json() == {"detail": "Onboarding workflow failed"}
    invoke.assert_called_once()
    graph_input = invoke.call_args.args[0]
    assert graph_input["customer"] == CustomerRequest.model_validate(CUSTOMER)
    assert graph_input["workflow_id"].version == 4
    assert caplog.messages == [
        f"Onboarding workflow {graph_input['workflow_id']} failed (RuntimeError)"
    ]
    assert caplog.records[0].exc_info is None


def test_service_failure_does_not_expose_customer_data(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    verify = Mock(side_effect=RuntimeError(f"{CUSTOMER['full_name']} {CUSTOMER['email']}"))
    monkeypatch.setattr(services, "mock_verify_identity", verify)

    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    verify.assert_called_once_with(CustomerRequest.model_validate(CUSTOMER))
    assert response.status_code == 500
    assert response.json() == {"detail": "Onboarding workflow failed"}
    assert len(caplog.records) == 1
    record = caplog.records[0]
    workflow_id = UUID(str(record.args[0]))
    assert workflow_id.version == 4
    assert record.getMessage() == f"Onboarding workflow {workflow_id} failed (RuntimeError)"
    assert record.exc_info is None
    for value in (CUSTOMER["full_name"], CUSTOMER["email"]):
        assert value not in caplog.text
        assert value not in response.text


@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        {"status": "unknown"},
        {"status": WorkflowStatus.PENDING},
        {"status": WorkflowStatus.COMPLETED, "risk_score": True},
        {"status": WorkflowStatus.COMPLETED, "risk_score": 101},
        {"status": WorkflowStatus.COMPLETED, "generated_document": ["invalid"]},
    ],
)
def test_create_onboarding_handles_malformed_graph_result(
    result: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(onboarding_graph, "invoke", Mock(return_value=result))

    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 500
    assert response.json() == {"detail": "Onboarding workflow failed"}


def test_customer_request_trims_name_and_email() -> None:
    customer = CustomerRequest(full_name="  Ada Lovelace  ", email="  ada  ", country="GB")

    assert customer.full_name == "Ada Lovelace"
    assert customer.email == "ada"


@pytest.mark.parametrize("field", ["full_name", "email", "country"])
def test_create_onboarding_requires_customer_fields(field: str) -> None:
    payload = CUSTOMER.copy()
    del payload[field]

    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=payload)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("full_name", ""),
        ("full_name", " \t "),
        ("email", ""),
        ("email", " \t "),
        ("country", "gb"),
        ("country", "G"),
        ("country", "GBR"),
        ("country", "G1"),
        ("country", "GÉ"),
        ("country", " GB "),
    ],
)
def test_create_onboarding_rejects_invalid_customer_fields(field: str, value: str) -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json={**CUSTOMER, field: value})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
