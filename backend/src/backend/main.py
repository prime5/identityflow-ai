import os
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock

from fastapi import FastAPI

from backend.api.onboarding import recover_interrupted_runs, router as onboarding_router
from backend.observability import Observability
from backend.workflows.checkpoints import open_onboarding_graph
from backend.workflows.documents import (
    ObservedDocumentGenerator,
    document_provider_config,
    open_document_generator,
)
from backend.workflows.storage import WorkflowStore


@asynccontextmanager
async def lifespan(app: FastAPI):
    database_path = Path(os.getenv("IDENTITYFLOW_DB_PATH", ".identityflow/checkpoints.sqlite3"))
    config = document_provider_config()
    with open_document_generator(config) as generator:
        observed = ObservedDocumentGenerator(generator, config, Observability.from_env())
        store = WorkflowStore(database_path)
        with open_onboarding_graph(database_path, store, generator=observed) as graph:
            recover_interrupted_runs(graph, store)
            app.state.onboarding_graph = graph
            app.state.workflow_store = store
            app.state.workflow_lock = Lock()
            yield


app = FastAPI(title="IdentityFlow AI", version="0.1.0", lifespan=lifespan)
app.include_router(onboarding_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "healthy", "service": "identityflow-ai"}
