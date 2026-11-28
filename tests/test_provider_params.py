"""Provider-aware chat payload parameters."""

from types import SimpleNamespace

import pytest

from src.models import OpenAIConfig
from src.providers.openai_chat import ChatCompletionsProvider, _provider_family

OLLAMA_BASE_URLS = [
    "https://ollama.com/v1/",
    "http://localhost:11434/v1/",
    "http://127.0.0.1:11434/v1/",
]
OPENAI_BASE_URL = "https://api.openai.com/v1/"


def _params(base_url: str, reasoning_effort: str | None = "high") -> dict:
    client = SimpleNamespace(base_url=base_url, api_key="")
    config = OpenAIConfig(
        model="test-model",
        system_message="You are a helpful assistant.",
        output_tokens=1000,
        reasoning_effort=reasoning_effort or "",
    )
    provider = ChatCompletionsProvider(client, config)
    request = provider.build_request(
        "You are a helpful assistant.",
        "Hello",
        None,
        1000,
    )
    return provider._api_params(request)


@pytest.mark.parametrize("base_url", OLLAMA_BASE_URLS)
def test_ollama_family_sends_max_tokens(base_url: str) -> None:
    """Ollama-compatible hosts receive max_tokens, not max_completion_tokens."""
    params = _params(base_url)

    assert params["max_tokens"] == 1000
    assert "max_completion_tokens" not in params
    assert params["reasoning_effort"] == "high"


def test_openai_family_sends_max_completion_tokens() -> None:
    """api.openai.com uses max_completion_tokens, not max_tokens."""
    params = _params(OPENAI_BASE_URL)

    assert params["max_completion_tokens"] == 1000
    assert "max_tokens" not in params
    assert params["reasoning_effort"] == "high"


@pytest.mark.parametrize("base_url", [*OLLAMA_BASE_URLS, OPENAI_BASE_URL])
@pytest.mark.parametrize("reasoning_effort", ["", None])
def test_empty_reasoning_effort_is_omitted(base_url: str, reasoning_effort) -> None:
    """An empty reasoning effort must not reach either provider."""
    params = _params(base_url, reasoning_effort=reasoning_effort)

    assert "reasoning_effort" not in params


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://ollama.com/v1/", "ollama"),
        ("https://api.ollama.com/v1/", "ollama"),
        ("http://localhost:11434/v1/", "ollama"),
        ("http://127.0.0.1:11434/v1/", "ollama"),
        (OPENAI_BASE_URL, "openai"),
        ("", "openai"),
    ],
)
def test_provider_family_from_base_url(base_url: str, expected: str) -> None:
    """The family follows the host, including any port on local hosts."""
    assert _provider_family(base_url) == expected
