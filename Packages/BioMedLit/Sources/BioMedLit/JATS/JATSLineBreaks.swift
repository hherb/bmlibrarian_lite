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

/// Whether a `<break/>`, or a paragraph's edge in a table cell, is white space
/// (#855; bmlib's #868, #874 and #877).
///
/// It is, except after the hyphen or slash of a word that goes on
/// (`anti-<break/>inflammatory`). Mirrors Android's `JATSLineBreaks`; the spec
/// is `doc/cross_platform/jats_parsing.md`, *Line breaks*.
enum JATSLineBreaks {

    /// Stands for a break in a cell until its table ends and `settle` decides
    /// it. U+0000 is no XML character, so no deposit's text holds one.
    static let mark: Character = "\0"

    /// The elements that stand on a line of their own inside a table cell.
    static let cellLineElements: Set<String> = [
        "p", "preformat", "hr", "label", "title", "subtitle", "alt-title", "list-item",
        "term", "term-head", "def-head", "speaker", "verse-line", "attrib",
    ]

    /// What a word broken over two lines ends its first line with.
    private static let joiners: Set<Unicode.Scalar> = ["-", "\u{2010}", "\u{2011}", "/"]

    /// Digits that stand among the symbols `isWordScalar` leaves out.
    private static let scriptDigits = Set("⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉".unicodeScalars)

    private static func isASCIILetter(_ scalar: Unicode.Scalar) -> Bool {
        ("A"..."Z").contains(scalar) || ("a"..."z").contains(scalar)
    }

    /// Whether `scalar` is a letter or a digit, read from ranges and not from
    /// the Unicode tables so that every platform agrees.
    private static func isWordScalar(_ scalar: Unicode.Scalar) -> Bool {
        if scalar.isASCII { return isASCIILetter(scalar) || ("0"..."9").contains(scalar) }
        if scriptDigits.contains(scalar) { return true }
        switch scalar.value {
        case 0x80...0xBF, 0xD7, 0xF7, 0x1680, 0x2000...0x2BFF, 0x3000...0x303F: return false
        default: return true
        }
    }

    /// The words `texts` print with a `+` directly after them (`ER` in `47 ER+`).
    ///
    /// - Parameter texts: Every cell of a table, or one paragraph.
    /// - Returns: The words, without their `+`.
    static func signedWords(in texts: [String]) -> Set<String> {
        var words: Set<String> = []
        for text in texts {
            var word = String.UnicodeScalarView()
            for scalar in text.unicodeScalars {
                if isWordScalar(scalar) {
                    word.append(scalar)
                } else {
                    if scalar == "+", !word.isEmpty { words.insert(String(word)) }
                    word.removeAll(keepingCapacity: true)
                }
            }
        }
        return words
    }

    /// Whether a break after `before` is white space, or the word goes on.
    ///
    /// A hyphen after a word with an ASCII letter is the minus sign on a marker,
    /// and keeps its space, when no word follows it (`D+/R-<break/>(n = 151)`)
    /// or the word is printed with a `+` (`47 ER+; 25 ER-<break/>42 PR+`).
    ///
    /// shortcut: a marker whose own `+` is nowhere in its table, followed by a
    /// letter or digit (`CD4-<break/>CD8+`), is joined, as in bmlib.
    ///
    /// - Parameters:
    ///   - before: The text the break follows.
    ///   - after: The text that follows it, or `nil` where it is not read yet.
    ///   - signed: The table's `signedWords`; `nil` reads them from `before`.
    /// - Returns: `true` if the break is white space.
    static func isWhiteSpace(
        between before: String, and after: String? = nil, signed: Set<String>? = nil
    ) -> Bool {
        let scalars = before.unicodeScalars
        guard let joiner = scalars.last, joiners.contains(joiner) else { return true }
        let word = scalars.dropLast()
        guard let ahead = word.last,
              !ahead.properties.isWhitespace, !joiners.contains(ahead) else { return true }
        guard joiner == "-" else { return false }
        let start = word.lastIndex { !isWordScalar($0) }.map { word.index(after: $0) } ?? word.startIndex
        let marker = word[start...]
        guard marker.contains(where: isASCIILetter) else { return false }
        if let after, !(after.unicodeScalars.first.map(isWordScalar) ?? false) { return true }
        return (signed ?? signedWords(in: [before])).contains(String(marker))
    }

    /// Decide every `mark` in `cell`, its whole table being read.
    ///
    /// - Parameters:
    ///   - cell: A cell's text.
    ///   - signed: The table's `signedWords`.
    /// - Returns: The text with each mark a space or nothing.
    static func settle(_ cell: String, signed: Set<String>) -> String {
        let parts = cell.split(separator: mark, omittingEmptySubsequences: false).map(String.init)
        return parts.dropFirst().reduce(into: parts[0]) { text, next in
            if isWhiteSpace(between: text, and: next, signed: signed) { text += " " }
            text += next
        }
    }
}
