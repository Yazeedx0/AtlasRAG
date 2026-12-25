from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from atlasrag.modules.embedding.services import EmbeddingStartService


@pytest.mark.parametrize("existing", [None, object()])
async def test_run_is_created_only_when_none_exists(existing: object | None) -> None:
    uow = MagicMock()
    uow.__aenter__.return_value = uow
    uow.runs.find_latest_run = AsyncMock(return_value=existing)
    registry = AsyncMock()
    lifecycle = AsyncMock()
    service = EmbeddingStartService(
        lambda: uow,
        registry=registry,
        lifecycle=lifecycle,
        identity=MagicMock(),
        configuration={},
    )

    run_id = await service.start_for_item(ingestion_item_id=uuid4())

    assert lifecycle.create_run.await_count == (0 if existing else 1)
    assert run_id == (None if existing else lifecycle.create_run.return_value)
