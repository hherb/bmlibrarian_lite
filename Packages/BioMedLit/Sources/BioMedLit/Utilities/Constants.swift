// BMLibrarian Lite - Biomedical Literature Research Tool
// Copyright (C) 2024-2025 Dr Horst Herb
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

/// Constants for BioMedLit services.
public enum BioMedLitConstants {
    // MARK: - Europe PMC API

    /// Europe PMC REST API base URL.
    public static let europePMCBaseURL = "https://www.ebi.ac.uk/europepmc/webservices/rest"

    /// Europe PMC search endpoint.
    public static let europePMCSearchURL = "\(europePMCBaseURL)/search"

    /// Europe PMC as the reader's not-established sentence names it.
    public static let europePMCServiceName = "Europe PMC"

    /// Default page size for Europe PMC searches.
    public static let europePMCDefaultPageSize = 25

    /// Maximum page size for Europe PMC searches.
    public static let europePMCMaxPageSize = 1000

    /// Europe PMC ``availabilityCode`` values whose PDF may be downloaded.
    ///
    /// Europe PMC labels a ``fullTextUrl`` entry's access twice over: a display
    /// string (``availability``) and a short controlled code (``availabilityCode``).
    /// Both are read — the code decides when present, the string is the fallback
    /// for an entry carrying none.
    ///
    /// An allow-list, never a deny-list on "Subscription required": an unknown
    /// future value must under-credit, costing one retrieval, rather than send
    /// the app to download a paywalled PDF.
    ///
    /// bmlib issue #79 measured this over 600 recent MEDLINE records — of 1,263
    /// ``fullTextUrl`` entries, 326 were ``documentStyle=pdf``:
    ///
    /// | `availability` | code | entries | share |
    /// | --- | --- | --- | --- |
    /// | Open access | `OA` | 312 | 95.7% |
    /// | Free | `F` | 14 | 4.3% |
    /// | Subscription required | `S` | 0 | — |
    ///
    /// Accepting only "Free" discarded 95.7% of the free PDFs this tier exists to
    /// find. Which *site's* entries this tier takes is
    /// ``europePMCOwnPDFSite``: free PDFs on publishers' hosts carry the same codes.
    public static let europePMCFreePDFAvailabilityCodes: Set<String> = ["OA", "F"]

    /// The ``site`` of the ``fullTextUrl`` entries that are Europe PMC's own copy.
    ///
    /// Europe PMC's own copy is a `?pdf=render` URL or, for a preprint, an
    /// `api/fulltextRepo` URL. The same list also carries free PDFs Europe PMC
    /// took from Unpaywall or PubMedCentral, on publishers' and NCBI's hosts, and
    /// lists them *before* its own: of 800 live results, 232 offered both an
    /// Unpaywall and a Europe_PMC entry, the Unpaywall one first every time. Those
    /// are left to the Unpaywall and DOI tiers, which recognise bot walls. An
    /// entry naming no site is not taken: it may be a publisher's.
    public static let europePMCOwnPDFSite = "Europe_PMC"

    /// Europe PMC ``availability`` display strings accepted for an entry with no code.
    ///
    /// Consulted only when ``availabilityCode`` is absent — a code that is present
    /// but unrecognised is rejected without reading the label, so a future code
    /// cannot be admitted on the strength of a display string.
    public static let europePMCFreePDFAvailabilityLabels: Set<String> = ["Open access", "Free"]

    /// Europe PMC ``availabilityCode`` values known to mean "not downloadable".
    ///
    /// Not consulted when deciding — ``europePMCFreePDFAvailabilityCodes`` is the
    /// allow-list and remains the only thing that admits an entry. This exists so
    /// the rejection can be *reported* accurately: a paywalled `S` entry is
    /// routine and belongs at debug, while a code in neither set means Europe PMC
    /// has published a value this build has never evaluated, which is how bmlib
    /// issue #79 recurs and belongs at warning.
    public static let europePMCKnownUnavailablePDFCodes: Set<String> = ["S"]

    /// Europe PMC ``documentStyle`` marking a PDF entry.
    public static let europePMCPDFDocumentStyle = "pdf"

    /// Prefix of a Europe PMC preprint accession, e.g. `PPR1287966`.
    ///
    /// A preprint carries no PMID and no PMC ID, so this accession is the only
    /// identifier it has besides its DOI. Recognising it is what lets the
    /// article be asked for under the source that can answer — see
    /// ``europePMCPreprintSource``.
    public static let europePMCPreprintAccessionPrefix = "PPR"

    /// Prefix of a PubMed Central accession, e.g. `PMC1082889`.
    public static let pmcAccessionPrefix = "PMC"

    /// Europe PMC `src` token for MEDLINE records, which an `ext_id` query
    /// must name to match a PubMed ID.
    public static let europePMCMedlineSource = "med"

    /// Europe PMC `src` token for preprint records.
    ///
    /// Measured against the live API on 2026-09-10:
    /// `ext_id:PPR1287966 src:ppr` matches, `ext_id:PPR1287966 src:med` does
    /// not.
    public static let europePMCPreprintSource = "ppr"

    /// Europe PMC `src` token for PubMed Central records.
    ///
    /// Names the kind of a record, which is what the `source` field carries and
    /// what ``ArticleIdentifierKind`` stores. It is deliberately *not* used to
    /// build an `ext_id` query: measured on 2026-09-10, `ext_id:PMC1082889
    /// src:pmc` returns no hits, while ``europePMCPMCIDField`` matches — see
    /// that constant.
    public static let europePMCPMCSource = "pmc"

    /// Europe PMC query field that matches a PMC accession.
    ///
    /// A PMC ID is not reachable as an `ext_id` under the sources we tried:
    /// measured on 2026-09-10, `src:pmc` and `src:med` both return no hits for
    /// one, with or without the `PMC` prefix, while `PMCID:PMC1082889` matches.
    public static let europePMCPMCIDField = "PMCID"

    // MARK: - PMC open data

    /// PMC's open-access and author-manuscript collections, a public S3
    /// bucket asked after Europe PMC's `fullTextXML` (#480). Pinned by
    /// `fulltext_parity/pmc_open_data.json`.
    public static let pmcOpenDataBaseURL = "https://pmc-oa-opendata.s3.amazonaws.com"
    /// The bucket's name, as a metadata record's `s3://` URLs spell it.
    public static let pmcOpenDataBucket = "pmc-oa-opendata"
    /// The bucket as the reader knows it, verbatim on every platform.
    public static let pmcOpenDataServiceName = "PMC's open-access collection"
    /// Five requests per second, Python's `POLITE_RATE_CEILINGS` entry.
    public static let pmcOpenDataMinimumInterval: TimeInterval = 0.2
    /// The S3 namespace a bucket listing's elements must be in, as Python's
    /// `latest_metadata_key` requires: a `ListBucketResult` outside it is
    /// not a listing.
    public static let s3ListingNamespace = "http://s3.amazonaws.com/doc/2006-03-01/"

    // MARK: - Retraction checking

    /// Crossref's public export of the Retraction Watch database (takes
    /// `mailto=`); the desktop's `RETRACTION_WATCH_EXPORT_URL`.
    public static let retractionWatchExportURL = "https://api.labs.crossref.org/data/retractionwatch"
    /// The export is refreshed daily upstream; past five weeks a copy is too
    /// old to say "not retracted", so it is no longer consulted.
    public static let retractionWatchMaxAgeDays = 35
    /// The export only grows; a new copy under 95% of the notices already
    /// held is a truncated or partial download, and its missing retractions
    /// would read as "consulted, nothing found", so the old copy is kept.
    public static let retractionWatchMinKeepRatio = 0.95
    /// A refused export would be refused again, so the next download waits a
    /// day, not one per run (#647; Android's `RETRACTION_WATCH_REFUSED_BACKOFF_MS`).
    public static let retractionWatchRefusedBackoffSeconds: TimeInterval = 24 * 60 * 60
    /// Below this much free space the export is not downloaded, as it could
    /// not be kept: the index built from the ~68 MB export (held in memory
    /// here; Android streams it to disk), with room to grow. A full disk
    /// otherwise downloaded it on every run, since a write that fails
    /// records no wait (#700, #702; Android's `RETRACTION_WATCH_MIN_FREE_BYTES`).
    public static let retractionWatchMinFreeBytes: Int64 = 100 * 1024 * 1024
    /// The export is ~68 MB, so a slow link needs far longer than a lookup;
    /// an idle timeout between packets, not one for the whole transfer.
    public static let retractionWatchDownloadTimeoutSeconds: TimeInterval = 120
    /// A decided verdict is reused for a week, then asked again: a new
    /// retraction reaches Crossref and the export within days, and a review is
    /// often repeated within one. A verdict with a lookup unanswered is never
    /// reused.
    public static let retractionCheckMaxAgeDays = 7
    /// Folder under ``appSupportFolderName`` holding the export's index.
    public static let retractionFolderName = "retraction"
    /// The stored index's file name in ``retractionFolderName``.
    public static let retractionIndexFileName = "retraction_watch.index"

    // MARK: - OpenAlex (#480, stage B)

    /// OpenAlex's API, asked by DOI for the PDFs its locations name.
    public static let openAlexBaseURL = "https://api.openalex.org"
    /// OpenAlex as the reader knows it; Python's `SERVICE_OPENALEX`.
    public static let openAlexServiceName = "OpenAlex"
    /// Ten requests a second, OpenAlex's published limit and Python's
    /// `POLITE_RATE_CEILINGS` entry; per service instance, as the bucket's (#489).
    public static let openAlexMinimumInterval: TimeInterval = 0.1

    // MARK: - CORE (#480, stage C)

    /// CORE's API root; pinned by fulltext_parity/core_fulltext.json.
    public static let coreBaseURL = "https://api.core.ac.uk"
    /// The search path. Its trailing slash matters: without it CORE answers an HTML page.
    public static let coreSearchPath = "/v3/search/works/"
    /// Results asked for: a DOI query can match more than one record.
    public static let coreSearchLimit = 3
    /// CORE as the reader's sentences name it, verbatim on every platform.
    public static let coreServiceName = "CORE"
    /// The fewest Unicode code points CORE's text holds to count as a full text.
    public static let coreMinFullTextCharacters = 5000
    /// Consecutive fetches ending in 429 after which CORE is not asked again this session.
    public static let corePauseAfterConsecutive429 = 2
    /// The one status that means CORE refused the key (#498): the first marks that key refused
    /// for the rest of the process (a corrected key is asked again). Not 403, which Cloudflare
    /// can answer to a valid key.
    public static let coreKeyRefusedStatus = 401
    /// A refused key as the reader is told it, Python's `LookupSkipReason.KEY_REFUSED` words.
    public static let coreKeyRefusedReason = "the key in the settings was refused"
    /// 0.4 requests a second, Python's POLITE_RATE_CEILINGS entry, per service instance (#489).
    public static let coreMinimumInterval: TimeInterval = 2.5

    // MARK: - Elsevier's Article API (#480, stage C2)

    /// Elsevier's API root; pinned by fulltext_parity/elsevier_article.json.
    public static let elsevierBaseURL = "https://api.elsevier.com"
    /// The article path; the DOI follows it, escaped as a path.
    public static let elsevierArticlePath = "/content/article/doi/"
    /// The prefix of every DOI Elsevier registered; any other DOI is not asked.
    public static let elsevierDOIPrefix = "10.1016/"
    /// Elsevier as the reader's sentences name it, verbatim on every platform
    /// (Python's `SERVICE_ELSEVIER`).
    public static let elsevierServiceName = "Elsevier's API"
    /// How a PDF Elsevier's API served is labelled, verbatim on every platform.
    public static let elsevierSourceLabel = "Elsevier's API (PDF)"
    /// The one status that means Elsevier refused the key: that key is refused for the
    /// rest of the process, whatever the token.
    public static let elsevierKeyRefusedStatus = 401
    /// The status of a refusal from this network, when its body holds
    /// ``elsevierNetworkRefusedToken``; any other answer with it is unreachable.
    public static let elsevierNetworkRefusedStatus = 403
    /// The ASCII bytes a 403's body holds when the credentials are refused from this network.
    public static let elsevierNetworkRefusedToken = "AUTHENTICATION_ERROR"
    /// An off-network refusal as the reader is told it, Python's
    /// `LookupSkipReason.NETWORK_REFUSED` words.
    public static let elsevierNetworkRefusedReason = "not available from this network"
    /// The header the key travels in, and nowhere else.
    public static let elsevierKeyHeader = "X-ELS-APIKey"
    /// The header the institutional token travels in, only when it is set, and
    /// never without the key.
    public static let elsevierTokenHeader = "X-ELS-Insttoken"
    /// What an article request accepts: the PDF.
    public static let elsevierAccept = "application/pdf"
    /// The header whose ``elsevierWarningPrefix`` marks a 200 as the first page only.
    /// Matched by name in any case.
    public static let elsevierStatusHeader = "X-ELS-Status"
    /// What an `X-ELS-Status` value, trimmed, starts with (in any case) when Elsevier
    /// served the first page only: never the article's text, so an absence.
    public static let elsevierWarningPrefix = "WARNING"
    /// At most this much of a 403's body is read to look for the token: a bounded read
    /// of a provider's error, not research content.
    public static let elsevierErrorBodyMaxBytes = 65536
    /// Consecutive fetches ending in 429 after which Elsevier is not asked again this
    /// session: its weekly quota answers 429 once spent.
    public static let elsevierPauseAfterConsecutive429 = 2
    /// Two requests a second, Python's POLITE_RATE_CEILINGS entry, per service instance (#489).
    public static let elsevierMinimumInterval: TimeInterval = 0.5
    /// The characters a key or token may hold to be sent as a header value: printable
    /// ASCII, the space included (Python's `HEADER_VALUE_FIRST_CHAR` to
    /// `HEADER_VALUE_LAST_CHAR`).
    public static let headerValueScalars: ClosedRange<UInt32> = 0x20...0x7E

    // MARK: - PubMed API

    /// NCBI E-utilities base URL.
    public static let pubmedBaseURL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

    /// PubMed search endpoint.
    public static let pubmedSearchURL = "\(pubmedBaseURL)/esearch.fcgi"

    /// PubMed fetch endpoint.
    public static let pubmedFetchURL = "\(pubmedBaseURL)/efetch.fcgi"

    /// The scalars stripped from around a caller's PMID: exactly what Python's
    /// `str.strip()` removes, pinned by `fulltext_parity/pmid_canonical.json`
    /// (`stripped_whitespace`). Foundation's `whitespacesAndNewlines` also strips
    /// U+200B and keeps U+001C-U+001F, so it is not used for a PMID.
    public static let pmidStrippedWhitespace: Set<UInt32> = [
        0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0,
        0x1680, 0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007,
        0x2008, 0x2009, 0x200A, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    ]

    /// Default batch size for PubMed searches.
    public static let pubmedDefaultBatchSize = 100

    /// The records PubMed lists for one search.
    ///
    /// `retstart` is bounded by this **exclusively**, so 9998 is the last offset
    /// a search can ask for. See ``SearchPaging/pubMedListableRecords``.
    public static let pubmedMaxOffset = 9999

    /// Rate limit for PubMed without API key (requests per second).
    public static let pubmedRateLimitNoKey = 3

    /// Rate limit for PubMed with API key (requests per second).
    public static let pubmedRateLimitWithKey = 10

    // MARK: - Unpaywall API

    /// Unpaywall API base URL.
    public static let unpaywallBaseURL = "https://api.unpaywall.org/v2"

    /// The Highwire Press meta tag a landing page declares its PDF in.
    /// Repositories (DSpace, EPrints) and most publishers emit it (#464).
    public static let citationPDFURLMetaName = "citation_pdf_url"

    /// What a landing-page request asks for: the page, not a PDF.
    public static let landingPageAccept = "text/html,application/xhtml+xml"

    /// The only schemes the Unpaywall tier fetches: a `url_for_pdf`, a landing
    /// page, and the PDF a page declares.
    public static let unpaywallFetchableSchemes: Set<String> = ["http", "https"]

    /// How much of a landing page is read for its tag. The tag sits in `<head>`,
    /// so a page cut here still declares its PDF. A lookup page, not research
    /// content, so the cap loses no evidence (the maintainer's call, #464).
    /// Python's `LANDING_PAGE_MAX_BYTES`.
    public static let landingPageMaxBytes = 2 * 1024 * 1024

    /// What a landing page's Content-Type contains when it is a page to read.
    public static let landingPageHTMLMarker = "html"

    /// What it contains when the "page" is the PDF itself: a repository
    /// bitstream link named as the landing page (#464).
    public static let landingPagePDFMarker = "pdf"

    /// What a numeric character reference to no character decodes to.
    public static let unicodeReplacementCharacter = "\u{FFFD}"

    // MARK: - DOI Resolution

    /// DOI resolution base URL.
    public static let doiBaseURL = "https://doi.org"

    // MARK: - PubMed Web

    /// PubMed web base URL.
    public static let pubmedWebBaseURL = "https://pubmed.ncbi.nlm.nih.gov"

    // MARK: - Europe PMC Figure URLs

    /// Europe PMC figure/graphic base URL.
    public static let europePMCFigureBaseURL = "https://europepmc.org/articles"

    // MARK: - Timeouts

    /// Default request timeout in seconds.
    public static let defaultRequestTimeout: TimeInterval = 45

    /// PDF download timeout in seconds.
    public static let pdfDownloadTimeout: TimeInterval = 180

    /// Search request timeout in seconds.
    public static let searchRequestTimeout: TimeInterval = 60

    // MARK: - HTTP Status Codes

    /// Product token of the User-Agent on retraction lookups; Crossref's polite pool asks for a contact (`mailto:`) beside it.
    public static let retractionUserAgentProduct = "BMLibrarianLite/1.0"

    /// HTTP 200 OK.
    public static let httpStatusOK = 200

    /// HTTP 404 Not Found.
    public static let httpStatusNotFound = 404

    /// The lowest status that means the request did not succeed. Python's
    /// `HTTP_ERROR_STATUS_MIN`.
    public static let httpErrorStatusMin = 400

    /// HTTP 429 Too Many Requests.
    public static let httpStatusRateLimited = 429

    /// HTTP 500 Internal Server Error. Python's
    /// `EUROPEPMC_PREPRINT_XML_UNRETRIED_STATUSES` holds the same status.
    public static let httpStatusInternalServerError = 500

    /// Retryable HTTP status codes.
    public static let retryableStatusCodes: Set<Int> = [429, 500, 502, 503, 504]

    /// The HTTP statuses that are not the source's answer about the article,
    /// so a lookup that ended on one "could not be asked" rather than "did
    /// not serve it" (``RequestFailure/isAnswer``, #435): a throttle (429),
    /// and every server fault (#445), which says nothing about the article —
    /// a gateway's 502, 504 or Cloudflare 52x never heard from its origin.
    /// Python's `UNANSWERED_HTTP_STATUSES`; all three platforms are pinned to
    /// `doc/cross_platform/request_failure_parity/answered_lookup_verb.json`.
    public static let unansweredStatusCodes: Set<Int> = Set([httpStatusRateLimited])
        .union(httpServerErrorStatusCodes)

    /// The client errors that say "not now" about a web page rather than
    /// answering for it: 408 Request Timeout and 425 Too Early. Python's
    /// `HTTP_UNSETTLED_CLIENT_STATUSES` (#446, #464).
    public static let httpUnsettledClientStatusCodes: Set<Int> = [408, 425]

    /// HTTP server error status codes (5xx).
    public static let httpServerErrorStatusCodes: ClosedRange<Int> = 500...599

    /// HTTP redirection status codes (3xx).
    public static let httpRedirectStatusCodes: ClosedRange<Int> = 300...399

    // MARK: - File Management

    /// Default email for API identification when none configured.
    public static let defaultEmail = "user@example.com"

    /// Application support folder name.
    public static let appSupportFolderName = "BioMedLit"

    /// PDF cache folder name.
    public static let pdfCacheFolderName = "PDFCache"

    /// PDF file extension.
    public static let pdfExtension = "pdf"

    /// Extension a cache entry is renamed to when it fails validation.
    ///
    /// Quarantined rather than deleted so the bytes stay inspectable, which is
    /// only useful while "clear cache" also removes them.
    public static let quarantinedPDFExtension = "corrupt"

    /// Characters a PDF cache filename may take from an article identifier.
    ///
    /// Everything else is replaced, so an identifier carrying `/` or `..`
    /// cannot walk the written file out of the cache directory.
    public static let cacheKeyAllowedCharacters = Set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
    )

    /// Tag for a cache filename whose identifier has no kind to name it by.
    ///
    /// These tags define the on-disk cache format, and they are the whole
    /// mechanism keeping two identifier kinds apart: an article whose primary
    /// slot holds `PMC7654321` must not name the entry a different article
    /// reached by a PubMed ID of `PMC7654321`. They are mutually non-prefixing,
    /// and `_` joins a tag to its identifier because `-` is absent from
    /// ``cacheKeyAllowedCharacters`` and so stays free to separate the article
    /// component from the source-URL fingerprint.
    ///
    /// This one is the bucket for an identifier no record classified and whose
    /// shape settles nothing — a `CN…` patent or `IND…` accession, say. Filing such a
    /// value under ``pubmedCacheKeyTag`` would be a label that lies.
    public static let primaryCacheKeyTag = "id"

    /// Tag for a cache filename keyed on a PubMed ID. See ``primaryCacheKeyTag``.
    public static let pubmedCacheKeyTag = "pmid"

    /// Tag for a cache filename keyed on a preprint accession. See
    /// ``primaryCacheKeyTag``.
    public static let preprintCacheKeyTag = "ppr"

    /// Tag for a cache filename keyed on a PMC ID. See ``primaryCacheKeyTag``.
    ///
    /// Shared by both rungs that can carry a PMC accession, which is what stops
    /// a PMC-only record — whose accession arrives in the primary slot *and* in
    /// `pmcId` — from being downloaded and cached twice (#209).
    public static let pmcCacheKeyTag = "pmc"

    /// Tag for a cache filename keyed on an accession whose source Europe PMC
    /// stated but this build does not model — a thesis, a case report, a patent.
    /// See ``primaryCacheKeyTag``.
    ///
    /// Separate from ``primaryCacheKeyTag`` because the two now describe
    /// genuinely different situations, and one of them is a bare number. Since
    /// #212 an unvouched decimal accession is ``ArticleIdentifierKind/unknown``
    /// rather than a PubMed ID, so without this tag a stated `ETH` accession and
    /// an unclassified identifier with the same digits would share a filename
    /// and be served each other's bytes — the collision the tagging exists to
    /// prevent, reintroduced by the repair.
    ///
    /// A single closed tag rather than the source token itself: the token is
    /// network-supplied, and the filename format needs a fixed vocabulary. Two
    /// *different* unmodelled sources whose accessions are byte-identical still
    /// share a name, which is the same residual ``primaryCacheKeyTag`` carries.
    public static let europePMCSourceCacheKeyTag = "src"

    /// Tag for a cache filename keyed on a DOI. See ``primaryCacheKeyTag``.
    public static let doiCacheKeyTag = "doi"

    /// Bytes of the DOI digest kept in a PDF cache filename.
    ///
    /// Longer than the source-URL fingerprint below, because the two are
    /// separating different populations. The fingerprint distinguishes the two
    /// or three PDF URLs one article is offered; this distinguishes one article
    /// from every other article the user ever fetches, and a collision there
    /// serves the wrong paper's bytes.
    public static let doiCacheKeyDigestBytes = 16

    /// Bytes of the source-URL digest kept in a PDF cache filename.
    ///
    /// Eight bytes is sixteen hex characters: far more than enough to separate
    /// the two or three PDF URLs one article is ever offered, and short enough
    /// to leave the filename readable.
    public static let cacheKeyFingerprintBytes = 8

    /// Per-page extraction warnings included in a single log line.
    ///
    /// A scan warns once per page, so an unbounded list turns one event into a
    /// log entry the length of the document.
    public static let loggedPageWarningLimit = 3

    /// PDF filename prefix.
    public static let pdfFilenamePrefix = "article_"

    // MARK: - iCloud Sync

    /// Polling interval for iCloud download status checks (in nanoseconds).
    public static let iCloudPollingIntervalNanoseconds: UInt64 = 1_000_000_000

    // MARK: - Retry Configuration

    /// Short retry delay (0.5 seconds) in nanoseconds for first retry attempt.
    public static let retryDelayShortNanoseconds: UInt64 = 500_000_000

    /// Standard retry delay (1 second) in nanoseconds for subsequent retry attempts.
    public static let retryDelayStandardNanoseconds: UInt64 = 1_000_000_000

    /// Nanoseconds per second, for converting delay calculations.
    public static let nanosecondsPerSecond: UInt64 = 1_000_000_000

    // MARK: - Formatting Constants

    /// Maximum authors to display before using "et al."
    public static let maxAuthorsBeforeEtAl = 3

    /// Maximum heading level for markdown/HTML (h1-h6).
    public static let maxHeadingLevel = 6

    /// Minimum PMID length for pattern matching.
    public static let minPMIDLength = 7

    /// The most columns one table cell may span; a larger `colspan` is not believed.
    public static let maxTableColumnSpan = 1000

    /// The most empty cells a table's short rows are padded with; past it they stay short.
    public static let maxTablePaddingCells = 100_000

    /// PDF magic bytes ("%PDF").
    public static let pdfMagicBytes: [UInt8] = [0x25, 0x50, 0x44, 0x46]

    /// Bot walls (#480): how much of a non-PDF answer is read to recognise a
    /// challenge page, the statuses that say the file is gone whatever the
    /// page shows, and the statuses Cloudflare answers a challenge with.
    /// Contract: `doc/cross_platform/fulltext_parity/challenge_detection.json`.
    public static let challengeBodyPrefixBytes = 64 * 1024
    public static let challengeGoneStatuses: Set<Int> = [404, 410]
    public static let cloudflareRefusalStatuses: Set<Int> = [403, 503]
    public static let cloudflareServer = "cloudflare"

    /// A PDF is taken as the article's when its first page with text carries
    /// at least this share of the title's adjacent word pairs (#532, #546).
    /// Python's `PDF_TITLE_MIN_PAIR_SHARE`, measured on 1,500 knowledgebase
    /// PDFs (500, then two held-out 500s); contract:
    /// `doc/cross_platform/fulltext_parity/pdf_title_check.json`.
    public static let pdfTitleMinPairShare = 0.5
    /// The pages with text read for the title; pages with none before them
    /// (an image-only cover) are passed over. Python's `PDF_TITLE_PAGES_READ`.
    public static let pdfTitlePagesRead = 1
    /// A title whose words, joined with nothing between, run to at least this
    /// many letters and numbers is also carried when it appears whole in the
    /// page's words joined the same way: PDFKit can space a word apart on a
    /// title line ("cur r ent"). Python's `PDF_TITLE_MIN_JOINED_CHARACTERS`
    /// (#546), whose comment holds the survey.
    public static let pdfTitleMinJoinedCharacters = 20
    /// What the reader is told of a PDF that is another article's (#541,
    /// #546), Python's `LookupSkipReason.WRONG_ARTICLE` words.
    public static let wrongArticleReason = "another article's PDF"
    /// The extension a PDF of another article is set aside with, beside its
    /// cached name, which the cache never looks for. Python's `PDF_MISMATCH_SUFFIX`.
    public static let pdfMismatchSuffix = ".mismatch"
    /// The suffix a download waits under, beside its cache name, until its
    /// title check lets it replace that name (#560). Python's
    /// `PDF_UNCHECKED_SUFFIX`; here each download adds its own UUID before it,
    /// since two services in one process can fetch the same article at once.
    public static let pdfUncheckedSuffix = ".unchecked"
    /// The whitespace HTTP allows around a header's value (RFC 9110's OWS): a
    /// space or a tab, and nothing else, so every platform trims a value alike.
    public static let httpHeaderWhitespace = CharacterSet(charactersIn: " \t")

    /// The URL scheme a report uses to point a reference at its document.
    ///
    /// Written by this app's report prompt — ``PromptTemplates`` spells it out
    /// literally — and read back by this app alone, so a parenthetical opening
    /// with it is machine syntax rather than an article's prose. That is what
    /// licenses the tolerances below.
    ///
    /// Interpolated unescaped into ``markdownLinkPattern`` and
    /// ``residualDocumentReferencePattern``. It carries no regular expression
    /// metacharacter today; one introduced here would change what both patterns
    /// mean without producing a compile error.
    public static let documentReferenceScheme = "doc:"

    /// The characters a document's identity is built from.
    ///
    /// An identity is a `UUID` string or a legacy `pmid-<slot>`, so it is
    /// alphanumerics, hyphen and underscore and nothing else. Bounding an
    /// unterminated target by this set rather than by "not whitespace" is what
    /// keeps a sentence's own punctuation out of a removed run: `(doc:abc, and`
    /// gives up the identity and leaves the comma standing.
    public static let documentIdentityCharacterClass = "[A-Za-z0-9_-]"

    /// One character of space within a line: a tab or any Unicode space
    /// separator.
    ///
    /// Not merely `[ \t]`. A no-break space before `doc:` escaped the check
    /// that keeps a document target from becoming an ordinary link, and the
    /// renderer, trimming with the wider `CharacterSet.whitespaces`, then
    /// linked to `doc:<identity>` — a citation that opens nothing (#233).
    private static let referenceSpace = "[\\t\\p{Zs}]"

    /// Space that may carry one line break, as a soft wrap does.
    ///
    /// A model wraps its prose anywhere, `(doc: pmid-889149)` included, and a
    /// target broken at its space used to lose `(doc:` and print the identity.
    /// One break, not two: a blank line ends a paragraph.
    ///
    /// Possessive (`*+`), because what follows it never begins with a space, so
    /// giving characters back could never help a match — only slow a failure.
    private static let referenceGap = "\(referenceSpace)*+(?:\\n\(referenceSpace)*+)?"

    /// A legacy identity as a model may have respelled it: `pmid-889149`,
    /// `pmid 889149`, `PMID:889149`.
    ///
    /// Recognised only so it can be removed whole. The slot must hold a digit,
    /// which is what keeps `pmid in` from reading as one.
    private static let legacyIdentityToken =
        "(?i:pmid)[-:\\t\\p{Zs}]?[A-Za-z]*+[0-9][A-Za-z0-9]*+"

    /// A document identity in `UUID` form.
    private static let uuidIdentityToken =
        "[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"

    /// What may follow ``documentReferenceScheme`` directly: a legacy identity
    /// in any spelling, or one run of identity characters.
    ///
    /// Following the scheme is what makes it machine syntax, so any run of
    /// identity characters qualifies here.
    private static let schemeTarget =
        "(?:\(legacyIdentityToken)|\(documentIdentityCharacterClass)++)"

    /// What separates the identities in a list: a comma or semicolon, space,
    /// at most one line break, or several of those.
    private static let identityListSeparator =
        "\(referenceSpace)*+(?:[,;]\(referenceSpace)*+)?(?:\\n\(referenceSpace)*+)?"

    /// An identity after the first in a list.
    ///
    /// Unlike the first, it has no scheme before it vouching that it is machine
    /// syntax, so it must vouch for itself: carry its own scheme, or be shaped
    /// like an identity. A plain word is neither, which is what stops the list
    /// at `in 400 children` rather than removing the clause (#233).
    private static let identityListEntry =
        "(?:\(documentReferenceScheme)\(referenceGap)\(schemeTarget)"
        + "|\(legacyIdentityToken)|\(uuidIdentityToken))"

    /// An ordinary link's target: any run that does not cross a line break,
    /// nesting at most one level of parentheses.
    ///
    /// Not used for a document target, which is confined to an identity's own
    /// characters: within one line, a run like this still reaches a later `)`
    /// and swallows the prose before it (#233). An ordinary target has no
    /// character set to confine it to.
    ///
    /// The line break is the load-bearing part. An unterminated target that
    /// could cross one would run to whatever `)` a later paragraph happened to
    /// offer and delete everything in between — silently, because from the
    /// pattern's point of view that parses, so no sweep ever sees it.
    ///
    /// Within one line it still can, and that is an accepted cost: in
    /// `as [the guideline](https://x.org showed in adults (95% CI 1-2)).` the
    /// words up to the last `)` become the target and are not shown. Nothing
    /// reports it, since no document reference is involved. A report's links
    /// are document references, which this run no longer reads.
    private static let linkTargetRun = "(?:[^()\\n]|\\([^()\\n]*\\))*"

    /// Markdown link syntax: `[display text](target)`.
    ///
    /// Capture group 1 is the display text. Exactly one of the other two
    /// participates in a match: group 2 is the run after a
    /// ``documentReferenceScheme``, which names a document; group 3 is any other
    /// target. Neither is inspected beyond that: a document target is a row's
    /// identity, and a renderer that cannot see the documents may not decide
    /// what it names. See ``ReportInlineText``, the one reader of these groups.
    ///
    /// Shapes the first version of this pattern got wrong, each leaving text a
    /// reader keeps in a state it should not be in (#230). Two it refused
    /// outright, leaving a raw target on the page; two it matched and damaged.
    ///
    /// - **A leading `!`** is consumed with the link it belongs to, so an image
    ///   does not leave its marker stranded against the caption. A `!` preceded
    ///   by a word character belongs to the sentence and is left alone. The
    ///   lookbehind guards the `!` alone: applied to the `[` as well, it refused
    ///   `reduction[Smith, 2016](doc:…)`, and the reference lost its identity.
    /// - **Display text may nest one level of brackets**, so an author's
    ///   bracketed aside does not end the display text early.
    /// - **A target may nest one level of parentheses**, because a Wiley DOI
    ///   embeds one — `10.1002/(SICI)1097-0258` — and stopping at the first `)`
    ///   left the tail of the URL in the prose.
    /// - **Whitespace, including one line break, may separate `]` from a
    ///   ``documentReferenceScheme`` target.** A language model writes the report
    ///   body and soft-wraps it, so a stray space or a wrap mid-reference is
    ///   ordinary output. The tolerance stops at that scheme deliberately: were
    ///   it general, `a 12% [sic] (95% CI 4-19) reduction` would lose its
    ///   confidence interval.
    ///
    /// Each alternative in the two nested runs is distinguished by its first
    /// character, and each has exactly one possible match length because the
    /// inner run excludes its own closing delimiter. Both conditions are
    /// load-bearing against catastrophic backtracking: rewriting
    /// `\[[^\[\]]*\]` as `\[.*?\]` would preserve the first and destroy the
    /// second.
    ///
    /// ## A document target is an identity, not a run of text (#233)
    ///
    /// Group 2 is confined to one run of
    /// ``documentIdentityCharacterClass``, with space and one line break
    /// (``referenceGap``) allowed around it but not inside it. It was
    /// ``linkTargetRun``, which accepted anything up to a closing parenthesis:
    /// an unterminated `(doc:abc` then found the `)` that closed a later
    /// confidence interval, and every word between became the "identity" —
    /// removed from the page, and reported nowhere, because from this
    /// pattern's point of view that parsed. A target that is not identity-shaped
    /// is left to ``residualDocumentReferencePattern``, which removes the target
    /// and reports it.
    ///
    /// The ordinary branch refuses a target opening with the scheme, so such a
    /// target cannot fall through and become a link to `doc:…`, which the app
    /// does not intercept and the system cannot open. Space and a line break
    /// are tolerated between `(` and the scheme for the same reason, and the
    /// refusal tolerates exactly what the document branch does: were it
    /// narrower, the gap between them would be a dead link.
    ///
    /// Every run of space here is ``referenceGap``, never `[ \t]*\n?[ \t]*`: the
    /// second divides a run of spaces between its two halves in every possible
    /// way before failing, which took seconds on a long one.
    public static let markdownLinkPattern =
        "(?:(?<!\\w)!)?\\[((?:[^\\[\\]]|\\[[^\\[\\]]*\\])*)\\]"
        + "(?:\(referenceGap)\\(\(referenceGap)\(documentReferenceScheme)"
        + "(\(referenceGap)\(documentIdentityCharacterClass)++\(referenceGap))\\)"
        + "|\\((?!\(referenceGap)\(documentReferenceScheme))(\(linkTargetRun))\\))"

    /// A citation in `Author, Year` form carrying no target: `[Smith et al., 2016a]`.
    ///
    /// Reports written before references carried a document's identity cite
    /// this way, and a reference whose unparseable target was removed is left
    /// in this form. A renderer able to find a document by author and year may
    /// offer it as a link; one that is not shows it exactly as written.
    ///
    /// Capture group 1 is the text between the brackets. It must end in a comma,
    /// optional whitespace, a four-digit year and an optional one-letter
    /// disambiguator, which is what keeps `[sic]` and `[1]` from being taken for
    /// citations. Unlike ``markdownLinkPattern``'s display text it may not
    /// contain a bracket at all: with no target anchoring the far end, a stray
    /// `[` earlier in the sentence would otherwise join the citation, and the
    /// lookup would search for `also [Smith`.
    ///
    /// Once private to each on-screen report view, where it also decided what
    /// counted as a reference *with* a target — so `[the WHO guideline](doc:…)`
    /// was not one (#233). It is consulted only where no target exists.
    public static let untargetedCitationPattern = "\\[([^\\[\\]]+,\\s*\\d{4}[a-z]?)\\]"

    /// An ordered list item in a report, `1. text`: capture group 1 is the text.
    ///
    /// The number is not captured. ``ReportMarkdownBlock`` counts items itself,
    /// because a model's own numbering is not reliable.
    public static let orderedListItemPattern = "^\\d+\\.\\s+(.+)$"

    /// A citation's year as it closes `Author, Year`: four digits and an
    /// optional one-letter disambiguator, `2016` or `2016a`.
    ///
    /// Capture group 1 is the year. Anchored, because the text it is matched
    /// against is the whole of what follows the citation's last comma.
    public static let citationYearPattern = "^([0-9]{4})[a-z]?$"

    /// `et al.` in a citation's author part, which names no author.
    public static let citationEtAlPattern = "\\bet\\s+al\\b\\.?"

    /// What separates the authors a citation names: a comma, `&`, or `and`.
    public static let citationAuthorSeparatorPattern = "\\s*(?:,|&|\\band\\b)\\s*"

    /// What separates citations in a list: `[Smith, 2016; Jones, 2019]`.
    ///
    /// A list names more than one document, so no single one may be opened
    /// for it.
    public static let citationListSeparator: Character = ";"

    /// A parenthesised document reference no link could account for.
    ///
    /// ``ReportInlineText`` removes these from the prose between links and from
    /// each link's display text. Whatever ``markdownLinkPattern`` does not match
    /// reaches here: a target with no closing parenthesis, a target with no
    /// preceding link, a closed target that is not one identity, display text
    /// nested deeper than that pattern allows. The set is that pattern's
    /// complement and shifts whenever it changes, so it is not enumerated.
    ///
    /// None of it may be printed. A target is a row's identity, which means
    /// nothing to a reader, and a legacy `pmid-889149` identity pasted into
    /// PubMed is a real 1977 paper on mouse courtship rather than the article
    /// cited (#212). But neither may the report's own words go with it
    /// (golden rule 6), so a removal is bounded by what can be told apart from
    /// prose. Two branches, because what bounds it safely differs by shape:
    ///
    /// - **A closed list of identities.** The whole parenthetical goes when
    ///   everything before its `)` is identity-shaped: the target after the
    ///   scheme, then any further identities that carry their own scheme, are
    ///   UUIDs, or are legacy `pmid` identities, separated by commas,
    ///   semicolons, space or one line break. `(doc:pmid 889149)`,
    ///   `(doc:A, doc:B)` and `(doc:pmid-889149, pmid-123456)` leave nothing
    ///   behind; bounded by the first identity alone, the last printed
    ///   `pmid-123456`, which reads as a PubMed ID.
    /// - **Anything else.** Only the scheme and the identity after it go,
    ///   bounded by ``documentIdentityCharacterClass``. A run bounded by the
    ///   closing parenthesis took whole clauses — `No benefit was seen
    ///   (doc:pmid-889149 in 400 children, contrary to earlier claims) overall.`
    ///   printed "No benefit was seen overall." — and a run bounded only by
    ///   whitespace swallowed the full stop after `(doc:pmid-889149.` and fused
    ///   two sentences. The stray `)` left standing costs a reader far less.
    ///
    /// What is left can still show a number: `(doc:pmid-889149, 123456)` keeps
    /// `, 123456)`, because a bare number is also a word a report may write.
    ///
    /// Space, and one line break, are tolerated between `(` and the scheme and
    /// after it, exactly as ``markdownLinkPattern`` tolerates them on a
    /// well-formed reference. Refusing them here is what let
    /// `(doc: pmid-889149` remove its scheme and print its identity.
    ///
    /// One preceding space is absorbed so a removed reference does not leave a
    /// double gap mid-sentence.
    ///
    /// Only a *parenthesised* target is matched. A scheme that lost its opening
    /// parenthesis survives this sweep and is reported instead (#236).
    public static let residualDocumentReferencePattern =
        "\(referenceSpace)?\\(\(referenceGap)\(documentReferenceScheme)\(referenceGap)"
        + "(?:(?:\(schemeTarget)(?:\(identityListSeparator)\(identityListEntry))*)?"
        + "\(referenceGap)\\)"
        + "|\(legacyIdentityToken)|\(documentIdentityCharacterClass)*+)"

    /// Markdown emphasis markers, removed for a renderer that shows text verbatim.
    ///
    /// Only the paired markers are listed. A single `*` or `_` is far more often
    /// a literal character in a biomedical title than an emphasis marker, so
    /// stripping it would corrupt the text it is meant to clean.
    public static let markdownEmphasisMarkers = ["**", "__"]

    // MARK: - Text windows

    /// The most code points a model reads of a text in one call
    /// (``TextWindows``). A publication is never cut to fit a prompt: a longer
    /// text is read in several windows, one call each, and the answers
    /// reduced. Small enough for any provider's context. Python's
    /// `TEXT_WINDOW_CHARS`; contract: `doc/cross_platform/llm_parity/text_windows.json`.
    public static let textWindowChars = 16_000
    /// Code points consecutive windows share, so a sentence broken at a
    /// window's end is read whole in the next. Python's `TEXT_WINDOW_OVERLAP_CHARS`.
    public static let textWindowOverlapChars = 250

    // MARK: - Ollama context

    /// A low guess at the code points one token holds, so ``OllamaContext``'s
    /// estimate of a prompt's tokens errs large. Contract:
    /// `doc/cross_platform/llm_parity/ollama_context.json`.
    public static let ollamaCharsPerToken = 3
    /// Tokens allowed for the chat template Ollama wraps the messages in.
    public static let ollamaTemplateTokens = 256
    /// The smallest `num_ctx` sent, and the first of its power-of-two sizes.
    public static let ollamaMinNumCtx = 8192
    /// The largest `num_ctx` sent (2^20); a request needing more is sent this and refused.
    public static let ollamaMaxNumCtx = 1_048_576

    // MARK: - Scoring Constants

    /// Minimum valid relevance score.
    public static let minRelevanceScore = 1

    /// Maximum valid relevance score.
    public static let maxRelevanceScore = 5

    // MARK: - Shared paper library

    /// The app's name in the shared paper library's records
    /// (`records/<app>-<installation>.json`); bmlib accepts `[a-z0-9]{1,40}`.
    public static let libraryAppName = "medicalfactchecker"

    /// The app's name as a person reads it, at the start of an installation's
    /// label ("MedicalFactChecker on Horst's MacBook").
    public static let libraryAppDisplayName = "MedicalFactChecker"

    /// The most characters bmlib accepts in an installation's label
    /// (`bmlib::library::MAX_LABEL_CHARS`).
    public static let libraryLabelMaxChars = 200

    /// The most characters bmlib accepts in an installation id.
    public static let libraryInstallationIDMaxChars = 64

    /// The environment variable macOS sets in a sandboxed process, whose
    /// access to a chosen folder needs the bookmark's grant.
    public static let sandboxContainerEnvironmentKey = "APP_SANDBOX_CONTAINER_ID"

    /// What the Library setting says while the launch reaches a stored library.
    public static let libraryReachingText = "Reaching the library…"

    /// Why a fetch keeps nothing in the library while the launch still reaches
    /// it: the source waits for it.
    public static let libraryStillReachingReason = "the library is still being reached at launch"

    /// Before the reason, when the library is reached but its bookmark could
    /// not be made again (it may not survive the next launch).
    public static let libraryUnsavedPrefix = "The library is open, but its folder could not be remembered again, so choose it again if it is lost at the next launch: "

    /// The marker file bmlib writes at a library folder's root
    /// (`{"format": "bmlib-library", "version": 1}`).
    public static let libraryMarkerFileName = "bmlib-library.json"

    /// The names of the folders macOS keeps trashed items in: the home Trash
    /// and each volume's. A library is never kept inside one.
    public static let trashFolderNames: Set<String> = [".Trash", ".Trashes"]

    /// The folder under a library's root that holds the paper folders
    /// (bmlib's `PAPERS_DIR`): a file is at `<root>/papers/<folder>/<name>`.
    public static let libraryPapersFolderName = "papers"

    /// What a scan's problem puts before the name of a file in a paper
    /// folder's `records/` (bmlib's `RECORDS_DIR`, as `records/<name>`).
    public static let libraryRecordsPrefix = "records/"

    /// bmlib's name for a PDF source file (`SourceKind::Pdf`), as a
    /// `LibraryFileReference` and `Document` store it.
    public static let libraryKindPDF = "pdf"

    /// bmlib's name for a JATS XML source file (`SourceKind::Jats`).
    public static let libraryKindJATS = "jats"

    /// bmlib's name for an HTML source file (`SourceKind::Html`).
    public static let libraryKindHTML = "html"

    /// bmlib's name for a Markdown source file (`SourceKind::Markdown`).
    public static let libraryKindMarkdown = "markdown"

    /// bmlib's name for a plain-text source file (`SourceKind::Text`).
    public static let libraryKindText = "text"

    // MARK: StudyAnalyzer hand-off (StudyAnalyzer's `docs/handoff-format.md`)

    /// StudyAnalyzer's bundle identifier, by which Launch Services finds it.
    public static let studyAnalyzerBundleID = "com.bmlibrarian.studyanalyzer"

    /// The hand-off file's `format` value.
    public static let handoffFormat = "studyanalyzer-handoff"

    /// The hand-off format version this app writes.
    public static let handoffVersion = 1

    /// The hand-off file's `sender`: this app's name.
    public static let handoffSender = "MedicalFactChecker"

    /// The hand-off file's extension.
    public static let handoffFileExtension = "studyanalyzer"

    /// The largest PDF a hand-off carries (100 MiB, StudyAnalyzer's
    /// `MAX_PDF_BYTES`); a larger one is not sent.
    public static let handoffMaxPDFBytes = 104_857_600

    /// The largest JATS, Markdown or plain text a hand-off carries (20 MiB,
    /// StudyAnalyzer's `MAX_TEXT_BYTES`); a larger one is not sent.
    public static let handoffMaxTextBytes = 20_971_520

    /// The largest HTML a hand-off carries (22 MiB, StudyAnalyzer's
    /// `MAX_HTML_BYTES`); a larger one is not sent.
    public static let handoffMaxHTMLBytes = 23_068_672

    /// The longest `title` StudyAnalyzer accepts, in Unicode scalars; a longer
    /// one would refuse the whole file, so it is left out.
    public static let handoffMaxTitleChars = 2000

    /// The longest `full_text.file_name` or `full_text.source` StudyAnalyzer
    /// accepts, in Unicode scalars; a longer one is left out.
    public static let handoffMaxLabelChars = 200

    /// The suffix of a JATS kept in the PDF cache while the library cannot be
    /// reached (`<cacheKey>-<sha12>.xml`), waiting to be moved in (design §4.6).
    public static let libraryWaitingJATSSuffix = ".xml"

    /// How many hex digits of its SHA-256 name a waiting JATS (the `sha12` of
    /// `<cacheKey>-<sha12>.xml`).
    public static let libraryWaitingDigestHexChars = 12

    /// The suffix of a library PDF copied back into the PDF cache
    /// (`<cacheKey>-<sha12>.pdf`) when the app stops using the library.
    public static let libraryAppCopyPDFSuffix = ".pdf"

    /// Why a file was not moved into the library: its paper has no identifier
    /// the library accepts.
    public static let libraryMoveNoIdentifierReason =
        "the paper has no identifier the library accepts, so it was not moved"

    /// Why a file was not moved into the library: the copy read back from the
    /// library is not the file the app holds.
    public static let libraryMoveReadBackMismatchReason =
        "the copy read back from the library is not the file this app holds, so this app's copy is kept"

    /// A document's note when its library file was not copied into the folder
    /// chosen in place of `folderName` (design §4.7: it reads as unavailable,
    /// naming the folder).
    public static func libraryNotCarriedNote(folderName: String) -> String {
        "its file was left in the paper library “\(folderName)”; choose that folder again to read it"
    }

    /// Why a move did nothing: bmlib refused this installation (logged with
    /// bmlib's reason).
    public static let libraryInstallationRefusedText =
        "The paper library refused this app's installation record; see the log for why."

    /// What a move says when the documents it rewrote could not be saved (their
    /// files stay in this app too).
    public static func libraryDocumentsNotSaved(reason: String) -> String {
        "the documents could not be saved, so this app keeps its copies: \(reason)"
    }

    /// What a move or copy says when it did nothing.
    public static let libraryNothingMovedText = "Nothing was copied or moved."

    /// Before each file a move or copy left where it was.
    public static let libraryNotMovedPrefix = "Not moved: "

    /// What a move did, after its count ("3 files moved into the paper library.").
    public static let libraryMovedInDone = "moved into the paper library"

    /// What a switch's copy did, after its count.
    public static let libraryCopiedAlongDone = "copied into the new folder"

    /// What *Stop using*'s copy back did, after its count.
    public static let libraryCopiedBackDone = "copied back into this app"

    /// A document's note when its library file was in a library that could not
    /// be reached as another folder was chosen.
    public static let libraryUnreachableLeftNote =
        "its file is in the paper library that could not be reached when another folder was chosen; "
            + "choose that folder again to read it"

    /// A document's note when its library file was not copied back into this
    /// app as it stopped using the library.
    public static let libraryNoLongerUsedNote =
        "its file is in a paper library this app no longer uses; choose that folder again to read it"

    /// Why a file was not moved into the library: this app's copy could not
    /// be read.
    public static func libraryMoveUnreadableReason(path: String, reason: String) -> String {
        "this app's copy \(path) could not be read (\(reason))"
    }

    // MARK: - Shared paper library: the manual clear (design §4.8)
    //
    // StudyAnalyzer's wording (`src/lib/library.ts`, `library_clear.rs`),
    // with this app's documents in place of its papers.

    /// A file's size when it cannot be read.
    public static let libraryClearSizeUnknown = "size unknown"

    /// After a paper's summed size when some of its files' sizes could not be read.
    public static let libraryClearSomeSizesUnknown = ", some sizes unknown"

    /// This installation, among a file's users.
    public static let libraryClearThisApp = "this app"

    /// Before a file's or paper's users ("used by this app, StudyAnalyzer on …").
    public static let libraryClearUsedByPrefix = "used by "

    /// A file or paper no installation's record lists.
    public static let libraryClearUsedByNoApp = "used by no app"

    /// A file's or paper's users when some of its folder's records could not be read.
    public static let libraryClearUsersUnknown = "other users unknown (a record could not be read)"

    /// The confirmation's question, before `what` is removed.
    public static func libraryClearQuestion(what: String) -> String {
        "Remove “\(what)” from the paper library? It is deleted from the folder."
    }

    /// The confirmation's sentence naming the other apps still using it.
    public static func libraryClearStillUsed(by apps: [String]) -> String {
        "Still used by \(apps.joined(separator: ", ")): \(apps.count == 1 ? "it reports" : "they report") "
            + "it missing and will not download it again."
    }

    /// The confirmation's sentence when no app uses it.
    public static let libraryClearUsedByNone = "No app uses it."

    /// The confirmation's sentence when some of its folder's records could not be read.
    public static let libraryClearMaybeUsed =
        "The library could not read every record of this paper, so other apps may use it too."

    /// The confirmation's sentence when this app uses it.
    public static let libraryClearUsedHere =
        "This app's documents that read it then say its file was removed; what they already hold "
            + "(their text, summaries and reports) stays."

    /// Why nothing was removed: a fresh scan no longer lists it.
    public static let libraryClearStaleReason =
        "the library no longer holds it as listed; the list now shows what it holds"

    /// A removal that failed, nothing removed.
    public static func libraryClearFailed(what: String, reason: String) -> String {
        "“\(what)” could not be removed from the paper library: \(reason)"
    }

    /// A paper folder bmlib cannot use the name of: nothing removed.
    public static func libraryClearRenameText(folder: String) -> String {
        "“\(folder)” was not removed: the paper library cannot use a folder of that name. "
            + "Rename the folder, then read the list again."
    }

    /// A paper folder whose deletion failed part-way.
    public static func libraryClearPartlyText(folder: String, reason: String) -> String {
        "“\(folder)” was not removed from the paper library, or only in part "
            + "(the list now shows what is left): \(reason)"
    }

    /// A library that could not be listed.
    public static func libraryClearListFailed(reason: String) -> String {
        "The paper library cannot be listed: \(reason)"
    }

    /// What a removal did.
    public static func libraryClearRemoved(what: String) -> String {
        "“\(what)” was removed from the paper library."
    }

    /// What the scan found odd, under the list.
    public static func libraryClearProblems(_ problems: [String]) -> String {
        "The library scan also found \(problems.count == 1 ? "1 thing" : "\(problems.count) things") "
            + "it did not use: \(problems.joined(separator: "; "))."
    }

    /// A document's note when its library file was removed in the manual clear.
    public static let libraryRemovedNote = "its file was removed from the paper library"

    /// A removal (done, or done in part) whose documents' notes could not be saved.
    public static func libraryClearNotesNotSaved(reason: String) -> String {
        "The documents that read what was removed could not be marked so: \(reason)"
    }

    /// Why the documents could not be marked: the app's store is not open.
    public static let libraryClearNoStoreReason = "the documents' store is not open"

    /// A removal whose documents were not marked: whether the library still
    /// holds their files elsewhere could not be read.
    public static func libraryClearGoneUnchecked(reason: String) -> String {
        "The documents that read what was removed were not marked so: the library could not be read again "
            + "to see whether it holds their files elsewhere (\(reason))"
    }

    // MARK: - Shared paper library: bmlib's sentences
    //
    // The notes and failures of the fetch's library source, in bmlib's
    // wording (its full-text service and `LibraryStore`); the service and the
    // tests match on them, so they live here, one copy each.

    /// What `describe_ids` says of a paper with no identifiers.
    public static let libraryNoIdentifiers = "no identifiers"

    /// bmlib's `failure`: "library, paper <ids>[ file F/N]: <reason>".
    ///
    /// - Parameters:
    ///   - ids: The paper's identifiers as `describe_ids` words them.
    ///   - file: The file as "folder/name", or nil.
    ///   - reason: bmlib's text for the error.
    public static func libraryFailure(ids: String, file: String?, reason: String) -> String {
        "library, paper \(ids)\(file.map { " file \($0)" } ?? ""): \(reason)"
    }

    /// The failure for a file named only by digest and kind: "library, file
    /// <kind> <sha256>: <reason>".
    public static func libraryFileFailure(kind: String, sha256: String, reason: String) -> String {
        "library, file \(kind) \(sha256): \(reason)"
    }

    /// The failure when bmlib refuses this installation's id or label.
    public static func libraryInstallationFailure(id: String, reason: String) -> String {
        "library, installation \(id): \(reason)"
    }

    /// The reason for a kind name bmlib does not have.
    public static func libraryUnknownKindReason(_ kind: String) -> String {
        "\(kind) is not a kind of file the library holds"
    }

    /// The reason for a digest the library holds no file of that kind for.
    public static func libraryDigestNotHeldReason(kind: String, sha256: String) -> String {
        "it holds no \(kind) file with digest \(sha256)"
    }

    /// bmlib's warning for a request identifier `libraryIds` refused.
    public static func libraryDroppedIdentifierWarning(field: String) -> String {
        "The request's \(field) is not an identifier the library accepts; "
            + "looking the paper up in the library without it."
    }

    /// bmlib's note for a library JATS that does not parse.
    ///
    /// - Parameters:
    ///   - file: The file as "folder/name".
    ///   - reason: Why, in bmlib's own text: the XML reader's, or the encoding's.
    public static func libraryJATSUnparseableNote(file: String, reason: String) -> String {
        "Not serving the library's JATS \(file): it does not parse (\(reason)); looking further."
    }

    /// bmlib-ffi's text for a JATS refused for nesting too deep.
    public static func libraryJATSNestingReason(depth: Int64, limit: Int64) -> String {
        "JATS document nests \(depth) elements deep, beyond the \(limit) this reader accepts"
    }

    /// bmlib's note for a library JATS with no body.
    public static func libraryJATSBodylessNote(file: String) -> String {
        "Not serving the library's JATS \(file): it has no body; looking further."
    }

    /// bmlib's failure for a library JATS whose own identifier contradicts the
    /// request's.
    ///
    /// - Parameters:
    ///   - file: The file as "folder/name".
    ///   - field: The field, as `"pmid"`, `"doi"` or `"pmc_id"`.
    ///   - theirs: The JATS's own value.
    ///   - ours: The request's value.
    public static func libraryJATSWrongPaperNote(file: String, field: String, theirs: String, ours: String) -> String {
        "the library's JATS \(file) is another paper's: its own \(field) \(theirs) is not the request's \(ours), "
            + "so nothing is kept in the library in this lookup"
    }

    /// The failure for a library PDF the title check refuses (design §4.4: a
    /// record is a claim, not proof).
    ///
    /// - Parameter file: The file as "folder/name".
    public static func libraryPDFAnotherArticleFailure(file: String) -> String {
        "the library's PDF \(file) is another article's: its first page with text does not carry the title, "
            + "so it is not served"
    }

    /// What separates a fetch's library failures in its `libraryFailure`:
    /// one sentence each, in the order they were met.
    public static let libraryFailureSeparator = "\n"

    /// The warning for a library PDF gone between its read and its extraction.
    ///
    /// - Parameter path: Where it was.
    public static func libraryPDFGoneWarning(path: String) -> String {
        "The library's PDF \(path) went away before it was read; downloading the paper's PDF instead."
    }
}

// MARK: - PubMed Filters

/// PubMed publication type filters for clinical relevance.
///
/// Use these filters to narrow search results to specific publication types
/// commonly considered high-quality evidence in evidence-based medicine.
public enum PubMedFilters {
    /// Filter for high-quality clinical publication types.
    ///
    /// Includes: Randomized Controlled Trials, Meta-Analyses, Systematic Reviews,
    /// Clinical Trials, Reviews, Guidelines, and Practice Guidelines.
    ///
    /// The types are quoted: `QueryTranslator` maps only quoted types to
    /// Europe PMC's, and tags only the last word of an unquoted one, so a
    /// stored query asked of Europe PMC found next to nothing.
    public static let clinicalPublicationFilter = """
        AND ("Randomized Controlled Trial"[pt] OR "Meta-Analysis"[pt] OR \
        "Systematic Review"[pt] OR "Clinical Trial"[pt] OR "Review"[pt] OR \
        "Guideline"[pt] OR "Practice Guideline"[pt])
        """

    /// Filter for human studies only.
    public static let humanFilter = "AND humans[MeSH]"

    /// Filter for English language articles.
    public static let englishFilter = "AND English[lang]"

    /// Combined filter for clinical human studies in English.
    public static let combinedClinicalFilter = """
        \(clinicalPublicationFilter) \(humanFilter) \(englishFilter)
        """
}
