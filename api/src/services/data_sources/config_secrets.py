"""Secret fields in DataSource.config: encrypted at rest, masked in API responses."""

from typing import Any

from src.services.agents.security import decrypt_value, encrypt_value

SECRET_MASK = "••••••••"

# Credential fields any provider may put in config. Values are stored as Fernet
# ciphertext in place (same key); `*_encrypted` keys already hold ciphertext.
SECRET_CONFIG_KEYS = frozenset(
    {
        "signing_secret",
        "webhook_secret",
        "client_secret",
        "secret",
        "bot_token",
        "token",
        "access_token",
        "refresh_token",
        "api_token",
        "internal_token",
        "pat",
        "api_key",
        "app_key",
        "password",
    }
)

# Set by the server, never by the client on update.
SERVER_MANAGED_CONFIG_KEYS = frozenset({"connected_by_account_id"})

# Fields that decide where a stored credential is sent. Changing one while keeping a stored
# (masked) secret would hand that secret to the new host, so the secret must be re-entered.
ENDPOINT_CONFIG_KEYS = frozenset(
    {
        "base_url",
        "host",
        "site",
        "api_base",
        "url",
        "api_url",
        "server_url",
        "instance_url",
        "workspace_url",
        "endpoint",
        "domain",
    }
)

_FERNET_PREFIX = "gAAAAA"


class ConfigSecretError(ValueError):
    """A client config update that would misuse a stored secret."""


def is_secret_key(key: str) -> bool:
    return key in SECRET_CONFIG_KEYS or key.endswith("_encrypted")


def encrypt_secret(value: Any) -> Any:
    """Encrypt a client-supplied secret string; non-strings and empty values are left alone.

    SECURITY: always encrypts. A value that merely looks like Fernet ciphertext is NOT passed
    through — otherwise a client could plant any platform ciphertext and have a connector
    decrypt it and send the plaintext to a host of their choosing.
    """
    if isinstance(value, str) and value:
        return encrypt_value(value)
    return value


def reveal_secret(value: Any) -> Any:
    """Plaintext of a stored secret; legacy plaintext values are returned unchanged."""
    if isinstance(value, str) and value.startswith(_FERNET_PREFIX):
        try:
            return decrypt_value(value)
        except Exception:
            return value
    return value


def config_secret(config: dict | None, key: str) -> Any:
    return reveal_secret((config or {}).get(key))


def strip_client_managed_keys(config: Any) -> Any:
    """Drop keys a client may never set: `*_encrypted` ciphertext and server-managed fields (recursive)."""
    if isinstance(config, dict):
        return {
            k: strip_client_managed_keys(v)
            for k, v in config.items()
            if not (isinstance(k, str) and (k.endswith("_encrypted") or k in SERVER_MANAGED_CONFIG_KEYS))
        }
    if isinstance(config, list):
        return [strip_client_managed_keys(v) for v in config]
    return config


def encrypt_config_secrets(config: Any) -> Any:
    """Encrypt client-supplied secret fields, including ones nested in dicts and lists."""
    if isinstance(config, dict):
        return {
            k: encrypt_secret(v) if k in SECRET_CONFIG_KEYS and isinstance(v, str) else encrypt_config_secrets(v)
            for k, v in config.items()
        }
    if isinstance(config, list):
        return [encrypt_config_secrets(v) for v in config]
    return config


def mask_config(config: Any) -> Any:
    """Config for API responses: every secret field is masked, at any nesting depth."""
    if config is None:
        return {}
    if isinstance(config, dict):
        return {
            k: SECRET_MASK if isinstance(k, str) and is_secret_key(k) and v else mask_config(v)
            for k, v in config.items()
        }
    if isinstance(config, list):
        return [mask_config(v) for v in config]
    return config


def _merge(existing: Any, incoming: Any, state: dict, top: bool = False) -> Any:
    if isinstance(incoming, list):
        stored = existing if isinstance(existing, list) else []
        return [_merge(stored[i] if i < len(stored) else None, item, state) for i, item in enumerate(incoming)]
    if not isinstance(incoming, dict):
        return incoming
    existing = existing if isinstance(existing, dict) else {}
    merged: dict = {}
    for key, value in incoming.items():
        if top and key in SERVER_MANAGED_CONFIG_KEYS:
            continue
        if isinstance(key, str) and (
            key.endswith("_encrypted") or (key in SECRET_CONFIG_KEYS and value == SECRET_MASK)
        ):
            if existing.get(key):
                merged[key] = existing[key]
                state["kept_secret"] = True
            continue
        if key in SECRET_CONFIG_KEYS and isinstance(value, str):
            merged[key] = encrypt_secret(value)
        else:
            merged[key] = _merge(existing.get(key), value, state)
    for key in ENDPOINT_CONFIG_KEYS:
        if existing.get(key) != merged.get(key) and (key in existing or key in merged):
            state["endpoint_changed"] = True
    if top:
        for key in SERVER_MANAGED_CONFIG_KEYS:
            if key in existing:
                merged[key] = existing[key]
    return merged


def merge_config_update(existing: dict | None, incoming: dict, *, has_external_credential: bool = False) -> dict:
    """Apply a client config replacement without letting it read, forge or redirect secrets.

    Masked (unchanged) secrets keep their stored value, `*_encrypted` ciphertext
    can't be supplied by the client, new plaintext secrets are always encrypted, and
    server-managed keys keep their stored value. Nested dicts and lists are handled the
    same way (list items are matched by position).

    Raises ConfigSecretError when an endpoint field (base_url, host, site, ...) changes while a
    stored secret is kept: the credential would otherwise be sent to the new destination.
    `has_external_credential` says the owner also holds a credential outside the config (an OAuth
    token on the row, a linked OAuth app or bot). That one cannot be re-entered in a config update,
    so with it any endpoint change is refused.
    """
    state = {"kept_secret": False, "endpoint_changed": False}
    merged = _merge(existing or {}, incoming, state, top=True)
    if state["endpoint_changed"] and has_external_credential:
        raise ConfigSecretError(
            "The connection endpoint cannot be changed while an OAuth connection or linked app is attached: "
            "its token would be sent to the new host. Create a new data source for the new endpoint"
        )
    if state["kept_secret"] and state["endpoint_changed"]:
        raise ConfigSecretError(
            "Changing the connection endpoint requires re-entering its credentials (secrets cannot be kept masked)"
        )
    return merged
