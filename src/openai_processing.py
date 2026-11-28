"""OpenAI-compatible chat API processing and lifecycle wrappers.

The request payload, provider-family branch, tool loop, response parsing, and
web-tool execution live in :class:`src.providers.openai_chat.ChatCompletionsProvider`.
This module keeps the public processing function and the cache/dedup decorators.
"""

from .api_context import api_call
from .caching import cached_response, deduplicated_request
from .config import DEFAULT_CACHE_TTL
from .error_handling import ProviderCallError, classify_error, provider_error_summary
from .message_splitter import sanitize_model_output
from .models import AIRequest, OpenAIConfig
from .providers.base import AssistantText
from .providers.openai_chat import ChatCompletionsProvider


# Tool-using answers are cached like any other answer; the cache key stays the
# same because tool invocations are not part of the request arguments.
@cached_response(ttl=DEFAULT_CACHE_TTL)
@deduplicated_request()
async def _fetch_openai_response(
    request: AIRequest,
    conversation_summary: list[dict],
    openai_client,
    config: OpenAIConfig,
    *,
    raise_on_failure: bool = False,
) -> str | None:
    """Fetch an OpenAI response (cached/deduped) without side effects."""
    try:
        async with api_call("openai", request.logger, request) as ctx:
            provider = ChatCompletionsProvider(
                openai_client,
                config,
                logger=request.logger,
            )
            completion_request = provider.build_request(
                config.system_message,
                request.message,
                conversation_summary,
                config.output_tokens,
                images=request.images,
            )
            result = await provider.complete(completion_request)
            ctx.set_result(result.raw)

            if not result.text or not result.text.strip():
                request.logger.warning(
                    "OpenAI returned empty response content (finish_reason=%s)",
                    result.finish_reason if result.finish_reason is not None else "unknown",
                )
                return None
            if not sanitize_model_output(result.text).strip():
                request.logger.warning(
                    "OpenAI returned no visible response content after sanitising "
                    "(finish_reason=%s)",
                    result.finish_reason if result.finish_reason is not None else "unknown",
                )
                return None

            request.logger.info(
                "OpenAI response generated successfully: %d characters, finish_reason: %s",
                len(result.text),
                result.finish_reason if result.finish_reason is not None else "unknown",
            )
            truncated = result.finish_reason == "length"
            if truncated:
                request.logger.warning(
                    "OpenAI response hit the output-token limit; delivering a partial answer"
                )

            return AssistantText(result.text, truncated=truncated)
    except Exception as exc:
        error_details = classify_error(exc)
        request.logger.error(  # noqa: TRY400 - a traceback would print the provider body
            "OpenAI API call failed after retries: %s",
            provider_error_summary(exc),
        )
        if raise_on_failure:
            raise ProviderCallError(error_details, provider="openai") from exc
        return None


async def process_openai_message(
    request: AIRequest,
    conversation_summary: list[dict],
    openai_client,
    config: OpenAIConfig,
    *,
    raise_on_failure: bool = False,
) -> str | None:
    """Process message using OpenAI API.

    Args:
        request: The normalised request.
        conversation_summary: Prior turns for context.
        openai_client: The chat-provider client.
        config: Chat-provider configuration.
        raise_on_failure: Raise a typed ``ProviderCallError`` instead of
            returning ``None`` when the provider call fails.

    Returns:
        The answer text, or ``None`` when the provider produced no content.
    """
    response_content = await _fetch_openai_response(
        request,
        conversation_summary,
        openai_client,
        config,
        raise_on_failure=raise_on_failure,
    )

    if not response_content:
        return None

    return response_content
