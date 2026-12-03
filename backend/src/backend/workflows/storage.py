import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from backend.models import WorkflowStatus


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class IdempotencyConflict(ValueError):
    """An existing key is bound to a different payload."""


class WorkflowTransitionConflict(RuntimeError):
    """The workflow no longer has the status required by the transition."""


class WorkflowStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS onboarding_runs (
                    workflow_id TEXT PRIMARY KEY NOT NULL,
                    key_hash TEXT UNIQUE,
                    request_fingerprint TEXT,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS onboarding_ingestions (
                    workflow_id TEXT PRIMARY KEY NOT NULL,
                    document_fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS onboarding_audit (
                    id INTEGER PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT,
                    step TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    UNIQUE (workflow_id, event_type, step, attempt)
                );
            """)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    @staticmethod
    def _record(
        db: sqlite3.Connection,
        workflow_id: UUID,
        event: str,
        previous: WorkflowStatus | None,
        current: WorkflowStatus | None,
        step: str,
        attempt: int,
    ) -> None:
        db.execute(
            """INSERT INTO onboarding_audit
               (workflow_id, event_type, occurred_at, from_status, to_status, step, attempt)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (workflow_id, event_type, step, attempt) DO NOTHING""",
            (
                str(workflow_id),
                event,
                datetime.now(UTC).isoformat(),
                previous,
                current,
                step,
                attempt,
            ),
        )

    def record(
        self,
        workflow_id: UUID,
        event: str,
        previous: WorkflowStatus | None = None,
        current: WorkflowStatus | None = None,
        *,
        step: str = "",
        attempt: int = 0,
    ) -> None:
        with self.transaction() as db:
            self._record(db, workflow_id, event, previous, current, step, attempt)

    def reserve(
        self, workflow_id: UUID, key_hash: str | None, request_fingerprint: str | None
    ) -> tuple[UUID, WorkflowStatus, bool]:
        with self.transaction() as db:
            inserted = db.execute(
                """INSERT INTO onboarding_runs VALUES (?, ?, ?, ?)
                   ON CONFLICT (key_hash) DO NOTHING""",
                (str(workflow_id), key_hash, request_fingerprint, WorkflowStatus.IN_PROGRESS),
            ).rowcount
            if inserted:
                self._record(db, workflow_id, "created", None, WorkflowStatus.IN_PROGRESS, "", 0)
                return workflow_id, WorkflowStatus.IN_PROGRESS, True

            stored_id, stored_fingerprint, status = db.execute(
                """SELECT workflow_id, request_fingerprint, status
                   FROM onboarding_runs WHERE key_hash = ?""",
                (key_hash,),
            ).fetchone()
            if stored_fingerprint != request_fingerprint:
                raise IdempotencyConflict("Idempotency key is already in use")
            return UUID(stored_id), WorkflowStatus(status), False

    def status(self, workflow_id: UUID) -> WorkflowStatus | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT status FROM onboarding_runs WHERE workflow_id = ?", (str(workflow_id),)
            ).fetchone()
        return WorkflowStatus(row[0]) if row else None

    def recovery_candidates(self) -> list[tuple[UUID, WorkflowStatus]]:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT workflow_id, status FROM onboarding_runs WHERE status IN (?, ?, ?)",
                (WorkflowStatus.IN_PROGRESS, WorkflowStatus.OUTCOME_UNKNOWN, WorkflowStatus.FAILED),
            ).fetchall()
        return [(UUID(workflow_id), WorkflowStatus(status)) for workflow_id, status in rows]

    def transition(
        self, workflow_id: UUID, status: WorkflowStatus, *, expected: WorkflowStatus | None
    ) -> None:
        with self.transaction() as db:
            if expected is None:
                updated = db.execute(
                    """INSERT INTO onboarding_runs (workflow_id, status) VALUES (?, ?)
                       ON CONFLICT (workflow_id) DO NOTHING""",
                    (str(workflow_id), status),
                ).rowcount
            else:
                updated = db.execute(
                    """UPDATE onboarding_runs SET status = ?
                       WHERE workflow_id = ? AND status = ?""",
                    (status, str(workflow_id), expected),
                ).rowcount
            if updated != 1:
                raise WorkflowTransitionConflict("Workflow status changed")
            if status is expected:
                return
            event = {
                WorkflowStatus.AWAITING_APPROVAL: "awaiting_approval",
                WorkflowStatus.COMPLETED: "completed",
                WorkflowStatus.REJECTED: "rejected",
                WorkflowStatus.FAILED: "failed",
                WorkflowStatus.OUTCOME_UNKNOWN: "outcome_unknown",
            }.get(status)
            if event:
                self._record(db, workflow_id, event, expected, status, "", 0)

    def ingestion_fingerprint(self, workflow_id: UUID) -> str | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT document_fingerprint FROM onboarding_ingestions WHERE workflow_id = ?",
                (str(workflow_id),),
            ).fetchone()
        return row[0] if row else None

    def ingest(self, workflow_id: UUID, document: str) -> UUID:
        document_fingerprint = fingerprint(document)
        with self.transaction() as db:
            inserted = db.execute(
                """INSERT INTO onboarding_ingestions VALUES (?, ?)
                   ON CONFLICT (workflow_id) DO NOTHING""",
                (str(workflow_id), document_fingerprint),
            ).rowcount
            if inserted:
                self._record(
                    db,
                    workflow_id,
                    "ingested",
                    WorkflowStatus.IN_PROGRESS,
                    WorkflowStatus.IN_PROGRESS,
                    "",
                    0,
                )
            else:
                (stored_fingerprint,) = db.execute(
                    "SELECT document_fingerprint FROM onboarding_ingestions WHERE workflow_id = ?",
                    (str(workflow_id),),
                ).fetchone()
                if stored_fingerprint != document_fingerprint:
                    raise IdempotencyConflict("Ingestion payload conflicts with existing result")
        return workflow_id
