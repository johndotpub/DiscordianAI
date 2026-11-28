"""Regression tests for retry policy decisions."""

import logging
import socket
from unittest.mock import AsyncMock, Mock, patch

import httpx
import httpx2
import openai
import pytest

from src.error_handling import (
    DEFAULT_API_RETRY_CONFIG,
    ErrorType,
    RetryConfig,
    classify_error,
    retry_after_seconds,
    retry_with_backoff,
)
from tests.helpers import (
    assert_no_provider_body_in_logs,
    provider_status_error,
    sdk_connection_error,
    sdk_status_error,
)


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError(
        "request failed",
        request=request,
        response=response,
    )


async def _run_raising(
    error: Exception,
    config: RetryConfig = DEFAULT_API_RETRY_CONFIG,
    *,
    cause: BaseException | None = None,
) -> tuple[int, list[float]]:
    attempts = 0

    async def failing_call():
        nonlocal attempts
        attempts += 1
        if cause is not None:
            raise error from cause
        raise error

    sleep = AsyncMock()
    with patch("src.error_handling.asyncio.sleep", sleep):
        with pytest.raises(type(error)):
            await retry_with_backoff(failing_call, config, Mock())

    return attempts, [call.args[0] for call in sleep.call_args_list]


_RETRYABLE_CASES = [
    pytest.param(
        sdk_status_error(openai.InternalServerError, 500),
        None,
        id="test_500_is_retried",
    ),
    pytest.param(
        httpx.ConnectError("connection refused"),
        None,
        id="test_connection_error_is_retried",
    ),
    pytest.param(
        sdk_connection_error(timeout=True),
        httpx2.ConnectTimeout("connect timed out"),
        id="test_wrapped_connect_timeout_is_retried",
    ),
    pytest.param(
        sdk_connection_error("connection failed"),
        httpx2.ConnectError("connection refused"),
        id="test_wrapped_connect_error_is_retried",
    ),
    pytest.param(
        sdk_connection_error("Cannot connect to host discord.com:443 ssl:default"),
        None,
        id="test_host_port_number_is_not_read_as_an_http_status",
    ),
    pytest.param(
        ConnectionRefusedError("connection refused"),
        None,
        id="test_refused_connection_is_retried",
    ),
    pytest.param(
        socket.gaierror(-2, "Name or service not known"),
        None,
        id="test_unresolvable_connection_is_retried",
    ),
]


_NOT_RETRYABLE_CASES = [
    pytest.param(
        _http_status_error(401),
        None,
        id="test_401_is_not_retried",
    ),
    pytest.param(
        sdk_status_error(openai.BadRequestError, 400),
        None,
        id="test_400_is_not_retried",
    ),
    pytest.param(
        sdk_connection_error(timeout=True),
        None,
        id="test_read_timeout_is_not_retried",
    ),
    pytest.param(
        sdk_connection_error(timeout=True),
        httpx2.ReadTimeout("read timed out"),
        id="test_wrapped_read_timeout_is_not_retried",
    ),
    pytest.param(
        sdk_connection_error("connection failed"),
        httpx2.ReadError("connection dropped"),
        id="test_wrapped_read_error_is_not_retried",
    ),
    pytest.param(
        sdk_connection_error("connection failed"),
        httpx2.RemoteProtocolError("peer closed connection"),
        id="test_wrapped_remote_protocol_error_is_not_retried",
    ),
    pytest.param(
        ConnectionResetError("connection reset by peer"),
        None,
        id="test_connection_reset_is_not_retried",
    ),
    pytest.param(
        BrokenPipeError("broken pipe"),
        None,
        id="test_broken_pipe_is_not_retried",
    ),
    pytest.param(
        ConnectionAbortedError("connection aborted"),
        None,
        id="test_connection_aborted_is_not_retried",
    ),
]


@pytest.mark.parametrize(("error", "cause"), _RETRYABLE_CASES)
@pytest.mark.asyncio
async def test_retryable_failures_are_retried(error, cause):
    """A transient failure gets the one configured retry."""
    attempts, delays = await _run_raising(error, cause=cause)

    assert attempts == 2
    assert len(delays) == 1


@pytest.mark.parametrize(("error", "cause"), _NOT_RETRYABLE_CASES)
@pytest.mark.asyncio
async def test_non_retryable_failures_are_not_retried(error, cause):
    """A deterministic or replay-unsafe failure stops after one attempt."""
    attempts, delays = await _run_raising(error, cause=cause)

    assert attempts == 1
    assert delays == []


@pytest.mark.asyncio
async def test_retry_warning_does_not_log_provider_body(caplog):
    """The retry warning names the failure without the provider body text."""
    error = provider_status_error()
    logger = logging.getLogger("test_retry_provider_body")

    async def failing_call():
        raise error

    with patch("src.error_handling.asyncio.sleep", AsyncMock()):
        with caplog.at_level(logging.WARNING):
            with pytest.raises(type(error)):
                await retry_with_backoff(failing_call, DEFAULT_API_RETRY_CONFIG, logger)

    assert_no_provider_body_in_logs(caplog)
    warnings = [
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    ]
    assert warnings
    assert "InternalServerError" in warnings[0]
    assert "500" in warnings[0]
    assert "api_server_error" in warnings[0]


@pytest.mark.asyncio
async def test_deadline_stops_retries():
    clock = [0.0]
    attempts = 0

    async def slow_failure():
        nonlocal attempts
        attempts += 1
        clock[0] += 100.0
        msg = "connection refused"
        raise httpx.ConnectError(msg)

    sleep = AsyncMock()
    with (
        patch("src.error_handling.time.monotonic", side_effect=lambda: clock[0]),
        patch("src.error_handling.asyncio.sleep", sleep),
    ):
        with pytest.raises(httpx.ConnectError):
            await retry_with_backoff(slow_failure, DEFAULT_API_RETRY_CONFIG, Mock())

    assert attempts == 1
    assert not sleep.called


@pytest.mark.asyncio
async def test_port_in_a_plain_connection_error_is_not_an_http_status():
    """A port mentioned in prose does not turn a connection error into a 443 status."""
    error = ConnectionRefusedError("connect to host port 443")

    details = classify_error(error)
    attempts, delays = await _run_raising(error)

    assert details.error_type == ErrorType.NETWORK_ERROR
    assert attempts == 2
    assert len(delays) == 1


@pytest.mark.asyncio
async def test_bare_number_in_prose_is_not_a_rate_limit():
    """A row count named 429 is not evidence of an HTTP rate limit."""
    error = RuntimeError("processed 429 rows")

    details = classify_error(error)
    attempts, delays = await _run_raising(error)

    assert details.error_type != ErrorType.API_RATE_LIMIT
    assert attempts == 1
    assert delays == []


@pytest.mark.parametrize("message", ["HTTP 429", "status 429"])
@pytest.mark.asyncio
async def test_explicit_status_in_text_is_still_a_rate_limit(message):
    """Text that names an HTTP status explicitly keeps its retry policy."""
    error = RuntimeError(message)

    details = classify_error(error)
    attempts, delays = await _run_raising(error)

    assert details.error_type == ErrorType.API_RATE_LIMIT
    assert attempts == 2
    assert len(delays) == 1


@pytest.mark.asyncio
async def test_insufficient_quota_is_not_retried():
    """A quota error keeps its auth classification and is not retried."""
    error = sdk_status_error(
        openai.RateLimitError,
        429,
        message="quota exceeded",
        body={"error": {"code": "insufficient_quota", "message": "quota exhausted"}},
    )

    details = classify_error(error)
    attempts, delays = await _run_raising(error)

    assert details.error_type == ErrorType.API_AUTH_ERROR
    assert "quota exhausted" in details.user_message.lower()
    assert attempts == 1
    assert delays == []


def _real_rate_limit_error(retry_after: str) -> openai.RateLimitError:
    """Build a real SDK rate-limit error around a real HTTP response."""
    return sdk_status_error(
        openai.RateLimitError,
        429,
        message="rate limited",
        headers={"Retry-After": retry_after},
    )


@pytest.mark.parametrize("header", ["nan", "inf", "-5", "", "abc", "1e999"])
@pytest.mark.asyncio
async def test_unusable_retry_after_falls_back_to_normal_backoff(header):
    """nan, inf, negative, empty, and absurd headers must not hang the retry."""
    config = RetryConfig(
        max_attempts=2,
        base_delay=2.0,
        max_delay=10.0,
        exponential_base=2.0,
        jitter=False,
    )
    error = _real_rate_limit_error(header)

    assert retry_after_seconds({"Retry-After": header}) is None
    attempts, delays = await _run_raising(error, config)

    assert attempts == 2
    assert delays == [2.0]


@pytest.mark.parametrize(("header", "expected_delay"), [("3", 3.0), ("120", 30.0), ("30", 30.0)])
@pytest.mark.asyncio
async def test_usable_retry_after_sets_the_delay(header, expected_delay):
    """A finite positive header sets the delay and is capped at 30 seconds."""
    config = RetryConfig(
        max_attempts=2,
        base_delay=2.0,
        max_delay=10.0,
        exponential_base=2.0,
        jitter=False,
    )
    error = _real_rate_limit_error(header)

    attempts, delays = await _run_raising(error, config)

    assert attempts == 2
    assert delays == [expected_delay]
