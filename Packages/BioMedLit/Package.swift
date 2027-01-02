// swift-tools-version: 5.9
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

import PackageDescription

let package = Package(
    name: "BioMedLit",
    platforms: [
        .iOS(.v17),
        .macOS(.v14)
    ],
    products: [
        .library(
            name: "BioMedLit",
            targets: ["BioMedLit"]
        ),
    ],
    dependencies: [
        // bmlib's Rust library through UniFFI: bmlib's own Swift package
        // (module `Bmlib`), unpacked from the bmlib release's
        // `BmlibSwift-<version>.zip` and never edited. It is committed, so an
        // Xcode Cloud fresh clone resolves it (HANDOVER, Xcode Cloud contract);
        // `Frameworks/BmlibFFI.pin.json` names the release and its digest.
        .package(path: "../BmlibSwift"),
    ],
    targets: [
        .target(
            name: "BioMedLit",
            dependencies: [.product(name: "Bmlib", package: "BmlibSwift")],
            path: "Sources/BioMedLit"
        ),
        .testTarget(
            name: "BioMedLitTests",
            dependencies: ["BioMedLit"],
            path: "Tests/BioMedLitTests",
            // PDF fixtures are read from disk via #filePath (see
            // PDFTextExtractorTests), the same way JATSRealCorpusTests reads the
            // JATS corpus, never from a bundle — so they are excluded here
            // rather than declared as `resources:`.
            exclude: ["Fixtures"]
        ),
    ]
)
