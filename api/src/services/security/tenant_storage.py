"""Canonical object names for agent access to shared application storage."""

from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

# Layouts the platform itself writes as <prefix>/<tenant_id>/... (besides tenants/<tenant_id>/...).
# A key under one of these is in scope only when its second segment is exactly the caller's tenant id.
TENANT_SCOPED_PREFIXES = frozenset(
    {
        "analysis",
        "dashboards",
        "data-analysis",
        "diagrams",
        "documents",
        "generated-images",
        "generated-media",
        "generated-videos",
        "infographics",
        "newsletter-templates",
        "newsletters",
        "reports",
        "speckit",
        "whatsapp-media",
    }
)
_EXPLICIT_SCOPES = frozenset({"tenants", "data-uploads"})


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def storage_tenant(runtime_context: Any = None, config: dict | None = None) -> str:
    context = runtime_context or (config or {}).get("_runtime_context")
    tenant = getattr(context, "tenant_id", None)
    if tenant is None:
        raise ValueError("Verified tenant context is required for storage access")
    return str(UUID(str(tenant)))


def tenant_object_key(value: str, bucket: str, tenant: str, *, prefix: bool = False) -> str:
    """Resolve relative names under tenants/<id>/; reject foreign explicit scopes.

    Keys already in a platform layout `<known-prefix>/<tenant>/...` (see TENANT_SCOPED_PREFIXES)
    are returned unchanged when the tenant segment is the caller's; another tenant's id there is
    rejected. Anything else is a relative name and lands under tenants/<tenant>/.

    S3 keys are not filesystem paths: reject ambiguous forms instead of decoding
    or normalizing them differently for downloads, presigning and deletion.
    """
    if not isinstance(value, str) or any(ord(c) < 32 for c in value) or any(c in value for c in "\\%?#"):
        raise ValueError("Invalid storage object name")
    if value.startswith("s3://"):
        parsed = urlsplit(value)
        if parsed.netloc != bucket:
            raise ValueError("Storage object belongs to another bucket")
        value = parsed.path[1:]
    elif "://" in value or value.startswith("/"):
        raise ValueError("Expected a relative object name or an S3 URI")
    components = value.rstrip("/").split("/") if value else []
    if any(part in {"", ".", ".."} for part in components):
        raise ValueError("Invalid storage object path")
    root = f"tenants/{tenant}/"
    scoped = bool(components) and (
        components[0] in _EXPLICIT_SCOPES
        or (components[0] in TENANT_SCOPED_PREFIXES and len(components) >= 2 and components[1] == tenant)
    )
    if components and components[0] in TENANT_SCOPED_PREFIXES and not scoped:
        # e.g. "documents/q1.csv" is an ordinary relative name, but "documents/<other tenant>/x" is not.
        if len(components) >= 2 and _is_uuid(components[1]):
            raise ValueError("Storage object does not belong to the current tenant")
    if scoped:
        if len(components) < 2 or components[1] != tenant:
            raise ValueError("Storage object does not belong to the current tenant")
        key = "/".join(components)
        if len(components) == 2:
            if not prefix:
                raise ValueError("An object name is required")
            return key + "/"
    else:
        key = root + "/".join(components)
    if not prefix and (not components or value.endswith("/")):
        raise ValueError("An object name is required")
    if prefix and value.endswith("/") and not key.endswith("/"):
        key += "/"
    return key
