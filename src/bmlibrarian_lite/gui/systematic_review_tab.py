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
Systematic Review tab for BMLibrarian Lite.

Provides a complete workflow for literature review:
1. Enter research question
2. Search PubMed
3. Score documents for relevance
4. Extract citations
5. Generate report

The report is displayed in the separate Report tab.
"""

import logging
import sqlite3
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, List, Any, Dict

from PySide6.QtWidgets import (
    QDialog,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QTextEdit,
    QPushButton,
    QLabel,
    QProgressBar,
    QGroupBox,
    QMessageBox,
    QSpinBox,
)
from PySide6.QtCore import QCoreApplication, Signal, QThread, QTimer

from bmlibrarian_lite.resources.styles.dpi_scale import scaled
from bmlibrarian_lite.resources.styles.stylesheet_generator import get_stylesheet_generator
from bmlibrarian_lite.resources.styles.theme_colors import ThemeColors

from ..audit_records import (
    CHECKPOINT_MIN_SCORE_KEY,
    CHECKPOINT_QUALITY_FILTERED_KEY,
    checkpoint_metadata_with_extraction_failures,
    checkpoint_metadata_with_report_metadata,
    checkpoint_metadata_with_retraction_snapshot,
)
from ..config import LiteConfig
from ..constants import CUT_ANSWER_QUOTE_HEADING, KEPT_THREAD_EXIT_WAIT_MS, SMART_SEARCH_THRESHOLD
from ..storage import LiteStorage
from ..data_models import (
    TransparencyAnalysisFailure,
    AnalysisShortfall,
    AnalysisStage,
    ExtractionFailure,
    LiteDocument,
    ScoredDocument,
    Citation,
    ReportMetadata,
    RetrievalShortfall,
    SearchProvider,
    analysis_shortfall_for_failed_scores,
)
from ..benchmarking.display import benchmark_cancelled_text, failed_scorings_sentence
from ..benchmarking.quality_display import quality_benchmark_finished_text
from ..benchmarking.quality_models import QualityBenchmarkResult
from ..benchmarking.models import BenchmarkResult
from ..analysis_failures import (
    also_failed_text,
    analysis_failure_advice,
    describe_analysis_shortfalls,
    failure_cause_text,
    redact_secrets,
    with_analysis_shortfall_notice,
)
from ..utils import classify_analysis_exception
from ..agents import (
    LiteSearchAgent,
    LiteScoringAgent,
    LiteCitationAgent,
    LiteReportingAgent,
)
from ..exceptions import QueryConversionError, SearchFailedError
from ..query_converter import keyword_search_notice
from ..search_failures import (
    combined_shortfalls,
    describe_search_shortfalls,
    format_search_failure_message,
    retrieval_shortfalls_from_metadata,
    with_search_shortfall_notice,
)
from ..quality import QualityManager, QualityFilter, QualityAssessment
from ..transparency import (
    StoredTransparency,
    TransparencyManager,
    TransparencyResult,
)
from ..transparency.assessment import contact_email, record_transparency_counts
from ..citation_full_texts import fetch_full_texts, full_text_fetcher
from ..citation_text import full_text_min_score, record_full_text_reads, record_uploaded_reads
from ..retraction_checks import RetractionChecker, build_retraction_checker
from ..retraction_screen import (
    RetractionScreen,
    UnbuiltChecker,
    merged_screen,
    screen_with_fallback,
)
from ..smart_search import SmartSearchContext, SmartSearchError, run_smart_search
from ..retraction_text import retraction_check_line, run_summary_clause, with_retraction_notice
from datetime import UTC, datetime

from .quality_filter_panel import QualityFilterPanel
from .quality_summary import QualitySummaryWidget
from .workers import QualityFilterWorker, answer_failure_message
from .benchmark_dialog import BenchmarkConfirmDialog, BenchmarkProgressDialog, BenchmarkWorker
from .quality_benchmark_dialog import (
    QualityBenchmarkConfirmDialog,
    QualityBenchmarkProgressDialog,
    QualityBenchmarkWorker,
)

logger = logging.getLogger(__name__)


# The steps whose failure ends the review, and what the dialog saying so is
# called. Their messages carry what to do next (#247, #261, #262), which a
# progress label is too small to hold.
_ERROR_DIALOG_TITLES = {
    "search": "Search Failed",
    "scoring": "Scoring Failed",
    "report": "Report Generation Failed",
}


class WorkflowWorker(QThread):
    """
    Background worker for systematic review workflow.

    Executes the full workflow in a background thread:
    1. Search PubMed
    2. Quality filter (optional)
    3. Score documents; with fewer than ``SMART_SEARCH_THRESHOLD`` relevant
       (and at least one judged), a round of alternative queries whose
       documents are screened, filtered and scored likewise
    4. Extract citations
    5. Generate report

    Signals:
        progress: Emitted during progress (step, current, total)
        step_complete: Emitted when a step completes (step name, result)
        error: Emitted on error (step, error message)
        finished: Emitted when workflow completes (final report)
        search_incomplete: Emitted when the search proceeded without part of
            its sources (every shortfall's clause, joined with "; ")
        analysis_incomplete: Emitted when scoring or citation extraction
            could not read part of what the search found (#261, #262)
        retraction_screened: Emitted with the run's RetractionScreen once
            the gathered documents are checked, before anything is scored;
            again, over every document, once smart search's are checked
        smart_search_notice: Emitted when too few documents were relevant
            and no alternative search could run, with why
    """

    progress = Signal(str, int, int)  # step, current, total
    step_complete = Signal(str, object)  # step name, result
    error = Signal(str, str)  # step, error message
    finished = Signal(str, object)  # final report, ReportMetadata
    search_incomplete = Signal(str)  # what the search is missing (#247)
    analysis_incomplete = Signal(str)  # what the analysis could not read (#261)
    retraction_screened = Signal(object)  # RetractionScreen
    smart_search_notice = Signal(str)  # why no alternative search ran

    # Granular signals for audit trail
    query_generated = Signal(str, str)  # (pubmed_query, nl_query)
    document_scored = Signal(object)  # ScoredDocument
    citation_extracted = Signal(object)  # Citation
    # The relevant documents whose citations could not be extracted, once
    # extraction has run to the end (#310). Never emitted for a cancelled run:
    # its unreached documents were not read and found silent.
    citation_extraction_recorded = Signal(list)  # list[ExtractionFailure]
    quality_assessed = Signal(str, object)  # (doc_id, QualityAssessment)

    def __init__(
        self,
        question: str,
        config: LiteConfig,
        storage: LiteStorage,
        max_results: int = 100,
        min_score: int = 3,
        quality_filter: Optional[QualityFilter] = None,
        quality_manager: Optional[QualityManager] = None,
        preloaded_documents: Optional[List[LiteDocument]] = None,
        pubmed_query: Optional[str] = None,
        preloaded_search_shortfalls: list[RetrievalShortfall] | None = None,
        retraction_checker: RetractionChecker | UnbuiltChecker | None = None,
    ) -> None:
        """
        Initialize the workflow worker.

        Args:
            question: Research question
            config: Lite configuration
            storage: Storage layer
            max_results: Maximum PubMed results to fetch
            min_score: Minimum relevance score (1-5)
            quality_filter: Optional quality filter settings
            quality_manager: Optional quality manager for filtering
            preloaded_documents: Optional documents to score (skip search if provided)
            pubmed_query: Optional PubMed query (used when preloaded_documents provided)
            preloaded_search_shortfalls: What the search that found the
                preloaded documents is missing (#247), so their review is
                reported as resting on an incomplete search
            retraction_checker: Decides each gathered document's retraction
                status; retracted ones are left out before scoring. None
                skips the check and records no snapshot.
        """
        super().__init__()
        self.question = question
        self.config = config
        self.storage = storage
        self.max_results = max_results
        self.min_score = min_score
        self.quality_filter = quality_filter
        self.quality_manager = quality_manager
        self.preloaded_documents = preloaded_documents
        self.pubmed_query = pubmed_query
        self.preloaded_search_shortfalls = list(preloaded_search_shortfalls or [])
        self.retraction_checker = retraction_checker
        # The run's screen, once the check has run; None without a checker
        self.retraction_screen: RetractionScreen | None = None
        self._cancelled = False
        self._cancel_event = threading.Event()
        self._checkpoint_id: Optional[str] = None

    def _record_transparency_counts(
        self,
        metadata: ReportMetadata,
        document_ids: list[str],
        cited_ids: list[str] | None = None,
    ) -> dict[str, StoredTransparency]:
        """Record the documents' transparency counts; see ``record_transparency_counts``."""
        return record_transparency_counts(self.storage, metadata, document_ids, cited_ids)

    def run(self) -> None:
        """Execute the systematic review workflow."""
        try:
            # Initialize metadata for reproducibility tracking
            metadata = ReportMetadata(
                research_question=self.question,
                min_score_threshold=self.min_score,
                generated_at=datetime.now(),
            )

            # Collect model configs for tasks that will be used
            task_ids = [
                "query_conversion",
                "document_scoring",
                "citation_extraction",
                "report_generation",
            ]
            if self.quality_filter and self.quality_manager:
                task_ids.append("quality_assessment")

            for task_id in task_ids:
                config = self.config.models.get_task_config(task_id)
                metadata.model_configs[task_id] = {
                    "provider": config.provider,
                    "model": config.model,
                    "temperature": config.temperature,
                }

            # Step 1: Search PubMed (or use preloaded documents)
            if self.preloaded_documents:
                # Use preloaded documents - skip the search step
                documents = self.preloaded_documents
                metadata.documents_retrieved = len(documents)
                metadata.total_results_available = len(documents)
                if self.pubmed_query:
                    metadata.pubmed_query = self.pubmed_query
                    self.query_generated.emit(self.pubmed_query, self.question)
                metadata.search_shortfalls = list(self.preloaded_search_shortfalls)
                self._report_incomplete_search(metadata)
                self.step_complete.emit("search", documents)
            else:
                # Run PubMed search
                self.progress.emit("search", 0, 1)
                search_agent = LiteSearchAgent(
                    config=self.config,
                    storage=self.storage,
                )
                try:
                    session, documents = search_agent.search(
                        self.question,
                        max_results=self.max_results,
                    )
                except SearchFailedError as e:
                    # A failed search is not an empty one (#247): it ends the
                    # review as an error, never as "No documents found".
                    logger.warning(f"Search failed: {e}")
                    self.error.emit("search", format_search_failure_message(e))
                    return
                except QueryConversionError as e:
                    # Nor is one whose request for a query failed (#850)
                    self.error.emit("search", str(e))
                    return

                metadata.search_shortfalls = retrieval_shortfalls_from_metadata(
                    session.metadata
                )
                self._report_incomplete_search(metadata)

                # Update metadata with search info
                if session:
                    metadata.pubmed_query = session.query
                    metadata.pubmed_search_date = session.created_at
                    metadata.documents_retrieved = len(documents)
                    # Total available stored in session metadata if available.
                    # The search agent stores this under the 'total_available'
                    # key (not 'total_count'); reading the wrong key silently
                    # fell back to the retrieved-document count.
                    if hasattr(session, 'metadata') and session.metadata:
                        metadata.total_results_available = session.metadata.get(
                            'total_available', len(documents)
                        )
                        # "Both" mode reports a lower bound for the union of
                        # PubMed + Europe PMC; flag it so the report qualifies
                        # the figure with "≥" instead of implying an exact total.
                        metadata.total_is_lower_bound = (
                            session.metadata.get('provider')
                            == SearchProvider.BOTH.value
                        )
                    else:
                        metadata.total_results_available = len(documents)
                    self.query_generated.emit(session.query, session.natural_language_query)

                self.step_complete.emit("search", documents)

            if self._cancelled:
                self.finished.emit("Workflow cancelled.", metadata)
                return

            if not documents:
                self._finish_without_report("No documents found for this query.", metadata)
                return
            # Every document the search gathered, so smart search finds only others
            gathered_ids = {doc.id for doc in documents}

            # The one choke point: retracted papers leave before anything is
            # filtered or scored, whichever path gathered the documents
            excluded: list[LiteDocument] = []
            if self.retraction_checker is not None:
                screen = self._screen_retractions(self.retraction_checker, documents)
                if self._cancelled:
                    self.finished.emit("Workflow cancelled.", metadata)
                    return
                self.retraction_screen = screen
                metadata.retraction_screen = screen
                self.retraction_screened.emit(screen)
                documents = list(screen.kept)
                excluded = list(screen.excluded)
                if not documents:
                    self._hold_documents(excluded)
                    self._finish_without_report(
                        "No documents left to score.",
                        metadata,
                    )
                    return

            # Track original document count before quality filtering
            original_doc_count = len(documents)
            # What the quality filter leaves out, kept with the run
            quality_filtered: list[str] = []

            # Step 2: Quality filtering (if enabled)
            if self.quality_filter and self.quality_manager:
                # Only apply quality filter if minimum tier is set
                if self.quality_filter.minimum_tier.value > 0:
                    metadata.quality_filter_applied = True
                    metadata.quality_filter_settings = self.quality_filter.to_report_settings()

                    self.progress.emit("quality_filter", 0, len(documents))

                    def quality_progress(
                        current: int,
                        total: int,
                        assessment: QualityAssessment,
                    ) -> None:
                        self.progress.emit("quality_filter", current, total)
                        # Emit quality assessed signal for audit trail
                        # current is 1-indexed, so documents[current-1] is the assessed doc
                        if assessment and current > 0 and current <= len(documents):
                            doc_id = documents[current - 1].id
                            self.quality_assessed.emit(doc_id, assessment)

                    # A cancel the runner cannot see is not a cancel: without
                    # this the flag only muted the progress callback while
                    # every remaining document was still assessed and paid
                    # for (#324's rule, one worker along; #326)
                    filtered, assessments = self.quality_manager.filter_documents(
                        documents,
                        self.quality_filter,
                        progress_callback=quality_progress,
                        should_cancel=lambda: self._cancelled,
                    )
                    self.step_complete.emit("quality_filter", (filtered, assessments))

                    # Track how many filtered by quality
                    metadata.documents_filtered_by_quality = len(documents) - len(filtered)

                    if self._cancelled:
                        self.finished.emit("Workflow cancelled.", metadata)
                        return

                    if not filtered:
                        self._finish_without_report(
                            f"No documents passed quality filter. "
                            f"{len(documents)} documents were assessed but none met "
                            f"the minimum quality requirements.",
                            metadata,
                        )
                        return

                    # Use filtered documents for scoring
                    quality_filtered = [d.id for d in documents if d.id not in {f.id for f in filtered}]
                    documents = filtered

            # Step 3: Score documents
            # Create checkpoint BEFORE scoring so we can persist results
            # immediately. It keeps the threshold, so a report restored from
            # it states the split it was made at instead of guessing (#302).
            checkpoint_metadata: dict[str, Any] = {CHECKPOINT_MIN_SCORE_KEY: self.min_score}
            if quality_filtered:
                checkpoint_metadata[CHECKPOINT_QUALITY_FILTERED_KEY] = quality_filtered
            if self.retraction_screen is not None:
                checkpoint_metadata = checkpoint_metadata_with_retraction_snapshot(
                    checkpoint_metadata, self.retraction_screen
                )
            checkpoint = self.storage.create_checkpoint(
                research_question=self.question,
                metadata=checkpoint_metadata,
            )
            self._checkpoint_id = checkpoint.id

            self._hold_documents([*documents, *excluded])

            scoring_agent = LiteScoringAgent(config=self.config)

            # Score documents, persisting and emitting each result immediately
            all_scored_docs = self._score_documents(scoring_agent, documents, checkpoint.id)

            # Too few relevant documents: a round of alternative queries, as on
            # the apps; what it finds is screened, filtered and scored like the
            # rest. Not when no document could be scored: the model is the trouble
            relevant = sum(1 for d in all_scored_docs if d.score >= self.min_score)
            judged = any(d.score >= 0 for d in all_scored_docs)
            if not self._cancelled and judged and relevant < SMART_SEARCH_THRESHOLD:
                more, checkpoint_metadata = self._smart_search(
                    metadata, gathered_ids, relevant, checkpoint.id, checkpoint_metadata
                )
                if more:
                    documents = [*documents, *more]
                    all_scored_docs += self._score_documents(scoring_agent, more, checkpoint.id)
            scored_docs = [d for d in all_scored_docs if d.score >= self.min_score]

            # Sort by score descending for downstream use
            scored_docs.sort(key=lambda x: x.score, reverse=True)

            self.step_complete.emit("scoring", scored_docs)

            # A document the model could not score is not a document it
            # scored below the threshold (#262): counted as rejected, it read
            # as the literature's answer.
            failed_scores = [d for d in all_scored_docs if d.score < 0]
            scoring_shortfall = analysis_shortfall_for_failed_scores(
                AnalysisStage.SCORING, failed_scores, len(all_scored_docs)
            )
            if scoring_shortfall is not None:
                metadata.analysis_shortfalls.append(scoring_shortfall)
                if not scoring_shortfall.nothing_survived:
                    self.analysis_incomplete.emit(scoring_shortfall.describe())

            # Update metadata with scoring stats. A document the model could
            # not score was not scored, so counting it here would leave
            # "Scored: 20 | Accepted: 5 | Rejected: 12" unreconcilable and
            # three documents silently unaccounted for (#301 review).
            metadata.documents_scored = len(all_scored_docs) - len(failed_scores)
            metadata.documents_accepted = len([d for d in all_scored_docs if d.score >= self.min_score])
            metadata.documents_rejected = len(
                [d for d in all_scored_docs if 0 <= d.score < self.min_score]
            )

            # Calculate score distribution
            for scored_doc in all_scored_docs:
                score = scored_doc.score
                metadata.score_distribution[score] = metadata.score_distribution.get(score, 0) + 1

            # A run the user stopped is not a stage that failed. Checked
            # before the total-loss verdict below, because a cancelled run's
            # attempted set is only what it got through: one timed-out
            # document before a cancel would otherwise end the review with
            # "Scoring Failed" (#301 review).
            if self._cancelled:
                self.finished.emit("Workflow cancelled.", metadata)
                return

            if scoring_shortfall is not None and scoring_shortfall.nothing_survived:
                self._fail_analysis("scoring", scoring_shortfall)
                return

            if not scored_docs:
                self._finish_without_report(
                    f"No documents scored {self.min_score} or higher. "
                    "Try lowering the minimum score threshold.",
                    metadata,
                )
                return

            # Step 4: Extract citations, from the full text of the papers
            # scored high enough when the setting asks for it, and from any
            # the reader uploaded whatever the setting. The reads are recorded
            # at the time the uploads were read: one stored after is read next
            taken_at = datetime.now(UTC)
            uploads = self.storage.get_uploaded_full_texts(
                [d.document.id for d in scored_docs]
            )
            full_texts = {doc_id: upload.text for doc_id, upload in uploads.items()}
            full_text_min: int | None = None
            if self.config.discovery.citations_from_full_text:
                full_text_min = full_text_min_score(
                    self.min_score, self.config.discovery.full_text_min_score
                )
                full_texts.update(fetch_full_texts(
                    full_text_fetcher(self.config),
                    [d.document for d in scored_docs
                     if d.score >= full_text_min and d.document.id not in uploads],
                    lambda: self._cancelled,
                    lambda current, total: self.progress.emit("full_text", current, total),
                ))
                if self._cancelled:
                    self.finished.emit("Workflow cancelled.", metadata)
                    return

            citation_agent = LiteCitationAgent(config=self.config)

            def citation_progress(current: int, total: int) -> None:
                self.progress.emit("citations", current, total)

            citation_provider = self.config.models.get_task_config(
                "citation_extraction"
            ).provider
            citation_workers = self.config.parallel.get_citation_workers(
                citation_provider
            )

            extraction = citation_agent.extract_all_citations(
                self.question,
                scored_docs,
                min_score=self.min_score,
                progress_callback=citation_progress,
                max_workers=citation_workers,
                cancelled=self._cancel_event,
                full_texts=full_texts,
            )
            citations = extraction.citations

            # A relevant document nobody could read is not a document with
            # nothing to say (#261). Extraction is not ended by losing every
            # document: the report says the extraction failed, which is more
            # than a threshold message could.
            if extraction.shortfall is not None:
                metadata.analysis_shortfalls.append(extraction.shortfall)
                self.analysis_incomplete.emit(extraction.shortfall.describe())

            # Which relevant documents could not be read, so the audit record
            # can tell them from the ones that held nothing quotable (#310) --
            # and kept in the checkpoint, so a report restored later can too
            if not self._cancelled:
                self._record_extraction_failures(
                    checkpoint.id, checkpoint_metadata, list(extraction.failed)
                )

            # Emit per-citation signals for audit trail and save to database
            for citation in citations:
                self.storage.save_citation(citation, checkpoint.id)
                self.citation_extracted.emit(citation)

            # Which text each paper read was read from, so a retry knows
            # whose full text is still unread. Not for a cancelled run: it
            # did not read every paper it would list.
            failed_ids = {failure.document.id for failure in extraction.failed}
            read_docs = [
                d for d in scored_docs
                if d.score >= self.min_score and d.document.id not in failed_ids
            ]
            if not self._cancelled:
                self.storage.record_citation_reads(
                    checkpoint.id,
                    {
                        d.document.id: d.document.id in extraction.read_full_text
                        for d in read_docs
                    },
                    read_at=taken_at,
                )

            self.step_complete.emit("citations", citations)

            # Update metadata with citation stats
            metadata.citations_extracted = len(citations)
            unique_docs = set(c.document.id for c in citations)
            metadata.unique_sources_cited = len(unique_docs)
            if full_text_min is not None:
                record_full_text_reads(
                    metadata, full_text_min, read_docs, extraction.read_full_text
                )
            record_uploaded_reads(metadata, read_docs, extraction.read_full_text, uploads)

            # Collect transparency stats from available results
            counted_rows: dict[str, StoredTransparency] | None = None
            if self.config.transparency.enabled:
                counted_rows = self._record_transparency_counts(
                    metadata,
                    [doc.id for doc in documents],
                    cited_ids=list(unique_docs),
                )

            if self._cancelled:
                self.finished.emit("Workflow cancelled.", metadata)
                return

            # Step 5: Generate report with metadata
            self.progress.emit("report", 0, 1)

            # Gather transparency results for cited documents
            cited_doc_ids = list({c.document.id for c in citations})
            if counted_rows is not None:
                # The rows the counts came from, so the report's figures and
                # its reference annotations describe one read (#372)
                transparency_results = {
                    doc_id: counted_rows[doc_id]
                    for doc_id in cited_doc_ids
                    if doc_id in counted_rows
                }
            else:
                transparency_results = self.storage.get_transparency_results_batch(
                    cited_doc_ids
                )

            reporting_agent = LiteReportingAgent(config=self.config)
            try:
                report = reporting_agent.generate_report(
                    self.question,
                    citations,
                    metadata,
                    transparency_results=transparency_results,
                )
            except Exception as e:
                # The error text used to be the report: checkpointed as
                # complete, auto-saved and listed under Load Report (#263).
                logger.exception("Report generation failed")
                self.error.emit("report", answer_failure_message(e))
                return
            self.step_complete.emit("report", report)

            # Save report to checkpoint for later retrieval
            self.storage.update_checkpoint(
                checkpoint_id=checkpoint.id,
                report=report,
                step="complete",
            )
            self._keep_report_metadata(
                checkpoint.id, checkpoint_metadata, list(extraction.failed), metadata
            )

            self.finished.emit(report, metadata)

        except Exception as e:
            logger.exception("Workflow error")
            self.error.emit("workflow", redact_secrets(str(e)))

    def _score_documents(
        self,
        scoring_agent: LiteScoringAgent,
        documents: list[LiteDocument],
        checkpoint_id: str,
    ) -> list[ScoredDocument]:
        """Score documents, persisting and emitting each result as it arrives.

        Args:
            scoring_agent: Scores each document.
            documents: The documents.
            checkpoint_id: The run's checkpoint.

        Returns:
            Every score, failures included, in the order they arrived; after
            a cancel, those that arrived before it.
        """
        all_scored_docs: List[ScoredDocument] = []
        total = len(documents)

        scoring_provider = self.config.models.get_task_config(
            "document_scoring"
        ).provider
        scoring_workers = self.config.parallel.get_scoring_workers(
            scoring_provider
        )

        if scoring_workers <= 1:
            # Sequential path
            for i, doc in enumerate(documents):
                if self._cancelled:
                    break

                self.progress.emit("scoring", i + 1, total)
                scored_doc = scoring_agent.score_document(self.question, doc)
                self.storage.save_scored_document(scored_doc, checkpoint_id)
                self.document_scored.emit(scored_doc)
                all_scored_docs.append(scored_doc)
        else:
            # Parallel path — persist and emit each result as it completes
            lock = threading.Lock()
            completed = 0

            def _score_one(doc: LiteDocument) -> ScoredDocument:
                return scoring_agent.score_document(self.question, doc)

            with ThreadPoolExecutor(max_workers=scoring_workers) as executor:
                futures = {
                    executor.submit(_score_one, doc): doc
                    for doc in documents
                }
                for future in as_completed(futures):
                    if self._cancelled:
                        executor.shutdown(wait=False, cancel_futures=True)
                        break

                    scored_doc = future.result()

                    with lock:
                        completed += 1
                        current = completed

                    self.progress.emit("scoring", current, total)
                    self.storage.save_scored_document(scored_doc, checkpoint_id)
                    self.document_scored.emit(scored_doc)
                    all_scored_docs.append(scored_doc)
        return all_scored_docs

    def _smart_search(
        self,
        metadata: ReportMetadata,
        gathered_ids: set[str],
        relevant: int,
        checkpoint_id: str,
        checkpoint_metadata: dict[str, Any],
    ) -> tuple[list[LiteDocument], dict[str, Any]]:
        """Run a round of alternative queries for a review that found too little.

        The review's own idea, not the reader's: what the queries lose is
        recorded like any shortfall, and a round that could not run is said
        and the review goes on on what it has.

        Args:
            metadata: The workflow's metadata; the round's queries, documents
                and losses are added to it.
            gathered_ids: The documents the search gathered; after *Re-run
                Search*, every document judged for the question is known too,
                so earlier runs' are never scored again (#316).
            relevant: How many of them were scored relevant.
            checkpoint_id: The run's checkpoint.
            checkpoint_metadata: What the checkpoint keeps so far.

        Returns:
            The new documents to score, screened and filtered as the search's
            were, and the checkpoint's metadata with their retraction rows.
        """
        self.progress.emit("smart_search", 0, 1)
        context = SmartSearchContext(
            question=self.question,
            initial_query=metadata.pubmed_query,
            total_results=metadata.total_results_available,
            relevant_count=relevant,
            checkpoint_id=checkpoint_id,
        )
        known = set(gathered_ids)
        if self.preloaded_documents:
            known |= self.storage.get_rerun_document_ids_for_question(self.question)[0]
        try:
            round_ = run_smart_search(
                LiteSearchAgent(config=self.config, storage=self.storage),
                self.storage,
                context,
                known,
                asked=False,
                max_results=self.max_results,
                should_stop=lambda: self._cancelled,
            )
        except SmartSearchError as e:
            metadata.smart_search_notice = str(e)
            self.smart_search_notice.emit(metadata.smart_search_notice)
            return [], checkpoint_metadata
        except Exception as e:
            # The review's own idea: a round that broke does not sink the review
            # it was to help. The cause, never the provider's text (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Smart search failed ({cause.name})")
            metadata.smart_search_notice = (
                f"Alternative searches could not be completed. {failure_cause_text(cause)}"
            )
            self.smart_search_notice.emit(metadata.smart_search_notice)
            return [], checkpoint_metadata
        metadata.alternative_queries = list(round_.queries)
        metadata.documents_retrieved += len(round_.documents)
        if round_.shortfalls:
            metadata.search_shortfalls = combined_shortfalls(
                [*metadata.search_shortfalls, *round_.shortfalls]
            )
            self._report_incomplete_search(metadata)
        new = list(round_.documents)
        if not new or self._cancelled:
            return [], checkpoint_metadata
        self.step_complete.emit("smart_search", new)

        excluded: list[LiteDocument] = []
        if self.retraction_checker is not None and self.retraction_screen is not None:
            screen = self._screen_retractions(self._fresh_retraction_checker(), new)
            merged = merged_screen(self.retraction_screen, screen)
            self.retraction_screen = merged
            metadata.retraction_screen = merged
            self.retraction_screened.emit(merged)
            checkpoint_metadata = checkpoint_metadata_with_retraction_snapshot(
                checkpoint_metadata, merged
            )
            self.storage.update_checkpoint(
                checkpoint_id=checkpoint_id, metadata=checkpoint_metadata
            )
            new, excluded = list(screen.kept), list(screen.excluded)
        self._hold_documents([*new, *excluded])

        if new and metadata.quality_filter_applied and self.quality_filter and self.quality_manager:
            assessed = new

            def quality_progress(current: int, total: int, assessment: QualityAssessment) -> None:
                self.progress.emit("quality_filter", current, total)
                if assessment and 0 < current <= len(assessed):
                    self.quality_assessed.emit(assessed[current - 1].id, assessment)

            filtered, _assessments = self.quality_manager.filter_documents(
                assessed,
                self.quality_filter,
                progress_callback=quality_progress,
                should_cancel=lambda: self._cancelled,
            )
            if self._cancelled:
                # The papers it never reached are not "left out by the filter"
                return [], checkpoint_metadata
            metadata.documents_filtered_by_quality += len(assessed) - len(filtered)
            left_out = [d.id for d in assessed if d.id not in {f.id for f in filtered}]
            if left_out:
                checkpoint_metadata = {
                    **checkpoint_metadata,
                    CHECKPOINT_QUALITY_FILTERED_KEY: [
                        *checkpoint_metadata.get(CHECKPOINT_QUALITY_FILTERED_KEY, []), *left_out
                    ],
                }
                self.storage.update_checkpoint(
                    checkpoint_id=checkpoint_id, metadata=checkpoint_metadata
                )
            new = filtered
        if self._cancelled:
            return [], checkpoint_metadata
        return new, checkpoint_metadata

    def _fresh_retraction_checker(self) -> RetractionChecker | UnbuiltChecker:
        """A checker for smart search's documents: the run's own is closed after its one use.

        Returns:
            A new checker like the run's (it never downloads the export, which
            the run's already did); a stand-in when the run's was one, or a
            new one could not be built.
        """
        if not isinstance(self.retraction_checker, RetractionChecker):
            return UnbuiltChecker()
        try:
            return build_retraction_checker(self.config, self.storage)
        except Exception as e:
            # the type only: provider text never reaches the reader or the log
            logger.warning("Retraction checker not built (%s); every document unchecked", type(e).__name__)
            return UnbuiltChecker()

    def _record_extraction_failures(
        self,
        checkpoint_id: str,
        checkpoint_metadata: dict[str, Any],
        failures: list[ExtractionFailure],
    ) -> None:
        """Hand on, and keep, which relevant documents could not be read.

        Only for an extraction that ran to the end: a cancelled one's
        unreached documents were never read, and recorded as complete they
        would read as "none quotable" (#310 review).

        Args:
            checkpoint_id: The run's checkpoint.
            checkpoint_metadata: What the checkpoint keeps so far.
            failures: The documents whose extraction failed, possibly none.
        """
        self.citation_extraction_recorded.emit(failures)
        try:
            self.storage.update_checkpoint(
                checkpoint_id=checkpoint_id,
                metadata=checkpoint_metadata_with_extraction_failures(
                    checkpoint_metadata, failures
                ),
            )
        except sqlite3.Error as e:
            # Every extraction call is already spent, and this run's own
            # report and audit record still carry the failures. Only a report
            # restored later loses them, and it says "not recorded".
            logger.error(
                "Could not keep the extraction failures in checkpoint %s: %s",
                checkpoint_id,
                e,
            )

    def _keep_report_metadata(
        self,
        checkpoint_id: str,
        checkpoint_metadata: dict[str, Any],
        failures: list[ExtractionFailure],
        metadata: ReportMetadata,
    ) -> None:
        """Keep the report's metadata, so a retry can write the report again.

        Args:
            checkpoint_id: The run's checkpoint.
            checkpoint_metadata: What the checkpoint kept before extraction.
            failures: The documents whose extraction failed, kept with it.
            metadata: The report's metadata.
        """
        try:
            self.storage.update_checkpoint(
                checkpoint_id=checkpoint_id,
                metadata=checkpoint_metadata_with_report_metadata(
                    checkpoint_metadata_with_extraction_failures(
                        checkpoint_metadata, failures
                    ),
                    metadata,
                ),
            )
        except sqlite3.Error as e:
            # The report is saved; only a retry of its full texts cannot
            # write it again
            logger.error(
                "Could not keep the report metadata in checkpoint %s: %s",
                checkpoint_id,
                e,
            )

    def _screen_retractions(
        self, checker: RetractionChecker | UnbuiltChecker, documents: list[LiteDocument]
    ) -> RetractionScreen:
        """Check the gathered documents and leave the retracted ones out.

        A check that fails never stops the review: every document is then
        unchecked, goes on, and is counted as such. The checker is built for
        this one run, so it is closed when the check is done.

        Args:
            checker: The run's retraction checker.
            documents: The gathered documents.

        Returns:
            The screen; after a cancel, possibly partial (the caller ends).
        """
        return screen_with_fallback(checker, documents, lambda: self._cancelled)

    def _report_incomplete_search(self, metadata: ReportMetadata) -> None:
        """Tell the tab the review rests on an incomplete search, if it does.

        Args:
            metadata: The workflow's metadata, its search shortfalls set.
        """
        if metadata.search_shortfalls:
            self.search_incomplete.emit(describe_search_shortfalls(metadata.search_shortfalls))

    def _fail_analysis(self, step: str, shortfall: AnalysisShortfall) -> None:
        """End the workflow because a stage could read none of its documents.

        "No documents scored 3 or higher. Try lowering the minimum score
        threshold." is advice that cannot help when the model answered
        nothing at all (#262), so the step ends in an error instead.

        Args:
            step: The workflow step that failed.
            shortfall: What it lost, and why.
        """
        logger.error("Analysis failed in %s: %s", step, shortfall.describe())
        self.error.emit(
            step,
            f"{describe_analysis_shortfalls([shortfall])}."
            f"\n\n{analysis_failure_advice([shortfall])}",
        )

    def _hold_documents(self, held: Sequence[LiteDocument]) -> None:
        """Store the run's documents and link them to its question.

        A backstop for any route that preloads documents it did not store: a
        scored document must be retrievable on reopen. Papers left out as
        retracted too, even when nothing is left to score: reopening must
        find them.

        Args:
            held: Every document scored or left out as retracted.
        """
        unstored = [d for d in held if self.storage.get_document(d.id) is None]
        if unstored:
            self.storage.add_documents(unstored)
        self.storage.add_question_documents(
            question=self.question,
            document_ids=[doc.id for doc in held],
        )

    def _finish_without_report(self, message: str, metadata: ReportMetadata) -> None:
        """End the workflow with a message standing in for the report.

        The message is shown where the report would be, so it opens with the
        same notices a report would (#247, #261): "none scored 3 or higher"
        means less when a provider never answered, or when part of what was
        found could not be read.

        Args:
            message: Why there is no report.
            metadata: The workflow's metadata so far.
        """
        # After the message: the report tab knows one by how it opens
        query_note = keyword_search_notice(self.question, metadata.pubmed_query)
        if query_note:
            message = f"{message} {query_note}"
        if self.retraction_screen is not None:
            # Innermost, so it follows the search and analysis notices; it
            # states the count, so the message itself does not
            message = with_retraction_notice(message, self.retraction_screen)
        qualified = with_analysis_shortfall_notice(message, metadata.analysis_shortfalls)
        self.finished.emit(
            with_search_shortfall_notice(qualified, metadata.search_shortfalls),
            metadata,
        )

    def cancel(self) -> None:
        """Cancel the workflow."""
        self._cancelled = True
        self._cancel_event.set()


class SystematicReviewTab(QWidget):
    """
    Systematic Review tab widget.

    Provides interface for:
    - Entering research question
    - Configuring search parameters
    - Executing search and scoring workflow

    The generated report is emitted via the report_generated signal
    and displayed in the separate Report tab.

    Attributes:
        config: Lite configuration
        storage: Storage layer

    Signals:
        report_generated: Emitted when a report is generated with all data
    """

    # Emitted when a report is generated - contains all data needed for display
    # Args: report, question, citations, documents_found, scored_documents,
    #       quality_assessments, quality_filter_settings, report_metadata,
    #       citation_extraction_failures (None when extraction never finished),
    #       retraction_snapshot (rows by document id; None when not checked)
    report_generated = Signal(str, str, list, list, list, dict, dict, object, object, object)

    # Audit Trail signals - emitted during workflow for real-time updates
    workflow_started = Signal()  # Emitted when workflow begins
    workflow_finished = Signal()  # Emitted when workflow completes
    query_generated = Signal(str, str)  # (pubmed_query, nl_query)
    documents_found = Signal(list)  # List[LiteDocument]
    document_scored = Signal(object)  # ScoredDocument
    citation_extracted = Signal(object)  # Citation
    quality_assessed = Signal(str, object)  # (doc_id, QualityAssessment)

    # Benchmark signal - emitted when benchmark completes
    benchmark_completed = Signal(object)  # BenchmarkResult
    quality_benchmark_completed = Signal(object)  # QualityBenchmarkResult

    # Transparency signal - emitted when analysis completes for a document
    # (doc_id, TransparencyResult | TransparencyAnalysisFailure). One signal
    # for both, because a failed analysis has to travel the same path to the
    # same badge: the separate analysis_failed signal reached nothing at all
    # (#249, #361).
    retraction_screened = Signal(object)  # RetractionScreen, for the Audit Trail
    transparency_outcome_ready = Signal(str, object)

    def __init__(
        self,
        config: LiteConfig,
        storage: LiteStorage,
        parent: Optional[QWidget] = None,
    ) -> None:
        """
        Initialize the systematic review tab.

        Args:
            config: Lite configuration
            storage: Storage layer
            parent: Optional parent widget
        """
        super().__init__(parent)
        self.config = config
        self.storage = storage
        self._worker: Optional[WorkflowWorker] = None
        # What scoring and citation extraction could not read, this run.
        self._analysis_notices: list[str] = []
        self._quality_worker: Optional[QualityFilterWorker] = None
        self._benchmark_worker: Optional[BenchmarkWorker] = None
        self._benchmark_progress_dialog: Optional[BenchmarkProgressDialog] = None
        self._quality_benchmark_worker: Optional[QualityBenchmarkWorker] = None
        self._quality_benchmark_progress_dialog: Optional[QualityBenchmarkProgressDialog] = None
        self._current_question: str = ""

        # Quality manager for document assessment
        self.quality_manager = QualityManager(config)

        # Transparency manager for risk analysis
        self._transparency_manager = TransparencyManager(
            storage=storage,
            config=config,
            email=contact_email(config),
            pubmed_api_key=config.pubmed.api_key,
        )
        self._transparency_manager.analysis_complete.connect(
            self._on_transparency_result
        )
        self._transparency_manager.analysis_failed.connect(
            self._on_transparency_failed
        )

        # Audit trail data - stored during workflow execution
        self._documents_found: List[LiteDocument] = []
        # The accepted documents only (step_complete("scoring") carries no
        # others); the audit trail reads _all_scored_documents below.
        self._scored_documents: List[ScoredDocument] = []
        # Every document that received a score, accepted, rejected and failed
        # alike. The audit trail sorts them by what they got; inferring
        # "rejected" from absence recorded failures as judgements (#302).
        self._all_scored_documents: list[ScoredDocument] = []
        self._all_citations: List[Citation] = []
        # The relevant documents whose citations could not be extracted. An
        # uncited relevant document is silent or unread, and only this says
        # which (#310). None until extraction has run to the end.
        self._citation_extraction_failures: list[ExtractionFailure] | None = None
        self._quality_assessments: Dict[str, QualityAssessment] = {}
        # This run's retraction screen; None until the check has run
        self._retraction_screen: RetractionScreen | None = None

        # Pre-loaded documents from Research Questions tab (skip search if set)
        self._preloaded_documents: Optional[List[LiteDocument]] = None
        self._preloaded_pubmed_query: Optional[str] = None
        self._preloaded_search_shortfalls: list[RetrievalShortfall] = []

        self._setup_ui()

        # Nothing else stops a running review at quit: without this, a run
        # mid-download keeps its thread past the end and the app aborts
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._cancel_at_quit)

    def _cancel_at_quit(self) -> None:
        """Cancel a running review and wait for it a bounded time.

        The cancel stops an export download at its next chunk; the wait is
        the one the thread keeper allows its threads at quit.
        """
        worker = self._worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            worker.wait(KEPT_THREAD_EXIT_WAIT_MS)

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        layout = QVBoxLayout(self)
        layout.setSpacing(scaled(8))

        # Question input section
        question_group = QGroupBox("Research Question")
        question_layout = QVBoxLayout(question_group)

        self.question_input = QTextEdit()
        self.question_input.setPlaceholderText(
            "Enter your research question...\n\n"
            "Example: What are the cardiovascular benefits of regular exercise "
            "in adults over 50?"
        )
        self.question_input.setMaximumHeight(scaled(100))
        question_layout.addWidget(self.question_input)

        # Options row
        options_layout = QHBoxLayout()

        options_layout.addWidget(QLabel("Max results:"))
        self.max_results_spin = QSpinBox()
        self.max_results_spin.setRange(10, 500)
        self.max_results_spin.setValue(100)
        self.max_results_spin.setToolTip("Maximum number of PubMed articles to retrieve")
        options_layout.addWidget(self.max_results_spin)

        options_layout.addSpacing(scaled(16))

        options_layout.addWidget(QLabel("Min score:"))
        self.min_score_spin = QSpinBox()
        self.min_score_spin.setRange(1, 5)
        self.min_score_spin.setValue(3)
        self.min_score_spin.setToolTip(
            "Minimum relevance score (1-5) to include in report"
        )
        options_layout.addWidget(self.min_score_spin)

        options_layout.addStretch()

        self.run_btn = QPushButton("Run Review")
        self.run_btn.clicked.connect(self._run_workflow)
        self.run_btn.setToolTip("Start the systematic review workflow")
        options_layout.addWidget(self.run_btn)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self._cancel_workflow)
        self.cancel_btn.setEnabled(False)
        options_layout.addWidget(self.cancel_btn)

        # Benchmark button (only visible when benchmarking is enabled)
        self.benchmark_btn = QPushButton("Run Benchmark")
        self.benchmark_btn.clicked.connect(self._run_benchmark)
        self.benchmark_btn.setToolTip("Compare multiple models on scored documents")
        self.benchmark_btn.setVisible(False)
        self.benchmark_btn.setEnabled(False)
        options_layout.addWidget(self.benchmark_btn)

        # Quality benchmark button (only visible when quality benchmarking is enabled)
        self.quality_benchmark_btn = QPushButton("Quality Benchmark")
        self.quality_benchmark_btn.clicked.connect(self._run_quality_benchmark)
        self.quality_benchmark_btn.setToolTip(
            "Compare multiple models on quality classification"
        )
        self.quality_benchmark_btn.setVisible(False)
        self.quality_benchmark_btn.setEnabled(False)
        options_layout.addWidget(self.quality_benchmark_btn)

        question_layout.addLayout(options_layout)
        layout.addWidget(question_group)

        # Quality filter panel (collapsible)
        self.quality_filter_panel = QualityFilterPanel(config=self.config)
        self.quality_filter_panel.filterChanged.connect(self._on_quality_filter_changed)
        self.quality_filter_panel.transparency_filter_changed.connect(
            self._on_transparency_filter_changed
        )
        layout.addWidget(self.quality_filter_panel)

        # Quality summary widget (shows tier distribution after filtering)
        self.quality_summary = QualitySummaryWidget()
        self.quality_summary.setVisible(False)  # Hidden until filtering complete
        layout.addWidget(self.quality_summary)

        # Progress section
        progress_group = QGroupBox("Progress")
        progress_layout = QVBoxLayout(progress_group)

        # Shown when the question's keywords were searched for want of a usable
        # query from the model (#850). It stays until the next run is set up.
        self.query_notice_label = QLabel()
        self.query_notice_label.setWordWrap(True)
        self.query_notice_label.setStyleSheet(
            get_stylesheet_generator().label_stylesheet(
                color=ThemeColors.WARNING_TEXT, bold=True
            )
        )
        self.query_notice_label.setVisible(False)
        progress_layout.addWidget(self.query_notice_label)

        # Shown when the search proceeded without part of its sources (#247).
        # Unlike the progress label, it stays until the next run.
        self.search_notice_label = QLabel()
        self.search_notice_label.setWordWrap(True)
        self.search_notice_label.setStyleSheet(
            get_stylesheet_generator().label_stylesheet(
                color=ThemeColors.WARNING_TEXT, bold=True
            )
        )
        self.search_notice_label.setVisible(False)
        progress_layout.addWidget(self.search_notice_label)

        # Shown when scoring or citation extraction could not read part of
        # what the search found (#261, #262). Like the search notice, it
        # stays until the next run.
        self.analysis_notice_label = QLabel()
        self.analysis_notice_label.setWordWrap(True)
        self.analysis_notice_label.setStyleSheet(
            get_stylesheet_generator().label_stylesheet(
                color=ThemeColors.WARNING_TEXT, bold=True
            )
        )
        self.analysis_notice_label.setVisible(False)
        progress_layout.addWidget(self.analysis_notice_label)

        # Says how many retracted papers were left out and how many papers'
        # status could not be checked. It stays until the next run.
        self.retraction_notice_label = QLabel()
        self.retraction_notice_label.setWordWrap(True)
        self.retraction_notice_label.setStyleSheet(
            get_stylesheet_generator().label_stylesheet(
                color=ThemeColors.WARNING_TEXT, bold=True
            )
        )
        self.retraction_notice_label.setVisible(False)
        progress_layout.addWidget(self.retraction_notice_label)

        self.progress_label = QLabel("Ready")
        progress_layout.addWidget(self.progress_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        progress_layout.addWidget(self.progress_bar)

        layout.addWidget(progress_group)

        # Add stretch to push content up when no report panel
        layout.addStretch(1)

    def _run_workflow(self) -> None:
        """Start the systematic review workflow."""
        question = self.question_input.toPlainText().strip()
        if not question:
            self.progress_label.setText("Please enter a research question")
            return

        # Store question for audit trail
        self._current_question = question

        # Clear previous audit data
        self._documents_found = []
        self._scored_documents = []
        self._all_scored_documents = []
        self._all_citations = []
        self._citation_extraction_failures = None
        self._quality_assessments = {}
        self.quality_summary.setVisible(False)
        self.query_notice_label.clear()
        self.query_notice_label.setVisible(False)
        self.search_notice_label.clear()
        self.search_notice_label.setVisible(False)
        self._analysis_notices = []
        self.analysis_notice_label.clear()
        self.analysis_notice_label.setVisible(False)
        self._retraction_screen = None
        self.retraction_notice_label.clear()
        self.retraction_notice_label.setVisible(False)

        # Update UI state
        self.run_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.progress_bar.setValue(0)

        # Get quality filter settings
        quality_filter = self.quality_filter_panel.get_filter()

        # Emit workflow started signal for audit trail
        self.workflow_started.emit()

        # Create and start worker (use preloaded documents if available)
        self._worker = WorkflowWorker(
            question=question,
            config=self.config,
            storage=self.storage,
            max_results=self.max_results_spin.value(),
            min_score=self.min_score_spin.value(),
            quality_filter=quality_filter,
            quality_manager=self.quality_manager,
            preloaded_documents=self._preloaded_documents,
            pubmed_query=self._preloaded_pubmed_query,
            preloaded_search_shortfalls=self._preloaded_search_shortfalls,
            retraction_checker=self._retraction_checker(),
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.step_complete.connect(self._on_step_complete)
        self._worker.error.connect(self._on_error)
        self._worker.finished.connect(self._on_finished)
        self._worker.search_incomplete.connect(self._on_search_incomplete)
        self._worker.analysis_incomplete.connect(self._on_analysis_incomplete)
        self._worker.retraction_screened.connect(self._on_retraction_screened)
        self._worker.smart_search_notice.connect(self._on_smart_search_notice)

        # Connect worker audit trail signals to tab signals
        self._worker.query_generated.connect(self.query_generated)
        self._worker.query_generated.connect(self._on_query_generated)
        self._worker.document_scored.connect(self._on_document_scored)
        self._worker.citation_extracted.connect(self.citation_extracted)
        self._worker.citation_extraction_recorded.connect(
            self._on_citation_extraction_recorded
        )
        self._worker.quality_assessed.connect(self.quality_assessed)

        # Clear preloaded documents after starting (only used once)
        self.clear_preloaded_documents()

        self._worker.start()

    def _retraction_checker(self) -> RetractionChecker | UnbuiltChecker:
        """A checker for one run, so a failed export refresh is tried again next run.

        The review is the one GUI path that may download the export; its
        Cancel stops the download. Building does no I/O (a session and the
        configured paths), so it runs here on the GUI thread.

        Returns:
            The checker over this tab's storage and data directory; one that
            could not be built is a stand-in whose every check fails, so the
            run goes on with every document unchecked.
        """
        try:
            return build_retraction_checker(self.config, self.storage, refresh_export=True)
        except Exception as e:
            # the type only: provider text never reaches the reader or the log
            logger.warning("Retraction checker not built (%s); every document unchecked", type(e).__name__)
            return UnbuiltChecker()

    def _cancel_workflow(self) -> None:
        """Cancel the running workflow."""
        if self._worker:
            self._worker.cancel()
            self.progress_label.setText("Cancelling...")
        if self._quality_worker:
            self._quality_worker.cancel()

    def _on_quality_filter_changed(self, filter_settings: QualityFilter) -> None:
        """
        Handle quality filter settings change.

        This is called when user modifies filter settings in the panel.
        Settings are applied when the workflow runs.

        Args:
            filter_settings: New quality filter settings
        """
        logger.debug(f"Quality filter changed: {filter_settings}")
        # Settings will be used when workflow runs - no immediate action needed

    def _on_progress(self, step: str, current: int, total: int) -> None:
        """Handle progress updates from worker."""
        step_names = {
            "search": "Searching PubMed",
            "smart_search": "Too few relevant documents; running alternative searches",
            "quality_filter": "Assessing quality",
            "scoring": "Scoring documents",
            "full_text": "Fetching full texts",
            "citations": "Extracting citations",
            "report": "Generating report",
        }
        name = step_names.get(step, step)
        self.progress_label.setText(f"{name}: {current}/{total}")

        if total > 0:
            self.progress_bar.setValue(int(current / total * 100))

    def _on_step_complete(self, step: str, result: Any) -> None:
        """Handle step completion from worker."""
        if step == "search":
            docs: List[LiteDocument] = result
            self._documents_found = docs
            self.progress_label.setText(f"Found {len(docs)} documents")
            # Quality filtering happens after search in the workflow worker
            # Results are stored for later display

            # Start transparency analysis in background (before filtering/scoring)
            self.start_transparency_analysis(docs)

            # Emit documents found signal for audit trail
            self.documents_found.emit(docs)
        elif step == "smart_search":
            # What alternative queries found, analysed and shown like the search's
            more: List[LiteDocument] = result
            self._documents_found = [*self._documents_found, *more]
            self.progress_label.setText(
                f"Alternative searches found {len(more)} more "
                f"document{'s' if len(more) != 1 else ''}"
            )
            self.start_transparency_analysis(more)
            self.documents_found.emit(more)
        elif step == "quality_filter":
            # Handle quality filtering results
            filtered_docs, assessments = result
            self._store_quality_assessments(assessments)
            self.progress_label.setText(
                f"Quality filter: {len(filtered_docs)}/{len(assessments)} passed"
            )
            # Show quality summary
            self._show_quality_summary(assessments)
        elif step == "scoring":
            scored: List[ScoredDocument] = result
            self._scored_documents = scored
            self.progress_label.setText(f"Scored {len(scored)} relevant documents")

            # Show benchmark button if benchmarking is enabled and we have documents
            if self.config.benchmark.enabled and scored:
                model_count = len(self.config.benchmark.get_enabled_models())
                self.benchmark_btn.setText(f"Run Benchmark ({model_count} models)")
                self.benchmark_btn.setVisible(True)
                self.benchmark_btn.setEnabled(True)

            # Show quality benchmark button if quality benchmarking is enabled
            if self.config.benchmark.quality_enabled and scored:
                model_count = len(self.config.benchmark.get_enabled_models())
                self.quality_benchmark_btn.setText(
                    f"Quality Benchmark ({model_count} models)"
                )
                self.quality_benchmark_btn.setVisible(True)
                self.quality_benchmark_btn.setEnabled(True)
        elif step == "citations":
            citations: List[Citation] = result
            self._all_citations = citations
            self.progress_label.setText(f"Extracted {len(citations)} citations")

    def _on_document_scored(self, scored_doc: ScoredDocument) -> None:
        """Keep the whole scoring record, and pass the document on.

        ``step_complete("scoring", ...)`` carries only the documents that met
        the threshold, so this is the only signal that brings this tab a
        document the model could not score (#302).

        Args:
            scored_doc: Any scoring result, including a failure carried as a
                negative score.
        """
        self._all_scored_documents.append(scored_doc)
        self.document_scored.emit(scored_doc)

    def _on_citation_extraction_recorded(self, failures: list[ExtractionFailure]) -> None:
        """Keep which relevant documents' citations could not be extracted.

        Args:
            failures: Every such document, and why -- possibly none. Sent
                only once extraction has run to the end.
        """
        self._citation_extraction_failures = list(failures)

    def _on_query_generated(self, query: str, question: str) -> None:
        """Say when the question's keywords stood in for the model's query.

        Args:
            query: The query the search ran.
            question: The research question.
        """
        notice = keyword_search_notice(question, query)
        if notice:
            self.query_notice_label.setText(notice)
            self.query_notice_label.setVisible(True)

    def _on_search_incomplete(self, missing: str) -> None:
        """Tell the user the review is proceeding on an incomplete search.

        Args:
            missing: What the search is missing: every shortfall's clause,
                joined with "; ".
        """
        self.search_notice_label.setText(
            f"Incomplete search: {missing}. The review continues on the records "
            "that were retrieved."
        )
        self.search_notice_label.setVisible(True)

    def _on_smart_search_notice(self, notice: str) -> None:
        """Say why no alternative search ran.

        Args:
            notice: Why, as the reader's sentence.
        """
        shown = self.search_notice_label.text()
        self.search_notice_label.setText(f"{shown}\n{notice}" if shown else notice)
        self.search_notice_label.setVisible(True)

    def _on_retraction_screened(self, screen: RetractionScreen) -> None:
        """Keep the run's screen and say what it left out or could not check.

        Args:
            screen: The run's retraction screen.
        """
        self._retraction_screen = screen
        self.retraction_screened.emit(screen)
        clause = run_summary_clause(screen)
        if clause is None:
            return
        self.retraction_notice_label.setText(retraction_check_line(clause))
        self.retraction_notice_label.setVisible(True)

    def _on_analysis_incomplete(self, missing: str) -> None:
        """Tell the user the review could not read part of what it found.

        Scoring and citation extraction each report their own loss, so the
        clauses accumulate: a second notice that replaced the first would
        hide what the first said (#261, #262).

        Args:
            missing: What one stage could not read, as its clause.
        """
        self._analysis_notices.append(missing)
        self.analysis_notice_label.setText(
            f"Incomplete analysis: {'; '.join(self._analysis_notices)}. The review "
            "continues on the documents that were analysed."
        )
        self.analysis_notice_label.setVisible(True)

    def _on_error(self, step: str, message: str) -> None:
        """Handle workflow errors.

        A step that ends the review gets a dialog: its message says what
        failed and what to do next, which a progress label is too small to
        hold, so the label shows only its first line. Any other error shows
        in full.

        Args:
            step: The workflow step that failed.
            message: What went wrong; may be empty or span several lines.
        """
        self._reset_ui()
        title = _ERROR_DIALOG_TITLES.get(step)
        if title:
            first_line = message.partition("\n")[0]
            self.progress_label.setText(f"Error in {step}: {first_line}")
            text, heading, quoted = message.partition(CUT_ANSWER_QUOTE_HEADING)
            if not heading:
                QMessageBox.warning(self, title, message)
                return
            # a still-cut answer's quote can run to tens of thousands of words (#831)
            box = QMessageBox(QMessageBox.Icon.Warning, title, text.rstrip(), parent=self)
            box.setDetailedText(heading + quoted)
            box.exec()
        else:
            self.progress_label.setText(f"Error in {step}: {message}")

    def _on_finished(self, report: str, metadata: Optional[ReportMetadata] = None) -> None:
        """
        Handle workflow completion.

        Args:
            report: Generated report text
            metadata: Report metadata for reproducibility
        """
        self.progress_label.setText("Complete - Report generated")
        self.progress_bar.setValue(100)
        self._reset_ui()

        # Store metadata for potential benchmark use
        self._report_metadata = metadata

        # Emit workflow finished signal for audit trail
        self.workflow_finished.emit()

        # Build quality filter settings dict for the signal
        quality_filter = self.quality_filter_panel.get_filter()
        quality_filter_settings = {
            **quality_filter.to_report_settings(),
            "use_metadata_only": quality_filter.use_metadata_only,
            "use_llm_classification": quality_filter.use_llm_classification,
            "use_detailed_assessment": quality_filter.use_detailed_assessment,
        }

        # Emit signal with all report data for the Report tab
        self.report_generated.emit(
            report,
            self._current_question,
            self._all_citations,
            self._documents_found,
            self._all_scored_documents,
            self._quality_assessments,
            quality_filter_settings,
            metadata,
            # None for a run that never finished extraction: "not recorded",
            # never "none failed"
            (
                None
                if self._citation_extraction_failures is None
                else list(self._citation_extraction_failures)
            ),
            (
                None
                if self._retraction_screen is None
                else RetractionScreen.from_snapshot(self._retraction_screen.to_snapshot())
            ),
        )

    def _reset_ui(self) -> None:
        """Reset UI to ready state."""
        self.run_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        # Defer worker cleanup to allow thread to fully exit
        # This prevents "QThread destroyed while running" errors
        # when the finished signal is emitted from within run()
        QTimer.singleShot(100, self._cleanup_workers)

    def _cleanup_workers(self) -> None:
        """Clean up worker references after threads have exited."""
        if self._worker is not None:
            if self._worker.isRunning():
                self._worker.wait(2000)  # Wait up to 2 seconds
            self._worker = None
        if self._quality_worker is not None:
            if self._quality_worker.isRunning():
                self._quality_worker.wait(2000)
            self._quality_worker = None

    def _store_quality_assessments(
        self,
        assessments: List[QualityAssessment],
    ) -> None:
        """
        Store quality assessments by document ID for later access.

        Args:
            assessments: List of quality assessments
        """
        for assessment in assessments:
            if hasattr(assessment, 'document_id') and assessment.document_id:
                self._quality_assessments[assessment.document_id] = assessment

    def _show_quality_summary(self, assessments: List[QualityAssessment]) -> None:
        """
        Display quality assessment summary.

        Args:
            assessments: List of quality assessments to summarize
        """
        if not assessments:
            self.quality_summary.setVisible(False)
            return

        summary = self.quality_manager.get_assessment_summary(assessments)
        self.quality_summary.update_summary(summary)
        self.quality_summary.setVisible(True)

    def get_quality_assessment(self, doc_id: str) -> Optional[QualityAssessment]:
        """
        Get quality assessment for a document.

        Args:
            doc_id: Document ID

        Returns:
            QualityAssessment if found, None otherwise
        """
        return self._quality_assessments.get(doc_id)

    def set_preloaded_documents(
        self,
        documents: List[LiteDocument],
        pubmed_query: Optional[str] = None,
        search_shortfalls: list[RetrievalShortfall] | None = None,
    ) -> None:
        """
        Set preloaded documents to use instead of running a PubMed search.

        Call this before triggering the workflow to skip the search step.
        The preloaded documents will be cleared after the workflow runs.

        Args:
            documents: Documents to score (already retrieved)
            pubmed_query: Optional PubMed query string for metadata
            search_shortfalls: What the search that found them is missing
                (#247); carried into the review's report
        """
        self._preloaded_documents = documents
        self._preloaded_pubmed_query = pubmed_query
        self._preloaded_search_shortfalls = list(search_shortfalls or [])
        # Left by an earlier review; the run says it again of its own query
        self.query_notice_label.clear()
        self.query_notice_label.setVisible(False)
        doc_count = len(documents)
        self.progress_label.setText(
            f"{doc_count} documents ready to score. Click 'Run Review' to continue."
        )
        if self._preloaded_search_shortfalls:
            self._on_search_incomplete(describe_search_shortfalls(self._preloaded_search_shortfalls))
        else:
            # A warning left by an earlier review is not about these documents.
            self.search_notice_label.clear()
            self.search_notice_label.setVisible(False)

    def clear_preloaded_documents(self) -> None:
        """Clear any preloaded documents."""
        self._preloaded_documents = None
        self._preloaded_pubmed_query = None
        self._preloaded_search_shortfalls = []

    def _run_benchmark(self) -> None:
        """Open benchmark confirmation dialog and run benchmark if confirmed."""
        if not self._current_question:
            self.progress_label.setText("No research question set for benchmarking")
            return

        # Get ALL documents for this question from storage (not just current run)
        all_doc_ids = self.storage.get_scored_document_ids_for_question(
            self._current_question
        )
        if not all_doc_ids:
            self.progress_label.setText("No scored documents available for benchmarking")
            return

        # Fetch the actual documents
        documents = self.storage.get_documents(list(all_doc_ids))
        if not documents:
            self.progress_label.setText("Could not retrieve documents for benchmarking")
            return

        # Show confirmation dialog
        dialog = BenchmarkConfirmDialog(
            config=self.config,
            documents=documents,
            question=self._current_question,
            storage=self.storage,
            parent=self,
        )

        if dialog.exec() != QDialog.Accepted:
            return

        # Get selected models and documents
        selected_models = dialog.get_selected_models()
        benchmark_documents = dialog.get_documents_to_benchmark()

        if not selected_models:
            self.progress_label.setText("No models selected for benchmarking")
            return

        if not benchmark_documents:
            self.progress_label.setText("No documents selected for benchmarking")
            return

        # Disable benchmark button during run
        self.benchmark_btn.setEnabled(False)

        # Calculate total operations for progress
        total_ops = len(selected_models) * len(benchmark_documents)

        # Show progress dialog
        self._benchmark_progress_dialog = BenchmarkProgressDialog(
            total_operations=total_ops,
            parent=self,
        )
        self._benchmark_progress_dialog.cancelled.connect(self._cancel_benchmark)

        # Create and start worker
        # Pass existing scored documents so we can reuse scores from the initial scoring
        self._benchmark_worker = BenchmarkWorker(
            config=self.config,
            storage=self.storage,
            question=self._current_question,
            documents=benchmark_documents,
            models=selected_models,
            existing_scores=self._scored_documents,
        )
        self._benchmark_worker.progress.connect(self._on_benchmark_progress)
        self._benchmark_worker.finished.connect(self._on_benchmark_finished)
        self._benchmark_worker.error.connect(self._on_benchmark_error)
        self._benchmark_worker.cancelled.connect(self._on_benchmark_cancelled)
        self._benchmark_worker.start()

        # Show the progress dialog
        self._benchmark_progress_dialog.show()

    def _cancel_benchmark(self) -> None:
        """Ask the running benchmark to stop; the UI stays busy until it has.

        Benchmark stays disabled until the worker says what became of the
        run: re-enabled here, a second benchmark could start on top of the
        first, overwriting ``_benchmark_worker`` while that thread was still
        live and still spending (#324).
        """
        if self._benchmark_worker:
            self._benchmark_worker.cancel()
            self.progress_label.setText("Cancelling benchmark...")

    def _on_benchmark_cancelled(self, result: object, error: str) -> None:
        """Report what a cancelled benchmark evaluated before it stopped.

        Args:
            result: The partial result, or None when the run stopped before
                one could be computed.
            error: The error that also ended the run, or "".
        """
        if self._benchmark_progress_dialog:
            self._benchmark_progress_dialog.close()

        self.benchmark_btn.setEnabled(True)

        cancellation = (
            result.cancellation if isinstance(result, BenchmarkResult) else None
        )
        if cancellation is not None:
            self.progress_label.setText(
                benchmark_cancelled_text(cancellation, error)
            )
            # What it did evaluate is real, and is shown rather than dropped
            # -- but only if it evaluated something: a cancel that landed
            # before the first evaluation would otherwise replace a complete
            # comparison on screen with an empty one, and the reader would be
            # switched to it (#329 review)
            if cancellation.evaluations_made:
                self.benchmark_completed.emit(result)
        else:
            self.progress_label.setText(
                "Benchmark cancelled." + also_failed_text(error)
            )
        logger.info("Benchmark cancelled")

        QTimer.singleShot(100, self._cleanup_benchmark_worker)

    def _on_benchmark_progress(self, current: int, total: int, message: str) -> None:
        """Handle benchmark progress updates."""
        if self._benchmark_progress_dialog:
            self._benchmark_progress_dialog.update_progress(current, total, message)

    def _on_benchmark_finished(self, result: object) -> None:
        """Handle benchmark completion."""
        if self._benchmark_progress_dialog:
            self._benchmark_progress_dialog.close()

        self.benchmark_btn.setEnabled(True)

        # Log summary
        if hasattr(result, 'total_cost_usd'):
            cost = result.total_cost_usd
            # A model that could not answer is named, not hidden behind
            # "complete" (#306)
            failures = (
                failed_scorings_sentence(result)
                if isinstance(result, BenchmarkResult)
                else None
            )
            self.progress_label.setText(
                f"Benchmark complete - Total cost: ${cost:.4f}"
                + (f" - {failures}" if failures else "")
            )
            logger.info(f"Benchmark completed: {result}")

            # Emit signal to show results in a tab (handled by main window)
            self.benchmark_completed.emit(result)
        else:
            self.progress_label.setText("Benchmark complete")

        # Clean up worker
        QTimer.singleShot(100, self._cleanup_benchmark_worker)

    def _on_benchmark_error(self, error_message: str) -> None:
        """Handle benchmark error."""
        if self._benchmark_progress_dialog:
            self._benchmark_progress_dialog.close()

        self.progress_label.setText(f"Benchmark error: {error_message}")
        self.benchmark_btn.setEnabled(True)
        logger.error(f"Benchmark error: {error_message}")

        # Clean up worker
        QTimer.singleShot(100, self._cleanup_benchmark_worker)

    def _cleanup_benchmark_worker(self) -> None:
        """Clean up benchmark worker after completion."""
        if self._benchmark_worker is not None:
            if self._benchmark_worker.isRunning():
                self._benchmark_worker.wait(2000)
            self._benchmark_worker = None
        self._benchmark_progress_dialog = None

    def _run_quality_benchmark(self) -> None:
        """Open quality benchmark confirmation dialog and run if confirmed."""
        if not self._current_question:
            self.progress_label.setText("No research question set for benchmarking")
            return

        # Get ALL documents for this question from storage
        all_doc_ids = self.storage.get_scored_document_ids_for_question(
            self._current_question
        )
        if not all_doc_ids:
            self.progress_label.setText("No scored documents available for benchmarking")
            return

        # Fetch the actual documents
        documents = self.storage.get_documents(list(all_doc_ids))
        if not documents:
            self.progress_label.setText("Could not retrieve documents for benchmarking")
            return

        # Show confirmation dialog
        dialog = QualityBenchmarkConfirmDialog(
            config=self.config,
            documents=documents,
            question=self._current_question,
            storage=self.storage,
            parent=self,
        )

        if dialog.exec() != QDialog.Accepted:
            return

        # Get selected models and documents
        selected_models = dialog.get_selected_models()
        benchmark_documents = dialog.get_documents_to_benchmark()
        task_type = dialog.get_task_type()
        reuse_cross_run = dialog.get_reuse_cross_run()

        if not selected_models:
            self.progress_label.setText("No models selected for benchmarking")
            return

        if not benchmark_documents:
            self.progress_label.setText("No documents selected for benchmarking")
            return

        # Disable quality benchmark button during run
        self.quality_benchmark_btn.setEnabled(False)

        # Calculate total operations for progress
        total_ops = len(selected_models) * len(benchmark_documents)

        # Show progress dialog
        self._quality_benchmark_progress_dialog = QualityBenchmarkProgressDialog(
            total_operations=total_ops,
            task_type=task_type,
            parent=self,
        )
        self._quality_benchmark_progress_dialog.cancelled.connect(
            self._cancel_quality_benchmark
        )

        # Create and start worker with any existing assessments from quality filter
        self._quality_benchmark_worker = QualityBenchmarkWorker(
            config=self.config,
            storage=self.storage,
            question=self._current_question,
            documents=benchmark_documents,
            models=selected_models,
            task_type=task_type,
            existing_assessments=self._quality_assessments,
            reuse_cross_run=reuse_cross_run,
        )
        self._quality_benchmark_worker.progress.connect(
            self._on_quality_benchmark_progress
        )
        self._quality_benchmark_worker.finished.connect(
            self._on_quality_benchmark_finished
        )
        self._quality_benchmark_worker.error.connect(
            self._on_quality_benchmark_error
        )
        self._quality_benchmark_worker.cancelled.connect(
            self._on_quality_benchmark_cancelled
        )
        self._quality_benchmark_worker.start()

        # Show the progress dialog
        self._quality_benchmark_progress_dialog.show()

    def _cancel_quality_benchmark(self) -> None:
        """Ask the running quality benchmark to stop; the UI stays busy until it has.

        Quality Benchmark stays disabled until the worker says what became
        of the run; see :meth:`_cancel_benchmark` (#324).
        """
        if self._quality_benchmark_worker:
            self._quality_benchmark_worker.cancel()
            self.progress_label.setText("Cancelling quality benchmark...")

    def _on_quality_benchmark_cancelled(self, result: object, error: str) -> None:
        """Report what a cancelled quality benchmark evaluated before stopping.

        Args:
            result: The partial result, or None when the run stopped before
                one could be computed.
            error: The error that also ended the run, or "".
        """
        if self._quality_benchmark_progress_dialog:
            self._quality_benchmark_progress_dialog.close()

        self.quality_benchmark_btn.setEnabled(True)

        cancellation = (
            result.cancellation
            if isinstance(result, QualityBenchmarkResult)
            else None
        )
        if cancellation is not None:
            # Named "Quality benchmark", because both runs write into this
            # one label: "Benchmark cancelled" here named the other one
            self.progress_label.setText(
                benchmark_cancelled_text(
                    cancellation, error, subject="Quality benchmark"
                )
            )
            # What it did evaluate is real, and is shown rather than dropped
            # -- but only if it evaluated something (#329 review)
            if cancellation.evaluations_made:
                self.quality_benchmark_completed.emit(result)
        else:
            self.progress_label.setText(
                "Quality benchmark cancelled." + also_failed_text(error)
            )
        logger.info("Quality benchmark cancelled")

        QTimer.singleShot(100, self._cleanup_quality_benchmark_worker)

    def _on_quality_benchmark_progress(
        self, current: int, total: int, message: str
    ) -> None:
        """Handle quality benchmark progress updates."""
        if self._quality_benchmark_progress_dialog:
            self._quality_benchmark_progress_dialog.update_progress(
                current, total, message
            )

    def _on_quality_benchmark_finished(self, result: object) -> None:
        """Handle quality benchmark completion."""
        if self._quality_benchmark_progress_dialog:
            self._quality_benchmark_progress_dialog.close()

        self.quality_benchmark_btn.setEnabled(True)

        # Log summary
        if isinstance(result, QualityBenchmarkResult):
            self.progress_label.setText(quality_benchmark_finished_text(result))
            logger.info(f"Quality benchmark completed: {result}")

            # Emit signal to show results (handled by main window)
            self.quality_benchmark_completed.emit(result)
        else:
            self.progress_label.setText("Quality benchmark complete")

        # Clean up worker
        QTimer.singleShot(100, self._cleanup_quality_benchmark_worker)

    def _on_quality_benchmark_error(self, error_message: str) -> None:
        """Handle quality benchmark error."""
        if self._quality_benchmark_progress_dialog:
            self._quality_benchmark_progress_dialog.close()

        self.progress_label.setText(f"Quality benchmark error: {error_message}")
        self.quality_benchmark_btn.setEnabled(True)
        logger.error(f"Quality benchmark error: {error_message}")

        # Clean up worker
        QTimer.singleShot(100, self._cleanup_quality_benchmark_worker)

    def _cleanup_quality_benchmark_worker(self) -> None:
        """Clean up quality benchmark worker after completion."""
        if self._quality_benchmark_worker is not None:
            if self._quality_benchmark_worker.isRunning():
                self._quality_benchmark_worker.wait(2000)
            self._quality_benchmark_worker = None
        self._quality_benchmark_progress_dialog = None

    # === Transparency Integration Methods ===

    def _on_transparency_filter_changed(self, enabled: bool) -> None:
        """
        Handle transparency filter toggle from quality filter panel.

        Args:
            enabled: Whether transparency filtering is enabled
        """
        # Update quality manager settings
        settings = self.quality_filter_panel.get_transparency_settings()
        self.quality_manager.update_transparency_settings(settings)
        self._transparency_manager.update_settings(settings)
        logger.debug(f"Transparency filtering {'enabled' if enabled else 'disabled'}")

    def reanalyse_transparency(
        self, document_id: str, pmid: str | None, doi: str | None
    ) -> bool:
        """Re-run a document's transparency analysis now that its PDF is held.

        The outcome arrives through ``transparency_outcome_ready`` as any
        analysis's does (#480, stage 2).

        Args:
            document_id: Internal document ID.
            pmid: PubMed ID.
            doi: The DOI the rescued PDF is saved under.

        Returns:
            Whether an analysis was actually queued.
        """
        return self._transparency_manager.reanalyse(document_id, pmid=pmid, doi=doi)

    def _on_transparency_result(
        self,
        doc_id: str,
        result: TransparencyResult,
    ) -> None:
        """
        Handle transparency analysis result from background thread.

        Args:
            doc_id: Document ID that was analyzed
            result: Transparency analysis result
        """
        # Forward to audit trail via signal
        self.transparency_outcome_ready.emit(doc_id, result)

        # If we have quality assessment for this doc, apply tier adjustment
        if doc_id in self._quality_assessments:
            assessment = self._quality_assessments[doc_id]
            adjusted = self.quality_manager.get_adjusted_quality(
                assessment, result
            )
            self._quality_assessments[doc_id] = adjusted

        logger.debug(
            f"Transparency result for {doc_id}: {result.risk_level.value}"
        )

    def _on_transparency_failed(
        self,
        doc_id: str,
        failure: TransparencyAnalysisFailure,
    ) -> None:
        """Handle a document left without a transparency assessment.

        The failure travels to the audit trail as a value, which turns it
        into the sentence the reader sees. Nothing listened to this signal
        before, so a throttled PubMed produced a review in which studies
        quietly had no assessment (#249, #361).

        Args:
            doc_id: Document ID whose analysis did not produce a finding
            failure: Why it has none, classified
        """
        logger.debug(
            f"Transparency not assessed for {doc_id}: {failure.kind.value}"
        )
        self.transparency_outcome_ready.emit(doc_id, failure)

    def start_transparency_analysis(
        self,
        documents: List[LiteDocument],
    ) -> None:
        """
        Start background transparency analysis for documents.

        Call this after documents are retrieved to begin analysis
        in background. What becomes of each analysis is emitted via
        transparency_outcome_ready, whether it produced a finding or not.

        Args:
            documents: Documents to analyze
        """
        if not self.config.transparency.enabled:
            logger.debug("Transparency analysis disabled, skipping")
            return

        # An uploaded full text is read rather than one looked for. A stored
        # result is still served as it is, even one made before the upload (#625)
        uploads = self.storage.get_uploaded_full_texts([doc.id for doc in documents])
        for doc in documents:
            upload = uploads.get(doc.id)
            self._transparency_manager.analyze_document(
                document_id=doc.id,
                pmid=doc.pmid,
                doi=doc.doi,
                full_text=upload.text if upload is not None else None,
            )

    def get_transparency_result(
        self,
        doc_id: str,
    ) -> Optional[TransparencyResult]:
        """
        Get the stored transparency finding for a document, if it is one.

        Args:
            doc_id: Document ID

        Returns:
            The stored assessment when it is current -- this build's
            analyser, or a newer one, produced it; ``None`` when there is
            none, when the stored row is one an earlier analyser wrote, or
            when it could not be decoded. The caller cannot tell a retracted
            finding from a current one, so the gate is here rather than left
            to each of them (#360).
        """
        stored = self.storage.get_transparency_result(doc_id)
        # A row this build could not decode is no finding either (#374)
        if not isinstance(stored, TransparencyResult) or not stored.is_current:
            return None
        return stored
