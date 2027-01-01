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
Custom exceptions for BMLibrarian Lite.

Provides a hierarchy of specific exception types for different failure modes,
enabling precise error handling and meaningful error messages.

Exception Hierarchy:
    LiteError (base)
    ├── LiteStorageError
    │   └── SQLiteError
    ├── EmbeddingError
    ├── ConfigurationError
    ├── NetworkError
    │   ├── SourceRequestError
    │   ├── SearchFailedError
    │   └── RetryExhaustedError
    └── LLMError
        ├── JSONParseError
        ├── APIError
        ├── QueryConversionError
        └── AnalysisFailedError

Usage:
    from bmlibrarian_lite.exceptions import SQLiteError

    try:
        storage.add_document(doc)
    except SQLiteError as e:
        logger.error(f"Storage operation failed: {e}")
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .data_models import (
        AnalysisShortfall,
        RequestFailure,
        RetrievalShortfall,
        SearchProvider,
    )


class LiteError(Exception):
    """
    Base exception for BMLibrarian Lite.

    All Lite-specific exceptions inherit from this class,
    allowing catch-all handling when needed.

    Example:
        try:
            do_something()
        except LiteError as e:
            logger.error(f"Lite operation failed: {e}")
    """

    pass


class LiteStorageError(LiteError):
    """
    Base exception for storage operations.

    Use more specific subclasses when the storage type is known.

    Example:
        try:
            storage.add_document(doc)
        except LiteStorageError as e:
            logger.error(f"Storage operation failed: {e}")
    """

    pass


class StoredResultUnreadableError(LiteStorageError):
    """A stored result exists but could not be read back.

    Kept apart from "no result stored": read as that, a benchmark whose
    stored summary was damaged invited the user to pay for it again.

    Example:
        try:
            result = runner.get_benchmark_result(run_id)
        except StoredResultUnreadableError as e:
            show_unreadable(e)
    """

    pass


class SQLiteError(LiteStorageError):
    """
    SQLite-specific storage error.

    Raised when SQLite operations fail, including:
    - Connection errors
    - Query execution failures
    - Schema issues

    Example:
        try:
            conn.execute("INSERT INTO ...", values)
        except sqlite3.Error as e:
            raise SQLiteError(f"Database insert failed: {e}") from e
    """

    pass


class EmbeddingError(LiteError):
    """
    Embedding generation error.

    Raised when FastEmbed operations fail, including:
    - Model loading failures
    - Embedding generation timeouts
    - Out-of-memory errors

    Example:
        try:
            embeddings = embedder.embed(texts)
        except Exception as e:
            raise EmbeddingError(f"Embedding generation failed: {e}") from e
    """

    pass


class ConfigurationError(LiteError):
    """
    Configuration validation or loading error.

    Raised when configuration is invalid or cannot be loaded:
    - Invalid parameter values
    - Missing required fields
    - File read/write errors

    Example:
        errors = config.validate()
        if errors:
            raise ConfigurationError(f"Invalid configuration: {', '.join(errors)}")
    """

    pass


class NetworkError(LiteError):
    """
    Network operation error.

    Raised when network requests fail, including:
    - PubMed API errors
    - Connection timeouts
    - HTTP errors

    Example:
        try:
            response = client.search(query)
        except (ConnectionError, TimeoutError) as e:
            raise NetworkError(f"PubMed search failed: {e}") from e
    """

    pass


class LLMError(LiteError):
    """
    LLM API error.

    Raised when LLM operations fail, including:
    - API authentication errors
    - Rate limiting
    - Model errors
    - Response parsing failures

    Example:
        try:
            response = llm_client.chat(messages)
        except Exception as e:
            raise LLMError(f"LLM request failed: {e}") from e
    """

    pass


class SourceRequestError(NetworkError):
    """A literature source could not answer a request (#247).

    Raised by the PubMed and Europe PMC clients when a request fails after its
    retries, the source answers with an error instead of a result, or its
    answer cannot be read or holds less than it counts. It is never an empty
    result: a source that failed is not a source with no evidence.

    Only the provider and a ``RequestFailure`` are kept, so the message cannot
    carry a URL, a request body or a response body -- all of which can hold
    the NCBI API key (#196). The message is for logs: text shown to the user
    comes from ``RetrievalShortfall.describe()``, which also covers a failed
    batch or page rather than a whole search.

    Example:
        try:
            result = client.search(query)
        except SourceRequestError as e:
            shortfall = RetrievalShortfall(e.provider, e.failure)
    """

    def __init__(self, provider: "SearchProvider", failure: "RequestFailure") -> None:
        """Initialize the source request error.

        Args:
            provider: The source that failed, PubMed or Europe PMC.
            failure: Why, reduced to its kind and HTTP status.
        """
        super().__init__(f"{provider.display_name} could not be searched ({failure.describe()})")
        self.provider = provider
        self.failure = failure


class SearchFailedError(NetworkError):
    """A search was left with nothing to proceed on because of failures (#247).

    A search that loses part of its sources proceeds on the rest and says what
    is missing. When the failures leave no documents at all, the honest answer
    is not "No documents found" -- nobody knows whether there are any -- so the
    search raises this instead.

    Example:
        raise SearchFailedError([RetrievalShortfall(provider, failure)])
    """

    def __init__(self, shortfalls: "Iterable[RetrievalShortfall]") -> None:
        """Initialize the search failed error.

        Args:
            shortfalls: What failed, at least one.

        Raises:
            ValueError: If there are no shortfalls: a failure that names
                nothing tells the user nothing.
        """
        # Imported here: search_failures imports requests, which this module
        # otherwise stays free of.
        from .search_failures import describe_search_shortfalls

        recorded = tuple(shortfalls)
        if not recorded:
            raise ValueError("A failed search names at least one shortfall")
        super().__init__(
            f"The search could not be completed: {describe_search_shortfalls(recorded)}."
        )
        self.shortfalls = recorded


class RetryExhaustedError(NetworkError):
    """
    All retry attempts exhausted.

    Raised when an operation fails after all retry attempts.
    Contains information about the number of attempts and last error.

    Example:
        raise RetryExhaustedError(
            f"Operation failed after {max_retries} attempts",
            attempts=max_retries,
            last_error=last_exception
        )
    """

    def __init__(
        self,
        message: str,
        attempts: int = 0,
        last_error: Exception | None = None,
    ) -> None:
        """
        Initialize retry exhausted error.

        Args:
            message: Error message
            attempts: Number of retry attempts made
            last_error: The last exception that occurred
        """
        super().__init__(message)
        self.attempts = attempts
        self.last_error = last_error


class JSONParseError(LLMError):
    """
    JSON parsing failed for LLM response.

    Raised when the LLM returns a response that cannot be parsed as JSON,
    including malformed JSON or unexpected response format.

    Example:
        raise JSONParseError(
            "Failed to parse scoring response",
            raw_response=llm_response,
        )
    """

    def __init__(
        self,
        message: str,
        raw_response: str | None = None,
    ) -> None:
        """
        Initialize JSON parse error.

        Args:
            message: Error message
            raw_response: The raw LLM response that failed to parse
        """
        super().__init__(message)
        self.raw_response = raw_response


class TruncatedResponseError(LLMError):
    """The model's answer reached its token limit, so it is incomplete.

    Raised after any retries with larger limits (#831): none where the
    model's capacity leaves no room, or when a retry failed.
    Asked again with the same limit, it is likely cut off again, each time
    paid, so a caller that would retry an unusable answer stops instead,
    unless ``retry_failure`` is set.

    Attributes:
        content: What the model wrote before the limit. It points at why it
            ran so long (a looping model, a prompt inviting a long answer,
            thinking that never ends); no part of it is read as the answer.
        retry_failure: Why asking again with a larger limit failed (a
            timeout, an outage), or ``None`` when the cut is final (still cut
            after its retries, or not asked again). A failed retry says
            nothing about whether the larger limit would have been enough:
            callers read it as that failure, never as a final cut (#842).
    """

    def __init__(
        self, message: str, content: str = "", retry_failure: BaseException | None = None
    ) -> None:
        """Initialize a cut-off answer error.

        Args:
            message: Error message: our own text and the model's answer,
                never the provider's error text unredacted
            content: What the model wrote before the limit
            retry_failure: Why asking again with a larger limit failed
        """
        super().__init__(message)
        self.content = content
        self.retry_failure = retry_failure


class OutputLimitExceededError(LLMError):
    """The provider refused a token limit past what the model can produce.

    Attributes:
        maximum: The model's maximum output, as the refusal stated it.
    """

    def __init__(self, message: str, maximum: int) -> None:
        """Initialize a refused-limit error.

        Args:
            message: Error message (our own text, never the provider's)
            maximum: The model's maximum output tokens
        """
        super().__init__(message)
        self.maximum = maximum


class RefusedResponseError(LLMError):
    """The model declined to answer (Anthropic's ``refusal`` stop reason).

    Asked again with the same request, it likely declines again, so it is
    never retried.
    """


class QueryConversionError(LLMError):
    """The model could not be asked to turn a question into a search query (#850).

    A failed request, not an unusable answer: that is searched as the
    question's keywords. The message is the reader's, naming the cause.
    """


class APIError(LLMError):
    """
    LLM API call failed.

    Raised when an LLM API call fails due to network issues, rate limiting,
    authentication errors, or other API-level failures.

    Example:
        raise APIError(
            "Anthropic API request failed",
            status_code=429,
            is_retryable=True,
        )
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        is_retryable: bool = True,
    ) -> None:
        """
        Initialize API error.

        Args:
            message: Error message
            status_code: HTTP status code if available
            is_retryable: Whether this error can be retried
        """
        super().__init__(message)
        self.status_code = status_code
        self.is_retryable = is_retryable


class AnalysisFailedError(LLMError):
    """A stage of the review was left with nothing because every document failed (#262).

    A review whose model could not read some of its documents proceeds on the
    rest and says what is missing. When every document failed, the honest
    answer is not "no documents scored 3 or higher" -- nobody knows what they
    would have scored -- so the stage raises this instead.

    Example:
        raise AnalysisFailedError(
            AnalysisShortfall(AnalysisStage.SCORING, 5, 5, (code,))
        )
    """

    def __init__(self, shortfall: "AnalysisShortfall") -> None:
        """Initialize the failed analysis.

        Args:
            shortfall: What the stage lost, and why. Every document it
                attempted must have failed.

        Raises:
            ValueError: If some documents survived. A stage that still has
                documents to proceed on has not failed, and reporting it as
                terminal would hide the ones that did survive.
        """
        if not shortfall.nothing_survived:
            raise ValueError(
                "A failed analysis lost every document it attempted; "
                "a partial loss is reported, not raised"
            )
        super().__init__(f"The review could not continue: {shortfall.describe()}")
        self.shortfall = shortfall
