from atlasrag.contracts.types.jobs import JobType
from atlasrag.platform.jobs.celery_app import create_celery_app
from atlasrag.platform.jobs.config import TASK_BY_JOB_TYPE
from atlasrag.platform.jobs.constants import (
    EMBEDDING_QUEUE,
    INGESTION_QUEUE,
    MAINTENANCE_QUEUE,
    PROCESS_EMBEDDING_TASK,
    PROCESS_INGESTION_TASK,
    PUBLISH_OUTBOX_TASK,
    RECOVER_EMBEDDING_TASK,
    START_EMBEDDING_TASK,
)
from atlasrag.platform.jobs.tasks.embedding import start_embedding


def test_celery_app_routes_stable_tasks_to_their_configured_queues() -> None:
    app = create_celery_app(
        broker_url="redis://localhost:6379/0",
        database_url="postgresql+asyncpg://atlas:atlas@localhost:5432/atlasrag",
        database_echo=False,
        outbox_publish_batch_size=100,
        outbox_publish_lease_seconds=60,
    )

    assert app.conf.task_ignore_result is True
    assert app.conf.task_acks_late is True
    assert app.conf.task_reject_on_worker_lost is True
    assert app.conf.worker_prefetch_multiplier == 1
    assert app.conf.task_routes == {
        PROCESS_INGESTION_TASK: {"queue": INGESTION_QUEUE},
        PROCESS_EMBEDDING_TASK: {"queue": EMBEDDING_QUEUE},
        START_EMBEDDING_TASK: {"queue": EMBEDDING_QUEUE},
        PUBLISH_OUTBOX_TASK: {"queue": MAINTENANCE_QUEUE},
        RECOVER_EMBEDDING_TASK: {"queue": MAINTENANCE_QUEUE},
        "atlasrag.maintenance.*": {"queue": MAINTENANCE_QUEUE},
    }
    assert app.conf.beat_schedule["publish-outbox"] == {
        "task": PUBLISH_OUTBOX_TASK,
        "schedule": 5,
        "options": {"expires": 60},
    }
    assert TASK_BY_JOB_TYPE[JobType.EMBED_INGESTION_ITEM.value] == START_EMBEDDING_TASK
    assert start_embedding.autoretry_for == (Exception,)
    assert start_embedding.retry_backoff is True
    assert start_embedding.retry_backoff_max == 600
    assert start_embedding.max_retries == 10
