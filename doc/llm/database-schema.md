# BMLibrarian Lite Database Schema

This document describes the desktop application's on-disk storage for LLM context.
It covers the Python desktop (`src/bmlibrarian_lite/`); the iOS/macOS (SwiftData) and
Android (Room) apps keep their own stores.

## Overview

- **One SQLite database** holds all structured data and the vector index:
  `<data_dir>/metadata.db` (`SQLITE_DATABASE_NAME`). The vector index uses the
  **sqlite-vec** extension (`vec0` virtual tables) inside the same file.
- `data_dir` defaults to `~/.bmlibrarian_lite/` (`DEFAULT_DATA_DIR`) and can be set
  in `config.json` (`storage.data_dir`).
- **`LiteStorage`** (`storage.py`) is the only code that opens `metadata.db`. It opens
  a new connection per operation (`_sqlite_connection`), loads sqlite-vec, sets
  `row_factory = sqlite3.Row` and `PARSE_DECLTYPES | PARSE_COLNAMES`.
- Several tables are owned by small **store modules** (`*_store.py`). Each holds a
  `TABLE` name and a `SCHEMA` string and takes an open connection; `LiteStorage`
  creates their tables at start-up and wraps their functions in methods.
- A **second SQLite file**, `<data_dir>/retraction_watch.db`, holds the local copy of
  the Retraction Watch export (see [Retraction Watch copy](#retraction-watch-copy-retraction_watchdb)).
- PDFs, full-text markdown and the embedded browser's profile are plain files
  (see [Other files on disk](#other-files-on-disk)).

### Schema creation and migrations

There is no schema version (`PRAGMA user_version` is not used). On every
`LiteStorage(...)` construction `_init_sqlite` runs, in order:

1. `_get_sqlite_schema()`: the core tables and indexes, all `CREATE ... IF NOT EXISTS`.
2. The store modules' schemas: `rescue_queue_store`, `retraction_store`,
   `citation_reads_store`, `uploaded_full_texts_store`, `smart_search_store`,
   `manta_store`, then `cut_answers_store.create(conn)`.
3. The sqlite-vec virtual tables `vec_documents` and `vec_chunks`.
4. Idempotent migrations, each checking the live schema (`PRAGMA table_info` or
   `sqlite_master`) before changing it:

| Migration | What it does |
|-----------|--------------|
| `_migrate_benchmark_question_hashes` | Adds `benchmark_runs.question_hash` if missing, creates `idx_benchmark_runs_question_hash`, backfills NULL hashes. Failures are logged, not raised. |
| `_migrate_scored_documents_constraint` | Rebuilds `scored_documents` if its SQL still says `score BETWEEN 1 AND 5`, so negative error codes fit (`-100..5`). Failures are logged. |
| `_migrate_transparency_results` | Adds `coi_disclosure`, `warnings`, `sources_unreachable`, `score_components` if missing; drops the old `coi_disclosed` column (after removing the "No conflict of interest statement found" indicator from `risk_indicators` of those rows). A failed `DROP COLUMN` is logged; a failed `ADD COLUMN` raises `SQLiteError`. |
| `_migrate_document_publication_types` | Adds `documents.publication_types`. Raises on failure. |
| `_migrate_document_indexing` | Adds `documents.medline_status` and `documents.indexing_method`. Raises on failure. |
| `_sweep_orphaned_document_vectors` | Deletes `vec_documents` rows whose rowid has no `documents` row. |
| `_sweep_orphan_chunk_vectors` | Deletes `vec_chunks` rows whose rowid has no `chunks` row (#592). |
| `cut_answers_store.create` | Adds `cut_answers.attempt` to tables from before #831. |

### Conventions

- Foreign keys are declared but not enforced: no connection sets `PRAGMA foreign_keys = ON`.
- `TIMESTAMP` columns are written as ISO strings (a `datetime` adapter is registered)
  and read back as `datetime` (a converter is registered). Store-module tables use
  `TEXT` ISO-8601 UTC strings instead.
- JSON is stored as `TEXT`. In `documents`, NULL, `''` and `'[]'` mean "not supplied":
  the upsert (`UPSERT_DOCUMENT_SQL`) never overwrites a stored value with them, except
  that `publication_types = '[]'` is a recorded fact ("the record had none") distinct
  from NULL ("not recorded").
- A "run" is a `review_checkpoints` row; run-scoped tables key on `checkpoint_id`.
- `clear_all(confirm=True)` (CLI) empties `vec_documents`, `vec_chunks`, `chunks`,
  `documents`, `citations`, `citation_reads`, `smart_search_run_queries`,
  `uploaded_full_texts`, `scored_documents`, `review_checkpoints`, `search_sessions`,
  `pubmed_cache`, `interrogation_sessions`, `user_settings`, `question_documents`.
  It leaves the other tables as they are.

## Table index (`metadata.db`)

| Table | Owner module | Holds |
|-------|--------------|-------|
| `documents` | `storage.py` | Paper metadata and abstract |
| `vec_documents` | `storage.py` | Abstract embeddings (sqlite-vec) |
| `chunks` | `storage.py` | Text chunks for document interrogation |
| `vec_chunks` | `storage.py` | Chunk embeddings (sqlite-vec) |
| `search_sessions` | `storage.py` | Searches run |
| `review_checkpoints` | `storage.py` | Systematic review runs |
| `question_documents` | `storage.py` | Which documents a research question found |
| `evaluators` | `storage.py` | Models/humans that score or classify |
| `scored_documents` | `storage.py` | Relevance scores per run and evaluator |
| `citations` | `storage.py` | Passages extracted per run |
| `study_classifications` | `storage.py` | Study design classifications |
| `transparency_results` | `storage.py` | Transparency analysis per document |
| `benchmark_runs` | `storage.py` | Evaluator comparison runs |
| `pubmed_cache` | `storage.py` | PubMed response cache |
| `interrogation_sessions` | `storage.py` | Created, not used by current code |
| `user_settings` | `storage.py` | Created, not used by current code |
| `citation_reads` | `citation_reads_store.py` | Which text each paper's citations were read from |
| `uploaded_full_texts` | `uploaded_full_texts_store.py` | A reader's uploaded full text per paper |
| `smart_search_run_queries` | `smart_search_store.py` | Alternative queries run per run |
| `retraction_checks` | `retraction_store.py` | Stored retraction verdict per paper |
| `browser_rescue_queue` | `rescue_queue_store.py` | Walled PDFs queued for the embedded browser |
| `manta_judgements` | `manta_store.py` | MANTA shadow attempts per paper |
| `cut_answers` | `cut_answers_store.py` | LLM answers cut at their token limit |

## Documents and vectors

### `documents`

Authoritative store of paper metadata. Written by `add_document`, `add_documents`
(search agent, systematic review tab and worker, audit trail tab, MCP server) and
`upsert_document` (benchmarking); all three use the non-erasing upsert. Read by
`get_document`/`get_documents`/`search_documents` across the GUI, agents, retraction
checks and Find More Evidence.

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Document ID, e.g. `pmid-12345` or a UUID |
| `title` | TEXT NOT NULL | Title |
| `abstract` | TEXT | Abstract (the text embedded in `vec_documents`) |
| `authors` | TEXT | JSON array of names |
| `year` | INTEGER | Publication year |
| `journal` | TEXT | Journal |
| `doi` | TEXT | DOI |
| `pmid` | TEXT | PubMed ID |
| `pmc_id` | TEXT | PubMed Central ID |
| `url` | TEXT | Article URL |
| `mesh_terms` | TEXT | JSON array |
| `source` | TEXT NOT NULL | `DocumentSource` value: `pubmed`, `europepmc`, `local_pdf`, `local_text` |
| `created_at` | TIMESTAMP | Insert time; never updated |
| `publication_types` | TEXT | JSON array; NULL = not recorded, `[]` = record had none (migration) |
| `medline_status` | TEXT | PubMed `MedlineCitation` `Status`; NULL = not recorded (migration) |
| `indexing_method` | TEXT | PubMed `IndexingMethod` (e.g. `Automated`); replaced together with `medline_status` (migration) |

Indexes: `idx_documents_pmid (pmid)`, `idx_documents_doi (doi)`.
`LiteDocument.metadata` and `is_preprint` have no column and are not persisted.

### `vec_documents` / `vec_chunks` (sqlite-vec)

```sql
CREATE VIRTUAL TABLE IF NOT EXISTS vec_documents USING vec0(embedding float[384]);
CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks    USING vec0(embedding float[384]);
```

- Dimension is `DEFAULT_EMBEDDING_DIMENSIONS` (384), fixed at table creation, matching
  the default FastEmbed model `BAAI/bge-small-en-v1.5` (`embeddings.py`, `LiteEmbedder`).
  The tables are always created at 384, whatever model is configured.
- Embeddings are packed float32 (`struct.pack`).
- `vec_documents.rowid` = `documents.rowid`; the embedded text is the document's
  `abstract` (documents without an abstract get no vector).
- `vec_chunks.rowid` = `chunks.rowid`; the embedded text is the chunk's `content`.
- KNN search: `WHERE v.embedding MATCH ? AND k = ? ORDER BY v.distance`, joined back to
  `documents`/`chunks` on rowid (`search_documents`, `search_chunks`). No distance
  metric option is set.

### `chunks`

Text chunks of a document for the Document Interrogation tab. Written by `add_chunks`
(upsert on `id`), read by `search_chunks`, `get_chunks_for_document`,
`list_chunked_documents`; all from `agents/interrogation_agent.py`.

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Chunk ID (e.g. `doc-123_chunk_0`) |
| `source_id` | TEXT NOT NULL | Parent document ID (FK `documents.id`) |
| `title` | TEXT | Document title |
| `content` | TEXT NOT NULL | Chunk text (embedded in `vec_chunks`) |
| `chunk_index` | INTEGER NOT NULL | 0-based position |
| `total_chunks` | INTEGER | Chunks in the batch written |
| `metadata` | TEXT | JSON, `{"start_char": .., "end_char": ..}` |
| `created_at` | TIMESTAMP | Insert time |

Index: `idx_chunks_source_id (source_id)`.

## Searches and review runs

### `search_sessions`

One row per search. Written by `create_search_session` (`agents/search_agent.py`).
Read by `get_unique_research_questions` (Research Questions tab; a question's query is its
newest that smart search did not run as an alternative) and `get_statistics`.

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Session ID |
| `query` | TEXT NOT NULL | Query string searched |
| `natural_language_query` | TEXT NOT NULL | The user's question |
| `created_at` | TIMESTAMP | Time of search |
| `document_count` | INTEGER | Results found (default 0) |
| `metadata` | TEXT | JSON (default `{}`) |

Index: `idx_search_sessions_created (created_at)`.

### `review_checkpoints`

One row per systematic review run ("checkpoint"). Created by `create_checkpoint`
(systematic review tab and worker, benchmarking) with `step = 'start'`; updated by
`update_checkpoint` (systematic review tab sets `step = 'complete'`; report tab,
Find More Evidence and Retry Full Text update `report`/`metadata`). Looked up by
question with `get_checkpoint_for_question`.

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Checkpoint ID |
| `research_question` | TEXT NOT NULL | The question |
| `created_at` | TIMESTAMP | Created |
| `updated_at` | TIMESTAMP | Last update |
| `step` | TEXT | Workflow step (default `start`) |
| `search_session_id` | TEXT | FK `search_sessions.id` |
| `report` | TEXT | Generated report |
| `metadata` | TEXT | JSON run metadata (e.g. report metadata, extraction failures, retraction snapshot, retrieval shortfalls) |

Index: `idx_checkpoints_updated (updated_at)`. `delete_checkpoint` also deletes the
run's `citations`, `citation_reads`, `smart_search_run_queries` and `scored_documents`.
`delete_research_question` does the same for every checkpoint of the question and
deletes its `question_documents` rows; documents are kept.

### `question_documents`

Which documents each research question has found, across runs. Written by
`add_question_documents` (`INSERT OR IGNORE`; search agent, systematic review tab and
worker). Read by `get_document_ids_for_question` (Research Questions tab, report tab, app).

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK AUTOINCREMENT | Row ID |
| `question_hash` | TEXT NOT NULL | `compute_question_hash(question)` |
| `document_id` | TEXT NOT NULL | Document ID |
| `search_session_id` | TEXT | Search that found it |
| `found_at` | TIMESTAMP | First found |

`UNIQUE(question_hash, document_id)`. Indexes: `idx_question_documents_question_hash`,
`idx_question_documents_document_id`.

`compute_question_hash`: SHA-256 of the lowercased, whitespace-collapsed question,
first `BENCHMARK_QUESTION_HASH_LENGTH` (16) hex characters. Also used by `benchmark_runs`.

### `smart_search_run_queries` (`smart_search_store.py`)

The alternative queries smart search has run for a run, in order, so the next round's
prompt names those already run. Written and read by `smart_search.py` via
`record_smart_search_query` / `get_smart_search_queries`.

| Column | Type | Description |
|--------|------|-------------|
| `checkpoint_id` | TEXT NOT NULL | The run |
| `position` | INTEGER NOT NULL | 0-based order (`MAX(position)+1` on insert) |
| `label` | TEXT NOT NULL | The query's concept names joined by AND |
| `query` | TEXT NOT NULL | Query string searched |
| `run_at` | TEXT NOT NULL | ISO, UTC |

`PRIMARY KEY (checkpoint_id, position)`.

## Scoring, citations, quality

### `evaluators`

A model configuration or a human that produces evaluations. Written by
`upsert_evaluator` (`benchmarking/runner.py`, `benchmarking/quality_runner.py`).

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Evaluator ID (generated from the parameters for models) |
| `type` | TEXT NOT NULL | `model` or `human` (CHECK) |
| `display_name` | TEXT NOT NULL | Label |
| `provider` | TEXT | LLM provider |
| `model_name` | TEXT | Model |
| `temperature`, `top_p` | REAL | Sampling parameters |
| `max_tokens`, `top_k` | INTEGER | Sampling parameters |
| `human_name`, `human_email` | TEXT | For human evaluators |
| `description` | TEXT | Free text |
| `created_at` | TIMESTAMP | Created |

Indexes: `idx_evaluators_type`, `idx_evaluators_provider`.

### `scored_documents`

One relevance score per document per run (per evaluator in benchmarks). Written by
`save_scored_document` (systematic review tab and worker, benchmarking, Find More
Evidence). Read by `get_scored_documents_for_question`,
`get_scored_document_ids_for_question`, `get_rerun_document_ids_for_question`,
`get_all_scores_for_question` (benchmark dialog/runner).

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | UUID |
| `checkpoint_id` | TEXT NOT NULL | FK `review_checkpoints.id` |
| `document_id` | TEXT NOT NULL | Document ID |
| `score` | INTEGER NOT NULL | 1-5 relevance, or a negative `EvaluationErrorCode` for a failed scoring; CHECK `-100..5` |
| `explanation` | TEXT | LLM rationale (or failure text) |
| `evaluator_id` | TEXT | FK `evaluators.id` |
| `latency_ms` | INTEGER | Call latency |
| `tokens_input`, `tokens_output` | INTEGER | Token counts |
| `cost_usd` | REAL | Cost |
| `scored_at` | TIMESTAMP | When scored |

Indexes: `idx_scored_docs_checkpoint`, `idx_scored_docs_evaluator`,
`idx_scored_docs_doc_eval (document_id, evaluator_id)`.
Older builds stored a failure as score 1 with an explanation starting `Scoring failed: `;
`audit_records.scoring_failure_sql` matches both forms.

### `citations`

Passages extracted per run. Written by `save_citation` (systematic review tab, Find More
Evidence) and `replace_document_citations` (Retry Full Text). Read by
`get_citations_for_question` (app, Find More Evidence, Retry Full Text).

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | UUID |
| `checkpoint_id` | TEXT NOT NULL | FK `review_checkpoints.id` |
| `document_id` | TEXT NOT NULL | Document ID |
| `passage` | TEXT NOT NULL | Extracted passage |
| `relevance_score` | INTEGER | Citation relevance |
| `context` | TEXT | LLM rationale |

Index: `idx_citations_checkpoint (checkpoint_id)`.

### `citation_reads` (`citation_reads_store.py`)

Which text each paper's citations in a run were read from. No row means no recorded
successful read (the full text counts as unread). Written by `record_citation_reads`
(`INSERT OR REPLACE`; systematic review tab, Find More Evidence, Retry Full Text). Read by
`get_citation_reads` and `get_citation_full_text_read_at` (Find More Evidence, Retry Full Text).

| Column | Type | Description |
|--------|------|-------------|
| `checkpoint_id` | TEXT NOT NULL | The run |
| `document_id` | TEXT NOT NULL | The paper |
| `read_full_text` | INTEGER NOT NULL | 1 = full text read, 0 = abstract only (CHECK 0/1) |
| `extracted_at` | TEXT NOT NULL | When the texts read were taken; ISO, UTC |

`PRIMARY KEY (checkpoint_id, document_id)`.

### `uploaded_full_texts` (`uploaded_full_texts_store.py`)

A reader's uploaded full text per paper (last upload wins), used for every question
that holds the paper. Written by `save_uploaded_full_text` (audit trail tab). Read by
`get_uploaded_full_texts` (systematic review tab, Find More Evidence, Retry Full Text).

| Column | Type | Description |
|--------|------|-------------|
| `document_id` | TEXT PK | The paper |
| `text` | TEXT NOT NULL | Extracted text |
| `kind` | TEXT NOT NULL | `pdf`, `html` or `text` (CHECK) |
| `file_name` | TEXT NOT NULL | Uploaded file's name |
| `uploaded_at` | TEXT NOT NULL | ISO, UTC |

### `study_classifications`

Study design classifications by LLM classifiers. Written by `save_study_classification`
(`gui/workers.py`). Read by `get_quality_assessments_for_question` (app).

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Row ID |
| `document_id` | TEXT NOT NULL | FK `documents.id` |
| `study_design` | TEXT NOT NULL | Study design value |
| `is_randomized` | INTEGER | 1 / 0 / NULL unknown |
| `is_blinded` | TEXT | Blinding |
| `sample_size` | INTEGER | Participants |
| `confidence` | REAL NOT NULL | 0-1 |
| `raw_response` | TEXT | Raw LLM response |
| `evaluator_id` | TEXT | FK `evaluators.id` |
| `latency_ms` | INTEGER | Call latency |
| `tokens_input`, `tokens_output` | INTEGER | Token counts |
| `cost_usd` | REAL | Cost |
| `classified_at` | TIMESTAMP | When classified |

Indexes: `idx_study_classifications_document`, `idx_study_classifications_evaluator`,
`idx_study_classifications_doc_eval (document_id, evaluator_id)`.

### `transparency_results`

One transparency analysis per document (`INSERT OR REPLACE`). Written by
`save_transparency_result` (`transparency/assessment.py`). Read by
`get_transparency_result` (document card, systematic review tab, `TransparencyManager`),
`get_transparency_results_batch` and `get_documents_pending_transparency`.
`risk_indicators`, `warnings`, `coi_disclosure` and `score_components` are read one at
a time; a value that will not decode costs that column, not the row (#374).

| Column | Type | Description |
|--------|------|-------------|
| `document_id` | TEXT PK | FK `documents.id` |
| `transparency_score` | INTEGER NOT NULL | Score |
| `risk_level` | TEXT NOT NULL | `TransparencyRisk`: `low`, `medium`, `high`, `unknown` |
| `industry_funding_detected` | INTEGER NOT NULL | 0/1 |
| `industry_funding_confidence` | REAL | 0-1 |
| `data_availability_level` | TEXT | Default `unknown` |
| `coi_disclosure` | TEXT | `disclosed`, `not_stated`, `not_assessed`; NULL (pre-migration rows) reads as `not_assessed` |
| `trial_registered` | INTEGER | 0/1 |
| `trial_results_compliant` | INTEGER | 0/1 |
| `outcome_switching_detected` | INTEGER | 0/1 |
| `risk_indicators` | TEXT | JSON array of reader-facing indicators |
| `warnings` | TEXT | JSON array of caveats |
| `tier_downgrade_applied` | INTEGER | Number of quality tiers downgraded |
| `analyzed_at` | TEXT NOT NULL | ISO time |
| `analyzer_version` | TEXT | Analyser version (default `1.0`); older versions are re-analysed |
| `sources_unreachable` | INTEGER | 1 = a needed source could not be read (provisional result) |
| `full_text_analyzed` | INTEGER | 1 = full text analysed |
| `score_components` | TEXT | JSON array of the score's terms; NULL = not recorded (#386) |

Indexes: `idx_transparency_results_risk_level`, `idx_transparency_results_score`.

### `retraction_checks` (`retraction_store.py`)

One stored retraction verdict per paper. Written by `store_retraction_checks`
(`INSERT OR REPLACE`, or `INSERT OR IGNORE` with `keep_existing`) and read by
`retraction_checks`, both from `RetractionChecker` (`retraction_checks.py`). A decided
verdict is reused for `RETRACTION_CHECK_MAX_AGE_DAYS` (7); one with a lookup unanswered
is not reused. A row this build cannot read is skipped, so the paper is checked again.

| Column | Type | Description |
|--------|------|-------------|
| `paper_key` | TEXT PK | `doi:` + Crossref key of the DOI, else `pmid:` + PMID |
| `status` | TEXT NOT NULL | bmlib `RetractionStatus` value |
| `deciding_json` | TEXT | `RetractionEvidence.to_dict()`; NULL for none |
| `unanswered_json` | TEXT NOT NULL | JSON list of `RetractionLookup` values not answered |
| `crossref_failure_json` | TEXT | `RequestFailure.to_dict()`; NULL when Crossref answered or was not asked |
| `export_data_as_of` | TEXT | ISO day of the Retraction Watch copy consulted; NULL if not consulted |
| `checked_at` | TEXT NOT NULL | ISO, UTC |

### `cut_answers` (`cut_answers_store.py`)

Each LLM answer cut at its token limit, one row per try (#825, #831). Written by
`record_cut_answer`, installed as the process-wide recorder by `gui/app.py` and
`mcp_server.py` (`cut_answers.set_recorder`). Read by `LiteStorage.cut_answers()`
(oldest first); no other caller in the app.

| Column | Type | Description |
|--------|------|-------------|
| `task_id` | TEXT NOT NULL | Task asked (`scoring`, `citation_extraction`, ...) |
| `model` | TEXT NOT NULL | `provider:model` |
| `max_tokens` | INTEGER NOT NULL | Limit the answer reached |
| `output_tokens` | INTEGER NOT NULL | Tokens generated, thinking included |
| `retry_max_tokens` | INTEGER | Limit it was asked again with; NULL = not asked again |
| `retry_output_tokens` | INTEGER | Tokens the retry generated; NULL = no retry or it raised |
| `retry_cut` | INTEGER | Retry also cut (CHECK 0/1); NULL as above |
| `cut_at` | TEXT NOT NULL | ISO, UTC |
| `attempt` | INTEGER NOT NULL | 0 = first answer, n = nth retry (migration, default 0) |

No primary key or index; ordered by `cut_at, rowid` on read.

### `manta_judgements` (`manta_store.py`)

One row per MANTA shadow attempt (judged, unreachable or failed), so an outage leaves a
trace. Written by `record_manta_judgement` (`INSERT OR REPLACE`) from the
`MantaShadow` worker (`manta_shadow.py`). Read by `LiteStorage.manta_judgements()`
(oldest first); no other caller in the app. Nothing here changes what the reader sees.

| Column | Type | Description |
|--------|------|-------------|
| `document_id` | TEXT NOT NULL | The paper |
| `question` | TEXT NOT NULL | The research question |
| `outcome` | TEXT NOT NULL | `judged`, `unreachable`, `failed` (CHECK) |
| `server_url` | TEXT NOT NULL | MANTA server asked |
| `judgement_id` | TEXT | Server's judgement ID |
| `revision` | TEXT | Model revision |
| `expected_score` | REAL | Expected relevance score |
| `relevance_probabilities` | TEXT | JSON |
| `verdict` | TEXT | Server's verdict |
| `cutoff` | REAL | Verdict cut-off |
| `design` | TEXT | Predicted study design |
| `design_probability` | REAL | Its probability |
| `design_probabilities` | TEXT | JSON |
| `seconds` | REAL | Time taken |
| `truncated` | INTEGER | Input truncated (0/1) |
| `reference_posted` | INTEGER NOT NULL | LLM reference verdict posted back (CHECK 0/1, default 0) |
| `error` | TEXT | Failure text, credentials redacted, capped at `MANTA_ERROR_MAX_CHARS` (500) |
| `judged_at` | TEXT NOT NULL | ISO, UTC |

`PRIMARY KEY (document_id, question, judged_at)`.

## Full-text retrieval

### `browser_rescue_queue` (`rescue_queue_store.py`)

PDFs behind a bot wall, queued for the embedded browser (#480). No foreign key to
`documents`: the MCP server queues under its own document ID. Enqueued by
`enqueue_rescues` via `browser_rescue.queue_challenged_copies` (document interrogation
tab, transparency assessment, MCP server); a new `(document_id, address)` is added as
`pending`, an existing one is left alone except that a higher priority raises an open
entry's. Visited by `gui/browser_rescue_service.py` (`next_rescue_entry`,
`record_rescue_verdict`); listed by `gui/review_queue_dialog.py`,
`gui/rescue_queue_indicator.py` and the document interrogation tab.
`record_verdict` runs its own transaction because the MCP server writes this table
from another process.

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER PK AUTOINCREMENT | Entry ID |
| `document_id` | TEXT NOT NULL | Document |
| `doi` | TEXT NOT NULL | DOI |
| `pmid` | TEXT | PMID |
| `title` | TEXT NOT NULL | Title (default `''`) |
| `address` | TEXT NOT NULL | URL to visit |
| `host` | TEXT NOT NULL | The address's host; visits are paced by it |
| `service` | TEXT NOT NULL | Who named the address (e.g. `SERVICE_UNPAYWALL_PDF`) |
| `state` | TEXT NOT NULL | `RescueState`: `pending`, `needs_person` (open); `rescued`, `no_pdf`, `gone`, `too_large`, `dismissed`, `superseded` |
| `attempts` | INTEGER NOT NULL | Visits made (default 0; `MAX_RESCUE_ATTEMPTS` = 3) |
| `verdict` | TEXT | JSON `RescueVerdict.to_dict()`; NULL before a visit |
| `priority` | INTEGER NOT NULL | Higher first (`RESCUE_PRIORITY_DEFAULT` 0, `RESCUE_PRIORITY_WAITING` 1) |
| `retry_after` | TEXT | NULL = may be visited now |
| `created_at`, `updated_at` | TEXT NOT NULL | Timestamps |

`UNIQUE (document_id, address)`. Index: `idx_browser_rescue_queue_next (state, priority, created_at)`.
Next entry: `state = 'pending'` and due, `ORDER BY priority DESC, created_at, id`.

## Benchmarking

`benchmarking/` creates no tables of its own. It writes `evaluators`,
`review_checkpoints`, `documents`, `scored_documents` and `benchmark_runs`.

### `benchmark_runs`

Written by `create_benchmark_run` / `update_benchmark_run` and read by
`get_benchmark_run` / `get_benchmark_runs_by_question` (`benchmarking/runner.py`,
`benchmarking/quality_runner.py`).

| Column | Type | Description |
|--------|------|-------------|
| `id` | TEXT PK | Run ID |
| `name` | TEXT NOT NULL | User-provided name |
| `description` | TEXT | Optional |
| `question` | TEXT NOT NULL | Research question |
| `question_hash` | TEXT | `compute_question_hash(question)` (migration, backfilled) |
| `task_type` | TEXT NOT NULL | e.g. `document_scoring` |
| `evaluator_ids` | TEXT NOT NULL | JSON array |
| `document_ids` | TEXT NOT NULL | JSON array |
| `status` | TEXT | `pending`, `running`, `completed`, `failed`, `cancelled` (CHECK, default `pending`) |
| `progress_current`, `progress_total` | INTEGER | Progress (default 0) |
| `error_message` | TEXT | Failure text |
| `results_summary` | TEXT | JSON aggregated statistics |
| `created_at`, `started_at`, `completed_at` | TIMESTAMP | Timestamps |

Indexes: `idx_benchmark_runs_status`, `idx_benchmark_runs_task`,
`idx_benchmark_runs_question_hash` (created by the migration).

## Unused tables

Created by the schema but not read or written by current code (except `clear_all`):

| Table | Columns |
|-------|---------|
| `pubmed_cache` | `query_hash` TEXT PK, `response` TEXT NOT NULL, `created_at` TIMESTAMP, `expires_at` TIMESTAMP NOT NULL; index `idx_pubmed_cache_expires`. `LiteStorage` has `get_cached_pubmed_response`, `cache_pubmed_response` (TTL `PUBMED_CACHE_TTL_SECONDS` = 86400) and `clear_expired_cache`, with no callers. |
| `interrogation_sessions` | `id` TEXT PK, `document_id` TEXT NOT NULL, `document_title` TEXT NOT NULL, `created_at` TIMESTAMP, `messages` TEXT (JSON, default `[]`), `metadata` TEXT (JSON, default `{}`); index `idx_interrogation_sessions_created`. |
| `user_settings` | `key` TEXT PK, `value` TEXT NOT NULL, `updated_at` TIMESTAMP. Settings live in `config.json`. |

## Retraction Watch copy (`retraction_watch.db`)

A separate SQLite file, `<data_dir>/retraction_watch.db` (`RETRACTION_WATCH_DB_NAME`),
owned by `retraction_export.py`.

- Built by `refresh_export` (called from `cli.py` and `retraction_checks.py`) from Crossref's Retraction Watch
  CSV: bmlib's `connect_sqlite(..., wal_mode=False)`, `ensure_schema`, then
  `import_retraction_watch_export`. The tables are bmlib's publications schema; this
  app reads `retraction_notices` (counts) and looks papers up through bmlib's
  `lookup_retractions`.
- The file is rebuilt whole on each refresh and swapped in with `os.replace`; a new copy with
  fewer than 95% of the existing notices (`RETRACTION_WATCH_MIN_KEEP_RATIO`) is refused.
- Read-only connections (`mode=ro`) for lookups.
- `export_meta` (`_META_TABLE`): `key TEXT PRIMARY KEY, value TEXT`. One row,
  `data_as_of` = ISO day the export was fetched. A copy older than
  `RETRACTION_WATCH_MAX_AGE_DAYS` (35) is `stale` and is not consulted.

## Other files on disk

| What | Path | Defined in |
|------|------|------------|
| Main database | `<data_dir>/metadata.db` | `StorageConfig.sqlite_path` |
| Retraction Watch copy | `<data_dir>/retraction_watch.db` | `retraction_export.py` |
| Config | `<data_dir>/config.json` (load default `~/.bmlibrarian_lite/config.json`) | `LiteConfig` |
| API keys | `<data_dir>/.env` | `StorageConfig.env_file` |
| Created at start-up | `<data_dir>/reviews/`, `<data_dir>/exports/`, `<data_dir>/cache/` | `LiteConfig.ensure_directories` |
| Embedded browser profile | `<data_dir>/browser_profile/` (HTTP cache in `cache/` inside it) | `StorageConfig.browser_profile_dir` |
| PDF cache | `~/knowledgebase/pdf/{year}/` (`PDF_BASE_DIR` env overrides) | `pdf_utils.get_pdf_base_dir` |
| Full-text markdown cache | `~/knowledgebase/fulltext/{year}/` | `pdf_utils.get_fulltext_base_dir` |
| CORE text cache | beside the full-text file, suffix `.core.txt` | `pdf_utils` |

PDF side files next to a cached `.pdf`: `.part` (download in progress), `.unchecked`
(waiting for its title check), `.held` (a doubted PDF waiting for a person), `.mismatch`
(set aside, not the article's), `.kept` (marker holding the SHA-256 of a PDF a person kept).

The stand-alone MANTA server (`tools/manta_server/`, never imported by the app) keeps
its own ledger, default `~/.manta_server/ledger.db`, with tables `judgements` and
`references_`.

## Storage API Usage

```python
from bmlibrarian_lite import LiteConfig
from bmlibrarian_lite.embeddings import LiteEmbedder
from bmlibrarian_lite.storage import LiteStorage

config = LiteConfig.load()
storage = LiteStorage(config)          # creates/migrates metadata.db
embedder = LiteEmbedder()

storage.add_document(doc, embedding_function=embedder)          # row + abstract vector
results = storage.search_documents("query", n_results=20, embedding_function=embedder)

checkpoint = storage.create_checkpoint(research_question="What are the effects of exercise?")
storage.save_scored_document(scored_doc, checkpoint.id)
storage.update_checkpoint(checkpoint.id, step="complete", report=report_text)

stats = storage.get_statistics()
# {"documents": N, "chunks": N, "search_sessions": N, "checkpoints": N, "data_dir": "..."}
```
