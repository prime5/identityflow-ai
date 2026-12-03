import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy
from langsmith import tracing_context

from backend.models import WorkflowStatus
from backend.workflows.documents import DocumentGenerator, FakeDocumentGenerator
from backend.workflows.onboarding import build_onboarding_graph
from backend.workflows.services import TransientServiceError
from backend.workflows.storage import WorkflowStore


class SafeCheckpointSerializer(JsonPlusSerializer):
    def dumps_typed(self, obj):
        # Task failures can contain service inputs. Preserve the error marker only.
        if isinstance(obj, BaseException):
            obj = "Workflow task failed"
        return super().dumps_typed(obj)


def service_retry_policy() -> RetryPolicy:
    initial = float(os.getenv("IDENTITYFLOW_RETRY_INITIAL_SECONDS", "0.1"))
    maximum = float(os.getenv("IDENTITYFLOW_RETRY_MAX_SECONDS", "0.5"))
    if not 0 <= initial <= maximum <= 10:
        raise ValueError("Retry intervals must satisfy 0 <= initial <= maximum <= 10")
    return RetryPolicy(
        initial_interval=initial,
        max_interval=maximum,
        max_attempts=3,
        jitter=os.getenv("IDENTITYFLOW_RETRY_JITTER", "true").lower() in ("true", "1"),
        retry_on=TransientServiceError,
    )


@contextmanager
def open_onboarding_graph(
    database_path: Path,
    store: WorkflowStore | None = None,
    *,
    generator: DocumentGenerator | None = None,
    risk_assessor: Callable[[str], tuple[int, list[str]]] | None = None,
    retry_policy: RetryPolicy | None = None,
) -> Iterator[CompiledStateGraph]:
    store = store if store is not None else WorkflowStore(database_path)
    generator = generator if generator is not None else FakeDocumentGenerator()
    serializer = SafeCheckpointSerializer(
        allowed_msgpack_modules=[(WorkflowStatus.__module__, WorkflowStatus.__name__)],
    )
    with (
        closing(sqlite3.connect(database_path, check_same_thread=False)) as connection,
        tracing_context(enabled=False, parent=False),
    ):
        checkpointer = SqliteSaver(connection, serde=serializer)
        checkpointer.setup()
        yield build_onboarding_graph(
            checkpointer, store, retry_policy or service_retry_policy(), generator, risk_assessor
        )
