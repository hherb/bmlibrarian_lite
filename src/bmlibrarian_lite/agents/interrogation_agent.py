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
Lite document interrogation agent for Q&A.

This agent enables interactive question-answering sessions with documents.
Documents are chunked, embedded, and stored in SQLite for semantic retrieval.
"""

import logging
from typing import Optional

from ..storage import LiteStorage
from ..config import LiteConfig
from ..constants import SHORT_ANSWER_MAX_TOKENS
from ..data_models import LiteChunk
from ..chunking import chunk_document_for_interrogation
from ..embeddings import LiteEmbedder
from ..exceptions import RefusedResponseError, TruncatedResponseError
from .base import LiteBaseAgent

logger = logging.getLogger(__name__)

# Default number of context chunks to retrieve
DEFAULT_CONTEXT_CHUNKS = 10

# System prompt for document Q&A
INTERROGATION_SYSTEM_PROMPT = """You are a helpful research assistant answering questions about a document.

Guidelines:
1. Answer based ONLY on the provided context from the document
2. If the context doesn't contain the answer, say so clearly
3. Quote relevant passages when appropriate
4. Be concise but thorough
5. If asked about something not in the context, acknowledge this limitation
6. Do not make up information not present in the provided context

Important: Your answers must be grounded in the document content provided. If the context is insufficient to answer the question, say "The provided context does not contain information about this topic." """

# System prompt for query expansion
QUERY_EXPANSION_PROMPT = """Given a user's question about a document, generate 2-3 alternative phrasings or related search terms that would help find relevant content.

Return ONLY the alternative queries, one per line. Do not include explanations or numbering.

Examples:
Question: "What are the exclusion criteria?"
Alternative queries:
studies were excluded
exclusion of articles
not included in the review
eligibility criteria

Question: "What methods were used?"
Alternative queries:
methodology
study design
research approach
data collection"""


class LiteInterrogationAgent(LiteBaseAgent):
    """
    Document interrogation agent for Q&A sessions.

    Chunks documents, embeds them, and answers questions using
    semantic retrieval + LLM generation (RAG pattern).

    This agent:
    1. Loads and chunks documents
    2. Stores chunks with embeddings in SQLite (using sqlite-vec)
    3. Retrieves relevant chunks for questions
    4. Generates answers using LLM

    Attributes:
        storage: LiteStorage instance
    """

    TASK_ID = "document_qa"

    def __init__(
        self,
        storage: Optional[LiteStorage] = None,
        config: Optional[LiteConfig] = None,
        **kwargs,
    ) -> None:
        """
        Initialize the interrogation agent.

        Args:
            storage: LiteStorage instance
            config: Lite configuration
            **kwargs: Additional arguments for base agent
        """
        super().__init__(config=config, **kwargs)
        self.storage = storage or LiteStorage(self.config)

        # Embedder (lazy initialization)
        self._embedder: Optional[LiteEmbedder] = None

        # Current document being interrogated
        self._current_document_id: Optional[str] = None
        self._current_document_title: Optional[str] = None

    @property
    def embedder(self) -> LiteEmbedder:
        """Get or create embedder."""
        if self._embedder is None:
            self._embedder = LiteEmbedder(
                model_name=self.config.embeddings.model
            )
        return self._embedder

    def load_document(
        self,
        text: str,
        document_id: Optional[str] = None,
        title: str = "Untitled Document",
    ) -> str:
        """
        Load and chunk a document for interrogation.

        Args:
            text: Document text content
            document_id: Optional document ID (generated if not provided)
            title: Document title for display

        Returns:
            Document ID

        Raises:
            ValueError: If document produces no chunks
        """
        # Chunk the document
        chunks = chunk_document_for_interrogation(
            text=text,
            document_id=document_id,
            title=title,
            chunk_size=self.config.search.chunk_size,
            chunk_overlap=self.config.search.chunk_overlap,
        )

        if not chunks:
            raise ValueError("Document produced no chunks - text may be too short")

        # Store chunks with embeddings in SQLite
        self.storage.add_chunks(chunks, embedding_function=self.embedder)

        self._current_document_id = chunks[0].document_id
        self._current_document_title = title

        logger.info(f"Loaded document '{title}' with {len(chunks)} chunks")
        return self._current_document_id

    def _expand_query(self, question: str) -> list[str]:
        """
        Generate alternative query phrasings using LLM.

        Args:
            question: Original question

        Returns:
            List of alternative queries (including original); the question
            alone when the answer was declined or still cut

        Raises:
            TruncatedResponseError: A cut answer's retry failed; the question
                fails as it would on the first request's failure (#842).
        """
        try:
            messages = [
                self._create_system_message(QUERY_EXPANSION_PROMPT),
                self._create_user_message(f"Question: {question}"),
            ]

            # A declined answer, or one still cut after its retries, is no query (#831)
            lines = self._chat(
                messages,
                task_id="query_expansion",
                temperature=0.3,
                max_tokens=SHORT_ANSWER_MAX_TOKENS,
            ).strip().split('\n')

            # Parse response into list of queries
            alternatives = [
                line.strip()
                for line in lines
                if line.strip() and not line.strip().startswith(('Alternative', '-', '*', '•'))
            ]

            # Return original + alternatives
            return [question] + alternatives[:3]

        except (TruncatedResponseError, RefusedResponseError) as e:
            if isinstance(e, TruncatedResponseError) and e.retry_failure is not None:
                raise  # the retry's outage fails the question, as one on the first request does (#842)
            logger.warning(f"Query expansion gave no query ({type(e).__name__}); searching the question alone")
            return [question]

    def ask(
        self,
        question: str,
        document_id: Optional[str] = None,
        n_context_chunks: int = DEFAULT_CONTEXT_CHUNKS,
        use_query_expansion: bool = True,
    ) -> tuple[str, list[str]]:
        """
        Ask a question about the loaded document.

        Uses multi-query retrieval with query expansion for better coverage,
        then deduplicates and orders chunks by document position.

        Args:
            question: Question to ask
            document_id: Optional document ID (uses current if not provided)
            n_context_chunks: Number of context chunks to retrieve per query
            use_query_expansion: Whether to use LLM query expansion

        Returns:
            Tuple of (answer, list of source passages)

        Raises:
            ValueError: If no document is loaded
        """
        doc_id = document_id or self._current_document_id
        if not doc_id:
            raise ValueError("No document loaded. Call load_document() first.")

        # Get queries (original + expansions)
        if use_query_expansion:
            queries = self._expand_query(question)
            logger.debug(f"Expanded queries: {queries}")
        else:
            queries = [question]

        # Collect chunks from all queries
        seen_chunk_ids: set[str] = set()
        chunks_with_metadata: list[tuple[LiteChunk, float]] = []

        for query in queries:
            results = self.storage.search_chunks(
                query=query,
                document_id=doc_id,
                n_results=n_context_chunks,
                embedding_function=self.embedder,
            )

            for chunk, distance in results:
                if chunk.id not in seen_chunk_ids:
                    seen_chunk_ids.add(chunk.id)
                    chunks_with_metadata.append((chunk, distance))

        if not chunks_with_metadata:
            return "No relevant content found in the document.", []

        # Sort chunks by their position in the document for coherent reading
        chunks_with_metadata.sort(key=lambda x: x[0].chunk_index)

        # Build context from deduplicated, ordered chunks
        context_chunks = [chunk.text for chunk, _ in chunks_with_metadata]
        context = "\n\n---\n\n".join(context_chunks)

        # Generate answer
        user_prompt = f"""Context from the document (ordered by position):

{context}

---

Question: {question}

Answer the question based on the context above. If the context doesn't contain sufficient information to answer, say so clearly."""

        messages = [
            self._create_system_message(INTERROGATION_SYSTEM_PROMPT),
            self._create_user_message(user_prompt),
        ]

        answer = self._chat_prose(messages, temperature=0.2)

        return answer, context_chunks

    def get_document_summary(
        self,
        document_id: Optional[str] = None,
        n_chunks: int = 3,
    ) -> str:
        """
        Generate a summary of the loaded document.

        Args:
            document_id: Optional document ID (uses current if not provided)
            n_chunks: Number of beginning chunks to use for summary

        Returns:
            Document summary

        Raises:
            ValueError: If no document is loaded
        """
        doc_id = document_id or self._current_document_id
        if not doc_id:
            raise ValueError("No document loaded. Call load_document() first.")

        # Get all chunks for this document
        chunks = self.storage.get_chunks_for_document(doc_id)

        if not chunks:
            return "No document content available."

        # Sort by chunk index and get first N
        chunks.sort(key=lambda c: c.chunk_index)
        first_chunks = [c.text for c in chunks[:n_chunks]]

        context = "\n\n".join(first_chunks)

        user_prompt = f"""Document content (beginning):

{context}

Provide a brief summary of what this document appears to be about. Include the main topics or themes."""

        messages = [
            self._create_system_message(
                "You are a helpful assistant that summarizes documents concisely."
            ),
            self._create_user_message(user_prompt),
        ]

        return self._chat_prose(
            messages,
            task_id="document_summary",
            temperature=0.2,
            max_tokens=SHORT_ANSWER_MAX_TOKENS,
        )

    def clear_document(self, document_id: Optional[str] = None) -> None:
        """
        Clear a document's chunks from storage.

        Args:
            document_id: Document ID to clear (uses current if not provided)
        """
        doc_id = document_id or self._current_document_id
        if not doc_id:
            return

        # Delete all chunks for this document
        deleted_count = self.storage.delete_chunks_for_document(doc_id)
        if deleted_count > 0:
            logger.info(f"Cleared {deleted_count} chunks for document {doc_id}")

        if doc_id == self._current_document_id:
            self._current_document_id = None
            self._current_document_title = None

    def get_current_document_info(self) -> Optional[dict]:
        """
        Get information about the currently loaded document.

        Returns:
            Dictionary with document info, or None if no document loaded
        """
        if not self._current_document_id:
            return None

        chunk_count = self.storage.count_chunks_for_document(self._current_document_id)

        return {
            "document_id": self._current_document_id,
            "title": self._current_document_title,
            "chunk_count": chunk_count,
        }

    def list_loaded_documents(self) -> list[dict]:
        """
        List all documents that have been loaded.

        Returns:
            List of document info dictionaries
        """
        return self.storage.list_chunked_documents()
