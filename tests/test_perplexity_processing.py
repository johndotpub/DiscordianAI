"""Tests for Perplexity API processing and citation handling."""

import logging
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models import AIRequest, PerplexityConfig
from src.perplexity_processing import (
    format_citations_for_discord,
    process_perplexity_message,
    should_suppress_embeds,
)
from src.providers.perplexity import extract_citations_from_response
from tests.helpers import (
    FakePerplexityClient,
    FakeResponse,
    assert_no_provider_body_in_logs,
    provider_status_error,
)


def test_extract_citations_from_response():
    # Test with modern Perplexity format (citations in metadata)
    text_with_citations = "AI is advancing rapidly [1] and GPT-5 shows promise [2]."
    api_citations = [
        "https://ai-research.example.com/advances",
        "https://gpt5.example.com/promise",
    ]

    clean_text, citations = extract_citations_from_response(text_with_citations, api_citations)

    assert "[1]" in text_with_citations
    assert clean_text.strip()
    assert isinstance(citations, dict)
    assert citations["1"] == "https://ai-research.example.com/advances"
    assert citations["2"] == "https://gpt5.example.com/promise"


def test_format_citations_for_discord():
    text = "AI is advancing [1] and machine learning [2] is improving."
    citations = {"1": "https://test-site.example", "2": "https://demo-site.example"}

    formatted = format_citations_for_discord(text, citations, linkify=True)
    assert "[1](https://test-site.example)" in formatted
    assert "[2](https://demo-site.example)" in formatted


def test_format_citations_plain_markers():
    text = "AI is advancing [1] and machine learning [2] is improving."
    citations = {"1": "https://test-site.example", "2": "https://demo-site.example"}

    formatted = format_citations_for_discord(text, citations, linkify=False)
    assert "[1]" in formatted
    assert "[2]" in formatted
    assert "https://test-site.example" not in formatted
    assert "https://demo-site.example" not in formatted


@pytest.mark.asyncio
async def test_process_perplexity_message_success():
    mock_user = MagicMock()
    mock_user.id = 1

    from src.conversation_manager import ThreadSafeConversationManager

    manager = ThreadSafeConversationManager()
    logger = MagicMock()

    request = AIRequest(
        message="What's the weather today?",
        user=mock_user,
        conversation_manager=manager,
        logger=logger,
    )

    result = await process_perplexity_message(
        request,
        FakePerplexityClient(response_text="Test response from Perplexity [1]"),
        PerplexityConfig(),
    )

    assert result is not None
    res_text, _, embed = result
    assert "Test response from Perplexity" in res_text
    assert embed is None
    assert manager.get_conversation(1) == []


@pytest.mark.asyncio
async def test_process_perplexity_message_failure():
    mock_user = MagicMock()
    mock_user.id = 2
    logger = MagicMock()

    class FailingClient:
        class Responses:
            async def create(self, *_args, **_kwargs):
                error_msg = "API failure!"
                raise Exception(error_msg)

        responses = Responses()

    request = AIRequest(
        message="Query",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    result = await process_perplexity_message(request, FailingClient(), PerplexityConfig())
    assert result is None


@pytest.mark.asyncio
async def test_process_perplexity_message_timeout():
    mock_user = MagicMock()
    mock_user.id = 999
    logger = MagicMock()

    mock_client = MagicMock()
    mock_client.responses.create = AsyncMock(side_effect=TimeoutError("Timeout"))

    request = AIRequest(
        message="Query",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    result = await process_perplexity_message(request, mock_client, PerplexityConfig())
    assert result is None
    logger.error.assert_called()


@pytest.mark.asyncio
async def test_process_perplexity_message_logs_no_provider_body(caplog):
    """A Perplexity failure is logged without the provider response body."""
    mock_user = MagicMock()
    mock_user.id = 999
    logger = logging.getLogger("test_perplexity_provider_body")

    mock_client = MagicMock()
    mock_client.responses.create = AsyncMock(side_effect=provider_status_error())

    request = AIRequest(
        message="Query",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    with caplog.at_level(logging.DEBUG):
        result = await process_perplexity_message(request, mock_client, PerplexityConfig())

    assert result is None
    assert_no_provider_body_in_logs(caplog)
    assert any("InternalServerError" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_process_perplexity_message_empty_response():
    mock_user = MagicMock()
    logger = MagicMock()

    mock_client = MagicMock()
    mock_client.responses.create = AsyncMock(return_value=FakeResponse("   "))

    request = AIRequest(
        message="Query",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    result = await process_perplexity_message(request, mock_client, PerplexityConfig())
    assert result is None
    logger.warning.assert_called_with("Perplexity returned empty response content")


@pytest.mark.asyncio
async def test_process_perplexity_message_with_citations():
    mock_user = MagicMock()
    mock_user.id = 3

    from src.conversation_manager import ThreadSafeConversationManager

    manager = ThreadSafeConversationManager()
    logger = MagicMock()

    request = AIRequest(
        message="AI?",
        user=mock_user,
        conversation_manager=manager,
        logger=logger,
    )

    client = FakePerplexityClient("AI is advancing [1].", ["https://example.com"])

    result = await process_perplexity_message(request, client, PerplexityConfig())
    assert result is not None
    res_text, _, embed_data = result
    assert "AI is advancing [1]" in res_text
    assert "https://example.com" not in res_text
    assert embed_data is not None
    assert "embed" in embed_data
    assert "[[1]](https://example.com)" in embed_data["embed"].description
    assert manager.get_conversation(3) == []


@pytest.mark.asyncio
async def test_process_perplexity_message_with_search_results():
    """Agent API result ids map the answer's markers to source URLs."""
    mock_user = MagicMock()
    mock_user.id = 6
    logger = MagicMock()

    client = FakePerplexityClient(
        "AI is advancing [1] and GPT-5 shows promise [2].",
        search_results=[
            {
                "id": 1,
                "title": "Search result one",
                "url": "https://search.example/one",
                "date": "2026-10-27",
                "last_updated": "2026-10-28",
                "snippet": "Search snippet one",
                "source": "web",
            },
            {
                "id": 2,
                "title": "Search result two",
                "url": "https://search.example/two",
                "date": "2026-10-27",
                "last_updated": "2026-10-28",
                "snippet": "Search snippet two",
                "source": "web",
            },
        ],
    )
    assert set(client.search_results[0]) == {
        "id",
        "title",
        "url",
        "date",
        "last_updated",
        "snippet",
        "source",
    }

    request = AIRequest(
        message="AI?",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    result = await process_perplexity_message(request, client, PerplexityConfig())

    assert result is not None
    _, _, embed_data = result
    assert embed_data["citations"] == {
        "1": "https://search.example/one",
        "2": "https://search.example/two",
    }


@pytest.mark.asyncio
async def test_process_perplexity_message_with_search_results_only():
    """A response with only a search_results item still maps its citations."""
    mock_user = MagicMock()
    mock_user.id = 7
    logger = MagicMock()

    response = FakeResponse(
        "AI is advancing [1].",
        search_results=[{"id": 1, "url": "https://search.example/only"}],
    )

    client = MagicMock()
    client.responses.create = AsyncMock(return_value=response)

    request = AIRequest(
        message="AI?",
        user=mock_user,
        conversation_manager=MagicMock(),
        logger=logger,
    )

    result = await process_perplexity_message(request, client, PerplexityConfig())

    assert result is not None
    _, _, embed_data = result
    assert embed_data["citations"] == {"1": "https://search.example/only"}


@pytest.mark.asyncio
async def test_process_perplexity_message_with_urls():
    mock_user = MagicMock()
    mock_user.id = 4

    from src.conversation_manager import ThreadSafeConversationManager

    manager = ThreadSafeConversationManager()
    logger = MagicMock()

    request = AIRequest(
        message="Check https://example.com",
        user=mock_user,
        conversation_manager=manager,
        logger=logger,
    )

    client = FakePerplexityClient("Great [1]!", ["https://example.com"])

    result = await process_perplexity_message(request, client, PerplexityConfig())
    assert result is not None
    _, _, embed_data = result
    assert embed_data["citations"]["1"] == "https://example.com"


@pytest.mark.asyncio
async def test_process_perplexity_strips_citation_url_footers():
    """Ensure footnote-style citation URLs are removed from the message body."""
    mock_user = MagicMock()
    mock_user.id = 5

    from src.conversation_manager import ThreadSafeConversationManager

    manager = ThreadSafeConversationManager()
    logger = MagicMock()

    response_text = (
        "Headline update [1] and details [2].\n"
        "[1] https://example.com/source-one\n"
        "[2] https://example.com/source-two"
    )

    client = FakePerplexityClient(
        response_text,
        ["https://example.com/source-one", "https://example.com/source-two"],
    )

    request = AIRequest(
        message="Latest news?",
        user=mock_user,
        conversation_manager=manager,
        logger=logger,
    )

    result = await process_perplexity_message(request, client, PerplexityConfig())

    assert result is not None
    res_text, _, _ = result

    lines = [ln.strip() for ln in res_text.splitlines() if ln.strip()]
    assert all(not re.match(r"^\[?\d+\]?\s*https?://", ln) for ln in lines)
    assert "https://example.com/source-one" not in res_text
    assert "https://example.com/source-two" not in res_text
    assert "[1]" in res_text
    assert "[2]" in res_text
    assert manager.get_conversation(5) == []


def test_should_suppress_embeds_mixed_links():
    text_with_multiple_links = "See [ref](https://one.test) and https://two.test for details"
    assert should_suppress_embeds(text_with_multiple_links) is True

    text_with_single_link = "Only one link here https://one.test"
    assert should_suppress_embeds(text_with_single_link) is False


def test_extract_citations_converts_markdown_links_to_markers():
    text = "Headline [1](https://example.com/a) and follow-up [2](https://example.com/b)."
    clean_text, _citations = extract_citations_from_response(
        text,
        ["https://example.com/a", "https://example.com/b"],
    )

    assert "[1]" in clean_text
    assert "[2]" in clean_text
    assert "(https://example.com/a)" not in clean_text
    assert "(https://example.com/b)" not in clean_text
