# BMLibrarian Lite - LLM Context Document

This document provides essential context for LLMs (Claude, GPT, etc.) working with the BMLibrarian Lite codebase.

## Project Purpose

BMLibrarian Lite is a biomedical literature research tool that:
- Searches PubMed and Europe PMC for scientific articles (merged, deduplicated)
- Checks every paper for retractions (Retraction Watch, Crossref, PubMed)
- Scores document relevance using an LLM (Anthropic or Ollama)
- Fetches full texts where it can, extracts citations and writes synthesis reports
- Rates study quality and transparency (funding, COI, data availability, trial registration)
- Provides document Q&A capabilities
- Displays an audit trail with the LLM's reasoning
- Serves the same pipeline to MCP clients (`mcp_server.py`)

It is a "lite" version requiring no PostgreSQL: one SQLite file with
sqlite-vec for vector search, and FastEmbed for local embeddings. The
iOS/macOS and Android apps are separate code bases; see `CLAUDE.md`.

## Key Files and Their Purposes

| File | Purpose |
|------|---------|
| `src/bmlibrarian_lite/cli.py` | `bmll` CLI with subcommands (the repository's `bmll.py` is an older stand-alone copy with fewer) |
| `src/bmlibrarian_lite/config.py` | Configuration management with dataclasses |
| `src/bmlibrarian_lite/storage.py` | SQLite + sqlite-vec storage layer (`*_store.py` modules own their tables' SQL) |
| `src/bmlibrarian_lite/llm/client.py` | Unified LLM client (Anthropic/Ollama) |
| `src/bmlibrarian_lite/agents/base.py` | Base agent class with `_chat()` and `_chat_prose()` |
| `src/bmlibrarian_lite/search_service.py` | Unified search across PubMed + Europe PMC |
| `src/bmlibrarian_lite/gui/app.py` | Main PySide6 window |
| `src/bmlibrarian_lite/gui/systematic_review_tab.py` | The review's `WorkflowWorker` |
| `src/bmlibrarian_lite/gui/audit_trail_tab.py` | Audit trail container |
| `src/bmlibrarian_lite/gui/document_card.py` | Collapsible document cards |
| `src/bmlibrarian_lite/constants.py` | Application-wide constants |

The full module map is in `CLAUDE.md` and `../developer/guide.md`.

## Code Style Rules (MUST FOLLOW)

### 1. Docstrings Are Mandatory

Every public function, class, and method needs a Google-style docstring:

```python
def fetch_article(pmid: str, timeout: int = 30) -> Article | None:
    """Fetch article metadata from PubMed.

    Args:
        pmid: The PubMed ID to fetch.
        timeout: Request timeout in seconds.

    Returns:
        Article object if found, None otherwise.

    Raises:
        NetworkError: If the request fails.
    """
```

### 2. Type Hints Are Mandatory

All function signatures require complete type annotations:

```python
# Correct
def process_chunks(
    chunks: list[LiteChunk],
    embedder: LiteEmbedder,
    batch_size: int = 32,
) -> dict[str, list[float]]:

# Incorrect - missing types
def process_chunks(chunks, embedder, batch_size=32):
```

### 3. No Magic Numbers

Never hardcode numeric values. Use constants:

```python
# Wrong
if similarity > 0.5:
    keep(document)

# Correct
from bmlibrarian_lite.constants import DEFAULT_SIMILARITY_THRESHOLD

if similarity > DEFAULT_SIMILARITY_THRESHOLD:
    keep(document)
```

### 4. DPI Scaling Required

All pixel dimensions must use the `scaled()` function:

```python
from bmlibrarian_lite.resources.styles.dpi_scale import scaled

widget.setMinimumHeight(scaled(50))
layout.setContentsMargins(scaled(8), scaled(8), scaled(8), scaled(8))
```

### 5. Thread Safety for Shared State

Use locks for concurrent access:

```python
import threading

class SharedState:
    def __init__(self):
        self._lock = threading.RLock()
        self._data = {}

    def update(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value
```

### 6. Use Constants Module

All numeric and string constants go in `constants.py`:

```python
# In constants.py
DEFAULT_CHUNK_SIZE = 8000
DEFAULT_CHUNK_OVERLAP = 200
DEFAULT_SIMILARITY_THRESHOLD = 0.5
DEFAULT_MAX_RESULTS = 20
NCBI_EUTILS_HOST = "eutils.ncbi.nlm.nih.gov"

# Audit trail constants
AUDIT_CARD_PADDING = 12
AUDIT_ABSTRACT_MAX_LINES = 15
AUDIT_CARD_HEADER_COLOR = "#E3F2FD"
```

A subpackage may keep its own (`pubmed/constants.py` holds
`EUTILS_BASE_URL`).

## Common Patterns

### Creating an Agent

```python
from bmlibrarian_lite.agents.base import LiteBaseAgent

MY_SYSTEM_PROMPT = "You are a specialized assistant for..."


class MyAgent(LiteBaseAgent):
    """Agent for specific task."""

    # Selects provider and model from config.models.tasks
    # (a key of LLM_TASK_TYPES in constants.py)
    TASK_ID = "my_task"

    def execute(self, input_data: str) -> str:
        """Execute the agent's task.

        Args:
            input_data: Input to process.

        Returns:
            Processed result.
        """
        messages = [
            self._create_system_message(MY_SYSTEM_PROMPT),
            self._create_user_message(input_data),
        ]
        return self._chat(messages)
```

`_chat` raises `TruncatedResponseError` when the answer reaches its token
limit, after its retries, or when a retry failed (then `retry_failure` holds
why, and callers read it as that failure, #842): use it for answers code
parses. Text the reader reads as written goes through `_chat_prose`, which
raises it too (#831): a cut answer is never shown as prose. Both raise
`RefusedResponseError` when the model declines (`MODEL_REFUSED`, never
retried); a declined answer is never kept as prose.

### Creating a Document Card

```python
from bmlibrarian_lite.gui.document_card import DocumentCard
from bmlibrarian_lite.data_models import LiteDocument
from bmlibrarian_lite.quality.data_models import QualityAssessment

# Every parameter but the document is optional
card = DocumentCard(
    document=document,
    score=4,
    score_rationale="Highly relevant because...",
    quality_assessment=assessment,
    transparency_outcome=outcome,  # a finding, or why there is none
    citation_rationale="Selected this passage because...",
    show_abstract=False,  # Start collapsed
)

# Connect signals (each emits the document ID)
card.clicked.connect(self._on_card_clicked)
card.send_to_interrogator.connect(self._on_send_to_interrogator)
card.upload_full_text.connect(self._on_upload_full_text)

# Update dynamically
card.set_score(5, "Updated rationale")
card.set_quality_assessment(new_assessment)
```

### GUI Signal Patterns

```python
from PySide6.QtCore import Signal

class MyTab(QWidget):
    # Define signals
    document_scored = Signal(object)  # ScoredDocument
    quality_assessed = Signal(str, object)  # (doc_id, QualityAssessment)

    def _on_scoring_complete(self, scored_doc: ScoredDocument) -> None:
        """Handle scoring completion."""
        self.document_scored.emit(scored_doc)

# Connect in parent
self.review_tab.document_scored.connect(self.audit_tab.on_document_scored)
```

### Using Storage

```python
from bmlibrarian_lite import LiteConfig, LiteDocument, LiteEmbedder, LiteStorage

storage = LiteStorage(LiteConfig.load())
embedder = LiteEmbedder()

doc = LiteDocument(
    id="pmid-12345",
    title="Example Document",
    abstract="Abstract text...",
    pmid="12345",
)
# Without an embedding_function the document is stored without a vector
storage.add_document(doc, embedding_function=embedder)
results = storage.search_documents("research question", embedding_function=embedder)
```

A new table goes in a focused `*_store.py` module (SQL functions over an
open connection); `LiteStorage` creates the table and commits.

## Environment Variables

| Variable | Purpose | Required |
|----------|---------|----------|
| `ANTHROPIC_API_KEY` | Anthropic Claude API key | Yes (if using Claude) |
| `OLLAMA_HOST` | Ollama server URL | No (defaults to localhost:11434) |
| `NCBI_EMAIL` | Email for PubMed API | Recommended |
| `TOKENIZERS_PARALLELISM` | Set to "false" automatically | No |

## Common Tasks

### Adding a New Configuration Option

1. Add field to appropriate dataclass in `config.py`
2. Add default value as constant in `constants.py`
3. Update `to_dict()` and `from_dict()` methods
4. Add to `validate()` if validation needed

### Adding a New Agent

1. Create new file in `agents/` directory
2. Inherit from `LiteBaseAgent`
3. Set `TASK_ID` (add the task to `LLM_TASK_TYPES` in `constants.py`); keep prompts as module constants
4. Implement main method with docstring and type hints
5. Export in `agents/__init__.py`

### Adding a New GUI Tab

1. Create new file in `gui/` directory
2. Inherit from `QWidget`
3. Use signals for async communication
4. Create workers for long operations
5. Add tab in `app.py`

### Adding Audit Trail Support

1. Define signals in the source component (e.g., SystematicReviewTab)
2. Emit signals at appropriate workflow points
3. Connect signals in `app.py` to AuditTrailTab methods
4. Implement handler methods in AuditTrailTab

## File Organization Principles

- Keep modules focused and small
- Group related functionality in subpackages
- Put shared utilities in `utils.py`
- Put all constants in `constants.py`
- Put all exceptions in `exceptions.py`
- Put all data models in `data_models.py`

## Testing Expectations

- Tests go in `tests/` directory (flat)
- Use pytest fixtures for setup (`tests/conftest.py`)
- Test file names: `test_<module>.py`, or named for the rule pinned
- Test function names: `test_<behavior>`, stating the behaviour
- Never call a live service: use a local HTTP server
  (`tests/scripted_http_server.py`), real `requests` responses
  (`tests/http_responses.py`) or a stub client; live tests are marked
  `integration` and deselected by default
- For GUI tests, use the `qapp` fixture; never pump QtWebEngine in the shared
  `QApplication` (`tests/browser_rescue_harness.py` runs it in a subprocess)

## Related Documentation

- `golden_rules.md` - Complete coding standards (MUST READ)
- `general_golden_rules.md` - Swift/Kotlin standards
- `database-schema.md` - Database schema reference
- `../developer/guide.md` - Full developer guide
