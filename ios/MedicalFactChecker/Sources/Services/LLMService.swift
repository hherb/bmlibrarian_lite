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

import BioMedLit
import Foundation

/// Service for interacting with OpenAI-compatible LLM APIs, and Ollama's native `/api/chat`.
///
/// Handles chat completions with automatic token tracking, cost calculation,
/// and retry logic with exponential backoff for transient failures.
/// Thread-safe using Swift's actor model.
actor LLMService {
    // MARK: - Constants

    /// Maximum number of retry attempts for failed requests.
    private static let maxRetries = 3

    /// Base delay in seconds for exponential backoff.
    private static let baseDelaySeconds: Double = 1.0

    /// Maximum delay in seconds between retries.
    private static let maxDelaySeconds: Double = 10.0

    // MARK: - Timeout Configuration

    /// Default timeout in seconds for individual requests.
    private static let defaultRequestTimeout: TimeInterval = 60

    /// Default timeout in seconds for total resource operations.
    private static let defaultResourceTimeout: TimeInterval = 120

    /// Extended timeout in seconds for individual requests (for slower providers like Ollama).
    private static let extendedRequestTimeout: TimeInterval = 120

    /// Extended timeout in seconds for total resource operations (for slower providers like Ollama).
    private static let extendedResourceTimeout: TimeInterval = 300

    // MARK: - Configuration

    private var baseURL: URL
    private var apiKey: String
    private var model: String
    private var provider: LLMProvider?
    /// The session a test injected, used for every request as it is.
    private let injectedSession: URLSession?
    /// Sessions built per timeout by `session(for:)`, keyed by
    /// ``timeouts(provider:maxTokens:)``.
    private var sessions: [Timeouts: URLSession] = [:]

    // MARK: - Usage Tracking

    /// Callback for recording usage after each API call.
    var onUsageRecorded: ((LLMUsage) -> Void)?

    // MARK: - Initialization

    /// - Parameter session: The session requests go through; a test passes one
    ///   with a stub protocol. Nil builds one per timeout, from the provider and
    ///   each request's limit (``timeouts(provider:maxTokens:)``).
    init(
        baseURL: URL, apiKey: String, model: String, provider: LLMProvider? = nil,
        session: URLSession? = nil
    ) {
        self.baseURL = baseURL
        self.apiKey = apiKey
        self.model = model
        self.provider = provider
        self.injectedSession = session
    }

    /// A request's timeouts, in seconds.
    struct Timeouts: Hashable {
        /// The longest wait for the next data (`timeoutIntervalForRequest`).
        let request: TimeInterval
        /// The longest a whole request may take (`timeoutIntervalForResource`).
        let resource: TimeInterval
    }

    /// The timeouts for a request asking `maxTokens`.
    ///
    /// Ollama waits longer, since local models can be slower. A non-streamed
    /// answer arrives only when it is whole, so a request asking more than
    /// `WorkflowConstants.timeoutBaseTokens` waits that many times longer
    /// (#831): a cut answer asked again with 8× its limit would otherwise time
    /// out before it is answered.
    ///
    /// - Parameters:
    ///   - provider: The configured provider.
    ///   - maxTokens: The request's limit.
    /// - Returns: The base timeouts times ``timeoutScale(maxTokens:)``.
    static func timeouts(provider: LLMProvider?, maxTokens: Int) -> Timeouts {
        let extended = provider == .ollama
        let scale = Double(timeoutScale(maxTokens: maxTokens))
        return Timeouts(
            request: (extended ? extendedRequestTimeout : defaultRequestTimeout) * scale,
            resource: (extended ? extendedResourceTimeout : defaultResourceTimeout) * scale
        )
    }

    /// How many times the base timeouts a request asking `maxTokens` gets: at
    /// least 1, else `maxTokens` over `WorkflowConstants.timeoutBaseTokens`, rounded up.
    static func timeoutScale(maxTokens: Int) -> Int {
        let base = WorkflowConstants.timeoutBaseTokens
        return max(1, (maxTokens + base - 1) / base)
    }

    /// The session for a request asking `maxTokens`: the injected one, or one
    /// built for its ``timeouts(provider:maxTokens:)``, kept for later requests.
    private func session(for maxTokens: Int) -> URLSession {
        if let injectedSession { return injectedSession }
        let timeouts = Self.timeouts(provider: provider, maxTokens: maxTokens)
        if let session = sessions[timeouts] { return session }
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = timeouts.request
        config.timeoutIntervalForResource = timeouts.resource
        let session = URLSession(configuration: config)
        sessions[timeouts] = session
        return session
    }

    /// Create service from current app settings.
    static func create(from settings: AppSettings) throws -> LLMService {
        guard let url = URL(string: settings.llmBaseURL) else {
            throw LLMError.invalidConfiguration("Invalid base URL")
        }
        // Only require API key for providers that need it (not Ollama)
        if settings.selectedProvider.requiresAPIKey && settings.llmAPIKey.isEmpty {
            throw LLMError.invalidConfiguration("API key not set")
        }
        return LLMService(
            baseURL: url,
            apiKey: settings.llmAPIKey,
            model: settings.llmModel,
            provider: settings.selectedProvider
        )
    }

    // MARK: - Configuration Updates

    /// Point this service at a different provider and model.
    ///
    /// `provider` is required rather than defaulted: it decides whether DeepSeek is sent
    /// the opt-out from thinking mode, so omitting it would silently re-enable
    /// chain-of-thought and make scoring ignore `temperature`. A caller that genuinely
    /// has no provider must pass `nil` deliberately.
    ///
    /// - Parameters:
    ///   - baseURL: API base URL.
    ///   - apiKey: API key for the provider.
    ///   - model: Model ID to send.
    ///   - provider: The provider being configured.
    func updateConfiguration(baseURL: URL, apiKey: String, model: String, provider: LLMProvider?) {
        self.baseURL = baseURL
        self.apiKey = apiKey
        self.model = model
        self.provider = provider
    }

    // MARK: - Chat Completion

    /// Send a chat completion request to the LLM with automatic retry.
    ///
    /// Tries up to `maxRetries` times with exponential backoff for transient failures
    /// (network errors, rate limits, server errors). An answer cut at its token
    /// limit is asked again with the limit
    /// ``raisedLimit(finishReason:outputTokens:maxTokens:room:attempt:)`` allows,
    /// twice the last, up to `WorkflowConstants.cutAnswerMaxRetries` times (#831,
    /// the desktop's rule); the first answer not cut is returned. Each retry is
    /// one request, never backed off. A retry the provider refuses because its
    /// limit passes the model's maximum (``statedOutputMaximum(_:)``) is asked
    /// once more within that maximum, which caps every later retry; Ollama's
    /// cap is what `num_ctx` leaves beside the prompt.
    ///
    /// **No part of a cut answer is used** (#829, #831): one still cut, one
    /// that stopped short of its limit (the context ran out) and one whose
    /// retry failed throw ``LLMError/cut(model:maxTokens:outputTokens:content:retryFailure:)``,
    /// quoting the text, with or without any (#830). Every cut answer is logged
    /// with its text. A reply that declined to answer, a retry's too, throws
    /// `LLMError.refused`, never retried (#819).
    ///
    /// - Parameters:
    ///   - messages: Array of chat messages.
    ///   - temperature: Sampling temperature (0.0-2.0).
    ///   - maxTokens: Maximum tokens in response.
    ///   - jsonMode: Ignored - included for API compatibility. Request JSON in prompts instead.
    ///   - retryingCut: False keeps the limit fixed and returns a cut answer that
    ///     has text as written (the connection test's ten tokens).
    /// - Returns: Tuple of (response content, usage statistics); after a cut
    ///   answer's retries, the usage is every request's.
    func chat(
        messages: [ChatMessage],
        temperature: Double = 0.1,
        maxTokens: Int = 1024,
        jsonMode: Bool = false,
        retryingCut: Bool = true
    ) async throws -> (content: String, usage: LLMUsage) {
        var reply = try await chatRetryingFailures(messages: messages, temperature: temperature, maxTokens: maxTokens)
        guard Self.isCut(reply.finishReason) else { return (reply.content, reply.usage) }
        var limit = maxTokens
        guard retryingCut else {
            print("[LLMService] The answer from \(model) stopped at a length limit, not asked again (\(reply.usage.outputTokens) of \(limit) tokens)")
            if reply.content.isEmpty { throw cutError(reply, maxTokens: limit) }
            return (reply.content, reply.usage)
        }
        var usage = reply.usage
        // Ollama sizes num_ctx per request, up to its maximum beside the prompt
        var room: Int? = provider == .ollama
            ? BioMedLitConstants.ollamaMaxNumCtx - reply.usage.inputTokens - BioMedLitConstants.ollamaTemplateTokens
            : nil
        var attempt = 0
        var textLogged = false  // a refused limit asks the same attempt again
        while true {
            let raised = Self.raisedLimit(
                finishReason: reply.finishReason, outputTokens: reply.usage.outputTokens,
                maxTokens: limit, room: room, attempt: attempt
            )
            if !textLogged {
                print(
                    "[LLMService] The answer from \(model) reached its token limit (\(limit); "
                        + "\(reply.usage.outputTokens) tokens generated, attempt \(attempt)); "
                        + (raised.map { "asking again with \($0)." } ?? "not asked again.")
                        + " \(WorkflowConstants.cutAnswerQuoteHeading)\n\(reply.content)"
                )
            }
            guard let raised else { throw cutError(reply, maxTokens: limit) }
            let retry: (content: String, usage: LLMUsage, finishReason: String?)
            do {
                retry = try await chatRetryingFailures(
                    messages: messages, temperature: temperature, maxTokens: raised, attempts: 1
                )
            } catch {
                // A refusal is an answer, not a failed request: the desktop raises it too
                if case LLMError.refused = error { throw error }
                if let maximum = Self.statedOutputMaximum(error), maximum < raised {
                    print("[LLMService] \(model) produces at most \(maximum) tokens; asking within it")
                    room = maximum
                    textLogged = true
                    continue
                }
                try Task.checkCancellation()
                // Still a cut, never re-sent as transient: a retry is one request (#831)
                print("[LLMService] Asking \(model) again with \(raised) failed (\(Self.failureName(error)))")
                throw cutError(reply, maxTokens: limit, retryFailure: (raised, error))
            }
            usage = LLMUsage(
                model: model, provider: provider,
                inputTokens: usage.inputTokens + retry.usage.inputTokens,
                outputTokens: usage.outputTokens + retry.usage.outputTokens
            )
            guard Self.isCut(retry.finishReason) else { return (retry.content, usage) }
            (reply, limit, attempt, textLogged) = (retry, raised, attempt + 1, false)
        }
    }

    /// The error for an answer cut at `maxTokens`, quoting what it wrote (#831).
    private func cutError(
        _ reply: (content: String, usage: LLMUsage, finishReason: String?), maxTokens: Int,
        retryFailure: (limit: Int, error: Error)? = nil
    ) -> LLMError {
        .cut(
            model: model, maxTokens: maxTokens, outputTokens: reply.usage.outputTokens, content: reply.content,
            retryFailure: retryFailure
        )
    }

    /// A failed retry as a cut answer's error names it: our own words, never a
    /// provider's body text, which can carry a credential (#330).
    static func failureName(_ error: Error) -> String {
        switch error {
        case LLMError.apiError(let statusCode, _), LLMError.httpError(let statusCode):
            return "HTTP \(statusCode)"
        case LLMError.emptyResponse, LLMError.invalidResponse:
            return error.localizedDescription  // our own words; the type alone reads "LLMError"
        case let urlError as URLError:
            return "URLError \(urlError.code.rawValue): \(urlError.localizedDescription)"
        default:
            return String(describing: type(of: error))
        }
    }

    /// The model's maximum output a 400 states, when the provider refused a
    /// limit past it (#831). The wordings were probed on 2026-11-26 (Mistral
    /// and Groq were not):
    /// - Anthropic, native and OpenAI-compatible: `max_tokens: N > M, which is
    ///   the maximum allowed number of output tokens for …`
    /// - OpenAI: `… This model supports at most M completion tokens, …`
    /// - DeepSeek: `… the valid range of max_tokens is [1, M] …`
    ///
    /// - Parameter error: The failed request's error.
    /// - Returns: M, or nil when the error is no such refusal.
    static func statedOutputMaximum(_ error: Error) -> Int? {
        guard case LLMError.apiError(statusCode: 400, let message) = error else { return nil }
        return statedOutputMaximum(message: message)
    }

    /// The maximum output a refusal's message states; see ``statedOutputMaximum(_:)``.
    static func statedOutputMaximum(message: String) -> Int? {
        for pattern in Self.outputMaximumPatterns {
            guard let regex = try? Regex(pattern), let match = message.firstMatch(of: regex),
                  match.output.count > 1, let captured = match.output[1].substring
            else { continue }
            if let maximum = Int(captured) { return maximum }
        }
        return nil
    }

    /// Each probed provider's wording of a refused limit, the maximum captured.
    private static let outputMaximumPatterns = [
        #"max_tokens: \d+ > (\d+), which is the maximum allowed number of output tokens"#,
        #"supports at most (\d+) completion tokens"#,
        #"valid range of max_tokens is \[1, (\d+)\]"#,
    ]

    /// Whether a finish reason says the answer stopped at its token limit:
    /// `length` (chat completions, Ollama's `done_reason`) or `max_tokens`
    /// (Anthropic's native name).
    static func isCut(_ finishReason: String?) -> Bool {
        finishReason == "length" || finishReason == "max_tokens"
    }

    /// The limit to ask a cut answer again with, or nil not to ask again (#822, #831).
    ///
    /// The desktop's `cut_answers.raised_limit` rule. An answer that stopped
    /// short of its limit ran out of context window, which a larger limit does
    /// not change; a reply that states no token count cannot show it reached
    /// its limit either.
    ///
    /// - Parameters:
    ///   - finishReason: Why the answer stopped.
    ///   - outputTokens: The tokens it generated, thinking included.
    ///   - maxTokens: The limit it was asked with.
    ///   - room: The most the model can produce here (a refusal's stated
    ///     maximum, or what Ollama's `num_ctx` leaves); nil when unknown.
    ///   - attempt: The cut answer's attempt, 0 for the first answer.
    /// - Returns: Twice the limit, capped by the room; nil when the answer was
    ///   not cut at its limit, the `WorkflowConstants.cutAnswerMaxRetries`
    ///   retries are spent or no larger limit is allowed.
    static func raisedLimit(
        finishReason: String?, outputTokens: Int, maxTokens: Int, room: Int? = nil, attempt: Int = 0
    ) -> Int? {
        guard isCut(finishReason), maxTokens > 0, outputTokens >= maxTokens,
              attempt < WorkflowConstants.cutAnswerMaxRetries
        else { return nil }
        var raised = maxTokens * WorkflowConstants.cutAnswerRetryFactor
        if let room { raised = min(raised, room) }
        return raised > maxTokens ? raised : nil
    }

    /// One answer, tried up to `attempts` times with exponential backoff for
    /// transient failures; a cut answer is returned as it is.
    private func chatRetryingFailures(
        messages: [ChatMessage],
        temperature: Double,
        maxTokens: Int,
        attempts: Int = LLMService.maxRetries
    ) async throws -> (content: String, usage: LLMUsage, finishReason: String?) {
        var lastError: Error?

        for attempt in 0..<attempts {
            do {
                return try await performChatRequest(
                    messages: messages,
                    temperature: temperature,
                    maxTokens: maxTokens
                )
            } catch {
                lastError = error

                // Check if error is retryable
                guard isRetryableError(error) else {
                    print("[LLMService] Non-retryable error: \(error.localizedDescription)")
                    throw error
                }

                // Don't retry after the last attempt
                if attempt < attempts - 1 {
                    let delay = calculateBackoffDelay(attempt: attempt)
                    print("[LLMService] Attempt \(attempt + 1) failed: \(error.localizedDescription). Retrying in \(String(format: "%.1f", delay))s...")
                    try await Task.sleep(nanoseconds: UInt64(delay * 1_000_000_000))
                }
            }
        }

        print("[LLMService] All \(attempts) attempts failed")
        throw lastError ?? LLMError.invalidResponse
    }

    /// Perform the actual chat request without retry logic.
    private func performChatRequest(
        messages: [ChatMessage],
        temperature: Double,
        maxTokens: Int
    ) async throws -> (content: String, usage: LLMUsage, finishReason: String?) {
        let endpoint = try chatEndpoint

        var request = URLRequest(url: endpoint)
        request.httpMethod = "POST"
        request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")

        request.httpBody = try requestBody(messages: messages, temperature: temperature, maxTokens: maxTokens)

        // Debug: log the request body
        #if DEBUG
        if let requestBody = request.httpBody,
           let requestString = String(data: requestBody, encoding: .utf8) {
            print("[LLMService] Request to \(endpoint): \(requestString)")
        }
        #endif

        let (data, response) = try await session(for: maxTokens).data(for: request)

        guard let httpResponse = response as? HTTPURLResponse else {
            throw LLMError.invalidResponse
        }

        guard httpResponse.statusCode == 200 else {
            if let message = Self.apiErrorMessage(from: data) {
                print("[LLMService] API error \(httpResponse.statusCode): \(message)")
                throw LLMError.apiError(statusCode: httpResponse.statusCode, message: message)
            }
            if let rawBody = String(data: data, encoding: .utf8) {
                print("[LLMService] API error \(httpResponse.statusCode), raw: \(rawBody)")
            }
            throw LLMError.httpError(statusCode: httpResponse.statusCode)
        }

        let reply = try decodeReply(data)

        // Create usage record
        let usage = LLMUsage(
            model: model,
            provider: provider,
            inputTokens: reply.inputTokens,
            outputTokens: reply.outputTokens
        )

        // Notify callback
        onUsageRecorded?(usage)

        return (reply.content, usage, reply.finishReason)
    }

    /// The URL chat requests are posted to.
    ///
    /// Ollama is asked on its native `/api/chat`, beside the configured `/v1` root:
    /// the OpenAI-compatible endpoint takes no `num_ctx`, so a long prompt was cut
    /// to the server's default context without a word (#760). Every other
    /// provider is asked on `chat/completions`.
    ///
    /// - Throws: `LLMError.invalidConfiguration` if Ollama's native root is not a
    ///   URL; falling back to `/v1` would bring the silent cut back.
    var chatEndpoint: URL {
        get throws {
            guard provider == .ollama else {
                return baseURL.appendingPathComponent("chat/completions")
            }
            guard let root = URL(string: OllamaContext.nativeRoot(baseURL.absoluteString)) else {
                throw LLMError.invalidConfiguration("Ollama URL has no native API root: \(baseURL)")
            }
            return root.appendingPathComponent("api/chat")
        }
    }

    /// The reason an error response's body gives, in any shape a provider uses.
    ///
    /// - Parameter data: The non-200 response's body.
    /// - Returns: `{"error": {"message": "..."}}` (OpenAI, Mistral), then
    ///   `{"error": "..."}` (Ollama, e.g. a prompt over `num_ctx`, #760), then
    ///   `{"message": "..."}`; nil when the body has none of them.
    static func apiErrorMessage(from data: Data) -> String? {
        guard let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        if let error = body["error"] as? [String: Any], let message = error["message"] as? String {
            return message
        }
        return body["error"] as? String ?? body["message"] as? String
    }

    /// A successful reply's text and token counts.
    ///
    /// - Parameter data: The 200 response's body.
    /// - Returns: The reply's text, its input and output tokens (0 when unstated)
    ///   and why it stopped.
    /// - Throws: `LLMError.refused` when the model declined to answer (#819);
    ///   `LLMError.emptyResponse` when the reply holds no message, or no
    ///   text and was not cut (a cut one with no text is an answer, asked again
    ///   by ``chat(messages:temperature:maxTokens:jsonMode:retryingCut:)``, #830),
    ///   or a `DecodingError` when the body is not the provider's reply shape.
    func decodeReply(_ data: Data) throws -> (content: String, inputTokens: Int, outputTokens: Int, finishReason: String?) {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        if provider == .ollama {
            let result = try decoder.decode(OllamaChatResponse.self, from: data)
            try Self.requireAnswered(result.doneReason)
            let content = try Self.text(result.message?.content, finishReason: result.doneReason)
            return (content, result.promptEvalCount ?? 0, result.evalCount ?? 0, result.doneReason)
        }
        let result = try decoder.decode(ChatCompletionResponse.self, from: data)
        guard let choice = result.choices.first else {
            throw LLMError.emptyResponse
        }
        try Self.requireAnswered(choice.finishReason)
        let content = try Self.text(choice.message?.content, finishReason: choice.finishReason)
        return (content, result.usage?.promptTokens ?? 0, result.usage?.completionTokens ?? 0, choice.finishReason)
    }

    /// Throws `LLMError.refused` when the model declined to answer (#819),
    /// whatever text came with it, as the desktop's `RefusedResponseError`.
    private static func requireAnswered(_ finishReason: String?) throws {
        if isRefused(finishReason) { throw LLMError.refused }
    }

    /// Whether a finish reason says the model declined to answer: `refusal`
    /// (Anthropic's native name) or `content_filter` (chat completions).
    static func isRefused(_ finishReason: String?) -> Bool {
        finishReason == "refusal" || finishReason == "content_filter"
    }

    /// A reply's text: none is `""` when the reply was cut, else `LLMError.emptyResponse`.
    private static func text(_ content: String?, finishReason: String?) throws -> String {
        if let content { return content }
        guard isCut(finishReason) else { throw LLMError.emptyResponse }
        return ""
    }

    // MARK: - Retry Helpers

    /// Determine if an error is retryable.
    ///
    /// Retryable errors include:
    /// - Network/connection errors
    /// - Rate limiting (429)
    /// - Server errors (500, 502, 503, 504)
    /// - Timeouts
    ///
    /// Non-retryable errors include:
    /// - Authentication errors (401, 403)
    /// - Bad request (400)
    /// - Not found (404)
    /// - Invalid configuration
    private func isRetryableError(_ error: Error) -> Bool {
        // Check for URL errors (network issues, timeouts)
        if let urlError = error as? URLError {
            switch urlError.code {
            case .timedOut, .networkConnectionLost, .notConnectedToInternet,
                 .cannotConnectToHost, .cannotFindHost, .dnsLookupFailed:
                return true
            default:
                return false
            }
        }

        // Check for LLM-specific errors
        if let llmError = error as? LLMError {
            switch llmError {
            case .httpError(let statusCode):
                return isRetryableStatusCode(statusCode)
            case .apiError(let statusCode, _):
                return isRetryableStatusCode(statusCode)
            case .invalidResponse, .emptyResponse:
                // These might be transient issues
                return true
            case .invalidConfiguration, .parseError, .cut, .refused:
                // These won't be fixed by retrying
                return false
            }
        }

        // Default: retry for unknown errors (could be transient)
        return true
    }

    /// Check if an HTTP status code is retryable.
    private func isRetryableStatusCode(_ statusCode: Int) -> Bool {
        switch statusCode {
        case 429:  // Rate limited
            return true
        case 500, 502, 503, 504:  // Server errors
            return true
        default:
            return false
        }
    }

    /// Chain-of-thought setting to send for the configured provider, if it has one.
    ///
    /// DeepSeek V4 enables thinking mode by default: it spends output tokens on
    /// reasoning and silently ignores `temperature`, which this app relies on for
    /// repeatable scoring. Opt out explicitly. Other providers do not understand the
    /// field and may reject it, so they are sent nothing.
    var thinkingConfig: ThinkingConfig? {
        provider == .deepseek ? .disabled : nil
    }

    /// The encoded chat body this service sends (chat-completions, or Ollama's native one).
    ///
    /// Claude Opus 4.7 and later answer 400 to `temperature`, on Anthropic's
    /// OpenAI-compatible endpoint too (#758), so Claude is sent none and samples at
    /// the API default; a nil temperature is left out of the body. `response_format`
    /// is never sent: not every provider supports it (Anthropic doesn't), so prompts
    /// ask for JSON explicitly. OpenAI is sent its limit as
    /// `max_completion_tokens`: its GPT-5 models answer 400 to `max_tokens`
    /// (probed 2026-11-26 on gpt-5.2, the default); every other provider keeps
    /// `max_tokens`.
    ///
    /// Ollama is sent its native `/api/chat` body instead: the temperature and
    /// token limit as `options`, with a `num_ctx` sized to hold the request
    /// (`OllamaContext`), and `truncate`/`shift` off so a prompt that still does
    /// not fit is refused with a 400 rather than cut in the middle (#760).
    ///
    /// - Parameters:
    ///   - messages: The conversation to send.
    ///   - temperature: The temperature the caller asked for.
    ///   - maxTokens: Maximum tokens to generate.
    /// - Returns: The JSON body, snake-cased.
    /// - Throws: An `EncodingError` if the body cannot be encoded.
    func requestBody(messages: [ChatMessage], temperature: Double, maxTokens: Int) throws -> Data {
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        if provider == .ollama {
            let options = OllamaOptions(
                temperature: temperature,
                numPredict: maxTokens,
                numCtx: OllamaContext.numCtx(contents: messages.map(\.content), maxTokens: maxTokens)
            )
            return try encoder.encode(
                OllamaChatRequest(model: model, messages: messages, stream: false, truncate: false, shift: false, options: options)
            )
        }
        let body = ChatCompletionRequest(
            model: model,
            messages: messages,
            temperature: provider == .anthropic ? nil : temperature,
            maxTokens: provider == .openai ? nil : maxTokens,
            maxCompletionTokens: provider == .openai ? maxTokens : nil,
            responseFormat: nil,
            thinking: thinkingConfig
        )
        return try encoder.encode(body)
    }

    /// Calculate backoff delay with exponential increase and jitter.
    ///
    /// - Parameter attempt: The current attempt number (0-indexed).
    /// - Returns: Delay in seconds before the next retry.
    private func calculateBackoffDelay(attempt: Int) -> Double {
        // Exponential backoff: base * 2^attempt
        let exponentialDelay = Self.baseDelaySeconds * pow(2.0, Double(attempt))

        // Cap at maximum delay
        let cappedDelay = min(exponentialDelay, Self.maxDelaySeconds)

        // Add jitter (±25%) to prevent thundering herd
        let jitter = cappedDelay * Double.random(in: -0.25...0.25)

        return cappedDelay + jitter
    }

    /// Convenience method that returns just the content string.
    func chatContent(
        messages: [ChatMessage],
        temperature: Double = 0.1,
        maxTokens: Int = 1024,
        jsonMode: Bool = false
    ) async throws -> String {
        let (content, _) = try await chat(
            messages: messages,
            temperature: temperature,
            maxTokens: maxTokens,
            jsonMode: jsonMode
        )
        return content
    }

    // MARK: - System Prompt Helpers

    /// Create a system message.
    static func systemMessage(_ content: String) -> ChatMessage {
        ChatMessage(role: "system", content: content)
    }

    /// Create a user message.
    static func userMessage(_ content: String) -> ChatMessage {
        ChatMessage(role: "user", content: content)
    }

    /// Create an assistant message.
    static func assistantMessage(_ content: String) -> ChatMessage {
        ChatMessage(role: "assistant", content: content)
    }

    // MARK: - API Testing

    /// Test the API connection with a minimal request.
    ///
    /// Sends a simple "Hello" message to verify the API key and endpoint are valid.
    /// Uses minimal tokens to reduce cost.
    ///
    /// - Parameters:
    ///   - baseURL: The API base URL.
    ///   - apiKey: The API key to test.
    ///   - model: The model to use for the test.
    ///   - provider: The provider being tested, so provider-specific request options
    ///     (such as DeepSeek's thinking mode) match a real call.
    /// - Returns: A success message with the model's response.
    /// - Throws: LLMError if the test fails.
    static func testConnection(
        baseURL: URL,
        apiKey: String,
        model: String,
        provider: LLMProvider?
    ) async throws -> String {
        let service = LLMService(baseURL: baseURL, apiKey: apiKey, model: model, provider: provider)
        let (response, _) = try await service.chat(
            messages: [userMessage("Say 'OK' if you can read this.")],
            temperature: 0.0,
            maxTokens: 10,
            retryingCut: false
        )
        return response
    }
}

// MARK: - Supporting Types

/// A chat message for the OpenAI-compatible API.
///
/// Represents a single message in the conversation history.
struct ChatMessage: Codable, Sendable {
    /// Role of the message sender: "system", "user", or "assistant".
    let role: String

    /// Content of the message.
    let content: String
}

/// A reply's message. Its content is nil when the model wrote no text (a
/// thinking model can spend its whole limit thinking, #830); a request's
/// ``ChatMessage`` always has one.
struct ReplyMessage: Codable {
    /// The text the model wrote.
    let content: String?
}

/// Request body for chat completions endpoint.
///
/// Conforms to the OpenAI chat completions API specification.
struct ChatCompletionRequest: Codable {
    /// Model identifier (e.g., "gpt-4o-mini").
    let model: String

    /// Conversation messages in order.
    let messages: [ChatMessage]

    /// Sampling temperature (0.0-2.0). Lower = more deterministic.
    let temperature: Double?

    /// Maximum tokens to generate in the response; nil for OpenAI.
    let maxTokens: Int?

    /// OpenAI's name for the limit, which its GPT-5 models require; nil elsewhere.
    var maxCompletionTokens: Int? = nil

    /// Optional response format specification.
    let responseFormat: ResponseFormat?

    /// Optional chain-of-thought setting. Only sent to providers that understand it.
    let thinking: ThinkingConfig?
}

/// Response format specification for structured output.
struct ResponseFormat: Codable {
    /// Format type: "text" or "json_object".
    let type: String
}

/// Chain-of-thought setting for providers that expose one (currently DeepSeek).
struct ThinkingConfig: Codable {
    /// Toggle value: "enabled" or "disabled".
    let type: String

    /// Turn chain-of-thought off.
    static let disabled = ThinkingConfig(type: "disabled")
}

/// Response from the chat completions API.
struct ChatCompletionResponse: Codable {
    /// List of completion choices (usually just one).
    let choices: [Choice]

    /// Token usage statistics (may be nil for some providers).
    let usage: APIUsage?
}

/// A single choice from the completion response.
struct Choice: Codable {
    /// The generated message.
    let message: ReplyMessage?

    /// Reason the generation stopped: "stop", "length", etc.
    let finishReason: String?
}

/// Request body for Ollama's native `/api/chat` (#760).
struct OllamaChatRequest: Codable {
    /// Model name (e.g., "llama3.2").
    let model: String

    /// Conversation messages in order.
    let messages: [ChatMessage]

    /// Always false: the reply is read whole.
    let stream: Bool

    /// Always false: no message is dropped to fit the context.
    let truncate: Bool

    /// Always false: a prompt over `num_ctx` is a 400, never cut in the middle.
    let shift: Bool

    /// Sampling and context options.
    let options: OllamaOptions
}

/// The `options` of an Ollama chat request.
struct OllamaOptions: Codable {
    /// Sampling temperature.
    let temperature: Double

    /// Maximum tokens to generate.
    let numPredict: Int

    /// Context size, from `OllamaContext.numCtx`.
    let numCtx: Int
}

/// Reply from Ollama's native `/api/chat` (non-streamed).
struct OllamaChatResponse: Codable {
    /// The generated message.
    let message: ReplyMessage?

    /// Tokens Ollama read from the prompt.
    let promptEvalCount: Int?

    /// Tokens generated.
    let evalCount: Int?

    /// Why generation stopped: "stop", "length", etc.
    let doneReason: String?
}

/// Token usage statistics from the API.
struct APIUsage: Codable {
    /// Tokens in the input prompt.
    let promptTokens: Int

    /// Tokens in the generated completion.
    let completionTokens: Int

    /// Total tokens used (prompt + completion).
    let totalTokens: Int
}

/// Processed usage record for internal tracking.
///
/// Provides a simplified view of token usage with cost calculation.
struct LLMUsage: Sendable {
    /// Model used for this request.
    let model: String

    /// Provider used for this request.
    let provider: LLMProvider?

    /// Number of input tokens.
    let inputTokens: Int

    /// Number of output tokens.
    let outputTokens: Int

    /// Total tokens used.
    var totalTokens: Int { inputTokens + outputTokens }

    /// Estimated cost in USD based on model pricing.
    var estimatedCostUSD: Double {
        CostCalculator.calculateCost(
            model: model,
            inputTokens: inputTokens,
            outputTokens: outputTokens,
            provider: provider
        )
    }
}

// MARK: - Errors

/// Errors that can occur during LLM API calls.
enum LLMError: LocalizedError {
    case invalidConfiguration(String)
    case invalidResponse
    case httpError(statusCode: Int)
    case apiError(statusCode: Int, message: String)
    case emptyResponse
    /// The answer reached its token limit, after the retries with larger
    /// limits that were allowed, or a retry failed, so it is incomplete and no
    /// part of it is used (#829, #830, #831). `content` is what it wrote, maybe
    /// nothing: it points at why it ran so long (a looping model, a prompt
    /// inviting a long answer, thinking that never ends). `retryFailure` is the
    /// retry that failed as a request (its limit and why), or nil when the cut
    /// is final (#842, #849).
    case cut(
        model: String, maxTokens: Int, outputTokens: Int, content: String,
        retryFailure: (limit: Int, error: Error)?
    )
    /// The model declined to answer (#819); asked again it likely declines again.
    case refused
    case parseError(String)

    /// Whether this is ``cut(model:maxTokens:outputTokens:content:retryFailure:)``.
    var isCut: Bool {
        if case .cut = self { return true }
        return false
    }

    /// Why a cut answer's retry with a larger limit failed as a request (an
    /// outage, a timeout, a refused key), or nil: the model's last word was not
    /// heard, so the error says nothing final about the model, and callers
    /// judge it by this failure (#842, #843, #849).
    var retryFailure: Error? {
        if case .cut(_, _, _, _, let retry) = self { return retry?.error }
        return nil
    }

    /// Whether this is a cut answer whose retry failed (``retryFailure``).
    var retryFailed: Bool { retryFailure != nil }

    var errorDescription: String? {
        switch self {
        case .invalidConfiguration(let reason):
            return "Invalid LLM configuration: \(reason)"
        case .invalidResponse:
            return "Invalid response from LLM API"
        case .httpError(let code):
            return "HTTP error \(code) from LLM API"
        case .apiError(let code, let message):
            return "API error \(code): \(message)"
        case .emptyResponse:
            return "Empty response from LLM API"
        case let .cut(model, maxTokens, outputTokens, content, retry):
            // The desktop's `_cut_error` wording, byte for byte; a failed retry
            // leads, as it is why the step failed (#849)
            let limit = maxTokens > 0 ? "\(maxTokens) tokens" : "\(outputTokens) tokens generated"
            let head = retry.map {
                "Asking \(model) again with \($0.limit) tokens failed (\(LLMService.failureName($0.error))) "
                    + "after its answer reached its token limit (\(limit)) and was incomplete"
            } ?? "The answer from \(model) reached its token limit (\(limit)) and is incomplete"
            return "\(head). \(WorkflowConstants.cutAnswerQuoteHeading)\n\n\(content)"
        case .refused:
            return "The model declined to answer"
        case .parseError(let reason):
            return "Failed to parse LLM response: \(reason)"
        }
    }
}
