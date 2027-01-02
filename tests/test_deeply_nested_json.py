# BMLibrarian Lite - Biomedical Literature Research Tool
# Copyright (C) 2024-2026 Dr Horst Herb
# SPDX-License-Identifier: AGPL-3.0-or-later

"""JSON nested past the interpreter's stack is unreadable JSON, never a crash.

``json.loads`` raises ``RecursionError`` for it, which is no ``ValueError``, so
a reader catching only that let it out. bmlib's ``strict_json_loads`` refuses
it itself (bmlib#758); these readers decode with ``json.loads``.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from bmlibrarian_lite.agents.base import refuses_json_value
from bmlibrarian_lite.llm.data_types import LLMMessage
from bmlibrarian_lite.llm.providers.anthropic import AnthropicProvider
from bmlibrarian_lite.manta_client import UNREADABLE_ANSWER, MantaClient, MantaRefused
from bmlibrarian_lite.pubmed import search_client
from bmlibrarian_lite.smart_search import parse_alternative_queries

LEVELS = 100_000
DEEP = "[" * LEVELS + "]" * LEVELS
TOO_LONG_INTEGER = "[" + "9" * 5_000 + "]"


def _answer(body: str) -> requests.Response:
    """A 200 holding *body*."""
    response = requests.Response()
    response.status_code = 200
    response._content = body.encode()
    return response


@pytest.mark.parametrize("reply", [DEEP, TOO_LONG_INTEGER], ids=["deep", "long-integer"])
def test_smart_search_reads_no_query(reply: str) -> None:
    """The model's reply holds no usable query."""
    assert parse_alternative_queries(reply) == []


def test_pubmed_answer_is_not_json() -> None:
    """The search client reports it as an unreadable answer."""
    assert search_client._decoded_json(_answer(DEEP)) is search_client._NOT_JSON


def test_manta_answer_is_refused() -> None:
    """A 200 nobody can read is a refusal, as any other unreadable one."""
    session = MagicMock()
    session.post.return_value = _answer(DEEP)
    with pytest.raises(MantaRefused) as refused:
        MantaClient("http://127.0.0.1:1", session=session)._post("/judge", {})
    assert refused.value.message == UNREADABLE_ANSWER


def test_an_agent_reads_nothing_around_it() -> None:
    """A refusal, so no other span of the reply is read in its place."""
    assert refuses_json_value(DEEP)


@pytest.mark.parametrize("reply", [DEEP, TOO_LONG_INTEGER], ids=["deep", "long-integer"])
@pytest.mark.parametrize("wrap", ["{}", "```json\n{}\n```", '{{"a": {}}} x'])
def test_anthropic_json_mode_hands_the_reply_on(reply: str, wrap: str) -> None:
    """The provider keeps the reply as it came; the agent's reader refuses it."""
    text = wrap.format(reply)
    provider = AnthropicProvider(api_key="test-key")
    provider._client = MagicMock()
    provider._client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(text=text)],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        stop_reason="end_turn",
    )
    response = provider.chat(
        [LLMMessage(role="user", content="q")], model="claude-haiku-5-5", json_mode=True
    )
    assert response.content == text
