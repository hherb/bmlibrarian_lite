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

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Line breaks, paragraphs and panels inside a `<table-wrap>` (#855, #856).
 *
 * The cases mirror bmlib's shared fixtures `jats/line-breaks`,
 * `jats/cell-blocks` and `jats/table-panels`, and Swift's `JATSTableTextTests`.
 */
class JATSTableTextTest {

    private fun document(body: String, title: String = "Host"): ByteArray =
        ("<?xml version=\"1.0\"?><article><front><article-meta>" +
            "<title-group><article-title>$title</article-title></title-group>" +
            "</article-meta></front><body><sec><title>Results</title>$body</sec></body></article>")
            .toByteArray()

    private fun article(body: String, title: String = "Host"): JATSArticle =
        JATSXMLParser(document(body, title)).parseToArticle()

    private fun html(tables: String): String =
        JATSXMLParser(document("<table-wrap id=\"t1\">$tables</table-wrap>")).parseToHTML()

    /** The markdown lines of the one table whose `<table>`s are [tables]. */
    private fun lines(tables: String): List<String> =
        article("<table-wrap id=\"t1\">$tables</table-wrap>").tables.single().markdownContent.split("\n")

    /** The first cell of a one-row table holding [cell], [others] after it. */
    private fun cell(cell: String, others: String = ""): String =
        lines("<table><tbody><tr><td>$cell</td>$others</tr></tbody></table>")
            .last().drop(2).substringBefore(" |")

    private fun paragraph(text: String): String =
        article("<p>$text</p>").bodySections.single().paragraphs.single()

    // MARK: - Line breaks (#855)

    @Test
    fun `a line break is white space in a cell`() {
        assertEquals("Recruiting NCT04248998", cell("Recruiting<break/>NCT04248998"))
        assertEquals("10 y planned", cell("10 y <break/> planned"))
        assertEquals("Men", cell("<break/>Men<break/>"))
    }

    @Test
    fun `a line break is white space outside a table`() {
        assertEquals(
            "Buy or lease? A randomised trial",
            article("<p>x</p>", title = "Buy or lease?<break/>A randomised trial").title
        )
        assertEquals(
            "The trial was registered before enrolment.",
            paragraph("The trial was <italic>registered<break/>before</italic> enrolment.")
        )
    }

    @Test
    fun `a word broken after a hyphen or slash goes on`() {
        assertEquals("anti-inflammatory", cell("anti-<break/>inflammatory"))
        assertEquals("Density/(kg)", cell("Density/<break/>(kg)"))
        assertEquals("50-59", cell("50-<break/>59", others = "<td>50+</td>"))
        assertEquals("anti-inflammatory", paragraph("anti-<break/>inflammatory"))
    }

    @Test
    fun `a dash or a minus sign keeps its space`() {
        assertEquals("a - b", cell("a -<break/>b"))
        assertEquals("1.2– 3.4", cell("1.2–<break/>3.4"))
        assertEquals("D+/R- (n = 151)", cell("D+/R-<break/>(n = 151)"))
        assertEquals("47 ER+; 25 ER- 42 PR+", cell("47 ER+; 25 ER-<break/>42 PR+"))
        // The `+` may stand anywhere in the table, here in a later cell.
        assertEquals("WRF- BUN", cell("WRF-<break/>BUN", others = "<td>WRF+</td>"))
        assertEquals("47 ER+; 25 ER- 42 PR+", paragraph("47 ER+; 25 ER-<break/>42 PR+"))
    }

    // MARK: - Blocks in a cell (bmlib#877)

    @Test
    fun `the paragraphs of a cell are parted`() {
        assertEquals("64 (8.5) 67 (9.6)", cell("<p>64 (8.5)</p><p>67 (9.6)</p>"))
        assertEquals("0-100,000", cell("<p>0-</p><p>100,000</p>"))
        assertEquals("lymphocytic leuke-mia", cell("<p>lymphocytic leuke-</p><p>mia</p>"))
        assertEquals("leuke-mia", cell("<p>leuke-<break/></p><p>mia</p>"))
    }

    @Test
    fun `a list in a cell keeps its markers`() {
        assertEquals(
            "• - age; • - cost",
            cell(
                "<list><list-item><label>-</label><p>age</p></list-item>" +
                    "<list-item><label>-</label><p>cost</p></list-item></list>"
            )
        )
        assertEquals(
            "Any of; 1. a b c; 2. d after",
            cell(
                "Any of<list list-type=\"order\"><list-item><p>a<break/>b</p><p>c</p></list-item>" +
                    "<list-item><break/><p>d</p></list-item></list>after"
            )
        )
    }

    // MARK: - Panels (#856)

    private val twoPanels =
        "<table><thead><tr><th>Arm</th><th>n</th></tr></thead>" +
            "<tbody><tr><td>A</td><td>1</td></tr></tbody></table>" +
            "<alternatives><table><thead><tr><th>Arm</th><th>Mean</th><th>SD</th></tr></thead>" +
            "<tbody><tr><td>B</td><td>2</td><td>3</td></tr></tbody></table></alternatives>"

    @Test
    fun `each table of a wrap keeps its own header`() {
        assertEquals(
            listOf(
                "| Arm | n |", "| --- | --- |", "| A | 1 |",
                "",
                "| Arm | Mean | SD |", "| --- | --- | --- |", "| B | 2 | 3 |"
            ),
            lines(twoPanels)
        )
    }

    @Test
    fun `each panel is an HTML table of its own`() {
        val tables = html(twoPanels).split("<table>").drop(1)
        assertEquals(2, tables.size)
        assertTrue(tables.last().contains("<th>Mean</th>"))
        assertTrue(tables.last().contains("<td>2</td>"))
    }

    @Test
    fun `a table inside a cell starts no panel`() {
        assertFalse(
            "" in lines(
                "<table><tbody><tr><td>A</td></tr><tr><td>B<table><tr><td>in</td></tr></table></td></tr>" +
                    "<tr><td>C</td></tr></tbody></table>"
            )
        )
    }

    @Test
    fun `a wider row is not cut`() {
        assertEquals(
            listOf("| Arm | n |  |", "| --- | --- | --- |", "| A | 1 |  |", "| B | 2 | 0.03 |"),
            lines(
                "<table><thead><tr><th>Arm</th><th>n</th></tr></thead><tbody><tr><td>A</td><td>1</td></tr>" +
                    "<tr><td>B</td><td>2</td><td>0.03</td></tr></tbody></table>"
            )
        )
    }

    @Test
    fun `an over-declared colspan adds no column`() {
        assertEquals(
            "| Note |  |",
            lines(
                "<table><tbody><tr><td>A</td><td>1</td></tr><tr><td colspan=\"9\">Note</td></tr></tbody></table>"
            ).last()
        )
        // No honest table is a million columns wide; building one exhausts memory.
        assertEquals(
            "| A | 1 |",
            lines("<table><tbody><tr><td colspan=\"1000000000\">A</td><td>1</td></tr></tbody></table>").last()
        )
    }

    @Test
    fun `a cell holding only a no-break space is empty`() {
        assertEquals(
            "| B | 2 |",
            lines(
                "<table><tbody><tr><td>A</td><td>1</td></tr>" +
                    "<tr><td>B</td><td>2</td><td>&#160;</td></tr></tbody></table>"
            ).last()
        )
    }

    @Test
    fun `padding is bounded`() {
        val rendered = lines(
            "<table><tbody>${"<tr><td>a</td></tr>".repeat(300)}" +
                "<tr><td colspan=\"1000\">b</td><td>c</td></tr></tbody></table>"
        )
        assertEquals("| a |", rendered[2])
        assertTrue(rendered.last().endsWith("| c |"))
    }

    // MARK: - Header rows

    @Test
    fun `only a first row of header cells heads a table without a thead`() {
        assertEquals(
            listOf("| Arm | n |", "| --- | --- |", "| A | 1 |"),
            lines("<table><tr><th>Arm</th><th>n</th></tr><tr><td>A</td><td>1</td></tr></table>")
        )
        // A row label is no header, and a later header row stays where it stands.
        assertEquals(
            listOf("|  |  |", "| --- | --- |", "| A | 1 |", "| B | C |"),
            lines("<table><tr><th>A</th><td>1</td></tr><tr><th>B</th><th>C</th></tr></table>")
        )
    }

    // MARK: - HTML

    @Test
    fun `the HTML keeps pipes, dashes and the header as deposited`() {
        val rendered = html(
            "<table><tbody><tr><td>P(a|b)</td><td></td></tr><tr><td>-</td><td>-</td></tr></tbody></table>"
        )
        assertTrue(rendered, rendered.contains("<td>P(a|b)</td>"))
        assertEquals(rendered, 3, rendered.split("<td>-</td>").size)
        assertFalse("a data row is no header: $rendered", rendered.contains("<th>"))
    }
}
