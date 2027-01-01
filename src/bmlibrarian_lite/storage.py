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
Unified storage layer for BMLibrarian Lite.

Uses SQLite for all structured data and sqlite-vec for vector search.
All data is persisted to the configured data directory.

Usage:
    from bmlibrarian_lite import LiteConfig
    from bmlibrarian_lite.storage import LiteStorage

    config = LiteConfig.load()
    storage = LiteStorage(config)

    # Add documents
    storage.add_document(doc, embedding_function=embed_fn)

    # Search by semantic similarity
    results = storage.search_documents("query", embedding_function=embed_fn)
"""

import hashlib
import json
import logging
import sqlite3
import struct
import uuid
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Generator, Optional

import sqlite_vec

from . import (
    citation_reads_store,
    cut_answers_store,
    manta_store,
    rescue_queue_store,
    retraction_store,
    smart_search_store,
    uploaded_full_texts_store,
)
from .browser_rescue import RescueEntry, RescueRequest, RescueState, RescueVerdict
from .cut_answers import CutAnswer
from .rescue_queue_store import RecordedVerdict
from .retraction_store import PaperCheck
from .smart_search_store import RunQuery

# Register adapters/converters for datetime to avoid Python 3.12 deprecation warning
# The default converter expects space-separated format, but we use ISO format with 'T'
sqlite3.register_adapter(datetime, lambda dt: dt.isoformat())
sqlite3.register_converter(
    "TIMESTAMP",
    lambda b: datetime.fromisoformat(b.decode().replace(" ", "T"))
)

from .audit_records import scoring_failure_sql  # noqa: E402
from .config import LiteConfig
from .constants import (
    BENCHMARK_QUESTION_HASH_LENGTH,
    DEFAULT_EMBEDDING_DIMENSIONS,
    PUBMED_CACHE_TTL_SECONDS,
    RESCUE_PRIORITY_DEFAULT,
)
from .data_models import (
    BenchmarkRun,
    BenchmarkStatus,
    DocumentSource,
    Evaluator,
    EvaluatorType,
    LiteChunk,
    LiteDocument,
    ResearchQuestionSummary,
    ReviewCheckpoint,
    SearchSession,
    ScoredDocument,
)
from .exceptions import SQLiteError, LiteStorageError

if TYPE_CHECKING:
    # Names used only in annotations. The modules themselves are imported
    # inside the methods that need them, to keep this module importable
    # without pulling in the agents and the analyser.
    from .data_models import Citation
    from .full_text_upload import UploadedFullText
    from .quality.data_models import QualityAssessment, StudyClassification
    from .transparency import (
        StoredTransparency,
        TransparencyResult,
        TransparencyRisk,
    )
    from .transparency_terms import ScoreComponent

logger = logging.getLogger(__name__)


def _text_or_bytes(raw: bytes) -> str | bytes:
    """Decode a stored text value, keeping it as bytes if it is not UTF-8.

    sqlite3's default decoding raises from inside the cursor, so one row
    holding such text fails every row read with it. Kept as bytes, the row
    can be recognised and withheld on its own (#374). Nothing is replaced
    or dropped: a lossy decode would show the reader altered text.

    Args:
        raw: The column's stored bytes.

    Returns:
        The decoded text, or the bytes unchanged when they are not UTF-8.
    """
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


#: The ``transparency_results`` columns read one at a time, each degrading on
#: its own when it will not read: a list to empty, and the COI disclosure to
#: "not assessed", each with a caveat saying it was lost; the score's terms
#: to None, which the high-risk section reports as a breakdown that is not
#: available. Text in them that is not UTF-8 costs that column, not the row:
#: it once withheld a finding whose risk level and score read perfectly well.
_TRANSPARENCY_COLUMNS_READ_ALONE = frozenset(
    {"risk_indicators", "warnings", "coi_disclosure", "score_components"}
)


class _UndecodableColumnError(Exception):
    """A stored transparency value this build cannot decode (#374).

    Raised only around the stored *data*, so that the catch that withholds
    the row cannot also swallow a programming error: a mapper that forgot a
    field raised ``TypeError`` from inside that catch, and every row in the
    library read as damaged and was offered for re-analysis on every pass.
    Its message names the column and the error's class, never the value,
    which may be anything.
    """


def _stored_version_text(raw: object) -> str | None:
    """Read a stored ``analyzer_version`` as text, if it can be.

    Args:
        raw: The column's value: text, a number SQLite kept as one, bytes
            that were not UTF-8, or NULL.

    Returns:
        The version as text, or ``None`` when there is none to read. A
        number is kept, not dropped: dropped, it would sort oldest, and a
        newer build's row would be called damaged and overwritten.
    """
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return str(raw)
    return None


def _types_to_json(types: list[str] | None) -> str | None:
    """Serialise publication types; ``None`` (not recorded) stays NULL."""
    return None if types is None else json.dumps(types)


def _types_from_json(raw: str | None) -> list[str] | None:
    """Read publication types; NULL (not recorded) stays ``None``."""
    return None if raw is None else json.loads(raw)


def compute_question_hash(question: str) -> str:
    """
    Compute deterministic hash for research question lookup.

    Normalizes the question text (lowercase, whitespace-collapsed)
    before hashing to handle minor variations.

    Args:
        question: Research question text

    Returns:
        Hex hash string of length BENCHMARK_QUESTION_HASH_LENGTH

    Raises:
        ValueError: If question is empty or None
    """
    if not question or not question.strip():
        raise ValueError("Question cannot be empty")
    normalized = " ".join(question.lower().strip().split())
    return hashlib.sha256(normalized.encode()).hexdigest()[:BENCHMARK_QUESTION_HASH_LENGTH]


# An upsert never erases a stored fact: NULL, '' and '[]' (JSON lists) mean
# "not supplied" and keep the stored value; a non-empty value overwrites, so
# corrections land. publication_types is the exception: '[]' there is a
# recorded fact, distinct from NULL. indexing_method follows medline_status: a
# record's status replaces the stored pair, its NULL method included. created_at and the rowid (which keys the
# vector in vec_documents) are never touched.
_KEEP_TEXT = "COALESCE(NULLIF(excluded.{c}, ''), documents.{c})"
_KEEP_LIST = (
    "CASE WHEN excluded.{c} IS NULL OR excluded.{c} = '[]' "
    "THEN documents.{c} ELSE excluded.{c} END"
)
UPSERT_DOCUMENT_SQL = (
    """
    INSERT INTO documents
    (id, title, abstract, authors, year, journal, doi, pmid,
     pmc_id, url, mesh_terms, source, publication_types,
     medline_status, indexing_method)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
    """
    + ", ".join(
        [f"{c} = {_KEEP_TEXT.format(c=c)}" for c in (
            "title", "abstract", "journal", "doi", "pmid", "pmc_id", "url", "source",
            "medline_status")]
        # a status brings its own method: a MEDLINE record with none was indexed by hand
        + ["indexing_method = CASE WHEN NULLIF(excluded.medline_status, '') IS NULL "
           "THEN documents.indexing_method ELSE excluded.indexing_method END"]
        + [f"{c} = {_KEEP_LIST.format(c=c)}" for c in ("authors", "mesh_terms")]
        + ["year = COALESCE(excluded.year, documents.year)",
           "publication_types = COALESCE(excluded.publication_types, documents.publication_types)"]
    )
)


class LiteStorage:
    """
    Unified storage layer for BMLibrarian Lite.

    Provides:
    - SQLite database for all structured data (documents, sessions, checkpoints)
    - sqlite-vec extension for vector search
    - Unified API for all storage operations

    All data is persisted to ~/.bmlibrarian_lite/ by default.
    """

    def __init__(self, config: Optional[LiteConfig] = None) -> None:
        """
        Initialize storage layer.

        Args:
            config: Configuration object. If None, uses defaults.
        """
        self.config = config or LiteConfig()
        self._storage_config = self.config.storage

        # Ensure directories exist
        self.config.ensure_directories()

        # Initialize SQLite with sqlite-vec extension
        self._init_sqlite()

        logger.info(f"LiteStorage initialized at {self._storage_config.data_dir}")

    def _init_sqlite(self) -> None:
        """
        Initialize SQLite database with schema and sqlite-vec extension.

        Raises:
            SQLiteError: If SQLite initialization fails
        """
        try:
            with self._sqlite_connection() as conn:
                conn.executescript(self._get_sqlite_schema())
                # The browser rescue queue (#480, stage 2), kept beside its SQL
                conn.executescript(rescue_queue_store.SCHEMA)
                # Stored retraction verdicts, kept beside their SQL
                conn.executescript(retraction_store.SCHEMA)
                # Which text each paper's citations were read from
                conn.executescript(citation_reads_store.SCHEMA)
                # The full texts readers uploaded for papers
                conn.executescript(uploaded_full_texts_store.SCHEMA)
                # The alternative queries smart search has run per question
                conn.executescript(smart_search_store.SCHEMA)
                # What the MANTA shadow stage found per paper
                conn.executescript(manta_store.SCHEMA)
                # The answers cut at their token limit, and their retries (#825, #831)
                cut_answers_store.create(conn)
                # Create sqlite-vec virtual tables for document and chunk embeddings
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_documents USING vec0(
                        embedding float[{DEFAULT_EMBEDDING_DIMENSIONS}]
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
                        embedding float[{DEFAULT_EMBEDDING_DIMENSIONS}]
                    )
                    """
                )
                conn.commit()
            # Run migrations for existing data
            self._migrate_benchmark_question_hashes()
            self._migrate_scored_documents_constraint()
            self._migrate_transparency_results()
            self._migrate_document_publication_types()
            self._migrate_document_indexing()
            self._sweep_orphaned_document_vectors()
            with self._sqlite_connection() as conn:
                self._sweep_orphan_chunk_vectors(conn)
            logger.debug(f"SQLite initialized at {self._storage_config.sqlite_path}")
        except sqlite3.Error as e:
            raise SQLiteError(
                f"Failed to initialize SQLite at {self._storage_config.sqlite_path}: {e}"
            ) from e

    def _migrate_benchmark_question_hashes(self) -> None:
        """
        Backfill question_hash for existing benchmark_runs.

        This migration runs on startup and populates the question_hash
        column for any existing runs that don't have one. Also creates
        the index on question_hash.
        """
        try:
            with self._sqlite_connection() as conn:
                # Check if the column exists (handle old schema)
                cursor = conn.execute("PRAGMA table_info(benchmark_runs)")
                columns = [row["name"] for row in cursor.fetchall()]
                if "question_hash" not in columns:
                    conn.execute(
                        "ALTER TABLE benchmark_runs ADD COLUMN question_hash TEXT"
                    )
                    conn.commit()
                    logger.info("Added question_hash column to benchmark_runs table")

                # Create index on question_hash (safe to run multiple times)
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_benchmark_runs_question_hash
                        ON benchmark_runs(question_hash)
                    """
                )
                conn.commit()

                # Backfill hashes for existing runs
                cursor = conn.execute(
                    "SELECT id, question FROM benchmark_runs WHERE question_hash IS NULL"
                )
                rows = cursor.fetchall()
                if rows:
                    for row in rows:
                        question_hash = compute_question_hash(row["question"])
                        conn.execute(
                            "UPDATE benchmark_runs SET question_hash = ? WHERE id = ?",
                            (question_hash, row["id"]),
                        )
                    conn.commit()
                    logger.info(
                        f"Backfilled question_hash for {len(rows)} existing benchmark runs"
                    )
        except sqlite3.Error as e:
            logger.warning(f"Failed to migrate benchmark question hashes: {e}")

    def _migrate_transparency_results(self) -> None:
        """Bring ``transparency_results`` up to what this build's readers need.

        One door, in order, because the readers are shared: a caller that
        applies some of these and then reads a row gets an exception on the
        column it skipped. Every migration below is idempotent, so running
        this on an up-to-date database does nothing.
        """
        self._migrate_transparency_coi_and_warnings()
        self._migrate_transparency_source_reachability()
        self._migrate_transparency_score_components()

    def _migrate_transparency_coi_and_warnings(self) -> None:
        """Replace the always-true coi_disclosed column, and keep the caveats.

        Two changes to ``transparency_results`` for rows written by an older
        build:

        * ``coi_disclosed`` was computed as ``statement is not None``, and the
          statement was never ``None``, so every row written by an analysis
          that actually ran says 1 -- "this study discloses its conflicts of
          interest" -- whether or not any statement was ever found (#352).
          (The one expression that answered 0, ``coi_info is None``, is
          reachable only when the analysis never ran at all.) It carries no
          information,
          which is exactly what ``not_assessed`` means, so existing rows are
          left with a NULL ``coi_disclosure`` that the readers below map to
          it. The old column is dropped rather than left behind, so that no
          later reader can pick the fabricated value back up.
        * ``warnings`` was on the result and in ``to_dict`` but in no column,
          so every caveat -- including "not assessed" -- was lost the moment a
          result was reloaded from disk. A caveat nobody can read again is not
          reporting.

        The reader-facing missing-COI sentence *is* retracted from
        ``risk_indicators``; see
        :meth:`_retract_migrated_coi_indicators`. Neither the stored
        ``transparency_score`` nor the stored ``risk_level`` is recomputed
        here: they were derived by the old code and are stale for other
        reasons too (#145). A re-analysis replaces the row.

        Raises:
            SQLiteError: If a column cannot be added. This runs from
                ``_init_sqlite``, so it aborts ``LiteStorage`` construction:
                without the columns every caveat is dropped on reload and
                every badge falls back to "not assessed". A ``DROP COLUMN``
                that fails is logged and tolerated instead.
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute("PRAGMA table_info(transparency_results)")
                columns = [row["name"] for row in cursor.fetchall()]
                if "coi_disclosure" not in columns:
                    conn.execute(
                        "ALTER TABLE transparency_results "
                        "ADD COLUMN coi_disclosure TEXT"
                    )
                    logger.info(
                        "Added coi_disclosure column to transparency_results; "
                        "rows written before it read as not assessed."
                    )
                if "warnings" not in columns:
                    conn.execute(
                        "ALTER TABLE transparency_results ADD COLUMN warnings TEXT"
                    )
                    logger.info(
                        "Added warnings column to transparency_results; "
                        "caveats stored before it were never written down."
                    )
                if "coi_disclosed" in columns:
                    self._retract_migrated_coi_indicators(conn)
                    try:
                        conn.execute(
                            "ALTER TABLE transparency_results "
                            "DROP COLUMN coi_disclosed"
                        )
                        logger.info(
                            "Dropped the transparency_results.coi_disclosed "
                            "column, which was 1 for every row written by an "
                            "analysis that ran, regardless of what was found."
                        )
                    except sqlite3.OperationalError as e:
                        # DROP COLUMN needs SQLite >= 3.35, and Python commits
                        # DDL as it goes, so a hard failure here would leave
                        # the two ADDs applied and fail identically on every
                        # later start -- an app that never opens again over a
                        # column no reader touches any more.
                        logger.warning(
                            "Could not drop the obsolete "
                            "transparency_results.coi_disclosed column (%s). "
                            "It is left in place and read by nothing.",
                            e,
                        )
                conn.commit()
        except sqlite3.Error as e:
            # Reported, not just logged: without the columns the reader loses
            # the caveats and every badge falls back to "not assessed", and a
            # storage failure is not something to discover later (rule 8).
            logger.error(
                "Failed to migrate transparency_results at %s: %s",
                self._storage_config.sqlite_path,
                e,
            )
            raise SQLiteError(
                f"Failed to migrate transparency_results at "
                f"{self._storage_config.sqlite_path}: {e}"
            ) from e

    @staticmethod
    def _stored_json_list(
        raw: str | bytes | None, document_id: str, column: str
    ) -> tuple[list[str], bool]:
        """Read a JSON array column without trusting what is in it.

        Golden rule 1: a row is data. A column that will not parse, or that
        holds something other than a list, must not take down the batch the
        rest of the documents are in -- one unreadable cache row would
        otherwise lose a whole review after its citations were extracted.

        The second return value is why this is not just a ``try``: an empty
        list read off an unreadable column is an absence nobody established,
        and the caller owes the reader a caveat rather than a silent "no
        risk indicators found".

        Args:
            raw: The column's stored text, possibly ``None``, or bytes when
                it was not UTF-8 (see ``_text_or_bytes``).
            document_id: Whose row this is, for the log line.
            column: The column's name, for the log line.

        Returns:
            The stored list of strings, and whether it was readable. An
            empty, readable column returns ``([], True)``.
        """
        if not raw:
            return [], True
        if isinstance(raw, bytes):
            # json.loads would decode it and raise UnicodeDecodeError, which
            # is neither of the errors caught below
            logger.warning(
                "%s for document %s is not UTF-8 text; treating it as empty.",
                column,
                document_id,
            )
            return [], False
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, TypeError, RecursionError):
            # RecursionError: a value nested deeply enough to exhaust the
            # parser, which would otherwise fail the whole batch
            logger.warning(
                "Could not read %s for document %s; treating it as empty.",
                column,
                document_id,
            )
            return [], False
        if not isinstance(value, list):
            logger.warning(
                "%s for document %s is %s, not a list; treating it as empty.",
                column,
                document_id,
                type(value).__name__,
            )
            return [], False
        return [str(item) for item in value], True

    @staticmethod
    def _unreadable_column_caveat(column: str) -> str:
        """Tell the reader a stored column could not be read.

        Args:
            column: The column's name, as the reader is told it.

        Returns:
            One sentence, ending in a full stop.
        """
        # Imported here, not at module scope: this file's imports sit below a
        # required ``register_adapter`` call, so a new top-level one would be
        # an E402 of its own.
        from .analysis_failures import unassessed_caveat

        return unassessed_caveat(
            f"This study's stored {column.replace('_', ' ')} could not be read",
            "what a previous analysis recorded",
        )

    @classmethod
    def _stored_coi_disclosure(
        cls, raw: str | bytes | None, document_id: str
    ) -> tuple[str, str | None]:
        """Map a stored COI disclosure to one of the three known states.

        A NULL is what the migration leaves on every pre-#352 row and means
        "not assessed". Anything else unrecognised is a value this build does
        not know how to report, and the one thing it must not do is pass it
        to a badge that would title-case it into a finding. Nor may it pass
        silently: a High the lost value explained would otherwise be put
        down to a settings change (#386).

        Args:
            raw: The column's stored text, possibly ``None``, or bytes when
                it was not UTF-8 -- unrecognised like any other value.
            document_id: Whose row this is, for the log line.

        Returns:
            One of the three ``COI_*`` constants, and the caveat to append
            when the stored value could not be read.
        """
        from .transparency import COI_DISCLOSED, COI_NOT_ASSESSED, COI_NOT_STATED

        if raw in (COI_DISCLOSED, COI_NOT_STATED, COI_NOT_ASSESSED):
            return str(raw), None
        if not raw:
            return COI_NOT_ASSESSED, None
        logger.warning(
            "Document %s has an unrecognised coi_disclosure %r; reading "
            "it as not assessed.",
            document_id,
            raw,
        )
        return COI_NOT_ASSESSED, cls._unreadable_column_caveat(
            "conflict of interest disclosure"
        )

    @classmethod
    def _stored_transparency_lists(
        cls, row: sqlite3.Row
    ) -> tuple[list[str], list[str]]:
        """Read a row's indicator and caveat lists, saying so if one was lost.

        An empty list read off a column that would not parse is an absence
        nobody established -- the same defect this table was migrated to
        remove -- so an unreadable column earns the reader a caveat rather
        than a silently shorter list.

        Args:
            row: The ``transparency_results`` row being rebuilt.

        Returns:
            The risk indicators and the caveats, the latter carrying a note
            for each column that could not be read.
        """
        document_id = row["document_id"]
        indicators, indicators_ok = cls._stored_json_list(
            row["risk_indicators"], document_id, "risk_indicators"
        )
        caveats, caveats_ok = cls._stored_json_list(
            row["warnings"], document_id, "warnings"
        )
        if not indicators_ok:
            caveats.append(cls._unreadable_column_caveat("risk indicators"))
        if not caveats_ok:
            caveats.append(cls._unreadable_column_caveat("analysis caveats"))
        return indicators, caveats

    @staticmethod
    def _stored_score_components(
        row: sqlite3.Row,
    ) -> tuple["ScoreComponent", ...] | None:
        """Read a row's score terms, as long as they explain its score.

        A breakdown that will not read, that is empty, or that adds up to a
        different score is ``None`` -- "not recorded" -- and the high-risk
        section then says the breakdown is not available rather than print
        a sum the reader can check and find false. That caveat is the whole
        report of the loss: the breakdown is shown nowhere else.

        Args:
            row: The ``transparency_results`` row being rebuilt.

        Returns:
            The terms, or ``None`` when NULL or unusable.
        """
        from .transparency_terms import ScoreComponent, components_explain_score

        raw = row["score_components"]
        if raw is None:
            return None
        try:
            items = json.loads(raw)
            if not isinstance(items, list):
                raise ValueError("score_components is not a list")
            components = tuple(ScoreComponent.from_dict(item) for item in items)
        except (ValueError, TypeError, RecursionError) as error:
            # ValueError covers UnicodeDecodeError on non-UTF-8 bytes;
            # RecursionError a value nested deeply enough to exhaust the parser
            logger.warning(
                "Document %s has unreadable score_components (%s); "
                "showing it without a breakdown.",
                row["document_id"],
                type(error).__name__,
            )
            return None
        if not components_explain_score(components, row["transparency_score"]):
            logger.warning(
                "Document %s has score_components that do not add up to its "
                "score of %s; showing it without a breakdown.",
                row["document_id"],
                row["transparency_score"],
            )
            return None
        return components

    def _migrate_transparency_source_reachability(self) -> None:
        """Record whether an analysis reached its sources, for older rows.

        ``sources_unreachable`` distinguishes an analysis that asked every
        source it needed from one that could not read a source at all. The
        second is provisional: a throttled PubMed does not raise -- the fetch
        returns "unreachable" and the analysis finishes with a caveat and a
        score that fell because nothing could be established. Without the
        column such a row was stamped with the current version and served
        from cache forever, so a transient outage became a permanent risk
        claim against a study (#346, #360).

        Rows written before the column default to 0. That is not a claim
        that their sources answered: those rows carry an analyser version
        older than this build's, so ``is_current`` already makes every one of
        them pending, and they are re-analysed before anyone reads them.

        Raises:
            SQLiteError: If the column cannot be added. This runs from
                ``_init_sqlite``, so it aborts construction: without it every
                read of a stored assessment raises on a missing key.
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute("PRAGMA table_info(transparency_results)")
                columns = [row["name"] for row in cursor.fetchall()]
                if "sources_unreachable" not in columns:
                    conn.execute(
                        "ALTER TABLE transparency_results "
                        "ADD COLUMN sources_unreachable INTEGER DEFAULT 0"
                    )
                    logger.info(
                        "Added sources_unreachable to transparency_results; "
                        "rows written before it are superseded anyway."
                    )
                conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(
                f"Could not add transparency_results.sources_unreachable: {e}"
            ) from e

    def _migrate_transparency_score_components(self) -> None:
        """Give older tables the column a score's terms are stored in (#386).

        Rows written before it read NULL, which is "not recorded": the
        report then says the breakdown is not available rather than listing
        none.

        Raises:
            SQLiteError: If the column cannot be added. Runs from
                ``_init_sqlite``, so it aborts construction.
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute("PRAGMA table_info(transparency_results)")
                columns = [row["name"] for row in cursor.fetchall()]
                if "score_components" not in columns:
                    conn.execute(
                        "ALTER TABLE transparency_results "
                        "ADD COLUMN score_components TEXT"
                    )
                    logger.info("Added score_components to transparency_results.")
                conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(
                f"Could not add transparency_results.score_components: {e}"
            ) from e

    def _migrate_document_publication_types(self) -> None:
        """Give older databases the column a record's publication types live in.

        Rows written before it read NULL, which is "not recorded", not
        "the record had none" (``[]``).

        Raises:
            SQLiteError: If the column cannot be added. Runs from
                ``_init_sqlite``, so it aborts construction.
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute("PRAGMA table_info(documents)")
                columns = [row["name"] for row in cursor.fetchall()]
                if "publication_types" not in columns:
                    conn.execute(
                        "ALTER TABLE documents ADD COLUMN publication_types TEXT"
                    )
                    logger.info("Added publication_types to documents.")
                conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(
                f"Could not add documents.publication_types: {e}"
            ) from e

    def _migrate_document_indexing(self) -> None:
        """Give older databases the columns PubMed's indexing status lives in.

        Raises:
            SQLiteError: If a column cannot be added.
        """
        try:
            with self._sqlite_connection() as conn:
                columns = {
                    row["name"]
                    for row in conn.execute("PRAGMA table_info(documents)")
                }
                for column in ("medline_status", "indexing_method"):
                    if column not in columns:
                        conn.execute(f"ALTER TABLE documents ADD COLUMN {column} TEXT")
                        logger.info("Added %s to documents.", column)
                conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(f"Could not add documents indexing columns: {e}") from e

    def _sweep_orphaned_document_vectors(self) -> None:
        """Delete vectors whose document row is gone (idempotent).

        The old ``INSERT OR REPLACE`` upsert gave a re-added document a new
        rowid and left its vector behind under the old one.

        Raises:
            SQLiteError: If the sweep fails. Runs from ``_init_sqlite``.
        """
        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    "DELETE FROM vec_documents "
                    "WHERE rowid NOT IN (SELECT rowid FROM documents)"
                )
                conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(f"Could not sweep orphaned vectors: {e}") from e

    @staticmethod
    def _sweep_orphan_chunk_vectors(conn: sqlite3.Connection) -> int:
        """Delete chunk vectors whose chunk row is gone (idempotent).

        The old ``INSERT OR REPLACE`` chunk upsert gave a re-added chunk a new
        rowid and left its vector behind under the old one (#592). Runs on
        every open, from ``_init_sqlite``.

        Args:
            conn: The open connection to sweep on.

        Returns:
            The number of vectors removed.

        Raises:
            SQLiteError: If the sweep fails.
        """
        try:
            removed = conn.execute(
                "DELETE FROM vec_chunks WHERE rowid NOT IN (SELECT rowid FROM chunks)"
            ).rowcount
            conn.commit()
        except sqlite3.Error as e:
            raise SQLiteError(f"Could not sweep orphaned chunk vectors: {e}") from e
        if removed > 0:
            logger.info(f"Removed {removed} orphaned chunk vectors.")
        return removed

    @staticmethod
    def _retract_migrated_coi_indicators(conn: sqlite3.Connection) -> None:
        """Remove the missing-COI indicator from rows that never established it.

        The dropped ``coi_disclosed`` column is not the only place the
        fabricated finding was written down: the old analyser appended
        ``"No conflict of interest statement found"`` to ``risk_indicators``
        for exactly the studies whose COI was never assessed, and the badge
        renders that list verbatim. Left alone it would sit under a tooltip
        now reading "Conflicts of Interest: Not assessed" -- the retracted
        claim displayed beside its own retraction (#352).

        The stored score and risk level are still stale (#145) and are not
        recomputed; this removes only the reader-facing sentence.

        Args:
            conn: The open connection to migrate on.
        """
        # Imported here rather than at module scope: the analyzer package
        # pulls in ``requests``/``urllib3``, and storage is on the startup
        # path for the CLI as well as the GUI.
        from .study_transparency_analyzer.study_transparency_analyzer import (
            RISK_INDICATOR_MISSING_COI_STATEMENT,
        )

        retracted = 0
        rows = conn.execute(
            "SELECT document_id, risk_indicators FROM transparency_results "
            "WHERE risk_indicators LIKE ?",
            (f"%{RISK_INDICATOR_MISSING_COI_STATEMENT}%",),
        ).fetchall()
        for row in rows:
            try:
                indicators = json.loads(row["risk_indicators"] or "[]")
            except (json.JSONDecodeError, TypeError):
                # Golden rule 1: the column is data, not something to trust.
                # A row we cannot read is left exactly as it is.
                logger.warning(
                    "Could not read risk_indicators for document %s; its "
                    "indicators are left unchanged.",
                    row["document_id"],
                )
                continue
            if not isinstance(indicators, list):
                continue
            kept = [i for i in indicators if i != RISK_INDICATOR_MISSING_COI_STATEMENT]
            if len(kept) != len(indicators):
                conn.execute(
                    "UPDATE transparency_results SET risk_indicators = ? "
                    "WHERE document_id = ?",
                    (json.dumps(kept), row["document_id"]),
                )
                retracted += 1
        if retracted:
            logger.info(
                "Removed the missing-COI risk indicator from %d row(s) whose "
                "disclosure was never actually assessed.",
                retracted,
            )

    def _migrate_scored_documents_constraint(self) -> None:
        """
        Migrate scored_documents table to allow negative error codes.

        The original CHECK constraint was `score BETWEEN 1 AND 5` which
        prevented storing error codes (negative values). This migration
        recreates the table with the new constraint `score BETWEEN -100 AND 5`.
        """
        try:
            with self._sqlite_connection() as conn:
                # Check if migration is needed by examining table SQL
                cursor = conn.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='table' AND name='scored_documents'"
                )
                row = cursor.fetchone()
                if row is None:
                    # Table doesn't exist yet, will be created with new schema
                    return

                table_sql = row["sql"]
                # Check if old constraint exists
                if "score BETWEEN 1 AND 5" not in table_sql:
                    # Already migrated or different constraint
                    return

                logger.info(
                    "Migrating scored_documents table to allow negative error codes"
                )

                # Recreate table with new constraint (SQLite table rebuild)
                conn.execute("ALTER TABLE scored_documents RENAME TO _scored_documents_old")
                conn.execute(
                    """
                    CREATE TABLE scored_documents (
                        id TEXT PRIMARY KEY,
                        checkpoint_id TEXT NOT NULL,
                        document_id TEXT NOT NULL,
                        score INTEGER NOT NULL CHECK (score BETWEEN -100 AND 5),
                        explanation TEXT,
                        evaluator_id TEXT,
                        latency_ms INTEGER,
                        tokens_input INTEGER,
                        tokens_output INTEGER,
                        cost_usd REAL,
                        scored_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (checkpoint_id) REFERENCES review_checkpoints(id),
                        FOREIGN KEY (evaluator_id) REFERENCES evaluators(id)
                    )
                    """
                )
                # Copy existing data
                conn.execute(
                    """
                    INSERT INTO scored_documents
                    SELECT * FROM _scored_documents_old
                    """
                )
                # Drop old table
                conn.execute("DROP TABLE _scored_documents_old")
                conn.commit()
                logger.info("Successfully migrated scored_documents table")

        except sqlite3.Error as e:
            logger.warning(f"Failed to migrate scored_documents constraint: {e}")

    @contextmanager
    def _sqlite_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """
        Context manager for SQLite connections with sqlite-vec extension.

        Yields:
            SQLite connection with Row factory and sqlite-vec loaded
        """
        conn = sqlite3.connect(
            self._storage_config.sqlite_path,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
        )
        conn.row_factory = sqlite3.Row
        # Enable extension loading and load sqlite-vec
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        except AttributeError:
            raise RuntimeError(
                "This Python was built without SQLite loadable extension support. "
                "bmlibrarian-lite requires a Python with --enable-loadable-sqlite-extensions. "
                "If using 'uv tool install', specify a compatible Python, e.g.:\n"
                "  uv tool install --python $(brew --prefix)/bin/python3 bmlibrarian-lite\n"
                "Or install via: uv pip install bmlibrarian-lite"
            ) from None
        try:
            yield conn
        finally:
            conn.close()

    def _get_sqlite_schema(self) -> str:
        """
        Return SQLite schema definition.

        Uses CREATE IF NOT EXISTS for idempotency.

        Returns:
            SQL schema string
        """
        return """
        -- Documents (authoritative source for document metadata)
        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            abstract TEXT,
            authors TEXT,  -- JSON array
            year INTEGER,
            journal TEXT,
            doi TEXT,
            pmid TEXT,
            pmc_id TEXT,
            url TEXT,
            mesh_terms TEXT,  -- JSON array
            source TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            publication_types TEXT,  -- JSON array; NULL = not recorded
            medline_status TEXT,
            indexing_method TEXT
        );

        -- Search sessions
        CREATE TABLE IF NOT EXISTS search_sessions (
            id TEXT PRIMARY KEY,
            query TEXT NOT NULL,
            natural_language_query TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            document_count INTEGER DEFAULT 0,
            metadata TEXT DEFAULT '{}'
        );

        -- Review checkpoints
        CREATE TABLE IF NOT EXISTS review_checkpoints (
            id TEXT PRIMARY KEY,
            research_question TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            step TEXT DEFAULT 'start',
            search_session_id TEXT,
            report TEXT,
            metadata TEXT DEFAULT '{}',
            FOREIGN KEY (search_session_id) REFERENCES search_sessions(id)
        );

        -- Evaluators (models or humans that produce evaluations)
        CREATE TABLE IF NOT EXISTS evaluators (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL CHECK (type IN ('model', 'human')),
            display_name TEXT NOT NULL,
            provider TEXT,
            model_name TEXT,
            temperature REAL,
            max_tokens INTEGER,
            top_p REAL,
            top_k INTEGER,
            human_name TEXT,
            human_email TEXT,
            description TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- Scored documents (linked to checkpoints and evaluators)
        CREATE TABLE IF NOT EXISTS scored_documents (
            id TEXT PRIMARY KEY,
            checkpoint_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            score INTEGER NOT NULL CHECK (score BETWEEN -100 AND 5),
            explanation TEXT,
            evaluator_id TEXT,
            latency_ms INTEGER,
            tokens_input INTEGER,
            tokens_output INTEGER,
            cost_usd REAL,
            scored_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (checkpoint_id) REFERENCES review_checkpoints(id),
            FOREIGN KEY (evaluator_id) REFERENCES evaluators(id)
        );

        -- Citations (linked to checkpoints)
        CREATE TABLE IF NOT EXISTS citations (
            id TEXT PRIMARY KEY,
            checkpoint_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            passage TEXT NOT NULL,
            relevance_score INTEGER,
            context TEXT,
            FOREIGN KEY (checkpoint_id) REFERENCES review_checkpoints(id)
        );

        -- User settings
        CREATE TABLE IF NOT EXISTS user_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- PubMed cache
        CREATE TABLE IF NOT EXISTS pubmed_cache (
            query_hash TEXT PRIMARY KEY,
            response TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL
        );

        -- Interrogation sessions
        CREATE TABLE IF NOT EXISTS interrogation_sessions (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            document_title TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            messages TEXT DEFAULT '[]',
            metadata TEXT DEFAULT '{}'
        );

        -- Benchmark runs (for comparing evaluators)
        CREATE TABLE IF NOT EXISTS benchmark_runs (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            question TEXT NOT NULL,
            question_hash TEXT,
            task_type TEXT NOT NULL,
            evaluator_ids TEXT NOT NULL,
            document_ids TEXT NOT NULL,
            status TEXT DEFAULT 'pending' CHECK (
                status IN ('pending', 'running', 'completed', 'failed', 'cancelled')
            ),
            progress_current INTEGER DEFAULT 0,
            progress_total INTEGER DEFAULT 0,
            error_message TEXT,
            results_summary TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMP,
            completed_at TIMESTAMP
        );

        -- Pivot table linking questions to documents found
        CREATE TABLE IF NOT EXISTS question_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_hash TEXT NOT NULL,
            document_id TEXT NOT NULL,
            search_session_id TEXT,
            found_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(question_hash, document_id)
        );

        -- Document chunks for interrogation
        CREATE TABLE IF NOT EXISTS chunks (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            title TEXT,
            content TEXT NOT NULL,
            chunk_index INTEGER NOT NULL,
            total_chunks INTEGER,
            metadata TEXT DEFAULT '{}',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (source_id) REFERENCES documents(id)
        );

        -- Study classifications (linked to documents and evaluators)
        CREATE TABLE IF NOT EXISTS study_classifications (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL,
            study_design TEXT NOT NULL,
            is_randomized INTEGER,
            is_blinded TEXT,
            sample_size INTEGER,
            confidence REAL NOT NULL,
            raw_response TEXT,
            evaluator_id TEXT,
            latency_ms INTEGER,
            tokens_input INTEGER,
            tokens_output INTEGER,
            cost_usd REAL,
            classified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (document_id) REFERENCES documents(id),
            FOREIGN KEY (evaluator_id) REFERENCES evaluators(id)
        );

        -- Create indexes for common queries
        CREATE INDEX IF NOT EXISTS idx_search_sessions_created
            ON search_sessions(created_at);
        CREATE INDEX IF NOT EXISTS idx_checkpoints_updated
            ON review_checkpoints(updated_at);
        CREATE INDEX IF NOT EXISTS idx_scored_docs_checkpoint
            ON scored_documents(checkpoint_id);
        CREATE INDEX IF NOT EXISTS idx_scored_docs_evaluator
            ON scored_documents(evaluator_id);
        CREATE INDEX IF NOT EXISTS idx_scored_docs_doc_eval
            ON scored_documents(document_id, evaluator_id);
        CREATE INDEX IF NOT EXISTS idx_citations_checkpoint
            ON citations(checkpoint_id);
        CREATE INDEX IF NOT EXISTS idx_pubmed_cache_expires
            ON pubmed_cache(expires_at);
        CREATE INDEX IF NOT EXISTS idx_interrogation_sessions_created
            ON interrogation_sessions(created_at);
        CREATE INDEX IF NOT EXISTS idx_evaluators_type
            ON evaluators(type);
        CREATE INDEX IF NOT EXISTS idx_evaluators_provider
            ON evaluators(provider);
        CREATE INDEX IF NOT EXISTS idx_benchmark_runs_status
            ON benchmark_runs(status);
        CREATE INDEX IF NOT EXISTS idx_benchmark_runs_task
            ON benchmark_runs(task_type);
        -- Note: idx_benchmark_runs_question_hash is created in migration
        -- to handle existing databases without the question_hash column
        CREATE INDEX IF NOT EXISTS idx_question_documents_question_hash
            ON question_documents(question_hash);
        CREATE INDEX IF NOT EXISTS idx_question_documents_document_id
            ON question_documents(document_id);
        CREATE INDEX IF NOT EXISTS idx_documents_pmid
            ON documents(pmid);
        CREATE INDEX IF NOT EXISTS idx_documents_doi
            ON documents(doi);
        CREATE INDEX IF NOT EXISTS idx_chunks_source_id
            ON chunks(source_id);
        CREATE INDEX IF NOT EXISTS idx_study_classifications_document
            ON study_classifications(document_id);
        CREATE INDEX IF NOT EXISTS idx_study_classifications_evaluator
            ON study_classifications(evaluator_id);
        CREATE INDEX IF NOT EXISTS idx_study_classifications_doc_eval
            ON study_classifications(document_id, evaluator_id);

        -- Transparency analysis results
        CREATE TABLE IF NOT EXISTS transparency_results (
            document_id TEXT PRIMARY KEY,
            transparency_score INTEGER NOT NULL,
            risk_level TEXT NOT NULL,
            industry_funding_detected INTEGER NOT NULL DEFAULT 0,
            industry_funding_confidence REAL DEFAULT 0.0,
            data_availability_level TEXT DEFAULT 'unknown',
            coi_disclosure TEXT DEFAULT 'not_assessed',
            trial_registered INTEGER DEFAULT 0,
            trial_results_compliant INTEGER DEFAULT 0,
            outcome_switching_detected INTEGER DEFAULT 0,
            risk_indicators TEXT,  -- JSON array
            warnings TEXT,  -- JSON array
            tier_downgrade_applied INTEGER DEFAULT 0,
            analyzed_at TEXT NOT NULL,
            analyzer_version TEXT DEFAULT '1.0',
            sources_unreachable INTEGER DEFAULT 0,
            full_text_analyzed INTEGER DEFAULT 0,
            score_components TEXT,  -- JSON array; NULL = not recorded (#386)
            FOREIGN KEY (document_id) REFERENCES documents(id)
        );

        CREATE INDEX IF NOT EXISTS idx_transparency_results_risk_level
            ON transparency_results(risk_level);
        CREATE INDEX IF NOT EXISTS idx_transparency_results_score
            ON transparency_results(transparency_score);
        """

    # =========================================================================
    # Helper Functions for sqlite-vec
    # =========================================================================

    @staticmethod
    def _serialize_embedding(embedding: list[float]) -> bytes:
        """
        Serialize embedding to bytes for sqlite-vec storage.

        Args:
            embedding: List of floats

        Returns:
            Packed bytes in float32 format
        """
        return struct.pack(f"{len(embedding)}f", *embedding)

    def _get_document_rowid(self, conn: sqlite3.Connection, doc_id: str) -> Optional[int]:
        """
        Get the rowid for a document from the vec_documents table.

        Args:
            conn: SQLite connection
            doc_id: Document ID

        Returns:
            Rowid if found, None otherwise
        """
        # We use a mapping table or store doc_id -> rowid
        # For simplicity, we use hash of doc_id as rowid
        cursor = conn.execute(
            "SELECT rowid FROM documents WHERE id = ?",
            (doc_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else None

    # =========================================================================
    # Document Operations
    # =========================================================================

    def add_document(
        self,
        document: LiteDocument,
        embedding_function: Any = None,
    ) -> str:
        """
        Add a document to the storage.

        Args:
            document: Document to add
            embedding_function: Embedding function that has embed_single() method

        Returns:
            Document ID

        Raises:
            SQLiteError: If database operation fails

        Example:
            from bmlibrarian_lite.embeddings import LiteEmbedder

            embedder = LiteEmbedder()
            doc = LiteDocument(
                id="pmid-12345",
                title="Example Study",
                abstract="This study examines...",
                authors=["Smith J", "Jones A"],
                year=2023,
            )
            doc_id = storage.add_document(doc, embedding_function=embedder)
        """
        # Embedded before the write transaction opens: the model can be slow,
        # and an open transaction locks out every other writer meanwhile.
        embedding_bytes = None
        if embedding_function and document.abstract:
            embedding_bytes = self._serialize_embedding(
                embedding_function.embed_single(document.abstract)
            )
        try:
            with self._sqlite_connection() as conn:
                # Insert document metadata
                conn.execute(
                    UPSERT_DOCUMENT_SQL,
                    (
                        document.id,
                        document.title,
                        document.abstract,
                        json.dumps(document.authors),
                        document.year,
                        document.journal,
                        document.doi,
                        document.pmid,
                        document.pmc_id,
                        document.url,
                        json.dumps(document.mesh_terms),
                        document.source.value,
                        _types_to_json(document.publication_types),
                        document.medline_status,
                        document.indexing_method,
                    ),
                )

                # Get rowid for the document
                cursor = conn.execute(
                    "SELECT rowid FROM documents WHERE id = ?",
                    (document.id,),
                )
                rowid = cursor.fetchone()[0]

                # Generate and store embedding if function provided
                if embedding_bytes is not None:
                    # Delete existing embedding if any
                    conn.execute(
                        "DELETE FROM vec_documents WHERE rowid = ?",
                        (rowid,),
                    )
                    # Insert new embedding
                    conn.execute(
                        "INSERT INTO vec_documents(rowid, embedding) VALUES (?, ?)",
                        (rowid, embedding_bytes),
                    )

                conn.commit()
                logger.debug(f"Added document {document.id} to storage")
                return document.id
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to add document {document.id}: {e}") from e

    def upsert_document(
        self,
        document: LiteDocument,
        embedding_function: Any = None,
    ) -> str:
        """
        Insert or update a document in the storage.

        This is an alias for add_document, which already performs upsert
        operations.

        Args:
            document: Document to insert or update
            embedding_function: Optional embedding function

        Returns:
            Document ID
        """
        return self.add_document(document, embedding_function)

    def add_documents(
        self,
        documents: list[LiteDocument],
        embedding_function: Any = None,
    ) -> list[str]:
        """
        Add multiple documents to storage.

        Args:
            documents: List of documents to add
            embedding_function: Embedding function that has embed() method

        Returns:
            List of document IDs

        Raises:
            SQLiteError: If database operation fails

        Example:
            docs = [doc1, doc2, doc3]
            ids = storage.add_documents(docs, embedding_function=embedder)
            print(f"Added {len(ids)} documents")
        """
        if not documents:
            return []

        # Embedded before the write transaction opens (see add_document).
        embeddings: dict[str, bytes] = {}
        if embedding_function:
            with_abstract = [doc for doc in documents if doc.abstract]
            if with_abstract:
                vectors = embedding_function.embed([d.abstract for d in with_abstract])
                embeddings = {
                    d.id: self._serialize_embedding(v)
                    for d, v in zip(with_abstract, vectors, strict=True)
                }

        try:
            with self._sqlite_connection() as conn:
                ids = []

                # Batch insert documents
                for doc in documents:
                    conn.execute(
                        UPSERT_DOCUMENT_SQL,
                        (
                            doc.id,
                            doc.title,
                            doc.abstract,
                            json.dumps(doc.authors),
                            doc.year,
                            doc.journal,
                            doc.doi,
                            doc.pmid,
                            doc.pmc_id,
                            doc.url,
                            json.dumps(doc.mesh_terms),
                            doc.source.value,
                            _types_to_json(doc.publication_types),
                            doc.medline_status,
                            doc.indexing_method,
                        ),
                    )
                    ids.append(doc.id)

                for doc_id, embedding_bytes in embeddings.items():
                    rowid = conn.execute(
                        "SELECT rowid FROM documents WHERE id = ?", (doc_id,)
                    ).fetchone()[0]
                    # Delete existing embedding if any
                    conn.execute("DELETE FROM vec_documents WHERE rowid = ?", (rowid,))
                    conn.execute(
                        "INSERT INTO vec_documents(rowid, embedding) VALUES (?, ?)",
                        (rowid, embedding_bytes),
                    )

                conn.commit()
                logger.info(f"Added {len(documents)} documents to storage")
                return ids
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to add {len(documents)} documents: {e}") from e

    def get_document(
        self,
        document_id: str,
        embedding_function: Any = None,
    ) -> Optional[LiteDocument]:
        """
        Retrieve a document by ID.

        Args:
            document_id: Document ID to retrieve
            embedding_function: Unused, kept for API compatibility

        Returns:
            Document if found, None otherwise

        Raises:
            SQLiteError: If database query fails

        Example:
            doc = storage.get_document("pmid-12345678")
            if doc:
                print(f"Found: {doc.title}")
            else:
                print("Document not found")
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT id, title, abstract, authors, year, journal,
                           doi, pmid, pmc_id, url, mesh_terms, source,
                           publication_types, medline_status, indexing_method
                    FROM documents
                    WHERE id = ?
                    """,
                    (document_id,),
                )
                row = cursor.fetchone()

                if not row:
                    return None

                return LiteDocument(
                    id=row["id"],
                    title=row["title"],
                    abstract=row["abstract"],
                    authors=json.loads(row["authors"] or "[]"),
                    year=row["year"],
                    journal=row["journal"],
                    doi=row["doi"],
                    pmid=row["pmid"],
                    pmc_id=row["pmc_id"],
                    url=row["url"],
                    mesh_terms=json.loads(row["mesh_terms"] or "[]"),
                    source=DocumentSource(row["source"]),
                    publication_types=_types_from_json(row["publication_types"]),
                    medline_status=row["medline_status"],
                    indexing_method=row["indexing_method"],
                )
        except sqlite3.Error as e:
            logger.error(f"Failed to get document {document_id}: {e}")
            raise SQLiteError(f"Failed to get document {document_id}: {e}") from e

    def get_documents(
        self,
        document_ids: list[str],
        embedding_function: Any = None,
    ) -> list[LiteDocument]:
        """
        Retrieve multiple documents by ID.

        Args:
            document_ids: List of document IDs
            embedding_function: Unused, kept for API compatibility

        Returns:
            List of found documents (may be fewer than requested)

        Raises:
            SQLiteError: If database query fails

        Example:
            ids = ["pmid-123", "pmid-456", "pmid-789"]
            docs = storage.get_documents(ids)
            for doc in docs:
                print(f"{doc.id}: {doc.title}")
        """
        if not document_ids:
            return []

        try:
            with self._sqlite_connection() as conn:
                # Use parameterized query with placeholders
                placeholders = ",".join("?" * len(document_ids))
                cursor = conn.execute(
                    f"""
                    SELECT id, title, abstract, authors, year, journal,
                           doi, pmid, pmc_id, url, mesh_terms, source,
                           publication_types, medline_status, indexing_method
                    FROM documents
                    WHERE id IN ({placeholders})
                    """,
                    document_ids,
                )

                documents = []
                for row in cursor:
                    documents.append(LiteDocument(
                        id=row["id"],
                        title=row["title"],
                        abstract=row["abstract"],
                        authors=json.loads(row["authors"] or "[]"),
                        year=row["year"],
                        journal=row["journal"],
                        doi=row["doi"],
                        pmid=row["pmid"],
                        pmc_id=row["pmc_id"],
                        url=row["url"],
                        mesh_terms=json.loads(row["mesh_terms"] or "[]"),
                        source=DocumentSource(row["source"]),
                        publication_types=_types_from_json(row["publication_types"]),
                        medline_status=row["medline_status"],
                        indexing_method=row["indexing_method"],
                    ))

                return documents
        except sqlite3.Error as e:
            logger.error(f"Failed to get documents: {e}")
            raise SQLiteError(f"Failed to get {len(document_ids)} documents: {e}") from e

    def get_all_document_ids(self) -> set[str]:
        """
        Get all document IDs in the database.

        Returns:
            Set of all document IDs
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute("SELECT id FROM documents")
                return {row["id"] for row in cursor}
        except sqlite3.Error as e:
            logger.error(f"Failed to get document IDs: {e}")
            return set()

    def search_documents(
        self,
        query: str,
        n_results: int = 20,
        embedding_function: Any = None,
    ) -> list[LiteDocument]:
        """
        Search documents by semantic similarity using sqlite-vec.

        Args:
            query: Search query (natural language)
            n_results: Maximum number of results
            embedding_function: Embedding function with embed_single() method

        Returns:
            List of matching documents ordered by similarity

        Raises:
            SQLiteError: If database query fails

        Example:
            # Find documents about heart disease
            results = storage.search_documents(
                query="cardiovascular disease treatment",
                n_results=10,
                embedding_function=embedder
            )
            for doc in results:
                print(f"[{doc.year}] {doc.title}")
        """
        if not embedding_function:
            raise ValueError("embedding_function is required for semantic search")

        try:
            # Generate query embedding
            query_embedding = embedding_function.embed_single(query)
            query_bytes = self._serialize_embedding(query_embedding)

            with self._sqlite_connection() as conn:
                # KNN search using sqlite-vec
                # Note: sqlite-vec requires k=? in WHERE clause, not LIMIT
                cursor = conn.execute(
                    """
                    SELECT
                        d.id, d.title, d.abstract, d.authors, d.year,
                        d.journal, d.doi, d.pmid, d.pmc_id, d.url,
                        d.mesh_terms, d.source, d.publication_types,
                        d.medline_status, d.indexing_method,
                        v.distance
                    FROM vec_documents v
                    JOIN documents d ON d.rowid = v.rowid
                    WHERE v.embedding MATCH ? AND k = ?
                    ORDER BY v.distance
                    """,
                    (query_bytes, n_results),
                )

                documents = []
                for row in cursor:
                    documents.append(LiteDocument(
                        id=row["id"],
                        title=row["title"],
                        abstract=row["abstract"],
                        authors=json.loads(row["authors"] or "[]"),
                        year=row["year"],
                        journal=row["journal"],
                        doi=row["doi"],
                        pmid=row["pmid"],
                        pmc_id=row["pmc_id"],
                        url=row["url"],
                        mesh_terms=json.loads(row["mesh_terms"] or "[]"),
                        source=DocumentSource(row["source"]),
                        publication_types=_types_from_json(row["publication_types"]),
                        medline_status=row["medline_status"],
                        indexing_method=row["indexing_method"],
                    ))

                return documents
        except sqlite3.Error as e:
            raise SQLiteError(f"Semantic search failed for query: {e}") from e

    def delete_document(
        self,
        document_id: str,
        embedding_function: Any = None,
    ) -> bool:
        """
        Delete a document from storage.

        Args:
            document_id: Document ID to delete
            embedding_function: Unused, kept for API compatibility

        Returns:
            True if deleted, False otherwise
        """
        try:
            with self._sqlite_connection() as conn:
                # Get rowid first to delete from vec_documents
                cursor = conn.execute(
                    "SELECT rowid FROM documents WHERE id = ?",
                    (document_id,),
                )
                row = cursor.fetchone()

                if row:
                    rowid = row[0]
                    # Delete from vec_documents first (foreign key would fail otherwise)
                    conn.execute(
                        "DELETE FROM vec_documents WHERE rowid = ?",
                        (rowid,),
                    )
                    # Delete from documents
                    conn.execute(
                        "DELETE FROM documents WHERE id = ?",
                        (document_id,),
                    )
                    conn.commit()
                    logger.debug(f"Deleted document {document_id}")
                    return True
                return False
        except sqlite3.Error as e:
            logger.error(f"Failed to delete document {document_id}: {e}")
            return False

    # =========================================================================
    # Chunk Operations (for document interrogation)
    # =========================================================================

    def add_chunks(
        self,
        chunks: list[LiteChunk],
        embedding_function: Any = None,
    ) -> list[str]:
        """
        Add document chunks with embeddings for interrogation.

        A chunk already stored under its id is updated in place, so it keeps
        its rowid and the vector stored at it (#592). With no embedding
        function that vector is left as it was, even when the text changed.

        Args:
            chunks: List of LiteChunk objects
            embedding_function: Embedding function with embed() method

        Returns:
            List of chunk IDs

        Raises:
            SQLiteError: If database operation fails
        """
        if not chunks:
            return []

        try:
            with self._sqlite_connection() as conn:
                chunk_ids = []
                total_chunks = len(chunks)

                for chunk in chunks:
                    # Build metadata JSON
                    metadata = json.dumps({
                        "start_char": chunk.start_char,
                        "end_char": chunk.end_char,
                    })

                    conn.execute(
                        """
                        INSERT INTO chunks
                        (id, source_id, title, content, chunk_index, total_chunks, metadata)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            source_id = excluded.source_id,
                            title = excluded.title,
                            content = excluded.content,
                            chunk_index = excluded.chunk_index,
                            total_chunks = excluded.total_chunks,
                            metadata = excluded.metadata
                        """,
                        (
                            chunk.id,
                            chunk.document_id,
                            getattr(chunk, "title", None),
                            chunk.text,
                            chunk.chunk_index,
                            total_chunks,
                            metadata,
                        ),
                    )
                    chunk_ids.append(chunk.id)

                # Generate embeddings if function provided
                if embedding_function:
                    contents = [c.text for c in chunks]
                    embeddings = embedding_function.embed(contents)

                    for i, chunk in enumerate(chunks):
                        # Get rowid for the chunk
                        cursor = conn.execute(
                            "SELECT rowid FROM chunks WHERE id = ?",
                            (chunk.id,),
                        )
                        rowid = cursor.fetchone()[0]

                        embedding_bytes = self._serialize_embedding(embeddings[i])
                        # Delete existing embedding if any
                        conn.execute(
                            "DELETE FROM vec_chunks WHERE rowid = ?",
                            (rowid,),
                        )
                        conn.execute(
                            "INSERT INTO vec_chunks(rowid, embedding) VALUES (?, ?)",
                            (rowid, embedding_bytes),
                        )

                conn.commit()
                source_id = chunks[0].document_id if chunks else "unknown"
                logger.debug(f"Added {len(chunks)} chunks for document {source_id}")
                return chunk_ids
        except sqlite3.Error as e:
            source_id = chunks[0].document_id if chunks else "unknown"
            raise SQLiteError(f"Failed to add chunks for {source_id}: {e}") from e

    def search_chunks(
        self,
        query: str,
        document_id: Optional[str] = None,
        n_results: int = 5,
        embedding_function: Any = None,
    ) -> list[tuple[LiteChunk, float]]:
        """
        Search chunks by semantic similarity using sqlite-vec.

        Args:
            query: Search query
            document_id: Optional document ID to filter by
            n_results: Maximum results to return
            embedding_function: Embedding function with embed_single() method

        Returns:
            List of (LiteChunk, distance) tuples

        Raises:
            SQLiteError: If database query fails
        """
        if not embedding_function:
            raise ValueError("embedding_function is required for semantic search")

        try:
            query_embedding = embedding_function.embed_single(query)
            query_bytes = self._serialize_embedding(query_embedding)

            with self._sqlite_connection() as conn:
                # Note: sqlite-vec requires k=? in WHERE clause, not LIMIT
                if document_id:
                    cursor = conn.execute(
                        """
                        SELECT
                            c.id, c.source_id, c.title, c.content, c.chunk_index,
                            c.total_chunks, c.metadata, v.distance
                        FROM vec_chunks v
                        JOIN chunks c ON c.rowid = v.rowid
                        WHERE v.embedding MATCH ? AND k = ? AND c.source_id = ?
                        ORDER BY v.distance
                        """,
                        (query_bytes, n_results, document_id),
                    )
                else:
                    cursor = conn.execute(
                        """
                        SELECT
                            c.id, c.source_id, c.title, c.content, c.chunk_index,
                            c.total_chunks, c.metadata, v.distance
                        FROM vec_chunks v
                        JOIN chunks c ON c.rowid = v.rowid
                        WHERE v.embedding MATCH ? AND k = ?
                        ORDER BY v.distance
                        """,
                        (query_bytes, n_results),
                    )

                results = []
                for row in cursor:
                    metadata = json.loads(row["metadata"] or "{}")
                    chunk = LiteChunk(
                        id=row["id"],
                        document_id=row["source_id"],
                        text=row["content"],
                        chunk_index=row["chunk_index"],
                        start_char=metadata.get("start_char", 0),
                        end_char=metadata.get("end_char", 0),
                    )
                    results.append((chunk, row["distance"]))

                return results
        except sqlite3.Error as e:
            raise SQLiteError(f"Chunk search failed: {e}") from e

    def get_chunks_for_document(self, document_id: str) -> list[LiteChunk]:
        """
        Get all chunks for a document.

        Args:
            document_id: Document ID

        Returns:
            List of LiteChunk objects ordered by chunk_index
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT id, source_id, content, chunk_index, total_chunks, metadata
                    FROM chunks
                    WHERE source_id = ?
                    ORDER BY chunk_index
                    """,
                    (document_id,),
                )

                chunks = []
                for row in cursor:
                    metadata = json.loads(row["metadata"] or "{}")
                    chunks.append(LiteChunk(
                        id=row["id"],
                        document_id=row["source_id"],
                        text=row["content"],
                        chunk_index=row["chunk_index"],
                        start_char=metadata.get("start_char", 0),
                        end_char=metadata.get("end_char", 0),
                    ))
                return chunks
        except sqlite3.Error as e:
            logger.error(f"Failed to get chunks for {document_id}: {e}")
            return []

    def delete_chunks_for_document(self, document_id: str) -> int:
        """
        Delete all chunks for a document.

        Args:
            document_id: Document ID

        Returns:
            Number of chunks deleted
        """
        try:
            with self._sqlite_connection() as conn:
                # Get rowids to delete from vec_chunks
                cursor = conn.execute(
                    "SELECT rowid FROM chunks WHERE source_id = ?",
                    (document_id,),
                )
                rowids = [row[0] for row in cursor]

                # Delete embeddings
                for rowid in rowids:
                    conn.execute(
                        "DELETE FROM vec_chunks WHERE rowid = ?",
                        (rowid,),
                    )

                # Delete chunks
                conn.execute(
                    "DELETE FROM chunks WHERE source_id = ?",
                    (document_id,),
                )
                conn.commit()
                logger.debug(f"Deleted {len(rowids)} chunks for document {document_id}")
                return len(rowids)
        except sqlite3.Error as e:
            logger.error(f"Failed to delete chunks for {document_id}: {e}")
            return 0

    def count_chunks_for_document(self, source_id: str) -> int:
        """
        Count chunks for a document.

        Args:
            source_id: Source document ID

        Returns:
            Number of chunks
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE source_id = ?",
                    (source_id,),
                )
                return cursor.fetchone()[0]
        except sqlite3.Error:
            return 0

    def list_chunked_documents(self) -> list[dict]:
        """
        List all documents that have chunks stored.

        Returns:
            List of dictionaries with document_id, title, and chunk_count
        """
        try:
            with self._sqlite_connection() as conn:
                cursor = conn.execute(
                    """
                    SELECT source_id, title, COUNT(*) as chunk_count
                    FROM chunks
                    GROUP BY source_id, title
                    ORDER BY source_id
                    """
                )
                return [
                    {
                        "document_id": row["source_id"],
                        "title": row["title"],
                        "chunk_count": row["chunk_count"],
                    }
                    for row in cursor
                ]
        except sqlite3.Error as e:
            logger.error(f"Failed to list chunked documents: {e}")
            return []

    # =========================================================================
    # Search Session Operations
    # =========================================================================

    def create_search_session(
        self,
        query: str,
        natural_language_query: str,
        document_count: int = 0,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SearchSession:
        """
        Create a new search session.

        Records a PubMed search for history and reproducibility.

        Args:
            query: PubMed query string
            natural_language_query: Original natural language query
            document_count: Number of documents found
            metadata: Optional metadata

        Returns:
            Created search session

        Raises:
            SQLiteError: If database insert fails

        Example:
            session = storage.create_search_session(
                query="diabetes[MeSH] AND treatment",
                natural_language_query="How is diabetes treated?",
                document_count=42,
            )
            print(f"Session ID: {session.id}")
        """
        session_id = str(uuid.uuid4())
        now = datetime.now()

        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO search_sessions
                    (id, query, natural_language_query, created_at, document_count, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        query,
                        natural_language_query,
                        now,
                        document_count,
                        json.dumps(metadata or {}),
                    ),
                )
                conn.commit()

            return SearchSession(
                id=session_id,
                query=query,
                natural_language_query=natural_language_query,
                created_at=now,
                document_count=document_count,
                metadata=metadata or {},
            )
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to create search session: {e}") from e

    def get_search_sessions(self, limit: int = 50) -> list[SearchSession]:
        """
        Get recent search sessions.

        Args:
            limit: Maximum number of sessions to return

        Returns:
            List of search sessions, most recent first
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, query, natural_language_query, created_at,
                       document_count, metadata
                FROM search_sessions
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            )

            sessions = []
            for row in cursor:
                sessions.append(SearchSession(
                    id=row["id"],
                    query=row["query"],
                    natural_language_query=row["natural_language_query"],
                    created_at=row["created_at"],
                    document_count=row["document_count"],
                    metadata=json.loads(row["metadata"]),
                ))

            return sessions

    def get_search_session(self, session_id: str) -> Optional[SearchSession]:
        """
        Get a search session by ID.

        Args:
            session_id: Session ID

        Returns:
            Search session if found, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, query, natural_language_query, created_at,
                       document_count, metadata
                FROM search_sessions
                WHERE id = ?
                """,
                (session_id,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return SearchSession(
                id=row["id"],
                query=row["query"],
                natural_language_query=row["natural_language_query"],
                created_at=row["created_at"],
                document_count=row["document_count"],
                metadata=json.loads(row["metadata"]),
            )

    # =========================================================================
    # Review Checkpoint Operations
    # =========================================================================

    def create_checkpoint(
        self,
        research_question: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> ReviewCheckpoint:
        """
        Create a new review checkpoint.

        Creates a checkpoint to track systematic review progress.
        Use update_checkpoint() to update step and data.

        Args:
            research_question: The research question
            metadata: Optional metadata

        Returns:
            Created checkpoint

        Raises:
            SQLiteError: If database insert fails

        Example:
            checkpoint = storage.create_checkpoint(
                research_question="What are the effects of exercise on depression?"
            )
            print(f"Checkpoint ID: {checkpoint.id}")
            # Later: update progress
            storage.update_checkpoint(checkpoint.id, step="scoring")
        """
        checkpoint_id = str(uuid.uuid4())
        now = datetime.now()

        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO review_checkpoints
                    (id, research_question, created_at, updated_at, step, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        checkpoint_id,
                        research_question,
                        now,
                        now,
                        "start",
                        json.dumps(metadata or {}),
                    ),
                )
                conn.commit()

            return ReviewCheckpoint(
                id=checkpoint_id,
                research_question=research_question,
                created_at=now,
                updated_at=now,
                step="start",
                metadata=metadata or {},
            )
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to create checkpoint: {e}") from e

    def update_checkpoint(
        self,
        checkpoint_id: str,
        step: Optional[str] = None,
        search_session_id: Optional[str] = None,
        report: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        touch: bool = True,
    ) -> None:
        """
        Update a review checkpoint.

        Args:
            checkpoint_id: Checkpoint ID to update
            step: New workflow step
            search_session_id: Associated search session
            report: Generated report text
            metadata: Updated metadata
            touch: Whether to bump ``updated_at``, which orders the runs of a
                question; a later note on an old run (*Check again*) does not
        """
        updates = ["updated_at = ?"] if touch else []
        values: list[Any] = [datetime.now()] if touch else []

        if step is not None:
            updates.append("step = ?")
            values.append(step)
        if search_session_id is not None:
            updates.append("search_session_id = ?")
            values.append(search_session_id)
        if report is not None:
            updates.append("report = ?")
            values.append(report)
        if metadata is not None:
            updates.append("metadata = ?")
            values.append(json.dumps(metadata))
        if not updates:
            return  # untouched, nothing to write

        values.append(checkpoint_id)

        with self._sqlite_connection() as conn:
            conn.execute(
                f"UPDATE review_checkpoints SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            conn.commit()

    def get_checkpoint(self, checkpoint_id: str) -> Optional[ReviewCheckpoint]:
        """
        Get a checkpoint by ID.

        Args:
            checkpoint_id: Checkpoint ID to retrieve

        Returns:
            Checkpoint if found, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, research_question, created_at, updated_at, step,
                       search_session_id, report, metadata
                FROM review_checkpoints
                WHERE id = ?
                """,
                (checkpoint_id,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return ReviewCheckpoint(
                id=row["id"],
                research_question=row["research_question"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                step=row["step"],
                search_session_id=row["search_session_id"],
                report=row["report"],
                metadata=json.loads(row["metadata"]),
            )

    def get_recent_checkpoints(self, limit: int = 20) -> list[ReviewCheckpoint]:
        """
        Get recent review checkpoints.

        Args:
            limit: Maximum number to return

        Returns:
            List of checkpoints, most recent first
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, research_question, created_at, updated_at, step,
                       search_session_id, report, metadata
                FROM review_checkpoints
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit,),
            )

            checkpoints = []
            for row in cursor:
                checkpoints.append(ReviewCheckpoint(
                    id=row["id"],
                    research_question=row["research_question"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    step=row["step"],
                    search_session_id=row["search_session_id"],
                    report=row["report"],
                    metadata=json.loads(row["metadata"]),
                ))

            return checkpoints

    def get_checkpoint_for_question(
        self,
        question: str,
    ) -> Optional[ReviewCheckpoint]:
        """
        Get the most recent checkpoint for a research question.

        A checkpoint holding a report is preferred: a benchmark or a re-score
        creates a checkpoint for the question too, and the latest of those
        hid the review behind "No report found".

        Args:
            question: The research question text

        Returns:
            The most recent checkpoint with a report, else the most recent
            one; None if the question has none
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, research_question, created_at, updated_at, step,
                       search_session_id, report, metadata
                FROM review_checkpoints
                WHERE LOWER(TRIM(research_question)) = LOWER(TRIM(?))
                ORDER BY (report IS NOT NULL AND report != '') DESC,
                         updated_at DESC
                LIMIT 1
                """,
                (question,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return ReviewCheckpoint(
                id=row["id"],
                research_question=row["research_question"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                step=row["step"],
                search_session_id=row["search_session_id"],
                report=row["report"],
                metadata=json.loads(row["metadata"]),
            )

    def delete_checkpoint(self, checkpoint_id: str) -> bool:
        """
        Delete a checkpoint and associated data.

        Args:
            checkpoint_id: Checkpoint ID to delete

        Returns:
            True if deleted, False otherwise
        """
        with self._sqlite_connection() as conn:
            try:
                # Delete associated data first
                conn.execute(
                    "DELETE FROM citations WHERE checkpoint_id = ?",
                    (checkpoint_id,),
                )
                citation_reads_store.delete(conn, checkpoint_id)
                smart_search_store.delete(conn, checkpoint_id)
                conn.execute(
                    "DELETE FROM scored_documents WHERE checkpoint_id = ?",
                    (checkpoint_id,),
                )
                conn.execute(
                    "DELETE FROM review_checkpoints WHERE id = ?",
                    (checkpoint_id,),
                )
                conn.commit()
                logger.debug(f"Deleted checkpoint {checkpoint_id}")
                return True
            except Exception as e:
                logger.error(f"Failed to delete checkpoint {checkpoint_id}: {e}")
                return False

    # =========================================================================
    # Research Question Operations
    # =========================================================================

    def get_unique_research_questions(
        self,
        limit: int = 50,
    ) -> list[ResearchQuestionSummary]:
        """
        Get unique research questions from past search sessions.

        Returns a list of unique research questions with metadata about
        their most recent runs, document counts, and scoring status.

        Args:
            limit: Maximum number of questions to return

        Returns:
            List of ResearchQuestionSummary objects, most recent first
        """
        with self._sqlite_connection() as conn:
            # Get unique questions with aggregated data. The query is the newest
            # one that is not smart search's alternative.
            # shortcut: an alternative a source failed on is not recorded as run,
            # so it can be picked; mark alternatives in the session if that bites
            cursor = conn.execute(
                f"""
                SELECT
                    natural_language_query,
                    (
                        SELECT run.query
                        FROM search_sessions run
                        WHERE LOWER(TRIM(run.natural_language_query))
                            = LOWER(TRIM(search_sessions.natural_language_query))
                        ORDER BY run.query IN (
                            SELECT alternative.query
                            FROM {smart_search_store.TABLE} alternative
                            JOIN review_checkpoints rc ON rc.id = alternative.checkpoint_id
                            WHERE LOWER(TRIM(rc.research_question))
                                = LOWER(TRIM(run.natural_language_query))
                        ), run.created_at DESC
                        LIMIT 1
                    ) as pubmed_query,
                    MAX(created_at) as last_run_at,
                    SUM(document_count) as total_documents,
                    COUNT(*) as run_count
                FROM search_sessions
                GROUP BY LOWER(TRIM(natural_language_query))
                ORDER BY last_run_at DESC
                LIMIT ?
                """,
                (limit,),
            )

            summaries = []
            for row in cursor:
                question = row["natural_language_query"]
                question_hash = compute_question_hash(question)

                # Count scored documents for this question
                scored_count, failed_count = self._count_scored_documents_for_question(
                    conn, question
                )

                summaries.append(ResearchQuestionSummary(
                    question=question,
                    question_hash=question_hash,
                    pubmed_query=row["pubmed_query"],
                    last_run_at=row["last_run_at"],
                    total_documents=row["total_documents"] or 0,
                    scored_documents=scored_count,
                    run_count=row["run_count"],
                    failed_documents=failed_count,
                ))

            return summaries

    def _count_scored_documents_for_question(
        self,
        conn: sqlite3.Connection,
        question: str,
    ) -> tuple[int, int]:
        """
        Count scored documents for a research question.

        A failed scoring is not a score (#307), in either form it is stored
        in; counted as one, an outage read as a finished review.

        Args:
            conn: Active SQLite connection
            question: The research question text

        Returns:
            The documents with a score, and those every scoring of which
            failed
        """
        # COALESCE: the condition is NULL for a 1 stored with no explanation,
        # which is a score
        cursor = conn.execute(
            f"""
            SELECT
                COUNT(DISTINCT CASE WHEN NOT COALESCE({scoring_failure_sql("sd")}, 0)
                      THEN sd.document_id END) AS judged,
                COUNT(DISTINCT sd.document_id) AS total
            FROM scored_documents sd
            INNER JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
            WHERE LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
            """,
            (question,),
        )
        row = cursor.fetchone()
        if not row:
            return 0, 0
        return row["judged"], row["total"] - row["judged"]

    def get_scored_document_ids_for_question(
        self,
        question: str,
    ) -> set[str]:
        """
        Get all document IDs that have been scored for a research question.

        This includes documents of any score (even low ones), and documents
        whose every scoring failed. The benchmark launchers use it; a rerun
        uses :meth:`get_rerun_document_ids_for_question`, which tells the
        failed apart so they are scored again (#316).

        Args:
            question: The research question text

        Returns:
            Set of document IDs that have been scored
        """
        with self._sqlite_connection() as conn:
            # Get all scored document IDs across all checkpoints for this question
            # We match by normalizing the question text in review_checkpoints
            cursor = conn.execute(
                """
                SELECT DISTINCT sd.document_id
                FROM scored_documents sd
                INNER JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
                WHERE LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
                """,
                (question,),
            )
            return {row["document_id"] for row in cursor}

    def get_rerun_document_ids_for_question(
        self,
        question: str,
    ) -> tuple[set[str], set[str]]:
        """Split a question's scored documents for a rerun: judged, or failed.

        A document is judged when any scoring of it for the question is a
        judgement, and failed when every scoring of it failed, in either
        form a failure is stored in. A rerun skips the first and scores the
        second again: counted as scored, a document the model could not
        reach was never retried (#316). The rule is the one the Research
        Questions table counts by.

        Args:
            question: The research question text

        Returns:
            The judged document IDs, and the IDs of documents every scoring
            of which failed
        """
        with self._sqlite_connection() as conn:
            # COALESCE: the condition is NULL for a 1 stored with no
            # explanation, which is a score
            cursor = conn.execute(
                f"""
                SELECT sd.document_id,
                       MIN(COALESCE({scoring_failure_sql("sd")}, 0)) AS only_failed
                FROM scored_documents sd
                INNER JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
                WHERE LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
                GROUP BY sd.document_id
                """,
                (question,),
            )
            judged: set[str] = set()
            failed: set[str] = set()
            for row in cursor:
                (failed if row["only_failed"] else judged).add(row["document_id"])
            return judged, failed

    def add_question_documents(
        self,
        question: str,
        document_ids: list[str],
        search_session_id: Optional[str] = None,
    ) -> int:
        """
        Record documents found for a research question.

        Uses INSERT OR IGNORE to handle duplicates gracefully - if a document
        was already found for this question, it won't be added again.

        Args:
            question: The research question text
            document_ids: List of document IDs found
            search_session_id: Optional search session that found these docs

        Returns:
            Number of new document associations added
        """
        question_hash = compute_question_hash(question)
        added = 0

        with self._sqlite_connection() as conn:
            for doc_id in document_ids:
                try:
                    cursor = conn.execute(
                        """
                        INSERT OR IGNORE INTO question_documents
                        (question_hash, document_id, search_session_id)
                        VALUES (?, ?, ?)
                        """,
                        (question_hash, doc_id, search_session_id),
                    )
                    # rowcount reflects THIS statement (1 if inserted, 0 if the
                    # row was ignored as a duplicate). conn.total_changes is
                    # cumulative for the connection's lifetime and would
                    # over-count once any single row has been inserted.
                    if cursor.rowcount > 0:
                        added += 1
                except Exception:
                    # Ignore duplicates or other errors
                    pass
            conn.commit()

        logger.debug(
            f"Added {added} new document associations for question "
            f"(hash: {question_hash[:8]}...)"
        )
        return added

    def get_document_ids_for_question(
        self,
        question: str,
    ) -> set[str]:
        """
        Get all document IDs that were found for a research question.

        This returns ALL documents that were ever retrieved for this question,
        regardless of whether they have been scored.

        Args:
            question: The research question text

        Returns:
            Set of document IDs found for this question
        """
        question_hash = compute_question_hash(question)

        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT DISTINCT document_id
                FROM question_documents
                WHERE question_hash = ?
                """,
                (question_hash,),
            )
            return {row["document_id"] for row in cursor}

    def get_search_session_by_question(
        self,
        question: str,
    ) -> Optional[SearchSession]:
        """
        Get the most recent search session for a research question.

        Args:
            question: The research question text

        Returns:
            Most recent SearchSession if found, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, query, natural_language_query, created_at,
                       document_count, metadata
                FROM search_sessions
                WHERE LOWER(TRIM(natural_language_query)) = LOWER(TRIM(?))
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (question,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return SearchSession(
                id=row["id"],
                query=row["query"],
                natural_language_query=row["natural_language_query"],
                created_at=row["created_at"],
                document_count=row["document_count"],
                metadata=json.loads(row["metadata"]),
            )

    def delete_research_question(self, question: str) -> bool:
        """
        Delete a research question and all associated data.

        This removes:
        - All review checkpoints for this question
        - All scored documents for those checkpoints
        - All citations for those checkpoints
        - All question_documents associations

        Note: Documents themselves are NOT deleted as they may be shared
        across multiple questions.

        Args:
            question: The research question text to delete

        Returns:
            True if deletion was successful
        """
        question_hash = compute_question_hash(question)

        with self._sqlite_connection() as conn:
            # Get all checkpoint IDs for this question
            cursor = conn.execute(
                """
                SELECT id FROM review_checkpoints
                WHERE LOWER(TRIM(research_question)) = LOWER(TRIM(?))
                """,
                (question,),
            )
            checkpoint_ids = [row["id"] for row in cursor]

            deleted_scored = 0
            deleted_citations = 0
            deleted_checkpoints = 0

            # Delete scored documents and citations for each checkpoint
            for checkpoint_id in checkpoint_ids:
                cursor = conn.execute(
                    "DELETE FROM scored_documents WHERE checkpoint_id = ?",
                    (checkpoint_id,),
                )
                deleted_scored += cursor.rowcount

                cursor = conn.execute(
                    "DELETE FROM citations WHERE checkpoint_id = ?",
                    (checkpoint_id,),
                )
                deleted_citations += cursor.rowcount
                citation_reads_store.delete(conn, checkpoint_id)
                smart_search_store.delete(conn, checkpoint_id)

            # Delete the checkpoints
            cursor = conn.execute(
                """
                DELETE FROM review_checkpoints
                WHERE LOWER(TRIM(research_question)) = LOWER(TRIM(?))
                """,
                (question,),
            )
            deleted_checkpoints = cursor.rowcount

            # Delete question_documents associations
            cursor = conn.execute(
                "DELETE FROM question_documents WHERE question_hash = ?",
                (question_hash,),
            )
            deleted_associations = cursor.rowcount

            conn.commit()

            logger.info(
                f"Deleted research question: {deleted_checkpoints} checkpoints, "
                f"{deleted_scored} scored docs, {deleted_citations} citations, "
                f"{deleted_associations} doc associations"
            )

            return deleted_checkpoints > 0 or deleted_associations > 0

    # =========================================================================
    # PubMed Cache Operations
    # =========================================================================

    def get_cached_pubmed_response(self, query_hash: str) -> Optional[str]:
        """
        Get cached PubMed API response.

        Args:
            query_hash: Hash of the query

        Returns:
            Cached response if valid, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT response FROM pubmed_cache
                WHERE query_hash = ? AND expires_at > ?
                """,
                (query_hash, datetime.now()),
            )
            row = cursor.fetchone()
            return row["response"] if row else None

    def cache_pubmed_response(
        self,
        query_hash: str,
        response: str,
        ttl_seconds: int = PUBMED_CACHE_TTL_SECONDS,
    ) -> None:
        """
        Cache a PubMed API response.

        Args:
            query_hash: Hash of the query
            response: Response to cache
            ttl_seconds: Time to live in seconds
        """
        now = datetime.now()
        expires_at = datetime.fromtimestamp(now.timestamp() + ttl_seconds)

        with self._sqlite_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO pubmed_cache
                (query_hash, response, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (query_hash, response, now, expires_at),
            )
            conn.commit()

    def clear_expired_cache(self) -> int:
        """
        Clear expired cache entries.

        Returns:
            Number of entries cleared
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                "DELETE FROM pubmed_cache WHERE expires_at < ?",
                (datetime.now(),),
            )
            conn.commit()
            return cursor.rowcount

    # =========================================================================
    # Utility Methods
    # =========================================================================

    def get_statistics(self) -> dict[str, Any]:
        """
        Get storage statistics.

        Returns:
            Dictionary with storage statistics
        """
        with self._sqlite_connection() as conn:
            documents = conn.execute(
                "SELECT COUNT(*) FROM documents"
            ).fetchone()[0]
            chunks = conn.execute(
                "SELECT COUNT(*) FROM chunks"
            ).fetchone()[0]
            sessions = conn.execute(
                "SELECT COUNT(*) FROM search_sessions"
            ).fetchone()[0]
            checkpoints = conn.execute(
                "SELECT COUNT(*) FROM review_checkpoints"
            ).fetchone()[0]

        return {
            "documents": documents,
            "chunks": chunks,
            "search_sessions": sessions,
            "checkpoints": checkpoints,
            "data_dir": str(self._storage_config.data_dir),
        }

    def clear_all(self, confirm: bool = False) -> None:
        """
        Clear all data from storage.

        WARNING: This permanently deletes all data!

        Args:
            confirm: Must be True to actually clear data

        Raises:
            ValueError: If confirm is not True
        """
        if not confirm:
            raise ValueError("Must pass confirm=True to clear all data")

        # Clear all SQLite tables including documents and vector embeddings
        with self._sqlite_connection() as conn:
            conn.executescript("""
                DELETE FROM vec_documents;
                DELETE FROM vec_chunks;
                DELETE FROM chunks;
                DELETE FROM documents;
                DELETE FROM citations;
                DELETE FROM citation_reads;
                DELETE FROM smart_search_run_queries;
                DELETE FROM uploaded_full_texts;
                DELETE FROM scored_documents;
                DELETE FROM review_checkpoints;
                DELETE FROM search_sessions;
                DELETE FROM pubmed_cache;
                DELETE FROM interrogation_sessions;
                DELETE FROM user_settings;
                DELETE FROM question_documents;
            """)
            conn.commit()

        logger.warning("All data cleared from storage")

    # =========================================================================
    # Evaluator Operations
    # =========================================================================

    def upsert_evaluator(self, evaluator: Evaluator) -> str:
        """
        Insert or update an evaluator.

        Args:
            evaluator: Evaluator to upsert

        Returns:
            Evaluator ID

        Raises:
            SQLiteError: If database operation fails
        """
        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO evaluators
                    (id, type, display_name, provider, model_name, temperature,
                     max_tokens, top_p, top_k, human_name, human_email,
                     description, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        evaluator.id,
                        evaluator.type.value,
                        evaluator.display_name,
                        evaluator.provider,
                        evaluator.model_name,
                        evaluator.temperature,
                        evaluator.max_tokens,
                        evaluator.top_p,
                        evaluator.top_k,
                        evaluator.human_name,
                        evaluator.human_email,
                        evaluator.description,
                        evaluator.created_at,
                    ),
                )
                conn.commit()

            logger.debug(f"Upserted evaluator {evaluator.id}")
            return evaluator.id
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to upsert evaluator: {e}") from e

    def get_evaluator(self, evaluator_id: str) -> Optional[Evaluator]:
        """
        Get an evaluator by ID.

        Args:
            evaluator_id: Evaluator ID to retrieve

        Returns:
            Evaluator if found, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, type, display_name, provider, model_name, temperature,
                       max_tokens, top_p, top_k, human_name, human_email,
                       description, created_at
                FROM evaluators
                WHERE id = ?
                """,
                (evaluator_id,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return Evaluator(
                id=row["id"],
                type=EvaluatorType(row["type"]),
                display_name=row["display_name"],
                provider=row["provider"],
                model_name=row["model_name"],
                temperature=row["temperature"],
                max_tokens=row["max_tokens"],
                top_p=row["top_p"],
                top_k=row["top_k"],
                human_name=row["human_name"],
                human_email=row["human_email"],
                description=row["description"],
                created_at=row["created_at"],
            )

    def get_evaluators(
        self,
        evaluator_type: Optional[EvaluatorType] = None,
        provider: Optional[str] = None,
    ) -> list[Evaluator]:
        """
        Get evaluators with optional filtering.

        Args:
            evaluator_type: Filter by type (model or human)
            provider: Filter by provider (anthropic, ollama)

        Returns:
            List of matching evaluators
        """
        query = "SELECT * FROM evaluators WHERE 1=1"
        params: list[Any] = []

        if evaluator_type is not None:
            query += " AND type = ?"
            params.append(evaluator_type.value)

        if provider is not None:
            query += " AND provider = ?"
            params.append(provider)

        query += " ORDER BY created_at DESC"

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)

            evaluators = []
            for row in cursor:
                evaluators.append(Evaluator(
                    id=row["id"],
                    type=EvaluatorType(row["type"]),
                    display_name=row["display_name"],
                    provider=row["provider"],
                    model_name=row["model_name"],
                    temperature=row["temperature"],
                    max_tokens=row["max_tokens"],
                    top_p=row["top_p"],
                    top_k=row["top_k"],
                    human_name=row["human_name"],
                    human_email=row["human_email"],
                    description=row["description"],
                    created_at=row["created_at"],
                ))

            return evaluators

    def delete_evaluator(self, evaluator_id: str) -> bool:
        """
        Delete an evaluator.

        Note: This will fail if the evaluator has associated scored documents.

        Args:
            evaluator_id: Evaluator ID to delete

        Returns:
            True if deleted, False otherwise
        """
        with self._sqlite_connection() as conn:
            try:
                cursor = conn.execute(
                    "DELETE FROM evaluators WHERE id = ?",
                    (evaluator_id,),
                )
                conn.commit()
                return cursor.rowcount > 0
            except sqlite3.IntegrityError:
                logger.warning(
                    f"Cannot delete evaluator {evaluator_id}: has associated scores"
                )
                return False

    # =========================================================================
    # Scored Document Operations (Extended for Benchmarking)
    # =========================================================================

    def save_scored_document(
        self,
        scored_doc: ScoredDocument,
        checkpoint_id: str,
    ) -> str:
        """
        Save a scored document with evaluator tracking.

        Args:
            scored_doc: Scored document to save
            checkpoint_id: Associated checkpoint ID

        Returns:
            Scored document ID

        Raises:
            SQLiteError: If database operation fails
        """
        doc_id = str(uuid.uuid4())

        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO scored_documents
                    (id, checkpoint_id, document_id, score, explanation,
                     evaluator_id, latency_ms, tokens_input, tokens_output,
                     cost_usd, scored_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc_id,
                        checkpoint_id,
                        scored_doc.document.id,
                        scored_doc.score,
                        scored_doc.explanation,
                        scored_doc.evaluator_id,
                        scored_doc.latency_ms,
                        scored_doc.tokens_input,
                        scored_doc.tokens_output,
                        scored_doc.cost_usd,
                        scored_doc.scored_at,
                    ),
                )
                conn.commit()

            logger.debug(f"Saved scored document {doc_id}")
            return doc_id
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to save scored document: {e}") from e

    def get_scored_document_by_evaluator(
        self,
        document_id: str,
        evaluator_id: str,
        checkpoint_id: Optional[str] = None,
    ) -> Optional[ScoredDocument]:
        """
        Get a scored document by document ID and evaluator ID.

        This is useful for checking if a document has already been
        scored by a specific evaluator (for caching/reuse).

        Args:
            document_id: Document ID
            evaluator_id: Evaluator ID
            checkpoint_id: Optional checkpoint ID filter

        Returns:
            ScoredDocument if found, None otherwise
        """
        query = """
            SELECT sd.*, e.type as eval_type, e.display_name, e.provider,
                   e.model_name, e.temperature as eval_temp, e.max_tokens as eval_max,
                   e.top_p, e.top_k
            FROM scored_documents sd
            LEFT JOIN evaluators e ON sd.evaluator_id = e.id
            WHERE sd.document_id = ? AND sd.evaluator_id = ?
        """
        params: list[Any] = [document_id, evaluator_id]

        if checkpoint_id is not None:
            query += " AND sd.checkpoint_id = ?"
            params.append(checkpoint_id)

        query += " ORDER BY sd.scored_at DESC LIMIT 1"

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)
            row = cursor.fetchone()

            if not row:
                return None

            # Get the full document
            doc = self.get_document(row["document_id"])
            if not doc:
                return None

            # Build evaluator if present
            evaluator = None
            if row["evaluator_id"] and row["eval_type"]:
                evaluator = Evaluator(
                    id=row["evaluator_id"],
                    type=EvaluatorType(row["eval_type"]),
                    display_name=row["display_name"],
                    provider=row["provider"],
                    model_name=row["model_name"],
                    temperature=row["eval_temp"],
                    max_tokens=row["eval_max"],
                    top_p=row["top_p"],
                    top_k=row["top_k"],
                )

            return ScoredDocument(
                document=doc,
                score=row["score"],
                explanation=row["explanation"],
                evaluator_id=row["evaluator_id"],
                evaluator=evaluator,
                latency_ms=row["latency_ms"],
                tokens_input=row["tokens_input"],
                tokens_output=row["tokens_output"],
                cost_usd=row["cost_usd"],
                scored_at=row["scored_at"],
            )

    def get_scores_for_document(
        self,
        document_id: str,
        checkpoint_id: Optional[str] = None,
    ) -> list[ScoredDocument]:
        """
        Get all scores for a document (from different evaluators).

        Args:
            document_id: Document ID
            checkpoint_id: Optional checkpoint ID filter

        Returns:
            List of ScoredDocuments from different evaluators
        """
        query = """
            SELECT sd.*, e.type as eval_type, e.display_name, e.provider,
                   e.model_name, e.temperature as eval_temp, e.max_tokens as eval_max,
                   e.top_p, e.top_k
            FROM scored_documents sd
            LEFT JOIN evaluators e ON sd.evaluator_id = e.id
            WHERE sd.document_id = ?
        """
        params: list[Any] = [document_id]

        if checkpoint_id is not None:
            query += " AND sd.checkpoint_id = ?"
            params.append(checkpoint_id)

        query += " ORDER BY sd.scored_at DESC"

        # Get the document once
        doc = self.get_document(document_id)
        if not doc:
            return []

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)

            results = []
            for row in cursor:
                evaluator = None
                if row["evaluator_id"] and row["eval_type"]:
                    evaluator = Evaluator(
                        id=row["evaluator_id"],
                        type=EvaluatorType(row["eval_type"]),
                        display_name=row["display_name"],
                        provider=row["provider"],
                        model_name=row["model_name"],
                        temperature=row["eval_temp"],
                        max_tokens=row["eval_max"],
                        top_p=row["top_p"],
                        top_k=row["top_k"],
                    )

                results.append(ScoredDocument(
                    document=doc,
                    score=row["score"],
                    explanation=row["explanation"],
                    evaluator_id=row["evaluator_id"],
                    evaluator=evaluator,
                    latency_ms=row["latency_ms"],
                    tokens_input=row["tokens_input"],
                    tokens_output=row["tokens_output"],
                    cost_usd=row["cost_usd"],
                    scored_at=row["scored_at"],
                ))

            return results

    def get_scored_document_for_question(
        self,
        document_id: str,
        evaluator_id: str,
        research_question: str,
    ) -> Optional[ScoredDocument]:
        """
        Get a scored document for a specific evaluator AND research question.

        This ensures scores are question-specific - a document may be scored
        differently by the same evaluator for different research questions.

        Args:
            document_id: Document ID
            evaluator_id: Evaluator ID
            research_question: Research question text

        Returns:
            ScoredDocument if found, None otherwise
        """
        # Query joins scored_documents with review_checkpoints to filter by question
        query = """
            SELECT sd.*, e.type as eval_type, e.display_name, e.provider,
                   e.model_name, e.temperature as eval_temp, e.max_tokens as eval_max,
                   e.top_p, e.top_k
            FROM scored_documents sd
            JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
            LEFT JOIN evaluators e ON sd.evaluator_id = e.id
            WHERE sd.document_id = ?
              AND sd.evaluator_id = ?
              AND LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
            ORDER BY sd.scored_at DESC
            LIMIT 1
        """

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, (document_id, evaluator_id, research_question))
            row = cursor.fetchone()

            if not row:
                return None

            # Get the full document
            doc = self.get_document(row["document_id"])
            if not doc:
                return None

            # Build evaluator if present
            evaluator = None
            if row["evaluator_id"] and row["eval_type"]:
                evaluator = Evaluator(
                    id=row["evaluator_id"],
                    type=EvaluatorType(row["eval_type"]),
                    display_name=row["display_name"],
                    provider=row["provider"],
                    model_name=row["model_name"],
                    temperature=row["eval_temp"],
                    max_tokens=row["eval_max"],
                    top_p=row["top_p"],
                    top_k=row["top_k"],
                )

            return ScoredDocument(
                document=doc,
                score=row["score"],
                explanation=row["explanation"],
                evaluator_id=row["evaluator_id"],
                evaluator=evaluator,
                latency_ms=row["latency_ms"],
                tokens_input=row["tokens_input"],
                tokens_output=row["tokens_output"],
                cost_usd=row["cost_usd"],
                scored_at=row["scored_at"],
            )

    def get_scored_documents_for_question(
        self,
        question: str,
        min_score: Optional[int] = None,
        checkpoint_id: str | None = None,
    ) -> list[ScoredDocument]:
        """
        Get all scored documents for a research question.

        Args:
            question: The research question text
            min_score: Optional minimum score filter
            checkpoint_id: Only the scores of this checkpoint's run. Without
                it, every run of the question -- earlier reviews and benchmark
                runs alike -- is merged, which describes none of them.

        Returns:
            List of ScoredDocument objects sorted by score descending, one
            per document: where a document was scored more than once, its
            highest score.
        """
        with self._sqlite_connection() as conn:
            # Build query with optional score filter
            query = """
                SELECT DISTINCT
                    sd.document_id, sd.score, sd.explanation, sd.evaluator_id,
                    sd.latency_ms, sd.tokens_input, sd.tokens_output,
                    sd.cost_usd, sd.scored_at,
                    e.type as eval_type, e.display_name, e.provider,
                    e.model_name, e.temperature as eval_temp, e.max_tokens as eval_max,
                    e.top_p, e.top_k
                FROM scored_documents sd
                INNER JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
                LEFT JOIN evaluators e ON sd.evaluator_id = e.id
                WHERE LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
            """
            params: list = [question]

            if checkpoint_id is not None:
                query += " AND sd.checkpoint_id = ?"
                params.append(checkpoint_id)

            if min_score is not None:
                query += " AND sd.score >= ?"
                params.append(min_score)

            query += " ORDER BY sd.score DESC, sd.scored_at DESC"

            cursor = conn.execute(query, params)

            results: list[ScoredDocument] = []
            seen_docs: set[str] = set()

            for row in cursor:
                doc_id = row["document_id"]

                # Skip duplicates: rows arrive highest score first, so the
                # first kept is the highest, the most recent among equals.
                if doc_id in seen_docs:
                    continue
                seen_docs.add(doc_id)

                # Get the full document
                doc = self.get_document(doc_id)
                if not doc:
                    continue

                # Build evaluator if present
                evaluator = None
                if row["evaluator_id"] and row["eval_type"]:
                    evaluator = Evaluator(
                        id=row["evaluator_id"],
                        type=EvaluatorType(row["eval_type"]),
                        display_name=row["display_name"],
                        provider=row["provider"],
                        model_name=row["model_name"],
                        temperature=row["eval_temp"],
                        max_tokens=row["eval_max"],
                        top_p=row["top_p"],
                        top_k=row["top_k"],
                    )

                results.append(ScoredDocument(
                    document=doc,
                    score=row["score"],
                    explanation=row["explanation"],
                    evaluator_id=row["evaluator_id"],
                    evaluator=evaluator,
                    latency_ms=row["latency_ms"],
                    tokens_input=row["tokens_input"],
                    tokens_output=row["tokens_output"],
                    cost_usd=row["cost_usd"],
                    scored_at=row["scored_at"],
                ))

            return results

    # =========================================================================
    # Citation Operations
    # =========================================================================

    def save_citation(
        self,
        citation: "Citation",
        checkpoint_id: str,
    ) -> str:
        """
        Save a citation to the database.

        Args:
            citation: Citation to save
            checkpoint_id: Associated checkpoint ID

        Returns:
            Citation ID
        """
        citation_id = str(uuid.uuid4())

        with self._sqlite_connection() as conn:
            conn.execute(
                """
                INSERT INTO citations
                (id, checkpoint_id, document_id, passage, relevance_score, context)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    citation_id,
                    checkpoint_id,
                    citation.document.id,
                    citation.passage,
                    citation.relevance_score,
                    citation.context,
                ),
            )
            conn.commit()

        logger.debug(f"Saved citation {citation_id} for document {citation.document.id}")
        return citation_id

    def record_citation_reads(
        self,
        checkpoint_id: str,
        reads: Mapping[str, bool],
        read_at: datetime | None = None,
    ) -> None:
        """Record which text each paper's citations in a run were read from.

        Args:
            checkpoint_id: The run.
            reads: Each paper's id and whether its full text was read.
            read_at: When the texts read were taken, in UTC; now when not
                given.
        """
        with self._sqlite_connection() as conn:
            citation_reads_store.record(conn, checkpoint_id, reads, read_at)
            conn.commit()

    def record_manta_judgement(self, row: manta_store.MantaRow) -> None:
        """Store one MANTA shadow attempt (replacing the row of the same key).

        Args:
            row: The attempt.
        """
        with self._sqlite_connection() as conn:
            manta_store.record(conn, row)
            conn.commit()

    def record_cut_answer(self, cut: CutAnswer) -> None:
        """Store an answer cut at its token limit, and what its retry did (#825).

        Args:
            cut: The cut answer.
        """
        with self._sqlite_connection() as conn:
            cut_answers_store.record(conn, cut)
            conn.commit()

    def cut_answers(self) -> list[CutAnswer]:
        """Every answer cut at its token limit, oldest first.

        Returns:
            The recorded cut answers, in the order they were recorded.
        """
        with self._sqlite_connection() as conn:
            return cut_answers_store.read(conn)

    def manta_judgements(self, document_id: str) -> list[manta_store.MantaRow]:
        """Every MANTA shadow attempt for a paper, oldest first.

        Args:
            document_id: The paper.
        """
        with self._sqlite_connection() as conn:
            return manta_store.read(conn, document_id)

    def get_citation_reads(self, checkpoint_id: str) -> dict[str, bool]:
        """Which text each paper's citations in a run were read from.

        Args:
            checkpoint_id: The run.

        Returns:
            Each recorded paper's id and whether its full text was read. A
            paper missing has no record of a successful read (its extraction
            failed, its run was cancelled, or it predates this record); its
            full text counts as unread.
        """
        with self._sqlite_connection() as conn:
            return citation_reads_store.read(conn, checkpoint_id)

    def get_citation_full_text_read_at(self, checkpoint_id: str) -> dict[str, datetime]:
        """When the texts of each paper's last extraction in a run were taken.

        Args:
            checkpoint_id: The run.

        Returns:
            The time by paper id, for the papers whose last extraction read
            their full text.
        """
        with self._sqlite_connection() as conn:
            return citation_reads_store.full_text_read_at(conn, checkpoint_id)

    def save_uploaded_full_text(self, document_id: str, upload: "UploadedFullText") -> datetime:
        """Keep the full text a reader uploaded for a paper, replacing an earlier one.

        Args:
            document_id: The paper.
            upload: Its full text.

        Returns:
            When it was stored.
        """
        with self._sqlite_connection() as conn:
            stored_at = uploaded_full_texts_store.save(conn, document_id, upload)
            conn.commit()
        return stored_at

    def get_uploaded_full_texts(
        self, document_ids: Sequence[str]
    ) -> dict[str, "UploadedFullText"]:
        """The full texts readers uploaded for papers.

        Args:
            document_ids: The papers.

        Returns:
            Each paper's upload by its id, for those that have one.
        """
        with self._sqlite_connection() as conn:
            return uploaded_full_texts_store.read(conn, document_ids)

    def record_smart_search_query(self, checkpoint_id: str, run: RunQuery) -> None:
        """Keep an alternative query smart search ran for a run.

        Args:
            checkpoint_id: The run's checkpoint.
            run: The query, after those already kept.
        """
        with self._sqlite_connection() as conn:
            smart_search_store.record(conn, checkpoint_id, run)
            conn.commit()

    def get_smart_search_queries(self, checkpoint_id: str) -> list[RunQuery]:
        """The alternative queries smart search has run for a run.

        Args:
            checkpoint_id: The run's checkpoint.

        Returns:
            The queries in the order they ran; empty before the first round.
        """
        with self._sqlite_connection() as conn:
            return smart_search_store.read(conn, checkpoint_id)

    def replace_document_citations(
        self,
        checkpoint_id: str,
        document_id: str,
        citations: Sequence["Citation"],
        read_at: datetime | None = None,
    ) -> None:
        """Replace a paper's citations in a run with ones read from its full text.

        In one transaction, with the record that its full text was read: a
        failure part-way leaves the old citations and their record.

        Args:
            checkpoint_id: The run.
            document_id: The paper.
            citations: Its new citations, at least one.
            read_at: When the text read was taken, in UTC; now when not
                given.

        Raises:
            ValueError: If there are none, or one is another paper's.
        """
        if not citations:
            raise ValueError("A paper's citations are replaced only by new ones")
        if any(citation.document.id != document_id for citation in citations):
            raise ValueError("A citation of another paper cannot replace this one's")
        with self._sqlite_connection() as conn:
            conn.execute(
                "DELETE FROM citations WHERE checkpoint_id = ? AND document_id = ?",
                (checkpoint_id, document_id),
            )
            conn.executemany(
                """
                INSERT INTO citations
                (id, checkpoint_id, document_id, passage, relevance_score, context)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(uuid.uuid4()),
                        checkpoint_id,
                        document_id,
                        citation.passage,
                        citation.relevance_score,
                        citation.context,
                    )
                    for citation in citations
                ],
            )
            citation_reads_store.record(conn, checkpoint_id, {document_id: True}, read_at)
            conn.commit()

    def get_citations_for_question(
        self,
        question: str,
        checkpoint_id: str | None = None,
    ) -> list["Citation"]:
        """
        Get all citations for a research question.

        Args:
            question: The research question text
            checkpoint_id: Only the citations of this checkpoint's run.
                Without it every run of the question is merged, so a document
                one run found nothing quotable in reads as cited (#310).

        Returns:
            List of Citation objects
        """
        from .data_models import Citation

        query = """
            SELECT c.document_id, c.passage, c.relevance_score, c.context
            FROM citations c
            INNER JOIN review_checkpoints rc ON c.checkpoint_id = rc.id
            WHERE LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
        """
        params: list[Any] = [question]
        if checkpoint_id is not None:
            query += " AND c.checkpoint_id = ?"
            params.append(checkpoint_id)
        query += " ORDER BY c.relevance_score DESC"

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)

            results: list[Citation] = []
            for row in cursor:
                # Get the full document
                doc = self.get_document(row["document_id"])
                if not doc:
                    continue

                results.append(Citation(
                    document=doc,
                    passage=row["passage"],
                    relevance_score=row["relevance_score"],
                    context=row["context"],
                ))

            return results

    # =========================================================================
    # Study Classification Operations
    # =========================================================================

    def save_study_classification(
        self,
        document_id: str,
        classification: "StudyClassification",
        evaluator_id: Optional[str] = None,
        latency_ms: Optional[int] = None,
        tokens_input: Optional[int] = None,
        tokens_output: Optional[int] = None,
        cost_usd: Optional[float] = None,
    ) -> str:
        """
        Save a study classification with evaluator tracking.

        Args:
            document_id: Document ID
            classification: StudyClassification from the classifier
            evaluator_id: Optional evaluator ID (for benchmarking)
            latency_ms: Optional latency in milliseconds
            tokens_input: Optional input token count
            tokens_output: Optional output token count
            cost_usd: Optional cost in USD

        Returns:
            Classification ID

        Raises:
            SQLiteError: If database operation fails
        """
        classification_id = str(uuid.uuid4())

        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO study_classifications
                    (id, document_id, study_design, is_randomized, is_blinded,
                     sample_size, confidence, raw_response, evaluator_id,
                     latency_ms, tokens_input, tokens_output, cost_usd)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        classification_id,
                        document_id,
                        classification.study_design.value,
                        1 if classification.is_randomized else (0 if classification.is_randomized is False else None),
                        classification.is_blinded,
                        classification.sample_size,
                        classification.confidence,
                        classification.raw_response,
                        evaluator_id,
                        latency_ms,
                        tokens_input,
                        tokens_output,
                        cost_usd,
                    ),
                )
                conn.commit()

            logger.debug(
                f"Saved study classification {classification_id} for {document_id}: "
                f"{classification.study_design.value}"
            )
            return classification_id
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to save study classification: {e}") from e

    def get_study_classification(
        self,
        document_id: str,
        evaluator_id: Optional[str] = None,
    ) -> Optional["StudyClassification"]:
        """
        Get the most recent study classification for a document.

        Args:
            document_id: Document ID
            evaluator_id: Optional evaluator ID filter

        Returns:
            StudyClassification if found, None otherwise
        """
        from .quality.data_models import StudyClassification, StudyDesign

        query = """
            SELECT * FROM study_classifications
            WHERE document_id = ?
        """
        params: list[Any] = [document_id]

        if evaluator_id is not None:
            query += " AND evaluator_id = ?"
            params.append(evaluator_id)

        query += " ORDER BY classified_at DESC LIMIT 1"

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)
            row = cursor.fetchone()

            if not row:
                return None

            return StudyClassification(
                study_design=StudyDesign(row["study_design"]),
                is_randomized=bool(row["is_randomized"]) if row["is_randomized"] is not None else None,
                is_blinded=row["is_blinded"],
                sample_size=row["sample_size"],
                confidence=row["confidence"],
                raw_response=row["raw_response"],
            )

    def get_study_classification_by_evaluator(
        self,
        document_id: str,
        evaluator_id: str,
    ) -> Optional[dict[str, Any]]:
        """
        Get a study classification by document ID and evaluator ID.

        Returns full classification data including metrics for benchmarking.

        Args:
            document_id: Document ID
            evaluator_id: Evaluator ID

        Returns:
            Dictionary with classification data if found, None otherwise
        """
        query = """
            SELECT sc.*, e.type as eval_type, e.display_name, e.provider,
                   e.model_name, e.temperature as eval_temp
            FROM study_classifications sc
            LEFT JOIN evaluators e ON sc.evaluator_id = e.id
            WHERE sc.document_id = ? AND sc.evaluator_id = ?
            ORDER BY sc.classified_at DESC LIMIT 1
        """

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, (document_id, evaluator_id))
            row = cursor.fetchone()

            if not row:
                return None

            return dict(row)

    def get_study_classifications_for_document(
        self,
        document_id: str,
    ) -> list[dict[str, Any]]:
        """
        Get all study classifications for a document.

        Useful for comparing classifications from different evaluators.

        Args:
            document_id: Document ID

        Returns:
            List of classification dictionaries
        """
        query = """
            SELECT sc.*, e.type as eval_type, e.display_name, e.provider,
                   e.model_name
            FROM study_classifications sc
            LEFT JOIN evaluators e ON sc.evaluator_id = e.id
            WHERE sc.document_id = ?
            ORDER BY sc.classified_at DESC
        """

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, (document_id,))
            return [dict(row) for row in cursor]

    def delete_study_classifications_for_document(
        self,
        document_id: str,
        evaluator_id: Optional[str] = None,
    ) -> int:
        """
        Delete study classifications for a document.

        Args:
            document_id: Document ID
            evaluator_id: Optional evaluator ID filter

        Returns:
            Number of classifications deleted
        """
        query = "DELETE FROM study_classifications WHERE document_id = ?"
        params: list[Any] = [document_id]

        if evaluator_id is not None:
            query += " AND evaluator_id = ?"
            params.append(evaluator_id)

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)
            conn.commit()
            return cursor.rowcount

    def get_quality_assessments_for_question(
        self,
        question: str,
    ) -> dict[str, "QualityAssessment"]:
        """
        Get quality assessments for all documents in a research question.

        Converts stored StudyClassification data to QualityAssessment objects.

        Args:
            question: The research question text

        Returns:
            Dictionary mapping document ID to QualityAssessment
        """
        from .quality.data_models import QualityAssessment

        # Get all document IDs for this question
        doc_ids = self.get_document_ids_for_question(question)

        if not doc_ids:
            return {}

        result: dict[str, QualityAssessment] = {}

        for doc_id in doc_ids:
            classification = self.get_study_classification(doc_id)
            if classification:
                result[doc_id] = QualityAssessment.from_classification(classification)

        return result

    # =========================================================================
    # Transparency Results Operations
    # =========================================================================

    @staticmethod
    def _decoded_transparency_keys(
        row: sqlite3.Row,
    ) -> tuple["TransparencyRisk", datetime]:
        """Decode the stored values a row cannot be presented without.

        Args:
            row: A ``transparency_results`` row.

        Returns:
            The row's risk level and when it was analysed.

        Raises:
            _UndecodableColumnError: If a column outside the ones read alone
                holds bytes (text that is not UTF-8, or a BLOB), or if the
                risk level or timestamp is one this build does not know.
        """
        from .transparency import TransparencyRisk

        held_as_bytes = [
            column
            for column in row.keys()
            if column not in _TRANSPARENCY_COLUMNS_READ_ALONE
            and isinstance(row[column], bytes)
        ]
        if held_as_bytes:
            # Passed through, it would reach a badge as a ``bytes`` value
            raise _UndecodableColumnError(
                f"{', '.join(held_as_bytes)}: bytes where text is stored"
            )
        try:
            risk_level = TransparencyRisk(row["risk_level"])
        except ValueError as error:
            raise _UndecodableColumnError(
                f"risk_level: {type(error).__name__}"
            ) from error
        try:
            analyzed_at = datetime.fromisoformat(row["analyzed_at"])
        except (ValueError, TypeError) as error:
            raise _UndecodableColumnError(
                f"analyzed_at: {type(error).__name__}"
            ) from error
        return risk_level, analyzed_at

    def _transparency_result_from_row(
        self, row: sqlite3.Row
    ) -> "TransparencyResult":
        """Build a stored assessment from one ``transparency_results`` row.

        One mapper, because the single and batch readers each had their own
        copy: a column added to one and forgotten in the other reads as its
        default rather than as what was stored, and the two copies were
        identical enough that a test exercising either would pass.

        Args:
            row: A ``transparency_results`` row.

        Returns:
            The stored assessment.

        Raises:
            _UndecodableColumnError: If a value it needs will not decode.
        """
        from .transparency import LEGACY_ANALYZER_VERSION, TransparencyResult

        risk_level, analyzed_at = self._decoded_transparency_keys(row)
        indicators, caveats = self._stored_transparency_lists(row)
        coi_disclosure, coi_lost = self._stored_coi_disclosure(
            row["coi_disclosure"], row["document_id"]
        )
        if coi_lost:
            caveats.append(coi_lost)
        return TransparencyResult(
            document_id=row["document_id"],
            transparency_score=row["transparency_score"],
            risk_level=risk_level,
            industry_funding_detected=bool(row["industry_funding_detected"]),
            industry_funding_confidence=row["industry_funding_confidence"],
            data_availability_level=row["data_availability_level"],
            coi_disclosure=coi_disclosure,
            trial_registered=bool(row["trial_registered"]),
            trial_results_compliant=bool(row["trial_results_compliant"]),
            outcome_switching_detected=bool(row["outcome_switching_detected"]),
            risk_indicators=indicators,
            warnings=caveats,
            tier_downgrade_applied=row["tier_downgrade_applied"],
            analyzed_at=analyzed_at,
            # Not the raw column: it is nullable, and a NULL would put
            # ``None`` into a field typed ``str``, and a number SQLite kept
            # as one would fail the version ordering. Such a row reads as
            # legacy, or as its number -- but as a string, as every reader
            # expects.
            analyzer_version=(
                _stored_version_text(row["analyzer_version"])
                or LEGACY_ANALYZER_VERSION
            ),
            sources_unreachable=bool(row["sources_unreachable"]),
            full_text_analyzed=bool(row["full_text_analyzed"]),
            score_components=self._stored_score_components(row),
        )

    def _stored_transparency_from_row(
        self, row: sqlite3.Row, document_id: str
    ) -> "StoredTransparency":
        """Decode one ``transparency_results`` row, or say it would not decode.

        One row this build cannot read -- a risk level a newer build wrote
        into a shared data directory, a timestamp that will not parse --
        used to raise out of the reader and fail the read for every document
        asked about with it: a review's report, a reloaded question's badges
        (#374). It is withheld on its own instead, and logged.

        Only a value that will not decode is caught. Anything else the
        mapper raises is a defect in this build, and propagates: caught, it
        called every row in the library damaged.

        Args:
            row: A ``transparency_results`` row.
            document_id: The id the row was looked up by. The withheld row
                is named by it rather than by the row's own column, so that
                building it cannot fail over the value that failed to decode.

        Returns:
            The stored assessment, or an :class:`UndecodableTransparencyRow`
            carrying the row's version, which decides whether it may be
            re-analysed.
        """
        from .transparency import UndecodableTransparencyRow

        try:
            return self._transparency_result_from_row(row)
        except _UndecodableColumnError as error:
            raw_version = row["analyzer_version"]
            undecodable = UndecodableTransparencyRow(
                document_id=document_id,
                analyzer_version=_stored_version_text(raw_version),
            )
            # The message names the column and the error's class; only the
            # log carries the traceback, which may quote a stored value, and
            # nothing here reaches the reader.
            if undecodable.written_by_newer_build:
                # Expected, and permanent: no traceback on every read
                logger.warning(
                    "The stored transparency row of document %s was written "
                    "by analyser %s, newer than this build's, and could not "
                    "be decoded (%s); withholding it",
                    document_id,
                    undecodable.analyzer_version,
                    error,
                )
            else:
                logger.error(
                    "The stored transparency row of document %s could not "
                    "be decoded (%s); withholding it",
                    document_id,
                    error,
                    exc_info=True,
                )
            return undecodable

    def save_transparency_result(self, result: "TransparencyResult") -> None:
        """
        Save or update transparency analysis result.

        Uses INSERT OR REPLACE to handle both new and existing results.

        Args:
            result: TransparencyResult to save
        """
        query = """
            INSERT OR REPLACE INTO transparency_results (
                document_id, transparency_score, risk_level,
                industry_funding_detected, industry_funding_confidence,
                data_availability_level, coi_disclosure, trial_registered,
                trial_results_compliant, outcome_switching_detected,
                risk_indicators, warnings, tier_downgrade_applied, analyzed_at,
                analyzer_version, sources_unreachable, full_text_analyzed,
                score_components
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        with self._sqlite_connection() as conn:
            conn.execute(
                query,
                (
                    result.document_id,
                    result.transparency_score,
                    result.risk_level.value,
                    1 if result.industry_funding_detected else 0,
                    result.industry_funding_confidence,
                    result.data_availability_level,
                    result.coi_disclosure,
                    1 if result.trial_registered else 0,
                    1 if result.trial_results_compliant else 0,
                    1 if result.outcome_switching_detected else 0,
                    json.dumps(result.risk_indicators),
                    json.dumps(result.warnings),
                    result.tier_downgrade_applied,
                    result.analyzed_at.isoformat(),
                    result.analyzer_version,
                    1 if result.sources_unreachable else 0,
                    1 if result.full_text_analyzed else 0,
                    None
                    if result.score_components is None
                    else json.dumps([c.to_dict() for c in result.score_components]),
                ),
            )
            conn.commit()

    def get_transparency_result(
        self,
        document_id: str,
    ) -> Optional["StoredTransparency"]:
        """
        Retrieve transparency result for a document.

        Args:
            document_id: Document ID to look up

        Returns:
            The stored assessment; an :class:`UndecodableTransparencyRow`
            when the row is there but this build cannot decode it (#374);
            None when there is no row.
        """
        query = "SELECT * FROM transparency_results WHERE document_id = ?"

        with self._sqlite_connection() as conn:
            conn.text_factory = _text_or_bytes
            cursor = conn.execute(query, (document_id,))
            row = cursor.fetchone()

            if not row:
                return None

            return self._stored_transparency_from_row(row, document_id)

    def get_transparency_results_batch(
        self,
        document_ids: list[str],
    ) -> dict[str, "StoredTransparency"]:
        """
        Retrieve transparency results for multiple documents.

        Args:
            document_ids: List of document IDs to look up

        Returns:
            By document ID, what is stored: the assessment, or an
            :class:`UndecodableTransparencyRow` for a row this build cannot
            decode. One such row no longer fails the read for the rest
            (#374). A document with no row is absent from the mapping.
        """
        if not document_ids:
            return {}

        placeholders = ",".join("?" * len(document_ids))
        query = f"SELECT * FROM transparency_results WHERE document_id IN ({placeholders})"

        results: dict[str, StoredTransparency] = {}

        with self._sqlite_connection() as conn:
            # Without it, one row holding text that is not UTF-8 raises out
            # of the cursor itself, before any row can be withheld (#374)
            conn.text_factory = _text_or_bytes
            cursor = conn.execute(query, document_ids)

            for row in cursor:
                # One of ``document_ids``: ``IN`` matched it against them,
                # and none of them is bytes, so it read as the same text
                document_id = row["document_id"]
                results[document_id] = self._stored_transparency_from_row(
                    row, document_id
                )

        return results

    def get_documents_pending_transparency(
        self,
        question: str,
    ) -> list[str]:
        """
        Get document IDs whose transparency this build has not established.

        Returns the documents found for a research question that have no
        transparency result, whose result an earlier version of the analyser
        wrote, or whose analysis could not read a source it scores against:
        a corrected analyser reaches an existing document only by being asked
        to look at it again (#360), and this is what the Research Questions
        tab's re-analysis asks (#373).

        Scoped by question, not by search session: the question's documents
        are what a reloaded question shows, so a pass over any narrower set
        would leave badges on screen that it never reached.

        Args:
            question: The research question text

        Returns:
            The pending document IDs, sorted
        """
        from .transparency import pending_transparency_ids

        document_ids = sorted(self.get_document_ids_for_question(question))
        # The verdict is the one the manager's cache reaches, asked of the
        # same rows, rather than a second rendering of it in SQL -- which
        # could drift, and would compare versions as text: SQLite orders
        # '10.0' before '2.0'.
        return pending_transparency_ids(
            self.get_transparency_results_batch(document_ids), document_ids
        )

    def delete_transparency_result(self, document_id: str) -> bool:
        """
        Delete transparency result for a document.

        Args:
            document_id: Document ID

        Returns:
            True if a result was deleted, False otherwise
        """
        query = "DELETE FROM transparency_results WHERE document_id = ?"

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, (document_id,))
            conn.commit()
            return cursor.rowcount > 0

    # =========================================================================
    # Browser Rescue Queue Operations (#480, stage 2)
    # =========================================================================

    def enqueue_rescues(
        self,
        requests: Sequence[RescueRequest],
        priority: int = RESCUE_PRIORITY_DEFAULT,
    ) -> int:
        """Queue walled PDFs for the embedded browser, idempotently.

        Args:
            requests: What to queue.
            priority: Their priority; a higher one raises an open entry's.

        Returns:
            How many entries were added or raised.
        """
        with self._sqlite_connection() as conn:
            changed = rescue_queue_store.enqueue(
                conn, requests, priority, datetime.now(UTC)
            )
            conn.commit()
        return changed

    def next_rescue_entry(self) -> RescueEntry | None:
        """The entry the hidden browser visits next.

        Returns:
            The due pending entry with the highest priority, then the
            oldest; ``None`` when none is due.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.next_pending(conn, datetime.now(UTC))

    def record_rescue_verdict(
        self, entry_id: int, verdict: RescueVerdict
    ) -> RecordedVerdict:
        """Apply one browser visit's verdict to its entry.

        Args:
            entry_id: The entry visited.
            verdict: What the visit concluded.

        Returns:
            The entry as it now stands (``None`` when it is gone or its state
            is a newer build's), and whether the verdict was applied: not
            when the entry was no longer open.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.record_verdict(
                conn, entry_id, verdict, datetime.now(UTC)
            )

    def rescue_entries(self, states: Iterable[RescueState]) -> list[RescueEntry]:
        """The queue's entries in the given states.

        Args:
            states: The states wanted.

        Returns:
            Highest priority first, then oldest.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.entries(conn, states)

    def rescue_entry(self, entry_id: int) -> RescueEntry | None:
        """One queue entry by its ID.

        Args:
            entry_id: The entry.

        Returns:
            The entry; ``None`` when it is gone or a newer build's.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.entry(conn, entry_id)

    def dismiss_rescue(self, entry_id: int) -> RecordedVerdict:
        """Set an open queue entry aside for the reader (#480, stage 3).

        Args:
            entry_id: The entry.

        Returns:
            The entry as it now stands, and whether it was dismissed.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.dismiss(conn, entry_id, datetime.now(UTC))

    def count_rescue_entries(self, states: Iterable[RescueState]) -> int:
        """How many queue entries are in the given states.

        Args:
            states: The states counted.

        Returns:
            The count.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.count(conn, states)

    def rescue_entries_for_document(self, document_id: str) -> list[RescueEntry]:
        """A document's queue entries, oldest first.

        Args:
            document_id: The document.

        Returns:
            Its entries, in any state.
        """
        with self._sqlite_connection() as conn:
            return rescue_queue_store.for_document(conn, document_id)

    def retraction_checks(self, keys: Iterable[str]) -> dict[str, PaperCheck]:
        """The stored retraction checks for some papers.

        Args:
            keys: Paper keys (``retraction_checks.paper_key``).

        Returns:
            A check per key with a readable row.
        """
        with self._sqlite_connection() as conn:
            return retraction_store.read(conn, keys)

    def store_retraction_checks(
        self, checks: Mapping[str, PaperCheck], *, keep_existing: bool = False
    ) -> None:
        """Store retraction checks, replacing each paper's earlier one.

        Args:
            checks: Checks by paper key.
            keep_existing: Leave a paper's existing row in place instead.
        """
        with self._sqlite_connection() as conn:
            retraction_store.upsert(conn, checks, keep_existing=keep_existing)
            conn.commit()

    # =========================================================================
    # Benchmark Run Operations
    # =========================================================================

    def create_benchmark_run(
        self,
        name: str,
        question: str,
        task_type: str,
        evaluator_ids: list[str],
        document_ids: list[str],
        description: Optional[str] = None,
    ) -> BenchmarkRun:
        """
        Create a new benchmark run.

        Args:
            name: Name for the benchmark
            question: Research question being evaluated
            task_type: Type of task (e.g., document_scoring)
            evaluator_ids: List of evaluator IDs to compare
            document_ids: List of document IDs to evaluate
            description: Optional description

        Returns:
            Created BenchmarkRun

        Raises:
            SQLiteError: If database operation fails
        """
        run_id = str(uuid.uuid4())
        now = datetime.now()
        total = len(evaluator_ids) * len(document_ids)
        question_hash = compute_question_hash(question)

        try:
            with self._sqlite_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO benchmark_runs
                    (id, name, description, question, question_hash, task_type,
                     evaluator_ids, document_ids, status, progress_current,
                     progress_total, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        name,
                        description,
                        question,
                        question_hash,
                        task_type,
                        json.dumps(evaluator_ids),
                        json.dumps(document_ids),
                        BenchmarkStatus.PENDING.value,
                        0,
                        total,
                        now,
                    ),
                )
                conn.commit()

            logger.info(f"Created benchmark run {run_id}")
            return BenchmarkRun(
                id=run_id,
                name=name,
                description=description,
                question=question,
                question_hash=question_hash,
                task_type=task_type,
                evaluator_ids=evaluator_ids,
                document_ids=document_ids,
                status=BenchmarkStatus.PENDING,
                progress_current=0,
                progress_total=total,
                created_at=now,
            )
        except sqlite3.Error as e:
            raise SQLiteError(f"Failed to create benchmark run: {e}") from e

    def get_benchmark_run(self, run_id: str) -> Optional[BenchmarkRun]:
        """
        Get a benchmark run by ID.

        Args:
            run_id: Benchmark run ID

        Returns:
            BenchmarkRun if found, None otherwise
        """
        with self._sqlite_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, name, description, question, question_hash, task_type,
                       evaluator_ids, document_ids, status, progress_current,
                       progress_total, error_message, results_summary, created_at,
                       started_at, completed_at
                FROM benchmark_runs
                WHERE id = ?
                """,
                (run_id,),
            )
            row = cursor.fetchone()

            if not row:
                return None

            return BenchmarkRun(
                id=row["id"],
                name=row["name"],
                description=row["description"],
                question=row["question"],
                question_hash=row["question_hash"],
                task_type=row["task_type"],
                evaluator_ids=json.loads(row["evaluator_ids"]),
                document_ids=json.loads(row["document_ids"]),
                status=BenchmarkStatus(row["status"]),
                progress_current=row["progress_current"],
                progress_total=row["progress_total"],
                error_message=row["error_message"],
                results_summary=row["results_summary"],
                created_at=row["created_at"],
                started_at=row["started_at"],
                completed_at=row["completed_at"],
            )

    def get_benchmark_runs(
        self,
        status: Optional[BenchmarkStatus] = None,
        task_type: Optional[str] = None,
        limit: int = 50,
    ) -> list[BenchmarkRun]:
        """
        Get benchmark runs with optional filtering.

        Args:
            status: Filter by status
            task_type: Filter by task type
            limit: Maximum number to return

        Returns:
            List of benchmark runs, most recent first
        """
        query = "SELECT * FROM benchmark_runs WHERE 1=1"
        params: list[Any] = []

        if status is not None:
            query += " AND status = ?"
            params.append(status.value)

        if task_type is not None:
            query += " AND task_type = ?"
            params.append(task_type)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)

            runs = []
            for row in cursor:
                runs.append(BenchmarkRun(
                    id=row["id"],
                    name=row["name"],
                    description=row["description"],
                    question=row["question"],
                    question_hash=row["question_hash"],
                    task_type=row["task_type"],
                    evaluator_ids=json.loads(row["evaluator_ids"]),
                    document_ids=json.loads(row["document_ids"]),
                    status=BenchmarkStatus(row["status"]),
                    progress_current=row["progress_current"],
                    progress_total=row["progress_total"],
                    error_message=row["error_message"],
                    results_summary=row["results_summary"],
                    created_at=row["created_at"],
                    started_at=row["started_at"],
                    completed_at=row["completed_at"],
                ))

            return runs

    def update_benchmark_run(
        self,
        run_id: str,
        status: Optional[BenchmarkStatus] = None,
        progress_current: Optional[int] = None,
        error_message: Optional[str] = None,
        results_summary: Optional[str] = None,
        started_at: Optional[datetime] = None,
        completed_at: Optional[datetime] = None,
    ) -> None:
        """
        Update a benchmark run.

        Args:
            run_id: Benchmark run ID
            status: New status
            progress_current: Current progress count
            error_message: Error message if failed
            results_summary: JSON results summary
            started_at: When execution started
            completed_at: When execution completed
        """
        updates = []
        values: list[Any] = []

        if status is not None:
            updates.append("status = ?")
            values.append(status.value)
        if progress_current is not None:
            updates.append("progress_current = ?")
            values.append(progress_current)
        if error_message is not None:
            updates.append("error_message = ?")
            values.append(error_message)
        if results_summary is not None:
            updates.append("results_summary = ?")
            values.append(results_summary)
        if started_at is not None:
            updates.append("started_at = ?")
            values.append(started_at)
        if completed_at is not None:
            updates.append("completed_at = ?")
            values.append(completed_at)

        if not updates:
            return

        values.append(run_id)

        with self._sqlite_connection() as conn:
            conn.execute(
                f"UPDATE benchmark_runs SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            conn.commit()

    def delete_benchmark_run(self, run_id: str) -> bool:
        """
        Delete a benchmark run.

        Args:
            run_id: Benchmark run ID to delete

        Returns:
            True if deleted, False otherwise
        """
        with self._sqlite_connection() as conn:
            try:
                cursor = conn.execute(
                    "DELETE FROM benchmark_runs WHERE id = ?",
                    (run_id,),
                )
                conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                logger.error(f"Failed to delete benchmark run {run_id}: {e}")
                return False

    def get_benchmark_runs_by_question(
        self,
        question: str,
        status: Optional[BenchmarkStatus] = None,
        limit: int = 50,
    ) -> list[BenchmarkRun]:
        """
        Get benchmark runs for a specific research question.

        Uses normalized question hash for efficient and consistent lookup,
        handling minor variations in whitespace and capitalization.

        Args:
            question: Research question text
            status: Optional filter by status (e.g., COMPLETED)
            limit: Maximum number of runs to return

        Returns:
            List of matching benchmark runs, most recent first
        """
        question_hash = compute_question_hash(question)

        query = "SELECT * FROM benchmark_runs WHERE question_hash = ?"
        params: list[Any] = [question_hash]

        if status is not None:
            query += " AND status = ?"
            params.append(status.value)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        with self._sqlite_connection() as conn:
            cursor = conn.execute(query, params)

            runs = []
            for row in cursor:
                runs.append(BenchmarkRun(
                    id=row["id"],
                    name=row["name"],
                    description=row["description"],
                    question=row["question"],
                    question_hash=row["question_hash"],
                    task_type=row["task_type"],
                    evaluator_ids=json.loads(row["evaluator_ids"]),
                    document_ids=json.loads(row["document_ids"]),
                    status=BenchmarkStatus(row["status"]),
                    progress_current=row["progress_current"],
                    progress_total=row["progress_total"],
                    error_message=row["error_message"],
                    results_summary=row["results_summary"],
                    created_at=row["created_at"],
                    started_at=row["started_at"],
                    completed_at=row["completed_at"],
                ))

            return runs

    def get_all_scores_for_question(
        self,
        question: str,
        document_ids: Optional[list[str]] = None,
    ) -> dict[str, dict[str, ScoredDocument]]:
        """
        Get all benchmark scores for a research question across all runs.

        Finds the evaluators of the question's finished benchmark runs --
        cancelled ones included, since what a cancelled run evaluated was
        paid for and is a real judgement (#324) -- and returns every score
        each gave in any checkpoint of this question, review runs included,
        never another question's. For documents scored multiple times by the
        same evaluator, returns the most recent score.

        Args:
            question: Research question text
            document_ids: Optional filter to specific documents

        Returns:
            Nested dict: evaluator_id -> document_id -> ScoredDocument
        """
        # A cancelled run's evaluators count: leaving them out would buy
        # again what the user already paid for before cancelling (#324)
        runs = [
            run
            for status in (BenchmarkStatus.COMPLETED, BenchmarkStatus.CANCELLED)
            for run in self.get_benchmark_runs_by_question(question, status=status)
        ]

        if not runs:
            return {}

        # Collect all checkpoint IDs from these runs
        # Note: We need to find scored_documents associated with these runs
        # The scored_documents are linked via checkpoint_id, and we store
        # the evaluator_id with each score

        # Get all evaluator IDs across all runs
        all_evaluator_ids: set[str] = set()
        for run in runs:
            all_evaluator_ids.update(run.evaluator_ids)

        # Build document filter if provided
        doc_filter = set(document_ids) if document_ids else None

        # Query scored documents for each evaluator
        all_scores: dict[str, dict[str, ScoredDocument]] = {}

        for evaluator_id in all_evaluator_ids:
            evaluator = self.get_evaluator(evaluator_id)
            if not evaluator:
                continue

            all_scores[evaluator_id] = {}

            # Get this evaluator's scores for this question (most recent
            # first). A relevance score answers one question: read for every
            # question, one question's judgement was reused as another's.
            with self._sqlite_connection() as conn:
                query = """
                    SELECT DISTINCT sd.document_id, sd.score, sd.explanation,
                           sd.latency_ms, sd.tokens_input, sd.tokens_output,
                           sd.cost_usd, sd.scored_at
                    FROM scored_documents sd
                    INNER JOIN review_checkpoints rc ON sd.checkpoint_id = rc.id
                    WHERE sd.evaluator_id = ?
                      AND LOWER(TRIM(rc.research_question)) = LOWER(TRIM(?))
                    ORDER BY sd.scored_at DESC
                """
                cursor = conn.execute(query, (evaluator_id, question))

                seen_docs: set[str] = set()
                for row in cursor:
                    doc_id = row["document_id"]

                    # Skip if we've already seen this doc (we want most recent)
                    if doc_id in seen_docs:
                        continue

                    # Skip if not in document filter
                    if doc_filter and doc_id not in doc_filter:
                        continue

                    seen_docs.add(doc_id)

                    # Get the full document
                    doc = self.get_document(doc_id)
                    if not doc:
                        continue

                    all_scores[evaluator_id][doc_id] = ScoredDocument(
                        document=doc,
                        score=row["score"],
                        explanation=row["explanation"],
                        evaluator_id=evaluator_id,
                        evaluator=evaluator,
                        latency_ms=row["latency_ms"],
                        tokens_input=row["tokens_input"],
                        tokens_output=row["tokens_output"],
                        cost_usd=row["cost_usd"],
                        scored_at=row["scored_at"],
                    )

        return all_scores

    def get_evaluators_for_question(
        self,
        question: str,
    ) -> list[Evaluator]:
        """
        Get all evaluators that have scored documents for a question.

        Finished runs count, cancelled ones included: what a cancelled run
        evaluated was paid for and is a real judgement (#324).

        Args:
            question: Research question text

        Returns:
            List of Evaluator objects that have contributed scores
        """
        # Finished runs, cancelled ones included -- the same rule as
        # get_all_scores_for_question, which answers the same question about
        # the same runs. Left filtering COMPLETED only, this would have handed
        # its first caller pre-#324 behaviour without saying so (#329 review).
        runs = [
            run
            for status in (BenchmarkStatus.COMPLETED, BenchmarkStatus.CANCELLED)
            for run in self.get_benchmark_runs_by_question(question, status=status)
        ]

        if not runs:
            return []

        # Collect all unique evaluator IDs
        all_evaluator_ids: set[str] = set()
        for run in runs:
            all_evaluator_ids.update(run.evaluator_ids)

        # Fetch evaluator objects
        evaluators = []
        for evaluator_id in all_evaluator_ids:
            evaluator = self.get_evaluator(evaluator_id)
            if evaluator:
                evaluators.append(evaluator)

        return evaluators
