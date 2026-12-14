"""Retrieval latency benchmark: index build, cold load, and query latency. No LLM is called.

    finextract bench                # all filings in data/filings.jsonl, every field query

For every filing it measures, with time.perf_counter:

- **build**: BM25 from the chunks (tokenise + statistics), and the embedding index (encode every
  chunk with the sentence-transformers model, already loaded), each saved to a fresh temporary
  cache directory;
- **cold load**: the same indexes read back from that directory by a new IndexCache, so nothing
  comes from process memory (the OS file cache may still be warm; this is not a cold-disk number);
- **query latency**: one search per (filing, field) query, top-k=6, for BM25, embeddings (which
  includes encoding the query) and hybrid RRF. One unmeasured warm-up query per retriever.

The model load itself is timed once and reported separately. Results go to reports/bench.md and
reports/bench.json, with the machine they were measured on.
"""
import functools
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .config import FIELDS
from .index_cache import IndexCache, text_hash
from .retrieve import BM25
from .textproc import chunk_text, load_filing_text

MIN_QUERIES = 200
RETRIEVERS = ("bm25", "embed", "hybrid")


def percentile(xs, q):
    """Linear-interpolated percentile (same as numpy's default), q in [0, 100]."""
    s = sorted(xs)
    if not s:
        return float("nan")
    pos = (len(s) - 1) * q / 100
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def summarize(xs_s):
    """Seconds in, milliseconds out."""
    ms = [x * 1000 for x in xs_s]
    return {"n": len(ms), "p50_ms": percentile(ms, 50), "p95_ms": percentile(ms, 95),
            "mean_ms": statistics.fmean(ms) if ms else float("nan"), "max_ms": max(ms) if ms else float("nan"),
            "total_ms": sum(ms)}


@functools.lru_cache(maxsize=1)
def _windows_cpu_name():
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "(Get-CimInstance Win32_Processor | Select-Object -First 1).Name"],
                             capture_output=True, text=True, timeout=20, check=False)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _total_ram_gb():
    try:
        if sys.platform == "win32":
            import ctypes

            class MEMSTAT(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MEMSTAT()
            m.dwLength = ctypes.sizeof(MEMSTAT)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return round(m.ullTotalPhys / 2**30, 1)
        if Path("/proc/meminfo").exists():
            kb = int(Path("/proc/meminfo").read_text().split("MemTotal:")[1].split()[0])
            return round(kb / 2**20, 1)
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, check=False)
            return round(int(out.stdout) / 2**30, 1)
    except (OSError, ValueError, IndexError, AttributeError, subprocess.SubprocessError):
        pass
    return None


def machine_info():
    cpu = None
    if sys.platform == "win32":
        cpu = _windows_cpu_name()
    elif Path("/proc/cpuinfo").exists():
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    elif sys.platform == "darwin":
        out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                             check=False)
        cpu = out.stdout.strip() or None
    info = {"os": platform.platform(), "cpu": cpu or platform.processor() or None,
            "logical_cpus": os.cpu_count(), "ram_gb": _total_ram_gb(),
            "python": platform.python_version()}
    for mod in ("numpy", "torch", "sentence_transformers"):
        try:
            info[mod] = __import__(mod).__version__
        except ImportError:
            info[mod] = None
    try:
        import torch
        info["torch_threads"] = torch.get_num_threads()
    except ImportError:
        pass
    return info


def load_filings(data_dir="data"):
    path = Path(data_dir) / "filings.jsonl"
    if not path.exists():
        raise SystemExit(f"{path} not found: run `finextract download` first")
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    text_dir = str(Path(data_dir) / "text")
    out = []
    for rec in recs:
        text = load_filing_text(rec["path"], text_dir)
        out.append({"id": rec["id"], "ticker": rec["ticker"], "hash": text_hash(text), "chunks": chunk_text(text)})
    return out


def query_set(filings, n_queries):
    """(filing index, query text) pairs: every field query for every filing, cycled up to n."""
    base = [(fi, f.query) for fi in range(len(filings)) for f in FIELDS]
    if not base:
        raise SystemExit("no filings or fields to query")
    return [base[i % len(base)] for i in range(max(n_queries, len(base)))]


def run_bench(data_dir="data", n_queries=MIN_QUERIES, k=6, model=None, encode=None, embed=True):
    """Measure everything; returns a JSON-safe dict. `encode` (tests) replaces the real model."""
    if n_queries < MIN_QUERIES:
        raise SystemExit(f"--queries must be at least {MIN_QUERIES}")
    from .embed_retrieve import EmbeddingRetriever, HybridRetriever, default_model, st_encoder
    t_total = time.perf_counter()
    filings = load_filings(data_dir)
    queries = query_set(filings, n_queries)
    model = model or default_model()
    result = {"started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "machine": machine_info(), "data_dir": str(data_dir), "n_filings": len(filings),
              "n_chunks": sum(len(f["chunks"]) for f in filings), "n_queries": len(queries), "k": k,
              "embed_model": model if embed else None, "llm_calls": 0}

    model_load_s = None
    if embed and encode is None:
        t0 = time.perf_counter()
        encode = st_encoder(model)
        encode(["warm-up"])  # first call initialises lazily allocated parts of the model
        model_load_s = time.perf_counter() - t0
    result["model_load_s"] = model_load_s

    with tempfile.TemporaryDirectory(prefix="finextract-bench-") as tmp:
        build_cache = IndexCache(tmp)
        build = {"bm25": [], "embed": []}
        for f in filings:
            t0 = time.perf_counter()
            bm = BM25(f["chunks"])
            build_cache.save_bm25(f["hash"], bm)
            build["bm25"].append(time.perf_counter() - t0)
            if embed:
                t0 = time.perf_counter()
                EmbeddingRetriever(f["chunks"], model=model, encode=encode, cache=build_cache, filing_hash=f["hash"])
                build["embed"].append(time.perf_counter() - t0)

        load_cache = IndexCache(tmp)  # new instance: nothing in memory
        load = {"bm25": [], "embed": []}
        indexes = []
        for f in filings:
            t0 = time.perf_counter()
            bm = load_cache.bm25(f["hash"], f["chunks"])
            load["bm25"].append(time.perf_counter() - t0)
            idx = {"bm25": bm}
            if embed:
                t0 = time.perf_counter()
                emb = EmbeddingRetriever(f["chunks"], model=model, encode=encode, cache=load_cache,
                                         filing_hash=f["hash"])
                load["embed"].append(time.perf_counter() - t0)
                idx.update({"embed": emb, "hybrid": HybridRetriever.from_parts(bm, emb)})
            indexes.append(idx)
        result["cache_stats"] = {"build": build_cache.stats, "load": load_cache.stats}
        if load_cache.stats["hit"] != len(filings) * (2 if embed else 1):
            raise RuntimeError(f"cold load did not hit the cache for every index: {load_cache.stats}")

    result["build"] = {name: summarize(xs) for name, xs in build.items() if xs}
    result["cold_load"] = {name: summarize(xs) for name, xs in load.items() if xs}

    latency = {}
    for name in RETRIEVERS if embed else ("bm25",):
        indexes[0][name].search(queries[0][1], k=k)  # warm-up, not measured
        times = []
        for fi, q in queries:
            t0 = time.perf_counter()
            indexes[fi][name].search(q, k=k)
            times.append(time.perf_counter() - t0)
        latency[name] = summarize(times)
    result["query_latency"] = latency
    result["wall_s"] = time.perf_counter() - t_total
    return result


def _fmt(x, d=1):
    return "—" if x is None or x != x else f"{x:,.{d}f}"


def markdown(r):
    m = r["machine"]
    lines = [
        "# Retrieval latency benchmark",
        "",
        f"Measured {r['started_at']} with `finextract bench`. No LLM calls. "
        f"{r['n_filings']} filings, {r['n_chunks']:,} chunks, {r['n_queries']} queries "
        f"(every field query for every filing), top-k={r['k']}. Embedding model `{r['embed_model']}` on CPU.",
        "",
        f"**Machine:** {m.get('cpu') or 'unknown CPU'}, {m.get('logical_cpus')} logical CPUs, "
        f"{_fmt(m.get('ram_gb'))} GB RAM, {m.get('os')}; Python {m.get('python')}, numpy {m.get('numpy')}, "
        f"torch {m.get('torch')} ({m.get('torch_threads')} threads), sentence-transformers "
        f"{m.get('sentence_transformers')}.",
        "",
        "## Per query (n = %d queries each)" % r["n_queries"],
        "",
        "| Retriever | p50 ms | p95 ms | mean ms | max ms |",
        "|---|---|---|---|---|",
    ]
    names = {"bm25": "BM25", "embed": "Embeddings (incl. query encoding)", "hybrid": "Hybrid RRF"}
    for k, v in r["query_latency"].items():
        lines.append(f"| {names[k]} | {_fmt(v['p50_ms'], 2)} | {_fmt(v['p95_ms'], 2)} | {_fmt(v['mean_ms'], 2)} "
                     f"| {_fmt(v['max_ms'], 2)} |")
    lines += [
        "",
        f"## Per filing index (n = {r['n_filings']} filings each)",
        "",
        "| Index | Build p50 ms | Build p95 ms | Build total s | Cold load p50 ms | Cold load p95 ms "
        "| Cold load total s | Speed-up (total) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for k in r["build"]:
        b, c = r["build"][k], r["cold_load"][k]
        speed = b["total_ms"] / c["total_ms"] if c["total_ms"] else float("nan")
        lines.append(f"| {names[k].split(' (')[0]} | {_fmt(b['p50_ms'])} | {_fmt(b['p95_ms'])} | "
                     f"{_fmt(b['total_ms'] / 1000, 2)} | {_fmt(c['p50_ms'], 2)} | {_fmt(c['p95_ms'], 2)} | "
                     f"{_fmt(c['total_ms'] / 1000, 3)} | {_fmt(speed)}x |")
    lines += [
        "",
        f"Model load (once per process, not in the table): "
        f"{_fmt(r['model_load_s'], 2) if r['model_load_s'] is not None else '—'} s. "
        "Build includes saving to the cache; cold load reads the index back with a new cache "
        "object (the OS file cache may be warm). Whole benchmark: "
        f"{_fmt(r['wall_s'])} s.",
        "",
    ]
    return "\n".join(lines)


def write_report(r, reports_dir="reports"):
    out = Path(reports_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "bench.json").write_text(json.dumps(r, indent=2) + "\n", encoding="utf-8")
    (out / "bench.md").write_text(markdown(r), encoding="utf-8")
    return out / "bench.md"
