import uuid

from atlasrag.contracts.types.embedding import EmbeddingModelIdentity

from .embedding_lifecycle import EmbeddingLifecycleService
from .model_registry import EmbeddingModelRegistryService


class EmbeddingStartService:
    def __init__(
        self,
        *,
        registry: EmbeddingModelRegistryService,
        lifecycle: EmbeddingLifecycleService,
        identity: EmbeddingModelIdentity,
        configuration: dict[str, object],
    ) -> None:
        self._registry = registry
        self._lifecycle = lifecycle
        self._identity = identity
        self._configuration = configuration

    async def start_for_item(self, *, ingestion_item_id: uuid.UUID) -> uuid.UUID | None:
        model_id = await self._registry.register(identity=self._identity)
        return await self._lifecycle.create_run_if_absent(
            ingestion_item_id=ingestion_item_id,
            embedding_model_id=model_id,
            configuration=self._configuration,
        )


__all__ = ["EmbeddingStartService"]
