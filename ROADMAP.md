# ROADMAP

Planned work, decided unless an item says otherwise, and not started. Where to start on an item is in
`HANDOVER.md`; remove an item here once it has landed. Open issues that are not planned work are listed in
`HANDOVER.md`'s "Potential follow-ups".

---

## Parity: taking a fact check further (the apps' leftovers)

The five ways to take a finished fact check further (Find More Evidence, repeated smart search, the
full-text score setting, Retry Full Text, Upload Full Text) have landed on all three platforms: iOS/macOS
(PR #611), Android (PR #616) and the Python desktop (`more_evidence.py`, `smart_search.py`,
`full_text_retry.py`, `full_text_upload.py`; see the developer guide). Swift is the reference
(`FactCheckWorkflow.swift`, `FullTextAutoFetch.swift`, `FullTextUpload.swift`). What is still owed:

- **Android** (#615): undownloaded PDF links are re-fetched only on a retry; a textless Elsevier PDF or
  Europe PMC render gives way to a held abstract; no transparency redo, as Android's transparency reads no
  full text (#384); an unsectioned JATS body is held back as abstract-only (#384). **#614**: no
  Regenerate Report offer, so a retry that found citations in an abstract regenerates the report itself.
- **iOS/macOS**: an HTML upload is passed on as raw markup (`FullTextUpload.swift`); an upload is not
  checked against the paper's title (`PDFTitleCheck`). #613 lists the upload's other edge cases.
