import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import structlog
from celery import Celery, Task

from atlasrag.bootstrap.core.config import get_settings
from atlasrag.contracts.embedding import EmbeddingProvider, EmbeddingUnitOfWork
from atlasrag.contracts.types.embedding import EmbeddingModelIdentity, EmbeddingModelState
from atlasrag.modules.embedding.config import CONFIGURATION_KEY, DEFAULT_EMBEDDING_RUN_CONFIG
from atlasrag.modules.embedding.repositories import make_embedding_unit_of_work_factory
from atlasrag.modules.embedding.services.embedding_lifecycle import (
    EmbeddingLifecycleService,
)
from atlasrag.modules.embedding.services.embedding_start import EmbeddingStartService
from atlasrag.modules.embedding.services.model_registry import (
    EmbeddingModelRegistryService,
)
from atlasrag.modules.embedding.services.recovery import EmbeddingRecoveryService
from atlasrag.modules.embedding.workers.default_processor import (
    DefaultEmbeddingProcessor,
    ProviderFactory,
)
from atlasrag.modules.embedding.workers.heartbeat import EmbeddingLeaseHeartbeat
from atlasrag.modules.embedding.workers.job_handler import EmbeddingJobHandler
from atlasrag.modules.ingestion.repositories import EmbeddableChunkRepository
from atlasrag.platform.ai.embeddings import create_embedding_provider
from atlasrag.platform.jobs.celery_app import celery_app
from atlasrag.platform.jobs.constants import (
    PROCESS_EMBEDDING_TASK,
    RECOVER_EMBEDDING_TASK,
    START_EMBEDDING_TASK,
)
from atlasrag.platform.jobs.embedding_dispatcher import CeleryEmbeddingRunDispatcher
from atlasrag.platform.jobs.worker_runtime import get_worker_async_runtime

logger = structlog.get_logger(__name__)


@celery_app.task(
    name=PROCESS_EMBEDDING_TASK,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
)
def process_embedding_run(self: Task, embedding_run_id: str) -> None:
    run_id = uuid.UUID(embedding_run_id)
    configuration = self.app.conf
    runtime = get_worker_async_runtime()
    runtime.initialize(
        database_url=configuration.atlas_database_url,
        database_echo=configuration.atlas_database_echo,
    )

    settings = get_settings()
    lifecycle = EmbeddingLifecycleService(
        make_embedding_unit_of_work_factory(
            runtime.session_factory,
            chunk_source_factory=EmbeddableChunkRepository,
        ),
        dispatcher=CeleryEmbeddingRunDispatcher(self.app),
        lease_duration=timedelta(seconds=configuration.atlas_embedding_lease_seconds),
        max_attempts=configuration.atlas_embedding_max_attempts,
        clock=lambda: datetime.now(UTC),
    )

    def provider_factory(model: EmbeddingModelState) -> EmbeddingProvider:
        return create_embedding_provider(settings, provider=model.provider)

    runtime.run(
        _handle_run(
            run_id=run_id,
            lifecycle=lifecycle,
            provider_factory=provider_factory,
            heartbeat_seconds=configuration.atlas_embedding_heartbeat_seconds,
        )
    )
    logger.info("embedding_run_processed", embedding_run_id=embedding_run_id)


async def _handle_run(
    *,
    run_id: uuid.UUID,
    lifecycle: EmbeddingLifecycleService,
    provider_factory: ProviderFactory,
    heartbeat_seconds: int,
) -> None:
    handler = EmbeddingJobHandler(
        lifecycle=lifecycle,
        processor=DefaultEmbeddingProcessor(
            lifecycle=lifecycle,
            provider_factory=provider_factory,
        ),
        heartbeat=EmbeddingLeaseHeartbeat(
            lifecycle,
            interval=timedelta(seconds=heartbeat_seconds),
        ),
    )
    await handler.handle(embedding_run_id=run_id)


@celery_app.task(
    name=START_EMBEDDING_TASK,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=10,
)
def start_embedding(self: Task, ingestion_item_id: str) -> None:
    item_id = uuid.UUID(ingestion_item_id)
    configuration = self.app.conf
    runtime = get_worker_async_runtime()
    runtime.initialize(
        database_url=configuration.atlas_database_url,
        database_echo=configuration.atlas_database_echo,
    )

    service = _make_start_service(
        app=self.app,
        uow_factory=make_embedding_unit_of_work_factory(
            runtime.session_factory,
            chunk_source_factory=EmbeddableChunkRepository,
        ),
    )
    run_id = runtime.run(_start_for_item(service=service, item_id=item_id))
    logger.info(
        "embedding_start_processed",
        ingestion_item_id=ingestion_item_id,
        embedding_run_id=str(run_id) if run_id is not None else None,
    )
    return None


def _make_start_service(
    *,
    app: Celery,
    uow_factory: Callable[[], EmbeddingUnitOfWork],
) -> EmbeddingStartService:
    settings = get_settings()
    run_config = replace(
        DEFAULT_EMBEDDING_RUN_CONFIG,
        batch_size=settings.EMBEDDING_BATCH_SIZE,
        max_batch_tokens=settings.EMBEDDING_MAX_BATCH_TOKENS,
        concurrency=settings.EMBEDDING_CONCURRENCY,
        max_provider_attempts=settings.EMBEDDING_MAX_PROVIDER_ATTEMPTS,
    )
    return EmbeddingStartService(
        uow_factory,
        registry=EmbeddingModelRegistryService(uow_factory),
        lifecycle=EmbeddingLifecycleService(
            uow_factory,
            dispatcher=CeleryEmbeddingRunDispatcher(app),
            lease_duration=timedelta(seconds=app.conf.atlas_embedding_lease_seconds),
            max_attempts=app.conf.atlas_embedding_max_attempts,
            clock=lambda: datetime.now(UTC),
        ),
        identity=EmbeddingModelIdentity(
            provider=settings.EMBEDDING_PROVIDER,
            model_name=settings.EMBEDDING_MODEL,
            model_revision=settings.EMBEDDING_MODEL_REVISION,
            dimension=settings.EMBEDDING_DIMENSION,
            distance_metric=settings.EMBEDDING_DISTANCE_METRIC,
            max_input_tokens=settings.EMBEDDING_MAX_INPUT_TOKENS,
        ),
        configuration={CONFIGURATION_KEY: run_config.as_mapping()},
    )


async def _start_for_item(
    *,
    service: EmbeddingStartService,
    item_id: uuid.UUID,
) -> uuid.UUID | None:
    return await service.start_for_item(ingestion_item_id=item_id)


@celery_app.task(
    name=RECOVER_EMBEDDING_TASK,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    ignore_result=True,
)
def recover_embeddings(self: Task) -> None:
    configuration = self.app.conf
    runtime = get_worker_async_runtime()
    runtime.initialize(
        database_url=configuration.atlas_database_url,
        database_echo=configuration.atlas_database_echo,
    )

    def clock() -> datetime:
        return datetime.now(UTC)

    uow_factory = make_embedding_unit_of_work_factory(
        runtime.session_factory,
        chunk_source_factory=EmbeddableChunkRepository,
    )
    dispatcher = CeleryEmbeddingRunDispatcher(self.app)
    lifecycle = EmbeddingLifecycleService(
        uow_factory,
        dispatcher=dispatcher,
        lease_duration=timedelta(seconds=configuration.atlas_embedding_lease_seconds),
        max_attempts=configuration.atlas_embedding_max_attempts,
        clock=clock,
    )
    report = runtime.run(
        EmbeddingRecoveryService(
            uow_factory=uow_factory,
            lifecycle=lifecycle,
            dispatcher=dispatcher,
            starter=_make_start_service(app=self.app, uow_factory=uow_factory),
            pending_age=timedelta(
                seconds=configuration.atlas_embedding_pending_recovery_age_seconds
            ),
            batch_size=configuration.atlas_embedding_recovery_batch_size,
            clock=clock,
        ).recover()
    )
    logger.info(
        "embedding_recovery_completed",
        redispatched_pending=report.redispatched_pending,
        redispatched_expired=report.redispatched_expired,
        failed_exhausted=report.failed_exhausted,
        dispatch_failures=report.dispatch_failures,
        started_missing=report.started_missing,
        start_failures=report.start_failures,
    )


__all__ = ["process_embedding_run", "recover_embeddings", "start_embedding"]
