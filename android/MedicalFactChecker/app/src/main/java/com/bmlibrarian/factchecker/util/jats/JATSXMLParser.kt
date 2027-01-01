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

package com.bmlibrarian.factchecker.util.jats

import android.util.Log
import com.bmlibrarian.factchecker.util.Constants
import com.bmlibrarian.factchecker.util.escapeHtml
import com.bmlibrarian.factchecker.util.isSafeUrl
import org.xmlpull.v1.XmlPullParser
import org.xmlpull.v1.XmlPullParserFactory
import java.io.ByteArrayInputStream
import java.io.InputStreamReader

/**
 * Parser for converting JATS (Journal Article Tag Suite) XML to markdown and HTML.
 *
 * JATS is the standard XML format used by Europe PMC and many other
 * biomedical literature databases. This parser handles:
 * - Article metadata (title, authors, journal, dates)
 * - Abstract with labeled sections
 * - Full article body with nested sections
 * - Figures and tables (with captions)
 * - References and citations
 * - Inline formatting (bold, italic, subscript, superscript)
 * - Lists (ordered and unordered)
 *
 * Usage:
 * ```kotlin
 * val parser = JATSXMLParser(xmlData)
 * val markdown = parser.parseToMarkdown()
 * // or
 * val html = parser.parseToHTML()
 * ```
 *
 * @param xmlData Raw JATS XML data as ByteArray.
 * @param knownPmcId Optional PMC ID if known from external source (e.g., search results).
 *                   Used for building figure URLs when the XML doesn't contain the PMC ID.
 */
class JATSXMLParser(
    private val xmlData: ByteArray,
    knownPmcId: String? = null
) {
    companion object {
        private const val TAG = "JATSXMLParser"

        /** Elements that accumulate their own text content. */
        private val TEXT_ACCUMULATING_ELEMENTS = setOf(
            "p", "title", "article-title", "abstract", "sec",
            "surname", "given-names", "journal-title", "volume", "issue",
            "fpage", "lpage", "year", "article-id", "label",
            "mixed-citation", "element-citation", "caption",
            "bold", "b", "italic", "i", "sub", "sup", "monospace", "code",
            "xref", "ext-link", "uri", "email", "named-content",
            "list-item", "def", "term", "kwd", "alt-title",
            "inline-formula", "disp-formula", "tex-math",
            "source", "person-group", "pub-id", "collab"
        )

        /** Inline elements that should merge text with parent. */
        private val INLINE_ELEMENTS = setOf(
            "bold", "b", "italic", "i", "sub", "sup", "monospace", "code",
            "xref", "ext-link", "uri", "email", "named-content",
            "inline-formula"
        )

        private val FIGURE_EXTENSIONS = listOf(".jpg", ".gif", ".png")
    }

    // MARK: - Parsed Content

    private var title = ""
    private val authors = mutableListOf<JATSAuthorInfo>()
    private var journal = ""
    private var volume = ""
    private var issue = ""
    private var pages = ""
    private var year = ""
    private var doi = ""
    private var pmcId = knownPmcId?.let { if (it.startsWith("PMC")) it else "PMC$it" } ?: ""
    private var pmid = ""
    private val abstractSections = mutableListOf<JATSAbstractSection>()
    private val bodySections = mutableListOf<JATSBodySection>()
    private val figures = mutableListOf<JATSFigureInfo>()
    private val tables = mutableListOf<JATSTableInfo>()
    private val references = mutableListOf<JATSReferenceInfo>()

    // MARK: - Parsing State

    private val elementStack = mutableListOf<String>()
    private val textStack = mutableListOf("")

    // Article metadata state
    private var inFront = false
    private var inArticleMeta = false

    /**
     * The `content-type` of each open `<contrib-group>`, innermost last; an empty
     * string where a group declares none. A stack, not one value, because a group
     * may nest directly in another group, and the innermost *declared* role
     * decides: an undeclared group inside an editor group stays editors. (A
     * collaboration's roster also nests a group, but its members are never
     * authors — see [isAuthorContrib].)
     */
    private val contribGroupTypes = mutableListOf<String>()
    private var inContrib = false
    private var inAff = false

    // Abstract state
    private var inAbstract = false
    private var currentAbstractTitle = ""
    private val currentAbstractText = mutableListOf<String>()

    // Body and back matter state
    private var inBody = false
    private var inBack = false
    private val sectionStack = mutableListOf<SectionBuilder>()

    /** How many paragraphs with text the article's `<body>` gave the rendering. */
    private var bodyParagraphCount = 0

    // Figure/Table state
    private var inFigure = false
    private var inTableWrap = false
    private var currentFigure: FigureBuilder? = null
    private var currentTable: TableBuilder? = null

    // Reference state
    private var inRefList = false
    private var inRef = false
    private var inRefCitation = false

    /**
     * How many `<mixed-citation>` elements are open inside a `<ref>`.
     *
     * A `<mixed-citation>` is the reference as deposited, with whatever
     * characters the depositor put between its tagged parts, so every
     * descendant's text is also the citation's (#398; bmlib's #146). It is an
     * *ancestor* test because mixed content is inherited: a `<surname>` sits
     * inside `<name>` inside `<person-group>`. `<element-citation>` is
     * deliberately not counted: it deposits no string (see
     * [JATSReferenceInfo.citationIsDeposit]).
     */
    private var mixedCitationDepth = 0
    private var inRefPersonGroup = false
    private var currentReference: ReferenceBuilder? = null

    // Article ID tracking
    private var currentArticleIdType: String? = null

    // Author state
    private var currentAuthor: AuthorBuilder? = null

    // Cross-reference state
    private var currentXrefType: String? = null
    private var currentXrefRid: String? = null

    // MARK: - Text Stack Helpers

    private val currentText: String
        get() = textStack.lastOrNull() ?: ""

    private fun appendText(text: String) {
        if (textStack.isNotEmpty()) {
            textStack[textStack.lastIndex] = textStack.last() + text
        }
    }

    private fun pushTextBuffer() {
        textStack.add("")
    }

    private fun popTextBuffer(mergeWithParent: Boolean = false): String {
        if (textStack.size <= 1) {
            val text = textStack.firstOrNull() ?: ""
            if (textStack.isNotEmpty()) {
                textStack[0] = ""
            }
            return text
        }

        val text = textStack.removeAt(textStack.lastIndex)
        if (mergeWithParent && text.isNotEmpty() && textStack.isNotEmpty()) {
            textStack[textStack.lastIndex] = textStack.last() + text
        }
        return text
    }

    // MARK: - Public API

    /**
     * Whether the parse rendered any of the article's body: a paragraph with
     * text inside a `<sec>` of its `<body>`.
     *
     * Not the same question as whether it produced content: a body-less deposit
     * has a title and an abstract, renders, and reads like an article. Europe
     * PMC serves those for records deposited abstract-only, and the chain holds
     * one back so that a PDF of the article can still win (the contract's
     * "Abstract Holdback"). Counted by paragraph, as Swift's `producedBody` is,
     * so back matter alone does not count. Unlike Swift's, a body of bare `<p>`
     * with no `<sec>` counts as none, because this parser does not render those
     * paragraphs yet (#384): such an article is held back as abstract-only,
     * which is what its rendering holds. Read after [parseToMarkdown] or
     * [parseToHTML].
     */
    val producedBody: Boolean
        get() = bodyParagraphCount > 0

    /**
     * Parse the XML and return markdown-formatted content.
     *
     * @return Markdown string representation of the article.
     * @throws JATSParseError if parsing fails.
     */
    @Throws(JATSParseError::class)
    fun parseToMarkdown(): String {
        parse()
        val markdown = buildMarkdown()
        if (markdown.isBlank()) {
            throw JATSParseError.NoContent
        }
        return markdown
    }

    /**
     * Parse the XML and return HTML-formatted content.
     *
     * HTML output provides better table rendering and semantic structure
     * compared to markdown.
     *
     * @return HTML string representation of the article (body content only, no wrapper).
     * @throws JATSParseError if parsing fails.
     */
    @Throws(JATSParseError::class)
    fun parseToHTML(): String {
        parse()
        val html = buildHTML()
        if (html.isBlank()) {
            throw JATSParseError.NoContent
        }
        return html
    }

    /**
     * Is this `<contrib>` one of the article's authors (bmlib#111)?
     *
     * Only the article's own `<article-meta>` names its authors: a contributor in
     * `<journal-meta>` (the journal's editors), in a `<sub-article>` or
     * `<response>` (PLOS lists a decision letter's academic editor with
     * `contrib-type="author"`), or in a collaboration's member roster is never
     * one, whatever its own role says. These scope checks run first.
     *
     * Then a contributor's own non-empty `contrib-type` decides alone. Otherwise
     * the innermost enclosing `<contrib-group>` that declares a non-empty
     * `content-type` decides; where none does, the contributor is an author. An
     * empty attribute declares nothing, and the comparison folds case. A bare
     * contributor is inferred an author only within a `<contrib-group>` that is a
     * direct child of `<article-meta>` (bmlib#266): the outermost open group's
     * parent must be `article-meta`, so a group under `<supplement>` or
     * `<sec-meta>` infers nothing, while groups nested inside the article's own
     * group still follow the innermost declared role.
     */
    private fun isAuthorContrib(contribType: String?): Boolean {
        if (!inArticleMeta || "collab" in elementStack) return false
        if ("sub-article" in elementStack || "response" in elementStack) return false
        val own = contribType?.trim().orEmpty()
        if (own.isNotEmpty()) return own.equals("author", ignoreCase = true)
        val outermostGroup = elementStack.indexOf("contrib-group")
        if (outermostGroup < 1 || elementStack[outermostGroup - 1] != "article-meta") return false
        val declared = contribGroupTypes.lastOrNull { it.isNotEmpty() }
        return declared == null || declared.equals("author", ignoreCase = true)
    }

    /**
     * Parse the XML and return the structured article data.
     *
     * @return JATSArticle containing all parsed data.
     * @throws JATSParseError if parsing fails.
     */
    @Throws(JATSParseError::class)
    fun parseToArticle(): JATSArticle {
        parse()
        return JATSArticle(
            title = title,
            authors = authors.toList(),
            journal = journal,
            volume = volume,
            issue = issue,
            pages = pages,
            year = year,
            doi = doi,
            pmcId = pmcId,
            pmid = pmid,
            abstractSections = abstractSections.toList(),
            bodySections = bodySections.toList(),
            figures = figures.toList(),
            tables = tables.toList(),
            references = references.toList()
        )
    }

    // MARK: - XML Parsing

    @Throws(JATSParseError::class)
    private fun parse() {
        try {
            val factory = XmlPullParserFactory.newInstance()
            factory.isNamespaceAware = false
            val parser = factory.newPullParser()
            parser.setInput(InputStreamReader(ByteArrayInputStream(xmlData), Charsets.UTF_8))

            var eventType = parser.eventType
            while (eventType != XmlPullParser.END_DOCUMENT) {
                when (eventType) {
                    XmlPullParser.START_TAG -> handleStartElement(parser)
                    XmlPullParser.TEXT -> handleCharacters(parser.text ?: "")
                    XmlPullParser.END_TAG -> handleEndElement(parser.name)
                }
                eventType = parser.next()
            }
        } catch (e: JATSParseError) {
            throw e
        } catch (e: Exception) {
            Log.e(TAG, "JATS XML parse error: ${e.message}")
            throw JATSParseError.ParsingFailed(e.message ?: "Unknown parsing error")
        }
    }

    private fun handleStartElement(parser: XmlPullParser) {
        val elementName = parser.name
        elementStack.add(elementName)

        if (elementName in TEXT_ACCUMULATING_ELEMENTS) {
            pushTextBuffer()
        }
        partCellText(elementName)

        when (elementName) {
            // Document structure
            "front" -> inFront = true
            "article-meta" -> inArticleMeta = true
            "contrib-group" -> {
                contribGroupTypes.add(parser.getAttributeValue(null, "content-type")?.trim().orEmpty())
            }
            "contrib" -> {
                if (isAuthorContrib(parser.getAttributeValue(null, "contrib-type"))) {
                    inContrib = true
                    currentAuthor = AuthorBuilder()
                }
            }
            "aff" -> inAff = true
            "abstract" -> {
                inAbstract = true
                currentAbstractTitle = ""
                currentAbstractText.clear()
            }
            "body" -> inBody = true
            "back" -> inBack = true
            "sec" -> sectionStack.add(SectionBuilder())
            "fig" -> {
                inFigure = true
                currentFigure = FigureBuilder().apply {
                    id = parser.getAttributeValue(null, "id") ?: ""
                }
            }
            "graphic" -> {
                if (inFigure) {
                    val href = parser.getAttributeValue(null, "xlink:href")
                        ?: parser.getAttributeValue(null, "href")
                        ?: parser.getAttributeValue(null, "xlink-href")
                    if (href != null) {
                        currentFigure?.graphicHref = href
                    }
                }
            }
            "table-wrap" -> {
                inTableWrap = true
                currentTable = TableBuilder().apply {
                    id = parser.getAttributeValue(null, "id") ?: ""
                }
            }
            "table" -> {
                // A table inside a cell is not one of the <table-wrap>'s own,
                // and its rows join the table around it.
                val nearest = elementStack.dropLast(1).lastOrNull { it == "table" || it == "table-wrap" }
                if (nearest == "table-wrap") currentTable?.startPanel()
            }
            "thead" -> currentTable?.startHeader()
            "tbody" -> currentTable?.startBody()
            "tr" -> currentTable?.startRow()
            "th" -> {
                val colspan = columnSpan(parser.getAttributeValue(null, "colspan"))
                currentTable?.startCell(isHeader = true, colspan = colspan)
            }
            "td" -> {
                val colspan = columnSpan(parser.getAttributeValue(null, "colspan"))
                currentTable?.startCell(isHeader = false, colspan = colspan)
            }
            "list" -> {
                if (inTableWrap) {
                    val listType = parser.getAttributeValue(null, "list-type") ?: ""
                    currentTable?.startList(ordered = listType.startsWith("order"))
                }
            }
            "list-item" -> currentTable?.startListItem()
            "ref-list" -> inRefList = true
            "ref" -> {
                inRef = true
                currentReference = ReferenceBuilder().apply {
                    id = parser.getAttributeValue(null, "id") ?: ""
                }
            }
            "mixed-citation", "element-citation" -> {
                if (inRef) {
                    inRefCitation = true
                    if (elementName == "mixed-citation") mixedCitationDepth++
                }
            }
            "person-group" -> {
                if (inRefCitation) inRefPersonGroup = true
            }
            "article-id" -> {
                currentArticleIdType = parser.getAttributeValue(null, "pub-id-type")
            }
            "xref" -> {
                currentXrefType = parser.getAttributeValue(null, "ref-type")
                currentXrefRid = parser.getAttributeValue(null, "rid")
            }
            "break" -> {
                // White space between the words beside it (#855). The buffer
                // decides at once, a cell when its table ends.
                if (JATSLineBreaks.isWhiteSpace(currentText)) appendText(" ")
                currentTable?.breakCellLine()
            }
        }
    }

    /**
     * Read a cell's `colspan`, which JATS lets a deposit set to any string.
     *
     * @param raw The attribute's value, or null where there is none
     * @return The span, or 1 for a value that is no number or is above
     *   [Constants.JATS_MAX_COLUMN_SPAN]
     */
    private fun columnSpan(raw: String?): Int {
        if (raw.isNullOrEmpty()) return 1
        val span = raw.toIntOrNull()
        if (span != null && span <= Constants.JATS_MAX_COLUMN_SPAN) return span
        Log.w(TAG, "JATS table cell with an unusable colspan; later cells in its row may stand one column off")
        return 1
    }

    /**
     * Part the open cell's text where a line of its own starts or ends, so
     * `<p>64 (8.5)</p><p>67 (9.6)</p>` is not read as one number (bmlib#877).
     *
     * @param elementName The element now opening or closing
     */
    private fun partCellText(elementName: String) {
        if (elementName in JATSLineBreaks.CELL_LINE_ELEMENTS) {
            // A word may be broken over two paragraphs; a list's `-` is a bullet.
            currentTable?.partCellText(if (elementName == "p") JATSLineBreaks.MARK else ' ')
        }
    }

    private fun handleCharacters(text: String) {
        appendText(text)
        if (inTableWrap) {
            currentTable?.appendCellText(text)
        }
    }

    private fun handleEndElement(elementName: String) {
        // Pop text buffer if this was a text-accumulating element
        val elementText: String
        if (elementName in TEXT_ACCUMULATING_ELEMENTS) {
            val isInlineElement = elementName in INLINE_ELEMENTS
            val isFigureOrTableXref = elementName == "xref" &&
                    (currentXrefType in listOf("fig", "figure", "table", "table-wrap"))
            // `<tex-math>` stays out: its buffer is a whole LaTeX document,
            // dropped everywhere else, and its MathML sibling already carries
            // the expression (bmlib's #147).
            val isInsideMixedCitation = mixedCitationDepth > 0 &&
                elementName != "mixed-citation" && elementName != "tex-math"
            elementText = popTextBuffer(
                mergeWithParent = (isInlineElement || isInsideMixedCitation) && !isFigureOrTableXref
            )
        } else {
            elementText = currentText
        }

        val text = elementText.trim()
        val normalizedText = normalizeWhitespace(elementText)

        elementStack.removeLastOrNull()
        partCellText(elementName)

        when (elementName) {
            // Document structure
            "front" -> inFront = false
            "article-meta" -> inArticleMeta = false
            "contrib-group" -> contribGroupTypes.removeLastOrNull()
            "contrib" -> {
                if (inContrib) {
                    currentAuthor?.build()?.let { authors.add(it) }
                }
                inContrib = false
                currentAuthor = null
            }
            "aff" -> inAff = false

            // Metadata fields
            "journal-title" -> {
                if (inFront) journal = text
            }
            "article-id" -> {
                val parent = elementStack.lastOrNull()
                if (parent == "article-meta" || inFront) {
                    val idType = currentArticleIdType
                    if (idType != null) {
                        when (idType.lowercase()) {
                            "doi" -> doi = text
                            "pmc", "pmcid" -> pmcId = normalizePmcId(text)
                            "pmid", "pubmed" -> pmid = text
                            else -> classifyArticleIdByPattern(text)
                        }
                    } else {
                        classifyArticleIdByPattern(text)
                    }
                    currentArticleIdType = null
                }
            }

            // Abstract
            "abstract" -> {
                if (currentAbstractText.isNotEmpty()) {
                    val content = currentAbstractText.joinToString(" ")
                    abstractSections.add(JATSAbstractSection(currentAbstractTitle, content))
                }
                inAbstract = false
            }
            "title" -> {
                if (inAbstract) {
                    if (currentAbstractText.isNotEmpty()) {
                        val content = currentAbstractText.joinToString(" ")
                        abstractSections.add(JATSAbstractSection(currentAbstractTitle, content))
                        currentAbstractText.clear()
                    }
                    currentAbstractTitle = text
                } else if (sectionStack.isNotEmpty()) {
                    sectionStack.last().title = normalizedText
                }
            }
            "p" -> {
                when {
                    inAbstract && normalizedText.isNotEmpty() -> {
                        currentAbstractText.add(normalizedText)
                    }
                    (inBody || inBack) && sectionStack.isNotEmpty() -> {
                        if (inBody && normalizedText.isNotEmpty()) bodyParagraphCount += 1
                        sectionStack.last().paragraphs.add(normalizedText)
                    }
                    inFigure -> {
                        currentFigure?.let { it.caption += normalizedText }
                    }
                    inTableWrap -> {
                        currentTable?.let { it.caption += normalizedText }
                    }
                }
            }

            // Body and back matter sections
            "body" -> inBody = false
            "back" -> inBack = false
            "sec" -> {
                sectionStack.removeLastOrNull()?.let { builder ->
                    val section = builder.build()
                    if (sectionStack.isEmpty()) {
                        bodySections.add(section)
                    } else {
                        sectionStack.last().subsections.add(section)
                    }
                }
            }

            // Figures
            "fig" -> {
                currentFigure?.build()?.let { figures.add(it) }
                inFigure = false
                currentFigure = null
            }
            "label" -> {
                when {
                    inFigure -> currentFigure?.label = text
                    inTableWrap -> currentTable?.label = text
                    inRef -> currentReference?.label = text
                }
            }

            // Tables
            "thead" -> currentTable?.endHeader()
            "tbody" -> currentTable?.endBody()
            "tr" -> currentTable?.endRow()
            "th", "td" -> currentTable?.endCell()
            "list" -> currentTable?.endList()
            "list-item" -> currentTable?.endListItem()
            "table-wrap" -> {
                currentTable?.build()?.let { tables.add(it) }
                inTableWrap = false
                currentTable = null
            }

            // References
            "ref-list" -> inRefList = false
            "ref" -> {
                currentReference?.finishCurrentAuthor()
                currentReference?.build()?.let { references.add(it) }
                inRef = false
                inRefCitation = false
                mixedCitationDepth = 0
                inRefPersonGroup = false
                currentReference = null
            }
            "mixed-citation", "element-citation" -> {
                if (inRef) {
                    // Only a mixed citation deposits a string. An element citation's
                    // buffer holds its leftover text (unmodelled children such as a
                    // `<comment>`, and inline ones such as a `<uri>`), kept as before,
                    // but it must not overwrite the deposit where
                    // `<citation-alternatives>` carries both.
                    if (elementName == "mixed-citation") {
                        currentReference?.citation = normalizedText
                        currentReference?.citationIsDeposit = true
                        mixedCitationDepth = maxOf(0, mixedCitationDepth - 1)
                    } else if (currentReference?.citationIsDeposit == false) {
                        currentReference?.citation = normalizedText
                    }
                    inRefCitation = false
                }
            }
            "person-group" -> {
                if (inRefCitation) {
                    currentReference?.finishCurrentAuthor()
                    inRefPersonGroup = false
                }
            }
            "surname" -> {
                when {
                    inRefPersonGroup -> currentReference?.currentAuthorSurname = text
                    inContrib && "collab" !in elementStack -> currentAuthor?.surname = text
                }
            }
            "given-names" -> {
                when {
                    inRefPersonGroup -> currentReference?.currentAuthorGivenNames = text
                    inContrib && "collab" !in elementStack -> currentAuthor?.givenNames = text
                }
            }
            "name" -> {
                if (inRefPersonGroup) {
                    currentReference?.finishCurrentAuthor()
                }
            }
            "collab" -> {
                if (inRefCitation && text.isNotEmpty()) {
                    currentReference?.authors?.add(text)
                }
            }
            "article-title" -> {
                when {
                    inRefCitation -> currentReference?.articleTitle = normalizedText
                    inFront && inArticleMeta -> title = normalizedText
                }
            }
            "source" -> {
                if (inRefCitation) currentReference?.source = text
            }
            "year" -> {
                when {
                    inRefCitation -> currentReference?.year = text
                    inFront && inArticleMeta && year.isEmpty() -> year = text
                }
            }
            "volume" -> {
                when {
                    inRefCitation -> currentReference?.volume = text
                    inFront && inArticleMeta -> volume = text
                }
            }
            "issue" -> {
                when {
                    inRefCitation -> currentReference?.issue = text
                    inFront && inArticleMeta -> issue = text
                }
            }
            "fpage" -> {
                when {
                    inRefCitation -> currentReference?.firstPage = text
                    inFront && inArticleMeta && pages.isEmpty() -> pages = text
                }
            }
            "lpage" -> {
                when {
                    inRefCitation -> currentReference?.lastPage = text
                    inFront && inArticleMeta && pages.isNotEmpty() && text.isNotEmpty() -> {
                        pages += "-$text"
                    }
                }
            }
            "pub-id" -> {
                if (inRefCitation) {
                    when {
                        text.startsWith("10.") -> currentReference?.doi = text
                        // ASCII digits only: isDigit() admits Arabic-Indic and
                        // other digits, which no PMID is (bmlib#470)
                        isAsciiDigits(text) && text.length >= Constants.JATS_MIN_PMID_LENGTH -> {
                            currentReference?.pmid = text
                        }
                    }
                }
            }

            // Cross-references
            "xref" -> {
                val refType = currentXrefType
                val rid = currentXrefRid
                if (refType != null && rid != null) {
                    when (refType) {
                        "fig", "figure" -> {
                            val linkText = text.ifEmpty { "Figure" }
                            appendText("[$linkText](#$rid)")
                        }
                        "table", "table-wrap" -> {
                            val linkText = text.ifEmpty { "Table" }
                            appendText("[$linkText](#$rid)")
                        }
                    }
                }
                currentXrefType = null
                currentXrefRid = null
            }
        }
    }

    // MARK: - Markdown Builder

    private fun buildMarkdown(): String {
        val lines = mutableListOf<String>()

        // Title
        if (title.isNotEmpty()) {
            lines.add("# $title")
            lines.add("")
        }

        // Authors
        if (authors.isNotEmpty()) {
            val authorString = formatAuthors()
            lines.add("**Authors:** $authorString")
            lines.add("")
        }

        // Journal info
        val journalInfo = formatJournalInfo()
        if (journalInfo.isNotEmpty()) {
            lines.add(journalInfo)
            lines.add("")
        }

        // Identifiers
        val identifiers = formatIdentifiers()
        if (identifiers.isNotEmpty()) {
            lines.add(identifiers)
            lines.add("")
        }

        // Abstract
        if (abstractSections.isNotEmpty()) {
            lines.add("## Abstract")
            lines.add("")
            for (section in abstractSections) {
                if (section.title.isNotEmpty()) {
                    lines.add("**${section.title}:** ${section.content}")
                } else {
                    lines.add(section.content)
                }
                lines.add("")
            }
        }

        // Body sections
        for (section in bodySections) {
            lines.addAll(formatBodySection(section, level = 2))
        }

        // Figures
        if (figures.isNotEmpty()) {
            lines.add("## Figures")
            lines.add("")
            for ((index, figure) in figures.withIndex()) {
                val figNum = figure.label.ifEmpty { "Figure ${index + 1}" }
                val anchorId = figure.id.ifEmpty { "fig${index + 1}" }
                lines.add("<!-- anchor:$anchorId -->")
                lines.add("")
                lines.add("### $figNum")
                lines.add("")
                if (figure.graphicUrl != null) {
                    val fullUrl = buildFigureUrl(figure.graphicUrl)
                    lines.add("![Figure]($fullUrl)")
                    lines.add("")
                }
                if (figure.caption.isNotEmpty()) {
                    lines.add(figure.caption)
                    lines.add("")
                }
            }
        }

        // Tables
        if (tables.isNotEmpty()) {
            lines.add("## Tables")
            lines.add("")
            for ((index, table) in tables.withIndex()) {
                val tableNum = table.label.ifEmpty { "Table ${index + 1}" }
                val anchorId = table.id.ifEmpty { "table${index + 1}" }
                lines.add("<!-- anchor:$anchorId -->")
                lines.add("")
                lines.add("### $tableNum")
                if (table.caption.isNotEmpty()) {
                    lines.add("")
                    lines.add(table.caption)
                }
                lines.add("")
                if (table.markdownContent.isNotEmpty()) {
                    lines.add(table.markdownContent)
                    lines.add("")
                }
            }
        }

        // References
        if (references.isNotEmpty()) {
            lines.add("## References")
            lines.add("")
            for ((index, ref) in references.withIndex()) {
                val refNum = ref.label.ifEmpty { (index + 1).toString() }
                lines.add("$refNum. ${ref.formattedCitation}")
                lines.add("")  // Add blank line after each reference for proper separation
            }
        }

        return lines.joinToString("\n")
    }

    private fun formatAuthors(): String {
        val authorNames = authors.map { author ->
            if (author.givenNames.isEmpty()) {
                author.surname
            } else {
                "${author.givenNames} ${author.surname}"
            }
        }

        return if (authorNames.size <= Constants.JATS_MAX_AUTHORS_BEFORE_ET_AL) {
            authorNames.joinToString(", ")
        } else {
            "${authorNames.take(Constants.JATS_MAX_AUTHORS_BEFORE_ET_AL).joinToString(", ")} et al."
        }
    }

    private fun formatJournalInfo(): String {
        val parts = mutableListOf<String>()

        if (journal.isNotEmpty()) {
            parts.add("*$journal*")
        }

        val volumeInfo = buildString {
            if (volume.isNotEmpty()) {
                append(volume)
            }
            if (issue.isNotEmpty()) {
                append("($issue)")
            }
            if (pages.isNotEmpty()) {
                append(": $pages")
            }
        }
        if (volumeInfo.isNotEmpty()) {
            parts.add(volumeInfo)
        }

        if (year.isNotEmpty()) {
            parts.add("($year)")
        }

        return parts.joinToString(" ")
    }

    private fun formatIdentifiers(): String {
        val ids = mutableListOf<String>()

        if (doi.isNotEmpty()) {
            ids.add("DOI: $doi")
        }
        if (pmcId.isNotEmpty()) {
            ids.add("PMC: $pmcId")
        }
        if (pmid.isNotEmpty()) {
            ids.add("PMID: $pmid")
        }

        return ids.joinToString(" | ")
    }

    private fun buildFigureUrl(path: String): String {
        // If already a full URL, return as-is
        if (path.startsWith("http://") || path.startsWith("https://")) {
            return path
        }

        // If path already has an image extension, keep it
        val hasExtension = FIGURE_EXTENSIONS.any { path.lowercase().endsWith(it) }

        // Europe PMC figure URL pattern
        if (pmcId.isNotEmpty()) {
            val normalizedPmcId = normalizePmcId(pmcId)
            val baseUrl = "${Constants.JATS_EUROPE_PMC_FIGURE_BASE_URL}/$normalizedPmcId/bin/$path"
            return if (!hasExtension) "$baseUrl.jpg" else baseUrl
        }

        // Return path as-is if we can't build a full URL
        return path
    }

    private fun formatBodySection(section: JATSBodySection, level: Int): List<String> {
        val lines = mutableListOf<String>()
        val headingPrefix = "#".repeat(minOf(level, Constants.JATS_MAX_HEADING_LEVEL))

        if (section.title.isNotEmpty()) {
            lines.add("$headingPrefix ${section.title}")
            lines.add("")
        }

        for (paragraph in section.paragraphs) {
            if (paragraph.isNotEmpty()) {
                lines.add(paragraph)
                lines.add("")
            }
        }

        for (subsection in section.subsections) {
            lines.addAll(formatBodySection(subsection, level + 1))
        }

        return lines
    }

    // MARK: - HTML Builder

    private fun buildHTML(): String {
        val html = mutableListOf<String>()

        // Title
        if (title.isNotEmpty()) {
            html.add("<h1>${escapeHtml(title)}</h1>")
        }

        // Authors
        if (authors.isNotEmpty()) {
            val authorString = formatAuthors()
            html.add("<p class=\"authors\"><strong>Authors:</strong> ${escapeHtml(authorString)}</p>")
        }

        // Journal info
        val journalInfo = formatJournalInfoHtml()
        if (journalInfo.isNotEmpty()) {
            html.add("<p class=\"journal-info\">$journalInfo</p>")
        }

        // Identifiers
        val identifiers = formatIdentifiersHtml()
        if (identifiers.isNotEmpty()) {
            html.add("<p class=\"identifiers\">$identifiers</p>")
        }

        // Abstract
        if (abstractSections.isNotEmpty()) {
            html.add("<h2>Abstract</h2>")
            for (section in abstractSections) {
                if (section.title.isNotEmpty()) {
                    html.add("<p><strong>${escapeHtml(section.title)}:</strong> ${escapeHtml(section.content)}</p>")
                } else {
                    html.add("<p>${escapeHtml(section.content)}</p>")
                }
            }
        }

        // Body sections
        for (section in bodySections) {
            html.addAll(formatBodySectionHtml(section, level = 2))
        }

        // Figures
        if (figures.isNotEmpty()) {
            html.add("<h2>Figures</h2>")
            for ((index, figure) in figures.withIndex()) {
                val figNum = figure.label.ifEmpty { "Figure ${index + 1}" }
                val anchorId = figure.id.ifEmpty { "fig${index + 1}" }

                html.add("<figure id=\"${escapeHtml(anchorId)}\">")
                if (figure.graphicUrl != null) {
                    val fullUrl = buildFigureUrl(figure.graphicUrl)
                    html.add("  <img src=\"${escapeHtml(fullUrl)}\" alt=\"${escapeHtml(figNum)}\" " +
                        "onerror=\"this.onerror=null; tryAlternativeExtensions(this);\" loading=\"lazy\">")
                }
                html.add("  <figcaption>")
                html.add("    <strong>${escapeHtml(figNum)}</strong>")
                if (figure.caption.isNotEmpty()) {
                    html.add("    <p>${escapeHtml(figure.caption)}</p>")
                }
                html.add("  </figcaption>")
                html.add("</figure>")
            }
        }

        // Tables
        if (tables.isNotEmpty()) {
            html.add("<h2>Tables</h2>")
            for ((index, table) in tables.withIndex()) {
                val tableNum = table.label.ifEmpty { "Table ${index + 1}" }
                val anchorId = table.id.ifEmpty { "table${index + 1}" }

                html.add("<div class=\"table-container\" id=\"${escapeHtml(anchorId)}\">")
                html.add("  <h3>${escapeHtml(tableNum)}</h3>")
                if (table.caption.isNotEmpty()) {
                    html.add("  <p class=\"table-caption\">${escapeHtml(table.caption)}</p>")
                }
                html.add(buildHtmlTable(table))
                html.add("</div>")
            }
        }

        // References
        if (references.isNotEmpty()) {
            html.add("<h2>References</h2>")
            html.add("<ol class=\"references\">")
            for (ref in references) {
                html.add("  <li id=\"ref-${escapeHtml(ref.id)}\">${formatReferenceHtml(ref)}</li>")
            }
            html.add("</ol>")
        }

        return html.joinToString("\n")
    }

    private fun formatJournalInfoHtml(): String {
        val parts = mutableListOf<String>()

        if (journal.isNotEmpty()) {
            parts.add("<em>${escapeHtml(journal)}</em>")
        }

        val volumeInfo = buildString {
            if (volume.isNotEmpty()) {
                append(volume)
            }
            if (issue.isNotEmpty()) {
                append("($issue)")
            }
            if (pages.isNotEmpty()) {
                append(": $pages")
            }
        }
        if (volumeInfo.isNotEmpty()) {
            parts.add(escapeHtml(volumeInfo))
        }

        if (year.isNotEmpty()) {
            parts.add("(${escapeHtml(year)})")
        }

        return parts.joinToString(" ")
    }

    private fun formatIdentifiersHtml(): String {
        val ids = mutableListOf<String>()

        if (doi.isNotEmpty()) {
            ids.add("DOI: <a href=\"https://doi.org/${escapeHtml(doi)}\">${escapeHtml(doi)}</a>")
        }
        if (pmcId.isNotEmpty()) {
            val pmcNum = if (pmcId.startsWith("PMC")) pmcId.drop(3) else pmcId
            ids.add("PMC: <a href=\"https://europepmc.org/article/PMC/${escapeHtml(pmcNum)}\">${escapeHtml(pmcId)}</a>")
        }
        if (pmid.isNotEmpty()) {
            ids.add("PMID: <a href=\"https://pubmed.ncbi.nlm.nih.gov/${escapeHtml(pmid)}/\">${escapeHtml(pmid)}</a>")
        }

        return ids.joinToString(" | ")
    }

    private fun formatBodySectionHtml(section: JATSBodySection, level: Int): List<String> {
        val html = mutableListOf<String>()
        val headingLevel = minOf(level, Constants.JATS_MAX_HEADING_LEVEL)

        if (section.title.isNotEmpty()) {
            html.add("<h$headingLevel>${escapeHtml(section.title)}</h$headingLevel>")
        }

        for (paragraph in section.paragraphs) {
            if (paragraph.isNotEmpty()) {
                val htmlParagraph = convertInlineLinksToHtml(paragraph)
                html.add("<p>$htmlParagraph</p>")
            }
        }

        for (subsection in section.subsections) {
            html.addAll(formatBodySectionHtml(subsection, level + 1))
        }

        return html
    }

    /**
     * A table's markdown as HTML: one `<table>` per panel, each header row in
     * its `<thead>`.
     */
    private fun buildHtmlTable(table: JATSTableInfo): String {
        if (table.markdownContent.isEmpty()) {
            return "  <p><em>Table content unavailable</em></p>"
        }
        return table.markdownContent.split(TableBuilder.PANEL_SEPARATOR)
            .joinToString("\n", transform = ::buildHtmlPanel)
    }

    private fun buildHtmlPanel(markdown: String): String {
        // Each line is "| a | b |", and a cell's own pipe is escaped, so " | "
        // stands only between cells.
        val rows = markdown.split("\n").map { line ->
            line.removePrefix("| ").removeSuffix(" |").split(" | ").map { it.replace("\\|", "|") }
        }
        val separator = rows.indexOfFirst { row -> row.all { it == "---" } }
        val html = mutableListOf("  <table>")

        fun addRows(group: String, cell: String, groupRows: List<List<String>>) {
            if (groupRows.isEmpty()) return
            html.add("    <$group>")
            for (row in groupRows) {
                html.add("      <tr>")
                row.mapTo(html) { "        <$cell>${escapeHtml(it)}</$cell>" }
                html.add("      </tr>")
            }
            html.add("    </$group>")
        }
        // A table without a header has an empty one in markdown, which needs it.
        addRows("thead", "th", rows.take(separator).filter { row -> row.any { it.isNotEmpty() } })
        addRows("tbody", "td", rows.drop(separator + 1))

        html.add("  </table>")
        return html.joinToString("\n")
    }

    private fun formatReferenceHtml(ref: JATSReferenceInfo): String {
        val parts = mutableListOf<String>()

        // Authors
        if (ref.authors.isNotEmpty()) {
            if (ref.authors.size <= Constants.JATS_MAX_AUTHORS_BEFORE_ET_AL) {
                parts.add(escapeHtml(ref.authors.joinToString(", ")))
            } else {
                val firstAuthors = ref.authors.take(Constants.JATS_MAX_AUTHORS_BEFORE_ET_AL - 1).joinToString(", ")
                parts.add(escapeHtml("$firstAuthors, et al."))
            }
        }

        // Article title
        if (ref.articleTitle.isNotEmpty()) {
            parts.add(escapeHtml(ref.articleTitle))
        }

        // Journal name (italicized)
        if (ref.source.isNotEmpty()) {
            parts.add("<em>${escapeHtml(ref.source)}</em>")
        }

        // Year
        if (ref.year.isNotEmpty()) {
            parts.add("(${escapeHtml(ref.year)})")
        }

        // Volume and pages
        var volumeInfo = ""
        if (ref.volume.isNotEmpty()) {
            volumeInfo = ref.volume
            if (ref.issue.isNotEmpty()) {
                volumeInfo += "(${ref.issue})"
            }
        }
        if (ref.firstPage.isNotEmpty()) {
            if (volumeInfo.isNotEmpty()) {
                volumeInfo += ":"
            }
            volumeInfo += ref.firstPage
            if (ref.lastPage.isNotEmpty()) {
                volumeInfo += "-${ref.lastPage}"
            }
        }
        if (volumeInfo.isNotEmpty()) {
            parts.add(escapeHtml(volumeInfo))
        }

        // DOI link
        if (ref.doi.isNotEmpty()) {
            parts.add("<a href=\"https://doi.org/${escapeHtml(ref.doi)}\">doi:${escapeHtml(ref.doi)}</a>")
        }

        return if (ref.defersToTheDeposit(parts.size)) escapeHtml(ref.citation) else parts.joinToString(". ")
    }

    /**
     * A paragraph's text as HTML: escaped, with its markdown links (the
     * cross-references the parser wrote, or a deposit's own) made links when
     * [isSafeUrl] allows their URL, and left as their text otherwise.
     *
     * A `[` is closed by the `]` that brings the bracket depth back to zero, as
     * a scan from it would find; the pairs are found in one pass, so a deposit
     * with many unclosed `[` costs time in proportion to its length, not its
     * square (#495).
     *
     * @param text The paragraph's text, with markdown links
     * @return The paragraph's HTML
     */
    private fun convertInlineLinksToHtml(text: String): String {
        val closing = closingBrackets(text)
        val nextParen = nextParens(text)
        val result = StringBuilder()
        var position = 0

        while (true) {
            val bracketStart = text.indexOf('[', position)
            if (bracketStart == -1) {
                result.append(escapeHtml(text.substring(position)))
                break
            }

            result.append(escapeHtml(text.substring(position, bracketStart)))

            val bracketEnd = closing[bracketStart]
            if (bracketEnd == -1 || bracketEnd + 1 >= text.length || text[bracketEnd + 1] != '(') {
                result.append("[")
                position = bracketStart + 1
                continue
            }

            val linkText = text.substring(bracketStart + 1, bracketEnd)
            val parenEnd = nextParen[bracketEnd + 1]
            if (parenEnd == -1) {
                result.append("[${escapeHtml(linkText)}]")
                position = bracketEnd + 1
                continue
            }

            val href = text.substring(bracketEnd + 2, parenEnd)
            // Deposit text is untrusted, and this HTML is shown in a
            // JavaScript-enabled WebView: a `javascript:` (or any non-http)
            // link keeps only its text (#495)
            if (isSafeUrl(href)) {
                result.append("<a href=\"${escapeHtml(href)}\">${escapeHtml(linkText)}</a>")
            } else {
                result.append(escapeHtml(linkText))
            }
            position = parenEnd + 1
        }

        return result.toString()
    }

    /**
     * For each `[` in [text], the index of the `]` that closes it (bringing the
     * depth back to zero), or -1; -1 at every other index.
     *
     * @param text The text
     * @return The closing index of each opening bracket
     */
    private fun closingBrackets(text: String): IntArray {
        val closing = IntArray(text.length) { -1 }
        val open = ArrayDeque<Int>()
        for ((index, char) in text.withIndex()) {
            when (char) {
                '[' -> open.addLast(index)
                ']' -> open.removeLastOrNull()?.let { closing[it] = index }
            }
        }
        return closing
    }

    /**
     * For each index of [text], the index of the first `)` at or after it, or -1.
     *
     * @param text The text
     * @return The next closing parenthesis from each index; one longer than [text]
     */
    private fun nextParens(text: String): IntArray {
        val next = IntArray(text.length + 1) { -1 }
        for (index in text.length - 1 downTo 0) {
            next[index] = if (text[index] == ')') index else next[index + 1]
        }
        return next
    }

    // MARK: - Helper Methods

    private fun normalizeWhitespace(text: String): String {
        return text.split(Regex("\\s+")).filter { it.isNotEmpty() }.joinToString(" ")
    }

    private fun normalizePmcId(id: String): String {
        return if (id.startsWith("PMC")) id else "PMC$id"
    }

    private fun classifyArticleIdByPattern(text: String) {
        when {
            text.startsWith("10.") -> doi = text
            text.startsWith("PMC") -> pmcId = text
            isAsciiDigits(text) && text.length >= Constants.JATS_MIN_PMID_LENGTH -> {
                if (pmid.isEmpty()) pmid = text
            }
        }
    }

    /**
     * Whether [text] is non-empty and every character is `0`-`9`.
     *
     * Not `isDigit()`, which admits Arabic-Indic and other digits: a value
     * classified as a PMID is pasted into the PubMed URL (bmlib#470), as
     * Swift's `isASCII && isNumber` refuses.
     */
    private fun isAsciiDigits(text: String): Boolean =
        text.isNotEmpty() && text.all { it in '0'..'9' }
}

// MARK: - Internal Builder Types

/**
 * Builder for author information during parsing.
 */
private class AuthorBuilder {
    var surname = ""
    var givenNames = ""
    var affiliations = mutableListOf<String>()

    fun build(): JATSAuthorInfo? {
        if (surname.isEmpty()) return null
        return JATSAuthorInfo(
            surname = surname,
            givenNames = givenNames,
            affiliations = affiliations.toList()
        )
    }
}

/**
 * Builder for body sections during parsing.
 */
private class SectionBuilder {
    var title = ""
    val paragraphs = mutableListOf<String>()
    val subsections = mutableListOf<JATSBodySection>()

    fun build(): JATSBodySection {
        return JATSBodySection(
            title = title,
            paragraphs = paragraphs.toList(),
            subsections = subsections.toList()
        )
    }
}

/**
 * Builder for figure information during parsing.
 */
private class FigureBuilder {
    var id = ""
    var label = ""
    var caption = ""
    var graphicHref = ""

    fun build(): JATSFigureInfo {
        return JATSFigureInfo(
            id = id,
            label = label,
            caption = caption,
            graphicUrl = graphicHref.ifEmpty { null }
        )
    }
}

/**
 * Builder for table information during parsing.
 */
private class TableBuilder {
    var id = ""
    var label = ""
    var caption = ""

    /** The rows of one `<table>`. */
    private class Panel {
        var header = mutableListOf<List<String>>()
        var body = mutableListOf<List<String>>()
    }

    /**
     * One panel per `<table>` of the `<table-wrap>` (#856). Tables inside an
     * `<alternatives>` are all kept: deposits group panels there, not versions.
     */
    private val panels = mutableListOf(Panel())
    private var currentRow = mutableListOf<String>()
    private var currentCellText = ""

    /** What parts the open cell's next text from what it holds. */
    private var cellGap = ""
    private var inHeader = false
    private var inBody = false
    private var inRow = false
    private var inCell = false
    private var currentRowIsAllHeaderCells = true
    private var currentColspan = 1
    private var inList = false
    private var listIsOrdered = false
    private var listItemNumber = 0
    private var pendingListItem = false

    companion object {
        /** Stands between two panels' markdown tables. */
        const val PANEL_SEPARATOR = "\n\n"
    }

    /** Open a panel, unless the last one holds no row yet. */
    fun startPanel() {
        if (panels.last().header.isNotEmpty() || panels.last().body.isNotEmpty()) panels.add(Panel())
    }

    fun startHeader() {
        inHeader = true
        inBody = false
    }

    fun endHeader() {
        inHeader = false
    }

    fun startBody() {
        inBody = true
        inHeader = false
    }

    fun endBody() {
        inBody = false
    }

    fun startRow() {
        inRow = true
        currentRow = mutableListOf()
        currentRowIsAllHeaderCells = true
    }

    fun endRow() {
        if (inRow && currentRow.isNotEmpty()) {
            // Without a <thead>, only a first row made of <th> cells alone is a
            // header: a lone <th> is a row's label.
            val panel = panels.last()
            val isFirst = panel.header.isEmpty() && panel.body.isEmpty()
            if (inHeader || (currentRowIsAllHeaderCells && !inBody && isFirst)) {
                panel.header.add(currentRow.toList())
            } else {
                panel.body.add(currentRow.toList())
            }
        }
        inRow = false
        currentRow = mutableListOf()
        currentRowIsAllHeaderCells = true
    }

    fun startCell(isHeader: Boolean = false, colspan: Int = 1) {
        inCell = true
        currentCellText = ""
        cellGap = ""
        currentColspan = maxOf(1, colspan)
        inList = false
        listItemNumber = 0
        pendingListItem = false
        if (!isHeader) currentRowIsAllHeaderCells = false
    }

    fun endCell() {
        if (inCell) {
            currentRow.add(collapseWhitespace(currentCellText).replace("|", "\\|"))

            // Add empty cells for colspan > 1
            repeat(currentColspan - 1) {
                currentRow.add("")
            }
        }
        inCell = false
        currentCellText = ""
        currentColspan = 1
        inList = false
        listItemNumber = 0
        pendingListItem = false
    }

    fun startList(ordered: Boolean) {
        if (inCell) {
            inList = true
            listIsOrdered = ordered
            listItemNumber = 0
        }
    }

    fun endList() {
        if (inCell) {
            inList = false
        }
    }

    fun startListItem() {
        if (inCell && inList) {
            listItemNumber++
            pendingListItem = true
        }
    }

    fun endListItem() {
        if (inCell) {
            pendingListItem = false
        }
    }

    /**
     * Part the open cell's next text from what it holds, once; a space wins
     * over a paragraph's edge.
     */
    fun partCellText(gap: Char) {
        if (inCell && currentCellText.isNotEmpty() && cellGap != " ") cellGap = gap.toString()
    }

    /** Mark a `<break/>` in the open cell, decided when the table ends. */
    fun breakCellLine() {
        if (!inCell || currentCellText.isEmpty() || pendingListItem) return
        // A paragraph's edge beside a break is one break, not two.
        if (cellGap == " ") currentCellText += cellGap
        cellGap = ""
        currentCellText += JATSLineBreaks.MARK
    }

    fun appendCellText(text: String) {
        if (!inCell) return

        val normalized = text.replace("\n", " ").replace("\r", " ")

        // Add list marker when hitting content after list-item start
        if (pendingListItem && normalized.trim().isNotEmpty()) {
            if (currentCellText.trim().isNotEmpty()) {
                currentCellText += "; "
            }
            currentCellText += if (listIsOrdered) "$listItemNumber. " else "• "
            pendingListItem = false
        }

        val isSecondBreak = cellGap == JATSLineBreaks.MARK.toString() &&
            currentCellText.endsWith(JATSLineBreaks.MARK)
        if (!isSecondBreak) currentCellText += cellGap
        cellGap = ""
        currentCellText += normalized
    }

    fun build(): JATSTableInfo {
        return JATSTableInfo(
            id = id,
            label = label,
            caption = caption,
            markdownContent = buildMarkdown()
        )
    }

    private fun buildMarkdown(): String {
        // Settled here because a break may need a `+` printed in a later row.
        val cells = panels.flatMap { it.header + it.body }.flatten()
        if (cells.any { JATSLineBreaks.MARK in it }) {
            val signed = JATSLineBreaks.signedWords(cells)
            fun settle(rows: List<List<String>>) = rows.mapTo(mutableListOf()) { row ->
                row.map { collapseWhitespace(JATSLineBreaks.settle(it, signed)) }
            }
            for (panel in panels) {
                panel.header = settle(panel.header)
                panel.body = settle(panel.body)
            }
        }
        return panels.map(::buildMarkdownTable).filter { it.isNotEmpty() }.joinToString(PANEL_SEPARATOR)
    }

    /** One space for each run of white space, a no-break space (an empty cell's filler) included. */
    private fun collapseWhitespace(text: String): String =
        text.split(Regex("[\\s\\p{Z}]+")).filter { it.isNotEmpty() }.joinToString(" ")

    private fun buildMarkdownTable(panel: Panel): String {
        // The first rows set the width, and a later row widens it as far as its
        // last cell with text: no text is cut, and the empty cells of a note's
        // over-declared colspan add no column.
        val rows = panel.header + panel.body
        val columnCount = maxOf(
            panel.header.firstOrNull()?.size ?: 0,
            panel.body.firstOrNull()?.size ?: 0,
            rows.maxOfOrNull { row -> row.indexOfLast { it.isNotEmpty() } + 1 } ?: 0
        )
        if (columnCount == 0) return ""

        val missing = rows.sumOf { maxOf(0, columnCount - it.size).toLong() }
        val isPadded = missing <= Constants.JATS_MAX_PADDING_CELLS
        fun line(row: List<String>): String {
            val padding = if (isPadded) List(maxOf(0, columnCount - row.size)) { "" } else emptyList()
            return "| ${(row.take(columnCount) + padding).joinToString(" | ")} |"
        }

        // Valid markdown needs a header, so a table without one gets an empty one.
        val header = panel.header.ifEmpty { listOf(List(columnCount) { "" }) }
        return (header.map(::line) + line(List(columnCount) { "---" }) + panel.body.map(::line))
            .joinToString("\n")
    }
}

/**
 * Builder for reference information during parsing.
 */
private class ReferenceBuilder {
    var id = ""
    var label = ""
    var citation = ""
    var citationIsDeposit = false
    val authors = mutableListOf<String>()
    var currentAuthorSurname = ""
    var currentAuthorGivenNames = ""
    var articleTitle = ""
    var source = ""
    var year = ""
    var volume = ""
    var issue = ""
    var firstPage = ""
    var lastPage = ""
    var doi = ""
    var pmid = ""

    fun finishCurrentAuthor() {
        if (currentAuthorSurname.isNotEmpty()) {
            val name = if (currentAuthorGivenNames.isNotEmpty()) {
                "$currentAuthorGivenNames $currentAuthorSurname"
            } else {
                currentAuthorSurname
            }
            authors.add(name)
            currentAuthorSurname = ""
            currentAuthorGivenNames = ""
        }
    }

    fun build(): JATSReferenceInfo {
        return JATSReferenceInfo(
            id = id,
            label = label,
            citation = citation,
            authors = authors.toList(),
            articleTitle = articleTitle,
            source = source,
            year = year,
            volume = volume,
            issue = issue,
            firstPage = firstPage,
            lastPage = lastPage,
            doi = doi,
            pmid = pmid,
            citationIsDeposit = citationIsDeposit
        )
    }
}
