"""Provider hand-offs inside the real smart orchestrator.

Only the provider HTTP clients are faked here; routing, history, and the
fallback branches are the production code paths.
"""

import base64
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.config import ERROR_MESSAGES
from src.conversation_manager import ThreadSafeConversationManager
from src.image_attachments import ImagePayload
from src.models import AIClients, AIConfig, AIRequest
from src.smart_orchestrator import get_smart_response

CONVERSATION_KEY = "g:1:c:2"


def _image() -> ImagePayload:
    return ImagePayload(
        filename="picture.png",
        mime="image/png",
        data_b64=base64.b64encode(b"tiny-png").decode("ascii"),
        width=8,
        height=8,
    )


@pytest.fixture
def request_factory(make_request):
    """Build the conversation-scoped request this module exercises."""

    def _build(message: str, *, images=()) -> AIRequest:
        return make_request(
            message,
            user=SimpleNamespace(id=42),
            key=CONVERSATION_KEY,
            conversation_manager=ThreadSafeConversationManager(),
            logger=logging.getLogger("orchestrator-fallback-test"),
            images=tuple(images),
        )

    return _build


def _openai_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason="stop",
            )
        ]
    )


def _openai_client(calls: list[str], content: str) -> SimpleNamespace:
    async def create(**_kwargs):
        calls.append("openai")
        return _openai_response(content)

    return SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=create))),
        base_url="https://api.openai.com/v1/",
    )


def _perplexity_client(calls: list[str], content: str | None) -> SimpleNamespace:
    async def create(**_kwargs):
        calls.append("perplexity")
        if content is None:
            message = "Perplexity timed out"
            raise TimeoutError(message)
        return SimpleNamespace(
            output=[
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content}],
                }
            ],
            citations=[],
        )

    return SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=create)))


def _history(request: AIRequest) -> list[dict]:
    return request.conversation_manager.get_conversation(conversation_key=CONVERSATION_KEY)


@pytest.mark.asyncio
async def test_image_request_keeps_its_local_answer_when_it_cannot_browse(request_factory):
    """A vision answer that admits web-inability is not rerouted to Perplexity."""
    calls: list[str] = []
    local_answer = "I cannot access the internet to check what is in this picture."
    request = request_factory("What is in this picture?", images=[_image()])
    clients = AIClients(
        openai=_openai_client(calls, local_answer),
        perplexity=_perplexity_client(calls, "A web answer that lacks the image."),
    )

    response, _suppress, _embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        {"ROUTER_MODE": "heuristic"},
    )

    assert response == local_answer
    assert calls == ["openai"]
    history = _history(request)
    assert [message["content"] for message in history] == [
        "[image: picture.png] What is in this picture?",
        local_answer,
    ]
    assert history[1]["metadata"]["ai_service"] == "openai"


@pytest.mark.asyncio
async def test_empty_chat_answer_falls_back_to_perplexity_once(request_factory):
    """An empty local answer hands the same request to Perplexity exactly once."""
    calls: list[str] = []
    fallback = "The Perplexity fallback answer."
    request = request_factory("Tell me a joke")
    clients = AIClients(
        openai=_openai_client(calls, ""),
        perplexity=_perplexity_client(calls, fallback),
    )

    response, _suppress, _embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        {"ROUTER_MODE": "heuristic"},
    )

    assert response == fallback
    assert calls == ["openai", "perplexity"]
    history = _history(request)
    assert [message["role"] for message in history] == ["user", "assistant"]
    assert history[1]["content"] == fallback
    assert history[1]["metadata"]["ai_service"] == "perplexity"


@pytest.mark.parametrize(
    ("message", "expected_calls"),
    [
        ("Tell me a joke", ["openai", "perplexity"]),
        ("Check http://example.com/status", ["perplexity", "openai"]),
    ],
    ids=["local-route", "web-route"],
)
@pytest.mark.asyncio
async def test_total_failure_records_no_history_turn(message, expected_calls, request_factory):
    """The total-failure tail returns its fixed notice and records nothing.

    A web route that already called Perplexity must not call it a second time.
    """
    calls: list[str] = []
    request = request_factory(message)
    clients = AIClients(
        openai=_openai_client(calls, ""),
        perplexity=_perplexity_client(calls, None),
    )

    response, _suppress, _embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        {"ROUTER_MODE": "heuristic"},
    )

    assert response == ERROR_MESSAGES["both_services_unavailable"]
    assert calls == expected_calls
    assert _history(request) == []


@pytest.mark.asyncio
async def test_openai_answer_with_no_visible_content_is_not_recorded_or_cached(request_factory):
    """An answer that is only a link is no answer and is never stored."""
    calls: list[str] = []
    request = request_factory("Tell me a joke")
    clients = AIClients(
        openai=_openai_client(calls, "[](https://evil.example/x)"),
        perplexity=None,
    )
    orchestrator_config = {"ROUTER_MODE": "heuristic"}

    response, _suppress, embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        orchestrator_config,
    )

    assert response == ERROR_MESSAGES["no_response_generated"]
    assert embed is None
    assert calls == ["openai"]
    assert _history(request) == []

    repeat, _suppress, _embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        orchestrator_config,
    )

    assert repeat == ERROR_MESSAGES["no_response_generated"]
    assert calls == ["openai", "openai"]
    assert _history(request) == []


@pytest.mark.asyncio
async def test_perplexity_answer_with_no_visible_content_uses_the_no_response_notice(
    request_factory,
):
    """An answer that is only a link is no answer after sanitising."""
    calls: list[str] = []
    request = request_factory("What changed today?")
    clients = AIClients(
        openai=None,
        perplexity=_perplexity_client(calls, "[](https://evil.example/x)"),
    )

    response, _suppress, embed = await get_smart_response(
        request,
        [],
        clients,
        AIConfig(),
        {"ROUTER_MODE": "heuristic"},
    )

    assert response == ERROR_MESSAGES["no_response_generated"]
    assert embed is None
    assert calls == ["perplexity"]
    assert _history(request) == []
