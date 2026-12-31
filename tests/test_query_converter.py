# BMLibrarian Lite - Biomedical Literature Research Tool
# Copyright (C) 2024-2026 Dr Horst Herb
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The PubMed query a structured answer names, and what stands in for an unusable one.

Smart search's alternative queries and the question's own are both built by
``build_query_string`` (#629). An unusable answer is searched as keywords and
the reader is told; a request that failed is a failure (#850).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from bmlibrarian_lite.exceptions import (
    QueryConversionError,
    RefusedResponseError,
    TruncatedResponseError,
)
from bmlibrarian_lite.query_converter import (
    KEYWORD_SEARCH_TEXT,
    MAX_KEYWORDS_PER_CONCEPT,
    MAX_MESH_TERMS_PER_CONCEPT,
    LiteQueryConverter,
    build_query_string,
    keyword_query,
    keyword_search_notice,
)

QUESTION = "Does aspirin prevent stroke?"
KEYWORDS = "aspirin[tiab] AND prevent[tiab] AND stroke[tiab] AND hasabstract"


def concept(mesh: list[str] | None = None, keywords: list[str] | None = None) -> dict[str, Any]:
    """One concept of a structured answer."""
    return {"name": "c", "mesh_terms": mesh or [], "keywords": keywords or []}


class TestBuildQueryString:
    """OR within a concept, AND between concepts, then the filters."""

    def test_terms_are_ored_and_concepts_anded(self) -> None:
        """MeSH terms first; a phrase is quoted, a single word is not."""
        query = build_query_string({"concepts": [
            concept(["Aspirin"], ["acetylsalicylic acid", "ASA"]),
            concept(keywords=["stroke"]),
        ]})

        assert query == (
            '(("Aspirin"[mh] OR "acetylsalicylic acid"[tiab] OR ASA[tiab]) AND (stroke[tiab]))'
            " AND humans[mh] AND hasabstract"
        )

    def test_the_filters_can_be_turned_off(self) -> None:
        """Humans only and abstracts only are defaults, not fixed."""
        query = build_query_string({
            "concepts": [concept(keywords=["stroke"])],
            "filters": {"humans_only": False, "has_abstract": False},
        })

        assert query == "((stroke[tiab]))"

    @pytest.mark.parametrize("data", [
        {}, {"concepts": []}, {"concepts": [concept()]},
    ], ids=["no concepts key", "no concepts", "no terms"])
    def test_nothing_to_search_is_an_empty_query(self, data: dict[str, Any]) -> None:
        """Never a query of filters alone, which would match all of PubMed."""
        assert build_query_string(data) == ""

    def test_a_concept_without_terms_is_left_out(self) -> None:
        """The others still make the query."""
        query = build_query_string({"concepts": [concept(), concept(keywords=["stroke"])]})

        assert query.startswith("((stroke[tiab]))")

    def test_each_concept_keeps_its_first_terms(self) -> None:
        """At most the configured number of MeSH terms and keywords per concept."""
        mesh = [f"M{i}" for i in range(MAX_MESH_TERMS_PER_CONCEPT + 2)]
        keywords = [f"k{i}" for i in range(MAX_KEYWORDS_PER_CONCEPT + 2)]

        query = build_query_string({"concepts": [concept(mesh, keywords)]})

        assert query.count("[mh]") - query.count("humans[mh]") == MAX_MESH_TERMS_PER_CONCEPT
        assert query.count("[tiab]") == MAX_KEYWORDS_PER_CONCEPT
        assert f'"M{MAX_MESH_TERMS_PER_CONCEPT}"' not in query

    def test_blank_terms_are_dropped_and_the_rest_trimmed(self) -> None:
        """#846: a blank term is no term, and does not use up a place."""
        blanks = [" "] * MAX_KEYWORDS_PER_CONCEPT
        query = build_query_string({"concepts": [
            concept([""], [" "]), concept(["", " Aspirin "], [*blanks, " stroke "]),
        ]})

        assert query == '(("Aspirin"[mh] OR stroke[tiab])) AND humans[mh] AND hasabstract'

    @pytest.mark.parametrize("concepts", [
        "aspirin", [None, 3, "aspirin"], [{"mesh_terms": "Aspirin"}], [{"keywords": [None, 3]}],
    ], ids=["a string", "not objects", "terms not a list", "terms not strings"])
    def test_a_misshapen_answer_names_no_query(self, concepts: Any) -> None:
        """Read as an answer without terms, never raised as an error of ours."""
        assert build_query_string({"concepts": concepts}) == ""

    def test_misshapen_filters_are_the_defaults(self) -> None:
        """The terms still make the query."""
        query = build_query_string({"concepts": [concept(keywords=["stroke"])], "filters": None})

        assert query == "((stroke[tiab])) AND humans[mh] AND hasabstract"


def convert(answer: str | Exception) -> str:
    """The query for ``QUESTION`` when the model answers, or the request raises, *answer*."""

    def ask(_prompt: str) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return LiteQueryConverter(ask=ask, model="m").convert(QUESTION).query_string


class TestAnUnusableAnswer:
    """The question's keywords are searched, and the reader is told (#850)."""

    @pytest.mark.parametrize("answer", [
        "", "not json", "[]", '{"concepts": []}',
        json.dumps({"concepts": [concept([""], [" "])]}),
        json.dumps({"concepts": ["aspirin"]}),
        json.dumps({"concepts": [concept(keywords=["x" * 2000])]}),
        "[" * 100_000, '{"concepts": ' + "9" * 5000 + "}",
        RefusedResponseError("declined"),
        TruncatedResponseError("cut", content=""),
    ], ids=["empty", "not JSON", "a list", "no concepts", "blank terms", "misshapen", "too long",
            "nested too deeply", "a number too long to read", "declined", "still cut"])
    def test_the_keywords_are_searched_and_the_reader_told(self, answer: str | Exception) -> None:
        """Whatever made the answer unusable."""
        query = convert(answer)

        assert query == keyword_query(QUESTION) == KEYWORDS
        assert keyword_search_notice(QUESTION, query) == KEYWORD_SEARCH_TEXT

    def test_the_models_own_query_is_not_qualified(self) -> None:
        """Control: a usable answer is the query, and nothing is told."""
        query = convert(json.dumps({"concepts": [concept(keywords=["aspirin"])]}))

        assert query.startswith("((aspirin[tiab]))")
        assert keyword_search_notice(QUESTION, query) is None

    @pytest.mark.parametrize("question", ["", "  "])
    def test_no_question_recorded_is_no_keyword_search(self, question: str) -> None:
        """A report's metadata may name neither."""
        assert keyword_search_notice(question, "") is None


class TestAFailedRequest:
    """Nothing is known of the model's query, so nothing stands in for it (#850)."""

    @pytest.mark.parametrize("failure", [
        ConnectionError("down sk-secret"),
        TruncatedResponseError("cut", content="", retry_failure=ConnectionError("down sk-secret")),
    ], ids=["the request", "a cut answer's retry"])
    def test_it_fails_the_conversion_naming_the_cause(self, failure: Exception) -> None:
        """The cause and what to do about it, never the provider's text."""
        with pytest.raises(QueryConversionError) as raised:
            convert(failure)

        message = str(raised.value)
        assert message.startswith("The question could not be turned into a search query")
        assert "Check that the model provider is reachable" in message
        assert "sk-secret" not in message
        assert raised.value.__cause__ is failure
