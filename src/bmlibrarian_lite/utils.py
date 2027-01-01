# BMLibrarian Lite - Biomedical Literature Research Tool
# Copyright (C) 2024-2025 Dr Horst Herb
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
Utility functions for BMLibrarian Lite.

Provides common utilities including:
- Retry logic with exponential backoff for network operations
- Tenacity-based retry decorators for LLM API calls
- Performance metrics collection
- Timing utilities

Usage:
    from bmlibrarian_lite.utils import retry_with_backoff, MetricsCollector

    # Retry decorator
    @retry_with_backoff(max_retries=3)
    def fetch_data():
        return requests.get(url)

    # Tenacity-based retry for LLM calls
    @llm_retry()
    def call_llm():
        return client.chat(messages)

    # Metrics collection
    metrics = MetricsCollector()
    with metrics.timer("operation"):
        do_something()
    print(metrics.get_statistics())
"""

import functools
import logging
import random
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Callable, Generator, TypeVar
from urllib.parse import urlparse

import requests

from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential_jitter,
    retry_if_exception_type,
    before_sleep_log,
    RetryError,
)

from .constants import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BASE_DELAY,
    DEFAULT_RETRY_MAX_DELAY,
    DEFAULT_RETRY_JITTER_FACTOR,
)
from .exceptions import (
    NetworkError,
    RetryExhaustedError,
    APIError,
    JSONParseError,
    LLMError,
    RefusedResponseError,
    TruncatedResponseError,
)

if TYPE_CHECKING:
    from .data_models import EvaluationErrorCode

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: Set by :func:`llm_retry` for the attempts after an unreadable reply, so the
#: agent's chat adds bmlib's ``JSON_CORRECTION_NOTE`` instead of re-sending the
#: identical request (#761). Per thread, so parallel workers do not share it.
_JSON_CORRECTION_DUE: ContextVar[bool] = ContextVar("json_correction_due", default=False)


def json_correction_due() -> bool:
    """Whether the current :func:`llm_retry` attempt follows an unreadable reply.

    Returns:
        True once an attempt of the enclosing call raised ``JSONParseError``
        under ``retry_on_json_error``; it stays true for the call's later
        attempts, whatever they answer.
    """
    return _JSON_CORRECTION_DUE.get()


# =============================================================================
# Retry Logic
# =============================================================================


def _calculate_delay_with_jitter(
    base_delay: float,
    attempt: int,
    exponential_base: float,
    max_delay: float,
    jitter_factor: float,
) -> float:
    """
    Calculate retry delay with exponential backoff and jitter.

    Jitter adds randomness to prevent thundering herd effects when
    multiple clients retry simultaneously after a failure.

    Args:
        base_delay: Initial delay in seconds
        attempt: Current attempt number (0-indexed)
        exponential_base: Multiplier for delay increase
        max_delay: Maximum delay cap
        jitter_factor: Amount of randomness (0.0 to 1.0)

    Returns:
        Calculated delay in seconds with jitter applied
    """
    # Calculate base exponential delay
    delay = min(base_delay * (exponential_base ** attempt), max_delay)

    # Apply jitter: delay * (1 - jitter_factor) to delay * (1 + jitter_factor)
    jitter_range = delay * jitter_factor
    jitter = random.uniform(-jitter_range, jitter_range)

    return max(0.0, delay + jitter)


def retry_with_backoff(
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    exponential_base: float = 2.0,
    jitter_factor: float = DEFAULT_RETRY_JITTER_FACTOR,
    retryable_exceptions: tuple[type[Exception], ...] = (
        ConnectionError,
        TimeoutError,
        OSError,
    ),
    on_retry: Callable[[int, Exception, float], None] | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Decorator for retrying operations with exponential backoff and jitter.

    Automatically retries failed operations with increasing delays between
    attempts. Useful for network operations that may fail due to transient
    issues.

    Jitter is applied to prevent thundering herd effects when multiple
    clients retry simultaneously after a shared failure (e.g., server restart).

    Args:
        max_retries: Maximum number of retry attempts (default: 3)
        base_delay: Initial delay in seconds (default: 1.0)
        max_delay: Maximum delay between retries (default: 10.0)
        exponential_base: Multiplier for delay increase (default: 2.0)
        jitter_factor: Amount of randomness to add to delays (default: 0.2)
                      Value of 0.2 means delay varies by +/- 20%
        retryable_exceptions: Tuple of exceptions that trigger retry
        on_retry: Optional callback called on each retry (attempt, error, delay)

    Returns:
        Decorated function with retry logic

    Raises:
        RetryExhaustedError: When all retry attempts fail

    Example:
        @retry_with_backoff(max_retries=3, base_delay=1.0)
        def fetch_pubmed_articles(pmids: list[str]) -> list[dict]:
            '''Fetch articles with automatic retry on network errors.'''
            return client.fetch_details(pmids)

        # Custom retry callback for logging
        def log_retry(attempt, error, delay):
            print(f"Attempt {attempt} failed: {error}, retrying in {delay}s")

        @retry_with_backoff(max_retries=5, on_retry=log_retry)
        def fetch_with_logging():
            ...

        # Disable jitter for deterministic behavior in tests
        @retry_with_backoff(jitter_factor=0.0)
        def fetch_deterministic():
            ...
    """
    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            last_exception: Exception | None = None

            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except retryable_exceptions as e:
                    last_exception = e

                    if attempt < max_retries:
                        # Calculate delay with exponential backoff and jitter
                        delay = _calculate_delay_with_jitter(
                            base_delay=base_delay,
                            attempt=attempt,
                            exponential_base=exponential_base,
                            max_delay=max_delay,
                            jitter_factor=jitter_factor,
                        )

                        logger.warning(
                            f"{func.__name__} failed (attempt {attempt + 1}/{max_retries + 1}), "
                            f"retrying in {delay:.1f}s: {e}"
                        )

                        # Call optional retry callback
                        if on_retry:
                            on_retry(attempt + 1, e, delay)

                        time.sleep(delay)
                    else:
                        logger.error(
                            f"{func.__name__} failed after {max_retries + 1} attempts: {e}"
                        )

            # All retries exhausted
            raise RetryExhaustedError(
                f"{func.__name__} failed after {max_retries + 1} attempts",
                attempts=max_retries + 1,
                last_error=last_exception,
            )

        return wrapper
    return decorator


def retry_async_with_backoff(
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    exponential_base: float = 2.0,
    jitter_factor: float = DEFAULT_RETRY_JITTER_FACTOR,
    retryable_exceptions: tuple[type[Exception], ...] = (
        ConnectionError,
        TimeoutError,
        OSError,
    ),
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Async version of retry_with_backoff decorator.

    Same functionality as retry_with_backoff but for async functions.
    Includes jitter to prevent thundering herd effects.

    Args:
        max_retries: Maximum number of retry attempts (default: 3)
        base_delay: Initial delay in seconds (default: 1.0)
        max_delay: Maximum delay between retries (default: 10.0)
        exponential_base: Multiplier for delay increase (default: 2.0)
        jitter_factor: Amount of randomness to add to delays (default: 0.2)
        retryable_exceptions: Tuple of exceptions that trigger retry

    Example:
        @retry_async_with_backoff(max_retries=3)
        async def fetch_data():
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    return await response.json()
    """
    import asyncio

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> T:
            last_exception: Exception | None = None

            for attempt in range(max_retries + 1):
                try:
                    return await func(*args, **kwargs)
                except retryable_exceptions as e:
                    last_exception = e

                    if attempt < max_retries:
                        # Calculate delay with exponential backoff and jitter
                        delay = _calculate_delay_with_jitter(
                            base_delay=base_delay,
                            attempt=attempt,
                            exponential_base=exponential_base,
                            max_delay=max_delay,
                            jitter_factor=jitter_factor,
                        )

                        logger.warning(
                            f"{func.__name__} failed (attempt {attempt + 1}), "
                            f"retrying in {delay:.1f}s: {e}"
                        )

                        await asyncio.sleep(delay)

            raise RetryExhaustedError(
                f"{func.__name__} failed after {max_retries + 1} attempts",
                attempts=max_retries + 1,
                last_error=last_exception,
            )

        return wrapper
    return decorator


# =============================================================================
# Tenacity-Based LLM Retry Logic
# =============================================================================


# Define retryable exception types for LLM operations
LLM_RETRYABLE_EXCEPTIONS = (
    ConnectionError,
    TimeoutError,
    OSError,
    APIError,
)

# JSON parse errors should NOT be retried by default (LLM needs different prompting)
# But can be enabled if needed


def llm_retry(
    max_retries: int = DEFAULT_MAX_RETRIES,
    initial_delay: float = DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = DEFAULT_RETRY_MAX_DELAY,
    jitter: float = 1.0,
    retry_on_json_error: bool = False,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """
    Tenacity-based retry decorator for LLM API calls.

    Provides robust retry logic with exponential backoff and jitter,
    specifically designed for LLM API operations. Uses the tenacity library
    for more sophisticated retry handling.

    Args:
        max_retries: Maximum number of retry attempts (default: 3)
        initial_delay: Initial delay in seconds (default: 1.0)
        max_delay: Maximum delay between retries (default: 10.0)
        jitter: Jitter in seconds to add randomness (default: 1.0)
        retry_on_json_error: Whether to retry on JSON parse errors (default:
            False). The attempts after one ask with bmlib's
            ``JSON_CORRECTION_NOTE`` (:func:`json_correction_due`), never the
            identical request again (#761).

    Returns:
        Decorated function with retry logic

    Raises:
        RetryExhaustedError: When all retry attempts fail

    Example:
        @llm_retry(max_retries=3)
        def score_document(doc):
            response = llm_client.chat(messages)
            return parse_response(response)

        # With JSON retry enabled
        @llm_retry(retry_on_json_error=True)
        def extract_citations(doc):
            response = llm_client.chat(messages)
            return json.loads(response)
    """
    # Build the exception types to retry
    retry_exceptions: tuple[type[Exception], ...] = LLM_RETRYABLE_EXCEPTIONS
    if retry_on_json_error:
        retry_exceptions = retry_exceptions + (JSONParseError,)

    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        # Create the tenacity retry wrapper
        @retry(
            stop=stop_after_attempt(max_retries + 1),
            wait=wait_exponential_jitter(
                initial=initial_delay,
                max=max_delay,
                jitter=jitter,
            ),
            retry=retry_if_exception_type(retry_exceptions),
            before_sleep=before_sleep_log(logger, logging.WARNING),
            reraise=False,  # Don't reraise - we handle it ourselves
        )
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            try:
                return func(*args, **kwargs)
            except JSONParseError:
                # Read only by a later attempt, which only retry_on_json_error makes
                _JSON_CORRECTION_DUE.set(True)
                raise

        # Add a wrapper to convert RetryError to our custom exception
        @functools.wraps(func)
        def outer_wrapper(*args: Any, **kwargs: Any) -> T:
            # Each call starts uncorrected; a nested call's flag ends with it
            token = _JSON_CORRECTION_DUE.set(False)
            try:
                return wrapper(*args, **kwargs)
            except RetryError as e:
                # Extract the last exception from the retry attempts
                last_exception = e.last_attempt.exception()
                raise RetryExhaustedError(
                    f"{func.__name__} failed after {max_retries + 1} attempts",
                    attempts=max_retries + 1,
                    last_error=last_exception,
                ) from e
            finally:
                _JSON_CORRECTION_DUE.reset(token)

        return outer_wrapper

    return decorator


def is_retryable_exception(exc: Exception) -> bool:
    """
    Check if an exception is retryable.

    Args:
        exc: The exception to check

    Returns:
        True if the exception should trigger a retry

    Example:
        try:
            response = llm_client.chat(messages)
        except Exception as e:
            if is_retryable_exception(e):
                # Retry the operation
                ...
    """
    # Check for known retryable exception types
    if isinstance(exc, LLM_RETRYABLE_EXCEPTIONS):
        return True

    # Check for APIError with retryable flag
    if isinstance(exc, APIError) and exc.is_retryable:
        return True

    # Check for common HTTP error patterns in error messages
    error_msg = str(exc).lower()
    retryable_patterns = [
        "timeout",
        "connection reset",
        "connection refused",
        "rate limit",
        "429",  # Too Many Requests
        "500",  # Internal Server Error
        "502",  # Bad Gateway
        "503",  # Service Unavailable
        "504",  # Gateway Timeout
    ]
    return any(pattern in error_msg for pattern in retryable_patterns)


def classify_llm_exception(exc: BaseException) -> "EvaluationErrorCode":
    """
    Classify an exception into an EvaluationErrorCode.

    Args:
        exc: The exception to classify

    Returns:
        Appropriate EvaluationErrorCode for the exception

    Example:
        try:
            response = llm_client.chat(messages)
        except Exception as e:
            error_code = classify_llm_exception(e)
            return ScoredDocument(score=error_code.value, ...)
    """
    from .data_models import EvaluationErrorCode

    # Check specific exception types first
    if isinstance(exc, JSONParseError):
        return EvaluationErrorCode.JSON_PARSE_ERROR

    if isinstance(exc, TruncatedResponseError):
        if exc.retry_failure is not None:  # the retry's outage, not a long answer (#842)
            return classify_analysis_exception(exc.retry_failure)
        return EvaluationErrorCode.RESPONSE_TOO_LARGE

    if isinstance(exc, RefusedResponseError):
        return EvaluationErrorCode.MODEL_REFUSED

    if isinstance(exc, APIError):
        if exc.status_code == 401 or exc.status_code == 403:
            return EvaluationErrorCode.API_AUTH_ERROR
        if exc.status_code == 429:
            return EvaluationErrorCode.API_RATE_LIMIT
        if exc.status_code and exc.status_code >= 500:
            return EvaluationErrorCode.API_SERVER_ERROR
        # No usable status code (None, or a 4xx without a specific handler):
        # inspect the message before assuming a connection error. Otherwise an
        # auth/rate-limit/timeout APIError is mislabeled as a connection error,
        # and the message heuristics further below are unreachable for any
        # APIError because this branch returns first.
        msg = str(exc).lower()
        if "rate limit" in msg or "429" in msg:
            return EvaluationErrorCode.API_RATE_LIMIT
        if "timeout" in msg or "timed out" in msg:
            return EvaluationErrorCode.API_TIMEOUT
        if "auth" in msg or "unauthorized" in msg or "401" in msg or "403" in msg:
            return EvaluationErrorCode.API_AUTH_ERROR
        if "server error" in msg or "500" in msg or "502" in msg or "503" in msg:
            return EvaluationErrorCode.API_SERVER_ERROR
        return EvaluationErrorCode.API_CONNECTION_ERROR

    if isinstance(exc, RetryExhaustedError):
        return EvaluationErrorCode.RETRY_EXHAUSTED

    if isinstance(exc, TimeoutError):
        return EvaluationErrorCode.API_TIMEOUT

    if isinstance(exc, (ConnectionError, OSError)):
        return EvaluationErrorCode.API_CONNECTION_ERROR

    # The SDKs' own status errors (anthropic, ollama) are not APIError
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            return EvaluationErrorCode.API_AUTH_ERROR
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            return EvaluationErrorCode.API_RATE_LIMIT
        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return EvaluationErrorCode.API_SERVER_ERROR

    # Check error message patterns
    error_msg = str(exc).lower()

    if "timeout" in error_msg:
        return EvaluationErrorCode.API_TIMEOUT

    if "rate limit" in error_msg or "429" in error_msg:
        return EvaluationErrorCode.API_RATE_LIMIT

    if "json" in error_msg or "parse" in error_msg:
        return EvaluationErrorCode.JSON_PARSE_ERROR

    if "empty" in error_msg and "response" in error_msg:
        return EvaluationErrorCode.EMPTY_RESPONSE

    if "auth" in error_msg or "401" in error_msg or "403" in error_msg:
        return EvaluationErrorCode.API_AUTH_ERROR

    if "connect" in error_msg or "connection" in error_msg:
        return EvaluationErrorCode.API_CONNECTION_ERROR

    return EvaluationErrorCode.UNKNOWN_ERROR


#: The exceptions that mean this code is wrong, not that a source failed.
#: They arrive at the same ``except`` as a provider failure, so they have to
#: be told apart by type before anything reads their message.
_SHAPE_ERRORS = (KeyError, AttributeError, TypeError, IndexError)

#: The hosts that are given an NCBI API key, and so are the only ones whose
#: 400 can mean the key was refused (#196). Every other source answers 400
#: for a request it could not parse -- a malformed DOI to CrossRef, say --
#: and telling that reader to check an API key the source never saw is
#: advice they cannot act on (#335).
_KEYED_HOSTS = ("ncbi.nlm.nih.gov", "eutils.ncbi.nlm.nih.gov")

#: The statuses a source answers when it refuses the credentials it was
#: given. PubMed answers 400 for a key it does not accept, not 401 (#196),
#: so a 400 is read as a refused key -- but only from a host in
#: ``_KEYED_HOSTS``, because every other source answers 400 for a request it
#: could not parse, and a reader sent to check an API key that source never
#: saw has been given advice they cannot act on (#335).
_REFUSED_CREDENTIAL_STATUSES = (
    HTTPStatus.BAD_REQUEST,
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
)


def classify_analysis_exception(exc: BaseException) -> "EvaluationErrorCode":
    """Classify anything a stage of the analysis raised, wrapper or not.

    :func:`classify_llm_exception` answers ``RETRY_EXHAUSTED`` for the wrapper
    ``llm_retry`` puts around every provider failure, which is the one thing
    the user cannot act on. Every caller that wants the failure rather than
    the wrapper wrote the same two-branch expression; this is it, once.

    Args:
        exc: Whatever the stage raised. ``BaseException``, because a done
            callback that only caught ``Exception`` let the document out
            with no outcome at all (#333).

    Returns:
        The code classifying the failure retrying was spent on, for spent
        retries; otherwise the code classifying the exception itself.
    """
    from .data_models import EvaluationErrorCode

    if isinstance(exc, RetryExhaustedError):
        return classify_exhausted_retries(exc)
    if isinstance(exc, requests.RequestException):
        return classify_request_exception(exc)
    if isinstance(exc, TypeError) and "resolve authentication method" in str(exc):
        # The anthropic SDK's answer to no key at all: not our type error
        return EvaluationErrorCode.API_AUTH_ERROR
    if isinstance(exc, _SHAPE_ERRORS):
        # Enumerated before the message heuristics below can reach them.
        # A ``KeyError`` from our own parser fell through to "json" in
        # ``str(exc)`` and was reported as the source's unreadable answer,
        # with "try again later" advice that will never work. Narrowing a
        # catch-all moves this work into the body; this is that work.
        return EvaluationErrorCode.INTERNAL_ERROR
    return classify_llm_exception(exc)


def classify_request_exception(
    exc: "requests.RequestException",
) -> "EvaluationErrorCode":
    """Classify a failed HTTP request by what the source did, not by its type.

    Every ``requests`` exception inherits from ``OSError``, so
    :func:`classify_llm_exception` answered ``API_CONNECTION_ERROR`` for all
    of them -- a throttled PubMed, a refused NCBI key and an unplugged cable
    alike -- and the reader was advised to check their internet connection
    for a rate limit they need only wait out.

    Args:
        exc: What the request raised, after its retries.

    Returns:
        The code for the HTTP status the source answered with, where it
        answered at all; otherwise the code for the transport failure.
    """
    from .data_models import EvaluationErrorCode

    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            return EvaluationErrorCode.API_RATE_LIMIT
        if status in _REFUSED_CREDENTIAL_STATUSES and (
            status != HTTPStatus.BAD_REQUEST or _is_keyed_host(exc)
        ):
            return EvaluationErrorCode.API_AUTH_ERROR
        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            return EvaluationErrorCode.API_SERVER_ERROR
        return EvaluationErrorCode.INVALID_RESPONSE_FORMAT
    if isinstance(exc, requests.Timeout):
        return EvaluationErrorCode.API_TIMEOUT
    if isinstance(exc, requests.ConnectionError):
        return EvaluationErrorCode.API_CONNECTION_ERROR
    if isinstance(exc, requests.JSONDecodeError):
        return EvaluationErrorCode.JSON_PARSE_ERROR
    if isinstance(
        exc, (requests.exceptions.ContentDecodingError, requests.exceptions.ChunkedEncodingError)
    ):
        return EvaluationErrorCode.INVALID_RESPONSE_FORMAT
    if isinstance(
        exc,
        (
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
            requests.exceptions.InvalidURL,
            requests.exceptions.URLRequired,
        ),
    ):
        # A URL this code built and got wrong. Not the source's doing.
        return EvaluationErrorCode.INTERNAL_ERROR
    # Deliberately *not* ``classify_llm_exception``: that is the ``OSError``
    # blanket this function exists to escape, and falling back into it put
    # "Failed to connect to API. Check the internet connection" on an answer
    # we simply could not read.
    return EvaluationErrorCode.UNKNOWN_ERROR


def _is_keyed_host(exc: "requests.RequestException") -> bool:
    """Whether the failed request went to a host this build sends a key to.

    Args:
        exc: The failed request.

    Returns:
        True when the URL names an NCBI host. A URL we cannot read answers
        False: an unidentified source is not assumed to hold a credential,
        because the advice that follows names one the reader may not have.
    """
    for carrier in (getattr(exc, "response", None), getattr(exc, "request", None)):
        url = getattr(carrier, "url", None)
        if isinstance(url, str):
            host = urlparse(url).hostname or ""
            if any(host == keyed or host.endswith(f".{keyed}") for keyed in _KEYED_HOSTS):
                return True
    return False


def classify_exhausted_retries(exc: RetryExhaustedError) -> "EvaluationErrorCode":
    """Classify spent retries by the failure they were spent on.

    ``llm_retry`` retries every provider failure there is -- a refused key, a
    rate limit, an unreachable host, a 5xx -- so in practice each one reaches
    an agent as :class:`RetryExhaustedError`. Recording that wrapper as the
    cause tells the user only that retrying did not help, which is the one
    thing they cannot act on: the advice degrades to "try again later" for an
    outage whose fix is to start Ollama, and for a key whose fix is Settings.
    The wrapper keeps the exception it gave up on; this reads it.

    Args:
        exc: The spent retries, carrying the failure they were spent on.

    Returns:
        The code classifying ``exc.last_error``, or ``RETRY_EXHAUSTED`` when
        the wrapper carries nothing to classify.

    Example:
        try:
            result = self._score_with_retry(messages)
        except RetryExhaustedError as e:
            error_code = classify_exhausted_retries(e)
    """
    from .data_models import EvaluationErrorCode

    if exc.last_error is None:
        return EvaluationErrorCode.RETRY_EXHAUSTED
    # Back through the full classifier, not straight to the model one: a
    # wrapped ``requests`` failure would otherwise hit the ``OSError``
    # blanket and a throttled source would read as a broken connection
    # again, one layer of retry-wrapping later.
    return classify_analysis_exception(exc.last_error)


# =============================================================================
# Performance Metrics
# =============================================================================


@dataclass
class TimingMetric:
    """Individual timing measurement."""

    name: str
    start_time: float
    end_time: float | None = None
    duration: float | None = None

    def stop(self) -> float:
        """Stop the timer and return duration."""
        self.end_time = time.perf_counter()
        self.duration = self.end_time - self.start_time
        return self.duration


@dataclass
class MetricStats:
    """Statistics for a collection of measurements."""

    count: int = 0
    total: float = 0.0
    min_value: float = float("inf")
    max_value: float = float("-inf")
    values: list[float] = field(default_factory=list)

    @property
    def mean(self) -> float:
        """Calculate mean value."""
        return self.total / self.count if self.count > 0 else 0.0

    @property
    def median(self) -> float:
        """Calculate median value."""
        if not self.values:
            return 0.0
        sorted_values = sorted(self.values)
        n = len(sorted_values)
        mid = n // 2
        if n % 2 == 0:
            return (sorted_values[mid - 1] + sorted_values[mid]) / 2
        return sorted_values[mid]

    def add(self, value: float) -> None:
        """Add a new measurement."""
        self.count += 1
        self.total += value
        self.min_value = min(self.min_value, value)
        self.max_value = max(self.max_value, value)
        self.values.append(value)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "count": self.count,
            "mean": round(self.mean, 4),
            "min": round(self.min_value, 4) if self.count > 0 else None,
            "max": round(self.max_value, 4) if self.count > 0 else None,
            "median": round(self.median, 4) if self.count > 0 else None,
            "total": round(self.total, 4),
        }


class MetricsCollector:
    """
    Thread-safe metrics collector for performance monitoring.

    Provides timing measurements, counters, and statistics for
    monitoring application performance. All operations are thread-safe,
    making it suitable for use in multi-threaded or concurrent applications.

    Thread Safety:
        All public methods are protected by a reentrant lock, ensuring
        safe access from multiple threads. The lock is reentrant to allow
        nested timer contexts without deadlocking.

    Usage:
        metrics = MetricsCollector()

        # Time an operation
        with metrics.timer("pubmed_search"):
            results = search_agent.search(question)

        # Record a count
        metrics.increment("documents_processed", len(documents))

        # Record a value
        metrics.record("relevance_score", 4.5)

        # Get statistics
        stats = metrics.get_statistics()
        print(stats["pubmed_search"])  # {'count': 1, 'mean': 2.3, ...}

    Example:
        # Real-world usage in a search workflow
        metrics = MetricsCollector()

        with metrics.timer("total_workflow"):
            with metrics.timer("query_conversion"):
                query = convert_query(question)

            with metrics.timer("pubmed_search"):
                results = search_pubmed(query)
            metrics.increment("documents_found", len(results))

            with metrics.timer("scoring"):
                for doc in results:
                    score = score_document(doc)
                    metrics.record("document_score", score)

        # Report
        print(metrics.summary())

    Thread-safe example:
        import threading

        metrics = MetricsCollector()

        def worker(worker_id: int):
            with metrics.timer(f"worker_{worker_id}"):
                # Do work
                metrics.increment("tasks_completed")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        print(metrics.get_counter("tasks_completed"))  # 10
    """

    def __init__(self) -> None:
        """Initialize the thread-safe metrics collector."""
        # Use RLock for reentrant locking (allows nested timer contexts)
        self._lock = threading.RLock()
        self._timers: dict[str, MetricStats] = defaultdict(MetricStats)
        self._counters: dict[str, int] = defaultdict(int)
        self._values: dict[str, MetricStats] = defaultdict(MetricStats)
        self._active_timers: dict[str, TimingMetric] = {}
        self._start_time = datetime.now()

    @contextmanager
    def timer(self, name: str) -> Generator[TimingMetric, None, None]:
        """
        Context manager for timing operations.

        Thread-safe: Uses internal locking for concurrent access.

        Args:
            name: Name of the operation being timed

        Yields:
            TimingMetric object (can be ignored)

        Example:
            with metrics.timer("embedding_generation"):
                embeddings = embed(texts)
        """
        metric = TimingMetric(name=name, start_time=time.perf_counter())

        with self._lock:
            self._active_timers[name] = metric

        try:
            yield metric
        finally:
            duration = metric.stop()
            with self._lock:
                self._timers[name].add(duration)
                if name in self._active_timers:
                    del self._active_timers[name]

            logger.debug(f"[METRICS] {name}: {duration:.3f}s")

    def start_timer(self, name: str) -> None:
        """
        Start a named timer manually.

        Thread-safe: Uses internal locking for concurrent access.
        Use stop_timer() to end the timing.

        Args:
            name: Name of the timer
        """
        with self._lock:
            self._active_timers[name] = TimingMetric(
                name=name,
                start_time=time.perf_counter()
            )

    def stop_timer(self, name: str) -> float:
        """
        Stop a named timer and record the duration.

        Thread-safe: Uses internal locking for concurrent access.

        Args:
            name: Name of the timer

        Returns:
            Duration in seconds

        Raises:
            KeyError: If timer was not started
        """
        with self._lock:
            if name not in self._active_timers:
                raise KeyError(f"Timer '{name}' was not started")

            metric = self._active_timers[name]
            duration = metric.stop()
            self._timers[name].add(duration)
            del self._active_timers[name]

        logger.debug(f"[METRICS] {name}: {duration:.3f}s")
        return duration

    def increment(self, name: str, value: int = 1) -> None:
        """
        Increment a counter.

        Thread-safe: Uses internal locking for concurrent access.

        Args:
            name: Counter name
            value: Amount to increment (default: 1)

        Example:
            metrics.increment("documents_processed")
            metrics.increment("api_calls", 3)
        """
        with self._lock:
            self._counters[name] += value
            current = self._counters[name]
        logger.debug(f"[METRICS] {name} += {value} (total: {current})")

    def decrement(self, name: str, value: int = 1) -> None:
        """
        Decrement a counter.

        Thread-safe: Uses internal locking for concurrent access.

        Args:
            name: Counter name
            value: Amount to decrement (default: 1)
        """
        with self._lock:
            self._counters[name] -= value

    def record(self, name: str, value: float) -> None:
        """
        Record a numerical value for statistics.

        Thread-safe: Uses internal locking for concurrent access.

        Args:
            name: Metric name
            value: Value to record

        Example:
            metrics.record("relevance_score", 4.5)
            metrics.record("embedding_dimension", 384)
        """
        with self._lock:
            self._values[name].add(value)
        logger.debug(f"[METRICS] {name} = {value}")

    def get_counter(self, name: str) -> int:
        """
        Get current counter value.

        Thread-safe: Uses internal locking for concurrent access.
        """
        with self._lock:
            return self._counters.get(name, 0)

    def get_timer_stats(self, name: str) -> dict[str, Any] | None:
        """
        Get statistics for a timer.

        Thread-safe: Uses internal locking for concurrent access.
        """
        with self._lock:
            if name in self._timers:
                return self._timers[name].to_dict()
            return None

    def get_value_stats(self, name: str) -> dict[str, Any] | None:
        """
        Get statistics for a recorded value.

        Thread-safe: Uses internal locking for concurrent access.
        """
        with self._lock:
            if name in self._values:
                return self._values[name].to_dict()
            return None

    def get_statistics(self) -> dict[str, Any]:
        """
        Get all collected statistics.

        Thread-safe: Uses internal locking for concurrent access.
        Returns a snapshot of current statistics.

        Returns:
            Dictionary with all metrics organized by type

        Example:
            stats = metrics.get_statistics()
            # {
            #     'timers': {'pubmed_search': {'count': 5, 'mean': 2.3, ...}},
            #     'counters': {'documents_processed': 150},
            #     'values': {'relevance_score': {'count': 50, 'mean': 3.2, ...}},
            #     'duration_seconds': 45.2
            # }
        """
        with self._lock:
            return {
                "timers": {k: v.to_dict() for k, v in self._timers.items()},
                "counters": dict(self._counters),
                "values": {k: v.to_dict() for k, v in self._values.items()},
                "duration_seconds": (datetime.now() - self._start_time).total_seconds(),
            }

    def summary(self) -> str:
        """
        Generate a human-readable summary.

        Thread-safe: Uses internal locking for concurrent access.

        Returns:
            Formatted string with all metrics

        Example:
            print(metrics.summary())
            # === Performance Metrics ===
            # Timers:
            #   pubmed_search: 5 calls, mean=2.34s, min=1.2s, max=4.5s
            # Counters:
            #   documents_processed: 150
            # ...
        """
        with self._lock:
            lines = ["=== Performance Metrics ==="]

            # Timers
            if self._timers:
                lines.append("\nTimers:")
                for name, stats in sorted(self._timers.items()):
                    lines.append(
                        f"  {name}: {stats.count} calls, "
                        f"mean={stats.mean:.3f}s, "
                        f"min={stats.min_value:.3f}s, "
                        f"max={stats.max_value:.3f}s"
                    )

            # Counters
            if self._counters:
                lines.append("\nCounters:")
                for name, value in sorted(self._counters.items()):
                    lines.append(f"  {name}: {value}")

            # Values
            if self._values:
                lines.append("\nRecorded Values:")
                for name, stats in sorted(self._values.items()):
                    lines.append(
                        f"  {name}: {stats.count} samples, "
                        f"mean={stats.mean:.3f}, "
                        f"min={stats.min_value:.3f}, "
                        f"max={stats.max_value:.3f}"
                    )

            # Duration
            duration = (datetime.now() - self._start_time).total_seconds()
            lines.append(f"\nTotal Duration: {duration:.1f}s")

            return "\n".join(lines)

    def reset(self) -> None:
        """
        Reset all metrics.

        Thread-safe: Uses internal locking for concurrent access.
        """
        with self._lock:
            self._timers.clear()
            self._counters.clear()
            self._values.clear()
            self._active_timers.clear()
            self._start_time = datetime.now()


# Global metrics instance for convenience
_global_metrics = MetricsCollector()


def get_metrics() -> MetricsCollector:
    """
    Get the global metrics collector instance.

    Returns:
        Global MetricsCollector instance

    Example:
        from bmlibrarian_lite.utils import get_metrics

        metrics = get_metrics()
        with metrics.timer("operation"):
            do_something()
    """
    return _global_metrics


def reset_metrics() -> None:
    """Reset the global metrics collector."""
    _global_metrics.reset()
