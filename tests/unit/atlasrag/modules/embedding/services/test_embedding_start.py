from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from atlasrag.modules.embedding.services import EmbeddingLifecycleService


@pytest.mark.parametrize("existing", [None, object()])
async def test_run_is_created_only_when_none_exists(existing: object | None) -> None:
    uow = AsyncMock()
    uow.__aenter__.return_value = uow
    uow.runs.find_latest_run.return_value = existing
    dispatcher = AsyncMock()
    lifecycle = EmbeddingLifecycleService(
        MagicMock(return_value=uow),
        dispatcher=dispatcher,
        lease_duration=timedelta(minutes=1),
        max_attempts=1,
        clock=lambda: datetime.now(UTC),
    )

    run_id = await lifecycle.create_run_if_absent(
        ingestion_item_id=uuid4(), embedding_model_id=uuid4(), configuration={}
    )

    assert (run_id is None) == (existing is not None)
    assert uow.runs.add_run.await_count == (0 if existing else 1)
    assert dispatcher.dispatch_embedding_run.await_count == (0 if existing else 1)
