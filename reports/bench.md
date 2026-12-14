# Retrieval latency benchmark

Measured 2026-12-14T13:24:01+05:30 with `finextract bench`. No LLM calls. 20 filings, 8,917 chunks, 200 queries (every field query for every filing), top-k=6. Embedding model `sentence-transformers/all-MiniLM-L6-v2` on CPU.

**Machine:** Intel(R) Core(TM) Ultra 5 125H, 18 logical CPUs, 15.5 GB RAM, Windows-11-10.0.26300-SP0; Python 3.14.0, numpy 2.5.5, torch 2.15.0+cpu (14 threads), sentence-transformers 6.3.0.

## Per query (n = 200 queries each)

| Retriever | p50 ms | p95 ms | mean ms | max ms |
|---|---|---|---|---|
| BM25 | 13.88 | 28.29 | 14.88 | 39.13 |
| Embeddings (incl. query encoding) | 38.21 | 55.52 | 39.95 | 83.44 |
| Hybrid RRF | 65.16 | 92.30 | 65.64 | 178.73 |

## Per filing index (n = 20 filings each)

| Index | Build p50 ms | Build p95 ms | Build total s | Cold load p50 ms | Cold load p95 ms | Cold load total s | Speed-up (total) |
|---|---|---|---|---|---|---|---|
| BM25 | 119.8 | 206.9 | 2.68 | 61.14 | 98.93 | 1.243 | 2.2x |
| Embeddings | 18,697.1 | 30,888.6 | 413.61 | 39.18 | 43.96 | 0.752 | 549.7x |

Model load (once per process, not in the table): 2.82 s. Build includes saving to the cache; cold load reads the index back with a new cache object (the OS file cache may be warm). Whole benchmark: 470.8 s.
