"""On-disk cache for retrieval indexes, keyed by a hash of the filing.

Building a BM25 index means tokenising every chunk; building an embedding index means encoding
every chunk with a neural model. Both depend only on the filing's chunks, so they are saved once
and loaded on every later query run.

Layout (under ``cache_dir``, default ``data/cache/index``)::

    <filing_hash>/bm25-v1.json                    token stats (tf, lengths, idf)
    <filing_hash>/embed-v1-<model>.npy            normalised chunk embeddings
    <filing_hash>/embed-v1-<model>.json           metadata for the .npy

``filing_hash`` is the SHA-256 of the filing's text. Every entry also stores the SHA-256 of the
chunk list it was built from, its format version and (for BM25) its parameters. A load is
refused, and the index rebuilt and re-saved, when any of these differ: a changed filing gets a new
directory, and a changed chunker or BM25 setting invalidates the entry in place. A corrupt or
half-written file counts as a miss. Writes are atomic (temp file + rename).
"""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

BM25_FORMAT = "bm25-v1"
EMBED_FORMAT = "embed-v1"
DEFAULT_DIR = Path("data") / "cache" / "index"


def text_hash(text):
    """SHA-256 hex of a filing's text: the cache key."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunks_hash(chunks):
    return hashlib.sha256("\x00".join(chunks).encode("utf-8")).hexdigest()


def _safe(name):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _atomic_write(path, write):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    os.close(fd)
    try:
        write(tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class IndexCache:
    """Load-or-build for one filing's indexes. `stats` counts hits, misses and invalidations."""

    def __init__(self, cache_dir=DEFAULT_DIR):
        self.dir = Path(cache_dir)
        self.stats = {"hit": 0, "miss": 0, "invalidated": 0}

    def _entry(self, filing_hash):
        return self.dir / filing_hash

    # ---- BM25 -------------------------------------------------------------------------------
    def bm25_path(self, filing_hash):
        return self._entry(filing_hash) / f"{BM25_FORMAT}.json"

    def load_bm25(self, filing_hash, chunks, k1=1.5, b=0.75):
        """A BM25 over `chunks` from disk, or None (counted as a miss or an invalidation)."""
        from .retrieve import BM25
        path = self.bm25_path(filing_hash)
        if not path.exists():
            self.stats["miss"] += 1
            return None
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            ok = (state.get("format") == BM25_FORMAT and state.get("chunks_sha256") == chunks_hash(chunks)
                  and state.get("k1") == k1 and state.get("b") == b and state.get("n") == len(chunks))
        except (ValueError, OSError):
            ok = False
        if not ok:
            self.stats["invalidated"] += 1
            return None
        self.stats["hit"] += 1
        return BM25.from_state(chunks, state)

    def save_bm25(self, filing_hash, index):
        state = {"format": BM25_FORMAT, "chunks_sha256": chunks_hash(index.docs), **index.to_state()}

        def write(tmp):
            Path(tmp).write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        _atomic_write(self.bm25_path(filing_hash), write)

    def bm25(self, filing_hash, chunks, k1=1.5, b=0.75):
        """Load the filing's BM25 index, or build and save it."""
        from .retrieve import BM25
        index = self.load_bm25(filing_hash, chunks, k1, b)
        if index is None:
            index = BM25(chunks, k1=k1, b=b)
            self.save_bm25(filing_hash, index)
        return index

    # ---- embeddings -------------------------------------------------------------------------
    def embed_paths(self, filing_hash, model):
        stem = f"{EMBED_FORMAT}-{_safe(model)}"
        e = self._entry(filing_hash)
        return e / f"{stem}.npy", e / f"{stem}.json"

    def load_embeddings(self, filing_hash, chunks, model):
        import numpy as np
        npy, meta_path = self.embed_paths(filing_hash, model)
        if not (npy.exists() and meta_path.exists()):
            self.stats["miss"] += 1
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            ok = (meta.get("format") == EMBED_FORMAT and meta.get("model") == model
                  and meta.get("chunks_sha256") == chunks_hash(chunks) and meta.get("n") == len(chunks))
            emb = np.load(npy) if ok else None
            ok = ok and emb.shape[0] == len(chunks)
        except (ValueError, OSError):
            ok = False
        if not ok:
            self.stats["invalidated"] += 1
            return None
        self.stats["hit"] += 1
        return emb

    def save_embeddings(self, filing_hash, chunks, model, emb):
        import numpy as np
        npy, meta_path = self.embed_paths(filing_hash, model)
        def write_npy(tmp):
            with open(tmp, "wb") as f:
                np.save(f, emb)
        _atomic_write(npy, write_npy)
        meta = {"format": EMBED_FORMAT, "model": model, "chunks_sha256": chunks_hash(chunks),
                "n": len(chunks), "dim": int(emb.shape[1]) if emb.ndim == 2 else 0}
        # Metadata last: an entry without it is a miss, so a crash between the two writes is safe.
        _atomic_write(meta_path, lambda tmp: Path(tmp).write_text(json.dumps(meta), encoding="utf-8"))
