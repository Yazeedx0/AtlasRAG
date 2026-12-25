import importlib

import pytest
from celery.apps.beat import Beat

from atlasrag.bootstrap.core.config import get_settings


def test_beat_entrypoint_starts_beat_with_embedding_recovery_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "ATLAS_DATABASE_URL",
        "postgresql+asyncpg://atlas:atlas@localhost:5432/atlasrag",
    )
    monkeypatch.setenv("ATLAS_INGESTION_LEASE_SECONDS", "120")
    monkeypatch.setenv("ATLAS_INGESTION_HEARTBEAT_SECONDS", "30")
    get_settings.cache_clear()
    started: list[Beat] = []
    monkeypatch.setattr(Beat, "run", lambda self: started.append(self))
    beat = importlib.import_module("apps.worker.beat")
    constants = importlib.import_module("atlasrag.platform.jobs.constants")

    beat.main()

    get_settings.cache_clear()
    assert len(started) == 1
    schedule = started[0].app.conf.beat_schedule["recover-embedding-runs"]
    assert schedule["task"] == constants.RECOVER_EMBEDDING_TASK
