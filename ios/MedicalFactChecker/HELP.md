# Medical Fact Checker - Help Guide

Welcome to Medical Fact Checker, an AI-powered tool for evaluating medical claims using peer-reviewed scientific literature from PubMed.

---

## Contents

- Overview
- Important Limitations
- Getting Started
- How It Works
- Understanding Your Results
- Settings Explained
- Cost Management
- Tips for Best Results
- Frequently Asked Questions
- Privacy & Data

---

## Overview

Medical Fact Checker helps you evaluate health-related claims by searching the world's largest biomedical literature databases (PubMed, and Europe PMC if you choose it) and using AI to analyze the evidence. Enter any medical statement or question, and the app will:

1. Convert your claim into an optimized search query
2. Retrieve relevant research abstracts
3. Check each paper for retraction, then score it for relevance
4. Extract key passages as citations, from the full text where you ask for it and it is available
5. Assess each study's transparency
6. Generate an evidence report with a verdict

**This app is a research tool, not a substitute for professional medical advice.** Always consult qualified healthcare providers for medical decisions.

---

## Important Limitations

### Abstracts First, Full Text Where Available

**By default this app analyzes publication abstracts, not full-text articles.** It reads a paper's full text only when you ask for it and the full text can be obtained.

**What this means:**
- Abstracts contain the key findings but not all the details
- Some nuances, methodology details, or subgroup analyses may be missed
- Turn on *Fetch Full Text for Top Papers* (see Settings Explained) to have the full text of the best-scoring papers read before citations are extracted. A paper with no full text available falls back to its abstract
- Full text comes only from sources that offer it, mostly open-access copies. Many papers have none
- Results provide a good overview but may not capture the complete picture
- For thorough systematic reviews, use our desktop application [BMLibrarian](https://github.com/hherb/bmlibrarian) or a manual literature review

### Document Limit and Research Completeness

**The default setting fetches only 20 documents per search batch.** This is designed to balance thoroughness with cost, but it may not capture all relevant literature on well-researched topics.

**Important considerations:**

- **Popular topics may have hundreds or thousands of relevant publications.** If you search for "vitamin D COVID" or "aspirin heart disease," there may be far more relevant studies than the 20 initially fetched.

- **Limited searches may yield biased results.** If you happen to fetch primarily studies that support (or refute) a claim, while many other studies exist with different conclusions, your report may not reflect the true state of the evidence.

- **You can always fetch more documents.** After initial scoring, the app will tell you how many relevant documents were found and offer to fetch more if the threshold isn't met. You can also use "Get More Evidence" after a report is generated.

- **More documents = higher cost.** Unless you're using free local models (Ollama), fetching and scoring more documents increases API costs. A typical 20-document search costs $0.01-0.03 with Claude Sonnet, but a comprehensive 200-document search could cost 10x more.

**Recommendation:** For casual fact-checking, the default 20 documents is usually sufficient. For important decisions or thorough research, consider increasing the batch size or fetching additional batches.

### Model Quality Matters

The quality and reliability of your results depend significantly on which AI model you use:

| Model Tier | Examples | Best For |
|------------|----------|----------|
| **Premium** | Claude Opus 4.5, GPT-5.2 | Thorough analysis, nuanced interpretation, complex claims |
| **Balanced** | Claude Sonnet 4.5, GPT-4o | Good balance of quality and cost for most use cases |
| **Fast/Cheap** | Claude Haiku 4.5, GPT-4o Mini, Llama 4 Scout | Quick checks, cost-conscious research, simple claims |
| **Free/Local** | Ollama models | Privacy-focused, no API cost, but may be less accurate |

**Our testing** has been done primarily with Anthropic's Claude models:
- **Claude Haiku** provides reliable results for most fact-checks at low cost
- **Claude Sonnet** offers better analysis quality at moderate cost (recommended)
- **Claude Opus** provides the most sophisticated analysis but at higher cost

Other providers work well but may have different strengths and weaknesses.

---

## Getting Started

### Initial Setup

1. **Accept the Disclaimer**: On first launch, read and accept the disclaimer about AI limitations
2. **Configure Your LLM Provider**: Go to Settings and select your AI provider
3. **Enter Your API Key**: Obtain an API key from your chosen provider and enter it
4. **Optional**: Configure PubMed email and budget limits

### Getting API Keys

| Provider | Where to Get Key |
|----------|------------------|
| Anthropic | [console.anthropic.com](https://console.anthropic.com) |
| OpenAI | [platform.openai.com](https://platform.openai.com) |
| DeepSeek | [platform.deepseek.com](https://platform.deepseek.com) |
| Groq | [console.groq.com](https://console.groq.com) |
| Mistral | [console.mistral.ai](https://console.mistral.ai) |
| Ollama | No key needed - runs locally on your Mac |

Two optional keys let the app read more full texts: a free CORE API key ([core.ac.uk/services/api](https://core.ac.uk/services/api)) and an Elsevier API key ([dev.elsevier.com](https://dev.elsevier.com)). Enter them in Settings > Full Text (on the Mac, Settings > PubMed).

### Quick Start

1. Enter a medical claim like "Vitamin D supplementation reduces respiratory infections"
2. Tap *Check Evidence*
3. Wait for the workflow to complete (typically 30-90 seconds)
4. Review the evidence report

---

## How It Works

### The Workflow Pipeline

Medical Fact Checker follows a six-step process:

#### Step 1: Query Conversion
Your natural language claim is converted into an optimized PubMed search query. The AI identifies key medical concepts and generates appropriate MeSH terms and keywords.

**Example:**
- Input: "Does omega-3 help with depression?"
- Generated query: `("Fatty Acids, Omega-3"[MeSH] OR omega-3[tiab]) AND ("Depression"[MeSH] OR depression[tiab]) AND hasabstract`

If the model gives no usable query (its answer was cut off or could not be read), the app searches the claim in its own words, in each database's own search syntax, and tells you so. Such a search often finds fewer studies. Another model, chosen in Settings, may write a usable query.

#### Step 2: Literature Search
The app searches PubMed's database of 36+ million biomedical citations, Europe PMC, or both (see Literature Search under Settings Explained). Results are fetched in batches (default: 20 per batch).

**What's searched:**
- Peer-reviewed journal articles
- Clinical trials and studies
- Systematic reviews and meta-analyses
- Case reports and series

#### Step 3: Retraction Check and Document Scoring
Before it is scored, every paper is checked against the Retraction Watch database and Crossref. Retracted papers are left out (see Retracted Papers under Understanding Your Results).

Each remaining document is scored for relevance on a 1-5 scale:

| Score | Meaning |
|-------|---------|
| **5** | Directly addresses the claim with strong evidence (supporting OR refuting) |
| **4** | Highly relevant with substantial information |
| **3** | Moderately relevant with useful related information |
| **2** | Marginally relevant, tangentially related |
| **1** | Not relevant to the claim |

**Note:** Evidence that *refutes* a claim is equally valuable as evidence that supports it. A study showing negative results is highly relevant if it directly addresses your question.

**Optional: Embedding Scores**
When enabled, documents also receive an on-device semantic similarity score using Apple's NLEmbedding. This provides a second opinion on relevance at no additional cost.

#### Step 4: Citation Extraction
For documents meeting the relevance threshold (default: score 3+), the AI extracts 1-2 key passages that:
- Directly address the claim
- Contain specific findings or data
- Note whether findings SUPPORT, REFUTE, or are NEUTRAL toward the claim
- Identify study type (RCT, systematic review, cohort, etc.)
- Capture sample size when available

With *Fetch Full Text for Top Papers* turned on, the full text of papers scored 4 or higher (adjustable in Settings) is fetched first, and citations are read from it. Long articles are read in full, in overlapping sections.

#### Step 5: Transparency Analysis
Each relevant study is assessed for transparency: its funding, conflicts of interest, data availability and trial registration. The report explains any high-risk rating. A rating made without the study's full text is marked as of limited certainty, and one that would be high only because the full text could not be searched is shown as "Unassessed".

#### Step 6: Report Generation
All citations are synthesized into an evidence report featuring:
- A **verdict** (Supported, Partially Supported, Not Supported, etc.)
- A **summary** of key findings (2-3 sentences)
- A **detailed report** discussing the evidence
- **References** with links to original PubMed articles

### Smart Search

If the initial search doesn't find enough relevant documents, the app can automatically try alternative search strategies:
- Different synonyms or medical terms
- Broader or narrower search scopes
- Separate queries for comparison questions (e.g., "Drug A vs Drug B")

If the model declines to write alternative queries, or its answer is cut off, smart search runs none of them and says why.

### Every Search Query

The fact-check, report and history screens list every search query a fact check ran: the initial query, smart search's alternatives ("Alternative 1", "Alternative 2", ...), and the initial query asked of another database when you fetch more evidence from it. Tap the query, or *Show all*, to unfold the list. Each query shows how many documents it added, how many of those were relevant, how many are not scored yet, and how many matches its database reported, for example "12 found · 4 relevant · 1,250 matches". When PubMed and Europe PMC were both searched, the form of the query Europe PMC was asked is shown too. Printed and PDF reports list the queries as well. A session saved by an earlier version lists its initial query and its alternatives, with counts only where they are known.

### Getting More Evidence

After a report is generated, you can tap *Get More Evidence* to:
- Fetch additional documents from PubMed or Europe PMC, or, once the original query has found all it can, run a fresh round of smart search
- Score and extract citations from new documents
- Regenerate the report with all accumulated evidence

With the same claim still entered, the *Check Evidence* button becomes *Find More Evidence*, which does the same.

This is useful when you want a more comprehensive review or when initial results seem incomplete.

### Getting More Full Text

- Once a report is written, *Retry Full Text Fetching* appears when papers that should have their full text read have none, or have a full text the report has not used yet. It fetches their full text again and redoes the analysis with any that arrive.
- *Upload Full Text*, on the card of a paper whose text the app cannot read, lets you supply the paper yourself: a PDF, HTML, Markdown or plain-text file.
- A downloaded PDF that turns out to be another article is refused.

---

## Understanding Your Results

### Verdicts

| Verdict | Meaning |
|---------|---------|
| **Supported** | Strong, consistent evidence supports the claim |
| **Partially Supported** | Some evidence supports the claim, but with caveats or limitations |
| **Not Supported** | Evidence contradicts or does not support the claim |
| **Insufficient Evidence** | Not enough relevant studies found to evaluate the claim |
| **Conflicting Evidence** | Studies show mixed results - some support, some refute |

### Evidence Hierarchy

The report considers study quality when weighing evidence. From strongest to weakest:

1. **Systematic reviews & meta-analyses** - Synthesize multiple studies
2. **Randomized controlled trials (RCTs)** - Gold standard for interventions
3. **Cohort studies** - Prospective > retrospective
4. **Case-control studies** - Compare cases to controls
5. **Case reports/series** - Individual or small group observations
6. **Narrative reviews/expert opinion** - Qualitative summaries

A single high-quality RCT can outweigh multiple observational studies. The report notes when evidence quality varies.

### Retracted Papers

Retracted papers never count as evidence. They are left out before scoring, counted, and named in the report. Papers under an expression of concern are kept and flagged. A badge shows a paper's status: RETRACTED, CONCERN, or NOT CHECKED when no check could be made. A check that fails or is stopped never reads as "not retracted", and a paper PubMed itself marks as retracted is still left out.

A saved report says when its papers were last checked. *Check again* checks them again, and can be stopped at any time. The app keeps its own copy of the Retraction Watch database and refreshes it on its own, over Wi-Fi or another unmetered network.

### Reading Citations

Citations in reports use the format: `[Author, Year](doc:pmid-12345678)`

Tap any citation to:
- View the document details
- Read the full abstract
- Open the original PubMed article in your browser

### Reference Section

Each report ends with a numbered reference list in academic format:
```
1. Smith et al. (2023). Study Title. Journal Name. PMID: 12345678
```

### Open in StudyAnalyzer (Mac)

When StudyAnalyzer is installed, the full-text viewer has an *Open in StudyAnalyzer* button. It hands the paper to StudyAnalyzer with what StudyAnalyzer cannot fetch itself: the paper library's JATS file when there is one; only the paper's identifiers when its text came from JATS and the Mac is online, since StudyAnalyzer can then fetch it; otherwise the PDF, the text or the HTML; and only the identifiers when there is none of these. An abstract is never sent as the paper's text. A message names any source passed over, a text known to be incomplete, or a failed send. The app keeps no lasting copy: the file it hands over is temporary, and is deleted once it is a day old, the next time you send a paper.

---

## Settings Explained

### LLM Provider

Choose your AI provider for analysis:

| Provider | Notes |
|----------|-------|
| **Anthropic** | Recommended. Claude models tested extensively with this app |
| **OpenAI** | GPT models, widely used and reliable |
| **DeepSeek** | Cost-effective option with good quality |
| **Groq** | Fast inference with Llama models |
| **Mistral** | European provider with strong models |
| **Ollama** | Free, local - runs on your Mac (no API cost) |
| **Custom** | Any OpenAI-compatible API endpoint |

### Model Selection

After choosing a provider, select a specific model. Models are fetched automatically from the provider's API when you enter an API key.

**Recommendations:**
- **For quality**: Claude Opus 4.5, GPT-5.2
- **For balance**: Claude Sonnet 4.5, GPT-4o (recommended for most users)
- **For cost**: Claude Haiku 4.5, GPT-4o Mini, Llama 4 Scout

### Search Settings

#### Literature Search (default: PubMed)
Choose which database to search: PubMed, Europe PMC, or both. Europe PMC includes additional European sources and preprints. *Include Preprints* adds preprints to Europe PMC searches; preprints are not peer-reviewed. On the Mac this is in Settings > Search.

#### Batch Size (5-50, default: 20)
How many documents to fetch per PubMed batch. Higher values provide more thorough searches but cost more.

- **5-10**: Quick checks, cost-conscious
- **20**: Good balance for most topics (default)
- **30-50**: Thorough research on important topics

#### Minimum Relevant Documents (1-20, default: 5)
The app will offer to fetch more documents if fewer than this many relevant papers are found.

#### Minimum Score Threshold (1-5, default: 3)
Documents must score at or above this level to be considered "relevant":

| Threshold | Meaning |
|-----------|---------|
| 1 - Any | Include all documents (not recommended) |
| 2 - Low | Include marginally relevant documents |
| 3 - Moderate | Include moderately relevant documents (default) |
| 4 - High | Only highly relevant documents |
| 5 - Very High | Only directly relevant documents |

### Scoring Methods

#### Enable Embedding Scoring (default: Off)
When enabled, documents receive two scores:
1. **LLM Score**: AI-based relevance assessment (costs API tokens)
2. **Embedding Score**: On-device semantic similarity (free)

Embedding scoring uses Apple's NLEmbedding and HyDE (Hypothetical Document Embedding) for improved accuracy. This allows you to compare AI scoring with on-device scoring and catch any discrepancies.

### Full Text

#### Fetch Full Text for Top Papers (default: Off)
When on, the app fetches the full text of papers scored at or above *Fetch Full Text From Score* (default: 4, never below the minimum score threshold) before extracting citations and analysing transparency. This is slower, and uses more tokens per paper. Papers with no full text available fall back to the abstract. On the Mac this is in Settings > LLM.

Full text is looked for at Europe PMC, PubMed Central's open-access collection, Unpaywall, OpenAlex and publishers' websites. With your own keys, the app also asks CORE (free key) and Elsevier (for Elsevier articles; subscribed ones only from your institution's network). The keys are entered here; on the Mac, in Settings > PubMed.

### Budget Limits

#### Per-Run Limit (default: $1.00)
Maximum spending for a single fact-check. The workflow stops if this limit is reached.

#### Monthly Limit (default: $10.00)
Maximum monthly spending across all fact-checks. Tracked automatically and resets at the start of each month.

View your current monthly usage and reset it in Settings if needed.

### PubMed API (Optional)

#### Email (recommended)
Providing an email helps NCBI identify your requests. They may contact you if there are issues.

#### NCBI API Key (optional)
Increases your rate limit for PubMed queries. Get one free at [NCBI](https://www.ncbi.nlm.nih.gov/account/).

### Paper Library (Mac)

Settings > Library lets you choose a folder for a paper library shared with the other apps that use one, such as StudyAnalyzer. Choose an empty folder to start a new library, or a folder that already holds one. A folder of your own files is refused. The app remembers the folder between launches. If the folder cannot be reached (an unplugged drive, a folder moved to the Trash), the setting says why. Nothing in the library is ever deleted automatically. The library records which apps use each file, as "MedicalFactChecker on" followed by your Mac's name.

When you fetch a full text, the app first looks in the library, and keeps the papers it downloads there: the PDF, or the JATS XML it reads. If the library cannot be reached, a new paper stays in the app, and the paper's full-text view says so. It moves into the library by itself once the library can be reached again.

**Papers the app kept before.** The PDFs and JATS files the app's documents already use can be moved into the library. When you choose a library, tick *Move the N files kept in this app into the chosen folder* first; once a library is set, *Move N Files Kept in This App Into the Library* does the same (N is the number of files). The app removes its own copy of a file only after reading the file back from the library. A file that could not be moved stays in the app, and the setting names it and says why.

**Another folder.** *Choose Another…* switches to another library folder. Tick *Copy the N files this app uses into the new folder when choosing another* first to bring the papers along. The old folder is not changed. A paper not copied stays in the old folder, and its full-text view says to choose that folder again to read it.

**Stopping.** *Stop Using This Library…* drops the setting and leaves the folder and its papers as they are. Before you confirm with *Stop Using*, you can tick *Copy the N files this app uses back into this app*, so the app can still read them. Without the copy, a paper whose file is in the library says that its file is in a library this app no longer uses.

**Clearing the library.** *Show the Library's Papers* lists the papers in the library, each with its size and the apps that use its files. *Remove Paper…* or *Remove File…* deletes it from the folder after you confirm. The confirmation names any other app still using it; those apps will report it missing and will not download it again. A document in this app that read a removed file then says its file was removed; what it already holds (its text, summaries and reports) stays.

### MANTA Server (Mac)

Settings > LLM > MANTA server URL is for comparing a local MANTA model with your LLM. It is empty, and so off, by default. With the address of a MANTA server running on this Mac, such as `http://127.0.0.1:8765`, every paper the LLM scores is also sent to that server in the background: the claim, the paper's title, abstract and identifiers, the LLM's score and model, and the paper's PubMed indexing. MANTA's judgement, or why there was none, is stored with the paper. The fact check and its report do not change, and scoring never waits for MANTA or fails because of it. Only a localhost address (`127.0.0.1` or `localhost`) is accepted; any other address leaves MANTA off.

---

## Cost Management

### Understanding Costs

Costs are based on tokens processed by the AI:
- **Input tokens**: The text sent to the AI (your claim, document abstracts and full texts, prompts)
- **Output tokens**: The AI's responses (scores, citations, reports)

Models that think before they answer (such as Claude Haiku 5.5) are billed for their thinking as output tokens too, so a call can cost more than its short answer suggests. Reading full texts also costs more per paper than reading abstracts.

Each kind of request has a limit on the length of its answer. An answer that reaches its limit is asked again with a larger limit (see the questions below), and every try is billed. You pay only for the tokens the model generates, not for the limit.

Costs vary by model - see Settings > View Model Pricing for current rates.

### Typical Costs

| Scenario | Approximate Cost |
|----------|------------------|
| Quick check (20 docs, Claude Sonnet) | $0.01 - $0.03 |
| Quick check (20 docs, GPT-4o Mini) | $0.001 - $0.003 |
| Thorough review (100 docs, Claude Sonnet) | $0.05 - $0.15 |
| Comprehensive search (200+ docs, Claude Opus) | $0.50 - $1.00+ |

### Minimizing Costs

1. **Use cheaper models** for initial screening (Haiku, GPT-4o Mini)
2. **Start with smaller batch sizes** and fetch more only if needed
3. **Use Ollama** for free local inference (requires Mac)
4. **Set budget limits** to prevent surprises
5. **Enable embedding scoring** to supplement (not replace) LLM scoring at no extra cost

### Free Option: Ollama

Run AI models locally on your Mac at no API cost:

1. Install Ollama: [ollama.ai](https://ollama.ai)
2. Download a model: `ollama pull llama3.2` or `ollama pull mistral`
3. Select "Ollama" as your provider in Settings
4. Enter the model name you downloaded

**Trade-offs:**
- No API costs
- AI processing stays on your own computer (searches and full-text lookups still go to the services named under Privacy & Data)
- The app sizes Ollama's context window for each request to fit what it sends, so a long text is not silently cut short
- May be slower or less accurate than cloud models
- Requires a Mac with sufficient RAM (8GB+ recommended)

---

## Tips for Best Results

### Writing Good Claims

**Be specific:**
- Good: "Does vitamin D supplementation reduce respiratory infections in adults?"
- Less good: "Is vitamin D good for health?"

**State claims clearly:**
- Good: "Metformin reduces cardiovascular mortality in type 2 diabetes"
- Less good: "Tell me about metformin"

**For comparisons, be explicit:**
- Good: "Is lisinopril more effective than amlodipine for blood pressure control?"
- Less good: "Blood pressure medications comparison"

### Interpreting Results Carefully

1. **Check the source quality** - Systematic reviews carry more weight than case reports
2. **Consider sample sizes** - Larger studies are generally more reliable
3. **Note conflicting evidence** - Medical science often has nuanced findings
4. **Read the cited passages** - The AI's summary may miss nuances
5. **Review original abstracts** - Tap citations to see full context

### When to Fetch More Evidence

Consider fetching more evidence when:
- The report indicates "Insufficient Evidence"
- You see "Conflicting Evidence" and want more clarity
- The topic is well-researched but few documents were found
- You need a comprehensive review for an important decision

### When to Use Premium Models

Use higher-quality (more expensive) models when:
- The claim involves complex medical reasoning
- You need nuanced interpretation of conflicting evidence
- The topic involves recent or evolving research
- You're making important decisions based on the results

---

## Frequently Asked Questions

### Why didn't the app find any relevant papers?

**Possible reasons:**
- The topic may have limited published research
- The search terms may need refinement (try rephrasing)
- The claim may be too specific or novel
- PubMed may not cover all medical literature (try specialized databases)

**Try:**
- Rephrasing with different medical terms
- Making the claim more general
- Searching for related topics

### Why do I get different results each time?

- AI models have some randomness in their responses
- New publications may appear in PubMed
- Smart search may generate different alternative queries
- The order of documents from PubMed may vary

Results should be broadly consistent, but minor variations are normal.

### Can I trust the verdict?

The verdict is an AI's interpretation of the available evidence. You should:
- Review the cited passages yourself
- Consider the quality and quantity of evidence
- Consult healthcare professionals for medical decisions
- Use this as a starting point, not a definitive answer

### Why is embedding scoring optional?

Embedding scoring runs entirely on your device and is free, but:
- It measures semantic similarity, not true relevance
- It may miss nuances that LLM scoring catches
- It's useful as a "second opinion" but not a replacement for LLM scoring

Enable it if you want to compare scoring methods or catch potential AI errors.

### Why did a step fail with "reached its token limit"?

Each request to the AI model has a limit on the length of its answer. An answer that reaches its limit is incomplete, so the app asks again with twice the limit, up to three times. If the answer is still cut off, no part of it is used: the step fails with an error that names the limit and quotes the cut answer. The quote often shows the cause, such as a model repeating itself, or thinking that never ends. Try another model in Settings.

If asking again fails for another reason (for example, the provider cannot be reached), the error says that first.

When this happens to the conversion of your claim into a search query, the app searches the claim in its own words instead and tells you so (see Query Conversion under How It Works). When it happens to smart search, none of the cut answer's queries are run.

### What does "The model declined to answer" mean?

The model refused the request. It is not asked again, since it would most likely refuse again. When smart search is refused, it is marked as tried, so it is not asked and paid for again. Try another model in Settings.

### What happens to my data?

- All data is stored locally on your device (and in your iCloud account, if you turn on iCloud sync)
- API calls send your claims and the articles' abstracts and full texts to your chosen provider
- Searches go to PubMed or Europe PMC; full-text sources and retraction checks receive the articles' identifiers
- No data is collected by the app developers
- Use Ollama to keep AI processing on your own computer

See the Privacy Policy in Settings for complete details.

### How do I delete my data?

- Swipe left on any session in History to delete it (on the Mac, delete it in History)
- *Clear All Report Data* in Settings > About deletes every session, document and report
- Reset monthly usage in Settings > Budget Limits
- Papers in a paper library folder (Mac) stay in that folder: remove them in Settings > Library, or in the Finder
- Uninstall the app to remove all local data

---

## Privacy & Data

### What Data Stays on Device
- All session history and reports (also kept in your own iCloud account if you turn on iCloud sync)
- Your settings and preferences
- API keys (stored in iOS/macOS Keychain)
- Usage tracking data
- Full texts you upload
- Paper library (Mac): the papers in the folder you choose
- Papers handed to StudyAnalyzer (Mac): a temporary file on your Mac (see Open in StudyAnalyzer)

### What's Sent to External Services

**To your LLM provider (Anthropic, OpenAI, etc.):**
- Your medical claims
- Document abstracts and full texts being analyzed (including files you upload)
- Generated queries and prompts

**To PubMed (NCBI) and Europe PMC:**
- Search queries
- Your configured email (if provided), to NCBI only

**To full-text sources and retraction and transparency checks** (Europe PMC, PubMed Central's open-access collection, Unpaywall, OpenAlex, CORE and Elsevier with your keys, publishers' websites, Crossref, ClinicalTrials.gov):
- The articles' identifiers (DOI, PubMed ID, PMC ID) and trial registration numbers
- Your configured email, to Crossref, Unpaywall and OpenAlex
- Your CORE key only to CORE, and your Elsevier key and institutional token only to Elsevier

**To a MANTA server (Mac, only if you set one):**
- Each scored paper's details and the LLM's score, sent only to a server on this Mac

**Collected by the app developers:**
- Nothing. No analytics, tracking, or data collection.

### For Maximum Privacy

Use **Ollama** as your provider:
- All AI processing happens locally on your own computer
- Only searches, article identifiers and the lookups above are sent externally; the text of your claim goes no further than the search query
- No API keys or cloud accounts needed

---

## Need More Help?

- **GitHub Issues**: [github.com/hherb/bmlibrarian_lite/issues](https://github.com/hherb/bmlibrarian_lite/issues)
- **BMLibrarian (full version)**: [github.com/hherb/bmlibrarian](https://github.com/hherb/bmlibrarian)

---

*Medical Fact Checker v1.9.1 - December 2026*
