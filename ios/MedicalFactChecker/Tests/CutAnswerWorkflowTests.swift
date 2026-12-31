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

import XCTest
import SwiftData
import BioMedLit
@testable import MedicalFactChecker

/// Answers every request cut at its limit: `length`, with more tokens than any
/// limit asked; or, when ``wholeAnswer`` is set, with that answer whole.
private final class AlwaysCutProtocol: URLProtocol {
    nonisolated(unsafe) static var requests = 0

    /// The answer every request gets whole (`stop`), or `nil` for a cut one.
    nonisolated(unsafe) static var wholeAnswer: String?

    /// The HTTP status every request after the first fails with, or `nil`.
    nonisolated(unsafe) static var retryStatus: Int?

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        Self.requests += 1
        if Self.requests > 1, let status = Self.retryStatus {
            let failed = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!
            client?.urlProtocol(self, didReceive: failed, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data("{}".utf8))
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        let whole = Self.wholeAnswer
        let answer: [String: Any] = [
            "choices": [[
                "message": ["role": "assistant", "content": whole ?? "{\"concepts\": ["],
                "finish_reason": whole == nil ? "length" : "stop",
            ]],
            "usage": ["prompt_tokens": 100, "completion_tokens": whole == nil ? 1_000_000 : 10, "total_tokens": 1_000_100],
        ]
        let http = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: http, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: try! JSONSerialization.data(withJSONObject: answer))
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

/// #831: a workflow step whose answer is still cut after three retries. The
/// query conversion searches the claim itself; smart search tells the user the
/// answer was cut and is marked as tried, so no later step pays again.
@MainActor
final class CutAnswerWorkflowTests: XCTestCase {
    private var container: ModelContainer!
    private var context: ModelContext!

    override func setUp() async throws {
        StringArrayTransformer.register()
        container = try ModelContainer(
            for: Schema(versionedSchema: SchemaV2.self),
            configurations: ModelConfiguration(isStoredInMemoryOnly: true)
        )
        context = ModelContext(container)
        AlwaysCutProtocol.requests = 0
        AlwaysCutProtocol.wholeAnswer = nil
        AlwaysCutProtocol.retryStatus = nil
    }

    override func tearDown() async throws {
        context = nil
        container = nil
    }

    private func workflow(for session: FactCheckSession) -> FactCheckWorkflow {
        context.insert(session)
        let workflow = FactCheckWorkflow(modelContext: context, modelContainer: container, settings: .shared)
        workflow.restoreForViewing(session)
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [AlwaysCutProtocol.self]
        workflow.useServices(
            llm: LLMService(
                baseURL: URL(string: "https://stub.invalid/v1")!, apiKey: "k", model: "m",
                session: URLSession(configuration: config)
            ),
            pubMed: BMLPubMedService.create(from: .shared)
        )
        return workflow
    }

    func testAQueryAnswerStillCutSearchesTheClaimItself() async throws {
        let session = FactCheckSession(claim: "Aspirin prevents stroke")

        try await workflow(for: session).convertClaimToQuery()

        XCTAssertEqual(AlwaysCutProtocol.requests, 4, "asked again three times")
        XCTAssertEqual(
            session.pubmedQuery,
            "Aspirin prevents stroke AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"
        )
    }

    func testACutAnswerWhoseRetryFailedFailsTheStep() async throws {
        // The provider was not reached: nothing is known of the model's query,
        // so the reader is not told it wrote none (#843)
        AlwaysCutProtocol.retryStatus = 503
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        let workflow = workflow(for: session)

        do {
            try await workflow.convertClaimToQuery()
            XCTFail("a failed retry must fail the step")
        } catch let error as LLMError {
            XCTAssertTrue(error.retryFailed, "\(error)")
            // The step's message leads with the outage, not the cut (#849)
            XCTAssertTrue(
                error.localizedDescription.hasPrefix("Asking ") && error.localizedDescription.contains("failed (HTTP 503)"),
                error.localizedDescription
            )
        }

        XCTAssertEqual(AlwaysCutProtocol.requests, 2, "the retry is one request")
        XCTAssertNil(session.pubmedQuery)
        XCTAssertFalse(workflow.claimSearched)
    }

    func testTheReaderIsToldTheClaimWasSearchedInItsOwnWords() async throws {
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        let workflow = workflow(for: session)

        // control: a query run before any answer was found unusable names
        // nothing, and is stored as before
        let unmarked = workflow.initialQueryRecord("aspirin[tiab]", provider: .pubmed, documentIDs: [], totalHits: 0)
        XCTAssertFalse(String(decoding: try JSONEncoder().encode(unmarked), as: UTF8.self).contains("claimSearched"))
        session.recordSearchQuery(unmarked)
        XCTAssertNil(workflow.claimSearchedNotice)

        try await workflow.convertClaimToQuery()
        session.recordSearchQuery(
            workflow.initialQueryRecord(
                try XCTUnwrap(session.pubmedQuery), provider: .pubmed, documentIDs: [], totalHits: 0
            )
        )

        XCTAssertEqual(workflow.claimSearchedNotice, SearchQueryLog.claimSearchedText)
    }

    func testAnAnswerWithNoSearchTermSearchesTheClaimItself() async throws {
        let claimItself = "Aspirin prevents stroke AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"

        // control: an answer with a term is the query, and nothing is told
        AlwaysCutProtocol.wholeAnswer = #"{"concepts": [{"name": "aspirin", "keywords": ["aspirin"]}]}"#
        let answered = FactCheckSession(claim: "Aspirin prevents stroke")
        let answeredWorkflow = workflow(for: answered)
        try await answeredWorkflow.convertClaimToQuery()
        XCTAssertFalse(answeredWorkflow.claimSearched)
        XCTAssertNotEqual(answered.pubmedQuery, claimItself)
        XCTAssertEqual(answered.pubmedQuery?.contains("aspirin"), true)

        // No concept, or none with a term: a query of the filters alone would
        // search everything that has an abstract
        // (blank terms are none, for the structured reader and the legacy one, #846)
        for empty in [
            #"{"concepts": []}"#, #"{"concepts": [{"name": "aspirin"}]}"#, #"{"concepts": [{"keywords": []}]}"#,
            #"{"concepts": [{"name": "x", "mesh_terms": [""], "keywords": [" "]}]}"#,
            #"{"concepts": [{"mesh_terms": [""], "keywords": [" "]}]}"#,
        ] {
            AlwaysCutProtocol.wholeAnswer = empty
            let session = FactCheckSession(claim: "Aspirin prevents stroke")
            let workflow = workflow(for: session)
            try await workflow.convertClaimToQuery()
            XCTAssertEqual(session.pubmedQuery, claimItself, empty)
            XCTAssertTrue(workflow.claimSearched, empty)
        }
    }

    func testAConversionAgainSearchesWhatItsOwnAnswerGave() async throws {
        let claimItself = "Aspirin prevents stroke AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        let workflow = workflow(for: session)
        let options = SearchOptions(provider: .pubmed)

        AlwaysCutProtocol.wholeAnswer = #"{"concepts": [{"name": "aspirin", "keywords": ["aspirin"]}]}"#
        try await workflow.convertClaimToQuery()
        XCTAssertEqual(try workflow.initialSearchQuery(for: options).contains("aspirin"), true)

        // An unusable answer next: the search runs the claim, not the earlier query
        AlwaysCutProtocol.wholeAnswer = #"{"concepts": []}"#
        try await workflow.convertClaimToQuery()
        XCTAssertTrue(workflow.claimSearched)
        XCTAssertEqual(try workflow.initialSearchQuery(for: options), claimItself)

        // And a usable answer after the fallback is no longer marked
        AlwaysCutProtocol.wholeAnswer = #"{"concepts": [{"name": "aspirin", "keywords": ["aspirin"]}]}"#
        try await workflow.convertClaimToQuery()
        XCTAssertFalse(workflow.claimSearched)
        XCTAssertNotEqual(try workflow.initialSearchQuery(for: options), claimItself)
    }

    func testALegacyAnswerWithATermIsTheQuery() async throws {
        // No concept name, so the structured parser refuses it and the legacy
        // reader builds the query
        AlwaysCutProtocol.wholeAnswer = #"{"concepts": [{"keywords": ["aspirin"]}]}"#
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        let workflow = workflow(for: session)

        try await workflow.convertClaimToQuery()

        XCTAssertFalse(workflow.claimSearched)
        XCTAssertEqual(
            session.pubmedQuery,
            "(aspirin[tiab]) AND hasabstract \(PubMedFilters.clinicalPublicationFilter)"
        )
    }

    func testAnAlternativeQueryAnswerStillCutSaysSoAndMarksSmartSearchTried() async {
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        session.pubmedQuery = "aspirin AND stroke"
        session.currentStep = .awaitingUserDecision

        await workflow(for: session).continueWithSmartSearch()

        XCTAssertEqual(AlwaysCutProtocol.requests, 4, "asked again three times")
        XCTAssertTrue(session.smartSearchEnabled, "marked as tried")
        XCTAssertEqual(
            session.errorMessage,
            "The model's answer was cut off at its length limit, so no alternative "
                + "search was run. A model that writes out its reasoning first can use up "
                + "that limit; another model, chosen in Settings, may help."
        )
    }

    func testAnAlternativeQueryAnswerWhoseRetryFailedIsAFailedRequest() async {
        // An outage, not a long answer: no advice to change models, and smart
        // search stays available to try again (#842)
        AlwaysCutProtocol.retryStatus = 503
        let session = FactCheckSession(claim: "Aspirin prevents stroke")
        session.pubmedQuery = "aspirin AND stroke"
        session.currentStep = .awaitingUserDecision

        await workflow(for: session).continueWithSmartSearch()

        XCTAssertEqual(AlwaysCutProtocol.requests, 2, "the retry is one request")
        XCTAssertFalse(session.smartSearchEnabled, "not marked as tried")
        XCTAssertEqual(session.errorMessage, SmartSearchError.queryGenerationFailed.localizedDescription)
    }
}
