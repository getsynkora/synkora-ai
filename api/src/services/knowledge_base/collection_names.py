"""
The vector collection (Qdrant collection or Pinecone index) a knowledge base reads and writes.

A knowledge base may name its own collection. On a vector database shared by many tenants, a chosen name must never
reach another knowledge base's vectors: a name in the default form of another knowledge base (kb-7, kb_7) falls back
to this knowledge base's own default, and names already used by another knowledge base are refused when saved
(see controllers/knowledge_bases.py).
"""

import re
from typing import Any

_DEFAULT_FORM = re.compile(r"^kb[-_](\d+)$")


def configured_collection_name(vector_db_config: dict[str, Any] | None) -> str | None:
    config = vector_db_config or {}
    name = config.get("index_name") or config.get("collection_name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def names_other_kb(name: str, kb_id: int | None) -> bool:
    """True when ``name`` is the default collection name of a knowledge base other than ``kb_id``."""
    match = _DEFAULT_FORM.match(name)
    return bool(match) and (kb_id is None or int(match.group(1)) != int(kb_id))


def kb_collection_name(kb: Any, default_separator: str = "-") -> str:
    """The collection for ``kb``: its configured name, or ``kb-{id}``."""
    default = f"kb{default_separator}{kb.id}"
    name = configured_collection_name(kb.vector_db_config)
    if not name or names_other_kb(name, kb.id):
        return default
    return name
