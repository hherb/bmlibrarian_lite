// BMLibrarian Lite - Biomedical Literature Research Tool
// Copyright (C) 2024-2026 Dr Horst Herb
//
// This program is free software: you can redistribute it and/or modify
// it under the terms of the GNU Affero General Public License as published by
// the Free Software Foundation, either version 3 of the License, or
// (at your option) any later version.
//
// This program is distributed in the hope that it will be useful,
// but WITHOUT ANY WARRANTY; without even the implied warranty of
// MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
// GNU Affero General Public License for more details.
//
// You should have received a copy of the GNU Affero General Public License
// along with this program. If not, see <https://www.gnu.org/licenses/>.

import Foundation
import SwiftData
import BioMedLit
import os.log

/// Orchestrates the fact-checking workflow from claim input to report generation.
///
/// Features:
/// - Batch pagination with user prompts to fetch more documents
/// - Budget tracking (per-run and monthly limits)
/// - Resumable state (persisted after each step)
/// - Progress reporting via callbacks
/// - **Phase 2:** Per-document checkpointing for resumable scoring
/// - **Phase 3:** Cancellation support with graceful termination
@Observable
@MainActor
final class FactCheckWorkflow {
    // MARK: - Dependencies

    private var llmService: LLMService?
    private var pubmedService: BMLPubMedService?
    private let modelContext: ModelContext
    private let modelContainer: ModelContainer
    private let settings: AppSettings

    /// Checkpoint manager for Phase 2 resumable processing.
    private let checkpointManager: CheckpointManager

    /// Error persistence manager for Phase 4 error queue.
    private let errorPersistenceManager: ErrorPersistenceManager

    /// Logger for workflow operations.
    private let logger = Logger(
        subsystem: "com.bmlibrarian.factchecker",
        category: "FactCheckWorkflow"
    )

    // MARK: - State

    private(set) var session: FactCheckSession?
    private(set) var isRunning = false
    private(set) var progressMessage = ""

    /// Whether a stop has been requested and the stopped work has not ended
    /// yet (Phase 3).
    ///
    /// Set by ``cancelFactCheck()`` and by background expiry, before they
    /// cancel ``workflowTask``. It stays set until the stopped work's body
    /// ends, which clears it, as does the start of the next piece of work.
    /// While it is set, whatever the work throws is how its stop surfaced
    /// (``stopRequested``), not a failure.
    private(set) var isCancelling = false

    /// The task running the workflow's current work, which a cancel stops.
    ///
    /// Every entry point that does work runs through
    /// ``runAsWorkflowTask(_:)``, which sets this. It stays set after a
    /// cancel until the task has actually ended, so the next piece of work
    /// can wait for it. A cancelled task stops at its next cancellation
    /// point: requests in flight are abandoned, and no new document is
    /// started.
    private var workflowTask: Task<Void, Never>?

    /// Current search options being used.
    private(set) var currentSearchOptions: SearchOptions?

    /// Set to true when waiting for user decision on fetching more docs.
    private(set) var awaitingUserDecision = false

    /// Message to display when awaiting user decision.
    private(set) var userDecisionPrompt = ""

    /// Set to true when specifically waiting for smart search decision.
    private(set) var awaitingSmartSearchDecision = false

    /// Whether the decision section offers to fetch more documents.
    ///
    /// Only while the search has pages left. A run stopped, or reopened, with
    /// nothing more to fetch carries on with "Proceed with Current".
    var decisionOffersFetchMore: Bool {
        session?.canFetchMoreFromAnyProvider ?? false
    }

    /// Why smart search added nothing, for the screen to show while the session
    /// proceeds: no alternative search could run, or a round the reader asked
    /// for found no new documents (``noNewEvidenceNotice``).
    ///
    /// `nil` when smart search found something or has not run. Generating alternative queries is
    /// the model's work, not a literature source's, so failing at it never ends
    /// the run and records no shortfall: the documents already found and scored
    /// still make a report. The run this notice belongs to keeps it until the
    /// next smart search is attempted (#256).
    private(set) var smartSearchNotice: String?

    /// Shown when a request for more evidence ran alternative queries that found no new documents.
    static let noNewEvidenceNotice =
        "The alternative searches found no documents beyond those already found. The report is unchanged."

    /// What automatic full-text retrieval could not do, for the screen to show.
    ///
    /// `nil` when nothing went wrong. Kept apart from the session's
    /// `errorMessage`, which means the run failed and offers to retry the
    /// report: a paper whose full text could not be had does not fail the run,
    /// because its abstract still makes a report. Each run starts it afresh.
    private(set) var fullTextNotice: String?

    /// What this run's retraction screen left out and could not check, for
    /// the screen to show (the desktop's retraction notice, as plain text).
    ///
    /// Also says when the new status could not be saved with the session (#726).
    /// `nil` when nothing was left out, every paper was checked and saved, and until
    /// a run screens its documents (``screenForRetraction(_:)``). Not a
    /// failure: a check that fails never stops the run.
    private(set) var retractionNotice: String?

    /// A restored session's retraction line (the desktop's `saved_work_line`):
    /// the date of its oldest decided check, and how many could not be checked. Set by
    /// ``restoreForViewing(_:)`` and ``checkRetractionsAgain()``; `nil` for a
    /// run's own session.
    private(set) var retractionSavedWorkLine: String?

    /// Warns that papers the restored session's report cites are now
    /// retracted or under concern (the desktop's `saved_work_warning`); `nil`
    /// when none is. No request is made for it: it reads the stored checks.
    private(set) var retractionSavedWorkWarning: String?

    /// Whether ``checkRetractionsAgain()`` is running, so it is offered once at a time.
    private(set) var isCheckingRetractionsAgain = false

    /// Set by ``cancelCheckAgain()`` until the next *Check again* begins; a stop
    /// asked while it waits behind earlier work is kept for its body. The
    /// badge disables its Cancel by it, since the line changes only once the body runs.
    private(set) var checkAgainStopRequested = false

    /// Whether *Check again*'s own body is the running ``workflowTask``, so
    /// ``cancelCheckAgain()`` cancels it and never a run it waits behind.
    private var checkAgainBodyRunning = false

    /// The sessions some workflow is checking again, process-wide: each window
    /// has its own workflow, so two windows on one session would otherwise ask
    /// every lookup twice and write the same documents' checks (#711).
    private static var sessionsCheckingAgain: Set<UUID> = []

    /// The session this workflow holds in ``sessionsCheckingAgain``, until its
    /// *Check again* ends or is stopped: a stopped check stores nothing, so it
    /// frees the session at once rather than when the work it waits behind ends.
    private var heldCheckAgainSession: UUID?

    /// What this workflow's own last *Check again* added to the saved-work
    /// line and warning, and in which piece of work (``runGeneration``), so a
    /// later redraw keeps it until a restore, a run or another window's stored
    /// check supersedes it (#714).
    private var checkAgainCaveat: (
        generation: Int, note: String, causes: [String], labelled: [String: PaperRetractionCheck]
    )?

    /// Set when another window's *Check again* stored this session's answers
    /// while this one, stopped, still waited to end: its line then shows those
    /// answers without calling them the run's record (#714).
    private var checkAgainStoredElsewhereSinceStop = false

    /// Posted by a workflow (`object`), with the session's id as
    /// `userInfo["session"]`, once its *Check again* has saved its answers, so every other window
    /// showing that session's saved work redraws its line (#714).
    private static let retractionChecksStored = Notification.Name("FactCheckWorkflow.retractionChecksStored")
    // nonisolated(unsafe): written once in init, read again only by deinit (#716)
    @ObservationIgnored nonisolated(unsafe) private var retractionChecksStoredObserver: NSObjectProtocol?
    /// Where both observers are added and removed, and ``retractionChecksStored`` posted.
    private let notificationCenter: NotificationCenter

    /// Shown while the documents about to be scored are checked for retraction.
    static let retractionProgressMessage = "Checking retraction status…"

    /// The retraction check tests inject (``useRetractionCheck(_:)``); `nil`
    /// uses ``productionRetractionCheck()``.
    private var retractionCheck: RetractionCheck?

    /// Counts the pieces of work begun (``runAsWorkflowTask(_:)``), so the
    /// retraction screen knows when a new run starts.
    private var runGeneration = 0

    /// This run's retraction screen so far.
    private var retractionRun = RetractionRun(generation: 0)

    /// The MANTA shadows by the session whose scored papers they judge, with the server
    /// each was made for. A finished run's shadow keeps draining after another session
    /// opens; its results go into its own session (``applyManta(_:token:sessionID:serverURL:)``).
    private var mantaShadows: [UUID: (token: UUID, serverURL: String, shadow: MantaShadow)] = [:]

    /// The MANTA service and server URL tests inject (``useMantaService(_:serverURL:)``);
    /// `nil` uses a ``MantaService`` at the settings' URL.
    private var mantaOverride: (service: MantaJudging, serverURL: String)?

    /// The last MANTA URL refused for not being localhost, so the refusal is logged once.
    private var mantaRefusedURL: String?

    /// What a stop left undone beside a report that stands, for the screen to
    /// show.
    ///
    /// `nil` unless the last piece of work was stopped while a report stood.
    /// Such a stop records no failure, and the session stays completed with
    /// the report it had (``recordStop(of:)``), so without this notice a
    /// fetch the user asked for and the app stopped in the background would
    /// read as one that found nothing new. Each new piece of work clears it.
    private(set) var stopNotice: String?

    /// Which relevant documents carry no transparency rating, for the screen
    /// to show.
    ///
    /// Read from the documents (``Document/unratedTransparencyNotice(in:minScore:)``)
    /// once the session has a report and nothing is running, so a run just
    /// finished and the same session reopened from history say the same
    /// thing, and a study analysed from its detail sheet drops out of it.
    /// `nil` while a run is under way: the pass has not had its say.
    ///
    /// Not the session's `errorMessage`: a document without a badge does not
    /// fail the run, and that slot offers to retry a report that was
    /// generated (#459).
    var transparencyNotice: String? {
        guard !isRunning, let session, session.report != nil else { return nil }
        return Document.unratedTransparencyNotice(
            in: session.documents ?? [], minScore: settings.minScoreThreshold
        )
    }

    /// Analyses one article's transparency from its DOI, PubMed ID and full
    /// text. The workflow's own is ``TransparencyAnalysisService``; tests pass
    /// their own so the pass can run without the network.
    typealias TransparencyAnalysis = (
        _ doi: String?, _ pmid: String?, _ fullText: String?
    ) async throws -> TransparencyResult

    /// Whether this workflow was restored from history.
    ///
    /// When true, the first call to `fetchMoreEvidence()` will refresh pagination
    /// state by re-executing the search from the beginning. This handles expired
    /// server-side cursors and catches any new articles published since the
    /// original search.
    private(set) var isResumedSession = false

    /// Processing errors for Phase 4 error queue UI (transient, not persisted).
    ///
    /// Populated during scoring/citation phases when document processing fails.
    /// Used by `EnhancedScoredDocumentsView` to display the error queue.
    private(set) var processingErrors: [TransientErrorEntry] = []

    /// Whether the workflow was paused due to app backgrounding and waits on
    /// the user to resume.
    ///
    /// Set when background time expired during a run that had no report yet.
    /// When true, the UI shows a banner allowing the user to resume. Beside a
    /// report that stands there is nothing to resume, so it stays false and
    /// ``stopNotice`` says what the stop left undone.
    private(set) var wasPausedByBackground = false

    /// Observer token for background expiration notification.
    @ObservationIgnored nonisolated(unsafe) private var backgroundExpirationObserver: NSObjectProtocol?

    /// The structured query parsed from LLM response.
    ///
    /// Stored in memory (not persisted) so we can rebuild provider-specific
    /// queries during the workflow. This enables proper query translation
    /// between PubMed and Europe PMC syntax.
    private var structuredQuery: StructuredQuery?

    /// Whether the claim is searched in its own words, because the model gave
    /// no usable query (#843). The query's record carries it to the reader
    /// (``initialQueryRecord(_:provider:documentIDs:totalHits:)``).
    ///
    /// In memory only, like ``structuredQuery``: a later page run after a
    /// restart joins the record that already says so.
    private(set) var claimSearched = false

    // MARK: - Callbacks

    var onProgress: ((WorkflowStep, String) -> Void)?
    var onNeedMoreDocuments: ((Int, Int, Int) -> Void)?  // (relevant, needed, available)
    var onComplete: ((EvidenceReport) -> Void)?
    var onError: ((Error) -> Void)?
    var onBudgetExceeded: ((String) -> Void)?
    var onSmartSearchActivated: ((String) -> Void)?  // Alternative query message
    var onCancelled: ((Int, Int) -> Void)?  // (scored, remaining) - Phase 3
    var onScoringError: ((String, String, String) -> Void)?  // (pmid, step, message) - Phase 4

    // MARK: - Computed Properties (Phase 3)

    /// Whether the current workflow can be cancelled.
    ///
    /// Returns true when the workflow is actively running and not already
    /// in the process of being cancelled.
    var canCancel: Bool {
        isRunning && !isCancelling
    }

    /// Clear the background paused state without resuming.
    ///
    /// Called when user dismisses the background banner without resuming.
    /// Clears the UI state but preserves the session for later resumption.
    func clearBackgroundPausedState() {
        wasPausedByBackground = false
    }

    // MARK: - Monthly Usage Tracking

    private var monthlyUsedUSD: Double = 0

    // MARK: - Initialization

    /// Create a fact-check workflow.
    ///
    /// - Parameters:
    ///   - modelContext: SwiftData model context for persistence.
    ///   - modelContainer: SwiftData model container (required for checkpointing).
    ///   - settings: App settings for configuration.
    ///   - notificationCenter: Where the workflow observes and posts; `.default`
    ///     but in tests.
    init(
        modelContext: ModelContext, modelContainer: ModelContainer, settings: AppSettings = .shared,
        notificationCenter: NotificationCenter = .default
    ) {
        self.notificationCenter = notificationCenter
        self.modelContext = modelContext
        self.modelContainer = modelContainer
        self.settings = settings
        self.checkpointManager = CheckpointManager(modelContainer: modelContainer)
        self.errorPersistenceManager = ErrorPersistenceManager(modelContainer: modelContainer)
        setupBackgroundObservers()
    }

    /// Removes the two notification observers ``setupBackgroundObservers()``
    /// added. Views make a new workflow on every restore, so without this each
    /// one left its blocks in the notification center for the life of the
    /// process (#716).
    deinit {
        for token in [backgroundExpirationObserver, retractionChecksStoredObserver].compactMap({ $0 }) {
            notificationCenter.removeObserver(token)
        }
    }

    /// Set up observers for background lifecycle notifications.
    ///
    /// Listens for `.backgroundTaskExpiring` to save state immediately
    /// before the app is suspended.
    private func setupBackgroundObservers() {
        backgroundExpirationObserver = notificationCenter.addObserver(
            forName: .backgroundTaskExpiring,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                await self?.handleBackgroundExpiration()
            }
        }
        retractionChecksStoredObserver = notificationCenter.addObserver(
            forName: Self.retractionChecksStored,
            object: nil,
            queue: .main
        ) { [weak self] notification in
            let poster = (notification.object as AnyObject?).map(ObjectIdentifier.init)
            guard let id = notification.userInfo?["session"] as? UUID else { return }
            // posted on the main actor, so the line is redrawn before the poster's own
            MainActor.assumeIsolated { self?.otherCheckAgainStored(session: id, by: poster) }
        }
    }

    /// Redraws the saved-work line when another workflow's *Check again* has
    /// saved its answers for this session: they supersede this workflow's own
    /// caveat, and a refusal's note (#714). A window showing no saved line is
    /// left alone (a run clears it), and a *Check again* still under way here
    /// draws its own when it ends.
    private func otherCheckAgainStored(session id: UUID, by poster: ObjectIdentifier?) {
        guard poster != ObjectIdentifier(self), session?.id == id, retractionSavedWorkLine != nil else { return }
        guard !isCheckingRetractionsAgain else {
            // only a stopped one frees the session, so only it can be overtaken
            if checkAgainStopRequested { checkAgainStoredElsewhereSinceStop = true }
            return
        }
        checkAgainCaveat = nil
        showSavedRetraction()
    }

    /// Handle background task expiration.
    ///
    /// Called when iOS is about to suspend the app. Stops a running *Check
    /// again* (``cancelCheckAgain()``, recording no stop on the session), then
    /// the work under way, saving the session at once, as ``cancelFactCheck()``
    /// does (``stopWork(_:)``). The workflow shows itself as paused, offering to
    /// resume, only when the session waits on the user: beside a report that
    /// stands there is nothing to resume, and ``stopNotice`` says what the
    /// stop left undone.
    private func handleBackgroundExpiration() async {
        // Check again is no run: it stops, storing nothing, and records no stop on the session
        cancelCheckAgain()
        guard let session = session, let counts = stopWork(.background) else { return }

        logger.info("Background expiring - saved state for session \(session.id)")

        // Notify BackgroundTaskManager that work is paused
        await BackgroundTaskManager.shared.setActiveWork(false)

        onCancelled?(counts.scored, counts.remaining)
    }

    /// Create a fact-check workflow using just the model context.
    ///
    /// This convenience initializer extracts the model container from the context.
    /// Use this when you only have access to the model context.
    ///
    /// - Parameters:
    ///   - modelContext: SwiftData model context for persistence.
    ///   - settings: App settings for configuration.
    convenience init(modelContext: ModelContext, settings: AppSettings = .shared) {
        // Extract the model container from the context
        // Note: This requires iOS 17+ / macOS 14+
        self.init(
            modelContext: modelContext,
            modelContainer: modelContext.container,
            settings: settings
        )
    }

    // MARK: - Main Entry Points

    /// Start a new fact-check for the given claim.
    ///
    /// - Parameters:
    ///   - claim: The medical claim to fact-check.
    ///   - searchOptions: Search configuration (provider, preprints, etc.).
    func startFactCheck(claim: String, searchOptions: SearchOptions? = nil) async {
        await runAsWorkflowTask { [weak self] in
            await self?.startFactCheckWork(claim: claim, searchOptions: searchOptions)
        }
    }

    /// The work of ``startFactCheck(claim:searchOptions:)``, run as ``workflowTask`` so a cancel reaches it.
    private func startFactCheckWork(claim: String, searchOptions: SearchOptions?) async {
        // A new claim answers for itself: the last run's notices are not this run's
        smartSearchNotice = nil
        retractionNotice = nil
        retractionSavedWorkLine = nil
        retractionSavedWorkWarning = nil

        // Initialize services
        do {
            llmService = try LLMService.create(from: settings)
            pubmedService = BMLPubMedService.create(from: settings)
        } catch {
            onError?(error)
            return
        }

        // Store search options (use settings defaults if not provided)
        self.currentSearchOptions = searchOptions ?? settings.buildSearchOptions()

        // Load monthly usage
        await loadMonthlyUsage()

        // Check monthly budget
        if monthlyUsedUSD >= settings.monthlyBudgetUSD {
            onBudgetExceeded?("Monthly budget of \(CostCalculator.formatCost(settings.monthlyBudgetUSD)) exceeded")
            return
        }

        // Create new session
        let newSession = FactCheckSession(claim: claim)
        newSession.modelName = settings.llmModel
        newSession.providerName = settings.selectedProvider.displayName
        newSession.searchProvider = currentSearchOptions?.provider.rawValue
        newSession.includePreprints = currentSearchOptions?.includePreprints ?? false
        modelContext.insert(newSession)
        try? modelContext.save()

        self.session = newSession

        await runWorkflow()
    }

    /// Resume an existing session and continue the workflow.
    ///
    /// This method resumes the workflow from where it left off, which is appropriate
    /// when the user wants to continue processing (e.g., fetch more documents).
    func resumeSession(_ session: FactCheckSession) async {
        await runAsWorkflowTask { [weak self] in
            await self?.resumeSessionWork(session)
        }
    }

    /// The work of ``resumeSession(_:)``, run as ``workflowTask`` so a cancel reaches it.
    private func resumeSessionWork(_ session: FactCheckSession) async {
        // Initialize services
        do {
            llmService = try LLMService.create(from: settings)
            pubmedService = BMLPubMedService.create(from: settings)
        } catch {
            onError?(error)
            return
        }

        await loadMonthlyUsage()
        self.session = session

        await runWorkflow()
    }

    /// Restore a session for viewing without running the workflow.
    ///
    /// This method loads an existing session so its data (claim, documents, report)
    /// can be displayed in the UI, without triggering any new processing.
    /// Use this when the user taps a history item to review past results.
    ///
    /// If the session was in the `awaitingUserDecision` state when the app was
    /// terminated, this state is restored so the user sees the decision prompt
    /// and can continue the workflow.
    ///
    /// - Parameter session: The fact-check session to restore for viewing.
    func restoreForViewing(_ session: FactCheckSession) {
        self.session = session
        // the last run's retraction screen is not this session's
        retractionNotice = nil
        runGeneration += 1
        // Initialize services lazily - only if user triggers new actions
        isRunning = false
        progressMessage = ""

        // Mark as resumed so fetchMoreEvidence will refresh pagination state
        isResumedSession = true

        // Restore search options from session if available
        if let providerRaw = session.searchProvider,
           let provider = SearchProvider(rawValue: providerRaw) {
            currentSearchOptions = SearchOptions(
                provider: provider,
                includePreprints: session.includePreprints
            )
        } else {
            // Legacy sessions without provider - default to PubMed
            currentSearchOptions = SearchOptions(
                provider: .pubmed,
                includePreprints: session.includePreprints
            )
        }

        // Restore awaitingUserDecision state if the session was paused waiting for input
        if session.currentStep == .awaitingUserDecision {
            awaitingUserDecision = true
            // Rebuild the decision prompt based on current session state
            let relevant = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count
            let needed = settings.minRelevantDocuments
            let available = session.estimatedRemainingResults

            // Check if smart search is available but hasn't been tried
            if !session.smartSearchEnabled && relevant < smartSearchThreshold {
                awaitingSmartSearchDecision = true
                userDecisionPrompt = "Found \(relevant) relevant document(s). Minimum is \(needed). Would you like to try smart search with alternative queries?"
            } else if available > 0 {
                awaitingSmartSearchDecision = false
                userDecisionPrompt = "Found \(relevant) relevant document(s). Minimum is \(needed). Fetch \(min(settings.batchSize, available)) more?"
            } else {
                // Nothing more to fetch. The decision left is to carry on with
                // what was found: hidden, a run stopped here could never reach
                // its report
                awaitingSmartSearchDecision = false
                userDecisionPrompt = "Found \(relevant) relevant document(s). No more can be fetched. Proceed with Current continues to the report."
            }
        } else {
            awaitingUserDecision = false
            awaitingSmartSearchDecision = false
            userDecisionPrompt = ""
        }

        // Phase 4: Load persisted errors
        loadPersistedErrors()

        showSavedRetraction()
    }

    /// Checks every document of the restored session for retraction again
    /// (the desktop's *Check again*), storing each answer by
    /// ``Document/takeRetractionChecks(_:fresh:)``, which keeps a decided check over
    /// an outage. The run's snapshot, and so the
    /// report, is never rewritten: ``retractionSavedWorkLine`` and
    /// ``retractionSavedWorkWarning`` say what changed, and the warning
    /// suggests re-running the question. A check that fails, or is stopped,
    /// stores nothing and says the run's record stands, still warning of a
    /// paper its label retracts (#673, #675). ``cancelCheckAgain()`` stops it.
    /// It is refused, and the line says so, while another workflow checks the
    /// same session again (#711); a stopped one no longer counts.
    func checkRetractionsAgain() async {
        guard !isCheckingRetractionsAgain else { return }
        if let id = session?.id {
            guard Self.sessionsCheckingAgain.insert(id).inserted else {
                logger.info("Retraction check again refused: another window is checking this session again")
                showSavedRetractionKeepingCaveat(RetractionText.checkAgainElsewhere)
                return
            }
            heldCheckAgainSession = id
        }
        defer { releaseCheckAgainSession() }
        // set before the wait for earlier work, so a second tap meanwhile stops at the guard above
        isCheckingRetractionsAgain = true
        checkAgainStopRequested = false
        checkAgainStoredElsewhereSinceStop = false
        defer { isCheckingRetractionsAgain = false }
        await runAsWorkflowTask { [weak self] in
            await self?.checkRetractionsAgainWork()
        }
    }

    /// Stops a running *Check again* (its Cancel, and background expiry,
    /// #654): it stores nothing, and the line says it was stopped. A run it
    /// waits behind is not touched; that one has its own stop (``cancelFactCheck()``).
    ///
    /// Every view that replaces or clears its workflow calls this on the
    /// outgoing one first (#708), as Android's `beginRetractionRun()` cancels
    /// `checkAgainJob`: no Cancel reaches a replaced workflow, and restoring the
    /// same session again could check it twice at once. Keep the call at any
    /// new site that swaps the workflow. A window that closes calls it too (#711).
    func cancelCheckAgain() {
        guard isCheckingRetractionsAgain, !checkAgainStopRequested else { return }
        checkAgainStopRequested = true
        releaseCheckAgainSession()
        if checkAgainBodyRunning { workflowTask?.cancel() }
    }

    /// Frees the session this workflow holds for *Check again*, once: only its
    /// own hold, never one another workflow took after a stop freed it.
    private func releaseCheckAgainSession() {
        guard let id = heldCheckAgainSession else { return }
        Self.sessionsCheckingAgain.remove(id)
        heldCheckAgainSession = nil
    }

    /// The work of ``checkRetractionsAgain()``, run as ``workflowTask`` so it never overlaps a run.
    private func checkRetractionsAgainWork() async {
        guard let session else { return }
        // as every body does: a flag an earlier stop left must not discard this check's answers
        isCancelling = false
        checkAgainBodyRunning = true
        defer { checkAgainBodyRunning = false }
        let documents = session.documents ?? []
        // one paper per paper key, from every document's evidence (#688)
        let papers = RetractionPaper.merged(documents.map(\.retractionPaper))
        // nothing is stored, but the paper's label (any of its records') still retracts (#673, #675)
        let standing = { [self] in
            // only cancelCheckAgain()'s stop reads as one; a cancellation nobody asked for is a failure
            let note = checkAgainStoredElsewhereSinceStop ? ""
                : checkAgainStopRequested ? RetractionText.checkAgainStopped : RetractionText.checkAgainFailed
            if checkAgainStopRequested { logger.info("Retraction check again stopped; nothing stored") }
            showCheckAgainResult(note: note, labelled: Self.labelRetractions(documents, papers))
        }
        // stopped while it waited behind earlier work
        if checkAgainStopRequested { standing(); return }
        retractionSavedWorkLine = RetractionText.checkingAgainLine

        let checks: [RetractionPaper: PaperRetractionCheck]
        do {
            checks = try await (retractionCheck ?? productionRetractionCheck())(Self.distinct(papers))
        } catch {
            if !stopRequested { logger.warning("Retraction check again failed: \(error.localizedDescription)") }
            standing()
            return
        }
        // a stop the check did not throw for stores nothing either
        if stopRequested || checkAgainStopRequested { standing(); return }
        let adopted = adoptSharedRetractionChecks(documents)
        _ = Document.takeRetractionChecks(documents, fresh: papers.map { checks[$0] })
        if adopted { shareRetractionChecks(documents) }
        var unsaved = ""
        do {
            try modelContext.save()
            notificationCenter.post(
                name: Self.retractionChecksStored, object: self, userInfo: ["session": session.id])
        } catch {
            // shortcut: said on this view only, not on a later reopen as the desktop's
            // _unsaved_rechecks does; a later save elsewhere may still keep the answers
            logger.error("Retraction check again's answers could not be saved: \(error.localizedDescription)")
            unsaved = RetractionText.checkAgainNotSaved
        }

        // a decided check kept over an unchecked answer: no source could be reached for it
        let rows = Self.savedWorkChecks(session, documents, run: session.retractionSnapshot()).checks
        let missed = zip(documents, papers).compactMap { document, paper -> (paper: RetractionPaper, check: PaperRetractionCheck?)? in
            guard let check = checks[paper], check.isUnchecked, rows[document.id].map({ !$0.isUnchecked }) == true
            else { return nil }
            return (paper: paper, check: check)
        }
        // the papers whose row stays unchecked, with this check's answers for them
        let still = zip(documents, papers).compactMap { document, paper -> (paper: RetractionPaper, check: PaperRetractionCheck?)? in
            guard rows[document.id]?.isUnchecked == true, let check = checks[paper] else { return nil }
            return (paper: paper, check: check)
        }
        // a row this check never reached has no cause: the count alone, as on a reopen, never others' causes
        let causes = still.count == rows.values.filter(\.isUnchecked).count
            ? RetractionText.uncheckedCauses(still, failed: []) : []
        let again = RetractionText.notCheckedAgainClause(
            missed.count, causes: RetractionText.uncheckedCauses(missed, failed: []))
        showCheckAgainResult(note: again + unsaved, causes: causes)
    }

    /// Shows what this *Check again* found, remembering its clause, causes and
    /// label retractions as ``checkAgainCaveat`` for later redraws (#714).
    private func showCheckAgainResult(
        note: String, causes: [String] = [], labelled: [String: PaperRetractionCheck] = [:]
    ) {
        checkAgainCaveat = (runGeneration, note, causes, labelled)
        showSavedRetraction(note: note, causes: causes, labelled: labelled)
    }

    /// Redraws the saved-work line with `note` added, keeping this workflow's
    /// own last *Check again* caveat while it stands (not after a restore, later
    /// work, or another window's stored check).
    private func showSavedRetractionKeepingCaveat(_ note: String) {
        guard let caveat = checkAgainCaveat, caveat.generation == runGeneration else {
            return showSavedRetraction(note: note)
        }
        showSavedRetraction(note: caveat.note + note, causes: caveat.causes, labelled: caveat.labelled)
    }

    /// The retractions each document's paper label decides, by `Document.id`:
    /// what a failed or stopped *Check again* still warns of (#673, #675).
    private static func labelRetractions(
        _ documents: [Document], _ papers: [RetractionPaper]
    ) -> [String: PaperRetractionCheck] {
        let now = Date()
        var labelled: [String: PaperRetractionCheck] = [:]
        for (document, paper) in zip(documents, papers) {
            let check = PaperRetractionCheck.failed(for: paper, at: now)
            if check.isRetracted { labelled[document.id] = check }
        }
        return labelled
    }

    /// `papers` without repeats, in order: a paper two documents share is asked about once (#688).
    private static func distinct(_ papers: [RetractionPaper]) -> [RetractionPaper] {
        var seen: Set<RetractionPaper> = []
        return papers.filter { seen.insert($0).inserted }
    }

    /// The scored documents' ids (the report's rule, #657): a run's papers, with a snapshot row or not (#684).
    private static func scoredIDs(_ documents: [Document]) -> Set<String> {
        Set(documents.filter { $0.relevanceScore != nil }.map(\.id))
    }

    /// The checks the saved-work line is read from: the run's, as
    /// ``RetractionSavedWork/recheckedChecks(run:stored:scored:)`` lays the
    /// stored ones over them, or, over a snapshot this build cannot read at
    /// all, the scored and cited papers' stored checks (the desktop's #727 rule, #733).
    ///
    /// A paper whose own entry cannot be read is left out of the checks (it
    /// is counted as "could not be read", #727), never given a stand-in.
    ///
    /// - Returns: The checks by `Document.id`, and whether the run's record could not be read.
    private static func savedWorkChecks(
        _ session: FactCheckSession, _ documents: [Document], run: [String: PaperRetractionCheck]
    ) -> (checks: [String: PaperRetractionCheck], unreadRecord: Bool) {
        let stored = storedRetractionChecks(documents)
        guard run.isEmpty, session.retractionSnapshotUnread() else {
            let unread = session.retractionSnapshotUnreadIDs()
            return (RetractionSavedWork.recheckedChecks(
                run: run, stored: stored, scored: scoredIDs(documents).subtracting(unread)), false)
        }
        let cited = documents.filter { !($0.citations ?? []).isEmpty }.map(\.id)
        return (RetractionSavedWork.unreadRunChecks(stored: stored, papers: scoredIDs(documents).union(cited)), true)
    }

    /// Each document's stored retraction check, by `Document.id`.
    private static func storedRetractionChecks(_ documents: [Document]) -> [String: PaperRetractionCheck] {
        Dictionary(documents.compactMap { doc in doc.retractionCheck.map { (doc.id, $0) } }) { _, new in new }
    }

    /// Sets ``retractionSavedWorkLine`` from the run's snapshot and the
    /// session's stored checks, and ``retractionSavedWorkWarning`` for the
    /// cited papers whose standing check, this session's or another's for the
    /// same paper, warns where the run did not.
    ///
    /// - Parameters:
    ///   - note: A clause to add to the line (a failed or partial *Check again*);
    ///     over a record that could not be read, said by ``RetractionText/overUnreadRecord(_:)``.
    ///   - causes: Why papers stay unchecked, by *Check again*'s answers; none on a plain reopen.
    ///   - labelled: A failed *Check again*'s label retractions by `Document.id`,
    ///     which warn though nothing stored them.
    private func showSavedRetraction(
        note: String = "", causes: [String] = [], labelled: [String: PaperRetractionCheck] = [:]
    ) {
        guard let session else { return }
        let documents = session.documents ?? []
        let run = session.retractionSnapshot()
        let (rows, unreadRecord) = Self.savedWorkChecks(session, documents, run: run)
        // the line is then the stored checks or "could not be read", never the run's record (#733)
        var note = unreadRecord ? RetractionText.overUnreadRecord(note) : note
        let cited = documents.filter { !($0.citations ?? []).isEmpty }
        var latest: [String: PaperRetractionCheck] = [:]
        // unparsed is not absent: a row this build cannot read may hold a retraction
        var unread = documents.contains { $0.retractionCheckJSON != nil && $0.retractionCheck == nil }
        if unread { logger.warning("A stored retraction check of this session could not be read") }
        do {
            let found = try standingRetractionChecks(for: cited)
            latest = found.checks
            unread = unread || found.unread
        } catch {
            // not knowing is not "no change": the session's own checks still warn, and the line says so
            logger.warning("Could not read the stored retraction checks: \(error.localizedDescription)")
            latest = Self.storedRetractionChecks(cited)
            unread = true
        }
        if unread { note += RetractionText.storedChecksUnread }
        // a stored retraction keeps its own notice
        latest.merge(labelled) { stored, label in
            stored.isRetracted ? stored : label
        }
        // a snapshot this build cannot read, with nothing else to show, is unread, never "never checked" (#662)
        retractionSavedWorkLine = (rows.isEmpty && unreadRecord
            ? RetractionText.statusUnread
            : RetractionText.savedWorkLine(
                Array(rows.values), causes: causes,
                unread: unreadRecord ? 0 : session.retractionSnapshotUnreadIDs().count)) + note
        let changed = RetractionSavedWork.changedSinceRun(run: run, latest: latest, cited: cited.map(\.id))
        let byID = Dictionary(cited.map { ($0.id, $0) }) { first, _ in first }
        retractionSavedWorkWarning = RetractionText.savedWorkWarning(changed.compactMap { id in
            guard let document = byID[id], let check = latest[id] else { return nil }
            return (title: document.title, check: check)
        })
    }

    /// The standing check of each document's paper: the readable ones of its
    /// own copy and its ``RetractionCheckRecord``s, which any session may
    /// have written, ``RetractionCheckRecord/merged(_:check:)`` as the screen
    /// merges readable checks (#693). A record this build cannot read only
    /// sets `unread`, for the saved-work note. No request is made.
    ///
    /// - Parameter documents: The documents to look up.
    /// - Returns: Checks by `Document.id` (a document with none has no
    ///   entry), and whether a stored check of the same papers could not be read.
    /// - Throws: When the store cannot be read.
    private func standingRetractionChecks(
        for documents: [Document]
    ) throws -> (checks: [String: PaperRetractionCheck], unread: Bool) {
        let records = try RetractionCheckRecord.byKey(
            Set(documents.compactMap(\.retractionPaper.paperKey)), in: modelContext)
        var unread = false
        var out: [String: PaperRetractionCheck] = [:]
        for document in documents {
            var checks = [document.retractionCheck].compactMap { $0 }
            for record in document.retractionPaper.paperKey.flatMap({ records[$0] }) ?? [] {
                guard let check = RetractionCheckRecord.check(record.checkJSON) else {
                    logger.warning("A stored retraction check for a cited paper could not be read")
                    unread = true
                    continue
                }
                checks.append(check)
            }
            out[document.id] = RetractionCheckRecord.merged(checks) { $0 }
        }
        return (out, unread)
    }

    /// Refreshes pagination state by re-executing the search from the beginning.
    ///
    /// When resuming a session after a long period, server-side cursors (especially
    /// for Europe PMC) may have expired. This method re-fetches results from the
    /// start, deduplicates against existing documents, and updates the pagination
    /// state for subsequent fetches.
    ///
    /// Only new documents (not already in the session) are added and will need
    /// scoring. The method updates the session's cursor/offset to the correct
    /// position for fetching additional results beyond the original set.
    ///
    /// **It records no shortfall.** The pages it re-walks are the ones the
    /// session already holds documents from, so what they lose was already
    /// recorded by the search that first read them: recording it again would
    /// add the same records to the count on every resume. A re-walk that fails
    /// now loses nothing either — those documents are already in the session —
    /// so it stops where it got to and leaves paging behind it. Finding no new
    /// document is this method's ordinary outcome, not a failed search; the
    /// fetch that follows it decides that, against a page asked for more (#256).
    ///
    /// - Returns: Number of new documents found during the refresh.
    /// - Throws: `SearchError` if no query is available, ``BudgetError`` if the
    ///   budget is spent, `CancellationError`, or a network error. Also
    ///   ``BioMedLit/DamagedShortfallRecordError`` when what earlier searches
    ///   lost cannot be read, which stops the session before it searches.
    private func refreshPaginationState() async throws -> Int {
        guard let session = session else { return 0 }

        // Refuse to search before a damaged record of what earlier searches lost has been read
        _ = try session.retrievalShortfalls()

        let existingCount = session.documents?.count ?? 0
        var newDocumentsFound = 0
        var addedIDs: [String] = []
        var lastProvider: SearchProvider?
        var continuation: SearchContinuation?
        var lastPage: UnifiedSearchResult?
        var covered = 0

        // Get query string - required for refresh
        guard let queryString = session.pubmedQuery else {
            throw SearchError.invalidConfiguration("No query available for pagination refresh")
        }

        // Re-fetch until the paging position covers every document already held,
        // so the next fetch returns documents this session has not seen
        while covered < existingCount {
            // Check budget before each batch
            try checkBudget()

            var options = currentSearchOptions ?? settings.buildSearchOptions()
            options.maxResults = settings.batchSize
            options.batchNumber = session.batchesFetched + 1
            options.continuation = continuation

            updateProgress(.fetchingMoreEvidence,
                "Refreshing search state (offset \(covered)/\(existingCount))...")

            let result = try await SearchServiceFactory.search(
                query: queryString,
                options: options,
                settings: settings
            )
            if !result.shortfalls.isEmpty {
                // Not recorded: see this method's note. Logged so a re-walk that
                // keeps failing is visible, since it leaves paging behind it.
                logger.warning(
                    "Refreshing the search state lost \(result.shortfalls.count) record(s) of ground already covered; paging stops where the re-walk reached"
                )
            }
            lastPage = result

            for article in articlesNotYetHeld(result.articles, by: session) {
                let document = Document(
                    pmid: article.pmid,
                    title: article.title,
                    abstract: article.abstract,
                    authors: article.authors,
                    batchNumber: session.batchesFetched + 1,
                    resultPosition: article.resultPosition
                )
                document.applySearchMetadata(article, provider: result.provider)
                document.session = session

                modelContext.insert(document)
                newDocumentsFound += 1
                addedIDs.append(document.id)
            }
            lastProvider = options.provider

            covered = max(covered + result.articles.count, result.fetchedCount)

            // A page that failed stops the refresh with the documents it found,
            // rather than paging on over records nobody has seen (#256)
            if !result.shortfalls.isEmpty || result.articles.isEmpty || !result.hasMore {
                break
            }
            continuation = nextContinuation(after: result)
        }

        if let lastPage {
            applyPaging(from: lastPage, to: session)
        }
        if let lastPage, let lastProvider {
            // What the re-walk found counts for the query it re-walked
            session.recordSearchQuery(
                initialQueryRecord(
                    queryString, provider: lastProvider, documentIDs: addedIDs, totalHits: lastPage.totalCount
                )
            )
        }
        if newDocumentsFound > 0 {
            session.documentsFound += newDocumentsFound
        }
        try? modelContext.save()

        return newDocumentsFound
    }

    /// Where the next page continues from, after a page.
    ///
    /// A provider with no next page is left out, so it is not asked for one.
    ///
    /// - Parameter result: The page just searched.
    /// - Returns: Where each provider's paging goes next.
    private func nextContinuation(after result: UnifiedSearchResult) -> SearchContinuation {
        var pubMed: PubMedContinuation?
        if let state = result.pubMedPagination, state.hasMore {
            pubMed = PubMedContinuation(offset: state.nextOffset, totalResults: state.totalCount)
        }
        var europePMC: EuropePMCContinuation?
        if let state = result.europePMCPagination, state.hasMore, let cursor = state.nextCursor {
            europePMC = EuropePMCContinuation(
                cursor: cursor,
                totalResults: state.totalCount,
                recordsReceived: state.recordsReceived
            )
        }
        return SearchContinuation(pubMed: pubMed, europePMC: europePMC)
    }

    /// User approved fetching more documents.
    func continueWithMoreDocuments() async {
        await runAsWorkflowTask { [weak self] in
            await self?.continueWithMoreDocumentsWork()
        }
    }

    /// The work of ``continueWithMoreDocuments()``, run as ``workflowTask`` so a cancel reaches it.
    private func continueWithMoreDocumentsWork() async {
        guard await ensureServices() else { return }
        awaitingUserDecision = false
        awaitingSmartSearchDecision = false
        userDecisionPrompt = ""

        guard let session = session else { return }
        session.currentStep = .searchingPubMed
        try? modelContext.save()

        await runWorkflow()
    }

    /// Builds the language model and PubMed services from the user's
    /// settings when the workflow has none, and reads the month's spending.
    ///
    /// A workflow restored from history has neither until the user acts.
    /// The decision's entry points never built them, so "Proceed with
    /// Current" on a reopened session passed every step without a model,
    /// each step returning at once, and recorded the session as completed
    /// with no report.
    ///
    /// - Returns: Whether the services are ready. When they cannot be built
    ///   the error has been logged and reported through ``onError``.
    private func ensureServices() async -> Bool {
        guard llmService == nil || pubmedService == nil else { return true }
        do {
            if llmService == nil {
                llmService = try LLMService.create(from: settings)
            }
            if pubmedService == nil {
                pubmedService = BMLPubMedService.create(from: settings)
            }
        } catch {
            logger.error("Could not build the workflow's services: \(error.localizedDescription)")
            onError?(error)
            return false
        }
        await loadMonthlyUsage()
        return true
    }

    /// User declined fetching more documents - proceed with current results.
    func proceedWithCurrentDocuments() async {
        await runAsWorkflowTask { [weak self] in
            await self?.proceedWithCurrentDocumentsWork()
        }
    }

    /// The work of ``proceedWithCurrentDocuments()``, run as ``workflowTask`` so a cancel reaches it.
    private func proceedWithCurrentDocumentsWork() async {
        guard await ensureServices() else { return }
        awaitingUserDecision = false
        awaitingSmartSearchDecision = false
        userDecisionPrompt = ""

        guard let session = session else { return }

        session.currentStep = Self.stepToProceedFrom(
            hasDocuments: !(session.documents ?? []).isEmpty,
            hasQuery: session.pubmedQuery != nil
        )
        try? modelContext.save()

        await runWorkflow()
    }

    /// Where "Proceed with Current" carries a run on from.
    ///
    /// Normally the citations: the documents are found and scored, and
    /// extraction first scores any a stop left unscored. A run stopped before
    /// it found any documents has nothing to proceed with, so it goes back to
    /// the step it stopped in: the search, or, without a query, the claim.
    ///
    /// - Parameters:
    ///   - hasDocuments: Whether the session holds any document.
    ///   - hasQuery: Whether the claim has been turned into a query.
    /// - Returns: The step to set before running the workflow.
    static func stepToProceedFrom(hasDocuments: Bool, hasQuery: Bool) -> WorkflowStep {
        if hasDocuments { return .extractingCitations }
        return hasQuery ? .searchingPubMed : .idle
    }

    /// User chose to continue with smart search (alternative queries).
    ///
    /// This method triggers smart search to generate alternative queries
    /// when the initial search didn't find enough relevant documents.
    func continueWithSmartSearch() async {
        await runAsWorkflowTask { [weak self] in
            await self?.continueWithSmartSearchWork()
        }
    }

    /// The work of ``continueWithSmartSearch()``, run as ``workflowTask`` so a cancel reaches it.
    private func continueWithSmartSearchWork() async {
        guard await ensureServices() else { return }
        awaitingUserDecision = false
        awaitingSmartSearchDecision = false
        userDecisionPrompt = ""

        guard let session = session else { return }

        isRunning = true
        isCancelling = false
        forgetLastStop(of: session)

        do {
            // Phase 3: Check for cancellation before starting
            try Task.checkCancellation()

            session.currentStep = .fetchingMoreEvidence
            try? modelContext.save()

            updateProgress(.fetchingMoreEvidence, "Generating alternative search queries...")

            // Execute smart search with alternative queries
            try await executeSmartSearch(askedForMoreEvidence: true)

            // Check if we found enough documents after smart search
            let relevantCount = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count
            if relevantCount >= settings.minRelevantDocuments {
                // Proceed to citation extraction
                session.currentStep = .extractingCitations
                try? modelContext.save()

                await runWorkflow()
            } else if session.canFetchMoreFromAnyProvider {
                // Still not enough, but more documents available
                awaitingUserDecision = true
                userDecisionPrompt = "Found \(relevantCount) relevant document(s) after smart search. Fetch more documents or proceed with current results?"
                isRunning = false
            } else {
                // No more options, proceed with what we have
                session.currentStep = .extractingCitations
                try? modelContext.save()

                await runWorkflow()
            }

        } catch where stopRequested {
            // Recorded as the stop was requested, and again as the work ends
            // (settleStop); checkpoints keep what was scored (Phase 2)
        } catch {
            let reported = userFacing(error)
            session.currentStep = .failed
            session.errorMessage = reported.localizedDescription
            session.stopReason = .apiError
            try? modelContext.save()
            onError?(reported)
        }

        isRunning = false
        isCancelling = false
    }

    /// Cancel the current workflow (legacy method, use cancelFactCheck() instead).
    ///
    /// This method is kept for backward compatibility but delegates to
    /// `cancelFactCheck()` which provides Phase 3 cancellation support.
    func cancel() {
        cancelFactCheck()
    }

    /// Cancel the current fact-check operation (Phase 3).
    ///
    /// Reaches whatever the workflow is doing once the work has marked itself
    /// running — a new run, a resumed one, fetching more evidence, retrying
    /// the report or smart search — because each runs as ``workflowTask``
    /// (#462). Already-scored documents are preserved via Phase 2
    /// checkpointing and can be resumed later.
    ///
    /// ## Behavior
    ///
    /// - Requests in flight are abandoned; a document whose scoring was
    ///   stopped is left unscored, not recorded as failed
    /// - No new documents are started after cancellation
    /// - Checkpointed results are preserved for later resumption
    /// - The session is recorded by ``recordStop(of:)``: beside a report that
    ///   stands it stays completed, with nothing written as a failure and
    ///   ``stopNotice`` saying what was left undone; without one it waits on
    ///   the user to continue
    ///
    /// The session is recorded here, not when the task ends, so the screen
    /// answers the button at once. The task can still be winding down; it is
    /// recorded again as it ends (``settleStop()``), and the next piece of
    /// work waits for it (``runAsWorkflowTask(_:)``).
    func cancelFactCheck() {
        guard let counts = stopWork(.user) else { return }
        progressMessage = "Cancelled"
        onCancelled?(counts.scored, counts.remaining)
    }

    /// Who stopped a piece of work before it finished.
    enum StopCause {
        /// The user pressed Cancel.
        case user
        /// iOS ended the app's background time.
        case background
    }

    /// The stop requested of the work under way, kept until that work ends.
    private struct PendingStop {
        /// Who stopped it.
        let cause: StopCause
        /// The report that stood when it was stopped, if any.
        let report: EvidenceReport?
    }

    /// The stop requested of the work under way; `nil` when none was.
    ///
    /// Read as the stopped work ends (``settleStop()``), which records the
    /// stop again from what the work actually left.
    private var pendingStop: PendingStop?

    /// Stops the work under way and records the stop at once.
    ///
    /// The one path for both the user's cancel and background expiry.
    /// `isCancelling` stays set until the stopped work's body has ended, so
    /// whatever it throws on the way out reads as the stop
    /// (``stopRequested``), not as a failure.
    ///
    /// - Parameter cause: Who stopped the work.
    /// - Returns: How many of the session's documents were scored and how
    ///   many were not, for ``onCancelled``; `nil` when nothing was running.
    @discardableResult
    private func stopWork(_ cause: StopCause) -> (scored: Int, remaining: Int)? {
        guard isRunning else { return nil }

        isCancelling = true
        if let session { cancelMantaShadow(of: session.id) }
        // Cooperative cancellation. The task is kept, not cleared: it has not
        // ended yet, and the next work waits for it.
        workflowTask?.cancel()
        isRunning = false

        let scored = session?.documentsScored ?? 0
        let remaining = (session?.documentsToScore ?? 0) - scored
        if let session {
            pendingStop = PendingStop(cause: cause, report: session.report)
            showStop(of: session, cause: cause)
        }
        return (scored, remaining)
    }

    /// Records a stop on the session and shows it on the screen.
    ///
    /// - Parameters:
    ///   - session: The session the stopped work was on.
    ///   - cause: Who stopped it.
    private func showStop(of session: FactCheckSession, cause: StopCause) {
        let awaitsDecision = recordStop(of: session)
        awaitingUserDecision = awaitsDecision
        awaitingSmartSearchDecision = false
        wasPausedByBackground = awaitsDecision && cause == .background
        if awaitsDecision {
            userDecisionPrompt = Self.stopPrompt(
                cause,
                scored: session.documentsScored,
                remaining: session.documentsToScore - session.documentsScored
            )
            stopNotice = nil
        } else {
            userDecisionPrompt = ""
            stopNotice = Self.stopNoticeText(cause)
        }
    }

    /// Records the stop again as the stopped work ends, from what it left.
    ///
    /// The stop was recorded when it was requested, but the work runs on to
    /// its next cancellation point. A report requested before the stop can
    /// still arrive in that time: recorded as "no report", the session would
    /// wait on the user beside a finished report, and that report would never
    /// be shown. Runs inside the stopped task, before the next work, which
    /// waits for that task to end, can start.
    ///
    /// Work that completed after the stop was requested (its last step had
    /// no cancellation point left) wrote `.completed` over the stop's
    /// `.userCancelled`: nothing was stopped, and the stop's prompt or notice
    /// is taken down.
    private func settleStop() {
        guard let stop = pendingStop else { return }
        pendingStop = nil
        guard let session else { return }

        if session.stopReason == .completed {
            awaitingUserDecision = false
            userDecisionPrompt = ""
            wasPausedByBackground = false
            stopNotice = nil
            return
        }

        showStop(of: session, cause: stop.cause)

        // The report the stopped work was making arrived before it stopped:
        // the work finished what it was asked to do
        if let report = session.report, report !== stop.report {
            session.stopReason = .completed
            try? modelContext.save()
            stopNotice = nil
            onComplete?(report)
        }
    }

    /// Writes a stop into the session.
    ///
    /// Always sets `stopReason` to `.userCancelled`, for a background stop
    /// too: the work did not finish, and nothing failed.
    ///
    /// Beside a report that stands, there is nothing to resume: the session
    /// is set to completed, and `errorMessage` is left as the work found it,
    /// cleared as the work began (``forgetLastStop(of:)``). That slot means a
    /// failure, and the screen offers a red retry for one (#459). Citations
    /// the stopped work extracted before the report was regenerated are
    /// offered for a new one instead (``canRegenerateWithNewCitations``).
    ///
    /// Without a report the session waits on the user's decision. Why it
    /// stopped is not written to `errorMessage` either: a stop is not a
    /// failure, and the decision section offers to carry on.
    ///
    /// - Parameter session: The session the stopped work was on.
    /// - Returns: Whether the session now waits on the user's decision.
    @discardableResult
    private func recordStop(of session: FactCheckSession) -> Bool {
        session.stopReason = .userCancelled
        defer { try? modelContext.save() }
        guard session.report == nil else {
            session.currentStep = .completed
            return false
        }
        session.currentStep = .awaitingUserDecision
        return true
    }

    /// The decision prompt shown after a stop that left no report.
    ///
    /// - Parameters:
    ///   - cause: Who stopped the work.
    ///   - scored: How many of the session's documents were scored.
    ///   - remaining: How many were found but not scored.
    /// - Returns: The prompt, naming what is left and how to carry on.
    static func stopPrompt(_ cause: StopCause, scored: Int, remaining: Int) -> String {
        let opening = cause == .user
            ? "Processing cancelled."
            : "Processing paused when the app was backgrounded."
        let carryOn = "Proceed with Current continues from where it stopped."
        guard remaining > 0 else {
            return "\(opening) \(carryOn)"
        }
        return "\(opening) \(scored) document(s) scored, \(remaining) remaining. \(carryOn)"
    }

    /// The notice shown after a stop beside a report that stands.
    ///
    /// - Parameter cause: Who stopped the work.
    /// - Returns: What the stop left undone.
    static func stopNoticeText(_ cause: StopCause) -> String {
        let opening = cause == .user
            ? "Stopped before it finished."
            : "Stopped when the app was backgrounded."
        return "\(opening) The report has not changed."
    }

    /// Whether the work under way has been stopped, so that whatever it
    /// throws is how the stop surfaced rather than a failure.
    ///
    /// True for any error while a stop is pending (`isCancelling`) and for
    /// any error once the task is cancelled. Only ``stopWork(_:)`` cancels
    /// the workflow's task, and it sets `isCancelling` first.
    ///
    /// A cancelled task does not always throw `CancellationError`.
    /// `URLSession` ends a request in flight with `URLError(.cancelled)`,
    /// which ``LLMService`` passes on as not worth retrying, and whatever the
    /// work was doing when the stop arrived can throw its own error, a budget
    /// error included. Read as failures, they recorded a cancelled run as
    /// failed, under a red retry. The error itself is not consulted:
    /// BioMedLit's services turn every `URLError(.cancelled)` into a
    /// `CancellationError`, so one the user never asked for would otherwise
    /// end the work as a silent stop.
    private var stopRequested: Bool {
        isCancelling || Task.isCancelled
    }

    /// Runs one piece of the workflow's work as ``workflowTask``, so that
    /// ``cancelFactCheck()``, ``cancelCheckAgain()`` and background expiry reach it.
    ///
    /// Every entry point that does work runs its whole body through here.
    ///
    /// Waits first for any earlier work to end: one just cancelled stops only
    /// at its next cancellation point, and its last writes must not land on
    /// the new work's session or state.
    ///
    /// The body runs in an unstructured task, so cancelling the caller's own
    /// task does not stop it; only ``cancelFactCheck()``, ``cancelCheckAgain()``
    /// (*Check again*'s own body) and background expiry do. A stop is recorded again from what the body left, inside
    /// the task (``settleStop()``).
    ///
    /// - Parameter body: The work. Runs on the main actor.
    func runAsWorkflowTask(_ body: @escaping @MainActor () async -> Void) async {
        while let previous = workflowTask {
            await previous.value
            // Ended; its owner may not have run yet to clear it
            if workflowTask == previous { workflowTask = nil }
        }
        runGeneration += 1
        let task = Task { @MainActor [weak self] in
            await body()
            self?.settleStop()
        }
        workflowTask = task
        await task.value
        // Only this work's own task: a stop may have let another start since
        if workflowTask == task { workflowTask = nil }
    }

    /// Gives the workflow its language model and PubMed services, in place of
    /// the ones it builds from the user's settings when it has none.
    ///
    /// For tests: the settings' services need the user's API key, so an entry
    /// point would otherwise end before doing anything. Retrying the report,
    /// fetching more evidence and the decision's entry points use them;
    /// ``startFactCheck(claim:searchOptions:)`` and ``resumeSession(_:)``
    /// build their own from the settings regardless.
    ///
    /// - Parameters:
    ///   - llm: The language model service.
    ///   - pubMed: The PubMed service.
    func useServices(llm: LLMService, pubMed: BMLPubMedService) {
        llmService = llm
        pubmedService = pubMed
    }

    /// Gives the workflow its retraction check, in place of the production
    /// one (``productionRetractionCheck()``), for tests.
    ///
    /// - Parameter check: Checks papers; throwing without a stop leaves them
    ///   unchecked for the run, but those their own label retracts.
    func useRetractionCheck(_ check: @escaping RetractionCheck) {
        retractionCheck = check
    }

    /// Gives the workflow its MANTA service and server URL, in place of a
    /// ``MantaService`` at the settings' URL, for tests.
    ///
    /// - Parameters:
    ///   - service: Judges the scored papers.
    ///   - serverURL: The server recorded on each judged document.
    func useMantaService(_ service: MantaJudging, serverURL: String) {
        mantaOverride = (service, serverURL)
    }

    // MARK: - MANTA Shadow

    /// Hands a successfully scored paper to the MANTA shadow, off the scoring path.
    ///
    /// Does nothing when no MANTA URL is set. What MANTA makes of the paper is
    /// stored on the document only; the fact check never reads it.
    ///
    /// - Parameters:
    ///   - document: The scored paper.
    ///   - score: The LLM's score.
    ///   - session: The session it was scored in.
    private func observeForManta(_ document: Document, score: Int, in session: FactCheckSession) {
        guard let shadow = mantaShadow(for: session) else { return }
        let item = MantaShadowItem(
            pmid: document.pmid, claim: session.claim, title: document.title, abstract: document.abstract,
            ids: Self.mantaIDs(of: document), llmScore: score, llmModel: session.modelName ?? settings.llmModel,
            indexing: Self.mantaIndexing(of: document))
        Task { await shadow.observe(item) }
    }

    /// The session's running shadow, or a new one when it has none or the URL changed;
    /// `nil` when the URL is empty or not a localhost one. A URL change stops every
    /// shadow made for another URL.
    private func mantaShadow(for session: FactCheckSession) -> MantaShadow? {
        let raw = rawMantaURL
        let serverURL = Self.normalizedMantaURL(raw)
        for (id, entry) in mantaShadows where entry.serverURL != serverURL {
            cancelMantaShadow(of: id)
        }
        if let current = mantaShadows[session.id] { return current.shadow }
        guard !raw.isEmpty else { return nil }
        guard let serverURL, let url = URL(string: serverURL) else {
            if mantaRefusedURL != raw {
                mantaRefusedURL = raw
                logger.info("MANTA is off: its URL is not a localhost one")
            }
            return nil
        }
        let token = UUID()
        let sessionID = session.id
        let shadow = MantaShadow(service: mantaOverride?.service ?? MantaService(baseURL: url)) { [weak self] result in
            self?.applyManta(result, token: token, sessionID: sessionID, serverURL: serverURL) ?? false
        }
        mantaShadows[sessionID] = (token, serverURL, shadow)
        return shadow
    }

    /// The MANTA URL as set (the test override first), trimmed; empty means off.
    private var rawMantaURL: String {
        mantaOverride?.serverURL ?? settings.mantaURL.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Stores a shadow result on its document in the shadow's own session, unless that
    /// shadow was cancelled or replaced. A deleted session, or a MANTA URL changed or cleared
    /// since, takes nothing and stops its shadow.
    ///
    /// - Returns: Whether the shadow should go on to its next paper.
    private func applyManta(_ result: MantaShadowResult, token: UUID, sessionID: UUID, serverURL: String) -> Bool {
        guard mantaShadows[sessionID]?.token == token else { return false }
        guard Self.normalizedMantaURL(rawMantaURL) == serverURL else {
            cancelMantaShadow(of: sessionID)
            return false
        }
        let descriptor = FetchDescriptor<FactCheckSession>(predicate: #Predicate { $0.id == sessionID })
        let found: FactCheckSession?
        do {
            found = try modelContext.fetch(descriptor).first
        } catch {
            logger.warning("MANTA result not stored: \(error.localizedDescription, privacy: .public)")
            return true
        }
        // a session deleted from History or Settings may still be fetched before the delete is saved
        guard let session = found, !session.isDeleted, session.modelContext != nil else {
            cancelMantaShadow(of: sessionID)
            return false
        }
        guard let document = (session.documents ?? []).first(where: { $0.pmid == result.pmid }),
              !document.isDeleted else { return true }
        document.applyManta(result, serverURL: serverURL)
        try? modelContext.save()
        return true
    }

    /// Stops a session's shadow: its pending papers are dropped and nothing more is stored.
    private func cancelMantaShadow(of sessionID: UUID) {
        guard let shadow = mantaShadows.removeValue(forKey: sessionID)?.shadow else { return }
        Task { await shadow.cancel() }
    }

    /// Whether `urlString` names a MANTA server on this machine: http or https to a
    /// host in ``WorkflowConstants/mantaLoopbackHosts``, with no userinfo or backslash
    /// (parsers disagree on where such a URL's host is).
    nonisolated static func isLoopbackMantaURL(_ urlString: String) -> Bool {
        guard !urlString.contains("\\"), let components = URLComponents(string: urlString),
              components.user == nil, components.password == nil,
              let scheme = components.scheme?.lowercased(), scheme == "http" || scheme == "https",
              let host = components.host?.lowercased() else { return false }
        return WorkflowConstants.mantaLoopbackHosts.contains(host)
    }

    /// The MANTA URL to use for `raw`: trimmed, with `http://` put in front when it names
    /// no scheme (`127.0.0.1:8765`); `nil` when that is not a localhost URL.
    nonisolated static func normalizedMantaURL(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let url = trimmed.contains("://") ? trimmed : "http://" + trimmed
        return isLoopbackMantaURL(url) ? url : nil
    }

    /// The paper's identifiers MANTA's ledger records, the present ones only.
    static func mantaIDs(of document: Document) -> [String: String] {
        let pmcID = document.pmcId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let ids = ["pmid": document.pubmedID, "doi": document.usableDOI, "pmc_id": pmcID]
        return ids.compactMapValues { $0?.isEmpty == false ? $0 : nil }
    }

    /// The paper's PubMed indexing, as the desktop sends it; `nil` for a paper with no PubMed ID.
    static func mantaIndexing(of document: Document) -> MantaIndexing? {
        guard document.pubmedID != nil else { return nil }
        return MantaIndexing(
            publicationTypes: document.publicationTypes ?? [], meshTerms: document.meshTerms,
            medlineStatus: document.medlineStatus, indexingMethod: document.indexingMethod)
    }

    // MARK: - Phase 4 Error Handling

    /// Handle a scoring or citation error from document processing.
    ///
    /// Persists the error and notifies listeners via the `onScoringError` callback.
    /// Errors are categorized automatically based on the error message.
    ///
    /// - Parameters:
    ///   - pmid: PubMed ID of the failed document.
    ///   - step: Processing step ("scoring" or "citation").
    ///   - error: The error that occurred.
    ///   - sessionId: Session identifier for persistence.
    private func handleScoringError(
        pmid: String,
        step: String,
        error: Error,
        sessionId: String
    ) async {
        let message = error.localizedDescription
        let category = categorizeError(error)

        // Add to in-memory errors for UI
        let transientError = TransientErrorEntry(
            pmid: pmid,
            step: step,
            message: message,
            category: category
        )
        processingErrors.append(transientError)

        // Persist error (Phase 4)
        do {
            try errorPersistenceManager.saveError(
                pmid: pmid,
                step: step,
                message: message,
                sessionId: sessionId
            )
        } catch {
            logger.error("Failed to persist error for PMID \(pmid): \(error.localizedDescription)")
        }

        // Notify callback
        onScoringError?(pmid, step, message)
    }

    /// Handle a scoring error from a string message.
    ///
    /// - Parameters:
    ///   - pmid: PubMed ID of the failed document.
    ///   - step: Processing step ("scoring" or "citation").
    ///   - message: Error message.
    ///   - sessionId: Session identifier.
    private func handleScoringErrorMessage(
        pmid: String,
        step: String,
        message: String,
        sessionId: String
    ) async {
        let category = categorizeErrorMessage(message)

        // Add to in-memory errors for UI
        let transientError = TransientErrorEntry(
            pmid: pmid,
            step: step,
            message: message,
            category: category
        )
        processingErrors.append(transientError)

        // Persist error
        do {
            try errorPersistenceManager.saveError(
                pmid: pmid,
                step: step,
                message: message,
                sessionId: sessionId
            )
        } catch {
            logger.error("Failed to persist error for PMID \(pmid): \(error.localizedDescription)")
        }

        // Notify callback
        onScoringError?(pmid, step, message)
    }

    /// Retry failed documents from the error queue.
    ///
    /// Re-queues documents that previously failed for another scoring attempt.
    /// Clears the documents from the error queue and resets their failed status.
    ///
    /// - Parameter pmids: List of PMIDs to retry.
    func retryFailedDocuments(pmids: [String]) async {
        await runAsWorkflowTask { [weak self] in
            await self?.retryFailedDocumentsWork(pmids: pmids)
        }
    }

    /// The work of ``retryFailedDocuments(pmids:)``, run as ``workflowTask`` so a cancel reaches it.
    private func retryFailedDocumentsWork(pmids: [String]) async {
        guard let session = session else { return }
        let sessionId = session.id.uuidString

        isRunning = true
        isCancelling = false
        defer {
            isRunning = false
            isCancelling = false
        }

        // Remove from in-memory errors
        processingErrors.removeAll { pmids.contains($0.pmid) }

        // Increment retry counts in persistence
        do {
            try errorPersistenceManager.incrementRetryCount(
                pmids: pmids,
                sessionId: sessionId
            )
        } catch {
            logger.error("Failed to increment retry count: \(error.localizedDescription)")
        }

        // Reset the documents' failed status so they can be re-scored
        let documents = session.documents ?? []
        for doc in documents where pmids.contains(doc.pmid) {
            doc.scoreParseFailed = false
            doc.relevanceScore = nil
            doc.scoreExplanation = nil
            doc.scoredAt = nil
        }
        try? modelContext.save()

        // Re-run scoring for these documents
        do {
            try await scoreDocuments()

            // On success, remove the errors from persistence
            let successfulPmids = documents
                .filter { pmids.contains($0.pmid) && $0.relevanceScore != nil }
                .map { $0.pmid }

            if !successfulPmids.isEmpty {
                try errorPersistenceManager.removeErrors(
                    pmids: successfulPmids,
                    sessionId: sessionId
                )
            }
        } catch {
            onError?(error)
        }
    }

    /// Load persisted errors for the current session.
    ///
    /// Populates `processingErrors` with errors saved from previous runs.
    /// Call this when restoring a session to display the error queue.
    func loadPersistedErrors() {
        guard let session = session else { return }

        do {
            let errors = try errorPersistenceManager.loadTransientErrors(
                sessionId: session.id.uuidString
            )
            processingErrors = errors
        } catch {
            // Errors loading persisted errors - ignore and start fresh
            processingErrors = []
        }
    }

    /// Clear all errors for the current session.
    ///
    /// Removes errors from both in-memory storage and persistence.
    func clearErrors() {
        guard let session = session else { return }

        processingErrors = []

        do {
            try errorPersistenceManager.clearErrors(
                sessionId: session.id.uuidString
            )
        } catch {
            logger.error("Failed to clear errors: \(error.localizedDescription)")
        }
    }

    /// Get the count of processing errors.
    var errorCount: Int {
        processingErrors.count
    }

    // MARK: - Retry Report Generation

    /// Whether the workflow can retry report generation.
    ///
    /// Returns true when:
    /// - A session exists
    /// - The session has an `errorMessage` set that records a failure: not a
    ///   transparency notice an earlier build stored there beside a finished
    ///   report (``isStoredTransparencyNotice(_:)``), and not why a run
    ///   stopped (``storedStopReasons``). This build puts per-document misses
    ///   in ``fullTextNotice`` and ``transparencyNotice``, and a stop in the
    ///   session's step and stop reason.
    /// - The session has relevant documents with citations extracted
    /// - The workflow is not currently running
    var canRetryReportGeneration: Bool {
        guard let session = session,
              !isRunning,
              let message = session.errorMessage else {
            return false
        }
        // Notices earlier builds stored in the slot. Without a report they are
        // no proof the run finished: one killed while generating it still
        // needs the retry
        if session.report != nil,
           Self.isStoredTransparencyNotice(message) || message == Self.storedFetchCancelledNotice {
            return false
        }
        // Why a run stopped, as earlier builds stored it: not a failure. The
        // session waits on the user's decision, which offers to carry on
        if Self.storedStopReasons.contains(message) {
            return false
        }

        // Check if we have documents with citations (report generation prerequisites)
        let citationCount = (session.documents ?? [])
            .filter { $0.meetsThreshold(settings.minScoreThreshold) }
            .flatMap { $0.citations ?? [] }
            .count

        return citationCount > 0
    }

    /// How many of the session's citations its report was not generated from.
    ///
    /// Fetching more evidence extracts citations before it regenerates the
    /// report, so one stopped in between — the app closed, or the run
    /// cancelled — leaves citations the report never saw. A retry that
    /// replaced a paper's citations can leave as many as before, so a citation
    /// newer than the report counts too. `0` without a report, or when the
    /// report rests on them all.
    var unreportedCitationCount: Int {
        guard let session, let report = session.report else { return 0 }
        let citations = (session.documents ?? []).flatMap { $0.citations ?? [] }
        let newer = citations.filter { $0.extractedAt > report.generatedAt }.count
        return max(citations.count - report.citationCount, newer)
    }

    /// Whether to offer regenerating the report with citations it lacks.
    ///
    /// Not while a run is under way, and not beside a failure: that section's
    /// retry regenerates from the same citations.
    var canRegenerateWithNewCitations: Bool {
        !isRunning && !canRetryReportGeneration && unreportedCitationCount > 0
    }

    /// The sentence offering that regeneration, or `nil` when there is
    /// nothing to offer.
    var unreportedCitationsNotice: String? {
        guard canRegenerateWithNewCitations else { return nil }
        let count = unreportedCitationCount
        return count == 1
            ? "1 new citation is not in the report yet."
            : "\(count) new citations are not in the report yet."
    }

    /// Retry report generation after a failure.
    ///
    /// This method allows users to retry just the report generation step when it
    /// fails (e.g., due to timeout, network issues, or LLM errors). It skips
    /// all previous workflow steps and directly attempts to regenerate the report.
    ///
    /// Also regenerates a standing report with citations it was not made
    /// from (``canRegenerateWithNewCitations``); the report it replaces is
    /// deleted once the new one exists.
    ///
    /// Prerequisites:
    /// - Session must have relevant documents with citations already extracted
    /// - Previous report generation failed, or the report lacks citations
    func retryReportGeneration() async {
        await runAsWorkflowTask { [weak self] in
            await self?.retryReportGenerationWork()
        }
    }

    /// The work of ``retryReportGeneration()``, run as ``workflowTask`` so a cancel reaches it.
    private func retryReportGenerationWork() async {
        guard let session = session else { return }

        // Initialize services if needed
        if llmService == nil {
            do {
                llmService = try LLMService.create(from: settings)
            } catch {
                onError?(error)
                return
            }
        }

        // Load monthly usage
        await loadMonthlyUsage()

        // Check monthly budget
        if monthlyUsedUSD >= settings.monthlyBudgetUSD {
            onBudgetExceeded?("Monthly budget of \(CostCalculator.formatCost(settings.monthlyBudgetUSD)) exceeded")
            return
        }

        isRunning = true
        isCancelling = false
        session.currentStep = .generatingReport
        forgetLastStop(of: session)
        try? modelContext.save()

        do {
            try Task.checkCancellation()
            updateProgress(.generatingReport, "Retrying report generation...")
            let previousReport = session.report
            try await generateReport()

            // Only once the new one exists: a failed attempt leaves the old
            // report standing, as fetching more evidence does
            if let previousReport, previousReport !== session.report {
                modelContext.delete(previousReport)
            }

            // Complete
            session.currentStep = .completed
            session.stopReason = .completed
            forgetLastStop(of: session)
            session.updatedAt = Date()
            try? modelContext.save()

            // Clean up checkpoints now that session is complete (Phase 2)
            await cleanupCheckpoints(for: session.id.uuidString)

            if let report = session.report {
                onComplete?(report)
            }

        } catch where stopRequested {
            // Recorded as the stop was requested, and again as the work ends
            // (settleStop); checkpoints keep what was scored (Phase 2)
        } catch let error as BudgetError {
            session.currentStep = .budgetExceeded
            session.errorMessage = error.localizedDescription
            session.stopReason = .budgetExceeded
            try? modelContext.save()
            onBudgetExceeded?(error.localizedDescription)
        } catch {
            let reported = userFacing(error)
            session.currentStep = .failed
            session.errorMessage = reported.localizedDescription
            session.stopReason = .apiError
            try? modelContext.save()
            onError?(reported)
        }

        isRunning = false
        isCancelling = false
    }

    // MARK: - Fetch More Evidence

    /// Fetch additional evidence after initial report generation.
    ///
    /// This method allows users to gather more evidence when the initial report
    /// seems incomplete. It will:
    /// 1. Fetch more documents from PubMed (if available) or try smart search
    /// 2. Score only the newly fetched documents
    /// 3. Extract citations from new relevant documents
    /// 4. Analyse the transparency of documents not yet rated
    /// 5. Regenerate the report with all accumulated evidence
    ///
    /// Steps 3-5 are ``regenerateReportWithNewEvidence(analyzeTransparencyUsing:retryingFullText:)``.
    ///
    /// Can be called repeatedly: once the original query is exhausted, each
    /// call runs a fresh round of alternative queries, told of the earlier ones.
    ///
    /// - Parameter searchOptions: Optional updated search options. If provided,
    ///   these will override the session's stored search options, allowing the
    ///   user to switch providers (e.g., from Europe PMC to PubMed) when fetching
    ///   more evidence.
    func fetchMoreEvidence(searchOptions: SearchOptions? = nil) async {
        await runAsWorkflowTask { [weak self] in
            await self?.fetchMoreEvidenceWork(searchOptions: searchOptions)
        }
    }

    /// The work of ``fetchMoreEvidence(searchOptions:)``, run as ``workflowTask`` so a cancel reaches it.
    private func fetchMoreEvidenceWork(searchOptions: SearchOptions?) async {
        guard let session = session else { return }

        // Update search options if provided (allows changing provider mid-session)
        if let newOptions = searchOptions {
            let previousProvider = session.searchProviderEnum
            currentSearchOptions = newOptions
            session.searchProvider = newOptions.provider.rawValue
            session.includePreprints = newOptions.includePreprints

            // Only reset pagination state if the provider actually changed
            if previousProvider != newOptions.provider {
                if newOptions.provider == .pubmed {
                    // Switching to PubMed: reset PubMed state, keep Europe PMC state
                    session.pubmedOffset = 0
                    session.pubmedHasMore = true
                } else if newOptions.provider == .europePMC {
                    // Switching to Europe PMC: reset Europe PMC state, keep PubMed state
                    session.europePMCOffset = 0
                    session.europePMCCursor = nil
                    session.europePMCHasMore = true
                }
                // For .both, both providers are used so we don't reset
            }

            try? modelContext.save()
        }

        // Initialize services if needed
        if llmService == nil || pubmedService == nil {
            do {
                llmService = try LLMService.create(from: settings)
                pubmedService = BMLPubMedService.create(from: settings)
            } catch {
                onError?(error)
                return
            }
        }

        // Load monthly usage
        await loadMonthlyUsage()

        // Check monthly budget
        if monthlyUsedUSD >= settings.monthlyBudgetUSD {
            onBudgetExceeded?("Monthly budget of \(CostCalculator.formatCost(settings.monthlyBudgetUSD)) exceeded")
            return
        }

        isRunning = true
        isCancelling = false
        session.currentStep = .fetchingMoreEvidence
        forgetLastStop(of: session)
        try? modelContext.save()

        do {
            // Phase 3: Check for cancellation before starting
            try Task.checkCancellation()

            // For resumed sessions, refresh pagination state first
            // This handles expired server-side cursors and catches new articles
            if isResumedSession {
                let newDocsFromRefresh = try await refreshPaginationState()

                if newDocsFromRefresh > 0 {
                    try Task.checkCancellation()
                    // Score ONLY the new documents found during refresh
                    updateProgress(.fetchingMoreEvidence, "Scoring \(newDocsFromRefresh) new documents...")
                    try await scoreDocuments()

                    // Compute embedding scores for new docs if enabled (also check cancellation)
                    if settings.embeddingScoringEnabled && !Task.isCancelled {
                        await computeEmbeddingScores()
                    }
                }

                isResumedSession = false // Clear flag after refresh
            }

            // Documents an earlier fetch found and a stop left unscored. The
            // branches below score only what they fetch: smart search only
            // its new PubMed IDs
            let finishesStoppedFetch = session.unscoredDocuments.contains { !$0.scoreParseFailed }
            if finishesStoppedFetch {
                try Task.checkCancellation()
                updateProgress(.fetchingMoreEvidence, "Scoring documents a stopped fetch left...")
                try await scoreDocuments()
                // Scoring does not throw when stopped
                try Task.checkCancellation()
            }

            // Step 1: Fetch more documents (beyond the original set)
            if session.canFetchMoreDocuments {
                try Task.checkCancellation()
                // More results available from original query
                updateProgress(.fetchingMoreEvidence, "Fetching additional documents...")
                try await searchPubMed()

                try Task.checkCancellation()
                // Score new documents
                updateProgress(.fetchingMoreEvidence, "Scoring new documents...")
                try await scoreDocuments()

                // Compute embedding scores if enabled (also check cancellation)
                if settings.embeddingScoringEnabled && !Task.isCancelled {
                    await computeEmbeddingScores()
                }
            } else if !session.smartSearchEnabled || !finishesStoppedFetch {
                // The original query is exhausted: try alternative queries, a
                // fresh round told of the earlier ones when smart search has run.
                // Once it has, finishing a stopped fetch's documents is the
                // request, so no paid round runs on top of it
                try Task.checkCancellation()
                let documentsBefore = session.documents?.count ?? 0
                updateProgress(.fetchingMoreEvidence, "Trying alternative search strategies...")
                try await executeSmartSearch(askedForMoreEvidence: true)
                if !finishesStoppedFetch && session.report != nil
                    && (session.documents?.count ?? 0) == documentsBefore {
                    // Nothing new to cite, so the report stands as it is. A
                    // session without one goes on to make it
                    smartSearchNotice = Self.noNewEvidenceNotice
                    session.currentStep = .completed
                    session.stopReason = .completed
                    session.updatedAt = Date()
                    try? modelContext.save()
                    isRunning = false
                    isCancelling = false
                    return
                }
            }

            try await regenerateReportWithNewEvidence()

            // Complete
            session.currentStep = .completed
            session.stopReason = .completed
            forgetLastStop(of: session)
            session.updatedAt = Date()
            try? modelContext.save()

            // Clean up checkpoints now that session is complete (Phase 2)
            await cleanupCheckpoints(for: session.id.uuidString)

            if let report = session.report {
                onComplete?(report)
            }

        } catch where stopRequested {
            // Recorded as the stop was requested, and again as the work ends
            // (settleStop); checkpoints keep what was scored (Phase 2)
        } catch let error as BudgetError {
            session.currentStep = .budgetExceeded
            session.errorMessage = error.localizedDescription
            session.stopReason = .budgetExceeded
            try? modelContext.save()
            onBudgetExceeded?(error.localizedDescription)
        } catch {
            // Restore to completed state on error - original report is preserved
            // since we only delete it after successful regeneration, and a failed
            // search leaves the report exactly as it was (#256)
            let reported = userFacing(error)
            session.currentStep = .completed
            session.errorMessage = reported.localizedDescription
            try? modelContext.save()
            onError?(reported)
        }

        isRunning = false
        isCancelling = false
    }

    /// The steps that turn a fetched batch into a new report: extract
    /// citations, analyse transparency, regenerate the report.
    ///
    /// The same order as ``runWorkflow()`` and Android's `fetchMoreEvidence`.
    /// Without the transparency step, a study the batch made relevant was cited
    /// in the new report but never rated (#461). Each step picks up only what
    /// still needs it: documents without citations (and, on a retry, documents
    /// whose full text their citations have not read), and documents without a
    /// current transparency result.
    ///
    /// The previous report is deleted only once a new one has replaced it, so
    /// a failed regeneration leaves the reader the report they had.
    ///
    /// - Parameters:
    ///   - analyze: Analyses one article's transparency; `nil` uses
    ///     ``TransparencyAnalysisService``. Tests pass their own.
    ///   - retryingFullText: The reader asked to retry full-text retrieval
    ///     (``extractCitations(retryingFullText:)``).
    /// - Returns: Whether a report was generated: a retry whose citations read
    ///   no full text skips transparency and the report.
    /// - Throws: `CancellationError` when the user stops the run between
    ///   steps, or whatever citation extraction or report generation throws.
    @discardableResult
    func regenerateReportWithNewEvidence(
        analyzeTransparencyUsing analyze: TransparencyAnalysis? = nil,
        retryingFullText: Bool = false
    ) async throws -> Bool {
        guard let session = session else { return false }

        try Task.checkCancellation()
        // Citations from the new relevant documents, and on a retry from unread full texts
        updateProgress(.fetchingMoreEvidence, "Extracting citations from new documents...")
        let readFullTexts = try await extractCitations(retryingFullText: retryingFullText)
        if retryingFullText && readFullTexts == 0 { return false }

        try Task.checkCancellation()
        // Rate the documents this batch made relevant before the report is
        // written, so it is not written over unrated studies
        session.currentStep = .analyzingTransparency
        try? modelContext.save()
        await analyzeTransparency(using: analyze)

        // Kept for recovery: a failed regeneration leaves this report in place
        let previousReport = session.report

        try Task.checkCancellation()
        session.currentStep = .generatingReport
        try? modelContext.save()

        updateProgress(.generatingReport, "Regenerating report with additional evidence...")
        try await generateReport()

        // Only a report that has been replaced is deleted: one that is still
        // the session's would leave the reader with none
        if let oldReport = previousReport, oldReport !== session.report {
            modelContext.delete(oldReport)
        }
        return true
    }

    // MARK: - Retrying Full Text

    /// Shown when a retry of full-text retrieval read no full text: none
    /// arrived, the budget left it out (``fullTextNotice`` says so), or its
    /// extraction failed.
    static let noNewFullTextNotice = "No further full text was read, so the report is unchanged."

    /// What a retry of full-text retrieval would do, for the screen to offer
    /// ``retryFullTextRetrieval()`` beside.
    ///
    /// `nil` while a run is under way, and unless the session has a report and
    /// either, with the setting on, a paper scored high enough has no full text
    /// (or holds only a PDF link never downloaded), or a relevant paper has a
    /// full text (an upload, say) its citations have not read.
    var fullTextRetryNotice: String? {
        guard !isRunning, let session, session.report != nil else { return nil }
        let documents = session.documents ?? []
        let missing = settings.autoFetchFullTextEnabled
            ? FullTextAutoFetch.documentsToFetch(
                from: documents,
                minScoreThreshold: settings.minScoreThreshold,
                autoFetchMinScore: settings.fullTextAutoFetchMinScore,
                retrying: true
            ).count
            : 0
        let unread = documents.filter(hasUnreadFullText).count
        let minimum = FullTextAutoFetch.minimumScore(
            minScoreThreshold: settings.minScoreThreshold, autoFetchMinScore: settings.fullTextAutoFetchMinScore
        )
        var sentences: [String] = []
        if missing > 0 {
            sentences.append(missing == 1
                ? "1 paper scored \(minimum) or higher has no full text."
                : "\(missing) papers scored \(minimum) or higher have no full text.")
        }
        if unread > 0 {
            sentences.append(unread == 1
                ? "1 paper has a full text the analysis has not read yet."
                : "\(unread) papers have a full text the analysis has not read yet.")
        }
        return sentences.isEmpty ? nil : sentences.joined(separator: " ")
    }

    /// Fetch full text again for the papers that have none, and redo the
    /// analysis with any that arrive.
    ///
    /// With the full-text setting on, asks again for papers an earlier attempt
    /// found no source for, and for those a lowered full-text score now covers.
    /// A relevant paper whose full text its citations have not read (fetched
    /// now, uploaded, or now covered by the setting) has its citations
    /// extracted again from the text and its transparency analysed again, and
    /// the report is regenerated; with no new text read the report stands.
    func retryFullTextRetrieval() async {
        await runAsWorkflowTask { [weak self] in
            await self?.retryFullTextRetrievalWork()
        }
    }

    /// The work of ``retryFullTextRetrieval()``, run as ``workflowTask`` so a cancel reaches it.
    private func retryFullTextRetrievalWork() async {
        guard let session = session, await ensureServices() else { return }
        // What the last run and other sessions spent, as every other entry point reads it
        await loadMonthlyUsage()

        if monthlyUsedUSD >= settings.monthlyBudgetUSD {
            onBudgetExceeded?("Monthly budget of \(CostCalculator.formatCost(settings.monthlyBudgetUSD)) exceeded")
            return
        }

        isRunning = true
        isCancelling = false
        session.currentStep = .fetchingMoreEvidence
        forgetLastStop(of: session)
        try? modelContext.save()

        do {
            let regenerated = try await regenerateReportWithNewEvidence(retryingFullText: true)
            if !regenerated {
                fullTextNotice = [fullTextNotice, Self.noNewFullTextNotice].compactMap { $0 }.joined(separator: " ")
            }
            session.currentStep = .completed
            session.stopReason = .completed
            forgetLastStop(of: session)
            session.updatedAt = Date()
            try? modelContext.save()

            if regenerated, let report = session.report {
                onComplete?(report)
            }
        } catch where stopRequested {
            // Recorded as the stop was requested, and again as the work ends (settleStop)
        } catch let error as BudgetError {
            session.currentStep = .budgetExceeded
            session.errorMessage = error.localizedDescription
            session.stopReason = .budgetExceeded
            try? modelContext.save()
            onBudgetExceeded?(error.localizedDescription)
        } catch {
            // The report is deleted only once a new one replaces it, so it stands
            let reported = userFacing(error)
            session.currentStep = .completed
            session.errorMessage = reported.localizedDescription
            try? modelContext.save()
            onError?(reported)
        }

        isRunning = false
        isCancelling = false
    }

    // MARK: - Workflow Execution

    private func runWorkflow() async {
        guard let session = session else { return }
        isRunning = true
        isCancelling = false
        wasPausedByBackground = false
        forgetLastStop(of: session)

        // Notify BackgroundTaskManager that active work is in progress
        await BackgroundTaskManager.shared.setActiveWork(true)

        do {
            // Step 1: Convert claim to PubMed query
            if session.currentStep == .idle {
                // Check for cancellation before starting each step (Phase 3)
                try Task.checkCancellation()

                session.currentStep = .convertingQuery
                try? modelContext.save()

                updateProgress(.convertingQuery, "Analyzing claim...")
                try await convertClaimToQuery()
            }

            // Step 2: Search PubMed (may loop for batch pagination)
            if session.currentStep == .convertingQuery || session.currentStep == .searchingPubMed {
                try Task.checkCancellation()

                session.currentStep = .searchingPubMed
                try? modelContext.save()

                try await searchPubMed()
            }

            // Step 3: Score documents (LLM + optional embedding)
            if session.currentStep == .searchingPubMed {
                try Task.checkCancellation()

                session.currentStep = .scoringDocuments
                try? modelContext.save()

                try await scoreDocuments()

                // Compute embedding scores if enabled (also check cancellation)
                if settings.embeddingScoringEnabled && !Task.isCancelled {
                    await computeEmbeddingScores()
                }
            }

            // Check if we need more documents
            if session.currentStep == .scoringDocuments {
                let relevant = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count
                let needed = settings.minRelevantDocuments
                let available = session.estimatedRemainingResults

                if relevant < needed {
                    // Try smart search first if not already enabled
                    if !session.smartSearchEnabled && relevant < smartSearchThreshold {
                        updateProgress(.searchingPubMed, "Insufficient results, activating smart search...")
                        do {
                            try await executeSmartSearch()
                        } catch let error as SmartSearchError {
                            // Smart search is this step's own idea, not something
                            // the user asked for, and generating queries is not a
                            // source's failure: the documents already scored still
                            // make a report, so the run proceeds and says why no
                            // alternative search happened (#256)
                            logger.warning("Smart search did not run: \(error.localizedDescription)")
                            smartSearchNotice = error.localizedDescription
                        }

                        // Re-check after smart search
                        let relevantAfterSmart = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count
                        if relevantAfterSmart >= needed {
                            // Smart search found enough, proceed to citations
                            session.currentStep = .extractingCitations
                            try? modelContext.save()
                        } else if available > 0 {
                            // Still not enough, prompt user for more from original query
                            session.currentStep = .awaitingUserDecision
                            try? modelContext.save()

                            awaitingUserDecision = true
                            userDecisionPrompt = "Found \(relevantAfterSmart) relevant document(s) after smart search. Minimum is \(needed). Fetch \(min(settings.batchSize, available)) more from original query?"
                            onNeedMoreDocuments?(relevantAfterSmart, needed, available)

                            isRunning = false
                            isCancelling = false
                            return
                        }
                    } else if available > 0 {
                        // Smart search already tried or threshold met, prompt user
                        session.currentStep = .awaitingUserDecision
                        try? modelContext.save()

                        awaitingUserDecision = true
                        userDecisionPrompt = "Found \(relevant) relevant document(s). Minimum is \(needed). Fetch \(min(settings.batchSize, available)) more?"
                        onNeedMoreDocuments?(relevant, needed, available)

                        isRunning = false
                        isCancelling = false
                        return  // Wait for user decision
                    }
                }
            }

            // Step 4: Extract citations. Also where a run continues: from the
            // user's decision ("Proceed with Current" and smart search set
            // `.extractingCitations`), or resumed after the app was closed
            // mid-extraction. Those skipped this step before, so the report
            // was written without the citations it needed.
            let continued = session.currentStep == .awaitingUserDecision
                || session.currentStep == .extractingCitations
            if session.currentStep == .scoringDocuments || continued {
                try Task.checkCancellation()

                session.currentStep = .extractingCitations
                try? modelContext.save()

                if continued {
                    // Documents a stop left unscored; nothing to do otherwise.
                    // Scoring does not throw when stopped, so check again
                    try await scoreDocuments()
                    try Task.checkCancellation()
                }

                try await extractCitations()
            }

            // Step 5: Analyze transparency of scored documents
            if session.currentStep == .extractingCitations {
                try Task.checkCancellation()

                session.currentStep = .analyzingTransparency
                try? modelContext.save()

                await analyzeTransparency()
            }

            // Step 6: Generate report
            if session.currentStep == .analyzingTransparency {
                try Task.checkCancellation()

                session.currentStep = .generatingReport
                try? modelContext.save()

                updateProgress(.generatingReport, "Synthesizing evidence...")
                try await generateReport()
            }

            // A stop moves `currentStep` (recordStop), so one during the later
            // steps, which do not throw when stopped, skips the step guards
            // after it and arrives here without its report. Marked complete,
            // the run would forget the stop (#462).
            try Task.checkCancellation()

            // Complete
            session.currentStep = .completed
            session.stopReason = .completed
            forgetLastStop(of: session)
            session.updatedAt = Date()
            try? modelContext.save()

            // Clean up checkpoints now that session is complete (Phase 2)
            await cleanupCheckpoints(for: session.id.uuidString)

            if let report = session.report {
                onComplete?(report)
            }

        } catch where stopRequested {
            // Recorded as the stop was requested, and again as the work ends
            // (settleStop); checkpoints keep what was scored (Phase 2)
        } catch let error as BudgetError {
            session.currentStep = .budgetExceeded
            session.errorMessage = error.localizedDescription
            session.stopReason = .budgetExceeded
            try? modelContext.save()
            onBudgetExceeded?(error.localizedDescription)
        } catch {
            let reported = userFacing(error)
            session.currentStep = .failed
            session.errorMessage = reported.localizedDescription
            session.stopReason = .apiError
            try? modelContext.save()
            onError?(reported)
        }

        isRunning = false
        isCancelling = false

        // Notify BackgroundTaskManager that active work has stopped
        await BackgroundTaskManager.shared.setActiveWork(false)
    }

    /// Forgets why the session's last run stopped, as a new one starts and
    /// again as one completes.
    ///
    /// `errorMessage` is how the screen tells a failed run: it offers the
    /// retry section for one. Nothing else cleared it, so a run cancelled or
    /// paused in the background and then continued to its report kept
    /// "Cancelled by user", and the finished report sat under "Report
    /// Generation Failed" — #459's symptom from another source. At the start
    /// is not enough: a background pause writes its message during the run,
    /// and the step under way can still finish. Both also clear a notice an
    /// earlier build stored there. A stop records itself in the session's
    /// step and stop reason, never in this slot (``recordStop(of:)``).
    ///
    /// Also takes down the screen's notice of the last stop beside a report
    /// (``stopNotice``): the new work answers for itself.
    ///
    /// - Parameter session: The session the run continues.
    private func forgetLastStop(of session: FactCheckSession) {
        session.errorMessage = nil
        stopNotice = nil
    }

    /// Clean up checkpoints for a completed session.
    ///
    /// Called when a session completes successfully to free storage used by
    /// per-document checkpoints. This is safe because the results are now
    /// persisted in the Document objects.
    ///
    /// - Parameter sessionId: The session identifier.
    private func cleanupCheckpoints(for sessionId: String) async {
        try? await checkpointManager.deleteCheckpoints(sessionId: sessionId)
    }

    // MARK: - Step Implementations

    /// Internal so a test can drive it.
    func convertClaimToQuery() async throws {
        guard let session = session, let llmService = llmService else { return }

        try checkBudget()

        // Use centralized prompt template for consistency
        let prompt = PromptTemplates.queryConversion(claim: session.claim)

        let messages = [LLMService.userMessage(prompt)]
        let response: String
        do {
            let (answer, usage) = try await llmService.chat(
                messages: messages,
                temperature: 0.1,
                maxTokens: WorkflowConstants.shortAnswerMaxTokens,
                jsonMode: true
            )
            recordUsage(usage, operationType: "query_conversion")
            response = answer
        } catch let error as LLMError where error.isCut && !error.retryFailed {
            // (A failed retry is an unreachable provider, not an unusable
            // answer: it fails the step as on the first request, #843)
            // No part of a cut answer is used (#831): the claim's own words are
            // searched, as for an unreadable answer (the desktop's #827).
            // Its tokens go unrecorded, as other failed replies' do (#834)
            logger.warning("The query answer was cut off at its length limit; searching the claim itself")
            response = ""
        }

        // Parse the structured query from LLM response. One with no search
        // term is no query: built, it would be the filters alone. An earlier
        // answer's query is dropped, so the search runs what this one gave
        claimSearched = false
        structuredQuery = nil
        if var parsed = StructuredQuery.parse(from: response), !parsed.isEmpty {
            // Apply user's preprint preference before building query
            let includePreprints = currentSearchOptions?.includePreprints ?? false
            parsed.excludePreprints = !includePreprints

            // Store structured query for provider-specific translation
            self.structuredQuery = parsed

            // Build provider-specific query string using type-safe wrapper
            let appProvider = currentSearchOptions?.provider ?? .pubmed
            let query = BioMedLitAdapters.buildQuery(from: parsed, for: appProvider)
            session.pubmedQuery = query
        } else if let query = buildQueryFromJSON(response) {
            // Fallback to legacy parsing for backwards compatibility
            session.pubmedQuery = query
        } else {
            // No usable query: the claim's own words are searched, and the
            // query's record tells the reader so (#843)
            logger.warning("The query answer held no usable query; searching the claim itself")
            claimSearched = true
            session.pubmedQuery = "\(session.claim) AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"
        }

        try? modelContext.save()
    }

    /// Build a PubMed query string from JSON response.
    ///
    /// - Returns: The query, or `nil` when the response cannot be read or
    ///   holds no search term.
    private func buildQueryFromJSON(_ response: String) -> String? {
        // Try to parse JSON
        guard let data = response.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let concepts = json["concepts"] as? [[String: Any]],
              !concepts.isEmpty else {
            // Fallback: try to extract JSON from markdown blocks
            if let extracted = extractJSONFromResponse(response),
               let data = extracted.data(using: .utf8),
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let concepts = json["concepts"] as? [[String: Any]],
               !concepts.isEmpty {
                return buildQueryFromConcepts(concepts)
            }
            return nil
        }

        return buildQueryFromConcepts(concepts)
    }

    /// Extract JSON from a response that may have markdown wrapping.
    private func extractJSONFromResponse(_ response: String) -> String? {
        // Try markdown code block
        if let range = response.range(of: "```json"),
           let endRange = response.range(of: "```", range: range.upperBound..<response.endIndex) {
            let jsonStr = String(response[range.upperBound..<endRange.lowerBound])
            return jsonStr.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        // Try plain code block
        if let range = response.range(of: "```"),
           let endRange = response.range(of: "```", range: range.upperBound..<response.endIndex) {
            let jsonStr = String(response[range.upperBound..<endRange.lowerBound])
            return jsonStr.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        // Try to find JSON object
        if let start = response.firstIndex(of: "{"),
           let end = response.lastIndex(of: "}") {
            return String(response[start...end])
        }
        return nil
    }

    /// Build query string from parsed concepts.
    ///
    /// - Returns: The query, or `nil` when no concept holds a search term.
    private func buildQueryFromConcepts(_ concepts: [[String: Any]]) -> String? {
        var conceptClauses: [String] = []

        for concept in concepts {
            var terms: [String] = []

            // Add MeSH terms
            if let meshTerms = concept["mesh_terms"] as? [String] {
                for term in meshTerms.prefix(2) {
                    terms.append("\"\(term)\"[MeSH]")
                }
            }

            // Add keywords
            if let keywords = concept["keywords"] as? [String] {
                for keyword in keywords.prefix(3) {
                    terms.append("\(keyword)[tiab]")
                }
            }

            if !terms.isEmpty {
                let clause = "(" + terms.joined(separator: " OR ") + ")"
                conceptClauses.append(clause)
            }
        }

        guard !conceptClauses.isEmpty else {
            return nil
        }

        // Join concepts with AND, add filters
        let baseQuery = conceptClauses.joined(separator: " AND ")
        return "\(baseQuery) AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"
    }

    /// The query the search sends: the structured query built for the
    /// options' provider, or the session's stored query when there is none
    /// (a resumed session, or the claim searched in its own words).
    ///
    /// - Parameter options: The search's options (provider, preprints).
    /// - Returns: The query string.
    /// - Throws: ``SearchError/invalidConfiguration(_:)`` when there is no query.
    func initialSearchQuery(for options: SearchOptions) throws -> String {
        if var structuredQuery = self.structuredQuery {
            // Apply user's preprint preference from search options
            structuredQuery.excludePreprints = !options.includePreprints
            // Build provider-specific query from structured query using type-safe wrapper
            return BioMedLitAdapters.buildQuery(from: structuredQuery, for: options.provider)
        }
        guard let storedQuery = session?.pubmedQuery else {
            throw SearchError.invalidConfiguration("No query available for search")
        }
        return storedQuery
    }

    private func searchPubMed() async throws {
        guard let session = session else { return }

        let batchNumber = session.batchesFetched + 1
        let provider = currentSearchOptions?.provider ?? .pubmed
        let providerName = provider.displayName

        updateProgress(.searchingPubMed, "Searching \(providerName) (batch \(batchNumber))...")

        // Refuse to search before a damaged record of what earlier searches lost
        // has been read: a session that cannot say whether its search was
        // complete must not spend anything writing a report that claims it was
        _ = try session.retrievalShortfalls()

        // Build search options with current pagination state
        var options = currentSearchOptions ?? settings.buildSearchOptions()
        options.maxResults = settings.batchSize
        options.batchNumber = batchNumber
        options.continuation = searchContinuation(for: session, provider: provider)

        let queryString = try initialSearchQuery(for: options)

        // Use unified search service
        let result = try await SearchServiceFactory.search(
            query: queryString,
            options: options,
            settings: settings
        )

        let newArticles = articlesNotYetHeld(result.articles, by: session)

        // A page that failures left with no new document changes nothing: no
        // paging, no document and no shortfall is kept, so asking again asks
        // for the same page (#256)
        if newArticles.isEmpty, let failed = SearchFailedError(shortfalls: result.shortfalls) {
            throw failed
        }

        // What the page lost is recorded before its documents, and both before its paging
        try session.recordRetrievalShortfalls(result.shortfalls)

        if !newArticles.isEmpty {
            updateProgress(.searchingPubMed, "Processing \(result.articles.count) articles...")
        }

        // Create Document objects from deduplicated articles
        var addedIDs: [String] = []
        for article in newArticles {
            let document = Document(
                pmid: article.pmid,
                title: article.title,
                abstract: article.abstract,
                authors: article.authors,
                batchNumber: batchNumber,
                resultPosition: article.resultPosition
            )
            document.applySearchMetadata(article, provider: result.provider)
            document.session = session

            modelContext.insert(document)
            addedIDs.append(document.id)
        }

        session.recordSearchQuery(
            initialQueryRecord(
                queryString, provider: options.provider, documentIDs: addedIDs, totalHits: result.totalCount
            )
        )
        session.documentsFound += newArticles.count
        applyPaging(from: result, to: session)
        session.batchesFetched = batchNumber
        try? modelContext.save()

        if result.articles.isEmpty, (session.documents ?? []).isEmpty {
            throw SearchError.noResults
        }
    }

    // MARK: - Search Pagination and Shortfalls

    /// Where the session's paging stands, for a page that continues it.
    ///
    /// `nil` for a search's first page, which continues nothing. A provider
    /// whose side is `nil` has no next page and is not asked for one, and a
    /// provider whose paging was reset — by a change of provider while fetching
    /// more evidence — starts again at its own first page.
    ///
    /// - Parameters:
    ///   - session: The session whose paging to continue.
    ///   - provider: The provider(s) the page searches.
    /// - Returns: Where each provider's paging stands.
    private func searchContinuation(
        for session: FactCheckSession,
        provider: SearchProvider
    ) -> SearchContinuation? {
        guard session.batchesFetched > 0 else { return nil }

        var pubMed: PubMedContinuation?
        if provider == .pubmed || provider == .both {
            if session.pubmedTotalResults == 0 && session.pubmedOffset == 0 {
                pubMed = .firstPage
            } else if session.pubmedHasMore {
                pubMed = PubMedContinuation(
                    offset: session.pubmedOffset, totalResults: session.pubmedTotalResults
                )
            }
        }

        var europePMC: EuropePMCContinuation?
        if provider == .europePMC || provider == .both {
            if let cursor = session.europePMCCursor, session.europePMCHasMore {
                europePMC = EuropePMCContinuation(
                    cursor: cursor,
                    totalResults: session.europePMCTotalResults,
                    recordsReceived: session.europePMCRecordsReceived
                )
            } else if session.europePMCCursor == nil && session.europePMCHasMore {
                europePMC = .firstPage
            }
        }

        return SearchContinuation(pubMed: pubMed, europePMC: europePMC)
    }

    /// Move the session's paging to where the page left it.
    ///
    /// A provider the page did not search, or whose first page failed, carries
    /// no paging: its own is left exactly as it was.
    ///
    /// - Parameters:
    ///   - result: The page.
    ///   - session: The session to move.
    private func applyPaging(from result: UnifiedSearchResult, to session: FactCheckSession) {
        if let pubMed = result.pubMedPagination {
            session.pubmedTotalResults = pubMed.totalCount
            session.pubmedOffset = pubMed.nextOffset
            session.pubmedHasMore = pubMed.hasMore
        }
        if let europePMC = result.europePMCPagination {
            session.europePMCTotalResults = europePMC.totalCount
            session.europePMCCursor = europePMC.nextCursor
            session.europePMCOffset = europePMC.fetchedCount
            session.europePMCRecordsReceived = europePMC.recordsReceived
            session.europePMCHasMore = europePMC.hasMore
        }
    }

    /// The articles of a page that the session does not already hold.
    ///
    /// - Parameters:
    ///   - articles: The page's articles.
    ///   - session: The session whose documents to compare against.
    /// - Returns: The articles whose PubMed ID, DOI and PMC ID are all new.
    private func articlesNotYetHeld(
        _ articles: [UnifiedArticleMetadata],
        by session: FactCheckSession
    ) -> [UnifiedArticleMetadata] {
        let existingDocuments = session.documents ?? []
        let existingPmids = Set(existingDocuments.map { $0.pmid })
        let existingDois = Set(existingDocuments.compactMap { $0.doi?.lowercased() })
        let existingPmcIds = Set(existingDocuments.compactMap { $0.pmcId?.lowercased() })

        return articles.filter { article in
            if existingPmids.contains(article.pmid) { return false }
            if let doi = article.doi?.lowercased(), existingDois.contains(doi) { return false }
            if let pmcId = article.pmcId?.lowercased(), existingPmcIds.contains(pmcId) { return false }
            return true
        }
    }

    /// Score documents using parallel processing with checkpointing.
    ///
    /// Uses `CheckpointedScoringService` to score multiple documents concurrently
    /// with per-document checkpoint persistence. If the session is interrupted,
    /// already-scored documents are restored from checkpoints on resume.
    ///
    /// Concurrency level is auto-detected based on provider:
    /// - Cloud APIs (Anthropic, OpenAI, etc.): 3 concurrent requests
    /// - Local inference (Ollama): 1 (sequential)
    ///
    /// User can override via `AppSettings.maxConcurrentRequests`.
    private func scoreDocuments() async throws {
        guard let session = session, let llmService = llmService else { return }

        // Retracted papers are left out before any is scored
        try await screenForRetraction(
            (session.documents ?? []).filter { $0.relevanceScore == nil && !$0.scoreParseFailed }
        )

        // Filter documents that haven't been scored, haven't failed parsing, and are not retracted
        let leftOut = retractionLeavesOut()
        let unscoredDocs = session.unscoredDocuments.filter { !$0.scoreParseFailed && !leftOut($0) }
        guard !unscoredDocs.isEmpty else { return }

        // Check budget before starting parallel scoring
        try checkBudget()

        // Determine concurrency level based on provider
        let providerURL = URL(string: settings.llmBaseURL) ?? URL(string: "http://localhost")!
        let concurrency = ConcurrencyDetector.detectConcurrency(
            providerURL: providerURL,
            userOverride: settings.maxConcurrentRequests
        )

        // Create scoring inputs from documents
        let inputs = unscoredDocs.map { doc in
            ScoringInput(
                pmid: doc.pmid,
                title: doc.title,
                abstract: doc.abstract,
                authors: doc.formattedAuthors,
                year: doc.year ?? 0,
                journal: doc.journal ?? "Unknown"
            )
        }

        // Build PMID-to-Document mapping for applying results
        var documentsByPMID: [String: Document] = [:]
        for doc in unscoredDocs {
            documentsByPMID[doc.pmid] = doc
        }

        // Create checkpointed scoring service (Phase 2)
        let scoringService = CheckpointedScoringService(
            checkpointManager: checkpointManager,
            llmService: llmService,
            maxConcurrent: concurrency
        )

        let total = inputs.count

        // Check for existing checkpoints to report resume info
        let checkpointedCount = await scoringService.getCheckpointedCount(
            sessionId: session.id.uuidString
        )
        if checkpointedCount > 0 {
            updateProgress(.scoringDocuments, "Resuming scoring: \(checkpointedCount) already scored, \(total - checkpointedCount) remaining...")
        } else {
            updateProgress(.scoringDocuments, "Scoring \(total) documents (concurrency: \(concurrency))...")
        }

        // Create progress tracker for UI updates with incremental result handling
        let progressTracker = WorkflowProgressTracker(
            onProgress: { @MainActor [weak self] message in
                self?.updateProgress(.scoringDocuments, "Scoring document \(message.current)/\(message.total)...")
            },
            onScoringResult: { @MainActor [weak self] result in
                // Apply result immediately on main actor for UI update
                self?.applyScoringResult(result)
            }
        )

        // Score documents with checkpointing - results are applied incrementally via callback
        _ = try await scoringService.scoreDocuments(
            inputs: inputs,
            claim: session.claim,
            sessionId: session.id.uuidString,
            progressDelegate: progressTracker
        )
    }

    /// Apply a scoring result to the corresponding document.
    ///
    /// Called incrementally as each document completes scoring to update the UI immediately.
    /// Must be called on the main actor.
    ///
    /// - Parameter result: The scoring result to apply.
    private func applyScoringResult(_ result: ScoringResult) {
        guard let session = session else { return }

        // Find document by PMID
        guard let document = (session.documents ?? []).first(where: { $0.pmid == result.pmid }) else {
            return
        }

        // Record usage for this document (if available - checkpointed results won't have usage)
        if let usage = result.usage {
            recordUsage(usage, operationType: "scoring")
        }

        if result.isSuccess, let score = result.score {
            document.relevanceScore = score
            document.scoreExplanation = result.rationale
            document.scoredAt = Date()

            session.documentsScored += 1
            if score >= settings.minScoreThreshold {
                session.relevantDocumentsFound += 1
            }
            observeForManta(document, score: score, in: session)
        } else {
            // Scoring failed (network error or parse failure)
            document.scoreParseFailed = true
            document.scoreExplanation = result.rationale ?? result.errorMessage
            document.scoredAt = Date()

            session.documentsScored += 1  // Count as scored (attempted)
        }

        // Save immediately so UI updates
        try? modelContext.save()

        // Handle errors asynchronously
        if result.isError, let errorMessage = result.errorMessage {
            let sessionIdString = session.id.uuidString
            Task { [weak self] in
                await self?.handleScoringErrorMessage(
                    pmid: result.pmid,
                    step: "scoring",
                    message: errorMessage,
                    sessionId: sessionIdString
                )
            }
        }
    }

    /// Compute embedding-based similarity scores for all documents using HyDE.
    ///
    /// Uses Hypothetical Document Embedding (HyDE) approach:
    /// 1. Generate a hypothetical abstract that would answer the claim
    /// 2. Embed that hypothetical abstract
    /// 3. Compare against actual document abstracts
    ///
    /// This produces better similarity scores than comparing short claims to long abstracts.
    private func computeEmbeddingScores() async {
        guard let session = session else {
            return
        }

        let unscoredDocs = (session.documents ?? []).filter { $0.embeddingScore == nil }
        guard !unscoredDocs.isEmpty else {
            return
        }

        updateProgress(.scoringDocuments, "Generating hypothetical document...")

        // Generate HyDE - a hypothetical abstract that would answer the claim
        let hydeText: String
        do {
            hydeText = try await generateHypotheticalDocument(for: session.claim)
        } catch where stopRequested {
            // Stopped, not failed. Scores against the bare claim would be
            // saved, and no later run recomputes a document that has one
            return
        } catch {
            // Embedding scores rank documents beside the model's own scores;
            // the bare claim still ranks them, less sharply
            logger.warning("Hypothetical document failed, scoring against the claim: \(error.localizedDescription)")
            hydeText = session.claim
        }

        updateProgress(.scoringDocuments, "Computing embedding scores...")

        // Prepare documents for batch scoring
        let documentsData = unscoredDocs.map { doc in
            (title: doc.title, abstract: doc.abstract)
        }

        // Compute scores using HyDE text instead of raw claim
        let scores = EmbeddingService.scoreDocuments(
            claim: hydeText,
            documents: documentsData
        )

        // Apply scores to documents
        for (index, document) in unscoredDocs.enumerated() {
            if let score = scores[index] {
                document.embeddingScore = score
            }
        }

        try? modelContext.save()
    }

    /// Generate a hypothetical document (HyDE) for embedding comparison.
    ///
    /// Creates a synthetic abstract that would ideally answer the medical claim,
    /// providing richer semantic content for embedding comparison.
    ///
    /// - Parameter claim: The medical claim to generate a hypothetical document for.
    /// - Returns: A hypothetical abstract text.
    /// - Throws: `LLMError.emptyResponse` when the answer holds no text, so the
    ///   caller scores against the claim, as for any other failure.
    private func generateHypotheticalDocument(for claim: String) async throws -> String {
        guard let llmService = llmService else {
            throw LLMError.invalidConfiguration("LLM service not initialized")
        }

        // Use centralized prompt template for HyDE generation
        let prompt = PromptTemplates.hydeGeneration(claim: claim)

        let messages = [LLMService.userMessage(prompt)]
        let (response, usage) = try await llmService.chat(
            messages: messages,
            temperature: 0.7,
            maxTokens: WorkflowConstants.generationMaxTokens
        )

        // Record usage for budget tracking
        recordUsage(usage, operationType: "hyde_generation")

        return try Self.hypotheticalDocument(fromAnswer: response)
    }

    /// The HyDE answer's text, trimmed; an empty one throws `LLMError.emptyResponse`:
    /// embedded as the document it would score every paper against nothing (#819).
    nonisolated static func hypotheticalDocument(fromAnswer answer: String) throws -> String {
        let text = answer.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { throw LLMError.emptyResponse }
        return text
    }

    /// Extract citations from relevant documents using parallel processing.
    ///
    /// Uses `ParallelCitationService` to extract citations from multiple documents
    /// concurrently. Concurrency level is auto-detected based on provider:
    /// - Cloud APIs (Anthropic, OpenAI, etc.): 3 concurrent requests
    /// - Local inference (Ollama): 1 (sequential)
    ///
    /// - Parameter retryingFullText: The reader asked to retry full-text
    ///   retrieval: with the setting on, papers an earlier attempt found no
    ///   source for are asked again, and a relevant paper whose full text its
    ///   citations have not read (fetched or uploaded) has them replaced by
    ///   ones from the text. One whose text the run budget leaves out keeps
    ///   the citations it has.
    /// - Returns: How many papers' citations were extracted, successfully,
    ///   with a full text in the prompt.
    @discardableResult
    private func extractCitations(retryingFullText: Bool = false) async throws -> Int {
        guard let session = session, let llmService = llmService else { return 0 }

        fullTextNotice = nil

        // Before the filter below: transparency analysis reads the same text,
        // so a paper that already has its citations still gets fetched.
        if settings.autoFetchFullTextEnabled {
            try await fetchFullTextsForTopDocuments(retrying: retryingFullText)
        }
        let replacing: Set<PersistentIdentifier> = retryingFullText
            ? Set((session.documents ?? []).filter(hasUnreadFullText).map(\.persistentModelID))
            : []

        let relevantDocs = (session.documents ?? []).filter {
            $0.meetsThreshold(settings.minScoreThreshold)
                && (($0.citations ?? []).isEmpty || replacing.contains($0.persistentModelID))
        }

        guard !relevantDocs.isEmpty else { return 0 }

        // Check budget before starting
        try checkBudget()

        // Auto-detect concurrency based on provider
        let providerURL = URL(string: settings.llmBaseURL) ?? URL(string: "http://localhost")!
        let concurrency = ConcurrencyDetector.detectConcurrency(
            providerURL: providerURL,
            userOverride: nil
        )

        // Build document lookup for applying results
        var documentsByPMID: [String: Document] = [:]
        for doc in relevantDocs {
            documentsByPMID[doc.pmid] = doc
        }

        // Create citation inputs (thread-safe structs)
        var inputs = relevantDocs.map { doc in
            let fullText = FullTextAutoFetch.citationFullText(
                for: doc,
                autoFetchEnabled: settings.autoFetchFullTextEnabled,
                minScoreThreshold: settings.minScoreThreshold,
                autoFetchMinScore: settings.fullTextAutoFetchMinScore
            )
            return CitationInput(
                pmid: doc.pmid,
                title: doc.title,
                abstract: doc.abstract,
                authors: doc.formattedAuthors,
                year: doc.year ?? 0,
                fullText: fullText
            )
        }

        // The budget check above is made once, before every call; a full text
        // is read whole, a call per window, so it no longer bounds the batch.
        if inputs.contains(where: { $0.fullText != nil }) {
            let perToken = CostCalculator.calculateCost(
                model: settings.llmModel,
                inputTokens: WorkflowConstants.tokensPerMillion,
                outputTokens: 0
            ) / Double(WorkflowConstants.tokensPerMillion)
            let fitted = FullTextAutoFetch.fittingBudget(
                inputs,
                remainingUSD: settings.maxRunBudgetUSD - session.estimatedCostUSD,
                usdPerInputToken: perToken
            )
            inputs = fitted.inputs
            if fitted.droppedCount > 0 {
                logger.warning("Full text dropped for \(fitted.droppedCount) paper(s) to stay within the run budget")
                fullTextNotice = [fullTextNotice, FullTextAutoFetch.budgetNotice(droppedCount: fitted.droppedCount)]
                    .compactMap { $0 }.joined(separator: " ")
            }
        }

        // Every paper being replaced was given its text above, so one without
        // it now lost it to the budget: it keeps the citations it has rather
        // than paying for the same abstract again, and stays unread
        inputs.removeAll { input in
            guard input.fullText == nil, let document = documentsByPMID[input.pmid] else { return false }
            return replacing.contains(document.persistentModelID) && !(document.citations ?? []).isEmpty
        }
        guard !inputs.isEmpty else { return 0 }
        let readingFullText = Set(inputs.filter { $0.fullText != nil }.map(\.pmid))

        // Create parallel citation service
        let citationService = ParallelCitationService(
            llmService: llmService,
            maxConcurrent: concurrency
        )

        let total = inputs.count
        updateProgress(.extractingCitations, "Extracting citations 0/\(total)...")

        // Extract citations in parallel with incremental result handling
        let results = await citationService.extractCitations(
            inputs,
            claim: session.claim,
            onProgress: { @MainActor [weak self] (pmid: String, completed: Int, total: Int) in
                self?.updateProgress(.extractingCitations, "Extracting citations \(completed)/\(total)...")
            },
            onResult: { @MainActor [weak self] result in
                // Apply result immediately on main actor for UI update
                self?.applyCitationResult(
                    result, readFullText: readingFullText.contains(result.pmid), replacingCitationsOf: replacing
                )
            }
        )
        let failedReads = results.filter { $0.isError && readingFullText.contains($0.pmid) }.count
        if failedReads > 0 {
            fullTextNotice = [fullTextNotice, Self.fullTextExtractionFailureNotice(count: failedReads)]
                .compactMap { $0 }.joined(separator: " ")
        }
        return results.filter { $0.isSuccess && readingFullText.contains($0.pmid) }.count
    }

    /// The notice for full texts whose citation extraction failed.
    ///
    /// - Parameter count: How many papers' extraction failed.
    /// - Returns: A sentence saying so; each failure is logged as it arrives.
    static func fullTextExtractionFailureNotice(count: Int) -> String {
        "Citations could not be extracted from \(count) full text\(count == 1 ? "" : "s"); "
            + "\(count == 1 ? "that paper keeps the citations it had" : "those papers keep the citations they had"). "
            + "Try again later."
    }

    /// Whether a relevant paper has a full text its citations have not read.
    private func hasUnreadFullText(_ document: Document) -> Bool {
        document.meetsThreshold(settings.minScoreThreshold)
            && document.fullTextUnreadByCitations
            && FullTextAutoFetch.citationFullText(
                for: document,
                autoFetchEnabled: settings.autoFetchFullTextEnabled,
                minScoreThreshold: settings.minScoreThreshold,
                autoFetchMinScore: settings.fullTextAutoFetchMinScore
            ) != nil
    }

    /// Retrieve the full text of the top-scoring documents, one at a time.
    ///
    /// One at a time because the chain talks to Europe PMC, Unpaywall and
    /// publishers, which are rate limited, and a PDF can take minutes.
    ///
    /// A document no source had is recorded as such and is not asked again. Any
    /// other failure leaves the document as it was, so the next run retries it,
    /// and is named in ``fullTextNotice``: a paper missing its full text is
    /// otherwise indistinguishable from one that never had any. Neither stops
    /// the run, since the abstract still makes a report.
    ///
    /// - Parameter retrying: The reader asked to retry, so papers no source had are asked again.
    /// - Throws: `CancellationError` when the user stops the run.
    private func fetchFullTextsForTopDocuments(retrying: Bool = false) async throws {
        guard let session = session else { return }

        let targets = FullTextAutoFetch.documentsToFetch(
            from: session.documents ?? [],
            minScoreThreshold: settings.minScoreThreshold,
            autoFetchMinScore: settings.fullTextAutoFetchMinScore,
            retrying: retrying
        )
        guard !targets.isEmpty else { return }

        let service = BMLFullTextService.create(from: settings, library: BMLFullTextService.appLibrary())

        let failures = try await FullTextAutoFetch.retrieve(
            targets,
            fetch: { document in
                // The reader may upload a copy while the targets are fetched:
                // theirs stands, and no fetch may record it as missing
                guard !document.holdsUploadedFullText else { return }
                let bmlResult: BMLFullTextResult
                do {
                    bmlResult = try await service.fetchFullText(for: document)
                } catch FullTextError.noFullTextAvailable where document.holdsUploadedFullText {
                    return
                }
                guard !document.holdsUploadedFullText else { return }
                if let kept = FullTextAutoFetch.storedLinkKept(document, refetched: bmlResult) {
                    throw kept
                }
                document.applyFullTextResult(BioMedLitAdapters.toAppFullTextResult(bmlResult))
            },
            persist: { try modelContext.save() },
            onProgress: { position, total in
                updateProgress(.extractingCitations, "Retrieving full text \(position)/\(total)...")
            }
        )

        for failure in failures {
            logger.error(
                "Automatic full text step failed for \(failure.document.id) (\(failure.document.title)): \(failure.error.localizedDescription)"
            )
        }
        if !failures.isEmpty {
            fullTextNotice = Self.fullTextFailureNotice(for: failures.map { $0.document.title })
        }
    }

    /// A one-line summary of the documents whose full text could not be fetched.
    ///
    /// Names them while the list is short, counts past that; each failure is
    /// logged individually either way.
    ///
    /// - Parameter titles: Titles of the documents that failed, in run order.
    /// - Returns: A sentence naming or counting the failures.
    static func fullTextFailureNotice(for titles: [String]) -> String {
        if titles.count <= WorkflowConstants.maxFailedTitlesToName {
            return "Full text could not be retrieved or stored for: \(titles.joined(separator: "; ")). Where none was stored, the abstract was used."
        }
        return "Full text could not be retrieved or stored for \(titles.count) documents. Where none was stored, the abstract was used."
    }

    /// Apply a citation result to the corresponding document.
    ///
    /// Called incrementally as each document completes citation extraction to update the UI immediately.
    /// Must be called on the main actor.
    ///
    /// - Parameters:
    ///   - result: The citation result to apply.
    ///   - readFullText: Whether the extraction had the paper's full text in its prompt.
    ///   - replacing: Documents whose existing citations a successful result
    ///     with passages replaces.
    private func applyCitationResult(
        _ result: CitationResult, readFullText: Bool, replacingCitationsOf replacing: Set<PersistentIdentifier>
    ) {
        guard let session = session else { return }

        // Find document by PMID
        guard let document = (session.documents ?? []).first(where: { $0.pmid == result.pmid }) else {
            return
        }

        if let failure = result.errorMessage {
            // The paper keeps what it had, and a retry asks again
            logger.error("Citation extraction failed for \(result.pmid): \(failure)")
        } else {
            document.citationsReadFullText = readFullText
            // Only once new ones exist: a failed extraction, or one that found
            // nothing in the text, keeps the old
            if replacing.contains(document.persistentModelID) && !result.passages.isEmpty {
                for old in document.citations ?? [] {
                    modelContext.delete(old)
                    session.citationsExtracted = max(0, session.citationsExtracted - 1)
                }
            }
            for passage in result.passages {
                let citation = Citation(passage: passage.text, context: passage.relevance)
                citation.document = document
                modelContext.insert(citation)
                session.citationsExtracted += 1
            }
        }

        // Record usage if available
        if let usage = result.usage {
            recordUsage(usage, operationType: "citation")
        }

        // Save immediately so UI updates
        try? modelContext.save()
    }

    // MARK: - Transparency Analysis

    /// Analyze transparency for all documents that meet the score threshold.
    ///
    /// Runs sequentially to respect API rate limits. Failures on individual
    /// documents are logged and do not block the workflow. A document left
    /// without a rating is named by ``transparencyNotice``, which reads the
    /// documents rather than this pass.
    ///
    /// - Parameter analyze: Analyses one article; `nil` uses
    ///   ``TransparencyAnalysisService`` built from the settings.
    func analyzeTransparency(using analyze: TransparencyAnalysis? = nil) async {
        guard let session = session else { return }

        // Stale results are re-run, not skipped. Filtering on presence alone left
        // every result from an earlier analyzer permanently excluded — the version
        // stamp would mark it stale forever while nothing ever refreshed it, and
        // the only remedy shipped was a per-document button in a detail sheet.
        //
        // The last filter is the same gate the report views use. Without it,
        // every document whose only identifier is a thesis or preprint
        // accession was still handed to
        // `analyze`, which throws `noIdentifiers` by design — a guaranteed
        // round trip to a guaranteed failure, once per document. 60 of 100
        // sampled `SRC:ETH OR SRC:CBA OR SRC:HIR` records carry no DOI, so this
        // is the common case for that population rather than an edge.
        let documentsToAnalyze = (session.documents ?? [])
            .filter { $0.meetsThreshold(settings.minScoreThreshold) }
            // A result produced before this run fetched the paper's full text
            // cannot have seen the statements that live there.
            .filter {
                FullTextAutoFetch.needsTransparencyPass($0, autoFetchEnabled: settings.autoFetchFullTextEnabled)
            }
            .filter { $0.canAnalyzeTransparency }

        guard !documentsToAnalyze.isEmpty else {
            updateProgress(.analyzingTransparency, "No documents to analyze for transparency")
            return
        }

        // Built once for the whole pass, not once per document
        let analyze = analyze ?? { [service = TransparencyAnalysisService.create(from: settings)] doi, pmid, fullText in
            try await service.analyze(doi: doi, pmid: pmid, fullText: fullText)
        }
        for (index, document) in documentsToAnalyze.enumerated() {
            if stopRequested { break }

            updateProgress(
                .analyzingTransparency,
                "Analyzing transparency (\(index + 1)/\(documentsToAnalyze.count))..."
            )

            do {
                let result = try await analyze(
                    // Not the raw field: it may be an empty string straight
                    // from a provider's JSON, which `analyze`'s own guard reads
                    // as present and then searches CrossRef for.
                    document.usableDOI,
                    // Not the raw slot: it also holds thesis and case-report
                    // accessions, and `analyze` searches PubMed with whatever
                    // it is given, then adopts the first hit's title, journal,
                    // authors and DOI. A bare Europe PMC accession would file
                    // an unrelated article's funding and conflicts under this
                    // document (#212).
                    document.pubmedID,
                    // Not `fullTextContent`: an abstract-only deposit's text
                    // is an abstract, and must not be analysed as a body.
                    document.analyzableFullText
                )
                // A result that could not be stored is a failed analysis: the
                // document keeps whatever it held before. The store logs why,
                // but under the PMID, which is empty for preprints (#208)
                guard document.storeTransparencyResult(result) else {
                    logger.error(
                        """
                        Transparency result for \(document.id) \
                        (\(document.title)) could not be stored
                        """
                    )
                    continue
                }
                try? modelContext.save()
            } catch where stopRequested {
                // The run was stopped, whatever the abandoned request threw.
                // Not a failure, and it must not be counted as one or
                // reported as though something went wrong.
                break
            } catch {
                // Keyed by identity, not by `pmid`: that slot is empty for
                // exactly the documents this workflow has most trouble with,
                // which made the log line read "failed for : ..." (#208).
                logger.error(
                    """
                    Transparency analysis failed for \(document.id) \
                    (\(document.title)): \(error.localizedDescription)
                    """
                )
            }
        }

    }

    /// How the transparency notice earlier builds stored began when it named
    /// documents ("Transparency analysis failed for: A; B").
    ///
    /// Not wording to improve: sessions stored before #459 hold this exact
    /// text, and ``isStoredTransparencyNotice(_:)`` recognises them by it.
    private static let storedNamedNoticePrefix = "Transparency analysis failed for: "

    /// How the same notice began when it counted them ("Transparency analysis
    /// could not be completed for 4 documents"). Not to be reworded, as above.
    private static let storedCountedNoticePrefix = "Transparency analysis could not be completed for "

    /// What earlier builds stored in `errorMessage` when fetching more evidence
    /// was stopped beside a finished report. The report stood; nothing failed.
    private static let storedFetchCancelledNotice = "Additional evidence fetch cancelled"

    /// Why a run stopped, as earlier builds stored it in `errorMessage`: the
    /// user's cancel, a stop recorded as the run ended, and background
    /// expiry. A stop is not a failure, and this build writes none of them
    /// (``recordStop(of:)``). Not to be reworded: stored sessions hold this
    /// exact text.
    private static let storedStopReasons: Set<String> = [
        "Cancelled by user", "Cancelled", "Paused: App was backgrounded"
    ]

    /// Whether a session's stored `errorMessage` is a transparency notice an
    /// earlier build put there, rather than a failure of the run.
    ///
    /// Builds before #459 wrote the notice to that slot, and those sessions are
    /// still in the store until a later run clears it. Read as a failure, a
    /// finished report would offer to be generated again. Only the notice's
    /// two forms match: no other writer of the slot uses either prefix.
    ///
    /// - Parameter message: The session's stored `errorMessage`.
    /// - Returns: `true` when it is a stored transparency notice.
    static func isStoredTransparencyNotice(_ message: String) -> Bool {
        message.hasPrefix(storedNamedNoticePrefix)
            || message.hasPrefix(storedCountedNoticePrefix)
    }

    private func generateReport() async throws {
        guard let session = session, let llmService = llmService else { return }

        try checkBudget()

        let allCitations = (session.documents ?? []).flatMap { $0.citations ?? [] }
        let relevantDocCount = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count

        // A report must be able to say whether the search behind it was complete,
        // so a damaged record fails the session before the model is paid (#256)
        let shortfalls = try session.retrievalShortfalls()
        // The report keeps its own copy of that list, written here rather than
        // after the model has been paid: a record that cannot be written must
        // stop the report being made, since storing nothing would have the
        // report claim a complete search (#284).
        let shortfallsRecord = try SearchFailureReporting.reportRecord(for: shortfalls)

        // What the run saw: the checks it used, not whatever is stored now
        let snapshot = session.retractionSnapshot()
        // a scored paper no run screened (Find More Evidence on a session older
        // than the check) is unchecked, never silently clear (#657); one whose
        // entry this build cannot read is counted as such, never unchecked (#727)
        let unreadIDs = session.retractionSnapshotUnreadIDs()
        let unscreened = (session.documents ?? []).filter {
            snapshot[$0.id] == nil && !unreadIDs.contains($0.id) && $0.relevanceScore != nil
        }
        // a snapshot recorded but unreadable says so, never "never checked" (#662)
        let retraction: RetractionReportSection? = snapshot.isEmpty
            ? (session.retractionSnapshotUnread() ? .unread : nil) : RetractionReportSection(
            papers: (session.documents ?? []).compactMap { doc in
                snapshot[doc.id].map { (title: doc.title, check: $0) }
            } + unscreened.map { (title: $0.title, check: PaperRetractionCheck.failed(at: Date())) },
            // no run saw why those went unchecked, so the count stands alone
            causes: unscreened.isEmpty ? retractionRunCauses(covering: snapshot) : [],
            unread: unreadIDs.count)

        // Handle no evidence case using ReportFormatter
        guard !allCitations.isEmpty else {
            let noEvidenceContent = ReportFormatter.generateNoEvidenceContent(
                claim: session.claim,
                hadRelevantDocuments: relevantDocCount > 0,
                relevantDocCount: relevantDocCount
            )
            let report = EvidenceReport(
                verdict: .insufficientEvidence,
                summary: noEvidenceContent.summary,
                fullReport: ReportFormatter.standInReport(
                    noEvidenceContent.fullReport, shortfalls: shortfalls, retraction: retraction
                ),
                citationCount: 0,
                uniqueSourceCount: 0,
                documentsReviewed: session.documentsScored,
                searchShortfallsRecord: shortfallsRecord
            )
            // inserted before it is linked: linking an uninserted report to a
            // session that has one crashes SwiftData on iOS 18 / macOS 15
            modelContext.insert(report)
            session.report = report
            try? modelContext.save()
            return
        }

        // Format citations using ReportFormatter
        let citationData = allCitations.compactMap { citation -> ReportFormatter.CitationData? in
            guard let doc = citation.document else { return nil }
            return ReportFormatter.CitationData(
                documentId: doc.id,
                authors: doc.formattedAuthors,
                year: doc.year ?? 0,
                title: doc.title,
                passage: citation.passage
            )
        }
        let citationsText = ReportFormatter.formatCitationsForPrompt(citationData)

        // Use centralized prompt template for report generation
        let promptContext = PromptTemplates.ReportContext(
            claim: session.claim,
            citationsText: citationsText,
            citationCount: allCitations.count,
            documentCount: relevantDocCount
        )
        let prompt = PromptTemplates.reportGeneration(context: promptContext)

        let messages = [LLMService.userMessage(prompt)]
        let (response, usage) = try await llmService.chat(
            messages: messages,
            temperature: 0.3,
            maxTokens: WorkflowConstants.reportMaxTokens,
            jsonMode: true
        )

        recordUsage(usage, operationType: "report")

        // Parse report using ResponseParser
        let parsedReport = ResponseParser.parseReportResponse(response)
        let uniqueSources = Set(allCitations.compactMap { $0.document?.pmid }).count

        // Format references using ReportFormatter
        let relevantDocsForRefs = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }
        let referenceData = relevantDocsForRefs.map { doc in
            ReportFormatter.ReferenceData(
                authors: doc.formattedAuthors,
                year: doc.year,
                title: doc.title,
                journal: doc.journal,
                // The labelled form, not the raw slot. This list is
                // concatenated into `EvidenceReport.fullReport` and saved, so
                // a mislabelled identifier here is written down once and read
                // back by every later view and export (#212).
                identifier: doc.citationIdentifier?.labelled,
                caveat: snapshot[doc.id].flatMap { $0.isConcern ? RetractionText.concernCaveat($0) : nil }
            )
        }
        let references = ReportFormatter.formatReferences(referenceData)
        // The notice and the Methodology line are added by code, never by the model
        let completeReport = ReportFormatter.fullReport(
            analysis: parsedReport.fullReport,
            references: references,
            shortfalls: shortfalls,
            retraction: retraction
        )

        let report = EvidenceReport(
            verdict: parsedReport.verdict,
            summary: parsedReport.summary,
            fullReport: completeReport,
            citationCount: allCitations.count,
            uniqueSourceCount: uniqueSources,
            documentsReviewed: session.documentsScored,
            searchShortfallsRecord: shortfallsRecord
        )
        // inserted before it is linked (see the no-evidence report above)
        modelContext.insert(report)
        session.report = report
        try? modelContext.save()
    }

    // MARK: - Telling the user

    /// What this session's searches have failed to retrieve, as one sentence.
    ///
    /// Shown while the session proceeds, so the reader is not told only at the
    /// end that the evidence base was partial (#256). `nil` while every search
    /// has been complete.
    var incompleteSearchWarning: String? {
        guard let session = session else { return nil }
        do {
            return SearchFailureReporting.incompleteSearchWarning(try session.retrievalShortfalls())
        } catch {
            // A record that cannot be read is a warning of its own: this session
            // cannot say whether its search was complete, and every step that
            // would search or write a report refuses before spending anything
            return "What earlier searches failed to retrieve could not be read, "
                + "so this session cannot say whether its search was complete."
        }
    }

    /// What the reader is told when this session searched the claim in its
    /// own words; `nil` otherwise (``SearchQueryLog/claimSearchedNotice(for:)``).
    var claimSearchedNotice: String? {
        session.flatMap { SearchQueryLog.claimSearchedNotice(for: $0.searchQueries()) }
    }

    /// The error as the user is told about it.
    ///
    /// A failed search reaches the user as the contract's sentence and the
    /// advice that follows it; everything else as it is.
    ///
    /// - Parameter error: What the step raised.
    /// - Returns: The error to show and to store on the session.
    private func userFacing(_ error: Error) -> Error {
        guard let failed = error as? SearchFailedError else { return error }
        return ReportedSearchFailure(failure: failed)
    }

    // MARK: - Budget Management

    private func checkBudget() throws {
        guard let session = session else { return }

        // Use centralized BudgetChecker for validation
        let usage = BudgetChecker.Usage(
            currentRun: session.estimatedCostUSD,
            monthlyTotal: monthlyUsedUSD
        )
        let limits = BudgetChecker.Limits(
            perRun: settings.maxRunBudgetUSD,
            monthly: settings.monthlyBudgetUSD
        )
        try BudgetChecker.validate(usage: usage, limits: limits)
    }

    private func recordUsage(_ usage: LLMUsage, operationType: String) {
        guard let session = session else { return }

        // Update session totals
        session.recordUsage(
            inputTokens: usage.inputTokens,
            outputTokens: usage.outputTokens,
            model: settings.llmModel,
            provider: usage.provider
        )

        // Create usage record for monthly tracking
        let record = UsageRecord(
            sessionId: session.id,
            model: settings.llmModel,
            inputTokens: usage.inputTokens,
            outputTokens: usage.outputTokens,
            costUSD: usage.estimatedCostUSD,
            operationType: operationType
        )
        modelContext.insert(record)

        try? modelContext.save()
    }

    private func loadMonthlyUsage() async {
        let monthKey = UsageRecord.currentMonthKey
        let descriptor = FetchDescriptor<UsageRecord>(
            predicate: #Predicate { $0.monthKey == monthKey }
        )

        do {
            let records = try modelContext.fetch(descriptor)
            monthlyUsedUSD = records.reduce(0) { $0 + $1.costUSD }
        } catch {
            monthlyUsedUSD = 0
        }
    }

    // MARK: - Smart Search

    /// Minimum relevant documents before triggering smart search.
    ///
    /// Uses centralized constant from `WorkflowConstants` for maintainability.
    private var smartSearchThreshold: Int {
        WorkflowConstants.smartSearchThreshold
    }

    /// Ask the model for alternative search queries, asking again for an unusable answer.
    ///
    /// An answer that does not parse as a list of queries, or that has no
    /// content, is asked for again up to ``WorkflowConstants/maxQueryRetries``
    /// more times, each a paid call (user's decision, 2026-09-16). Generating
    /// the queries is not a source's failure, so none of this records a
    /// shortfall.
    ///
    /// - Returns: The queries, or an empty list when no answer held one.
    /// - Throws: ``SmartSearchError/queryGenerationFailed`` when the request to
    ///   the model failed, which costs nothing and leaves smart search available;
    ///   ``SmartSearchError/refused`` when the model declined to answer (#819).
    private func generateAlternativeQueries() async throws -> [StructuredQuery] {
        guard let session = session, let llmService = llmService else { return [] }

        // Use centralized prompt template for alternative query generation
        let context = PromptTemplates.AlternativeQueryContext(
            claim: session.claim,
            initialQuery: session.pubmedQuery,
            totalResults: session.pubmedTotalResults,
            relevantCount: session.relevantDocumentsFound,
            triedQueries: triedAlternativeQueries(of: session).map { query in
                query.map(\.name).joined(separator: " AND ")
            }
        )
        let prompt = PromptTemplates.alternativeQueries(context: context)
        let messages = [LLMService.userMessage(prompt)]

        for attempt in 0...WorkflowConstants.maxQueryRetries {
            try checkBudget()
            try Task.checkCancellation()

            let response: String
            let usage: LLMUsage
            do {
                (response, usage) = try await llmService.chat(
                    messages: messages,
                    temperature: 0.3,
                    maxTokens: WorkflowConstants.generationMaxTokens,
                    jsonMode: true
                )
            } catch where stopRequested {
                // A stopped run, whatever the request threw as it was
                // abandoned: not a reason to tell the user smart search failed
                throw CancellationError()
            } catch LLMError.refused {
                // Answered, not failed: asked again the model would decline again.
                // Its tokens go unrecorded, as other failed replies' do (#834)
                throw SmartSearchError.refused
            } catch let error as LLMError where error.isCut && !error.retryFailed {
                // Still cut after its retries: none of its queries is searched,
                // not even the complete ones, and it is not asked again (#831).
                // A failed retry is a failed request, below: the model's answer
                // to it was not heard, so smart search stays available (#842)
                throw SmartSearchError.cutOff
            } catch {
                // A request that failed asks nothing and pays nothing
                // The type only: provider text can carry a credential, as on the desktop (#330)
                logger.warning("Alternative queries could not be asked for (\(String(describing: type(of: error))))")
                throw SmartSearchError.queryGenerationFailed
            }

            recordUsage(usage, operationType: "smart_search")

            let queries = ResponseParser.parseStructuredQueryArray(response)
            if !queries.isEmpty {
                return queries
            }
            if attempt < WorkflowConstants.maxQueryRetries {
                updateProgress(.searchingPubMed, "Asking again for alternative search strategies...")
            }
        }
        return []
    }

    /// Execute smart search with alternative queries.
    ///
    /// What the queries lose is held back until one of them has found a new
    /// document, and is then recorded before any later document is saved. When
    /// failures leave every query with nothing and the user asked for more
    /// evidence, that is a failed search: nothing is kept, and smart search
    /// stays available to try again (#256).
    ///
    /// - Parameter askedForMoreEvidence: Whether the user asked for more
    ///   evidence, rather than the workflow running smart search on its own.
    /// - Throws: ``BioMedLit/SearchFailedError`` when the user asked for more
    ///   evidence and failures left the queries with no new document;
    ///   ``SmartSearchError`` when the queries could not be generated.
    private func executeSmartSearch(askedForMoreEvidence: Bool = false) async throws {
        guard let session = session else { return }

        // A fresh attempt answers for itself: an earlier attempt's notice would
        // otherwise outlive the reason it was shown
        smartSearchNotice = nil

        // Refuse to spend anything before a damaged record of what earlier
        // searches lost has been read
        _ = try session.retrievalShortfalls()

        // Generate alternative structured queries
        updateProgress(.searchingPubMed, "Generating alternative search strategies...")
        let alternatives: [StructuredQuery]
        do {
            alternatives = try await generateAlternativeQueries()
        } catch let error as SmartSearchError where error == .refused || error == .cutOff {
            // Marked as tried, as an unusable answer is: the workflow does not ask
            // and pay again on its own
            session.smartSearchEnabled = true
            try? modelContext.save()
            throw error
        }

        guard !alternatives.isEmpty else {
            // No answer held a usable query: marked as tried, so the workflow
            // does not ask and pay again on its own (a request for more
            // evidence still runs a fresh round), and the user is told why
            session.smartSearchEnabled = true
            try? modelContext.save()
            throw SmartSearchError.noUsableQuery
        }

        // Each query is added once it has run, after the earlier rounds', so the next round is told of them all
        var tried = triedAlternativeQueries(of: session)
        session.currentAlternativeQueryIndex = 0

        // Track already-fetched PMIDs
        let existingPmids = Set((session.documents ?? []).map { $0.pmid })
        session.fetchedPmids = existingPmids.joined(separator: ",")

        onSmartSearchActivated?("Trying \(alternatives.count) alternative search strategies...")

        // Held back until a query has found a new document: a request for more
        // evidence that finds nothing keeps nothing
        var pendingShortfalls: [RetrievalShortfall] = []
        var foundDocuments = false

        // Execute each alternative query. A stop between queries or inside
        // one ends the loop: what the queries already run found is still
        // recorded below, with what they lost
        for (index, structuredQuery) in alternatives.enumerated() {
            if stopRequested { break }
            try checkBudget()

            session.currentAlternativeQueryIndex = index

            // Build a description from the first concept's name
            let queryDescription = structuredQuery.concepts.first?.name ?? "alternative \(index + 1)"
            updateProgress(.searchingPubMed, "Smart search \(index + 1)/\(alternatives.count): \(queryDescription)...")

            let found: Bool
            let lostBefore = pendingShortfalls.count
            do {
                found = try await executeAlternativeQuery(
                    structuredQuery, pendingShortfalls: &pendingShortfalls
                )
            } catch where stopRequested {
                // The search request was abandoned: thrown on, it would skip
                // recording what the earlier queries lost
                break
            }
            foundDocuments = foundDocuments || found
            // A query a source could not answer has not run: a later round may ask it again
            if found || pendingShortfalls.count == lostBefore {
                tried.append(structuredQuery.concepts)
                recordTriedAlternativeQueries(tried, in: session)
            }

            // Check if we now have enough relevant documents
            let relevant = (session.documents ?? []).filter { $0.meetsThreshold(settings.minScoreThreshold) }.count
            if relevant >= settings.minRelevantDocuments {
                updateProgress(.searchingPubMed, "Found enough relevant documents with smart search")
                break
            }
        }

        let stopped = stopRequested
        if !foundDocuments, askedForMoreEvidence, let failed = SearchFailedError(shortfalls: pendingShortfalls) {
            // Nothing is kept, and smart search stays available to try again.
            // A stop is not a failed search
            if stopped { throw CancellationError() }
            throw failed
        }

        // Smart search ran, so no later batch generates its queries again.
        // One that was stopped did not run all its queries: it stays available.
        if !stopped {
            session.smartSearchEnabled = true
        }
        try session.recordRetrievalShortfalls(pendingShortfalls)
        try? modelContext.save()

        // Scoring does not throw when stopped, so without this the caller
        // carried on as though smart search had finished, and could ask the
        // user to fetch more over the cancel's record (#462)
        if stopped { throw CancellationError() }
    }

    /// The alternative queries earlier smart search rounds ran, each as its concepts.
    ///
    /// Empty before the first round, or when the stored record cannot be read
    /// (logged; the next query run replaces it).
    private func triedAlternativeQueries(of session: FactCheckSession) -> [[SearchConcept]] {
        guard let data = session.alternativeQueries?.data(using: .utf8) else { return [] }
        do {
            return try JSONDecoder().decode([[SearchConcept]].self, from: data)
        } catch {
            logger.error("Unreadable record of the alternative queries already run: \(error.localizedDescription)")
            return []
        }
    }

    /// Store the alternative queries run so far, for the next round's prompt.
    ///
    /// - Parameters:
    ///   - tried: Every query run, earlier rounds' first, each as its concepts.
    ///   - session: The session to store them on.
    private func recordTriedAlternativeQueries(_ tried: [[SearchConcept]], in session: FactCheckSession) {
        do {
            session.alternativeQueries = String(decoding: try JSONEncoder().encode(tried), as: UTF8.self)
        } catch {
            logger.error("Could not record the alternative queries already run: \(error.localizedDescription)")
        }
    }

    /// Execute a single alternative structured query, avoiding duplicates.
    ///
    /// Searches using the current provider (from search options) with the given
    /// structured query, then scores any new documents found.
    ///
    /// - Parameters:
    ///   - query: The structured query to execute.
    ///   - pendingShortfalls: What earlier alternative queries lost and has not
    ///     been recorded yet; this query's losses are added, and everything is
    ///     recorded once this query has found a new document.
    /// - Returns: Whether the query found a document the session did not hold.
    private func executeAlternativeQuery(
        _ query: StructuredQuery,
        pendingShortfalls: inout [RetrievalShortfall]
    ) async throws -> Bool {
        guard let session = session else { return false }

        // Get already-fetched PMIDs
        let fetchedPmidSet = Set((session.fetchedPmids ?? "").split(separator: ",").map(String.init))

        // Build provider-specific query string with user's preprint preference
        let appProvider = currentSearchOptions?.provider ?? .pubmed
        var queryWithPrefs = query
        queryWithPrefs.excludePreprints = !(currentSearchOptions?.includePreprints ?? false)
        // Build query string using type-safe wrapper
        let queryString = BioMedLitAdapters.buildQuery(from: queryWithPrefs, for: appProvider)

        // An alternative query starts its own search, so it continues no paging
        let batchNumber = session.batchesFetched + 1
        let options = SearchOptions(
            provider: appProvider,
            includePreprints: currentSearchOptions?.includePreprints ?? false,
            maxResults: settings.batchSize,
            batchNumber: batchNumber
        )

        // Use unified search service
        let result = try await SearchServiceFactory.search(
            query: queryString,
            options: options,
            settings: settings
        )

        // An alternative query's loss is never reported as the source never
        // having been searched: the original query's results are in the report
        let shortfalls = result.shortfalls.map { $0.belongingTo(.alternative) }

        // Filter out already-fetched PMIDs from result
        let newArticles = result.articles.filter { !fetchedPmidSet.contains($0.pmid) }

        guard !newArticles.isEmpty else {
            // A query that was answered is listed with what it found, which
            // was nothing new; one a source could not answer has not run
            if shortfalls.isEmpty {
                session.recordSearchQuery(
                    alternativeQueryRecord(queryString, provider: appProvider, documentIDs: [], totalHits: result.totalCount)
                )
            }
            // Held back: one query failing does not end smart search
            pendingShortfalls += shortfalls
            return false
        }

        // What the queries lost is recorded before any document is saved
        pendingShortfalls += shortfalls
        try session.recordRetrievalShortfalls(pendingShortfalls)
        pendingShortfalls = []

        // Create Document objects from UnifiedArticleMetadata
        var addedIDs: [String] = []
        for (index, article) in newArticles.enumerated() {
            let document = Document(
                pmid: article.pmid,
                title: article.title,
                abstract: article.abstract,
                authors: article.authors,
                batchNumber: batchNumber,
                resultPosition: session.documentsFound + index
            )
            document.applySearchMetadata(article, provider: result.provider)
            document.session = session

            modelContext.insert(document)
            addedIDs.append(document.id)
        }
        session.recordSearchQuery(
            alternativeQueryRecord(queryString, provider: appProvider, documentIDs: addedIDs, totalHits: result.totalCount)
        )

        // Update tracking
        session.documentsFound += newArticles.count
        session.batchesFetched += 1

        // Update fetched PMIDs
        var updatedPmids = fetchedPmidSet
        newArticles.forEach { updatedPmids.insert($0.pmid) }
        session.fetchedPmids = updatedPmids.joined(separator: ",")

        try? modelContext.save()

        // Score the new documents
        try await scoreNewDocuments(newArticles.map { $0.pmid })
        return true
    }

    /// The record of the initial query just run, marked when it is the
    /// claim's own words (``claimSearched``). Internal so a test can drive it.
    ///
    /// - Parameters:
    ///   - query: The query as sent.
    ///   - provider: The provider(s) it was sent to.
    ///   - documentIDs: The documents it added to the session.
    ///   - totalHits: The matches the source(s) reported.
    /// - Returns: The record, for ``FactCheckSession/recordSearchQuery(_:)``.
    func initialQueryRecord(
        _ query: String,
        provider: SearchProvider,
        documentIDs: [String],
        totalHits: Int
    ) -> SearchQueryRecord {
        SearchQueryRecord(
            kind: .initial,
            provider: provider.rawValue,
            query: query,
            europePMCQuery: FactCheckSession.europePMCForm(of: query, provider: provider),
            documentIDs: documentIDs,
            totalHits: totalHits,
            claimSearched: claimSearched ? true : nil
        )
    }

    /// The record of an alternative query just run.
    ///
    /// - Parameters:
    ///   - query: The query as sent.
    ///   - provider: The provider(s) it was sent to.
    ///   - documentIDs: The documents it added to the session.
    ///   - totalHits: The matches the source(s) reported.
    /// - Returns: The record, for ``FactCheckSession/recordSearchQuery(_:)``.
    private func alternativeQueryRecord(
        _ query: String,
        provider: SearchProvider,
        documentIDs: [String],
        totalHits: Int
    ) -> SearchQueryRecord {
        SearchQueryRecord(
            kind: .alternative,
            provider: provider.rawValue,
            query: query,
            europePMCQuery: FactCheckSession.europePMCForm(of: query, provider: provider),
            documentIDs: documentIDs,
            totalHits: totalHits
        )
    }

    /// Score only specific documents (by PMID) using checkpointed parallel processing.
    ///
    /// Called when fetching more evidence to score just the newly retrieved documents.
    /// Uses `CheckpointedScoringService` for resumable processing. Retracted
    /// documents are left out (``screenForRetraction(_:)``). Internal for tests.
    func scoreNewDocuments(_ pmids: [String]) async throws {
        guard let session = session, let llmService = llmService else { return }

        let candidates = (session.documents ?? []).filter {
            pmids.contains($0.pmid) && $0.relevanceScore == nil && !$0.scoreParseFailed
        }
        try await screenForRetraction(candidates)
        let leftOut = retractionLeavesOut()
        let docsToScore = candidates.filter { !leftOut($0) }
        guard !docsToScore.isEmpty else { return }

        // Check budget before starting
        try checkBudget()

        // Determine concurrency level based on provider
        let providerURL = URL(string: settings.llmBaseURL) ?? URL(string: "http://localhost")!
        let concurrency = ConcurrencyDetector.detectConcurrency(
            providerURL: providerURL,
            userOverride: settings.maxConcurrentRequests
        )

        // Create scoring inputs
        let inputs = docsToScore.map { doc in
            ScoringInput(
                pmid: doc.pmid,
                title: doc.title,
                abstract: doc.abstract,
                authors: doc.formattedAuthors,
                year: doc.year ?? 0,
                journal: doc.journal ?? "Unknown"
            )
        }

        // Build PMID-to-Document mapping
        var documentsByPMID: [String: Document] = [:]
        for doc in docsToScore {
            documentsByPMID[doc.pmid] = doc
        }

        // Create checkpointed scoring service (Phase 2)
        let scoringService = CheckpointedScoringService(
            checkpointManager: checkpointManager,
            llmService: llmService,
            maxConcurrent: concurrency
        )

        // Create progress tracker for UI updates
        let progressTracker = WorkflowProgressTracker { @MainActor [weak self] message in
            self?.updateProgress(
                .scoringDocuments,
                "Scoring new document \(message.current)/\(message.total)..."
            )
        }

        // Score documents with checkpointing
        let results = try await scoringService.scoreDocuments(
            inputs: inputs,
            claim: session.claim,
            sessionId: session.id.uuidString,
            progressDelegate: progressTracker
        )

        // Apply results to documents
        for result in results {
            guard let document = documentsByPMID[result.pmid] else {
                continue
            }

            if let usage = result.usage {
                recordUsage(usage, operationType: "scoring")
            }

            if result.isSuccess, let score = result.score {
                document.relevanceScore = score
                document.scoreExplanation = result.rationale
                document.scoredAt = Date()

                session.documentsScored += 1
                if score >= settings.minScoreThreshold {
                    session.relevantDocumentsFound += 1
                }
                observeForManta(document, score: score, in: session)
            } else {
                document.scoreParseFailed = true
                document.scoreExplanation = result.rationale ?? result.errorMessage
                document.scoredAt = Date()

                session.documentsScored += 1
            }
        }

        try? modelContext.save()
    }

    // MARK: - Retraction Screen

    /// Screens `documents` for retraction before they are scored, recording
    /// each document's check and the session's snapshot (unless that cannot
    /// be read as a whole, #726; a paper's unreadable entry is kept, never
    /// replaced, and the run reports not saved, #738), and setting
    /// ``retractionNotice`` for the run.
    ///
    /// Each document is checked at most once per run. One whose stored check
    /// ``PaperRetractionCheck/isReusable(now:publicationTypes:)`` is used
    /// without asking; what is stored and used otherwise follows
    /// ``Document/takeRetractionChecks(_:fresh:)``. A check that throws without a stop
    /// (a cancellation nobody asked for included) leaves every paper it
    /// was given unchecked for this run, unless its paper's label (any of its records') retracts it
    /// (``PaperRetractionCheck/failed(for:at:)``), and the run goes on.
    ///
    /// - Parameter documents: The documents about to be scored.
    /// - Throws: Cancellation when the run is stopped during the check, or,
    ///   after a stop, the check's own error; nothing is then recorded.
    private func screenForRetraction(_ documents: [Document]) async throws {
        guard let session else { return }
        if retractionRun.generation != runGeneration {
            retractionRun = RetractionRun(generation: runGeneration)
            retractionNotice = nil
            // the session is being worked on: its report is no longer the saved one
            retractionSavedWorkLine = nil
            retractionSavedWorkWarning = nil
        }
        let seen = Set(retractionRun.used.map(\.id))
        let unseen = documents.filter { !seen.contains($0.id) }
        guard !unseen.isEmpty else { return }
        var adopted = adoptSharedRetractionChecks(unseen)
        // one paper per paper key, from every document's evidence, as the desktop's `check` (#688)
        let papers = RetractionPaper.merged(unseen.map(\.retractionPaper))

        let now = Date()
        var used: [String: PaperRetractionCheck] = [:]
        var due: [(document: Document, paper: RetractionPaper)] = []
        for (document, paper) in zip(unseen, papers) {
            if let stored = document.retractionCheck,
               stored.isReusable(now: now, publicationTypes: paper.publicationTypes) {
                used[document.id] = stored
            } else {
                due.append((document: document, paper: paper))
            }
        }
        if !due.isEmpty {
            updateProgress(.scoringDocuments, Self.retractionProgressMessage)
            var checks: [RetractionPaper: PaperRetractionCheck] = [:]
            do {
                checks = try await (retractionCheck ?? productionRetractionCheck())(Self.distinct(due.map(\.paper)))
            } catch let error where !stopRequested {
                // a cancellation nobody asked for is a failure too, as in *Check again*
                logger.warning("Retraction check failed, its papers unchecked but those their label retracts: \(error.localizedDescription)")
            }
            // a stop the check did not throw for still records nothing
            if stopRequested { throw CancellationError() }
            // another session may have written a record during the check: read
            // them again, or the write back below would overwrite it (#651)
            adopted = adoptSharedRetractionChecks(unseen)
            for (_, paper) in due where checks[paper] == nil { retractionRun.failed.insert(paper) }
            used.merge(Document.takeRetractionChecks(
                due.map(\.document), fresh: due.map { checks[$0.paper] ?? .failed(for: $0.paper, at: now) }
            )) { _, taken in taken }
        }

        for (document, paper) in zip(unseen, papers) {
            guard let check = used[document.id] else { continue }
            retractionRun.used.append((id: document.id, paper: paper, check: check))
        }
        if adopted { shareRetractionChecks(unseen) }
        if !session.recordRetractionSnapshot(used) { retractionRun.unsaved = true }
        try? modelContext.save()
        retractionNotice = retractionRun.notice
    }

    /// Brings `documents`' stored checks up to their papers' records, which any
    /// session may have written (#651). A store that cannot be read leaves
    /// this session's own checks to decide, as before records existed.
    ///
    /// - Returns: Whether the records were read, so may be written back.
    private func adoptSharedRetractionChecks(_ documents: [Document]) -> Bool {
        // every document of a paper then decides by one copy (#688)
        defer { RetractionCheckRecord.unify(documents) }
        do {
            try RetractionCheckRecord.adopt(into: documents, in: modelContext)
            return true
        } catch {
            logger.warning("The papers' stored retraction checks could not be read; this session's are used: \(error.localizedDescription)")
            return false
        }
    }

    /// Writes `documents`' stored checks as their papers' records (#651).
    private func shareRetractionChecks(_ documents: [Document]) {
        do {
            try RetractionCheckRecord.share(from: documents, in: modelContext)
        } catch {
            logger.warning("The papers' retraction checks could not be stored for other sessions: \(error.localizedDescription)")
        }
    }

    /// Why this run's kept papers are unchecked, for the report's notice,
    /// when this run, in this generation, screened exactly the papers in
    /// `snapshot`; otherwise empty, and the notice gives the count alone (as
    /// the desktop's restored snapshot does), since a cause this run did not
    /// see would go unnamed.
    private func retractionRunCauses(covering snapshot: [String: PaperRetractionCheck]) -> [String] {
        guard retractionRun.generation == runGeneration,
              Set(retractionRun.used.map(\.id)) == Set(snapshot.keys) else { return [] }
        return retractionRun.causes
    }

    /// Whether this run leaves a document out as retracted: by the check the
    /// run used, as the desktop excludes by the verdicts its run returns, and
    /// by the stored check for a document the run did not screen. The stored
    /// check can differ from the one the run used: a row this build cannot
    /// read, or a stored clear standing against an outage, stays stored while
    /// the run uses the fresh check.
    private func retractionLeavesOut() -> (Document) -> Bool {
        let used = Dictionary(retractionRun.used.map { ($0.id, $0.check.isRetracted) }) { _, new in new }
        return { used[$0.id] ?? $0.isRetracted }
    }

    /// The production retraction check: the current Retraction Watch index
    /// (never waited for: refreshed at launch, and in the background when a
    /// run finds no usable copy), Crossref and the paper's label, with the
    /// contact address `CrossRefService` sends.
    private func productionRetractionCheck() -> RetractionCheck {
        let email = settings.ncbiEmail.isEmpty ? "user@medicalfactchecker.app" : settings.ncbiEmail
        let crossref = Self.crossrefLookup(email: email)
        return { papers in
            let now = Date()
            let index = await RetractionIndexStore.app.currentIndex(now: now)
            // a failed or aged-out refresh is tried again, for the next run
            if index == nil { RetractionIndexStore.refreshAppCopyInBackground() }
            return try await RetractionChecker(index: index, crossref: crossref)
                .check(papers, now: now)
        }
    }

    /// One Crossref lookup per contact address for the process, so its pacing
    /// holds across a run's screens and every workflow's (#647).
    private static var crossrefLookups: [String: RetractionCrossrefLookup] = [:]

    /// The process's Crossref lookup for `email`, made on first use.
    static func crossrefLookup(email: String) -> RetractionCrossrefLookup {
        if let lookup = crossrefLookups[email] { return lookup }
        let lookup = RetractionCrossrefLookup(email: email)
        crossrefLookups[email] = lookup
        return lookup
    }

    private func updateProgress(_ step: WorkflowStep, _ message: String) {
        progressMessage = message
        onProgress?(step, message)
    }
}

// MARK: - Smart Search Errors

/// Why smart search could not run its alternative queries (#256).
///
/// Generating the queries is not a literature source's failure, so neither of
/// these records a retrieval shortfall: the evidence base is whole, and what
/// went wrong is the model or its configuration.
enum SmartSearchError: LocalizedError, Equatable {
    /// The model's answers held no usable query, after every retry.
    ///
    /// Smart search is marked as tried, so the workflow does not ask and pay
    /// again on its own; a request for more evidence still runs a fresh round.
    case noUsableQuery

    /// The request to the model failed, so that request asked nothing and paid
    /// nothing. An earlier attempt in the same round may already have been
    /// billed, since each retry is a paid call.
    ///
    /// Smart search stays available to try again.
    case queryGenerationFailed

    /// The model declined to propose alternative queries (#819).
    ///
    /// Smart search is marked as tried, as for ``noUsableQuery``.
    case refused

    /// The model's answer was still cut off at its token limit after its
    /// retries with larger limits (#831): none of its queries is searched.
    ///
    /// Smart search is marked as tried, as for ``noUsableQuery``.
    case cutOff

    var errorDescription: String? {
        switch self {
        case .noUsableQuery:
            return "The model's answers held no usable alternative search query, "
                + "so no alternative search was run."
        case .queryGenerationFailed:
            return "Alternative searches could not be run: the model could not be asked for them. "
                + "Check the model and its key in Settings."
        case .refused:
            // The desktop's ANSWER_REFUSED_TEXT, with the app's name for the setting
            return "The model declined to propose alternative search queries, "
                + "so no alternative search was run. Another model, chosen in Settings, may answer."
        case .cutOff:
            // The desktop's ANSWER_CUT_OFF_TEXT, with the app's name for the setting
            return "The model's answer was cut off at its length limit, so no alternative "
                + "search was run. A model that writes out its reasoning first can use up "
                + "that limit; another model, chosen in Settings, may help."
        }
    }
}

/// A failed search as the user is told about it (#256).
///
/// Carries the contract's sentence and the advice that follows it, so a dialog
/// that shows an error's description shows both. Kept apart from
/// ``BioMedLit/SearchFailedError`` itself, whose description is the sentence
/// alone, which the advice is composed onto here.
struct ReportedSearchFailure: LocalizedError, Equatable {
    /// What failed.
    let failure: SearchFailedError

    var errorDescription: String? {
        SearchFailureReporting.failureMessage(failure)
    }
}

// MARK: - Progress Tracking (Phase 2)

/// Progress tracker that bridges CheckpointedScoringService progress to workflow UI.
///
/// This class implements `ProgressDelegate` to receive updates from the checkpointed
/// scoring service and forwards them to the workflow's progress callback.
///
/// The callbacks are `@MainActor` closures to ensure UI updates happen on the main thread.
final class WorkflowProgressTracker: ProgressDelegate, @unchecked Sendable {
    /// Callback for progress updates (called on main actor).
    private let onProgress: @MainActor (ProgressMessage) -> Void

    /// Callback for scoring result updates (called on main actor).
    private let onScoringResult: (@MainActor (ScoringResult) -> Void)?

    /// Create a workflow progress tracker.
    ///
    /// - Parameters:
    ///   - onProgress: Callback invoked on each progress update (runs on main actor).
    ///   - onScoringResult: Callback invoked when a document is scored (runs on main actor).
    init(
        onProgress: @escaping @MainActor (ProgressMessage) -> Void,
        onScoringResult: (@MainActor (ScoringResult) -> Void)? = nil
    ) {
        self.onProgress = onProgress
        self.onScoringResult = onScoringResult
    }

    func didReceiveProgress(_ message: ProgressMessage) async {
        await MainActor.run {
            onProgress(message)
        }
    }

    func didCompletePhase(_ step: String, count: Int) async {
        // Phase completion is handled by the workflow itself
    }

    func didEncounterError(_ pmid: String, step: String, error: String) async {
        // Errors are captured in results, no separate handling needed
    }

    func didScoreDocument(_ result: ScoringResult) async {
        if let callback = onScoringResult {
            await MainActor.run {
                callback(result)
            }
        }
    }
}
