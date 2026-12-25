import uuid
from collections.abc import Callable

from atlasrag.contracts.embedding import EmbeddingUnitOfWork
from atlasrag.contracts.types.embedding import EmbeddingModelIdentity

from .embedding_lifecycle import EmbeddingLifecycleService
from .model_registry import EmbeddingModelRegistryService


class EmbeddingStartService:
    def __init__(
        self,
        uow_factory: Callable[[], EmbeddingUnitOfWork],
        *,
        registry: EmbeddingModelRegistryService,
        lifecycle: EmbeddingLifecycleService,
        identity: EmbeddingModelIdentity,
        configuration: dict[str, object],
    ) -> None:
        self._uow_factory = uow_factory
        self._registry = registry
        self._lifecycle = lifecycle
        self._identity = identity
        self._configuration = configuration

    async def start_for_item(self, *, ingestion_item_id: uuid.UUID) -> uuid.UUID | None:
        model_id = await self._registry.register(identity=self._identity)
        async with self._uow_factory() as uow:
            existing = await uow.runs.find_latest_run(
                ingestion_item_id=ingestion_item_id,
                embedding_model_id=model_id,
            )
        if existing is not None:
            return None
        return await self._lifecycle.create_run(
            ingestion_item_id=ingestion_item_id,
            embedding_model_id=model_id,
            configuration=self._configuration,
        )


__all__ = ["EmbeddingStartService"]
