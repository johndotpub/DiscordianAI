"""Single source for provider identity, client construction, and health wiring.

The startup health check builds its provider specs from :data:`PROVIDERS`, and
the health server takes its provider names from :func:`provider_names`, so
adding a provider does not require editing parallel literals. The adapter class
sits on the same registry row, so a caller never repeats a provider-name branch
to build one. Breakers are not registry entries: ``get_circuit_breaker()`` in
``src.error_handling`` creates each provider's breaker on first use.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from src.config import (
    DEFAULT_OPENAI_MODEL,
    DEFAULT_PERPLEXITY_MODEL,
    OPENAI_VALID_MODELS,
    PERPLEXITY_MODELS,
    is_supported_openai_model,
)
from src.models import OpenAIConfig, PerplexityConfig

from .openai_chat import ChatCompletionsProvider
from .perplexity import AgentResponsesProvider

OPENAI_RESPONSE_DEGRADED_THRESHOLD_MS = 5000
OPENAI_RESPONSE_UNHEALTHY_THRESHOLD_MS = 10000
PERPLEXITY_RESPONSE_DEGRADED_THRESHOLD_MS = 8000
PERPLEXITY_RESPONSE_UNHEALTHY_THRESHOLD_MS = 15000

_DEPS_KEYS = {"openai": "client"}


@dataclass(frozen=True)
class ProviderSpec:
    """Describe one provider's configuration, client, and shared wiring.

    Attributes:
        name: Stable provider identifier used for deps, breakers, and health.
        label: Display name used in logs and health output.
        api_key_key: Config key holding this provider's API key.
        base_url_key: Config key holding this provider's base URL.
        model_key: Config key holding this provider's model identifier.
        disabled_hint: Log suffix explaining what stops working without a key.
        config_type: Frozen configuration dataclass for this provider.
        adapter: Adapter class built around a provider client.
        pool_method: Connection-pool method that creates this provider's client.
        health_metadata: Fields used to construct the provider's health spec.
    """

    name: str
    label: str
    api_key_key: str
    base_url_key: str
    model_key: str
    disabled_hint: str
    config_type: type[Any]
    adapter: type[Any]
    pool_method: str
    health_metadata: Mapping[str, Any] = field(default_factory=dict)


PROVIDERS: Mapping[str, ProviderSpec] = MappingProxyType(
    {
        "openai": ProviderSpec(
            name="openai",
            label="OpenAI",
            api_key_key="OPENAI_API_KEY",
            base_url_key="OPENAI_API_URL",
            model_key="GPT_MODEL",
            disabled_hint="GPT models disabled",
            config_type=OpenAIConfig,
            adapter=ChatCompletionsProvider,
            pool_method="create_openai_client",
            health_metadata={
                "default_model": DEFAULT_OPENAI_MODEL,
                "allowed_models": tuple(OPENAI_VALID_MODELS),
                "model_validator": is_supported_openai_model,
                "degraded_threshold_ms": OPENAI_RESPONSE_DEGRADED_THRESHOLD_MS,
                "unhealthy_threshold_ms": OPENAI_RESPONSE_UNHEALTHY_THRESHOLD_MS,
                "deprecated_model_limit": 5,
            },
        ),
        "perplexity": ProviderSpec(
            name="perplexity",
            label="Perplexity",
            api_key_key="PERPLEXITY_API_KEY",
            base_url_key="PERPLEXITY_API_URL",
            model_key="PERPLEXITY_MODEL",
            disabled_hint="web search disabled",
            config_type=PerplexityConfig,
            adapter=AgentResponsesProvider,
            pool_method="create_perplexity_client",
            health_metadata={
                "default_model": DEFAULT_PERPLEXITY_MODEL,
                "allowed_models": tuple(PERPLEXITY_MODELS),
                "degraded_threshold_ms": PERPLEXITY_RESPONSE_DEGRADED_THRESHOLD_MS,
                "unhealthy_threshold_ms": PERPLEXITY_RESPONSE_UNHEALTHY_THRESHOLD_MS,
                "versioned_client": True,
            },
        ),
    }
)


def build_configured_clients(pool: Any, config: Mapping[str, Any], logger: Any) -> dict[str, Any]:
    """Build every provider client whose API key is configured.

    Args:
        pool: Connection-pool manager exposing each provider's client factory.
        config: Loaded configuration mapping.
        logger: Logger for one line per configured or skipped provider.

    Returns:
        A mapping from provider name to its SDK client. A provider whose key
        is missing is absent from the mapping.

    Raises:
        RuntimeError: If a configured provider's client cannot be constructed.
    """
    clients: dict[str, Any] = {}
    for name, spec in PROVIDERS.items():
        if not config.get(spec.api_key_key):
            logger.info("No API key configured for %s; %s", spec.label, spec.disabled_hint)
            continue
        try:
            clients[name] = getattr(pool, spec.pool_method)(
                config[spec.api_key_key],
                config[spec.base_url_key],
            )
        except Exception as exc:
            logger.exception("Failed to initialize %s client", spec.label)
            msg = f"{spec.label} client initialization failed"
            raise RuntimeError(msg) from exc
        logger.info(
            "%s client initialized with model %s (connection pooling enabled)",
            spec.label,
            config[spec.model_key],
        )
    return clients


def provider_names() -> tuple[str, ...]:
    """Return every registered provider name in registry order."""
    return tuple(PROVIDERS)


def client_deps_key(name: str) -> str:
    """Return the legacy dependency-container key for a provider client."""
    return _DEPS_KEYS.get(name, f"{name}_client")
