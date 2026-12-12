"""
Save-time checks for a tenant-supplied knowledge base ``vector_db_config``.

- A new knowledge base must name its own vector database (missing_vector_db_settings): there is no shared default.
- A tenant-chosen vector DB url/host must pass the same SSRF check the Qdrant provider applies at connect time.
- A configured collection/index name must not be another knowledge base's default name (kb-7, kb_7) nor a name
  another knowledge base already configured, so a tenant can never point at someone else's vectors.
"""

import asyncio
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.knowledge_base import KnowledgeBase, VectorDBProvider
from src.services.knowledge_base.collection_names import configured_collection_name, names_other_kb


class VectorDBConfigError(ValueError):
    """A vector_db_config rejected at save time; ``status_code`` is the HTTP status to answer with."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# Each knowledge base brings its own vector database; these are the settings it cannot do without.
_REQUIRED_VECTOR_DB_SETTINGS: dict[VectorDBProvider, tuple[tuple[str, ...], str]] = {
    VectorDBProvider.QDRANT: (("url", "host"), "a Qdrant URL"),
    VectorDBProvider.PINECONE: (("api_key",), "a Pinecone API key"),
}


def missing_vector_db_settings(provider: VectorDBProvider, config: dict | None) -> str | None:
    """Why a new knowledge base cannot be stored with this provider and config, or None when it can."""
    required = _REQUIRED_VECTOR_DB_SETTINGS.get(provider)
    if required is None:
        supported = ", ".join(p.value.title() for p in _REQUIRED_VECTOR_DB_SETTINGS)
        return f"{provider.value.title()} is not supported for knowledge bases yet. Use {supported}."
    keys, description = required
    config = config or {}
    if not any(str(config.get(key) or "").strip() for key in keys):
        return f"Enter {description} for this knowledge base."
    return None


def _target_fields(config: dict[str, Any] | None) -> tuple[Any, Any, Any]:
    config = config or {}
    return config.get("url"), config.get("host"), config.get("port")


def _check_target_sync(config: dict[str, Any]) -> None:
    from src.services.knowledge_base.providers.qdrant_provider import QdrantProvider

    try:
        QdrantProvider(config)._check_target()
    except ConnectionError as e:
        raise VectorDBConfigError(str(e)) from e
    except (TypeError, ValueError) as e:
        raise VectorDBConfigError(f"Invalid vector DB host/port: {e}") from e


async def validate_vector_db_config(
    db: AsyncSession,
    config: dict[str, Any] | None,
    kb_id: int | None = None,
    previous_config: dict[str, Any] | None = None,
) -> None:
    """
    Raise VectorDBConfigError if ``config`` may not be saved for knowledge base ``kb_id`` (None on create).

    On update, ``previous_config`` is the stored config: an unchanged destination or collection name is allowed.
    """
    config = config or {}
    is_update = kb_id is not None

    url, host, _ = _target_fields(config)
    if (url or host) and not (is_update and _target_fields(config) == _target_fields(previous_config)):
        await asyncio.to_thread(_check_target_sync, config)

    name = configured_collection_name(config)
    if not name:
        return
    if is_update and name == configured_collection_name(previous_config):
        return
    # On create the new id is unknown (kb_id None), so every kb-N / kb_N name belongs to another knowledge base.
    if names_other_kb(name, kb_id):
        raise VectorDBConfigError(f"Collection name '{name}' is reserved for another knowledge base")

    stmt = select(KnowledgeBase.id).where(
        or_(
            KnowledgeBase.vector_db_config["collection_name"].as_string() == name,
            KnowledgeBase.vector_db_config["index_name"].as_string() == name,
        )
    )
    if is_update:
        stmt = stmt.where(KnowledgeBase.id != kb_id)
    if (await db.execute(stmt.limit(1))).first() is not None:
        raise VectorDBConfigError(f"Collection name '{name}' is already used by another knowledge base", 409)
