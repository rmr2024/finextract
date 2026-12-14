# finextract


https://github.com/user-attachments/assets/2142f9c1-51d1-47bc-b8e0-379ea4fafe9f


A benchmark and pipeline for extracting financial figures from SEC 10-K filings with LLMs, and for
measuring exactly how the extraction fails.

**Key finding.** When gpt-oss-120b gets a figure wrong, it usually quotes a real line from the filing
and then *miscopies the number*: one digit changed, or the decimals dropped. That covers 11 of its 15
wrong answers across dev and test. Of 90 answers, only 1 quote matched no filing line: a figure the
model computed from two real lines, which verify rejected. Snap-to-source verification is deterministic, offline and makes no extra LLM call: it re-reads
the number from the real filing line. That fixes these copying errors, taking held-out exact accuracy
from 75.0% to 84.1% with 0 correct answers broken.

![Dashboard: per-field values, labels and source lines for a verified run](docs/dashboard.png)

## Results

Exact match after scale against XBRL labels. n = 44 labeled fields per set, so one field is about
2.3 points and the 95% interval is roughly ±11 points.

| Extractor | Dev exact | Dev coverage | Dev confident-wrong | **Test exact** | Test coverage | Test confident-wrong |
|---|---|---|---|---|---|---|
| Heuristic (table-row regex) | 68.2% | 77.3% | 11.8% | 59.1% | 84.1% | 29.7% |
| gpt-oss-120b | 81.8% | 95.5% | 14.3% | 75.0% | 95.5% | 21.4% |
| gpt-oss-120b + verify | 93.2% | 95.5% | 2.4% | **84.1%** | 95.5% | 11.9% |

- **Dev** is AAPL MSFT KO NKE CAT, used for all tuning. **Test** is JNJ WMT HD MCD ORCL, held out
  until the method was frozen.
- *Confident-wrong* is the share of answers given that are not an exact match.
- *Ungrounded* (the answer's quote isn't in the filing, or doesn't contain the number) was 14.3% for
  raw gpt-oss on both sets, and 0% after verify.
- Test errors were inspected only after the test set was final.

**What's left on test after verify:**
- 5 grounded-but-wrong answers:
  - 3 wrong line items: consolidated versus attributable to the parent (ORCL equity, WMT net income,
    WMT equity);
  - 1 verify tie-break that picked the prior-year column (WMT EPS, where the model dropped its
    decimals);
  - 1 label whose XBRL tag fallback doesn't match the field definition (HD long-term debt).
- 2 missing answers.

The full breakdown is in [docs/DEVLOG.md](docs/DEVLOG.md), and a plain-language write-up is in
[docs/WRITEUP.md](docs/WRITEUP.md).

## Retrieval

Retrieval-only benchmark, no LLM (`finextract retrieval-eval --split dev --retriever hybrid`). A chunk
is relevant if a table cell equals the gold value after the verifier's normalisation. Percentages are
truncated. The retriever was chosen on dev only, then test5 and test15 were each run once.

| Split | Retriever | Recall@4 | Recall@6 | MRR@10 |
|---|---|---|---|---|
| dev | BM25 | 95.4% (42/44) | 95.4% (42/44) | 0.826 |
| dev | embeddings | 63.6% (28/44) | 77.2% (34/44) | 0.532 |
| dev | hybrid (RRF) | 93.1% (41/44) | 100.0% (44/44) | 0.843 |
| test5 | BM25 | 95.4% (42/44) | 95.4% (42/44) | 0.839 |
| test5 | embeddings | 70.4% (31/44) | 81.8% (36/44) | 0.612 |
| test5 | hybrid (RRF) | 95.4% (42/44) | 97.7% (43/44) | 0.871 |
| test15 | BM25 | 88.3% (121/137) | 89.7% (123/137) | 0.773 |
| test15 | embeddings | 64.2% (88/137) | 72.2% (99/137) | 0.507 |
| test15 | hybrid (RRF) | 88.3% (121/137) | 91.9% (126/137) | 0.757 |

- **Embeddings alone (all-MiniLM-L6-v2) are worse than BM25 everywhere.**
- **Hybrid** (Reciprocal Rank Fusion of BM25 and embeddings, k=60, times table_boost) wins at
  recall@6: +2, +1 and +3 fields on dev, test5 and test15.
- **At k=4, which the LLM runs use, hybrid only ties BM25 on test.** Its MRR is lower on test15.
- **The gain is 1–3 fields, small at n=44.** BM25 stays the default; use `--retriever hybrid` with
  `--k 6`.

The full table, including recall@3 and @10, is in
[reports/retrieval_comparison.md](reports/retrieval_comparison.md).

## Latency

Indexes are saved to `data/cache/index/<SHA-256 of the filing text>/` and loaded on later runs. An
entry is rebuilt if the chunks, the BM25 parameters or the format version change. Measured with
`finextract bench` (no LLM calls) over all 20 filings (8,917 chunks), on an Intel Core Ultra 5 125H
(18 logical CPUs, 15.5 GB RAM), Windows 11, Python 3.14, torch 2.15 CPU, all-MiniLM-L6-v2.

| Retriever | Query p50 | Query p95 | n |
|---|---|---|---|
| BM25 | 13.9 ms | 28.3 ms | 200 queries |
| Embeddings (incl. query encoding) | 38.2 ms | 55.5 ms | 200 queries |
| Hybrid RRF | 65.2 ms | 92.3 ms | 200 queries |

| Index, per filing | Build p50 | Build p95 | Cold load p50 | Cold load p95 | n |
|---|---|---|---|---|---|
| BM25 | 119.8 ms | 206.9 ms | 61.1 ms | 98.9 ms | 20 filings |
| Embeddings | 18.7 s | 30.9 s | 39.2 ms | 44.0 ms | 20 filings |

- **The embedding cache is the one that matters.** Encoding all 20 filings takes 414 s; loading
  them takes 0.75 s.
- **The BM25 cache saves only about half.** 2.68 s to build all 20 versus 1.24 s to load, because
  loading the stored token counts from JSON costs about as much as re-tokenising.
- "Cold load" means a new cache object reads the files; the OS file cache may still have been warm.
  Loading the model once takes 2.8 s, which is not included above. Full numbers are in
  [reports/bench.md](reports/bench.md).

## Architecture

```mermaid
flowchart LR
    subgraph Ingest
        E[SEC EDGAR] --> H[10-K HTML]
        E --> X[XBRL company facts]
    end
    H --> T["Text + table rows<br/>(hidden iXBRL removed,<br/>scale hints carried forward)"]
    T --> C[Line-safe chunks]
    C --> R["Retrieval per field<br/>BM25 / embeddings / hybrid"]
    R --> M{"Extractor<br/>heuristic / LLM"}
    M --> P["value + scale + quote"]
    P --> V["verify: snap to source<br/>(offline, no LLM)"]
    X --> L[labels.csv]
    P --> EV[Evaluator]
    V --> EV
    L --> EV
    EV --> REP[Reports]
    EV --> DB[(SQLite)]
    DB --> API[FastAPI] --> UI[Dashboard]
```

1. **Retrieve.** Filings are flattened to text, with each table row on one line. A table's
   "(In millions)" header is carried into every chunk that needs it. BM25 picks the top-k chunks for
   each field.
2. **Extract.** The extractor returns `{value, scale, quote}`, where the quote must be the exact
   filing line the number came from. Prompts are versioned and hashed, and `--resume` refuses to mix
   them.
3. **Ground and verify.** The evaluator checks the quote against the filing. `verify` fuzzy-matches
   the quote to the real line (ratio of at least 0.85 and the same row label), then takes the column
   whose digits are closest to the model's number. If it can't find a match, it returns no answer
   rather than a guess.
4. **Score.** Every answer gets an error class: `correct`, `near_miss`, `scale_error`, `sign_error`,
   `wrong_period`, `wrong_other` or `missing`.

## Limitations

- **This benchmarks a method, not a product.** XBRL already tags these 10 fields, which is exactly
  why XBRL can serve as ground truth. The method is aimed at documents *without* tags.
- **The sample is small.** 5 + 5 filings and 44 labeled fields per set, with roughly ±11 points of
  noise. The dev rules were tuned on dev, so dev's numbers are optimistic; test's 84.1% is the honest
  figure.
- **0% ungrounded after verify holds by construction.** Every verified value is read from a real
  filing line. It shows the numbers are traceable, not that they are correct.
- **Confident-wrong is the remaining risk.** Verify cannot fix a real but wrong line, such as
  consolidated net income where the attributable figure was wanted.
- **Labels are only partly hand-checked.** 15 labels were checked against the filings, with 0
  mismatches, and one more label problem turned up during error analysis (HD). XBRL is the filer's own
  tagging, not an audit.
- **One model was tested at length.** gpt-oss-120b ran via a free hosted tier. Local Ollama models
  were too slow on CPU for the full benchmark.

## Quick start

```bash
pip install -e ".[dev]"
pytest                      # offline test suite (83 tests)
finextract demo             # whole pipeline on a bundled synthetic filing, no keys or network
```

**Benchmark** on real filings:

```bash
export SEC_USER_AGENT="Your Name you@example.com"   # SEC requires a contact; requests are rate-limited
finextract download --tickers AAPL MSFT KO NKE CAT
finextract label                                     # data/labels.csv from XBRL
finextract extract --provider heuristic --run dev_heuristic
finextract evaluate --run dev_heuristic              # reports/dev_heuristic.md + _items.csv

# any OpenAI-compatible endpoint (local Ollama, Groq, ...); or --provider anthropic
export OPENAI_BASE_URL=https://api.groq.com/openai/v1 OPENAI_API_KEY=...
export FINEXTRACT_MIN_INTERVAL=25 FINEXTRACT_REASONING_EFFORT=low
finextract extract --provider openai --model openai/gpt-oss-120b --k 4 --workers 1 --resume --run dev_gptoss
finextract verify --run dev_gptoss                   # writes dev_gptoss_verified, offline
finextract evaluate --run dev_gptoss_verified
```

On Windows PowerShell, use `$env:NAME="value"` instead of `export`.

Useful settings:
- `--resume` continues a run after a crash or a rate-limit stop.
- `FINEXTRACT_PROMPT_VERSION` selects the prompt wording (v1 or v2).
- `FINEXTRACT_TIMEOUT` sets the request timeout.
- `FINEXTRACT_MAX_WAIT` caps the wait after a 429 before the run stops.

**Service and dashboard:**

```bash
pip install -e ".[embed]"                            # optional: embed / hybrid retrievers
finextract retrieval-eval --split dev --retriever hybrid

pip install -e ".[api]"
finextract import --run dev_gptoss_verified          # load a run + labels into data/finextract.db
finextract serve                                     # http://127.0.0.1:8000/  (docs at /docs)
```

The dashboard lets you pick a run and a filing. Each field then shows the extracted value, the
label, a correct/wrong badge, and the filing line the value came from.

| Endpoint | Purpose |
|---|---|
| `GET /runs`, `GET /runs/{run}/summary` | Runs and their metrics |
| `GET /runs/{run}/filings[/{id}]` | Per-filing fields: value, label, error class, quote, source line |
| `POST /extract` + `GET /jobs/{id}` | Re-run one downloaded filing as a background job |

Service behaviour:
- `POST /extract` uses the heuristic unless an LLM provider's environment variables are already set.
- `serve` binds 127.0.0.1 by default, because the API has no authentication.
- Docker: `docker build -t finextract .`, then
  `docker run -p 127.0.0.1:8000:8000 -v "$PWD/data:/app/data" finextract`.

## Project layout

```
src/finextract/
  edgar.py      SEC client (rate-limited, cached)        labels.py    XBRL ground truth
  textproc.py   HTML -> text, tables, chunking           retrieve.py  BM25 (no dependencies)
  embed_retrieve.py  embedding + hybrid retrievers      retrieval_eval.py  recall@k / MRR benchmark
  index_cache.py  on-disk indexes keyed by filing hash  bench.py     latency benchmark
  llm.py        heuristic / Anthropic / OpenAI-compatible extractors, prompt versions
  extract.py    pipeline, grounding, resume              verify.py    snap-to-source
  evaluate.py   metrics + error classes                  store.py     SQLite store
  api.py        FastAPI service + static/index.html dashboard
tests/          offline tests (pipeline, verify, rate limits, resume, API, index cache, bench)
docs/           DEVLOG.md (stage-by-stage results), WRITEUP.md
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). In short: `pip install -e ".[dev,api]"`, keep `pytest`
green, and don't run SEC downloads or LLM calls in tests.

## Future work

- **An open benchmark and leaderboard.** Publish the labeled set and a scoring harness so other
  extractors can be compared on exact match, coverage and confident-wrong.
- **Untagged documents.** Apply the method to earnings press releases and other filings without XBRL,
  where it is actually needed.
- **Concept checks.** Reject lines whose label doesn't fit the field definition, such as consolidated
  versus attributable figures, which are the main errors left.
- **Extraction with hybrid retrieval.** Measure end to end at `--k 6` on test5, with the same model and prompt as `test5_gptoss_v1`.

The technical roadmap is in [ROADMAP.md](ROADMAP.md), and release history in
[CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE). Filing data comes from SEC EDGAR, which is public. The bundled sample
company is fictional.
