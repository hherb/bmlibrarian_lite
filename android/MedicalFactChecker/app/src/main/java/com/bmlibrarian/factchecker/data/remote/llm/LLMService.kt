/*
 * BMLibrarian Lite - Biomedical Literature Research Tool
 * Copyright (C) 2024-2025 Dr Horst Herb
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as published by
 * the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU Affero General Public License for more details.
 *
 * You should have received a copy of the GNU Affero General Public License
 * along with this program. If not, see <https://www.gnu.org/licenses/>.
 */

package com.bmlibrarian.factchecker.data.remote.llm

import android.util.Log
import com.bmlibrarian.factchecker.domain.model.LLMError
import com.bmlibrarian.factchecker.domain.model.LLMProvider
import com.bmlibrarian.factchecker.domain.model.StructuredQuery
import com.bmlibrarian.factchecker.util.Constants
import com.bmlibrarian.factchecker.util.NetworkRetry
import com.bmlibrarian.factchecker.util.OllamaContext
import com.bmlibrarian.factchecker.util.ResponseParser
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.serialization.SerializationException
import kotlinx.serialization.json.Json
import retrofit2.Response
import javax.inject.Inject
import javax.inject.Singleton

/**
 * Service for LLM API interactions.
 *
 * Supports multiple providers with automatic format detection:
 * - OpenAI-compatible APIs (OpenAI, DeepSeek, Groq, Mistral)
 * - Ollama native `/api/chat`, with a `num_ctx` that holds the request (#760)
 * - Anthropic native API
 *
 * Implements retry logic with exponential backoff for transient failures.
 */
@Singleton
class LLMService @Inject constructor(
    private val openAIApi: OpenAIApi,
    private val anthropicApi: AnthropicApi,
    private val ollamaApi: OllamaApi
) {

    /**
     * Send a chat completion request to the LLM.
     *
     * Automatically selects the appropriate API format based on provider configuration.
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param systemPrompt System instructions for the LLM
     * @param userPrompt User message content
     * @param maxTokens Maximum tokens to generate
     * @param temperature Sampling temperature (0.0-2.0), for OpenAI-format providers and Ollama's `options`; never sent to Claude (#758)
     * @param retryingCut False keeps the limit fixed and returns a cut answer
     *   that has text as written; a textless cut still fails (the connection
     *   test's ten tokens)
     * @param onUsage Told each answered request's token counts as the reply states
     *   them (#818), every retry's too, and an answer that then fails (unparsed,
     *   cut, empty or refused) as well: its tokens were spent
     * @return Result containing LLMResult on success, or LLMError on failure. An
     *   answer cut at its token limit is asked again with the limit [raisedLimit]
     *   allows, twice the last, up to [Constants.LLM_CUT_ANSWER_MAX_RETRIES] times
     *   (#831, the desktop's `_chat_response_retrying_cut`); the first answer not
     *   cut is returned, with every request's tokens. Each retry is one request. A
     *   retry refused with a 400 stating the model's maximum ([statedOutputMaximum])
     *   is asked again within it, not counted. An answer still cut, with or without
     *   text, fails with [LLMError.TruncatedResponseError] quoting it: no part of a
     *   cut answer is used; so does a retry that fails, its failure named. A reply
     *   that declined to answer, a retry's too, fails with [LLMError.RefusedError] (#819).
     */
    suspend fun chat(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        systemPrompt: String,
        userPrompt: String,
        maxTokens: Int = Constants.LLM_SCORING_MAX_TOKENS,
        temperature: Double = Constants.LLM_DEFAULT_TEMPERATURE.toDouble(),
        retryingCut: Boolean = true,
        onUsage: UsageSink = NO_USAGE
    ): Result<LLMResult> {
        val reply = chatRetryingFailures(provider, apiKey, model, systemPrompt, userPrompt, maxTokens, temperature, onUsage)
        var answer = reply.getOrElse { return reply }
        if (!isCut(answer.finishReason)) return reply
        if (!retryingCut) {
            // As iOS: with no text there is nothing to return (#830)
            return if (answer.content.isEmpty()) Result.failure(cutError(model, maxTokens, answer)) else reply
        }
        // Ollama's num_ctx is sized per request, up to its maximum; elsewhere the
        // model's maximum is unknown until a provider refuses a limit past it
        var room: Int? = if (provider.id == LLMProvider.OLLAMA.id) {
            Constants.OLLAMA_MAX_NUM_CTX - answer.inputTokens - Constants.OLLAMA_TEMPLATE_TOKENS
        } else {
            null
        }
        var limit = maxTokens
        var attempt = 0
        var inputTokens = answer.inputTokens
        var outputTokens = answer.outputTokens
        var textLogged = false // a refused limit asks the same attempt again
        while (true) {
            val raised = raisedLimit(answer.outputTokens, limit, room, attempt)
            Log.w(
                TAG,
                "The answer from $model reached its token limit ($limit; ${answer.outputTokens} tokens generated, " +
                    "attempt $attempt); ${if (raised != null) "asking again with $raised" else "not asked again"}." +
                    if (textLogged) "" else " $CUT_ANSWER_QUOTE_HEADING\n${answer.content}"
            )
            if (raised == null) return Result.failure(cutError(model, limit, answer))
            val retried = chatRetryingFailures(
                provider, apiKey, model, systemPrompt, userPrompt, raised, temperature, onUsage, retries = 0
            )
            val e = retried.exceptionOrNull()
            if (e != null) {
                currentCoroutineContext().ensureActive()
                // A refusal is an answer, not a failed request: the desktop raises it too
                if (e is LLMError.RefusedError) return retried
                val maximum = (e as? LLMError.InvalidRequestError)?.details?.let { statedOutputMaximum(it) }
                if (maximum != null && maximum < raised) {
                    Log.w(TAG, "$model allows at most $maximum output tokens; asking within it")
                    room = maximum // caps this retry and every later one
                    textLogged = true
                    continue
                }
                Log.w(TAG, "Asking $model again with $raised failed (${failureName(e)})")
                return Result.failure(cutError(model, limit, answer, retryLimit = raised, retryFailure = e))
            }
            val retry = retried.getOrThrow()
            inputTokens += retry.inputTokens
            outputTokens += retry.outputTokens
            if (!isCut(retry.finishReason)) {
                return Result.success(retry.copy(inputTokens = inputTokens, outputTokens = outputTokens))
            }
            answer = retry
            limit = raised
            attempt++
            textLogged = false
        }
    }

    /**
     * One answer, retried up to [retries] times with exponential backoff for
     * transient failures; a cut answer is returned as it is. [onUsage] is told
     * the reply's tokens, a reply that holds no answer's too: it was paid for.
     */
    private suspend fun chatRetryingFailures(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        systemPrompt: String,
        userPrompt: String,
        maxTokens: Int,
        temperature: Double,
        onUsage: UsageSink,
        retries: Int = Constants.NETWORK_MAX_RETRIES
    ): Result<LLMResult> {
        val reply = try {
            NetworkRetry.withExponentialBackoff(
                maxRetries = retries,
                shouldRetry = { e -> shouldRetryError(e) }
            ) {
                if (provider.usesAnthropicFormat) {
                    chatAnthropic(provider, apiKey, model, systemPrompt, userPrompt, maxTokens)
                } else if (provider.id == LLMProvider.OLLAMA.id) {
                    chatOllama(provider, model, systemPrompt, userPrompt, maxTokens, temperature)
                } else {
                    chatOpenAI(provider, apiKey, model, systemPrompt, userPrompt, maxTokens, temperature)
                }
            }
        } catch (e: LLMError) {
            Result.failure(e)
        } catch (e: Exception) {
            Result.failure(
                LLMError.NetworkError(
                    message = "Network error: ${e.message}",
                    cause = e
                )
            )
        }
        val answer = reply.getOrElse { return reply }
        if (answer.inputTokens == 0 && answer.outputTokens == 0) {
            Log.w(TAG, "The reply from $model stated no token usage; nothing is recorded for it")
        }
        onUsage(answer.inputTokens, answer.outputTokens)
        // Neither is retried: RefusedError and EmptyResponseError are not retryable
        if (isRefused(answer.finishReason)) {
            return Result.failure(LLMError.RefusedError("The model $model declined to answer"))
        }
        return if (answer.holdsAnswer) reply else Result.failure(LLMError.EmptyResponseError())
    }

    /**
     * Convert a medical claim to a structured query.
     *
     * Uses a structured JSON approach for better cross-platform consistency
     * and more reliable query generation. The structured query is then
     * translated to provider-specific syntax by the caller.
     *
     * Mirrors the iOS FactCheckWorkflow.convertClaimToQuery() for cross-platform
     * consistency, including matching maxTokens and temperature (0.1).
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param claim The medical claim to convert
     * @param onUsage Told each answered request's token counts (#818)
     * @return Result containing the StructuredQuery for provider-specific translation;
     *   an answer that cannot be read, or holds no search term, is an [LLMError.ParseError]
     */
    suspend fun convertToStructuredQuery(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        claim: String,
        onUsage: UsageSink = NO_USAGE
    ): Result<StructuredQuery> {
        // Use structured JSON prompt for better local model compatibility
        // Mirrors the iOS approach for cross-platform consistency
        val userPrompt = """
            Convert this research question into a concise PubMed search query.

            Research Question: $claim

            Instructions:
            1. Identify 2-3 key concepts from the question
            2. For each concept, provide 1-2 MeSH terms and 1-2 keywords
            3. Keep it CONCISE - fewer specific terms work better than many broad terms
            4. DO NOT add filters like hasabstract or publication type filters - those will be added automatically

            Output ONLY valid JSON in this exact format:
            {
              "concepts": [
                {"name": "concept1", "mesh_terms": ["MeSH Term"], "keywords": ["keyword"]},
                {"name": "concept2", "mesh_terms": ["MeSH Term"], "keywords": ["keyword"]}
              ]
            }

            Example for "amlodipine improves arterial stiffness":
            {
              "concepts": [
                {"name": "amlodipine", "mesh_terms": ["Amlodipine"], "keywords": ["amlodipine"]},
                {"name": "arterial stiffness", "mesh_terms": ["Vascular Stiffness"], "keywords": ["arterial stiffness", "pulse wave velocity"]}
              ]
            }

            Generate JSON for the research question:
        """.trimIndent()

        return chat(
            provider = provider,
            apiKey = apiKey,
            model = model,
            systemPrompt = "You are a medical librarian expert at converting natural language medical claims into effective PubMed search queries.",
            userPrompt = userPrompt,
            maxTokens = Constants.LLM_QUERY_MAX_TOKENS,
            temperature = 0.1,
            onUsage = onUsage
        ).mapCatching { result ->
            // One with no search term is no query: built, it would be the filters alone
            StructuredQuery.parse(result.content)?.takeUnless { it.isEmpty }
                ?: throw LLMError.ParseError("Failed to parse structured query from LLM response", result.content)
        }
    }

    /**
     * Generate alternative search queries when initial search yields insufficient
     * results, and for each further round the reader asks for.
     *
     * Asks the LLM to generate 2-3 alternative structured queries using different
     * search strategies (synonyms, broader/narrower terms, split compound questions).
     *
     * Mirrors the iOS PromptTemplates.alternativeQueries() for cross-platform consistency.
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param claim The original medical claim/question
     * @param initialQuery The initial query that was tried
     * @param totalResults Total results from the initial search
     * @param relevantCount Number of relevant documents found
     * @param triedQueries Alternative queries earlier rounds already ran, one each:
     *   its concept names joined by " AND ", not the provider query it ran as
     * @param onUsage Told each answered request's token counts (#818)
     * @return The alternative queries; an empty list when the model answered
     *   with no query that can be used, or with nothing, which asking again may
     *   mend; or a failure when the request itself failed, the model declined
     *   to answer ([LLMError.RefusedError], #819) or its answer was still cut
     *   at its limit ([LLMError.TruncatedResponseError], #831)
     */
    suspend fun generateAlternativeQueries(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        claim: String,
        initialQuery: String?,
        totalResults: Int,
        relevantCount: Int,
        triedQueries: List<String> = emptyList(),
        onUsage: UsageSink = NO_USAGE
    ): Result<List<StructuredQuery>> {
        val userPrompt = alternativeQueriesPrompt(claim, initialQuery, totalResults, relevantCount, triedQueries)

        val answer = chat(
            provider = provider,
            apiKey = apiKey,
            model = model,
            systemPrompt = "You are a medical librarian expert at generating alternative search strategies for biomedical literature databases.",
            userPrompt = userPrompt,
            maxTokens = Constants.LLM_ALTERNATIVE_QUERIES_MAX_TOKENS,
            temperature = 0.3,
            onUsage = onUsage
        )
        // An answer with no content reached the model as surely as one that does not parse
        if (answer.exceptionOrNull() is LLMError.EmptyResponseError) {
            return Result.success(emptyList())
        }
        return answer.map { StructuredQuery.parseArray(it.content) }
    }

    /**
     * Score a document's relevance to a claim.
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param claim The medical claim being evaluated
     * @param title Document title
     * @param abstractText Document abstract (may be null)
     * @param correctJson Whether this asks again after an unreadable reply: the
     *   user turn then carries [JSON_CORRECTION_NOTE] (#761)
     * @param onUsage Told each answered request's token counts (#818)
     * @return Result containing score (1-5) and rationale. A reply that holds no
     *   score on the scale is a failure with [LLMError.ParseError], carrying the
     *   whole reply as `rawResponse` (and logged), never a default score: the
     *   scorer retries a failure because it is a `ParseError`, and records the
     *   reply when its retries are spent. A failed call is the provider's error.
     */
    suspend fun scoreDocument(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        claim: String,
        title: String,
        abstractText: String?,
        correctJson: Boolean = false,
        onUsage: UsageSink = NO_USAGE
    ): Result<Pair<Int, String>> {
        val systemPrompt = """
            You are evaluating medical literature for relevance to a specific claim.
            Score the document's relevance on a scale of 1-5:

            1 = Not relevant at all
            2 = Marginally relevant
            3 = Moderately relevant
            4 = Highly relevant
            5 = Directly addresses the claim

            Respond in JSON format:
            {"score": <1-5>, "rationale": "<brief explanation>"}
        """.trimIndent()

        val userPrompt = """
            Claim: $claim

            Document Title: $title
            Abstract: ${abstractText ?: "No abstract available"}
        """.trimIndent().let { if (correctJson) withJsonCorrection(it) else it }

        return chat(
            provider = provider,
            apiKey = apiKey,
            model = model,
            systemPrompt = systemPrompt,
            userPrompt = userPrompt,
            maxTokens = Constants.LLM_SCORING_MAX_TOKENS,
            onUsage = onUsage
        ).map { result ->
            val parsed = ResponseParser.parseScoreResponse(result.content)
            val score = parsed.score
            if (parsed.parseFailed || score == null) {
                // An unreadable reply is never a score: the scorer retries a
                // ParseError and keeps the reply for the error queue
                Log.w(TAG, "${parsed.rationale}: ${result.content}")
                return Result.failure(
                    LLMError.ParseError(message = parsed.rationale, rawResponse = result.content)
                )
            }
            Pair(score, parsed.rationale)
        }
    }

    /**
     * Extract citation passages from a document.
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param claim The medical claim being evaluated
     * @param title Document title
     * @param content One window of the document's content (abstract or full text)
     * @param part Which window this is, from 1
     * @param parts How many windows the content was read in
     * @param onUsage Told each answered request's token counts (#818)
     * @return Result containing list of citation extractions, or a failure with
     *   [LLMError.ParseError] when the reply holds a value JSON does not define (#761)
     */
    suspend fun extractCitations(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        claim: String,
        title: String,
        content: String?,
        part: Int = 1,
        parts: Int = 1,
        onUsage: UsageSink = NO_USAGE
    ): Result<List<CitationExtraction>> {
        val systemPrompt = """
            You are extracting key passages from medical literature that are relevant to a claim.
            Identify the most important passages that support or refute the claim.

            Respond in JSON format:
            {"citations": [{"passage": "<exact quote or paraphrase>", "relevance": "<why this is relevant>"}]}

            Extract 1-3 citations maximum.
        """.trimIndent()

        val userPrompt = """
            Claim: $claim

            Document Title: $title
            Content${if (parts > 1) " (part $part of $parts)" else ""}: ${content ?: "No content available"}
        """.trimIndent()

        return chat(
            provider = provider,
            apiKey = apiKey,
            model = model,
            systemPrompt = systemPrompt,
            userPrompt = userPrompt,
            maxTokens = Constants.LLM_CITATION_MAX_TOKENS,
            onUsage = onUsage
        ).map { result ->
            val citations = ResponseParser.parseCitationResponse(result.content)
                ?: run {
                    // Unreadable, never "no passages" (#761): the document is
                    // recorded as failed, as on the desktop
                    Log.w(TAG, "Refused a value JSON does not define in: ${result.content}")
                    return Result.failure(
                        LLMError.ParseError(
                            message = "parse: the reply holds a value JSON does not define",
                            rawResponse = result.content
                        )
                    )
                }
            citations.map { parsed ->
                CitationExtraction(
                    passage = parsed.passage,
                    relevance = parsed.relevance
                )
            }
        }
    }

    /**
     * Generate an evidence report.
     *
     * @param provider The LLM provider configuration
     * @param apiKey The API key for authentication
     * @param model The model ID to use
     * @param claim The medical claim being evaluated
     * @param citations List of document citations to synthesize
     * @param onUsage Told each answered request's token counts (#818)
     * @return Result containing report generation result
     */
    suspend fun generateReport(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        claim: String,
        citations: List<DocumentCitation>,
        onUsage: UsageSink = NO_USAGE
    ): Result<ReportGeneration> {
        val systemPrompt = """
            You are a medical evidence synthesizer creating a fact-check report.
            Based on the provided citations, determine a verdict and write a clear report.

            EVIDENCE WEIGHING PRINCIPLES:
            When synthesizing evidence, consider both supporting AND refuting findings. Evidence quality hierarchy:
            1. Systematic reviews and meta-analyses (strongest)
            2. Randomized controlled trials (RCTs)
            3. Cohort studies (prospective stronger than retrospective)
            4. Case-control studies
            5. Case series and case reports (weakest)

            Verdicts:
            - SUPPORTED: Strong evidence supports the claim
            - LIKELY_SUPPORTED: Evidence tends to support the claim
            - UNCLEAR: Evidence is mixed or insufficient
            - LIKELY_REFUTED: Evidence tends to refute the claim
            - REFUTED: Strong evidence refutes the claim

            CRITICAL - Citation format:
            Use this EXACT format for all inline citations: [Author, Year](doc:ID)
            Example: [Smith et al., 2021](doc:pmid-12345678)
            The ID must be copied EXACTLY from the "ID:" field provided for each citation.
            Do NOT invent or modify IDs - use only the IDs provided.

            IMPORTANT: Use proper markdown with:
            - ## Headers for sections
            - **Bold** for emphasis
            - Bullet points with -

            Respond in JSON format:
            {
                "verdict": "<SUPPORTED|LIKELY_SUPPORTED|UNCLEAR|LIKELY_REFUTED|REFUTED>",
                "summary": "<2-3 sentence summary>",
                "report": "<full markdown report with inline citations using [Author, Year](doc:ID) format>"
            }
        """.trimIndent()

        val citationsText = citations.mapIndexed { index, citation ->
            val authorCitation = citation.formattedAuthorCitation()
            val yearStr = citation.year?.toString() ?: "n.d."
            val docId = citation.pmid?.let { "pmid-$it" } ?: citation.documentId ?: "doc-${index + 1}"
            """
            [${index + 1}] ID: $docId
            Authors: $authorCitation ($yearStr)
            Title: ${citation.title}
            Passage: "${citation.passage}"
            """.trimIndent()
        }.joinToString("\n\n")

        val userPrompt = """
            Claim: $claim

            Evidence:
            $citationsText
        """.trimIndent()

        return chat(
            provider = provider,
            apiKey = apiKey,
            model = model,
            systemPrompt = systemPrompt,
            userPrompt = userPrompt,
            maxTokens = Constants.LLM_REPORT_MAX_TOKENS,
            onUsage = onUsage
        ).map { result ->
            val parsed = ResponseParser.parseReportResponse(result.content)
            ReportGeneration(
                verdict = parsed.verdict,
                summary = parsed.summary,
                report = parsed.report
            )
        }
    }

    // ==================== Private Implementation ====================

    /**
     * Send a chat request using OpenAI-compatible API format.
     */
    private suspend fun chatOpenAI(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        systemPrompt: String,
        userPrompt: String,
        maxTokens: Int,
        temperature: Double
    ): Result<LLMResult> {
        val url = provider.chatCompletionsUrl
        val authorization = "Bearer $apiKey"

        val request = OpenAIChatRequest(
            model = model,
            messages = listOf(
                OpenAIChatMessage(role = "system", content = systemPrompt),
                OpenAIChatMessage(role = "user", content = userPrompt)
            ),
            // OpenAI's own models take only max_completion_tokens; the others max_tokens (#831)
            maxTokens = maxTokens.takeUnless { provider.id == LLMProvider.OPENAI.id },
            maxCompletionTokens = maxTokens.takeIf { provider.id == LLMProvider.OPENAI.id },
            temperature = temperature,
            thinking = thinkingConfigFor(provider)
        )

        val response = openAIApi.chatCompletion(url, authorization, request, LLMOutputLimit(maxTokens))
        return handleOpenAIResponse(response)
    }

    /**
     * Send a chat request to Ollama's native `/api/chat` (#760).
     *
     * The OpenAI-compatible `/v1` endpoint takes no `num_ctx`, so a long prompt was
     * cut to the server's default context without a word. Here the context is sized
     * to hold the request ([OllamaContext.numCtx]), and `truncate`/`shift` are off,
     * so a prompt that still does not fit is a 400 naming both sizes.
     */
    private suspend fun chatOllama(
        provider: LLMProvider,
        model: String,
        systemPrompt: String,
        userPrompt: String,
        maxTokens: Int,
        temperature: Double
    ): Result<LLMResult> {
        val request = OllamaChatRequest(
            model = model,
            messages = listOf(
                OpenAIChatMessage(role = "system", content = systemPrompt),
                OpenAIChatMessage(role = "user", content = userPrompt)
            ),
            options = OllamaOptions(
                temperature = temperature,
                numPredict = maxTokens,
                numCtx = OllamaContext.numCtx(listOf(systemPrompt, userPrompt), maxTokens)
            ),
            stream = false,
            truncate = false,
            shift = false
        )

        val response = ollamaApi.chat("${OllamaContext.nativeRoot(provider.baseUrl)}/api/chat", request, LLMOutputLimit(maxTokens))
        if (response.isSuccessful) {
            val body = response.body() ?: throw LLMError.EmptyResponseError()
            return Result.success(LLMResult.fromOllama(body))
        }
        val errorBody = response.errorBody()?.string()
        val reason = errorBody?.let { ollamaError(it) } ?: response.message()
        throw LLMError.fromHttpError(response.code(), reason, errorBody)
    }

    companion object {
        /** Log tag for this service. */
        private const val TAG = "LLMService"

        /**
         * Whether a finish reason says the answer stopped at its token limit:
         * `length` (chat completions, Ollama's `done_reason`) or `max_tokens`
         * (Anthropic's native name).
         */
        internal fun isCut(finishReason: String?): Boolean =
            finishReason == "length" || finishReason == "max_tokens"

        /**
         * Whether a finish reason says the model declined to answer (#819):
         * `refusal` (Anthropic's native name) or `content_filter` (chat completions).
         */
        internal fun isRefused(finishReason: String?): Boolean =
            finishReason == "refusal" || finishReason == "content_filter"

        /**
         * The limit to ask a cut answer again with, or null not to ask again (#822,
         * #831), by the desktop's `cut_answers.raised_limit` rule. An answer that
         * stopped short of its limit ran out of context window, which a larger limit
         * does not change; a reply that states no token count cannot show it reached
         * its limit.
         *
         * @param outputTokens The tokens the cut answer generated, thinking included
         * @param maxTokens The limit it was asked with
         * @param room The most the model can produce here: what Ollama's largest
         *   `num_ctx` leaves after the prompt, or the maximum a provider's refusal
         *   stated; null when unknown
         * @param attempt The cut answer's attempt, 0 for the first answer
         * @return Twice the limit, capped by [room]; null when the answer stopped
         *   short of its limit, the [Constants.LLM_CUT_ANSWER_MAX_RETRIES] retries
         *   are spent or no larger limit is allowed
         */
        internal fun raisedLimit(outputTokens: Int, maxTokens: Int, room: Int?, attempt: Int = 0): Int? {
            if (maxTokens <= 0 || outputTokens < maxTokens || attempt >= Constants.LLM_CUT_ANSWER_MAX_RETRIES) return null
            val doubled = maxTokens * Constants.LLM_CUT_ANSWER_RETRY_FACTOR
            val raised = room?.let { minOf(doubled, it) } ?: doubled
            return raised.takeIf { it > maxTokens }
        }

        /** What precedes a cut answer's text, in its error and its log line (the desktop's `CUT_ANSWER_QUOTE_HEADING`). */
        private const val CUT_ANSWER_QUOTE_HEADING = "The answer as cut:"

        /**
         * The error for an answer still cut at its token limit, quoting it (#831),
         * byte-identical with the desktop's `_cut_error` and iOS.
         *
         * @param model The model that answered
         * @param maxTokens The limit the answer reached, 0 when unknown
         * @param answer The cut answer
         * @param retryLimit The limit a failed retry asked with
         * @param retryFailure Why that retry failed, or null when the cut is final;
         *   it leads the message, as it is why the step failed (#849)
         * @return The error, carrying the cut answer as its `content`
         */
        internal fun cutError(
            model: String,
            maxTokens: Int,
            answer: LLMResult,
            retryLimit: Int = 0,
            retryFailure: Throwable? = null
        ): LLMError.TruncatedResponseError {
            val limit = if (maxTokens > 0) "$maxTokens tokens" else "${answer.outputTokens} tokens generated"
            val head = if (retryFailure != null) {
                "Asking $model again with $retryLimit tokens failed (${failureName(retryFailure)}) " +
                    "after its answer reached its token limit ($limit) and was incomplete"
            } else {
                "The answer from $model reached its token limit ($limit) and is incomplete"
            }
            return LLMError.TruncatedResponseError(
                message = "$head. $CUT_ANSWER_QUOTE_HEADING\n\n${answer.content}",
                maxTokens = maxTokens,
                outputTokens = answer.outputTokens,
                content = answer.content,
                retryFailure = retryFailure
            )
        }

        /**
         * How a provider's 400 states the model's maximum output, probed 2026-11-26
         * (#831): Anthropic (native and OpenAI-compatible), OpenAI, DeepSeek.
         */
        private val OUTPUT_MAXIMUM_PATTERNS = listOf(
            Regex("""max_tokens: \d+ > (\d+), which is the maximum allowed number of output tokens"""),
            Regex("""supports at most (\d+) completion tokens"""),
            Regex("""valid range of max_tokens is \[1, (\d+)\]""")
        )

        /**
         * The model's maximum output a refused request's message states (#831).
         *
         * @param message The 400's error body or message
         * @return The maximum, or null when the message states none
         */
        internal fun statedOutputMaximum(message: String): Int? =
            OUTPUT_MAXIMUM_PATTERNS.firstNotNullOfOrNull { it.find(message)?.groupValues?.get(1)?.toIntOrNull() }

        /**
         * A failed retry, named in our own words: its status code or its type,
         * never a provider's body text, where a credential may hide (#831).
         *
         * @param error The retry's failure
         * @return E.g. `HTTP 503` or `SocketTimeoutException`
         */
        internal fun failureName(error: Throwable): String = when (error) {
            is LLMError.AuthenticationError -> "HTTP ${error.statusCode}"
            is LLMError.InvalidRequestError -> "HTTP ${error.statusCode}"
            is LLMError.ServerError -> "HTTP ${error.statusCode}"
            is LLMError.RateLimitError -> "HTTP 429"
            is LLMError.UnknownError -> error.statusCode?.let { "HTTP $it" } ?: "UnknownError"
            is LLMError.NetworkError -> error.cause?.javaClass?.simpleName ?: "NetworkError"
            else -> error.javaClass.simpleName
        }

        /**
         * How many times the base read timeout a request with [maxTokens] gets
         * (#831): one per [Constants.LLM_TIMEOUT_BASE_TOKENS], rounded up, at least one.
         *
         * @param maxTokens The request's output limit
         * @return The multiplier
         */
        fun timeoutScale(maxTokens: Int): Int =
            maxOf(1, (maxTokens + Constants.LLM_TIMEOUT_BASE_TOKENS - 1) / Constants.LLM_TIMEOUT_BASE_TOKENS)

        /**
         * What a retry after an unreadable reply adds to its request (#761),
         * byte-identical with bmlib's `JSON_CORRECTION_NOTE`
         * (`doc/cross_platform/llm_parity/json_correction.json`).
         */
        const val JSON_CORRECTION_NOTE =
            "Your previous reply could not be read as JSON. Reply again with the JSON " +
                "alone: nothing before or after it, and null, never NaN or Infinity, for a " +
                "number you cannot give."

        /**
         * A user turn with [JSON_CORRECTION_NOTE] after a blank line, so a retry
         * never re-sends the identical request; the unreadable reply is not sent back.
         *
         * @param userPrompt The request's user turn
         * @return The turn to send instead
         */
        fun withJsonCorrection(userPrompt: String): String = "$userPrompt\n\n$JSON_CORRECTION_NOTE"

        /**
         * The prompt asking for alternative structured queries.
         *
         * Mirrors the iOS `PromptTemplates.alternativeQueries()`: a later round is
         * told which alternative queries already ran, so it asks for different
         * ones; the first round's prompt names none.
         *
         * @param claim The original medical claim/question
         * @param initialQuery The initial query that was tried
         * @param totalResults Total results from the initial search
         * @param relevantCount Number of relevant documents found
         * @param triedQueries Alternative queries earlier rounds already ran, one line each
         * @return The prompt
         */
        internal fun alternativeQueriesPrompt(
            claim: String,
            initialQuery: String?,
            totalResults: Int,
            relevantCount: Int,
            triedQueries: List<String>
        ): String {
            val context = """
                The following medical question did not return enough relevant results with the initial search.

                Question: $claim
                Initial query: ${initialQuery ?: "N/A"}
                Results found: $totalResults
                Relevant documents: $relevantCount
            """.trimIndent()
            val tried = if (triedQueries.isEmpty()) {
                ""
            } else {
                "\nThese alternative queries were already run. Do not repeat them; take different approaches " +
                    "(broader terms, related conditions, mechanisms or outcomes):\n" +
                    triedQueries.joinToString("\n") { "- $it" } + "\n"
            }
            val request = """
                Generate 2-3 alternative search strategies as structured queries. Consider:
                1. If comparing two treatments/medications, search for each one separately
                2. Use different synonyms or related terms
                3. Break compound questions into simpler components
                4. Try broader or narrower search terms
                5. Focus on key outcomes or mechanisms

                Return a JSON array of structured query objects. Each object should have:
                - "concepts": an array of concepts, each with "name", "mesh_terms", and "keywords"

                Example response:
                [
                  {
                    "concepts": [
                      {"name": "treatment A", "mesh_terms": ["MeSH Term A"], "keywords": ["keyword A"]},
                      {"name": "condition", "mesh_terms": ["Condition MeSH"], "keywords": ["condition"]}
                    ]
                  },
                  {
                    "concepts": [
                      {"name": "treatment B", "mesh_terms": ["MeSH Term B"], "keywords": ["keyword B"]},
                      {"name": "condition", "mesh_terms": ["Condition MeSH"], "keywords": ["condition"]}
                    ]
                  }
                ]

                Generate alternative structured queries for the medical question:
            """.trimIndent()
            return "$context\n$tried\n$request"
        }

        /**
         * Chain-of-thought setting to send for a provider, if it has one.
         *
         * DeepSeek V4 enables thinking mode by default: it spends output tokens on
         * reasoning and silently ignores temperature, which this app relies on for
         * repeatable scoring. Opt out explicitly. Other providers do not understand the
         * field and may reject it, so they are sent nothing.
         *
         * Pure and static so the provider-to-setting decision can be tested without
         * standing up the whole service.
         *
         * @param provider The provider the request is going to
         * @return The setting to send, or null to omit the field
         */
        internal fun thinkingConfigFor(provider: LLMProvider): ThinkingConfig? {
            return if (provider.id == LLMProvider.DEEPSEEK.id) ThinkingConfig.DISABLED else null
        }

        /**
         * What an Ollama error body says, e.g. "request (3022 tokens) exceeds the
         * available context size (1024 tokens), try increasing it".
         *
         * @param body The error reply's body
         * @return Its `error` text, or null when the body is not Ollama's error shape
         */
        internal fun ollamaError(body: String): String? =
            try {
                errorJson.decodeFromString<OllamaErrorResponse>(body).error?.takeIf { it.isNotBlank() }
            } catch (e: SerializationException) {
                null
            } catch (e: IllegalArgumentException) {
                null
            }

        /** Lenient reader for provider error bodies. */
        private val errorJson = Json { ignoreUnknownKeys = true }
    }

    /**
     * Send a chat request using Anthropic API format, with no temperature (#758).
     */
    private suspend fun chatAnthropic(
        provider: LLMProvider,
        apiKey: String,
        model: String,
        systemPrompt: String,
        userPrompt: String,
        maxTokens: Int
    ): Result<LLMResult> {
        val url = provider.chatCompletionsUrl

        val request = AnthropicMessagesRequest(
            model = model,
            maxTokens = maxTokens,
            system = systemPrompt,
            messages = listOf(
                AnthropicMessage(role = "user", content = userPrompt)
            )
        )

        val response = anthropicApi.createMessage(
            url = url,
            apiKey = apiKey,
            anthropicVersion = AnthropicApi.API_VERSION,
            request = request,
            limit = LLMOutputLimit(maxTokens)
        )
        return handleAnthropicResponse(response)
    }

    /**
     * Handle OpenAI API response.
     */
    private fun handleOpenAIResponse(response: Response<OpenAIChatResponse>): Result<LLMResult> {
        if (response.isSuccessful) {
            val body = response.body()
            if (body != null) return Result.success(LLMResult.fromOpenAI(body))
            throw LLMError.EmptyResponseError()
        } else {
            val errorBody = response.errorBody()?.string()
            throw LLMError.fromHttpError(response.code(), response.message(), errorBody)
        }
    }

    /**
     * Handle Anthropic API response.
     */
    private fun handleAnthropicResponse(response: Response<AnthropicMessagesResponse>): Result<LLMResult> {
        if (response.isSuccessful) {
            val body = response.body()
            if (body != null) return Result.success(LLMResult.fromAnthropic(body))
            throw LLMError.EmptyResponseError()
        } else {
            val errorBody = response.errorBody()?.string()
            throw LLMError.fromHttpError(response.code(), response.message(), errorBody)
        }
    }

    /**
     * Determine if an error should trigger a retry.
     */
    private fun shouldRetryError(e: Exception): Boolean {
        return when (e) {
            is LLMError -> LLMError.isRetryable(e)
            else -> NetworkRetry.isRetryableException(e)
        }
    }

    // ==================== Helper Data Classes ====================

    /**
     * Citation extraction result.
     */
    data class CitationExtraction(
        val passage: String,
        val relevance: String
    )

    /**
     * Document citation for report generation.
     */
    data class DocumentCitation(
        val title: String,
        val passage: String,
        val pmid: String? = null,
        val authors: List<String> = emptyList(),
        val year: Int? = null,
        val documentId: String? = null
    ) {
        /**
         * Get formatted author citation text.
         *
         * Returns "Smith et al." for multiple authors or "Smith" for single author.
         */
        fun formattedAuthorCitation(): String {
            if (authors.isEmpty()) return "Unknown"
            val firstAuthor = authors.first().split(" ").firstOrNull() ?: authors.first()
            return if (authors.size > 1) "$firstAuthor et al." else firstAuthor
        }
    }

    /**
     * Report generation result.
     */
    data class ReportGeneration(
        val verdict: String,
        val summary: String,
        val report: String
    )
}
