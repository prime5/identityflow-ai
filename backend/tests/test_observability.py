import json
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from backend import observability
from backend.evaluations.dataset import load_dataset
from backend.evaluations.runner import run_evaluation
from backend.main import app
from backend.observability import DocumentAttempt, Observability, ProviderConfig, TokenUsage
from backend.workflows.documents import FakeDocumentGenerator

CUSTOMER = {"full_name": "Synthetic Private Name", "email": "private@example.test", "country": "GB"}


def test_langsmith_disabled_by_default_even_if_generic_tracing_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IDENTITYFLOW_LANGSMITH_ENABLED")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    sender = Mock()
    monkeypatch.setattr(observability, "HTTPSConnection", sender)
    with TestClient(app) as client:
        assert client.post("/api/v1/onboarding", json=CUSTOMER).status_code == 200
    sender.assert_not_called()


def test_sanitized_trace_payload_has_no_raw_data_or_arbitrary_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = Mock()
    connection.getresponse.return_value.status = 201
    factory = Mock(return_value=connection)
    monkeypatch.setattr(observability, "HTTPSConnection", factory)
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("IDENTITYFLOW_LANGSMITH_ENABLED", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    report = run_evaluation(
        load_dataset(), FakeDocumentGenerator(), ProviderConfig("fake"), Observability.from_env()
    )
    assert report["passed_cases"] == 12
    assert (
        connection.request.call_count
        == report["total_cases"] + report["token_usage"]["total_attempts"]
    )
    for call in connection.request.call_args_list:
        assert call.args == ("POST", "/runs")
        payload = json.loads(call.kwargs["body"])
        assert payload["inputs"] == {}
        assert payload["trace_id"] == payload["id"]
        UUID(payload["id"])
        assert set(payload["extra"]["metadata"]) == {
            "provider",
            "model",
            "prompt_version",
            "latency_ms",
        }
        assert "synthetic-langsmith-key" not in call.kwargs["body"]
        assert "@example.test" not in call.kwargs["body"]
    sink = Observability.from_env()
    sink.document_attempt(
        DocumentAttempt(
            ProviderConfig("openai", "secret@example.test"), "ok", 34.0, TokenUsage(1, 2, 3)
        )
    )
    payload = json.loads(connection.request.call_args.kwargs["body"])
    assert payload["extra"]["metadata"]["model"] is None
    assert payload["outputs"]["token_usage"]["total_tokens"] == 3


def test_trace_failures_never_retry_provider_or_duplicate_ingestion(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("IDENTITYFLOW_LANGSMITH_ENABLED", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "synthetic-langsmith-key")
    monkeypatch.setattr(
        Observability,
        "_send",
        Mock(side_effect=RuntimeError("private trace transport details@example.test")),
    )
    provider = Mock(wraps=FakeDocumentGenerator().generate)
    monkeypatch.setattr(FakeDocumentGenerator, "generate", provider)
    with TestClient(app) as client:
        headers = {"Idempotency-Key": "observability-failure"}
        result = client.post("/api/v1/onboarding", json=CUSTOMER, headers=headers)
        assert result.status_code == 200
        assert (
            client.post("/api/v1/onboarding", json=CUSTOMER, headers=headers).json()
            == result.json()
        )
        with app.state.workflow_store.transaction() as db:
            assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (1,)
            assert db.execute(
                "SELECT count(*) FROM onboarding_audit WHERE event_type = 'retry'"
            ).fetchone() == (0,)
    provider.assert_called_once()
    assert "Sanitized LangSmith trace could not be sent" in caplog.text
    assert "details@example.test" not in caplog.text
