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

/**
 * Whether a `<break/>`, or a paragraph's edge in a table cell, is white space
 * (#855; bmlib's #868, #874 and #877).
 *
 * It is, except after the hyphen or slash of a word that goes on
 * (`anti-<break/>inflammatory`). Mirrors Swift's `JATSLineBreaks`; the spec is
 * `doc/cross_platform/jats_parsing.md`, *Line breaks*.
 */
internal object JATSLineBreaks {

    /**
     * Stands for a break in a cell until its table ends and [settle] decides it.
     * U+0000 is no XML character, so no deposit's text holds one.
     */
    const val MARK = '\u0000'

    /** The elements that stand on a line of their own inside a table cell. */
    val CELL_LINE_ELEMENTS = setOf(
        "p", "preformat", "hr", "label", "title", "subtitle", "alt-title", "list-item",
        "term", "term-head", "def-head", "speaker", "verse-line", "attrib"
    )

    /** What a word broken over two lines ends its first line with. */
    private const val JOINERS = "-\u2010\u2011/"

    /** Digits that stand among the symbols [isWordChar] leaves out. */
    private const val SCRIPT_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉"

    /**
     * Whether [char] is a letter or a digit, read from ranges and not from the
     * Unicode tables so that every platform agrees.
     */
    private fun isWordChar(char: Char): Boolean = when {
        char.code < 0x80 -> char in '0'..'9' || char in 'A'..'Z' || char in 'a'..'z'
        char in SCRIPT_DIGITS -> true
        else -> !(char in '\u0080'..'\u00bf' || char == '\u00d7' || char == '\u00f7' ||
            char == '\u1680' || char in '\u2000'..'\u2bff' || char in '\u3000'..'\u303f')
    }

    /**
     * The words [texts] print with a `+` directly after them (`ER` in `47 ER+`).
     *
     * @param texts Every cell of a table, or one paragraph
     * @return The words, without their `+`
     */
    fun signedWords(texts: Iterable<String>): Set<String> {
        val words = mutableSetOf<String>()
        for (text in texts) {
            var start = 0
            for ((index, char) in text.withIndex()) {
                if (isWordChar(char)) continue
                if (char == '+' && index > start) words.add(text.substring(start, index))
                start = index + 1
            }
        }
        return words
    }

    /**
     * Whether a break after [before] is white space, or the word goes on.
     *
     * A hyphen after a word with an ASCII letter is the minus sign on a marker,
     * and keeps its space, when no word follows it (`D+/R-<break/>(n = 151)`) or
     * the word is printed with a `+` (`47 ER+; 25 ER-<break/>42 PR+`).
     *
     * shortcut: a marker whose own `+` is nowhere in its table, followed by a
     * letter or digit (`CD4-<break/>CD8+`), is joined, as in bmlib.
     *
     * @param before The text the break follows
     * @param after The text that follows it, or null where it is not read yet
     * @param signed The table's [signedWords]; null reads them from [before]
     * @return True if the break is white space
     */
    fun isWhiteSpace(before: String, after: String? = null, signed: Set<String>? = null): Boolean {
        if (before.length < 2 || before.last() !in JOINERS) return true
        val ahead = before[before.length - 2]
        if (ahead.isWhitespace() || ahead in JOINERS) return true
        if (before.last() != '-') return false
        val marker = before.dropLast(1).takeLastWhile(::isWordChar)
        if (marker.none { it in 'A'..'Z' || it in 'a'..'z' }) return false
        if (after != null && (after.isEmpty() || !isWordChar(after[0]))) return true
        return marker in (signed ?: signedWords(listOf(before)))
    }

    /**
     * Decide every [MARK] in [cell], its whole table being read.
     *
     * @param cell A cell's text
     * @param signed The table's [signedWords]
     * @return The text with each mark a space or nothing
     */
    fun settle(cell: String, signed: Set<String>): String {
        val parts = cell.split(MARK)
        val text = StringBuilder(parts[0])
        for (after in parts.drop(1)) {
            if (isWhiteSpace(text.toString(), after, signed)) text.append(' ')
            text.append(after)
        }
        return text.toString()
    }
}
