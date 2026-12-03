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
Background worker threads for BMLibrarian Lite GUI.

Provides QThread-based workers for long-running operations:
- AnswerWorker: Generate answers using the interrogation agent
- PDFDiscoveryWorker: Discover and download PDFs from multiple sources
- FulltextDiscoveryWorker: Discover full-text via Europe PMC XML or PDF
- OpenAthensAuthWorker: Handle OpenAthens institutional authentication
- QualityFilterWorker: Filter documents by quality criteria
- IncrementalSearchWorker: Search for new documents incrementally
- ReclassifyWorker: Re-run study design classification
- RescoreWorker: Re-run relevance scoring
- TransparencyReanalysisWorker: Re-analyse a question's pending transparency
- FullTextRetryWorker: Read a reviewed question's unread full texts, and write its report again
- MoreEvidenceWorker: Take a reviewed question further (Find More Evidence), and write its report again
- RetractionCheckWorker: Check one paper's retraction status
- RetractionRecheckWorker: Check a reopened question's papers again

These workers allow the main GUI thread to remain responsive while
background operations execute.

Every worker here mixes in :class:`SingleOutcome`: a run ends with exactly one
terminal signal, whatever happens to it (#320, #326). A worker that can be
cancelled has a ``cancelled`` signal, because a cancel that emitted nothing
left its caller waiting for a signal that never came.
"""

import logging
import sqlite3
import webbrowser
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TYPE_CHECKING

from PySide6.QtCore import QThread, Signal, SignalInstance
from PySide6.QtWidgets import QWidget

from ..analysis_failures import advice_for_causes, failure_cause_text, redact_secrets
from ..constants import CUT_ANSWER_QUOTE_HEADING
from ..data_models import (
    EvaluationErrorCode,
    LookupRecord,
    PassFailure,
    PassOutcome,
    TransparencyAnalysisFailure,
)
from .. import elsevier_api
from ..elsevier_api import ElsevierCredentials
from ..identifiers import no_usable_identifier_text
from ..pdf_discovery import PDFDiscoverer, DiscoveryResult
from ..pdf_library_check import set_aside_download_note
from ..pdf_utils import generate_pdf_path
from ..fulltext_discovery import FulltextDiscoverer, FulltextResult, FulltextSourceType
from ..exceptions import RefusedResponseError, TruncatedResponseError
from ..utils import classify_analysis_exception, classify_llm_exception
from ..retraction_screen import (
    RetractionScreen,
    label_screen,
    screen_documents,
    screen_with_fallback,
    unchecked_check,
)
from ..retraction_text import SCREEN_NOT_SAVED, run_summary_clause

if TYPE_CHECKING:
    from ..config import LiteConfig
    from ..data_models import LiteDocument, RetrievalShortfall
    from ..quality.data_models import QualityFilter, QualityAssessment
    from ..quality.quality_manager import QualityManager
    from ..storage import LiteStorage

logger = logging.getLogger(__name__)


def answer_failure_message(exc: BaseException) -> str:
    """The reader's text for a failed answer, redacted, with advice for a cut or declined one.

    The advice follows the cause, so a cut answer whose retry failed gets
    that failure's advice, not a cut's (#842).

    Args:
        exc: What asking for the answer raised.

    Returns:
        The error's text; for a cut or declined answer, advice after its own
        sentences and before the model's quoted words (#831).
    """
    message = redact_secrets(str(exc))
    if not isinstance(exc, (TruncatedResponseError, RefusedResponseError)):
        return message
    head, heading, quoted = message.partition(CUT_ANSWER_QUOTE_HEADING)
    advice = advice_for_causes([classify_llm_exception(exc)])
    return f"{head.rstrip()} {advice}\n\n{heading}{quoted}" if heading else f"{message}. {advice}"

class SingleOutcome:
    """Ends a run with exactly one terminal signal, whatever happens.

    A worker that mixes this in ends a run with exactly one terminal signal
    -- ``finished``, ``error``, ``cancelled``, or whatever else stands for a
    run being over -- and the tab that started it returns to ready only when
    one arrives. Every worker in this module relies on it, as do the two
    benchmark workers the Systematic Review tab drives (#324). A run that
    emitted none left the tab waiting for a signal that never came -- stuck
    on "Cancelling...", its actions disabled until the tab was rebuilt
    (#320, #326). Stating that contract in a docstring was not enough to
    hold it: an import that failed inside the body, or anything else raised
    outside the paths the body anticipates, still ended the thread in
    silence.

    "Whatever happens" includes what ``except Exception`` does not catch: a
    ``BaseException`` used to walk out of the thread with nothing emitted.
    :meth:`_run_once` ends the run first and then lets it carry on unwinding.

    A worker therefore emits its terminal signals through :meth:`_end`, and
    runs its body inside :meth:`_run_once`, which reports whatever escaped.
    """

    _ended: bool = False

    def _end(self, signal: SignalInstance, *args: Any) -> None:
        """Emit the one signal that ends this run.

        Args:
            signal: The terminal signal to emit.
            *args: Its arguments.

        Later calls do nothing, so a failure raised while reporting a
        result cannot report the same run twice.
        """
        if self._ended:
            return
        self._ended = True
        signal.emit(*args)

    def _run_once(self, body: Callable[[], None], fallback: Callable[[str], None]) -> None:
        """Run a worker's body, and report whatever it failed to report.

        Args:
            body: The run itself, which ends by calling :meth:`_end`.
            fallback: Called with the error text when the body raised
                without ending the run; it must end the run.
        """
        self._ended = False
        try:
            body()
        except Exception as e:
            logger.exception(f"{type(self).__name__} ended unexpectedly")
            if not self._ended:
                fallback(redact_secrets(str(e)))
        except BaseException as e:
            # A SystemExit or the like: end the run so the tab is not left
            # waiting, then let it carry on unwinding the thread
            logger.exception(f"{type(self).__name__} was stopped")
            if not self._ended:
                fallback(redact_secrets(str(e)))
            raise


class RetractionCheckWorker(SingleOutcome, QThread):
    """Checks one paper's retraction status off the GUI thread.

    Signals:
        checked: Emitted with the document id and its ``PaperCheck``. A check
            that fails is an unchecked ``PaperCheck``, never an error: the
            reader sees the unchecked line, not a dialog.

    ``checked`` ends every run. This worker cannot be cancelled; the tab
    ignores a result for a document it no longer shows.
    """

    checked = Signal(str, object)  # doc_id, PaperCheck

    def __init__(
        self, checker: Any, document: 'LiteDocument', parent: QWidget | None = None
    ) -> None:
        """Keep the checker and the paper.

        Args:
            checker: A ``RetractionChecker`` built for this one use.
            document: The paper to check.
            parent: The tab the worker belongs to.
        """
        super().__init__(parent)
        self.checker = checker
        self.document = document

    def run(self) -> None:
        """Check the paper and emit ``checked``, whatever happens."""
        self._run_once(self._check, lambda _error: self._end(self.checked, self.document.id, unchecked_check()))

    def _check(self) -> None:
        """Screen the one document (never raises) and end the run."""
        screen = screen_with_fallback(self.checker, [self.document])
        self._end(self.checked, self.document.id, screen.checks.get(self.document.id) or unchecked_check())


def leave_out_retracted(
    checker: Any,
    documents: list["LiteDocument"],
    should_cancel: Callable[[], bool],
    said: SignalInstance,
) -> list["LiteDocument"]:
    """Leave a pass's retracted papers out before it starts, and say so.

    A pass over a question's documents would otherwise let papers the review
    left out back into scoring, classification or a benchmark. A check that
    fails leaves every paper in but those whose own PubMed label retracts
    them, the rest unchecked, and the clause says so.

    Args:
        checker: The pass's retraction checker; ``None`` screens nothing
            (a caller whose documents are already screened).
        documents: The pass's documents.
        should_cancel: Passed to the checker.
        said: Emitted with the screen's ``run_summary_clause`` (or "" when
            there is nothing to say) and the left-out papers' titles; not
            emitted without a checker.

    Returns:
        The documents to work on, in order.
    """
    if checker is None:
        return documents
    screen = screen_with_fallback(checker, documents, should_cancel)
    said.emit(run_summary_clause(screen) or "", [doc.title for doc in screen.excluded])
    return list(screen.kept)


class RetractionRecheckWorker(SingleOutcome, QThread):
    """Checks a saved run's papers again (*Check again*), off the GUI thread.

    The run is a reopened question's checkpoint, or a loaded report file
    (its id then starts with ``file:``).

    Signals:
        rechecked: Emitted with the checkpoint id and the ``RetractionScreen``.
            A check that fails is a failed screen (every paper unchecked but
            those the record's own label retracts), never an error: the
            run's record is then left as it was.
        cancelled: Emitted with the checkpoint id and a failed screen when a
            cancel (at quit) stopped the run; nothing is to be saved, but the
            screen keeps what the record's own label retracts (#675).

    Exactly one of ``rechecked`` and ``cancelled`` ends a run.
    """

    rechecked = Signal(str, object)  # checkpoint_id, RetractionScreen
    cancelled = Signal(str, object)  # checkpoint_id, the label's failed RetractionScreen

    def __init__(
        self,
        checker: Any,
        documents: list["LiteDocument"],
        checkpoint_id: str,
        parent: QWidget | None = None,
    ) -> None:
        """Keep the checker, the papers and the run they belong to.

        Args:
            checker: A ``RetractionChecker`` built for this one use.
            documents: The run's papers: every document linked to the
                question, or the papers a report file holds.
            checkpoint_id: The run whose snapshot the result updates (a
                checkpoint id, or ``file:`` and the report's path).
            parent: The tab the worker belongs to.
        """
        super().__init__(parent)
        self.checker = checker
        self.documents = documents
        self.checkpoint_id = checkpoint_id
        self._cancelled = False

    def run(self) -> None:
        """Check every paper, asking again, and end the run."""
        self._run_once(self._check, lambda _error: self._end(self.rechecked, self.checkpoint_id, self._failed()))

    def _failed(self) -> RetractionScreen:
        """A failed or stopped check's screen (#673, #675).

        Every paper unchecked but those the record's own label retracts.
        """
        try:
            return label_screen(self.documents)
        except Exception:
            logger.exception("The retraction labels could not be read either; nothing decided")
            unchecked = unchecked_check()
            return screen_documents(self.documents, {d.id: unchecked for d in self.documents}, failed=True)

    def _check(self) -> None:
        """Screen with ``refresh`` (never raises) and end the run."""
        screen = screen_with_fallback(
            self.checker, self.documents, lambda: self._cancelled, refresh=True
        )
        if self._cancelled:
            logger.info("Retraction check again cancelled; nothing stored with the run")
            self._end(self.cancelled, self.checkpoint_id, self._failed())
        else:
            self._end(self.rechecked, self.checkpoint_id, screen)

    def cancel(self) -> None:
        """Stop the check (an export download stops at its next chunk)."""
        self._cancelled = True


class AnswerWorker(SingleOutcome, QThread):
    """
    Background worker for generating answers.

    Executes the interrogation agent's ask() method in a background thread
    to prevent blocking the GUI.

    Signals:
        finished: Emitted when answer is ready (answer, sources)
        error: Emitted on error (error message)

    Exactly one of ``finished`` and ``error`` ends a run. This worker cannot
    be cancelled, and its body already reports what it anticipates; it is on
    the contract so that *every* worker in this module is, which is what
    makes the rule checkable rather than a habit (#326). What it gains is the
    arm the body does not have: a ``BaseException`` walks straight past
    ``except Exception``, and the run then ended in silence.
    """

    finished = Signal(str, list)  # answer, sources
    error = Signal(str)

    def __init__(
        self,
        agent: 'LiteInterrogationAgent',
        question: str,
    ) -> None:
        """
        Initialize the answer worker.

        Args:
            agent: Interrogation agent instance
            question: Question to answer
        """
        super().__init__()
        self.agent = agent
        self.question = question

    def run(self) -> None:
        """Generate answer in background thread.

        Ends with exactly one of ``finished`` and ``error``, including when
        it fails in a way it does not anticipate.
        """
        self._run_once(self._answer, lambda error: self._end(self.error, error))

    def _answer(self) -> None:
        """Ask the agent, and end the run."""
        try:
            answer, sources = self.agent.ask(self.question)
        except Exception as e:
            logger.exception("Answer generation error")
            self._end(self.error, answer_failure_message(e))
            return
        self._end(self.finished, answer, sources)


class PDFDiscoveryWorker(SingleOutcome, QThread):
    """
    Background worker for PDF discovery and download.

    Discovers and downloads PDFs from multiple sources:
    - Elsevier's Article API, for an Elsevier article (with a key; #480)
    - PubMed Central (PMC) for open access articles
    - Unpaywall API for open access discovery
    - Direct DOI resolution

    Signals:
        progress: Emitted with (stage, status) during download
        finished: Emitted with file_path when download succeeds
        verification_warning: Emitted with (file_path, warning_message) when the
            title could not be judged (a scan, an unreadable file)
        pdf_set_aside: Emitted with what to tell the reader when downloads
            that are another article's PDF were set aside (#541), before
            the outcome, whatever it is (a cancel too)
        paywall_detected: Emitted with (article_url, error_message) when paywall blocks access
        error: Emitted with error message on failure
        cancelled: Emitted with the error that also ended the run, or an empty
            string, when a cancel stopped it (#326). Cancelling is not
            failing, but a failure is never hidden (golden rule 8).

    Exactly one of ``finished``, ``paywall_detected``, ``error`` and
    ``cancelled`` ends a run; ``verification_warning`` accompanies a
    ``finished`` rather than replacing it. A cancelled run used to ``return``
    in silence, so whatever waited on those signals waited forever.
    """

    progress = Signal(str, str)  # stage, status
    finished = Signal(str)  # file_path on success
    verification_warning = Signal(str, str)  # file_path, warning_message
    pdf_set_aside = Signal(str)  # what to tell the reader (#541)
    paywall_detected = Signal(str, str)  # article_url, error_message
    error = Signal(str)  # error message
    cancelled = Signal(str)  # the error that also ended the run, or ""

    def __init__(
        self,
        doc_dict: Dict[str, Any],
        output_dir: Path,
        unpaywall_email: Optional[str] = None,
        openathens_url: Optional[str] = None,
        parent: Optional[QWidget] = None,
        openalex_email: str | None = None,
        elsevier_credentials: ElsevierCredentials | None = None,
    ) -> None:
        """
        Initialize PDF discovery worker.

        Args:
            doc_dict: Document dictionary with doi, pmid, title, year, etc.
            output_dir: Base directory for PDF storage (year subdirs created)
            unpaywall_email: Email for Unpaywall API
            openathens_url: OpenAthens institution URL for authenticated downloads
            parent: Optional parent widget
            openalex_email: The contact email sent to OpenAlex (#480)
            elsevier_credentials: The configured Elsevier key and token
                (#480, stage C2); the environment's when ``None``
        """
        super().__init__(parent)
        self.doc_dict = doc_dict
        self.output_dir = output_dir
        self.elsevier_credentials = elsevier_credentials
        self.unpaywall_email = unpaywall_email
        self.openathens_url = openathens_url
        self.openalex_email = openalex_email
        self._cancelled = False
        self._discoverer: Optional[PDFDiscoverer] = None

    def run(self) -> None:
        """Execute PDF discovery and download.

        Ends with exactly one terminal signal, including when it fails in a
        way it does not anticipate.
        """
        self._run_once(self._discover, self._report_failure)

    def _report_failure(self, error: str) -> None:
        """End a run that failed, as a cancel when one was asked for.

        Args:
            error: What went wrong.
        """
        error = redact_secrets(error)
        if self._cancelled:
            self._end(self.cancelled, error)
        else:
            self._end(self.error, error)

    def _build_discoverer(self) -> PDFDiscoverer:
        """The discoverer this run asks, reporting progress to this worker.

        Returns:
            A discoverer with this worker's emails, OpenAthens URL and
            Elsevier client (through ``elsevier_api``, so the test suite's
            patch covers it).
        """
        return PDFDiscoverer(
            unpaywall_email=self.unpaywall_email,
            openathens_url=self.openathens_url,
            progress_callback=self._emit_progress,
            openalex_email=self.openalex_email,
            elsevier=elsevier_api.elsevier_client_for(self.elsevier_credentials),
        )

    def _discover(self) -> None:
        """Find and download the PDF, and end the run."""
        try:
            # Extract identifiers from doc_dict
            doi = self.doc_dict.get("doi")
            pmid = self.doc_dict.get("pmid")
            pmcid = self.doc_dict.get("pmcid") or self.doc_dict.get("pmc_id")
            title = self.doc_dict.get("title")

            if not (doi or pmid or pmcid):
                self._end(
                    self.error,
                    "No identifiers available (DOI, PMID, or PMCID required).\n"
                    "Please enter an identifier manually.",
                )
                return
            # A refused PMID alone is named, not reported as "no PDF sources
            # found" after a lookup that had nothing to ask by (bmlib#470)
            if refused := no_usable_identifier_text(doi, pmid, pmcid):
                self._end(self.error, refused)
                return

            # Generate output path
            output_path = generate_pdf_path(self.doc_dict, self.output_dir)

            # Create discoverer with progress callback
            self._discoverer = self._build_discoverer()

            # Perform discovery and download
            result = self._discoverer.discover_and_download(
                output_path=output_path,
                doi=doi,
                pmid=pmid,
                pmcid=pmcid,
                title=title,
                expected_title=title,
            )

            # Whatever the outcome, a cancel too: a PDF set aside may be the
            # article, and nothing looks for it again (#541)
            set_aside = set_aside_download_note(result.set_aside)
            if set_aside:
                self.pdf_set_aside.emit(set_aside)

            # A cancel the discoverer honoured stopped the download, so
            # whatever it came back with describes the stop, not the article
            if self._cancelled:
                self._end(self.cancelled, "")
                return

            if result.success:
                if result.verification_warning:
                    self.verification_warning.emit(
                        str(result.file_path),
                        result.verification_warning,
                    )
                self._end(self.finished, str(result.file_path))
            elif result.is_paywall:
                self._end(
                    self.paywall_detected,
                    result.paywall_url or "",
                    redact_secrets(result.error or "Access requires subscription"),
                )
            else:
                self._end(
                    self.error, redact_secrets(result.error or "Unknown error during PDF discovery")
                )

        except Exception as e:
            logger.exception("PDF discovery failed")
            self._report_failure(f"PDF discovery error: {str(e)}")

    def _emit_progress(self, stage: str, status: str) -> None:
        """Emit progress signal from discoverer callback."""
        if not self._cancelled:
            self.progress.emit(stage, status)

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True
        if self._discoverer:
            self._discoverer.cancel()


class FulltextDiscoveryWorker(SingleOutcome, QThread):
    """
    Background worker for full-text discovery.

    Discovers and retrieves full-text content from multiple sources:
    1. Cached full-text markdown (fastest)
    2. Europe PMC XML API (best quality)
    3. Cached PDF
    4. PDF download from various sources

    Signals:
        progress: Emitted with (stage, status) during discovery
        finished: Emitted with (markdown_content, file_path, source_type) on success
        pdf_set_aside: Emitted with what to tell the reader when PDFs that
            are another article's were not read (#541): the library's, or
            downloads set aside. Not terminal: emitted before the outcome,
            whatever it is (a cancel too)
        paywall_detected: Emitted with (article_url, error_message) when paywall blocks access
        error: Emitted with error message on failure
        cancelled: Emitted with the error that also ended the run, or an empty
            string, when a cancel stopped it (#326). Cancelling is not
            failing, but a failure is never hidden (golden rule 8).

    Exactly one of ``finished``, ``paywall_detected``, ``error`` and
    ``cancelled`` ends a run. A cancelled run used to ``return`` in silence,
    so whatever waited on those signals waited forever.

    Attributes:
        lookups: What the run's discovery left unsettled, set before its
            terminal signal; the interrogation tab reads it to queue a
            walled PDF for the browser (#480, stage 3).
    """

    progress = Signal(str, str)  # stage, status
    finished = Signal(str, str, str)  # markdown_content, file_path, source_type
    pdf_set_aside = Signal(str)  # what to tell the reader (#541)
    paywall_detected = Signal(str, str)  # article_url, error_message
    error = Signal(str)  # error message
    cancelled = Signal(str)  # the error that also ended the run, or ""

    def __init__(
        self,
        doc_dict: Dict[str, Any],
        unpaywall_email: Optional[str] = None,
        openathens_url: Optional[str] = None,
        parent: Optional[QWidget] = None,
        openalex_email: str | None = None,
        core_api_key: str | None = None,
        elsevier_credentials: ElsevierCredentials | None = None,
    ) -> None:
        """
        Initialize full-text discovery worker.

        Args:
            doc_dict: Document dictionary with doi, pmid, pmcid, title, year, etc.
            unpaywall_email: Email for Unpaywall API
            openathens_url: OpenAthens institution URL for authenticated downloads
            parent: Optional parent widget
            openalex_email: The contact email sent to OpenAlex (#480)
            core_api_key: The configured CORE key (#480, stage C)
            elsevier_credentials: The configured Elsevier key and token
                (#480, stage C2)
        """
        super().__init__(parent)
        self.doc_dict = doc_dict
        self.unpaywall_email = unpaywall_email
        self.openathens_url = openathens_url
        self.openalex_email = openalex_email
        self.core_api_key = core_api_key
        self.elsevier_credentials = elsevier_credentials
        self.lookups: LookupRecord = LookupRecord()
        self._cancelled = False
        self._discoverer: Optional[FulltextDiscoverer] = None

    def run(self) -> None:
        """Execute full-text discovery.

        Ends with exactly one terminal signal, including when it fails in a
        way it does not anticipate.
        """
        self._run_once(self._discover, self._report_failure)

    def _report_failure(self, error: str) -> None:
        """End a run that failed, as a cancel when one was asked for.

        Args:
            error: What went wrong.
        """
        error = redact_secrets(error)
        if self._cancelled:
            self._end(self.cancelled, error)
        else:
            self._end(self.error, error)

    def _build_discoverer(self) -> FulltextDiscoverer:
        """The discoverer this run asks, reporting progress to this worker.

        Returns:
            A discoverer with this worker's emails, OpenAthens URL, CORE
            key and Elsevier credentials.
        """
        return FulltextDiscoverer(
            unpaywall_email=self.unpaywall_email,
            openathens_url=self.openathens_url,
            progress_callback=self._emit_progress,
            openalex_email=self.openalex_email,
            core_api_key=self.core_api_key,
            elsevier_credentials=self.elsevier_credentials,
        )

    def _discover(self) -> None:
        """Find the full text, and end the run."""
        try:
            # Extract identifiers from doc_dict
            doi = self.doc_dict.get("doi")
            pmid = self.doc_dict.get("pmid")
            pmcid = self.doc_dict.get("pmcid") or self.doc_dict.get("pmc_id")
            title = self.doc_dict.get("title")

            if not (doi or pmid or pmcid):
                self._end(
                    self.error,
                    "No identifiers available (DOI, PMID, or PMCID required).\n"
                    "Please enter an identifier manually.",
                )
                return
            # A refused PMID alone is named, not reported as "not available"
            # after a lookup that had nothing to ask by (bmlib#470)
            if refused := no_usable_identifier_text(doi, pmid, pmcid):
                self._end(self.error, refused)
                return

            # Create discoverer with progress callback
            self._discoverer = self._build_discoverer()

            # Perform discovery
            result = self._discoverer.discover_fulltext(
                doc_dict=self.doc_dict,
            )
            self.lookups = result.lookups

            # Whatever the outcome, a cancel too, and before it: a PDF set
            # aside may be the article, nothing looks for it again, and the
            # tab shows the reader no failure's error (#541)
            if result.set_aside_pdf_note:
                self.pdf_set_aside.emit(result.set_aside_pdf_note)

            # A cancel the discoverer honoured stopped the retrieval, so
            # whatever it came back with describes the stop, not the article
            if self._cancelled:
                self._end(self.cancelled, "")
                return

            if result.success:
                file_path = str(result.file_path) if result.file_path else ""
                self._end(
                    self.finished,
                    result.markdown_content or "",
                    file_path,
                    result.source_type.value,
                )
            elif result.is_paywall:
                self._end(
                    self.paywall_detected,
                    result.paywall_url or "",
                    redact_secrets(result.error or "Access requires subscription"),
                )
            else:
                self._end(self.error, redact_secrets(result.error or "Full-text not available"))

        except Exception as e:
            logger.exception("Full-text discovery failed")
            self._report_failure(f"Full-text discovery error: {str(e)}")

    def _emit_progress(self, stage: str, status: str) -> None:
        """Emit progress signal from discoverer callback."""
        if not self._cancelled:
            self.progress.emit(stage, status)

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True
        if self._discoverer:
            self._discoverer.cancel()


class OpenAthensAuthWorker(SingleOutcome, QThread):
    """
    Background worker for OpenAthens interactive authentication.

    Opens the institutional login page in the default web browser and
    waits for the user to complete authentication. The browser session
    will typically persist cookies that can be used for subsequent
    PDF downloads.

    Note: This is a simple browser-based authentication flow. For full
    automation, the main BMLibrarian application provides more advanced
    session management.

    Signals:
        finished: Emitted when authentication is presumed complete
        error: Emitted with error message on failure

    Exactly one of ``finished`` and ``error`` ends a run. This worker cannot
    be cancelled; it is on the contract for the reason :class:`AnswerWorker`
    gives (#326).
    """

    finished = Signal()  # Authentication presumed complete
    error = Signal(str)  # error message

    def __init__(
        self,
        institution_url: str,
        session_max_age_hours: int = 24,
        parent: Optional[QWidget] = None,
    ) -> None:
        """
        Initialize OpenAthens authentication worker.

        Args:
            institution_url: Institution's OpenAthens login URL (HTTPS)
            session_max_age_hours: Maximum session age before re-authentication
            parent: Optional parent widget
        """
        super().__init__(parent)
        self.institution_url = institution_url
        self.session_max_age_hours = session_max_age_hours

    def run(self) -> None:
        """Execute OpenAthens interactive authentication via browser.

        Ends with exactly one of ``finished`` and ``error``, including when
        it fails in a way it does not anticipate.
        """
        self._run_once(
            self._authenticate, lambda error: self._end(self.error, error)
        )

    def _authenticate(self) -> None:
        """Open the login page, and end the run."""
        try:
            if not self.institution_url:
                self._end(self.error, "No institution URL configured.")
                return

            # Convert domain to OpenAthens Redirector URL if needed
            institution_url = self.institution_url
            if not institution_url.startswith(("http://", "https://")):
                # Assume it's a domain - convert to OpenAthens Redirector URL
                # OpenAthens Redirector format: https://go.openathens.net/redirector/DOMAIN
                institution_url = f"https://go.openathens.net/redirector/{institution_url}"
                logger.info(f"Converted domain to OpenAthens Redirector URL: {institution_url}")

            logger.info(f"Opening browser for OpenAthens authentication: {institution_url}")

            # Open browser for authentication
            success = webbrowser.open(institution_url)

            if not success:
                self._end(
                    self.error,
                    "Could not open web browser.\n"
                    "Please open your browser manually and navigate to:\n"
                    f"{institution_url}",
                )
                return

            # Give the user time to authenticate (browser has been opened)
            # The actual authentication happens in the browser, and cookies
            # will be stored by the browser. For full session management,
            # the main BMLibrarian app provides more sophisticated handling.

            # Signal that browser was opened successfully
            # User will need to complete authentication in browser
            self._end(self.finished)

        except Exception as e:
            logger.exception("OpenAthens authentication failed")
            self._end(self.error, f"Authentication error: {redact_secrets(str(e))}")


class QualityFilterWorker(SingleOutcome, QThread):
    """
    Background worker for quality filtering documents.

    Executes quality assessment and filtering in a background thread
    to prevent blocking the GUI during LLM calls.

    Signals:
        progress: Emitted during progress (current, total, assessment)
        finished: Emitted when filtering completes (filtered_docs, all_assessments)
        error: Emitted on error (error message)
        cancelled: Emitted with (filtered_docs, assessments, total, error) when
            a cancel stopped it (#326). What it assessed before the cancel is
            real and is kept; the error is what also ended the run, or an
            empty string (golden rule 8).

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run. Both
    arms used to fall silent once cancelled, so whatever waited on those
    signals waited forever.
    """

    progress = Signal(int, int, object)  # current, total, QualityAssessment
    finished = Signal(list, list)  # filtered docs, all assessments
    error = Signal(str)
    cancelled = Signal(list, list, int, str)  # filtered, assessments, total, error

    def __init__(
        self,
        quality_manager: "QualityManager",
        documents: List["LiteDocument"],
        filter_settings: "QualityFilter",
        parent: Optional[QWidget] = None,
    ) -> None:
        """
        Initialize the quality filter worker.

        Args:
            quality_manager: QualityManager instance for assessment
            documents: List of documents to filter
            filter_settings: Quality filter configuration
            parent: Optional parent widget
        """
        super().__init__(parent)
        self.quality_manager = quality_manager
        self.documents = documents
        self.filter_settings = filter_settings
        self._cancelled = False

    def run(self) -> None:
        """Run quality filtering in background thread.

        Ends with exactly one of ``finished``, ``error`` and ``cancelled``,
        including when it fails in a way it does not anticipate.
        """
        self._run_once(self._filter, lambda error: self._end(self.error, error))

    def _filter(self) -> None:
        """Assess each document, and end the run."""
        total = len(self.documents)
        filtered: list[LiteDocument] = []
        assessments: list[QualityAssessment] = []

        # What the run got through, kept as it happens. The returned pair
        # only exists once ``filter_documents`` comes back, so a failure
        # part way left the signal saying nothing was assessed -- while the
        # docstring promised the opposite, and the progress callback had
        # already shown the user those assessments being made (#326)
        assessed: list[QualityAssessment] = []

        def progress_callback(
            current: int,
            total: int,
            assessment: "QualityAssessment",
        ) -> None:
            """Record the assessment, and emit progress if not cancelled."""
            assessed.append(assessment)
            if not self._cancelled:
                self.progress.emit(current, total, assessment)

        try:
            filtered, assessments = self.quality_manager.filter_documents(
                self.documents,
                self.filter_settings,
                progress_callback=progress_callback,
                should_cancel=lambda: self._cancelled,
            )
        except Exception as e:
            logger.exception("Quality filtering failed")
            # Cancelling is not failing -- but the failure is still reported
            if self._cancelled:
                # One assessment per document, in the order they were given,
                # so the documents that passed are the ones that go with an
                # assessment that passes
                kept = [
                    doc
                    for doc, assessment in zip(self.documents, assessed, strict=False)
                    if assessment.passes_filter(self.filter_settings)
                ]
                self._end(self.cancelled, kept, assessed, total, redact_secrets(str(e)))
            else:
                self._end(self.error, redact_secrets(str(e)))
            return

        # A cancel that came after the last document stopped nothing
        if self._cancelled and len(assessments) < total:
            self._end(self.cancelled, filtered, assessments, total, "")
        else:
            self._end(self.finished, filtered, assessments)

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True


def unexpected_rerun_error_text(error: str, retrying: int) -> str:
    """What a rerun that stopped on an unexpected error says.

    Args:
        error: The error's text.
        retrying: Documents the rerun was to score again.

    Returns:
        The error, and -- when there were any -- that the documents to
        retry were not scored again, which the error alone left unsaid.
    """
    if not retrying:
        return error
    if retrying == 1:
        unscored = "1 document whose scoring failed before was not scored again"
    else:
        unscored = f"{retrying} documents whose scoring failed before were not scored again"
    return f"{error}\n\n{unscored}; re-run the question to retry them."


def storage_failure_text(error: str, saved: int, retrying: int) -> str:
    """What a search that could not store a batch says.

    Args:
        error: The storage error's text.
        saved: Documents from earlier batches that were stored and linked.
        retrying: Documents the rerun was to score again.

    Returns:
        The error, and how many documents found earlier were kept, so the
        reader knows the failure lost nothing already saved.
    """
    text = unexpected_rerun_error_text(error, retrying)
    if not saved:
        return text
    noun = "document" if saved == 1 else "documents"
    return f"{text}\n\n{saved} {noun} found earlier {'was' if saved == 1 else 'were'} saved."


VECTORS_UNAVAILABLE_NOTE = (
    " (stored without search vectors: the embedding model could not be loaded)"
)


class IncrementalSearchWorker(SingleOutcome, QThread):
    """
    Background worker for incremental PubMed searches with deduplication.

    Fetches documents in batches until:
    - Target NEW documents reached, OR
    - PubMed returns no more results, OR
    - Maximum offset reached

    This enables re-running a research question to find additional
    documents that haven't been scored yet.

    A failed request is never read as the end of the results (#247). A page
    that fails ends the search there, losing that page. Records a failed
    efetch batch could not fetch, or the parser could not read, are recorded
    and the search goes on. When the search ends with new documents, they
    travel with the shortfalls saying what is missing; when failures leave
    it with nothing to score, the search is an error.

    Documents whose every scoring failed are scored again (#316): the caller
    passes them in, and they lead what the search finds.

    Signals:
        progress: Emitted with (new_docs_found, target, message)
        batch_complete: Emitted when a batch is fetched (batch_docs)
        finished: Emitted when search completes (documents to score --
            the retried ones, then the new ones -- and shortfalls); the
            shortfalls list is empty unless part of the search failed, and
            never set when there is nothing to score
        error: Emitted on error (error message, with advice for a failed search)
        cancelled: Emitted when a cancel stopped the search before it ran to
            its end; what it had found is dropped (#320). Carries the error
            that also ended it, or an empty string when nothing went wrong:
            a cancel does not excuse us from reporting a failure (rule 8).

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run.
    """

    progress = Signal(int, int, str)  # new_docs_found, target, message
    batch_complete = Signal(list)  # batch of new LiteDocuments
    finished = Signal(list, list)  # all new LiteDocuments, List[RetrievalShortfall]
    error = Signal(str)
    cancelled = Signal(str)  # the error that also ended it, or ""

    def __init__(
        self,
        question: str,
        pubmed_query: str,
        target_new_docs: int,
        already_scored_ids: set,
        config: "LiteConfig",
        storage: "LiteStorage",
        parent: Optional[QWidget] = None,
        retry_documents: "list[LiteDocument] | None" = None,
    ) -> None:
        """
        Initialize the incremental search worker.

        Args:
            question: Natural language research question
            pubmed_query: PubMed query string to execute
            target_new_docs: Target number of new documents to find
            already_scored_ids: Document IDs the search skips: those already
                scored, and those being retried
            config: Lite configuration
            storage: Storage layer for saving documents
            parent: Optional parent widget
            retry_documents: Documents whose every scoring failed, to be
                scored again (#316). They lead the documents found, do not
                count toward ``target_new_docs``, and survive a search that
                ended in recorded failures (shortfalls): they need no search
                to be scored. An unexpected error ends the rerun without
                them, and says so; they are still failed, so the next rerun
                retries them.
        """
        super().__init__(parent)
        self.question = question
        self.pubmed_query = pubmed_query
        self.target_new_docs = target_new_docs
        self.already_scored_ids = already_scored_ids
        self.retry_documents: list[LiteDocument] = list(retry_documents or [])
        self.config = config
        self.storage = storage
        self._cancelled = False

    def run(self) -> None:
        """Execute incremental search in background thread.

        Ends with exactly one of ``finished``, ``error`` and ``cancelled``,
        including when the search fails in a way it does not anticipate.
        """
        self._run_once(
            self._search,
            lambda error: self._end(
                self.error,
                unexpected_rerun_error_text(error, len(self.retry_documents)),
            ),
        )

    def _search(self) -> None:
        """Search PubMed until the target is met, and end the run."""
        # Imported before the try, not inside it: an import that failed in
        # there left ``SearchFailedError`` unbound, so evaluating the first
        # ``except`` raised in turn, and what the user saw was that confusing
        # error rather than the import that really failed.
        from ..pubmed import PubMedSearchClient, expected_esearch_listing
        from ..data_models import DocumentSource, LiteDocument, RetrievalShortfall
        from ..search_failures import combined_shortfalls, format_search_failure_message
        from ..exceptions import SearchFailedError, SourceRequestError
        from ..search_service import pubmed_shortfalls
        from ..constants import (
            INCREMENTAL_SEARCH_BATCH_SIZE,
            MAX_PUBMED_SEARCH_OFFSET,
        )

        from ..exceptions import SQLiteError

        stopped = False
        saved = 0
        try:
            client = PubMedSearchClient(
                email=self.config.pubmed.email,
                api_key=self.config.pubmed.api_key,
            )

            self.progress.emit(0, self.target_new_docs, "Loading the embedding model...")
            embedder, vector_note = self._build_embedder()
            all_new_docs: List["LiteDocument"] = []
            shortfalls: list[RetrievalShortfall] = []
            last_total_count: int | None = None
            offset = 0
            batch_size = INCREMENTAL_SEARCH_BATCH_SIZE

            while len(all_new_docs) < self.target_new_docs:
                # A cancel stops the search here, where there is still
                # searching left to do; one that arrives after the loop has
                # run its course stopped nothing, so that run finished
                if self._cancelled:
                    stopped = True
                    break

                # Check offset limit
                if offset >= MAX_PUBMED_SEARCH_OFFSET:
                    logger.info(
                        f"Reached max offset {MAX_PUBMED_SEARCH_OFFSET}, stopping"
                    )
                    break

                # A full last page leaves the offset at the end of what PubMed
                # can list: asking for the page after it would only risk a
                # failure reported as "0 records could not be retrieved".
                if (
                    last_total_count is not None
                    and expected_esearch_listing(last_total_count, offset, batch_size) == 0
                ):
                    logger.info("Reached the end of the PubMed results")
                    break

                # Search with offset
                self.progress.emit(
                    len(all_new_docs),
                    self.target_new_docs,
                    f"Searching PubMed (offset {offset})...",
                )

                page_failure: RetrievalShortfall | None = None
                try:
                    result = client.search_with_offset(
                        query_string=self.pubmed_query,
                        max_results=batch_size,
                        start_offset=offset,
                    )
                except SourceRequestError as e:
                    # A first page that fails leaves PubMed unsearched; a later
                    # one loses the PMIDs that page should have listed.
                    page_failure = RetrievalShortfall(
                        e.provider,
                        e.failure,
                        records_missing=(
                            None
                            if last_total_count is None
                            else expected_esearch_listing(last_total_count, offset, batch_size)
                        ),
                    )
                if page_failure is not None:
                    shortfalls.append(page_failure)
                    break
                last_total_count = result.total_count

                if not result.pmids:
                    logger.info("No more results from PubMed")
                    break

                # Fetch article metadata
                self.progress.emit(
                    len(all_new_docs),
                    self.target_new_docs,
                    f"Fetching {len(result.pmids)} article details...",
                )

                fetched = client.fetch_articles(result.pmids)
                shortfalls.extend(pubmed_shortfalls(result, fetched))
                articles = fetched.articles

                # Every fetched article is stored (the upsert keeps what is
                # already known); only those new to the question, up to the
                # target, are linked and handed on.
                batch_docs: list[LiteDocument] = []
                batch_new_docs: list[LiteDocument] = []
                for article in articles:
                    if self._cancelled:
                        stopped = True
                        break

                    doc_id = f"pmid-{article.pmid}"
                    doc = LiteDocument(
                        id=doc_id,
                        title=article.title,
                        abstract=article.abstract,
                        authors=article.authors,
                        year=self._extract_year(article.publication_date),
                        journal=article.publication,
                        doi=article.doi,
                        pmid=article.pmid,
                        pmc_id=article.pmc_id,
                        mesh_terms=article.mesh_terms,
                        source=DocumentSource.PUBMED,
                        publication_types=article.publication_types,
                        medline_status=article.medline_status,
                        indexing_method=article.indexing_method,
                    )
                    batch_docs.append(doc)

                    if (
                        doc_id not in self.already_scored_ids
                        and len(all_new_docs) < self.target_new_docs
                    ):
                        batch_new_docs.append(doc)
                        all_new_docs.append(doc)

                if batch_docs:
                    # Stored and linked before anyone is told of them: a
                    # document found by any route is kept, never only in
                    # memory. A storage failure raises into the handler
                    # below, so nothing is emitted as if stored.
                    embedder, vector_note = self._store(batch_docs, embedder, vector_note)
                    if batch_new_docs:
                        self.storage.add_question_documents(
                            question=self.question,
                            document_ids=[d.id for d in batch_new_docs],
                        )
                        saved += len(batch_new_docs)
                        self.batch_complete.emit(batch_new_docs)

                # Update progress
                self.progress.emit(
                    len(all_new_docs),
                    self.target_new_docs,
                    f"Found {len(all_new_docs)} new documents{vector_note}",
                )

                # Move to next batch
                offset += batch_size

                # If we got fewer results than batch size, we've exhausted
                # results -- unless PubMed left some of the page unlisted
                if len(result.pmids) + result.unlisted_count < batch_size:
                    logger.info(
                        f"Got {len(result.pmids)} < {batch_size}, "
                        "results exhausted"
                    )
                    break

            if vector_note:
                # Repeated at the end, where the reader looks for the outcome
                self.progress.emit(
                    len(all_new_docs),
                    self.target_new_docs,
                    f"Search finished: {len(all_new_docs)} new documents{vector_note}",
                )

            shortfalls = combined_shortfalls(shortfalls)
            if shortfalls and not all_new_docs and not self.retry_documents:
                # Nothing to score, and something failed: nobody knows
                # whether the failed records held new documents (#247).
                raise SearchFailedError(shortfalls)

            # A cancel that came after the last page stopped nothing
            if stopped:
                self._end(self.cancelled, "")
            else:
                self._end(self.finished, self.retry_documents + all_new_docs, shortfalls)

        except (sqlite3.Error, SQLiteError) as e:
            logger.exception("Incremental search could not store its documents")
            if self._cancelled:
                self._end(self.cancelled, str(e))
            else:
                self._end(
                    self.error, storage_failure_text(str(e), saved, len(self.retry_documents))
                )
        except SearchFailedError as e:
            logger.warning(f"Incremental search failed: {e}")
            # Cancelling is not failing -- but the failure is still reported
            if self._cancelled:
                self._end(self.cancelled, format_search_failure_message(e))
            else:
                self._end(self.error, format_search_failure_message(e))
        except Exception as e:
            logger.exception("Incremental search failed")
            message = redact_secrets(str(e))
            if self._cancelled:
                self._end(self.cancelled, message)
            else:
                self._end(
                    self.error,
                    unexpected_rerun_error_text(message, len(self.retry_documents)),
                )

    def _store(
        self, documents: list[Any], embedder: Any, vector_note: str
    ) -> tuple[Any, str]:
        """Store documents, falling back to no vectors if embedding fails.

        Args:
            documents: Documents to store.
            embedder: The embedder, or ``None``.
            vector_note: The note already in force.

        Returns:
            The embedder and note to use from now on. Embedding runs before
            the write, so a failed embed leaves nothing half-written.

        Raises:
            sqlite3.Error: If the database fails (also as ``SQLiteError``).
        """
        from ..exceptions import SQLiteError

        try:
            self.storage.add_documents(documents, embedding_function=embedder)
        except (sqlite3.Error, SQLiteError):
            raise
        except Exception:
            if embedder is None:
                raise
            logger.exception("Embedding failed; documents stored without vectors")
            self.storage.add_documents(documents, embedding_function=None)
            return None, VECTORS_UNAVAILABLE_NOTE
        return embedder, vector_note

    def _build_embedder(self) -> tuple[Any, str]:
        """Build the embedder the search agent uses, here in the worker thread.

        Returns:
            The embedder and an empty note, or ``None`` and the note the
            progress text carries when it could not be built: the documents
            are then stored without vectors, and the reader is told.
        """
        from ..embeddings import LiteEmbedder

        try:
            return LiteEmbedder(model_name=self.config.embeddings.model), ""
        except Exception:
            logger.exception("Embedder unavailable; documents stored without vectors")
            return None, VECTORS_UNAVAILABLE_NOTE

    def _extract_year(self, date_str: Optional[str]) -> Optional[int]:
        """
        Extract year from a date string.

        Args:
            date_str: Date string in various formats

        Returns:
            Year as integer or None
        """
        if not date_str:
            return None
        try:
            # Try to extract year from YYYY-MM-DD or just YYYY
            year_str = date_str.split("-")[0]
            return int(year_str)
        except (ValueError, IndexError):
            return None

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True


class ReclassifyWorker(SingleOutcome, QThread):
    """
    Background worker for re-running study design classification.

    Re-classifies all provided documents using the study classifier,
    updating the stored quality assessments.

    Signals:
        retractions_screened: Emitted, before the pass starts, with what the
            retraction screen left out (``leave_out_retracted``); not terminal
        progress: Emitted with (current, total, message) during classification
        finished: Emitted with the :class:`PassOutcome` when complete
        error: Emitted with error message on failure
        cancelled: Emitted with (outcome, error) when cancelled before every
            document was classified (#320). The error is what also ended the
            run, or an empty string when nothing went wrong: a cancel does not
            excuse us from reporting it (rule 8).

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run.
    The outcome carries a :class:`PassFailure` per document that failed,
    with the cause classified, so the user is told why rather than only how
    many (#327). A model that answers without naming a study design has not
    failed: it is counted apart.
    """

    progress = Signal(int, int, str)  # current, total, message
    finished = Signal(object)  # PassOutcome
    error = Signal(str)
    cancelled = Signal(object, str)  # PassOutcome, error
    retractions_screened = Signal(str, list)  # run_summary_clause or "", left-out titles

    def __init__(
        self,
        config: "LiteConfig",
        storage: "LiteStorage",
        documents: list["LiteDocument"],
        parent: Optional[QWidget] = None,
        retraction_checker: Any = None,
    ) -> None:
        """
        Initialize the reclassify worker.

        Args:
            config: Lite configuration
            storage: Storage layer for saving results
            documents: List of documents to reclassify
            parent: Optional parent widget
            retraction_checker: Leaves retracted papers out before the pass
                starts (``leave_out_retracted``); ``None`` screens nothing
        """
        super().__init__(parent)
        self.config = config
        self.storage = storage
        self.documents = documents
        self.retraction_checker = retraction_checker
        self._cancelled = False

    def run(self) -> None:
        """Execute re-classification in background thread.

        Ends with exactly one of ``finished``, ``error`` and ``cancelled``,
        including when it fails in a way it does not anticipate.
        """
        self._run_once(
            self._reclassify, lambda error: self._end(self.error, error)
        )

    def _reclassify(self) -> None:
        """Classify each document, and end the run."""
        self.documents = leave_out_retracted(
            self.retraction_checker, self.documents, lambda: self._cancelled, self.retractions_screened
        )
        success_count = 0
        unclassified = 0
        failures: list[PassFailure] = []
        total = len(self.documents)
        stopped = False

        def outcome() -> PassOutcome:
            """What the pass has done so far."""
            return PassOutcome(
                succeeded=success_count,
                failures=tuple(failures),
                total=total,
                unclassified=unclassified,
            )

        try:
            from ..quality.study_classifier import LiteStudyClassifier
            from ..quality.data_models import StudyDesign

            classifier = LiteStudyClassifier(config=self.config)

            for i, doc in enumerate(self.documents):
                if self._cancelled:
                    stopped = True
                    break

                self.progress.emit(
                    i + 1,
                    total,
                    f"Classifying {i + 1}/{total}: {doc.title[:50]}...",
                )

                try:
                    classification = classifier.classify(doc)

                    # Check if classification succeeded
                    if classification.study_design != StudyDesign.UNKNOWN:
                        # Save to database
                        self.storage.save_study_classification(
                            document_id=doc.id,
                            classification=classification,
                        )
                        success_count += 1
                        logger.info(
                            f"Classified {doc.id}: {classification.study_design.value} "
                            f"(confidence: {classification.confidence:.2f})"
                        )
                    else:
                        # The model answered and named no design. Nothing
                        # broke, so this is not a failure: counted as one, it
                        # made "6 documents failed classification" out of a
                        # pass in which nothing went wrong (#327)
                        unclassified += 1
                        logger.info(
                            f"No study design named for {doc.id} "
                            f"(confidence: {classification.confidence})"
                        )

                except Exception as e:
                    # The provider's text stays in the log: it can print the
                    # request, credentials and all (#330)
                    cause = classify_analysis_exception(e)
                    # A document with no id would make PassFailure raise, and
                    # that ValueError would escape this handler and end the
                    # whole pass on a message about pass failures rather
                    # than about what actually went wrong
                    failures.append(
                        PassFailure(
                            document_id=doc.id or f"document {i + 1}",
                            cause=cause,
                        )
                    )
                    logger.warning(
                        f"Failed to classify document {doc.id} ({cause.name}): {e}"
                    )

            # A cancel that came after the last document stopped nothing
            if stopped:
                self._end(self.cancelled, outcome(), "")
            else:
                self._end(self.finished, outcome())

        except Exception as e:
            # The provider's text stays in the log here too: emitted raw, it
            # reached a dialog the user can screenshot, request and
            # credentials included (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Reclassification failed ({cause.name})")
            # Cancelling is not failing -- but the failure is still reported
            if self._cancelled:
                self._end(self.cancelled, outcome(), failure_cause_text(cause))
            else:
                self._end(self.error, failure_cause_text(cause))

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True


class RescoreWorker(SingleOutcome, QThread):
    """
    Background worker for re-running relevance scoring.

    Re-scores all provided documents using the scoring agent,
    updating the stored scored documents.

    Signals:
        retractions_screened: Emitted, before the pass starts, with what the
            retraction screen left out (``leave_out_retracted``); not terminal
        progress: Emitted with (current, total, message) during scoring
        finished: Emitted with the :class:`PassOutcome` when complete
        error: Emitted with error message on failure
        cancelled: Emitted with (outcome, error) when cancelled before every
            document was scored (#320). The error is what also ended the run,
            or an empty string when nothing went wrong: a cancel does not
            excuse us from reporting it (rule 8).

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run.
    A scoring that failed counts as failed, and its failure is still stored,
    so a rerun scores that document again (#316). The outcome carries a
    :class:`PassFailure` per document that failed, with the cause classified
    -- from the stored failure itself, which the agent returns rather than
    raises -- so the user is told why rather than only how many (#327).
    """

    progress = Signal(int, int, str)  # current, total, message
    finished = Signal(object)  # PassOutcome
    error = Signal(str)
    cancelled = Signal(object, str)  # PassOutcome, error
    retractions_screened = Signal(str, list)  # run_summary_clause or "", left-out titles

    def __init__(
        self,
        config: "LiteConfig",
        storage: "LiteStorage",
        question: str,
        documents: list["LiteDocument"],
        parent: Optional[QWidget] = None,
        retraction_checker: Any = None,
    ) -> None:
        """
        Initialize the rescore worker.

        Args:
            config: Lite configuration
            storage: Storage layer for saving results
            question: Research question for scoring context
            documents: List of documents to rescore
            parent: Optional parent widget
            retraction_checker: Leaves retracted papers out before the pass
                starts (``leave_out_retracted``); ``None`` screens nothing
        """
        super().__init__(parent)
        self.config = config
        self.storage = storage
        self.question = question
        self.documents = documents
        self.retraction_checker = retraction_checker
        self._cancelled = False

    def run(self) -> None:
        """Execute re-scoring in background thread.

        Ends with exactly one of ``finished``, ``error`` and ``cancelled``,
        including when it fails in a way it does not anticipate.
        """
        self._run_once(self._rescore, lambda error: self._end(self.error, error))

    def _rescore(self) -> None:
        """Score each document again, and end the run."""
        self.documents = leave_out_retracted(
            self.retraction_checker, self.documents, lambda: self._cancelled, self.retractions_screened
        )
        success_count = 0
        failures: list[PassFailure] = []
        total = len(self.documents)
        stopped = False

        def outcome() -> PassOutcome:
            """What the pass has done so far."""
            return PassOutcome(
                succeeded=success_count, failures=tuple(failures), total=total
            )

        try:
            from ..agents.scoring_agent import LiteScoringAgent
            from ..audit_records import is_scoring_failure, scoring_failure_cause

            scoring_agent = LiteScoringAgent(config=self.config)

            # Get or create a checkpoint for this re-scoring run
            checkpoint = self.storage.create_checkpoint(
                research_question=self.question,
            )

            for i, doc in enumerate(self.documents):
                if self._cancelled:
                    stopped = True
                    break

                self.progress.emit(
                    i + 1,
                    total,
                    f"Scoring {i + 1}/{total}: {doc.title[:50]}...",
                )

                try:
                    scored_doc = scoring_agent.score_document(
                        self.question, doc
                    )

                    # Save the scored document to storage -- a failure
                    # too, which a rerun then scores again (#316)
                    self.storage.save_scored_document(
                        scored_doc, checkpoint.id
                    )
                    # The agent returns a failure rather than raising it;
                    # counted as a success, an outage read "all succeeded".
                    # The cause is in the row it just stored (#327)
                    if is_scoring_failure(scored_doc):
                        cause = (
                            scoring_failure_cause(scored_doc)
                            or EvaluationErrorCode.UNKNOWN_ERROR
                        )
                        failures.append(
                            PassFailure(document_id=doc.id, cause=cause)
                        )
                        logger.warning(
                            f"Scoring failed for {doc.id} ({cause.name})"
                        )
                    else:
                        success_count += 1

                except Exception as e:
                    # The provider's text stays in the log: it can print the
                    # request, credentials and all (#330)
                    cause = classify_analysis_exception(e)
                    # A document with no id would make PassFailure raise, and
                    # that ValueError would escape this handler and end the
                    # whole pass on a message about pass failures rather
                    # than about what actually went wrong
                    failures.append(
                        PassFailure(
                            document_id=doc.id or f"document {i + 1}",
                            cause=cause,
                        )
                    )
                    logger.warning(
                        f"Failed to score document {doc.id} ({cause.name}): {e}"
                    )

            # A cancel that came after the last document stopped nothing
            if stopped:
                self._end(self.cancelled, outcome(), "")
            else:
                self._end(self.finished, outcome())

        except Exception as e:
            # The provider's text stays in the log here too: emitted raw, it
            # reached a dialog the user can screenshot, request and
            # credentials included (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Re-scoring failed ({cause.name})")
            # Cancelling is not failing -- but the failure is still reported
            if self._cancelled:
                self._end(self.cancelled, outcome(), failure_cause_text(cause))
            else:
                self._end(self.error, failure_cause_text(cause))

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True


class TransparencyReanalysisWorker(SingleOutcome, QThread):
    """Background worker that re-analyses a question's pending transparency.

    A stored assessment is re-analysed only when a running review asks for
    its document again, so after an analyser correction every study the user
    does not happen to review again kept a withheld badge forever (#373).
    This is the explicit request to do that work -- never started on its
    own, because these are rate-limited sources and opening the application
    is not a request to re-fetch a year of articles.

    Each analysis goes through the same body the review's manager runs, and
    every request it makes is paced by the per-host limiter the rest of the
    process shares (#341), so a pass run beside a review cannot double the
    rate either one is allowed.

    Signals:
        retractions_screened: Emitted, before the pass starts, with what the
            retraction screen left out (``leave_out_retracted``); not terminal
        progress: Emitted with (current, total, message) before each document
        outcome_ready: Emitted with (document_id, outcome) after each one:
            the stored :class:`TransparencyResult`, or a
            :class:`TransparencyAnalysisFailure` -- the same pair the
            review's manager emits, so a badge on screen can be updated by
            the slot that already updates it
        finished: Emitted with the :class:`PassOutcome` when complete
        error: Emitted with the classified cause when the pass could not run
        cancelled: Emitted with (outcome, error) when cancelled before every
            document was re-analysed (#320)

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run. A
    re-analysis that could not read a source is counted as provisional, not
    as a success or a failure: its result is stored and shown with a caveat,
    and it stays pending.
    """

    progress = Signal(int, int, str)  # current, total, message
    outcome_ready = Signal(str, object)  # document_id, result or failure
    finished = Signal(object)  # PassOutcome
    error = Signal(str)
    cancelled = Signal(object, str)  # PassOutcome, error
    retractions_screened = Signal(str, list)  # run_summary_clause or "", left-out titles

    def __init__(
        self,
        config: "LiteConfig",
        storage: "LiteStorage",
        documents: list["LiteDocument"],
        parent: QWidget | None = None,
        retraction_checker: Any = None,
    ) -> None:
        """Initialize the transparency re-analysis worker.

        Args:
            config: Lite configuration, for the contact email, the NCBI key
                and the transparency settings the risk level is judged by
            storage: Storage layer the results are saved to
            documents: The documents to re-analyse. Each must carry a PMID
                or a DOI; the tab leaves out those that carry neither, since
                no re-analysis can help them.
            parent: Optional parent widget
            retraction_checker: Leaves retracted papers out before the pass
                starts (``leave_out_retracted``); ``None`` screens nothing

        Raises:
            ValueError: If a document carries neither a PMID nor a DOI. Let
                through, it would be counted as a provider failure rather
                than a document with nothing to look it up by.
        """
        unidentified = [doc.id for doc in documents if not (doc.pmid or doc.doi)]
        if unidentified:
            raise ValueError(
                f"{len(unidentified)} document(s) carry neither a PMID nor a "
                "DOI, so no re-analysis can look them up"
            )
        super().__init__(parent)
        self.config = config
        self.storage = storage
        self.documents = documents
        self.retraction_checker = retraction_checker
        self._cancelled = False

    def run(self) -> None:
        """Execute the re-analysis in a background thread.

        Ends with exactly one of ``finished``, ``error`` and ``cancelled``,
        including when it fails in a way it does not anticipate.
        """
        self._run_once(
            self._reanalyse, lambda error: self._end(self.error, error)
        )

    def _reanalyse(self) -> None:
        """Analyse each document, and end the run."""
        self.documents = leave_out_retracted(
            self.retraction_checker, self.documents, lambda: self._cancelled, self.retractions_screened
        )
        success_count = 0
        provisional = 0
        failures: list[PassFailure] = []
        total = len(self.documents)
        stopped = False

        def outcome() -> PassOutcome:
            """What the pass has done so far."""
            return PassOutcome(
                succeeded=success_count,
                failures=tuple(failures),
                total=total,
                provisional=provisional,
            )

        try:
            from ..transparency.assessment import (
                assess_document,
                contact_email,
                create_background_analyzer,
                unpaywall_contact_email,
            )

            analyzer = create_background_analyzer(
                contact_email(self.config),
                self.config.pubmed.api_key,
                unpaywall_email=unpaywall_contact_email(self.config),
                core_api_key=self.config.discovery.core_api_key or None,
                elsevier_credentials=ElsevierCredentials.from_config(
                    self.config.discovery
                ),
            )

            for i, doc in enumerate(self.documents):
                if self._cancelled:
                    stopped = True
                    break

                self.progress.emit(
                    i + 1,
                    total,
                    f"Re-analysing {i + 1}/{total}: {doc.title[:50]}...",
                )

                try:
                    result = assess_document(
                        analyzer,
                        self.storage,
                        self.config.transparency,
                        doc.id,
                        doc.pmid,
                        doc.doi,
                    )
                except Exception as e:
                    # The provider's text stays in the log: it can print the
                    # request, credentials and all (#330)
                    cause = classify_analysis_exception(e)
                    failures.append(
                        PassFailure(
                            document_id=doc.id or f"document {i + 1}",
                            cause=cause,
                        )
                    )
                    logger.warning(
                        f"Failed to re-analyse transparency for {doc.id} "
                        f"({cause.name}): {e}",
                        # A defect here fails every document alike; without
                        # the traceback nothing says where
                        exc_info=cause is EvaluationErrorCode.INTERNAL_ERROR,
                    )
                    if doc.id:
                        self.outcome_ready.emit(
                            doc.id, TransparencyAnalysisFailure.failed(doc.id, cause)
                        )
                    continue

                if result.sources_unreachable:
                    provisional += 1
                else:
                    success_count += 1
                self.outcome_ready.emit(doc.id, result)

            # A cancel that came after the last document stopped nothing
            if stopped:
                self._end(self.cancelled, outcome(), "")
            else:
                self._end(self.finished, outcome())

        except Exception as e:
            # The provider's text stays in the log here too (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Transparency re-analysis failed ({cause.name})")
            # Cancelling is not failing -- but the failure is still reported
            if self._cancelled:
                self._end(self.cancelled, outcome(), failure_cause_text(cause))
            else:
                self._end(self.error, failure_cause_text(cause))

    def cancel(self) -> None:
        """Request cancellation of the operation."""
        self._cancelled = True


class FullTextRetryWorker(SingleOutcome, QThread):
    """Background worker for *Retry Full Text* on a reviewed question.

    See :func:`~bmlibrarian_lite.full_text_retry.retry_full_texts` for the rules.

    Signals:
        progress: Emitted with (current, total, message) along the way
        finished: Emitted with the :class:`FullTextRetry` when complete
        error: Emitted with what to tell the reader when the retry could
            not run, or failed
        cancelled: Emitted with (outcome, error) when a cancel stopped it

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run.
    """

    progress = Signal(int, int, str)  # current, total, message
    finished = Signal(object)  # FullTextRetry
    error = Signal(str)
    cancelled = Signal(object, str)  # FullTextRetry, error

    def __init__(
        self,
        question: str,
        config: "LiteConfig",
        storage: "LiteStorage",
        parent: QWidget | None = None,
    ) -> None:
        """Initialize the worker.

        Args:
            question: The reviewed research question.
            config: The configuration: contacts, keys, the full-text score
                and whether transparency is analysed.
            storage: Where the run is read from and written to.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.question = question
        self.config = config
        self.storage = storage
        self._cancelled = False

    def run(self) -> None:
        """Execute the retry in a background thread."""
        self._run_once(self._retry, lambda error: self._end(self.error, error))

    def _retry(self) -> None:
        """Retry, and end the run."""
        from ..agents import LiteCitationAgent, LiteReportingAgent
        from ..citation_full_texts import full_text_fetcher
        from ..full_text_retry import FullTextRetry, RetryNotPossible, retry_full_texts

        try:
            outcome = retry_full_texts(
                self.question,
                self.storage,
                self.config,
                full_text_fetcher(self.config),
                LiteCitationAgent(config=self.config),
                LiteReportingAgent(config=self.config),
                self._transparency_assessor() if self.config.transparency.enabled else None,
                lambda: self._cancelled,
                self.progress.emit,
            )
        except RetryNotPossible as e:
            self._end(self.error, str(e))
            return
        except Exception as e:
            # The provider's text stays in the log (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Full-text retry failed ({cause.name})")
            if self._cancelled:
                self._end(self.cancelled, FullTextRetry(cancelled=True), failure_cause_text(cause))
            else:
                self._end(self.error, failure_cause_text(cause))
            return
        if outcome.cancelled:
            self._end(self.cancelled, outcome, "")
        else:
            self._end(self.finished, outcome)

    def _transparency_assessor(self) -> Callable[["LiteDocument", str], None]:
        """Analyses a paper's transparency again with its full text.

        Returns:
            The assessment, through the body the review's manager runs; a
            paper with neither a PMID (its own, or a ``pmid-`` id's) nor a
            DOI is left as it is.
        """
        from ..citation_full_texts import discovery_identifiers
        from ..transparency.assessment import (
            assess_document,
            contact_email,
            create_background_analyzer,
            unpaywall_contact_email,
        )

        analyzer = create_background_analyzer(
            contact_email(self.config),
            self.config.pubmed.api_key,
            unpaywall_email=unpaywall_contact_email(self.config),
            core_api_key=self.config.discovery.core_api_key or None,
            elsevier_credentials=ElsevierCredentials.from_config(self.config.discovery),
        )

        def assess(doc: "LiteDocument", text: str) -> None:
            pmid = discovery_identifiers(doc)["pmid"]
            if pmid or doc.doi:
                assess_document(
                    analyzer, self.storage, self.config.transparency,
                    doc.id, pmid, doc.doi, full_text=text,
                )

        return assess

    def cancel(self) -> None:
        """Request cancellation; the retry stops before its next paper."""
        self._cancelled = True


class MoreEvidenceWorker(SingleOutcome, QThread):
    """Background worker for *Find More Evidence* on a reviewed question.

    See :func:`~bmlibrarian_lite.more_evidence.find_more_evidence` for the
    rules. The documents paging the question's own query found come from the
    tab's :class:`IncrementalSearchWorker`; with none, a round of alternative
    queries runs here.

    Signals:
        retractions_screened: Emitted, before the new documents are scored,
            with what the retraction screen left out; not terminal
        progress: Emitted with (current, total, message) along the way
        finished: Emitted with the :class:`MoreEvidence` when complete
        error: Emitted with what to tell the reader when it could not run,
            or failed; the report stands
        cancelled: Emitted with (outcome, error) when a cancel stopped it

    Exactly one of ``finished``, ``error`` and ``cancelled`` ends a run.
    """

    progress = Signal(int, int, str)  # current, total, message
    finished = Signal(object)  # MoreEvidence
    error = Signal(str)
    cancelled = Signal(object, str)  # MoreEvidence, error
    retractions_screened = Signal(str, list)  # run_summary_clause or "", left-out titles

    def __init__(
        self,
        question: str,
        documents: list["LiteDocument"],
        search_shortfalls: list["RetrievalShortfall"],
        config: "LiteConfig",
        storage: "LiteStorage",
        parent: QWidget | None = None,
        retraction_checker: Any = None,
        max_results: int | None = None,
    ) -> None:
        """Initialize the worker.

        Args:
            question: The reviewed research question.
            documents: The new documents paging its own query found, stored
                and linked to it. When none is new and nothing is held over
                or owed, a round of alternative queries runs.
            search_shortfalls: What that paging lost.
            config: The configuration.
            storage: Where the run is read from and written to.
            parent: Optional parent widget.
            retraction_checker: Leaves retracted papers out before scoring;
                ``None`` screens nothing.
            max_results: How many results each alternative query fetches;
                ``None`` fetches the search setting's maximum.
        """
        super().__init__(parent)
        self.question = question
        self.documents = documents
        self.search_shortfalls = search_shortfalls
        self.config = config
        self.storage = storage
        self.retraction_checker = retraction_checker
        self.max_results = max_results
        self._cancelled = False
        # the screen's rows could not be saved: said even when the outcome is lost (#731)
        self._screen_unsaved = False

    def run(self) -> None:
        """Execute it in a background thread."""
        self._run_once(self._find, lambda error: self._end(self.error, self._with_unsaved(error)))

    def _with_unsaved(self, error: str) -> str:
        """*error*, with the screen's not-saved sentence when its rows could not be saved."""
        return f"{error.rstrip()} {SCREEN_NOT_SAVED}" if self._screen_unsaved else error

    def _find(self) -> None:
        """Find more evidence, and end the run."""
        from ..agents import (
            LiteCitationAgent,
            LiteReportingAgent,
            LiteScoringAgent,
            LiteSearchAgent,
        )
        from ..citation_full_texts import full_text_fetcher
        from ..exceptions import SearchFailedError
        from ..full_text_retry import RetryNotPossible
        from ..more_evidence import MoreEvidence, find_more_evidence
        from ..search_failures import format_search_failure_message
        from ..smart_search import (
            SmartSearchContext,
            SmartSearchError,
            SmartSearchRound,
            run_smart_search,
        )

        def should_stop() -> bool:
            return self._cancelled

        def smart_search(context: SmartSearchContext, known: Collection[str]) -> SmartSearchRound:
            return run_smart_search(
                LiteSearchAgent(config=self.config, storage=self.storage),
                self.storage,
                context,
                known,
                asked=True,
                max_results=self.max_results or self.config.search.max_results,
                should_stop=should_stop,
                progress=lambda message: self.progress.emit(0, 0, message),
            )

        def screen_unsaved() -> None:
            self._screen_unsaved = True

        def screen(documents: list["LiteDocument"]) -> RetractionScreen:
            result = screen_with_fallback(self.retraction_checker, documents, should_stop)
            self.retractions_screened.emit(
                run_summary_clause(result) or "", [doc.title for doc in result.excluded]
            )
            return result

        def quality_filter(
            documents: list["LiteDocument"], settings: "QualityFilter"
        ) -> list["LiteDocument"]:
            from ..quality import QualityManager

            passed, _assessments = QualityManager(self.config).filter_documents(
                documents, settings, should_cancel=should_stop
            )
            return passed

        try:
            outcome = find_more_evidence(
                self.question,
                self.storage,
                self.config,
                self.documents,
                self.search_shortfalls,
                smart_search=smart_search,
                screen=screen if self.retraction_checker is not None else None,
                quality_filter=quality_filter,
                scoring_agent=LiteScoringAgent(config=self.config),
                citation_agent=LiteCitationAgent(config=self.config),
                reporting_agent=LiteReportingAgent(config=self.config),
                fetch=full_text_fetcher(self.config),
                assess_transparency=(
                    self._transparency_assessor() if self.config.transparency.enabled else None
                ),
                should_stop=should_stop,
                progress=self.progress.emit,
                on_screen_unsaved=screen_unsaved,
            )
        except (RetryNotPossible, SmartSearchError) as e:
            self._end(self.error, self._with_unsaved(str(e)))
            return
        except SearchFailedError as e:
            # Nothing it lost is kept, and the report stands
            stopped = MoreEvidence(cancelled=True, screen_unsaved=self._screen_unsaved)
            if self._cancelled:
                self._end(self.cancelled, stopped, format_search_failure_message(e))
            else:
                self._end(self.error, self._with_unsaved(format_search_failure_message(e)))
            return
        except Exception as e:
            # The provider's text stays in the log (#330)
            cause = classify_analysis_exception(e)
            logger.exception(f"Find More Evidence failed ({cause.name})")
            stopped = MoreEvidence(cancelled=True, screen_unsaved=self._screen_unsaved)
            if self._cancelled:
                self._end(self.cancelled, stopped, failure_cause_text(cause))
            else:
                self._end(self.error, self._with_unsaved(failure_cause_text(cause)))
            return
        if outcome.cancelled:
            self._end(self.cancelled, outcome, "")
        else:
            self._end(self.finished, outcome)

    def _transparency_assessor(self) -> Callable[["LiteDocument", "str | None"], None]:
        """Analyses a document's transparency, with its full text when one was read.

        Returns:
            The assessment, through the body the review's manager runs.
        """
        from ..citation_full_texts import discovery_identifiers
        from ..transparency.assessment import (
            assess_document,
            contact_email,
            create_background_analyzer,
            unpaywall_contact_email,
        )

        analyzer = create_background_analyzer(
            contact_email(self.config),
            self.config.pubmed.api_key,
            unpaywall_email=unpaywall_contact_email(self.config),
            core_api_key=self.config.discovery.core_api_key or None,
            elsevier_credentials=ElsevierCredentials.from_config(self.config.discovery),
        )

        def assess(doc: "LiteDocument", text: "str | None") -> None:
            assess_document(
                analyzer, self.storage, self.config.transparency,
                doc.id, discovery_identifiers(doc)["pmid"], doc.doi, full_text=text,
            )

        return assess

    def cancel(self) -> None:
        """Request cancellation; it stops before its next step or document."""
        self._cancelled = True
