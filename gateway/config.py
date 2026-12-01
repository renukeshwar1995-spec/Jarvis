"""Gateway settings: environment variables plus the model catalogue in models.yaml.

The desktop app never names a real model. It asks for an alias (``jarvis-default``) and this file decides which
provider and model answer it, so you can switch providers or models here without shipping a new app.

Environment:
    GATEWAY_CLIENT_ID        Application (client) ID of the Jarvis app registration in Microsoft Entra ID.
                             Access tokens must be issued for this app (aud) to be accepted.
    GATEWAY_REQUIRED_SCOPE   Delegated scope the token must carry (default: access_as_user).
    ALLOWED_TENANTS          Optional comma-separated Entra tenant IDs; empty = any work/school or personal account.
    GATEWAY_DEV_KEYS         Optional comma-separated static keys for testing without Microsoft sign-in. Never set in
                             production.
    GATEWAY_MODELS_FILE      Path to the model catalogue (default: models.yaml next to this file).
    GATEWAY_DB_PATH          SQLite file for usage counters (default: ./gateway-data/usage.db).
    DAILY_TOKEN_LIMIT        Tokens (input + output) one user may use per UTC day (default 300000; 0 = no limit).
    REQUESTS_PER_MINUTE      Requests one user may make per minute (default 30; 0 = no limit).
    MAX_OUTPUT_TOKENS        Ceiling on max_tokens a caller may request (default 32000).

    OPENAI_API_KEY           Provider keys - only aliases whose provider has a key are served.
    ANTHROPIC_API_KEY
    AZURE_OPENAI_ENDPOINT    e.g. https://my-resource.openai.azure.com
    AZURE_OPENAI_API_KEY
    AZURE_OPENAI_API_VERSION (default 2024-10-21)
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class ModelRoute:
    alias: str
    provider: str                       # openai | azure_openai | anthropic
    model: str                          # provider model name (Azure: the deployment name)
    effort: str | None = None           # Anthropic output_config.effort
    drop_params: tuple[str, ...] = ()   # request fields this model rejects (e.g. temperature)
    description: str = ""


@dataclass(frozen=True)
class Settings:
    client_id: str
    required_scope: str
    allowed_tenants: frozenset[str]
    dev_keys: frozenset[str]
    db_path: str
    daily_token_limit: int
    requests_per_minute: int
    max_output_tokens: int
    default_alias: str
    routes: dict[str, ModelRoute] = field(default_factory=dict)

    def provider_configured(self, provider: str) -> bool:
        if provider == "openai":
            return bool(os.environ.get("OPENAI_API_KEY"))
        if provider == "anthropic":
            return bool(os.environ.get("ANTHROPIC_API_KEY"))
        if provider == "azure_openai":
            return bool(os.environ.get("AZURE_OPENAI_ENDPOINT") and os.environ.get("AZURE_OPENAI_API_KEY"))
        return False

    def available_routes(self) -> dict[str, ModelRoute]:
        return {a: r for a, r in self.routes.items() if self.provider_configured(r.provider)}


def _load_routes(path: Path) -> tuple[str, dict[str, ModelRoute]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    routes = {}
    for alias, spec in (data.get("models") or {}).items():
        routes[alias] = ModelRoute(alias=alias, provider=spec["provider"], model=spec["model"],
                                   effort=spec.get("effort"), drop_params=tuple(spec.get("drop_params") or ()),
                                   description=spec.get("description", ""))
    default = data.get("default") or next(iter(routes), "")
    return default, routes


@lru_cache(maxsize=1)
def settings() -> Settings:
    split = lambda v: frozenset(x.strip() for x in (v or "").split(",") if x.strip())  # noqa: E731
    default, routes = _load_routes(Path(os.environ.get("GATEWAY_MODELS_FILE") or HERE / "models.yaml"))
    return Settings(
        client_id=(os.environ.get("GATEWAY_CLIENT_ID") or "").strip(),
        required_scope=(os.environ.get("GATEWAY_REQUIRED_SCOPE") or "access_as_user").strip(),
        allowed_tenants=split(os.environ.get("ALLOWED_TENANTS")),
        dev_keys=split(os.environ.get("GATEWAY_DEV_KEYS")),
        db_path=os.environ.get("GATEWAY_DB_PATH") or str(Path.cwd() / "gateway-data" / "usage.db"),
        daily_token_limit=_int("DAILY_TOKEN_LIMIT", 300_000),
        requests_per_minute=_int("REQUESTS_PER_MINUTE", 30),
        max_output_tokens=_int("MAX_OUTPUT_TOKENS", 32_000),
        default_alias=default,
        routes=routes,
    )
