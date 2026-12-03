import json
import logging
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI
from pydantic import ValidationError

from backend.evaluations.dataset import load_dataset
from backend.evaluations.runner import run_case
from backend.main import app
from backend.models import WorkflowStatus
from backend.observability import Observability, ProviderConfig
from backend.workflows import documents, services
from backend.workflows.documents import (
    DocumentDraft,
    FakeDocumentGenerator,
    OnboardingDocument,
    assemble_document,
)
from backend.workflows.onboarding import OnboardingState, ingest_customer
from backend.workflows.storage import WorkflowStore, fingerprint

URL = "/api/v1/onboarding"
CUSTOMER = {"full_name": "Synthetic Only", "email": "customer@example.test", "country": "GB"}
DRAFT = {
    "summary": "This document summarizes the synthetic onboarding workflow.",
    "next_steps": ["Keep the workflow ID for future reference."],
}


def sdk_response(
    *,
    text: str | None = None,
    refusal: str | None = None,
    status: str = "completed",
    usage: dict | None = None,
    error: dict | None = None,
) -> httpx2.Response:
    contents = []
    if text is not None:
        contents.append({"type": "output_text", "text": text, "annotations": []})
    if refusal is not None:
        contents.append({"type": "refusal", "refusal": refusal})
    return httpx2.Response(
        200,
        json={
            "id": "resp_offline",
            "object": "response",
            "created_at": 0,
            "model": "offline-model",
            "status": status,
            "usage": usage,
            "error": error,
            "output": [
                {
                    "id": "msg_offline",
                    "type": "message",
                    "role": "assistant",
                    "status": status,
                    "content": contents,
                }
            ]
            if contents
            else [],
        },
    )


@pytest.fixture
def select_openai(monkeypatch: pytest.MonkeyPatch):
    def select(handler):
        monkeypatch.setenv("IDENTITYFLOW_DOCUMENT_PROVIDER", "openai")
        monkeypatch.setenv("IDENTITYFLOW_OPENAI_MODEL", "offline-model")
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-key")

        def client_factory(**kwargs):
            assert kwargs["max_retries"] == 0
            assert kwargs["timeout"] == 10.0
            transport = httpx2.MockTransport(handler)
            return OpenAI(**kwargs, http_client=httpx2.Client(transport=transport))

        monkeypatch.setattr(documents, "OpenAI", client_factory)

    return select


@pytest.mark.parametrize("band", ["low", "high"])
def test_fake_produces_stable_structured_output(band) -> None:
    generator = FakeDocumentGenerator()
    assert generator.generate(band) == FakeDocumentGenerator().generate(band)
    assert DocumentDraft.model_validate(generator.generate(band)).next_steps


@pytest.mark.parametrize(
    "overrides",
    [
        {"summary": " "},
        {"summary": "x" * 500},
        {"summary": "Human approval was granted and identity evidence was reviewed."},
        {"next_steps": []},
        {"next_steps": ["Keep the workflow ID for future reference."] * 2},
        {"next_steps": ["Keep the workflow ID for future reference."] * 4},
        {"identity_verified": False},
        {"approval_granted": True},
        {"risk_score": 0},
        {"workflow_id": "arbitrary"},
    ],
)
def test_draft_rejects_unbounded_invalid_and_authoritative_content(overrides) -> None:
    with pytest.raises(ValidationError):
        DocumentDraft.model_validate({**DRAFT, **overrides})


def test_provider_selected_without_credentials_fails_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDENTITYFLOW_DOCUMENT_PROVIDER", "openai")
    client_factory = Mock(side_effect=AssertionError("SDK must not be constructed"))
    monkeypatch.setattr(documents, "OpenAI", client_factory)
    with pytest.raises(ValueError, match="OPENAI_API_KEY is required"):
        with TestClient(app):
            pass
    client_factory.assert_not_called()


def test_real_provider_gets_only_allowlisted_data_after_approval(select_openai) -> None:
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert str(request.url) == "https://api.openai.com/v1/responses"
        assert request.headers["authorization"] == "Bearer synthetic-test-key"
        assert body["model"] == "offline-model"
        assert body["store"] is False
        assert body["tools"] == []
        assert body["max_output_tokens"] == 768
        assert "prompt v1" in body["instructions"]
        assert body["text"]["format"]["strict"] is True
        assert set(body["text"]["format"]["schema"]["properties"]) == {"summary", "next_steps"}
        return sdk_response(text=json.dumps(DRAFT))

    select_openai(handler)
    with TestClient(app) as client:
        rejected = client.post(URL, json={**CUSTOMER, "email": "unverified@example.test"})
        assert rejected.json()["status"] == "rejected"
        pending = client.post(URL, json={**CUSTOMER, "email": "high-risk@example.test"})
        assert pending.json()["status"] == "awaiting_approval"
        denied = client.post(URL, json={**CUSTOMER, "email": "high-risk@example.test"})
        assert (
            client.post(
                f"{URL}/{denied.json()['workflow_id']}/approval", json={"approved": False}
            ).json()["status"]
            == "rejected"
        )
        assert calls == []
        workflow_id = pending.json()["workflow_id"]
        response = client.post(f"{URL}/{workflow_id}/approval", json={"approved": True})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "completed"
        assert body["risk_score"] == 90
        document = OnboardingDocument.model_validate_json(body["document"])
        assert document.workflow_id == UUID(workflow_id)
        assert document.identity_verified is True
        assert document.risk_score == 90
        assert document.approval_granted is True
        assert document.next_steps == DRAFT["next_steps"]
        assert app.state.workflow_store.ingestion_fingerprint(UUID(workflow_id)) == fingerprint(
            body["document"]
        )

    assert len(calls) == 1
    assert json.loads(calls[0]["input"]) == {"risk_band": "high"}
    encoded = json.dumps(calls)
    for secret in (
        CUSTOMER["full_name"],
        CUSTOMER["email"],
        "high-risk@example.test",
        "synthetic-test-key",
        workflow_id,
        "Synthetic high-risk scenario",
    ):
        assert secret not in encoded


@pytest.mark.parametrize(
    "variant",
    ["refusal", "no-output", "incomplete", "malformed", "invalid-schema", "extra-fact"],
)
def test_invalid_provider_output_blocks_ingestion_without_retry(
    variant,
    select_openai,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    marker = "private-response-marker@example.test"
    responses = {
        "refusal": lambda: sdk_response(refusal=marker),
        "no-output": lambda: sdk_response(),
        "incomplete": lambda: sdk_response(status="incomplete"),
        "malformed": lambda: sdk_response(text=f"not JSON {marker}"),
        "invalid-schema": lambda: sdk_response(text=json.dumps({**DRAFT, "summary": marker})),
        "extra-fact": lambda: sdk_response(text=json.dumps({**DRAFT, "approval_granted": True})),
    }
    handler = Mock(side_effect=lambda _: responses[variant]())
    ingest = Mock()
    monkeypatch.setattr(services, "ingest_customer", ingest)
    select_openai(handler)

    with TestClient(app) as client:
        response = client.post(URL, json=CUSTOMER)
        assert response.status_code == 500
        workflow_id = response.headers["X-Workflow-ID"]
        assert client.get(f"{URL}/{workflow_id}").json()["status"] == "failed"
    handler.assert_called_once()
    ingest.assert_not_called()
    assert marker not in caplog.text
    assert marker not in response.text


@pytest.mark.parametrize(
    ("failure", "successful_retry", "attempts"),
    [
        ("timeout", True, 2),
        ("rate", True, 2),
        ("server", False, 3),
        ("failed-response", True, 2),
        ("auth", False, 1),
        ("quota", False, 1),
        ("configuration", False, 1),
    ],
)
def test_provider_failure_classification_uses_only_graph_retries(
    failure,
    successful_retry,
    attempts,
    select_openai,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    attempts_made = 0
    secret = "private-provider-error@example.test"

    def handler(request):
        nonlocal attempts_made
        attempts_made += 1
        if successful_retry and attempts_made == 2:
            return sdk_response(text=json.dumps(DRAFT))
        if failure == "timeout":
            raise httpx2.ReadTimeout(secret, request=request)
        if failure == "failed-response":
            return sdk_response(status="failed", error={"message": secret, "code": "server_error"})
        status, code = {
            "rate": (429, "rate_limit_exceeded"),
            "server": (503, "server_error"),
            "auth": (401, "invalid_api_key"),
            "quota": (429, "insufficient_quota"),
            "configuration": (404, "model_not_found"),
        }[failure]
        return httpx2.Response(status, json={"error": {"message": secret, "code": code}})

    select_openai(handler)
    with TestClient(app) as client:
        response = client.post(URL, json=CUSTOMER)
        assert response.status_code == (200 if successful_retry else 500)
        if successful_retry:
            workflow_id = response.json()["workflow_id"]
            assert response.json()["status"] == "completed"
        else:
            assert response.json() == {"detail": "Onboarding workflow failed"}
            workflow_id = response.headers["X-Workflow-ID"]
            assert client.get(f"{URL}/{workflow_id}").json()["status"] == "failed"
        receipt = app.state.workflow_store.ingestion_fingerprint(UUID(workflow_id))
        assert (receipt is not None) == successful_retry
    assert attempts_made == attempts
    assert secret not in caplog.text
    assert secret not in response.text


def test_ingestion_rejects_even_valid_documents_with_different_facts(tmp_path: Path) -> None:
    workflow_id = uuid4()
    store = WorkflowStore(tmp_path / "documents.sqlite3")
    document = assemble_document(workflow_id, 9, None, DocumentDraft.model_validate(DRAFT))
    state = OnboardingState(
        workflow_id=workflow_id,
        customer_email=CUSTOMER["email"],
        identity_verified=True,
        risk_score=10,
        status=WorkflowStatus.IN_PROGRESS,
        generated_document=document.model_dump_json(),
    )
    with pytest.raises(ValueError, match="does not match authorized workflow facts"):
        ingest_customer(state, store=store)
    assert store.ingestion_fingerprint(workflow_id) is None


def test_startup_preserves_legacy_document_and_receipt() -> None:
    workflow_id = uuid4()
    legacy_document = f"Mock onboarding document for workflow {workflow_id}"
    with TestClient(app):
        store = app.state.workflow_store
        store.reserve(workflow_id, None, None)
        store.ingest(workflow_id, legacy_document)
        app.state.onboarding_graph.update_state(
            {"configurable": {"thread_id": str(workflow_id)}},
            {
                "workflow_id": workflow_id,
                "customer_email": CUSTOMER["email"],
                "identity_verified": True,
                "risk_score": 10,
                "risk_reasons": [],
                "status": WorkflowStatus.COMPLETED,
                "generated_document": legacy_document,
            },
            as_node="ingest_customer",
        )
    with TestClient(app) as client:
        response = client.get(f"{URL}/{workflow_id}")
        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        assert response.json()["document"] == legacy_document
        assert app.state.workflow_store.ingestion_fingerprint(workflow_id) == fingerprint(
            legacy_document
        )


def test_eval_report_sources_token_counts_from_sdk_response(select_openai) -> None:
    usage = {
        "input_tokens": 42,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 17,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 59,
    }
    select_openai(lambda _: sdk_response(text=json.dumps(DRAFT), usage=usage))
    config = ProviderConfig("openai", "offline-model")
    with documents.open_document_generator(config) as generator:
        case = run_case(load_dataset().normal_cases[0], generator, config, Observability())
    assert case.result == "passed"
    assert case.as_report()["token_usage"] == {
        "availability": "complete",
        "attempts_with_usage": 1,
        "total_attempts": 1,
        "reported_totals": {"input_tokens": 42, "output_tokens": 17, "total_tokens": 59},
    }
