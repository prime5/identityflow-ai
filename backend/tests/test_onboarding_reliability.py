import logging
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.graph.state import CompiledStateGraph

from backend.main import app
from backend.models import WorkflowStatus
from backend.workflows import services
from backend.workflows.storage import (
    IdempotencyConflict,
    WorkflowStore,
    WorkflowTransitionConflict,
    fingerprint,
)

URL = "/api/v1/onboarding"
CUSTOMER = {"full_name": "Synthetic Customer", "email": "customer@example.test", "country": "GB"}


def audit_rows(store: WorkflowStore, workflow_id: str) -> list[tuple]:
    with store.transaction() as db:
        return db.execute(
            """SELECT event_type, from_status, to_status, step, attempt, occurred_at
               FROM onboarding_audit WHERE workflow_id = ? ORDER BY id""",
            (workflow_id,),
        ).fetchall()


@pytest.mark.parametrize(
    ("failure", "attempts", "expected_status"),
    [
        (services.TransientServiceError("private service details"), 2, "completed"),
        (services.TransientServiceError("private service details"), 3, "failed"),
        (RuntimeError("private service details"), 1, "failed"),
        (PermissionError("private service details"), 1, "failed"),
    ],
)
def test_retry_classification_and_persisted_failure(
    failure: Exception,
    attempts: int,
    expected_status: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    assess = Mock(side_effect=[failure, (10, [])] if expected_status == "completed" else failure)
    monkeypatch.setattr(services, "mock_assess_risk", assess)

    with TestClient(app) as client:
        response = client.post(URL, json=CUSTOMER, headers={"Idempotency-Key": "retry-test"})
        assert assess.call_count == attempts
        store = app.state.workflow_store
        with store.transaction() as db:
            (workflow_id, status), = db.execute(
                "SELECT workflow_id, status FROM onboarding_runs"
            ).fetchall()
            ingestions = db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone()[0]
            checkpoint_writes = db.execute("SELECT value FROM writes").fetchall()
        assert status == expected_status
        events = audit_rows(store, workflow_id)
        assert [row[4] for row in events if row[0] == "retry"] == list(range(2, attempts + 1))
        assert events[-1][0] == expected_status
        assert ingestions == (1 if expected_status == "completed" else 0)
        assert response.status_code == (200 if expected_status == "completed" else 500)
        if expected_status == "failed":
            assert response.json() == {"detail": "Onboarding workflow failed"}
            assert response.headers["X-Workflow-ID"] == workflow_id

    with TestClient(app) as client:
        assert client.get(f"{URL}/{workflow_id}").json()["status"] == expected_status
        if expected_status == "failed":
            replay = client.post(URL, json=CUSTOMER, headers={"Idempotency-Key": "retry-test"})
            assert replay.status_code == 500
            assert replay.json() == response.json()
            assert replay.headers["X-Workflow-ID"] == workflow_id
            assert client.post(f"{URL}/{workflow_id}/approval", json={"approved": True}).status_code == 409
    assert assess.call_count == attempts
    assert "private service details" not in caplog.text
    assert "private service details" not in response.text
    assert b"private service details" not in repr(checkpoint_writes).encode()


def test_business_rejection_and_denial_are_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    verify = Mock(wraps=services.mock_verify_identity)
    assess = Mock(wraps=services.mock_assess_risk)
    ingest = Mock(wraps=services.ingest_customer)
    monkeypatch.setattr(services, "mock_verify_identity", verify)
    monkeypatch.setattr(services, "mock_assess_risk", assess)
    monkeypatch.setattr(services, "ingest_customer", ingest)

    with TestClient(app) as client:
        rejected = client.post(URL, json={**CUSTOMER, "email": "unverified@example.test"}).json()
        assert rejected["status"] == "rejected"
        waiting = client.post(URL, json={**CUSTOMER, "email": "high-risk@example.test"}).json()
        assert waiting["status"] == "awaiting_approval"
        denied = client.post(f"{URL}/{waiting['workflow_id']}/approval", json={"approved": False})
        assert denied.status_code == 200
        assert denied.json()["status"] == "rejected"
        store = app.state.workflow_store
        assert [row[0] for row in audit_rows(store, rejected["workflow_id"])] == [
            "created", "identity_outcome"
        ]
        assert [row[0] for row in audit_rows(store, waiting["workflow_id"])] == [
            "created", "identity_outcome", "risk_assessed", "awaiting_approval", "denied"
        ]
    assert verify.call_count == 2
    assess.assert_called_once_with("high-risk@example.test")
    ingest.assert_not_called()


def test_ingestion_is_deduplicated_after_lost_response_and_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest = services.ingest_customer
    effects = []

    def lose_first_response(workflow_id: UUID, document: str, store: WorkflowStore) -> UUID:
        receipt = ingest(workflow_id, document, store)
        effects.append(receipt)
        if len(effects) == 1:
            raise services.TransientServiceError("confirmation timed out")
        return receipt

    monkeypatch.setattr(services, "ingest_customer", lose_first_response)
    with TestClient(app) as client:
        response = client.post(URL, json=CUSTOMER)
        assert response.status_code == 200
    body = response.json()
    workflow_id = UUID(body["workflow_id"])
    assert effects == [workflow_id, workflow_id]

    with TestClient(app) as client:
        store = app.state.workflow_store
        assert ingest(workflow_id, body["document"], store) == workflow_id
        assert client.get(f"{URL}/{workflow_id}").json() == body
        with pytest.raises(IdempotencyConflict):
            ingest(workflow_id, "different payload", store)
        with store.transaction() as db:
            rows = db.execute("SELECT * FROM onboarding_ingestions").fetchall()
        assert rows == [(str(workflow_id), fingerprint(body["document"]))]
        names = [row[0] for row in audit_rows(store, str(workflow_id))]
        assert names == [
            "created", "identity_outcome", "risk_assessed", "ingested", "retry", "completed"
        ]


def test_concurrent_ingestion_uses_one_durable_receipt(tmp_path: Path) -> None:
    path = tmp_path / "ingestion.sqlite3"
    stores = [WorkflowStore(path), WorkflowStore(path)]
    workflow_id = uuid4()
    ready = Barrier(2, timeout=5)

    def ingest(store: WorkflowStore) -> UUID:
        ready.wait()
        return services.ingest_customer(workflow_id, "synthetic document", store)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(ingest, stores)) == [workflow_id, workflow_id]
    with stores[0].transaction() as db:
        assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (1,)
    assert [row[0] for row in audit_rows(stores[0], str(workflow_id))] == ["ingested"]


def test_concurrent_duplicate_requests_and_conflict_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_running = Event()
    release_first = Event()
    second_boundary: Queue[str] = Queue()
    verify_identity = services.mock_verify_identity

    def hold_first_execution(email: str) -> bool:
        first_running.set()
        assert release_first.wait(timeout=5)
        return verify_identity(email)

    verify = Mock(side_effect=hold_first_execution)
    monkeypatch.setattr(services, "mock_verify_identity", verify)
    headers = {"Idempotency-Key": "synthetic-client-key"}
    equivalent = {**CUSTOMER, "full_name": " Synthetic Customer ", "email": " CUSTOMER@EXAMPLE.TEST "}
    with TestClient(app) as client:
        lock = app.state.workflow_lock
        store = app.state.workflow_store
        reserve = store.reserve

        class ObservedLock:
            def __enter__(self):
                if first_running.is_set():
                    second_boundary.put("lock")
                lock.acquire()

            def __exit__(self, *_):
                lock.release()

        def observe_reserve(*args, **kwargs):
            if not release_first.is_set() and first_running.is_set():
                second_boundary.put("reserve")
            return reserve(*args, **kwargs)

        monkeypatch.setattr(app.state, "workflow_lock", ObservedLock())
        monkeypatch.setattr(store, "reserve", observe_reserve)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_request = pool.submit(client.post, URL, json=CUSTOMER, headers=headers)
            try:
                assert first_running.wait(timeout=5)
                second_request = pool.submit(client.post, URL, json=equivalent, headers=headers)
                assert second_boundary.get(timeout=5) == "lock"
            finally:
                release_first.set()
            first, second = first_request.result(timeout=5), second_request.result(timeout=5)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()
        with app.state.workflow_store.transaction() as db:
            rows = db.execute(
                "SELECT key_hash, request_fingerprint FROM onboarding_runs"
            ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == fingerprint(headers["Idempotency-Key"])
        assert all(len(value) == 64 for value in rows[0])

    with TestClient(app) as client:
        assert client.post(URL, json=equivalent, headers=headers).json() == first.json()
        conflict = client.post(URL, json={**CUSTOMER, "country": "US"}, headers=headers)
        assert conflict.status_code == 409
        assert conflict.json() == {"detail": "Idempotency key is already in use"}
    verify.assert_called_once()


def test_concurrent_approval_calls_ingestion_once_and_audit_is_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest = Mock(wraps=services.ingest_customer)
    monkeypatch.setattr(services, "ingest_customer", ingest)
    ready = Barrier(2, timeout=5)
    email = "high-risk@example.test"
    with TestClient(app) as client:
        initial = client.post(URL, json={**CUSTOMER, "email": email}).json()
        assert initial["status"] == "awaiting_approval"
        workflow_id = initial["workflow_id"]

        def approve(_):
            ready.wait()
            return client.post(f"{URL}/{workflow_id}/approval", json={"approved": True})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(approve, range(2)))
        assert sorted(response.status_code for response in responses) == [200, 409]
        body = next(response.json() for response in responses if response.status_code == 200)
        assert body["status"] == "completed"
        ingest.assert_called_once()
        store = app.state.workflow_store
        with store.transaction() as db:
            assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (1,)
        events = audit_rows(store, workflow_id)
        assert [row[0] for row in events] == [
            "created", "identity_outcome", "risk_assessed", "awaiting_approval",
            "approved", "ingested", "completed",
        ]
        assert events[2][1:3] == ("in_progress", "awaiting_approval")
        assert events[4][1:3] == ("awaiting_approval", "in_progress")
        assert all(row[-1].endswith("+00:00") for row in events)
        for sensitive_value in (CUSTOMER["full_name"], email, body["document"]):
            assert sensitive_value not in repr(events)


def test_restart_reconciles_a_finished_checkpoint_and_an_empty_reservation() -> None:
    absent = uuid4()
    completed = uuid4()
    with TestClient(app):
        store = app.state.workflow_store
        store.reserve(absent, None, None)
        store.reserve(completed, None, None)
        # Simulate a crash after the graph commits but before the API settles the run.
        result = app.state.onboarding_graph.invoke(
            {"workflow_id": completed, "customer_email": CUSTOMER["email"]},
            config={"configurable": {"thread_id": str(completed)}},
            durability="sync",
        )
        assert result["status"] is WorkflowStatus.COMPLETED

    with TestClient(app) as client:
        assert client.get(f"{URL}/{completed}").json()["status"] == "completed"
        failed = client.get(f"{URL}/{absent}")
        assert failed.status_code == 200
        assert failed.json()["status"] == "failed"
        assert client.post(f"{URL}/{absent}/approval", json={"approved": True}).status_code == 409


@pytest.mark.parametrize(
    ("email", "outcome"),
    [("customer@example.test", WorkflowStatus.COMPLETED),
     ("high-risk@example.test", WorkflowStatus.AWAITING_APPROVAL)],
)
def test_settlement_failure_reconciles_the_checkpoint_without_rerun(
    email: str, outcome: WorkflowStatus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest = Mock(wraps=services.ingest_customer)
    verify = Mock(wraps=services.mock_verify_identity)
    monkeypatch.setattr(services, "ingest_customer", ingest)
    monkeypatch.setattr(services, "mock_verify_identity", verify)
    headers = {"Idempotency-Key": "settlement-failure"}
    payload = {**CUSTOMER, "email": email}

    with TestClient(app) as client:
        store = app.state.workflow_store
        transition = store.transition
        fail_once = True

        def delay_settlement(workflow_id, status, *, expected):
            nonlocal fail_once
            if status is outcome and fail_once:
                fail_once = False
                raise RuntimeError("settlement unavailable")
            return transition(workflow_id, status, expected=expected)

        monkeypatch.setattr(store, "transition", delay_settlement)
        failed_request = client.post(URL, json=payload, headers=headers)
        assert failed_request.status_code == 500
        assert failed_request.json() == {"detail": "Onboarding workflow failed"}
        workflow_id = failed_request.headers["X-Workflow-ID"]
        assert store.status(UUID(workflow_id)) is outcome
        assert (store.ingestion_fingerprint(UUID(workflow_id)) is not None) is (
            outcome is WorkflowStatus.COMPLETED
        )

    with TestClient(app) as client:
        replay = client.post(URL, json=payload, headers=headers)
        assert replay.status_code == 200
        assert replay.json()["workflow_id"] == workflow_id
        assert replay.json()["status"] == outcome
        assert client.get(f"{URL}/{workflow_id}").json() == replay.json()
        if outcome is WorkflowStatus.AWAITING_APPROVAL:
            ingest.assert_not_called()
            approval = client.post(f"{URL}/{workflow_id}/approval", json={"approved": True})
            assert approval.status_code == 200
            assert approval.json()["status"] == "completed"
        with app.state.workflow_store.transaction() as db:
            assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (1,)
            assert db.execute("SELECT count(*) FROM onboarding_runs").fetchone() == (1,)
    ingest.assert_called_once()
    verify.assert_called_once()


def test_live_error_after_receipt_reports_unknown_on_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_ingest = services.ingest_customer

    def commit_then_fail(workflow_id, document, store):
        original_ingest(workflow_id, document, store)
        raise RuntimeError("post-commit confirmation failure")

    ingest = Mock(side_effect=commit_then_fail)
    monkeypatch.setattr(services, "ingest_customer", ingest)
    headers = {"Idempotency-Key": "post-commit-error"}
    with TestClient(app) as client:
        response = client.post(URL, json=CUSTOMER, headers=headers)
        assert response.status_code == 500
        workflow_id = response.headers["X-Workflow-ID"]
        assert client.get(f"{URL}/{workflow_id}").json()["status"] == "outcome_unknown"
        replay = client.post(URL, json=CUSTOMER, headers=headers)
        assert replay.status_code == 200
        assert replay.json()["status"] == "outcome_unknown"
        assert replay.json()["workflow_id"] == workflow_id
        with app.state.workflow_store.transaction() as db:
            assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (1,)
    ingest.assert_called_once()


@pytest.mark.parametrize("email", ["customer@example.test", "high-risk@example.test"])
def test_crash_after_receipt_before_checkpoint_preserves_unknown_outcome(
    email: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = {"Idempotency-Key": "unstable-checkpoint"}
    script = """
import os
import sys
from fastapi.testclient import TestClient
from backend.main import app
from backend.workflows import services

original_ingest = services.ingest_customer

def commit_then_exit(workflow_id, document, store):
    original_ingest(workflow_id, document, store)
    os._exit(79)

services.ingest_customer = commit_then_exit
email = sys.argv[1]
with TestClient(app) as client:
    response = client.post(
        "/api/v1/onboarding",
        json={"full_name": "Synthetic Customer", "email": email, "country": "GB"},
        headers={"Idempotency-Key": "unstable-checkpoint"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "awaiting_approval"
    workflow_id = response.json()["workflow_id"]
    client.post(f"/api/v1/onboarding/{workflow_id}/approval", json={"approved": True})
"""
    crashed = subprocess.run(
        [sys.executable, "-B", "-c", script, email],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert crashed.returncode == 79, crashed.stderr
    ingest = Mock(side_effect=AssertionError("Recovery must not replay service calls"))
    verify = Mock(side_effect=AssertionError("Recovery must not replay service calls"))
    monkeypatch.setattr(services, "ingest_customer", ingest)
    monkeypatch.setattr(services, "mock_verify_identity", verify)

    with TestClient(app) as client:
        store = app.state.workflow_store
        with store.transaction() as db:
            (workflow_id, status), = db.execute(
                "SELECT workflow_id, status FROM onboarding_runs"
            ).fetchall()
            assert status == "outcome_unknown"
            assert db.execute("SELECT workflow_id FROM onboarding_ingestions").fetchall() == [
                (workflow_id,)
            ]
        replay = client.post(URL, json={**CUSTOMER, "email": email}, headers=headers)
        assert replay.status_code == 200
        assert replay.json()["workflow_id"] == workflow_id
        assert replay.json()["status"] == "outcome_unknown"
        assert client.get(f"{URL}/{workflow_id}").json() == replay.json()
        assert client.post(f"{URL}/{workflow_id}/approval", json={"approved": True}).status_code == 409
        events = [row[0] for row in audit_rows(store, workflow_id)]
        assert events.count("ingested") == events.count("outcome_unknown") == 1
        assert "completed" not in events and "failed" not in events
    ingest.assert_not_called()
    verify.assert_not_called()


def test_unreadable_checkpoint_is_isolated_and_legacy_failure_is_repaired(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    with TestClient(app) as client:
        store = app.state.workflow_store
        completed = []
        for key in ("unreadable", "legacy-failure"):
            created = client.post(URL, json=CUSTOMER, headers={"Idempotency-Key": key})
            assert created.status_code == 200
            workflow_id = UUID(created.json()["workflow_id"])
            completed.append(workflow_id)
            # Reproduce the registry written by the previous failure handler.
            store.transition(workflow_id, WorkflowStatus.FAILED, expected=WorkflowStatus.COMPLETED)

    unreadable, readable = completed
    get_state = CompiledStateGraph.get_state

    def fail_one_snapshot(self, config, *args, **kwargs):
        if config["configurable"]["thread_id"] == str(unreadable):
            raise RuntimeError("secret synthetic checkpoint error")
        return get_state(self, config, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(CompiledStateGraph, "get_state", fail_one_snapshot)
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.get(f"{URL}/{unreadable}").json()["status"] == "outcome_unknown"
            assert client.get(f"{URL}/{readable}").json()["status"] == "completed"
    with TestClient(app) as client:
        assert client.get(f"{URL}/{unreadable}").json()["status"] == "completed"
        with app.state.workflow_store.transaction() as db:
            assert db.execute("SELECT count(*) FROM onboarding_ingestions").fetchone() == (2,)
    assert "secret synthetic checkpoint error" not in caplog.text
    assert str(unreadable) in caplog.text


def test_status_transition_rejects_stale_and_missing_rows(tmp_path: Path) -> None:
    store = WorkflowStore(tmp_path / "transitions.sqlite3")
    workflow_id = uuid4()
    with pytest.raises(WorkflowTransitionConflict):
        store.transition(workflow_id, WorkflowStatus.FAILED, expected=WorkflowStatus.IN_PROGRESS)
    assert store.status(workflow_id) is None
    store.reserve(workflow_id, None, None)
    store.transition(workflow_id, WorkflowStatus.COMPLETED, expected=WorkflowStatus.IN_PROGRESS)
    for expected in (None, WorkflowStatus.IN_PROGRESS):
        with pytest.raises(WorkflowTransitionConflict):
            store.transition(workflow_id, WorkflowStatus.FAILED, expected=expected)
    assert store.status(workflow_id) is WorkflowStatus.COMPLETED
    assert [row[0] for row in audit_rows(store, str(workflow_id))] == ["created", "completed"]


def test_failures_without_known_reservation_omit_correlation_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with TestClient(app) as client:
        store = app.state.workflow_store
        monkeypatch.setattr(store, "reserve", Mock(side_effect=RuntimeError("storage unavailable")))
        response = client.post(URL, json=CUSTOMER)
        assert response.status_code == 500
        assert "X-Workflow-ID" not in response.headers
        assert not store.recovery_candidates()

        monkeypatch.setattr(
            app.state.onboarding_graph, "get_state", Mock(side_effect=RuntimeError("checkpoint read"))
        )
        workflow_id = uuid4()
        response = client.get(f"{URL}/{workflow_id}")
        assert response.status_code == 500
        assert "X-Workflow-ID" not in response.headers


def test_openapi_describes_outcome_unknown() -> None:
    with TestClient(app) as client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert "outcome_unknown" in schema["components"]["schemas"]["WorkflowStatus"]["enum"]
    headers = schema["paths"][URL]["post"]["parameters"]
    assert any(header["name"] == "idempotency-key" and not header["required"] for header in headers)
