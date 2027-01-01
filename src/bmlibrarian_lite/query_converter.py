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
Simplified query converter for BMLibrarian Lite.

Generates concise, focused PubMed queries without excessive synonym expansion.
This is optimized for quick searches that actually return results, rather than
comprehensive queries that often fail due to length limits.

Usage:
    from bmlibrarian_lite.query_converter import LiteQueryConverter

    converter = LiteQueryConverter(ask=agent.convert_ask, model="anthropic:claude-sonnet-4")
    query = converter.convert("What is the normal optic nerve sheath diameter?")
    print(query.query_string)
    # Output: ("Optic Nerve"[mh] OR "optic nerve sheath"[tiab]) AND humans[mh] AND hasabstract
"""

import json
import logging
import re
from collections.abc import Callable
from typing import Any, Optional

from bmlibrarian_lite.analysis_failures import failure_cause_text, redact_secrets
from bmlibrarian_lite.data_models import EvaluationErrorCode
from bmlibrarian_lite.exceptions import (
    QueryConversionError,
    RefusedResponseError,
    TruncatedResponseError,
)
from bmlibrarian_lite.pubmed.data_types import PubMedQuery
from bmlibrarian_lite.utils import classify_analysis_exception

logger = logging.getLogger(__name__)


# Maximum terms per concept to keep queries manageable
MAX_MESH_TERMS_PER_CONCEPT = 2
MAX_KEYWORDS_PER_CONCEPT = 3
MAX_TOTAL_QUERY_LENGTH = 1500
# Keywords of the question searched when the model gave no usable query
MAX_FALLBACK_KEYWORDS = 5

#: What the reader is told when the question's keywords were searched (#850)
KEYWORD_SEARCH_TEXT = (
    "The model gave no usable search query, so keywords from the question were "
    "searched instead. Such a search can miss relevant studies. Another Query "
    "Conversion model in Settings may write a usable query."
)
#: Followed by the cause and what to do about it
CONVERSION_FAILED_TEXT = (
    "The question could not be turned into a search query: the request to the model failed."
)

_STOP_WORDS = frozenset({
    "the", "a", "an", "is", "are", "was", "were", "be", "been",
    "have", "has", "had", "do", "does", "did", "will", "would",
    "could", "should", "may", "might", "what", "which", "who",
    "how", "when", "where", "why", "that", "this", "these",
    "those", "and", "or", "but", "if", "for", "of", "in", "on",
    "to", "with", "by", "from", "at", "as", "into", "about",
})


LITE_QUERY_PROMPT = """Convert this research question into a concise PubMed search query.

Research Question: {question}

Instructions:
1. Identify 2-4 key concepts from the question
2. For each concept, provide:
   - 1-2 MeSH terms (official PubMed Medical Subject Headings)
   - 1-3 important keywords for title/abstract search
3. Keep it CONCISE - fewer, more specific terms find better results than many broad terms
4. DO NOT add excessive synonyms or abbreviations

Output ONLY valid JSON:
{{
  "concepts": [
    {{
      "name": "brief description",
      "mesh_terms": ["MeSH Term 1"],
      "keywords": ["keyword1", "keyword2"]
    }}
  ],
  "filters": {{
    "humans_only": true,
    "has_abstract": true
  }}
}}

Example for "What are cardiovascular benefits of exercise in elderly?":
{{
  "concepts": [
    {{"name": "exercise", "mesh_terms": ["Exercise"], "keywords": ["physical activity"]}},
    {{"name": "cardiovascular", "mesh_terms": ["Cardiovascular System"], "keywords": ["heart", "cardiac"]}},
    {{"name": "elderly", "mesh_terms": ["Aged"], "keywords": ["elderly", "older adults"]}}
  ],
  "filters": {{"humans_only": true, "has_abstract": true}}
}}

Generate concise JSON for the research question:"""


class LiteQueryConverter:
    """
    Simplified query converter for BMLibrarian Lite.

    Generates focused, concise PubMed queries that actually work,
    without excessive synonym expansion that causes HTTP 400/414 errors.

    Attributes:
        ask: Sends the prompt, returns the answer's text
        model: Model the answer comes from, recorded on the query
    """

    def __init__(self, ask: Callable[[str], str], model: str) -> None:
        """
        Initialize the lite query converter.

        Args:
            ask: Sends the prompt and returns the answer's text; raises when
                the answer was cut off or refused, so it is never parsed as
                complete (:meth:`LiteSearchAgent.convert_ask`, #827)
            model: Model string (e.g., "anthropic:claude-sonnet-4")
        """
        self.ask = ask
        self.model = model

    def convert(self, question: str) -> PubMedQuery:
        """
        Convert a natural language question to a PubMed query.

        Args:
            question: Natural language research question

        Returns:
            PubMedQuery with a concise, focused query string; of the
            question's keywords when the answer was unusable (unreadable,
            without a term, too long, declined or still cut), which
            :func:`keyword_search_notice` tells the reader

        Raises:
            QueryConversionError: The request to the model failed, a cut
                answer's retry included: nothing is known of its query, so
                none is made up (#850).
            ValueError: The question is empty.
        """
        if not question or not question.strip():
            raise ValueError("Question cannot be empty")

        logger.info(f"Converting question to lite PubMed query: {question[:80]}...")

        try:
            data = self._parse_json(self.ask(LITE_QUERY_PROMPT.format(question=question)))
        except (TruncatedResponseError, RefusedResponseError) as e:
            if isinstance(e, TruncatedResponseError) and e.retry_failure is not None:
                raise _not_asked(e.retry_failure) from e  # not a long answer (#842)
            logger.warning("%s", e)  # our own text and the model's, never the provider's
            data = None
        except Exception as e:
            raise _not_asked(e) from e

        query_string = build_query_string(data) if data is not None else ""
        if len(query_string) > MAX_TOTAL_QUERY_LENGTH:
            logger.warning(f"Query too long ({len(query_string)} chars)")
            query_string = ""

        if not query_string:
            query_string = keyword_query(question)
            logger.warning(f"No usable query from the model, searching keywords: {query_string}")
            return PubMedQuery(
                original_question=question,
                query_string=query_string,
                generation_model="fallback",
                confidence_score=0.4,
            )

        logger.info(f"Generated query ({len(query_string)} chars): {query_string[:100]}...")
        return PubMedQuery(
            original_question=question,
            query_string=query_string,
            generation_model=self.model,
            confidence_score=0.8,
        )

    def _fix_json_string(self, s: str) -> str:
        """Fix common JSON issues from LLM output.

        Args:
            s: JSON string with potential issues

        Returns:
            Fixed JSON string
        """
        # Remove trailing commas before ] or }
        s = re.sub(r',\s*]', ']', s)
        s = re.sub(r',\s*}', '}', s)
        # Fix unescaped newlines in strings (common with local models)
        s = re.sub(r'(?<!\\)\n', ' ', s)
        return s

    def _try_parse_json(self, s: str) -> Optional[dict]:
        """Try parsing JSON with and without fixes.

        Args:
            s: JSON string to parse

        Returns:
            Parsed dict or None
        """
        # ValueError is also a number past Python's digit limit
        # Try direct parse
        try:
            return json.loads(s)
        except (ValueError, RecursionError):
            pass
        # Try with fixes
        try:
            return json.loads(self._fix_json_string(s))
        except (ValueError, RecursionError):
            pass
        return None

    def _parse_json(self, response: str) -> Optional[dict]:
        """Parse JSON from LLM response.

        Attempts multiple parsing strategies to extract JSON from
        potentially messy LLM output. Handles common issues from
        local models like trailing commas and markdown wrapping.

        Args:
            response: Raw LLM response text

        Returns:
            Parsed dict if successful, None otherwise
        """
        if not response or not response.strip():
            logger.warning("Empty response from LLM")
            return None

        logger.debug(f"Parsing LLM response ({len(response)} chars): {response[:200]}...")

        # Try direct parse
        data = self._try_parse_json(response)
        if data is not None and self._validate_query_json(data):
            return data
        if data is not None:
            logger.warning("JSON parsed but missing required structure")

        # Try to extract from markdown code block
        match = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", response, re.DOTALL)
        if match:
            data = self._try_parse_json(match.group(1))
            if data is not None and self._validate_query_json(data):
                return data

        # Try to find JSON object in response
        match = re.search(r"\{.*\}", response, re.DOTALL)
        if match:
            data = self._try_parse_json(match.group(0))
            if data is not None and self._validate_query_json(data):
                return data

        logger.warning(f"Could not parse JSON from response: {response[:500]}...")
        return None

    def _validate_query_json(self, data: dict) -> bool:
        """Validate that parsed JSON has required structure.

        Args:
            data: Parsed JSON dict

        Returns:
            True if structure is valid for query building
        """
        return isinstance(data, dict) and bool(build_query_string(data))


def _not_asked(failure: BaseException) -> QueryConversionError:
    """The error for a request for the question's query that failed, which is logged.

    Args:
        failure: Why the request failed.

    Returns:
        The error, naming the failure's cause and what to do about it; a
        cause with no name of its own is quoted, its credentials redacted.
    """
    # redacted: provider text can carry a credential (#330)
    detail = f"{type(failure).__name__}: {redact_secrets(str(failure))}"
    logger.warning("The request for the question's query failed (%s)", detail)
    code = classify_analysis_exception(failure)
    message = f"{CONVERSION_FAILED_TEXT} {failure_cause_text(code)}"
    if code in (EvaluationErrorCode.UNKNOWN_ERROR, EvaluationErrorCode.INTERNAL_ERROR):
        # "Try again later" alone never installs a missing model
        message = f"{message} The error was: {detail}"
    return QueryConversionError(message)


def keyword_query(question: str) -> str:
    """The query searched when the model gave no usable one: the question's first keywords.

    Args:
        question: The research question.

    Returns:
        A PubMed query; the same one for the same question, which
        :func:`keyword_search_notice` relies on. Building it differently
        drops the notice from runs already stored.
    """
    words = re.findall(r'\b[a-zA-Z]{3,}\b', question.lower())
    keywords = [w for w in words if w not in _STOP_WORDS][:MAX_FALLBACK_KEYWORDS]
    if not keywords:
        # Last resort: the question itself
        return f'"{question}"[tiab]'
    return " AND ".join(f"{kw}[tiab]" for kw in keywords) + " AND hasabstract"


def keyword_search_notice(question: str, query: str) -> str | None:
    """What the reader is told when the question's keywords were searched (#850).

    Decided from the question and the query rather than a stored mark, so
    a search run again or a report written again from storage says it too.

    Args:
        question: The research question.
        query: The query its search ran.

    Returns:
        :data:`KEYWORD_SEARCH_TEXT` when the query is the question's
        :func:`keyword_query`; None otherwise.
    """
    return KEYWORD_SEARCH_TEXT if question.strip() and query == keyword_query(question) else None


def term_strings(value: object) -> list[str]:
    """The non-blank strings of a list, stripped; nothing for anything else (#846)."""
    if not isinstance(value, list):
        return []
    return [s.strip() for s in value if isinstance(s, str) and s.strip()]


def build_query_string(data: dict[str, Any]) -> str:
    """
    Build a PubMed query string from parsed LLM data.

    Args:
        data: Parsed JSON with concepts and filters; the filters default to
            humans only and abstracts only

    Returns:
        PubMed query string, empty when no concept has a term
    """
    concepts = data.get("concepts")
    filters = data.get("filters")
    if not isinstance(concepts, list):
        return ""
    if not isinstance(filters, dict):
        filters = {}

    # Build clause for each concept
    concept_clauses = []
    for concept in concepts:
        if not isinstance(concept, dict):
            continue
        terms = []

        # Add MeSH terms (limited)
        mesh_terms = term_strings(concept.get("mesh_terms"))[:MAX_MESH_TERMS_PER_CONCEPT]
        for term in mesh_terms:
            terms.append(f'"{term}"[mh]')

        # Add keywords (limited)
        keywords = term_strings(concept.get("keywords"))[:MAX_KEYWORDS_PER_CONCEPT]
        for kw in keywords:
            # Quote multi-word phrases
            if " " in kw:
                terms.append(f'"{kw}"[tiab]')
            else:
                terms.append(f"{kw}[tiab]")

        if terms:
            # OR within concept
            concept_clauses.append("(" + " OR ".join(terms) + ")")

    if not concept_clauses:
        return ""

    # AND between concepts
    query_parts = ["(" + " AND ".join(concept_clauses) + ")"]

    # Add filters
    if filters.get("humans_only", True):
        query_parts.append("humans[mh]")

    if filters.get("has_abstract", True):
        query_parts.append("hasabstract")

    return " AND ".join(query_parts)
