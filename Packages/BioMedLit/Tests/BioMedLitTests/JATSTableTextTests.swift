// BMLibrarian Lite - Biomedical Literature Research Tool
// Copyright (C) 2024-2027 Dr Horst Herb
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
@testable import BioMedLit

/// Line breaks, paragraphs and panels inside a `<table-wrap>` (#855, #856).
///
/// The cases mirror bmlib's shared fixtures `jats/line-breaks`,
/// `jats/cell-blocks` and `jats/table-panels`, and Android's `JATSTableTextTest`.
final class JATSTableTextTests: XCTestCase {

    /// A minimal article whose one body section holds `body`.
    private func article(_ body: String, title: String = "Host") throws -> JATSArticle {
        try JATSXMLParser(data: document(body, title: title)).parseToArticle()
    }

    private func html(_ body: String) throws -> String {
        try JATSXMLParser(data: document(body)).parseToHTML()
    }

    private func document(_ body: String, title: String = "Host") -> Data {
        Data("""
        <?xml version="1.0"?>
        <article><front><article-meta>
        <title-group><article-title>\(title)</article-title></title-group>
        </article-meta></front>
        <body><sec><title>Results</title>\(body)</sec></body></article>
        """.utf8)
    }

    /// The markdown lines of the one table whose `<table>`s are `tables`.
    private func lines(_ tables: String) throws -> [String] {
        let parsed = try article("<table-wrap id=\"t1\">\(tables)</table-wrap>")
        XCTAssertEqual(parsed.tables.count, 1)
        return parsed.tables[0].markdownContent.components(separatedBy: "\n")
    }

    /// The first cell of a one-row table holding `cell`, other cells after it.
    private func cell(_ cell: String, others: String = "") throws -> String {
        let row = try XCTUnwrap(try lines("<table><tbody><tr><td>\(cell)</td>\(others)</tr></tbody></table>").last)
        return row.dropFirst(2).components(separatedBy: " |")[0]
    }

    // MARK: - Line breaks (#855)

    func testALineBreakIsWhiteSpaceInACell() throws {
        XCTAssertEqual(try cell("Recruiting<break/>NCT04248998"), "Recruiting NCT04248998")
        XCTAssertEqual(try cell("10 y <break/> planned"), "10 y planned")
        XCTAssertEqual(try cell("<break/>Men<break/>"), "Men")
    }

    func testALineBreakIsWhiteSpaceOutsideATable() throws {
        let parsed = try article(
            "<p>The trial was <italic>registered<break/>before</italic> enrolment.</p>",
            title: "Buy or lease?<break/>A randomised trial"
        )
        XCTAssertEqual(parsed.title, "Buy or lease? A randomised trial")
        XCTAssertEqual(parsed.bodySections[0].paragraphs, ["The trial was registered before enrolment."])
    }

    func testAWordBrokenAfterAHyphenOrSlashGoesOn() throws {
        XCTAssertEqual(try cell("anti-<break/>inflammatory"), "anti-inflammatory")
        XCTAssertEqual(try cell("Density/<break/>(kg)"), "Density/(kg)")
        XCTAssertEqual(try cell("50-<break/>59", others: "<td>50+</td>"), "50-59")
        XCTAssertEqual(
            try article("<p>anti-<break/>inflammatory</p>").bodySections[0].paragraphs,
            ["anti-inflammatory"]
        )
    }

    func testADashOrAMinusSignKeepsItsSpace() throws {
        XCTAssertEqual(try cell("a -<break/>b"), "a - b")
        XCTAssertEqual(try cell("1.2–<break/>3.4"), "1.2– 3.4")
        XCTAssertEqual(try cell("D+/R-<break/>(n = 151)"), "D+/R- (n = 151)")
        XCTAssertEqual(try cell("47 ER+; 25 ER-<break/>42 PR+"), "47 ER+; 25 ER- 42 PR+")
        // The `+` may stand anywhere in the table, here in a later cell.
        XCTAssertEqual(try cell("WRF-<break/>BUN", others: "<td>WRF+</td>"), "WRF- BUN")
        XCTAssertEqual(
            try article("<p>47 ER+; 25 ER-<break/>42 PR+</p>").bodySections[0].paragraphs,
            ["47 ER+; 25 ER- 42 PR+"]
        )
    }

    // MARK: - Blocks in a cell (bmlib#877)

    func testTheParagraphsOfACellAreParted() throws {
        XCTAssertEqual(try cell("<p>64 (8.5)</p><p>67 (9.6)</p>"), "64 (8.5) 67 (9.6)")
        XCTAssertEqual(try cell("<p>0-</p><p>100,000</p>"), "0-100,000")
        XCTAssertEqual(try cell("<p>lymphocytic leuke-</p><p>mia</p>"), "lymphocytic leuke-mia")
        XCTAssertEqual(try cell("<p>leuke-<break/></p><p>mia</p>"), "leuke-mia")
    }

    func testAListInACellKeepsItsMarkers() throws {
        XCTAssertEqual(
            try cell("<list><list-item><label>-</label><p>age</p></list-item>"
                + "<list-item><label>-</label><p>cost</p></list-item></list>"),
            "• - age; • - cost"
        )
        XCTAssertEqual(
            try cell("Any of<list list-type=\"order\"><list-item><p>a<break/>b</p><p>c</p></list-item>"
                + "<list-item><break/><p>d</p></list-item></list>after"),
            "Any of; 1. a b c; 2. d after"
        )
    }

    // MARK: - Panels (#856)

    private let twoPanels = """
        <table><thead><tr><th>Arm</th><th>n</th></tr></thead>\
        <tbody><tr><td>A</td><td>1</td></tr></tbody></table>\
        <alternatives><table><thead><tr><th>Arm</th><th>Mean</th><th>SD</th></tr></thead>\
        <tbody><tr><td>B</td><td>2</td><td>3</td></tr></tbody></table></alternatives>
        """

    func testEachTableOfAWrapKeepsItsOwnHeader() throws {
        XCTAssertEqual(try lines(twoPanels), [
            "| Arm | n |", "| --- | --- |", "| A | 1 |",
            "",
            "| Arm | Mean | SD |", "| --- | --- | --- |", "| B | 2 | 3 |",
        ])
    }

    func testEachPanelIsAnHTMLTableOfItsOwn() throws {
        let rendered = try html("<table-wrap id=\"t1\">\(twoPanels)</table-wrap>")
        let tables = rendered.components(separatedBy: "<table>").dropFirst()
        XCTAssertEqual(tables.count, 2)
        XCTAssertTrue(tables.last?.contains("<th>Mean</th>") ?? false, rendered)
        XCTAssertTrue(tables.last?.contains("<td>2</td>") ?? false, rendered)
    }

    func testATableInsideACellStartsNoPanel() throws {
        XCTAssertFalse(try lines(
            "<table><tbody><tr><td>A</td></tr><tr><td>B<table><tr><td>in</td></tr></table></td></tr>"
                + "<tr><td>C</td></tr></tbody></table>"
        ).contains(""))
    }

    func testAWiderRowIsNotCut() throws {
        XCTAssertEqual(try lines(
            "<table><thead><tr><th>Arm</th><th>n</th></tr></thead><tbody><tr><td>A</td><td>1</td></tr>"
                + "<tr><td>B</td><td>2</td><td>0.03</td></tr></tbody></table>"
        ), ["| Arm | n |  |", "| --- | --- | --- |", "| A | 1 |  |", "| B | 2 | 0.03 |"])
    }

    func testAnOverdeclaredColspanAddsNoColumn() throws {
        XCTAssertEqual(try lines(
            "<table><tbody><tr><td>A</td><td>1</td></tr><tr><td colspan=\"9\">Note</td></tr></tbody></table>"
        ).last, "| Note |  |")
        // No honest table is a million columns wide; building one exhausts memory.
        XCTAssertEqual(try lines(
            "<table><tbody><tr><td colspan=\"1000000000\">A</td><td>1</td></tr></tbody></table>"
        ).last, "| A | 1 |")
    }

    func testACellHoldingOnlyANoBreakSpaceIsEmpty() throws {
        XCTAssertEqual(try lines(
            "<table><tbody><tr><td>A</td><td>1</td></tr>"
                + "<tr><td>B</td><td>2</td><td>&#160;</td></tr></tbody></table>"
        ).last, "| B | 2 |")
    }

    func testPaddingIsBounded() throws {
        let short = String(repeating: "<tr><td>a</td></tr>", count: 300)
        let wide = "<tr><td colspan=\"1000\">b</td><td>c</td></tr>"
        let rendered = try lines("<table><tbody>\(short)\(wide)</tbody></table>")
        XCTAssertEqual(rendered[2], "| a |")
        XCTAssertTrue(rendered.last?.hasSuffix("| c |") ?? false)
    }

    // MARK: - Header rows

    func testOnlyAFirstRowOfHeaderCellsHeadsATableWithoutAThead() throws {
        XCTAssertEqual(try lines(
            "<table><tr><th>Arm</th><th>n</th></tr><tr><td>A</td><td>1</td></tr></table>"
        ), ["| Arm | n |", "| --- | --- |", "| A | 1 |"])
        // A row label is no header, and a later header row stays where it stands.
        XCTAssertEqual(try lines(
            "<table><tr><th>A</th><td>1</td></tr><tr><th>B</th><th>C</th></tr></table>"
        ), ["|  |  |", "| --- | --- |", "| A | 1 |", "| B | C |"])
    }

    // MARK: - HTML

    func testTheHTMLKeepsPipesDashesAndTheHeaderAsDeposited() throws {
        let rendered = try html(
            "<table-wrap id=\"t1\"><table><tbody><tr><td>P(a|b)</td><td></td></tr>"
                + "<tr><td>-</td><td>-</td></tr></tbody></table></table-wrap>"
        )
        XCTAssertTrue(rendered.contains("<td>P(a|b)</td>"), rendered)
        XCTAssertEqual(rendered.components(separatedBy: "<td>-</td>").count, 3, rendered)
        XCTAssertFalse(rendered.contains("<th>"), "a data row is no header: \(rendered)")
    }
}
