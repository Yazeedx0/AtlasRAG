import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from celery.contrib.testing.worker import start_worker

from atlasrag.bootstrap.core.config import get_settings
from atlasrag.contracts.embedding import EmbeddingUnitOfWork
from atlasrag.contracts.types.jobs import ClaimedOutboxJob, JobType
from atlasrag.modules.embedding.repositories import (
    EmbeddingRunRepository,
    make_embedding_unit_of_work_factory,
)
from atlasrag.modules.embedding.services import EmbeddingRecoveryService, EmbeddingStartService
from atlasrag.modules.ingestion.repositories import EmbeddableChunkRepository
from atlasrag.platform.jobs.celery_app import create_celery_app
from atlasrag.platform.jobs.constants import PUBLISH_OUTBOX_TASK
from atlasrag.platform.jobs.repositories import OutboxRepository
from atlasrag.platform.jobs.tasks import embedding as embedding_task

from .conftest import (
    EmbeddingWorld,
    SeededItem,
    SeedItem,
    default_model_identity,
    embedding_run_configuration,
    make_chunk_draft,
    stored_embeddings,
    vectors_for,
)
from .test_embedding_celery_end_to_end import (
    RecordedProvider,
    redis_broker_url,
    wait_for_completion,
    worker_runtime,
)

pytestmark = pytest.mark.integration

__all__ = ["redis_broker_url", "worker_runtime"]


def make_uow_factory(world: EmbeddingWorld) -> Callable[[], EmbeddingUnitOfWork]:
    return make_embedding_unit_of_work_factory(
        world.session_factory, chunk_source_factory=EmbeddableChunkRepository
    )


def make_recovery(world: EmbeddingWorld) -> EmbeddingRecoveryService:
    return EmbeddingRecoveryService(
        uow_factory=make_uow_factory(world),
        lifecycle=world.embedding,
        dispatcher=world.dispatcher,
        starter=make_start_service(world),
        pending_age=timedelta(seconds=30),
        batch_size=10,
        clock=world.clock,
    )


def make_start_service(world: EmbeddingWorld) -> EmbeddingStartService:
    return EmbeddingStartService(
        registry=world.registry,
        lifecycle=world.embedding,
        identity=default_model_identity(),
        configuration=embedding_run_configuration(),
    )


async def embedding_jobs(world: EmbeddingWorld) -> list[ClaimedOutboxJob]:
    now = datetime.now(UTC) + timedelta(minutes=1)
    async with world.session_factory() as session:
        jobs = await OutboxRepository(session).claim_unpublished_batch(
            limit=100, now=now, lease_expires_at=now + timedelta(minutes=1)
        )
    return [job for job in jobs if job.job_type == JobType.EMBED_INGESTION_ITEM]


async def complete_item(
    world: EmbeddingWorld,
    item_id: UUID,
    *,
    attempt_number: int,
    chunk_count: int,
) -> bool:
    return await world.ingestion.replace_chunks_and_mark_completed(
        item_id=item_id,
        attempt_number=attempt_number,
        chunks=tuple(make_chunk_draft(index) for index in range(chunk_count)),
        observed_file_hash="a" * 64,
        execution_metadata={},
    )


async def finish_run(
    world: EmbeddingWorld, run_id: UUID, *, seeded: SeededItem, status: str
) -> None:
    if status == "pending":
        return None
    claim = await world.embedding.claim(run_id=run_id)
    if status == "failed":
        await world.embedding.mark_failed(
            run_id=run_id, attempt_number=claim.attempt_number, error_code="x"
        )
    if status == "completed":
        run = await world.embedding.find_run(run_id=run_id)
        await world.embedding.persist_vectors_and_mark_completed(
            run_id=run_id,
            attempt_number=claim.attempt_number,
            ingestion_item_id=seeded.ingestion_item_id,
            embedding_model_id=run.embedding_model_id,
            dimension=default_model_identity().dimension,
            expected_chunk_ids=seeded.chunk_ids,
            vectors=vectors_for(seeded.chunk_ids),
            execution_metadata={},
        )
    return None


async def test_completion_enqueues_exactly_one_embedding_job(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    seeded = await seed_realtime_completed_item()

    jobs = await embedding_jobs(realtime_embedding_world)

    assert [(job.aggregate_id, job.payload) for job in jobs] == [
        (seeded.ingestion_item_id, {"ingestion_item_id": str(seeded.ingestion_item_id)})
    ]


async def test_lost_lease_failure_and_empty_document_enqueue_nothing(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    seeded = await seed_realtime_completed_item(complete=False)
    item_id = seeded.ingestion_item_id
    await world.ingestion.claim(item_id=item_id)

    assert await complete_item(world, item_id, attempt_number=2, chunk_count=3) is False
    await world.ingestion.schedule_retry(item_id=item_id, attempt_number=1, error_code="x")
    claim = await world.ingestion.claim(item_id=item_id)
    await world.ingestion.mark_failed(
        item_id=item_id, attempt_number=claim.attempt_number, error_code="x"
    )
    await seed_realtime_completed_item(chunk_count=0)

    assert await embedding_jobs(world) == []


async def test_failed_enqueue_rolls_back_the_completion(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = realtime_embedding_world
    item_id = (await seed_realtime_completed_item(complete=False)).ingestion_item_id
    claim = await world.ingestion.claim(item_id=item_id)

    async def fail(self: OutboxRepository, **_: object) -> None:
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(OutboxRepository, "enqueue", fail)
    with pytest.raises(RuntimeError):
        await complete_item(
            world, item_id, attempt_number=claim.attempt_number, chunk_count=3
        )

    item = await world.ingestion.find_item(item_id=item_id)
    async with world.session_factory() as session:
        chunk_ids = await EmbeddableChunkRepository(session).list_chunk_ids(
            ingestion_item_id=item_id
        )
    assert item.status.value != "completed"
    assert chunk_ids == ()


@pytest.mark.parametrize("status", ["pending", "running", "completed", "failed"])
async def test_repeated_start_creates_no_second_run(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    status: str,
) -> None:
    world = realtime_embedding_world
    seeded = await seed_realtime_completed_item()
    service = make_start_service(world)
    run_id = await service.start_for_item(ingestion_item_id=seeded.ingestion_item_id)
    await finish_run(world, run_id, seeded=seeded, status=status)

    repeated = await service.start_for_item(ingestion_item_id=seeded.ingestion_item_id)

    assert (await world.embedding.find_run(run_id=run_id)).status.value == status
    assert repeated is None
    assert world.dispatcher.dispatched == [run_id]


@pytest.mark.parametrize("status", ["pending", "completed", "failed"])
async def test_overlapping_start_waits_and_creates_no_second_run(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    world = realtime_embedding_world
    seeded = await seed_realtime_completed_item()
    service = make_start_service(world)
    await world.registry.register(identity=default_model_identity())
    first_inside, release_first, first_finished = (asyncio.Event() for _ in range(3))
    add_run = EmbeddingRunRepository.add_run

    async def paused_add_run(self: EmbeddingRunRepository, **values: object) -> None:
        if not first_inside.is_set():
            first_inside.set()
            await release_first.wait()
        else:
            await first_finished.wait()
        await add_run(self, **values)

    monkeypatch.setattr(EmbeddingRunRepository, "add_run", paused_add_run)
    first = asyncio.create_task(
        service.start_for_item(ingestion_item_id=seeded.ingestion_item_id)
    )
    await first_inside.wait()
    second = asyncio.create_task(
        service.start_for_item(ingestion_item_id=seeded.ingestion_item_id)
    )
    await asyncio.sleep(0.5)
    release_first.set()
    run_id = await first
    await finish_run(world, run_id, seeded=seeded, status=status)
    first_finished.set()

    assert await second is None
    assert world.dispatcher.dispatched == [run_id]


@pytest.mark.parametrize("item_count", [1, 2])
async def test_concurrent_starts_end_with_one_run_per_item(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    item_count: int,
) -> None:
    world = realtime_embedding_world
    items = [(await seed_realtime_completed_item()).ingestion_item_id for _ in range(item_count)]
    service = make_start_service(world)
    calls: list[UUID] = items * (3 - item_count)

    first = await asyncio.gather(
        *(service.start_for_item(ingestion_item_id=item) for item in calls),
        return_exceptions=True,
    )
    retried = [await service.start_for_item(ingestion_item_id=item) for item in calls]

    run_ids = [result for result in first + retried if isinstance(result, UUID)]
    assert len(run_ids) == item_count
    assert world.dispatcher.dispatched == run_ids
    runs = [await world.embedding.find_run(run_id=run_id) for run_id in run_ids]
    assert {run.ingestion_item_id for run in runs} == set(items)
    assert len({run.embedding_model_id for run in runs}) == 1


async def test_completed_ingestion_is_published_and_embedded(
    identity_database,
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    redis_broker_url: str,
    worker_runtime: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _ = identity_database
    world = realtime_embedding_world
    dimension = get_settings().EMBEDDING_DIMENSION
    fake_provider = RecordedProvider(dimension=dimension)
    monkeypatch.setattr(
        embedding_task,
        "create_embedding_provider",
        lambda settings, **_: fake_provider,
    )
    app = create_celery_app(
        broker_url=redis_broker_url,
        database_url=engine.url.render_as_string(hide_password=False),
        database_echo=False,
        outbox_publish_batch_size=100,
        outbox_publish_lease_seconds=60,
    )
    app.loader.import_default_modules()
    seeded = await seed_realtime_completed_item()
    model_id = await world.registry.register(
        identity=default_model_identity(dimension=dimension)
    )
    app.send_task(PUBLISH_OUTBOX_TASK)

    with start_worker(
        app,
        pool="solo",
        queues=["atlasrag.maintenance", "atlasrag.embedding"],
        perform_ping_check=False,
    ):
        run_id = await wait_for_run(world, seeded.ingestion_item_id, model_id)
        await wait_for_completion(world, run_id)

    rows = await stored_embeddings(world, model_id)
    assert {row.chunk_id for row in rows} == set(seeded.chunk_ids)
    assert all(row.embedding_run_id == run_id for row in rows)


async def publish_jobs(world: EmbeddingWorld, *, age_seconds: int = 31) -> None:
    now = datetime.now(UTC)
    async with world.session_factory() as session:
        outbox = OutboxRepository(session)
        for job in await outbox.claim_unpublished_batch(
            limit=100, now=now, lease_expires_at=now + timedelta(minutes=1)
        ):
            await outbox.mark_published(
                job_id=job.id,
                attempt_number=job.attempt_number,
                published_at=now - timedelta(seconds=age_seconds),
            )
        await session.commit()


async def test_lost_start_message_is_recovered_to_exactly_one_run(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    seeded = await seed_realtime_completed_item()
    await publish_jobs(world)
    recovery = make_recovery(world)

    first = await recovery.recover()
    second = await recovery.recover()
    late = await make_start_service(world).start_for_item(
        ingestion_item_id=seeded.ingestion_item_id
    )

    assert (first.started_missing, second.started_missing, late) == (1, 0, None)
    assert len(world.dispatcher.dispatched) == 1


async def test_recovery_leaves_recent_unjobbed_and_failed_items_alone(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    failed = await seed_realtime_completed_item()
    run_id = await make_start_service(world).start_for_item(
        ingestion_item_id=failed.ingestion_item_id
    )
    claim = await world.embedding.claim(run_id=run_id)
    await world.embedding.mark_failed(
        run_id=run_id, attempt_number=claim.attempt_number, error_code="x"
    )
    other = await seed_realtime_completed_item()
    other_run_id = await world.embedding.create_run(
        ingestion_item_id=other.ingestion_item_id,
        embedding_model_id=await world.registry.register(
            identity=default_model_identity(model_revision="v0")
        ),
        configuration=embedding_run_configuration(),
    )
    await publish_jobs(world)
    await seed_realtime_completed_item(chunk_count=0)
    await seed_realtime_completed_item()
    await publish_jobs(world, age_seconds=0)
    await seed_realtime_completed_item()

    report = await make_recovery(world).recover()

    assert (report.started_missing, report.start_failures) == (0, 0)
    assert world.dispatcher.dispatched == [run_id, other_run_id]


async def test_job_marked_failed_is_recovered(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    await seed_realtime_completed_item()
    now = datetime.now(UTC)
    async with world.session_factory() as session:
        outbox = OutboxRepository(session)
        for job in await outbox.claim_unpublished_batch(
            limit=100, now=now, lease_expires_at=now + timedelta(minutes=1)
        ):
            await outbox.mark_failed(
                job_id=job.id,
                attempt_number=job.attempt_number,
                failed_at=now - timedelta(seconds=31),
                failure_code="unknown_job_type",
            )
        await session.commit()

    report = await make_recovery(world).recover()

    assert report.started_missing == 1
    assert len(world.dispatcher.dispatched) == 1


async def test_recovery_racing_a_start_message_ends_with_one_run(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    seeded = await seed_realtime_completed_item()
    await publish_jobs(world)
    await world.registry.register(identity=default_model_identity())

    await asyncio.gather(
        make_recovery(world).recover(),
        make_start_service(world).start_for_item(
            ingestion_item_id=seeded.ingestion_item_id
        ),
        return_exceptions=True,
    )

    assert len(world.dispatcher.dispatched) == 1


async def test_missing_items_are_limited_and_oldest_first(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
) -> None:
    world = realtime_embedding_world
    newer = await seed_realtime_completed_item()
    await publish_jobs(world, age_seconds=40)
    older = await seed_realtime_completed_item()
    await publish_jobs(world, age_seconds=90)

    async with make_uow_factory(world)() as uow:
        item_ids = [
            await uow.runs.find_items_without_run(published_before=world.clock(), limit=limit)
            for limit in (1, 10)
        ]

    assert item_ids == [
        (older.ingestion_item_id,),
        (older.ingestion_item_id, newer.ingestion_item_id),
    ]


async def test_one_failing_item_does_not_block_the_next(
    realtime_embedding_world: EmbeddingWorld,
    seed_realtime_completed_item: SeedItem,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = realtime_embedding_world
    broken = (await seed_realtime_completed_item()).ingestion_item_id
    await seed_realtime_completed_item()
    await publish_jobs(world)
    start = EmbeddingStartService.start_for_item

    async def fail_first(
        self: EmbeddingStartService, *, ingestion_item_id: UUID
    ) -> UUID | None:
        if ingestion_item_id == broken:
            raise RuntimeError("boom")
        return await start(self, ingestion_item_id=ingestion_item_id)

    monkeypatch.setattr(EmbeddingStartService, "start_for_item", fail_first)

    report = await make_recovery(world).recover()

    assert (report.started_missing, report.start_failures) == (1, 1)


async def wait_for_run(world: EmbeddingWorld, item_id: UUID, model_id: UUID) -> UUID:
    async with asyncio.timeout(30):
        while True:
            async with make_uow_factory(world)() as uow:
                run = await uow.runs.find_latest_run(
                    ingestion_item_id=item_id, embedding_model_id=model_id
                )
            if run is not None:
                return run.id
            await asyncio.sleep(0.25)
