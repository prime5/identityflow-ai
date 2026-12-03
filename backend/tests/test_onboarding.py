from pathlib import Path
from unittest.mock import ANY, Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from langsmith import get_tracing_context

from backend.main import app
from backend.models import CustomerRequest, WorkflowStatus
from backend.workflows import services
from backend.workflows.documents import FakeDocumentGenerator, OnboardingDocument

CUSTOMER = {"full_name": "Ada Lovelace", "email": "customer@example.test", "country": "GB"}


def test_create_onboarding_completes_low_risk_customer() -> None:
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)
        saved = client.get(f"/api/v1/onboarding/{response.json()['workflow_id']}")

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
        "document": body["document"],
    }
    document = OnboardingDocument.model_validate_json(body["document"])
    assert document.workflow_id == workflow_id
    assert document.identity_verified is True
    assert document.risk_score == 10
    assert document.approval_granted is None
    assert saved.status_code == 200
    assert saved.json() == body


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

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.onboarding_graph, "invoke", invoke)
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 500
    assert response.json() == {"detail": "Onboarding workflow failed"}
    invoke.assert_called_once()
    graph_input = invoke.call_args.args[0]
    assert graph_input["customer_email"] == CUSTOMER["email"]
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

    verify.assert_called_once_with(CUSTOMER["email"])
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
        {"status": WorkflowStatus.COMPLETED},
        {
            "status": WorkflowStatus.COMPLETED,
            "identity_verified": False,
            "risk_score": 90,
        },
        {"status": WorkflowStatus.COMPLETED, "risk_score": True},
        {"status": WorkflowStatus.COMPLETED, "risk_score": 101},
        {"status": WorkflowStatus.COMPLETED, "generated_document": ["invalid"]},
    ],
)
def test_create_onboarding_handles_malformed_graph_result(
    result: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.onboarding_graph, "invoke", Mock(return_value=result))
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 500
    assert response.json() == {"detail": "Onboarding workflow failed"}


def test_customer_request_trims_name_and_email() -> None:
    customer = CustomerRequest(
        full_name="  Ada Lovelace  ", email="  ada@example.test  ", country="GB"
    )

    assert customer.full_name == "Ada Lovelace"
    assert customer.email == "ada@example.test"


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


@pytest.mark.parametrize(("approved", "final_status"), [(True, "completed"), (False, "rejected")])
def test_approval_after_application_restart(
    approved: bool, final_status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    generate = Mock(wraps=FakeDocumentGenerator().generate)
    ingest = Mock(wraps=services.ingest_customer)
    monkeypatch.setattr(FakeDocumentGenerator, "generate", generate)
    monkeypatch.setattr(services, "ingest_customer", ingest)

    with TestClient(app) as client:
        initial = client.post(
            "/api/v1/onboarding",
            json={**CUSTOMER, "email": "high-risk@example.test", "approved": True},
        )
        assert initial.status_code == 200
        pending = initial.json()
        assert pending["status"] == "awaiting_approval"
        assert pending["document"] is None
    generate.assert_not_called()
    ingest.assert_not_called()
    url = f"/api/v1/onboarding/{pending['workflow_id']}"

    with TestClient(app) as client:
        assert client.get(url).json() == pending
        approval = client.post(f"{url}/approval", json={"approved": approved})
        assert approval.status_code == 200
        result = approval.json()
        assert result == {
            **pending,
            "status": final_status,
            "document": result["document"] if approved else None,
        }
        assert client.get(url).json() == result
        assert client.post(f"{url}/approval", json={"approved": True}).status_code == 409

    if approved:
        workflow_id = UUID(pending["workflow_id"])
        document = OnboardingDocument.model_validate_json(result["document"])
        assert document.workflow_id == workflow_id
        assert document.risk_score == 90
        assert document.approval_granted is True
        generate.assert_called_once_with("high")
        ingest.assert_called_once_with(workflow_id, result["document"], ANY)
    else:
        generate.assert_not_called()
        ingest.assert_not_called()


@pytest.mark.parametrize("email", ["customer@example.test", "unverified@example.test"])
def test_terminal_workflow_cannot_be_approved(email: str) -> None:
    with TestClient(app) as client:
        initial = client.post("/api/v1/onboarding", json={**CUSTOMER, "email": email})
        assert initial.status_code == 200
        url = f"/api/v1/onboarding/{initial.json()['workflow_id']}"
        assert client.post(f"{url}/approval", json={"approved": True}).status_code == 409
        assert client.get(url).json() == initial.json()


@pytest.mark.parametrize(
    "payload", [{}, {"approved": "true"}, {"approved": 1}, {"approved": True, "extra": 1}]
)
def test_approval_requires_an_explicit_boolean(payload: dict) -> None:
    with TestClient(app) as client:
        initial = client.post(
            "/api/v1/onboarding", json={**CUSTOMER, "email": "high-risk@example.test"}
        )
        assert initial.status_code == 200
        url = f"/api/v1/onboarding/{initial.json()['workflow_id']}"
        assert client.post(f"{url}/approval", json=payload).status_code == 422
        assert client.get(url).json() == initial.json()


def test_database_isolation_and_unknown_workflows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(app) as client:
        initial = client.post("/api/v1/onboarding", json=CUSTOMER)
        assert initial.status_code == 200
        url = f"/api/v1/onboarding/{initial.json()['workflow_id']}"
        assert client.get(url).status_code == 200

    monkeypatch.setenv("IDENTITYFLOW_DB_PATH", str(tmp_path / "second.sqlite3"))
    with TestClient(app) as client:
        assert client.get(url).status_code == 404
        assert client.post(f"{url}/approval", json={"approved": True}).status_code == 404


def test_approval_failure_is_private_and_cannot_be_resumed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    email = "high-risk@example.test"
    monkeypatch.setattr(FakeDocumentGenerator, "generate", Mock(side_effect=RuntimeError(email)))
    with TestClient(app) as client:
        initial = client.post("/api/v1/onboarding", json={**CUSTOMER, "email": email})
        assert initial.status_code == 200
        workflow_id = initial.json()["workflow_id"]
        url = f"/api/v1/onboarding/{workflow_id}"
        response = client.post(f"{url}/approval", json={"approved": True})

        assert response.status_code == 500
        assert response.json() == {"detail": "Onboarding workflow failed"}
        saved = client.get(url)
        assert saved.status_code == 200
        assert saved.json()["status"] == "failed"
        assert email not in saved.text
        assert client.post(f"{url}/approval", json={"approved": True}).status_code == 409

    assert caplog.messages == [f"Onboarding workflow {workflow_id} failed (RuntimeError)"]
    assert caplog.records[0].exc_info is None
    assert email not in caplog.text


def test_api_disables_external_tracing_even_when_enabled_in_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    verify_identity = services.mock_verify_identity

    def verify_without_tracing(email: str) -> bool:
        assert get_tracing_context()["enabled"] is False
        return verify_identity(email)

    monkeypatch.setattr(services, "mock_verify_identity", verify_without_tracing)
    with TestClient(app) as client:
        response = client.post("/api/v1/onboarding", json=CUSTOMER)

    assert response.status_code == 200
    assert response.json()["status"] == "completed"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("full_name", None),
        ("full_name", 42),
        ("full_name", "a" * 201),
        ("full_name", "synthetic\u0000private"),
        ("full_name", "synthetic\ud800private"),
        ("email", ["private@example.test"]),
        ("email", "a" * 242 + "@example.test"),
        ("email", "synthetic-private"),
        ("email", "synthetic@bad@example.test"),
        ("email", "synthetic\r\nprivate@example.test"),
        ("country", "synthetic-private"),
    ],
)
def test_invalid_customer_values_are_not_echoed(field, value, caplog) -> None:
    import json

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/onboarding",
            content=json.dumps({**CUSTOMER, field: value}, ensure_ascii=True),
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 422
    [issue] = response.json()["detail"]
    assert issue["loc"] == ["body", field]
    assert set(issue) == {"loc", "msg", "type"}
    assert "synthetic-private" not in response.text + caplog.text


def test_approval_validation_redacts_untrusted_field_names_and_values() -> None:
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/onboarding/0f241d95-3b3a-4086-a234-248f11f47d62/approval",
            json={"approved": True, "synthetic-private-field": "synthetic-private-value"},
        )
    assert response.status_code == 422
    assert "synthetic-private" not in response.text
    assert response.json()["detail"][0]["loc"] == ["body"]
