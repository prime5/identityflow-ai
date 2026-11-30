from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_checkpoint_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IDENTITYFLOW_DB_PATH", str(tmp_path / "api.sqlite3"))
    monkeypatch.setenv("IDENTITYFLOW_RETRY_INITIAL_SECONDS", "0")
    monkeypatch.setenv("IDENTITYFLOW_RETRY_MAX_SECONDS", "0")
    monkeypatch.setenv("IDENTITYFLOW_RETRY_JITTER", "false")
