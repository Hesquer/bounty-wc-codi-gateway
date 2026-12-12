"""SSM Parameter Store secrets loader with per-container caching."""

from __future__ import annotations

import os
from typing import Any, Iterable

import boto3

PEY_API_KEY = "PEY_API_KEY"
PEY_WEBHOOK_SECRET = "PEY_WEBHOOK_SECRET"
GATEWAY_API_TOKEN = "GATEWAY_API_TOKEN"
CALLBACK_HMAC_SECRET = "CALLBACK_HMAC_SECRET"

_DEFAULT_PREFIX = "/codi-gateway"
_PARAM_SUFFIXES: dict[str, str] = {
    PEY_API_KEY: "pey-api-key",
    PEY_WEBHOOK_SECRET: "pey-webhook-secret",
    GATEWAY_API_TOKEN: "gateway-api-token",
    CALLBACK_HMAC_SECRET: "callback-hmac-secret",
}

_CACHE: dict[str, str] = {}


def reset_cache() -> None:
    """Clear the module-level SSM secrets cache (useful in tests)."""
    _CACHE.clear()


def _resolve_prefix(prefix: str | None = None) -> str:
    raw = (prefix if prefix is not None else os.environ.get("SSM_PARAM_PREFIX", _DEFAULT_PREFIX)).strip()
    if not raw:
        return _DEFAULT_PREFIX
    return raw.rstrip("/") or "/"


def _build_param_name(env_name: str, prefix: str | None = None) -> str:
    if env_name not in _PARAM_SUFFIXES:
        raise ValueError(f"Unknown secret name: {env_name!r}")
    resolved_prefix = _resolve_prefix(prefix)
    suffix = _PARAM_SUFFIXES[env_name]
    return f"/{suffix}" if resolved_prefix == "/" else f"{resolved_prefix}/{suffix}"


def get_secret(
    name: str,
    ssm_client: Any | None = None,
    prefix: str | None = None,
) -> str:
    """Load a secret from env override or cached SSM SecureString parameter."""
    param_name = _build_param_name(name, prefix=prefix)

    env_override = os.environ.get(name)
    if env_override:
        return env_override

    if param_name in _CACHE:
        return _CACHE[param_name]

    client = ssm_client if ssm_client is not None else boto3.client("ssm")
    response = client.get_parameter(Name=param_name, WithDecryption=True)
    value = response.get("Parameter", {}).get("Value")
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"Missing or empty SSM parameter value for {param_name}")

    _CACHE[param_name] = value
    return value


def get_secrets(
    names: Iterable[str] | None = None,
    ssm_client: Any | None = None,
    prefix: str | None = None,
) -> dict[str, str]:
    """Load multiple secrets keyed by their environment variable name."""
    target_names = list(names) if names is not None else list(_PARAM_SUFFIXES.keys())
    client = ssm_client
    result: dict[str, str] = {}
    for name in target_names:
        if client is None and not os.environ.get(name):
            param_name = _build_param_name(name, prefix=prefix)
            if param_name not in _CACHE:
                client = boto3.client("ssm")
        result[name] = get_secret(name, ssm_client=client, prefix=prefix)
    return result
