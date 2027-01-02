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

"""Anthropic Claude API provider implementation.

This module provides the AnthropicProvider class for interacting with
Anthropic's Claude models via their API.
"""

import json
import logging
import os
import re
import time
from typing import Any, Optional

from .base import (
    BaseProvider,
    ModelMetadata,
    ModelPricing,
    ProviderCapabilities,
    describe_request_failure,
)
from ...constants import (
    ANTHROPIC_MODELS_PAGE_LIMIT,
    ANTHROPIC_NONSTREAMING_MAX_TOKENS,
    ANTHROPIC_RETIRED_MODEL_SUCCESSORS,
    anthropic_model_pricing,
)
from ..data_types import (
    STOP_REASON_MAX_TOKENS,
    STOP_REASON_REFUSAL,
    LLMMessage,
    LLMResponse,
    strip_thinking_tags,
)

from ...exceptions import OutputLimitExceededError

logger = logging.getLogger(__name__)

#: A 400's message when ``max_tokens`` passes the model's maximum, as the API
#: words it (2026-11-26): "max_tokens: 10000000 > 128000, which is the maximum
#: allowed number of output tokens for claude-haiku-5-5"
_OUTPUT_LIMIT_REFUSAL = re.compile(
    r"max_tokens: \d+ > (\d+), which is the maximum allowed number of output tokens"
)


def stated_output_maximum(error: Exception) -> int | None:
    """The model's maximum output a refused request stated, or None.

    Args:
        error: What the request raised.

    Returns:
        The maximum, when *error* is a 400 refusing the token limit as too
        large; None for anything else.
    """
    if getattr(error, "status_code", None) != 400:
        return None
    match = _OUTPUT_LIMIT_REFUSAL.search(str(error))
    return int(match.group(1)) if match else None

#: A Messages answer's ``stop_reason`` when the context window ran out mid-answer
ANTHROPIC_STOP_CONTEXT_EXCEEDED = "model_context_window_exceeded"
#: The ``stop_reason`` values this app knows the meaning of (``None``, from an
#: answer that names none, is passed on without a warning). ``pause_turn`` and
#: ``tool_use`` come only with tools, which this app never passes.
ANTHROPIC_KNOWN_STOP_REASONS = frozenset({
    "end_turn", "stop_sequence", STOP_REASON_MAX_TOKENS, STOP_REASON_REFUSAL,
    ANTHROPIC_STOP_CONTEXT_EXCEEDED,
})


def anthropic_stop_reason(stop_reason: str | None, output_tokens: object, max_tokens: int) -> str | None:
    """Why a Messages answer stopped, in ``LLMResponse.stop_reason``'s words.

    Args:
        stop_reason: The answer's own ``stop_reason``.
        output_tokens: How many tokens it generated.
        max_tokens: The token limit asked for.

    Returns:
        :data:`STOP_REASON_MAX_TOKENS` when the context window ran out, as
        the token limit does (Ollama's "length" covers both), or when a
        reason this app does not know came with the whole limit generated;
        otherwise the answer's own. An unknown one is logged (#637), so a
        new one is seen rather than failing every call.
    """
    if stop_reason == ANTHROPIC_STOP_CONTEXT_EXCEEDED:
        return STOP_REASON_MAX_TOKENS
    if stop_reason is None or stop_reason in ANTHROPIC_KNOWN_STOP_REASONS:
        return stop_reason
    logger.warning("Anthropic answer stopped for an unknown reason (%.40r)", stop_reason)
    # An answer that used its whole limit may be cut off, whatever the reason says
    if isinstance(output_tokens, int) and max_tokens > 0 and output_tokens >= max_tokens:
        return STOP_REASON_MAX_TOKENS
    return stop_reason


def current_anthropic_model(model: str) -> str:
    """Return the model to request for ``model``: itself, or a retired ID's successor.

    Args:
        model: A Claude model ID, as configured.

    Returns:
        ``model``, or the live successor
        ``ANTHROPIC_RETIRED_MODEL_SUCCESSORS`` names for it (logged).
    """
    successor = ANTHROPIC_RETIRED_MODEL_SUCCESSORS.get(model)
    if successor is None:
        return model
    logger.warning("Claude model %s is retired; requesting %s instead", model, successor)
    return successor


class AnthropicProvider(BaseProvider):
    """Anthropic Claude API provider.

    Provides access to Claude models via the Anthropic API. Requires an API key
    which can be provided directly or via the ANTHROPIC_API_KEY environment variable.

    Class Attributes:
        PROVIDER_NAME: "anthropic"
        DISPLAY_NAME: "Anthropic"
        CACHE_TTL: Cache time-to-live in seconds for model list.
    """

    PROVIDER_NAME = "anthropic"
    DISPLAY_NAME = "Anthropic"
    DESCRIPTION = "Claude models via Anthropic API"
    WEBSITE_URL = "https://console.anthropic.com"
    SETUP_INSTRUCTIONS = "Get API key from console.anthropic.com/account/keys"

    # Cache settings
    CACHE_TTL = 3600  # 1 hour

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        request_timeout_seconds: float | None = None,
        max_retries: int | None = None,
        **kwargs: object,
    ) -> None:
        """Initialize the Anthropic provider.

        Args:
            api_key: Anthropic API key. If not provided, uses ANTHROPIC_API_KEY env var.
            base_url: Optional custom base URL for API requests.
            request_timeout_seconds: Seconds to wait to connect and again for
                each read; None keeps the client's default.
            max_retries: How many times the client retries a failed request;
                None keeps the client's default.
            **kwargs: Additional configuration options.
        """
        # Get API key from environment if not provided
        resolved_api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        super().__init__(api_key=resolved_api_key, base_url=base_url, **kwargs)
        self._request_timeout_seconds = request_timeout_seconds
        self._max_retries = max_retries

        # Cache for API-fetched models
        self._models_cache: list[ModelMetadata] | None = None
        self._cache_timestamp: float = 0

    @property
    def is_local(self) -> bool:
        """Anthropic is a cloud-based API."""
        return False

    @property
    def is_free(self) -> bool:
        """Anthropic API has usage costs."""
        return False

    @property
    def requires_api_key(self) -> bool:
        """Anthropic requires an API key."""
        return True

    @property
    def api_key_env_var(self) -> str:
        """Environment variable for Anthropic API key."""
        return "ANTHROPIC_API_KEY"

    @property
    def default_base_url(self) -> str:
        """Default Anthropic API endpoint."""
        return "https://api.anthropic.com"

    @property
    def default_model(self) -> str:
        """Default Claude model."""
        return "claude-sonnet-5-5"

    def _get_client(self) -> object:
        """Get or create Anthropic client (lazy initialization).

        Returns:
            Anthropic client instance.

        Raises:
            ImportError: If anthropic package is not installed.
        """
        if self._client is None:
            try:
                import anthropic

                # Only pass base_url if it's different from default
                kwargs: dict[str, object] = {"api_key": self._api_key}
                if self._base_url and self._base_url != self.default_base_url:
                    kwargs["base_url"] = self._base_url
                if self._request_timeout_seconds is not None:
                    kwargs["timeout"] = self._request_timeout_seconds
                if self._max_retries is not None:
                    kwargs["max_retries"] = self._max_retries

                self._client = anthropic.Anthropic(**kwargs)
            except ImportError:
                raise ImportError(
                    "Anthropic package not installed. Install with: pip install anthropic"
                )
        return self._client

    def chat(
        self,
        messages: list[LLMMessage],
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        **kwargs: object,
    ) -> LLMResponse:
        """Send a chat completion request to Anthropic.

        Args:
            messages: List of conversation messages.
            model: Model ID to use. Defaults to ``default_model``. A retired
                ID this app shipped is sent as its successor
                (``ANTHROPIC_RETIRED_MODEL_SUCCESSORS``).
            temperature: Not sent. anthropic 1.x and 2.x take no
                ``temperature`` (a ``TypeError`` before any request) and
                Claude Opus 4.7 and later refuse it, so Claude samples at the
                API's defaults (#758, bmlib#705). Kept for the shared
                provider signature.
            max_tokens: Maximum tokens in the response. Past
                ``ANTHROPIC_NONSTREAMING_MAX_TOKENS`` the request streams.
            **kwargs: Additional parameters: ``json_mode``; ``top_p`` is not
                sent, for the reason ``temperature`` is not.

        Returns:
            LLMResponse with Claude's response.

        Raises:
            OutputLimitExceededError: A 400 stating the model's maximum output,
                which ``max_tokens`` exceeds (#831).
        """
        model = current_anthropic_model(model or self.default_model)
        client: Any = self._get_client()  # the SDK is imported lazily

        json_mode: bool = kwargs.get("json_mode", False)  # type: ignore

        # Separate system message (Anthropic API requirement)
        system_content = ""
        chat_messages = []
        for msg in messages:
            if msg.role == "system":
                system_content = msg.content
            else:
                chat_messages.append({"role": msg.role, "content": msg.content})

        # Build request kwargs
        request_kwargs: dict[str, object] = {
            "model": model,
            "messages": chat_messages,
            "max_tokens": max_tokens,
        }

        if system_content:
            request_kwargs["system"] = system_content

        try:
            if max_tokens > ANTHROPIC_NONSTREAMING_MAX_TOKENS:
                # The SDK refuses a large limit unless it streams; the final message is the same
                with client.messages.stream(**request_kwargs) as stream:
                    response = stream.get_final_message()
            else:
                response = client.messages.create(**request_kwargs)
        except Exception as e:
            maximum = stated_output_maximum(e)
            if maximum is None:
                raise
            raise OutputLimitExceededError(
                f"{model} produces at most {maximum} output tokens, not {max_tokens}", maximum
            ) from e

        # Extract content
        content = ""
        if response.content:
            for block in response.content:
                if hasattr(block, "text"):
                    content += block.text

        # Strip thinking tags from reasoning models
        content = strip_thinking_tags(content)

        # Handle JSON mode (parse and re-serialize if needed)
        if json_mode:
            try:
                json.loads(content)
            except (ValueError, RecursionError):
                content = self._extract_json(content)

        return LLMResponse(
            content=content,
            model=model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            stop_reason=anthropic_stop_reason(
                response.stop_reason, response.usage.output_tokens, max_tokens
            ),
            max_tokens=max_tokens,
        )

    def _extract_json(self, text: str) -> str:
        """Extract JSON from text that may contain markdown or other content.

        Args:
            text: Text that may contain JSON.

        Returns:
            Extracted JSON string, or original text if no valid JSON found.
        """
        # Try to find JSON in code blocks
        code_block_match = re.search(
            r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL
        )
        if code_block_match:
            candidate = code_block_match.group(1).strip()
            try:
                json.loads(candidate)
                return candidate
            except (ValueError, RecursionError):
                pass

        # Try to find raw JSON object
        brace_match = re.search(r"\{.*\}", text, re.DOTALL)
        if brace_match:
            candidate = brace_match.group(0)
            try:
                json.loads(candidate)
                return candidate
            except (ValueError, RecursionError):
                pass

        return text

    def list_models(self, force_refresh: bool = False) -> list[ModelMetadata]:
        """Fetch available models from Anthropic API with caching.

        A failed fetch is raised rather than answered with a hardcoded list: a
        caller that cannot tell a live line-up from a stale one cannot tell a
        retired model ID from a current one either, and a Refresh that "works"
        while offline hides a bad key or an unreachable API.

        Args:
            force_refresh: Force refresh of cached models.

        Returns:
            List of available ModelMetadata.

        Raises:
            Exception: Whatever the Anthropic client raises when the list cannot
                be retrieved (authentication, connection, API status errors).
        """
        # Return cached if valid
        if (
            not force_refresh
            and self._models_cache is not None
            and time.time() - self._cache_timestamp < self.CACHE_TTL
        ):
            return self._models_cache

        client = self._get_client()
        models = []
        for model in client.models.list(limit=ANTHROPIC_MODELS_PAGE_LIMIT):
            model_id = model.id
            context_window = getattr(model, "context_window", 200000)
            models.append(
                ModelMetadata(
                    model_id=model_id,
                    display_name=getattr(model, "display_name", model_id),
                    context_window=context_window,
                    pricing=self.get_model_pricing(model_id),
                    capabilities=ProviderCapabilities(
                        supports_vision=True,
                        supports_function_calling=True,
                        supports_system_messages=True,
                        max_context_window=context_window,
                    ),
                )
            )
        self._models_cache = models
        self._cache_timestamp = time.time()
        return models

    def test_connection(self) -> tuple[bool, str]:
        """Test API connectivity.

        Returns:
            Tuple of (success, message).
        """
        try:
            import anthropic

            client = self._get_client()
            models = list(client.models.list(limit=ANTHROPIC_MODELS_PAGE_LIMIT))
            return True, f"Connected. {len(models)} models available."
        except anthropic.AuthenticationError:
            return False, "Invalid API key"
        except ImportError:
            return False, "Anthropic package not installed"
        except Exception as e:
            logger.warning("Anthropic connection test failed", exc_info=True)
            return False, describe_request_failure(e)

    def count_tokens(self, text: str, model: Optional[str] = None) -> int:
        """Count tokens in text.

        Uses Anthropic's tokenizer if available, otherwise estimates.

        Args:
            text: Text to count tokens for.
            model: Model to use for tokenization (unused, Anthropic uses same tokenizer).

        Returns:
            Number of tokens in the text.
        """
        try:
            client = self._get_client()
            return client.count_tokens(text)
        except Exception:
            # Fallback: rough estimate (4 chars per token)
            return len(text) // 4

    def get_model_pricing(self, model: str) -> ModelPricing:
        """Get pricing for an Anthropic model.

        Args:
            model: Model ID to get pricing for.

        Returns:
            ModelPricing with input and output costs.
        """
        input_cost, output_cost = anthropic_model_pricing(model)
        return ModelPricing(input_cost=input_cost, output_cost=output_cost)
