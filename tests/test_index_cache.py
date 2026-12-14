"""Persisted retrieval indexes: cache hits, misses and invalidation. Offline; fake encoder."""
import json

import pytest

np = pytest.importorskip("numpy")

from finextract.embed_retrieve import EmbeddingRetriever, HybridRetriever  # noqa: E402
from finextract.index_cache import BM25_FORMAT, IndexCache, chunks_hash, text_hash  # noqa: E402
from finextract.retrieve import BM25, make_retriever  # noqa: E402

TEXT = "Revenue | 391,035 | 383,285\nNet income | 93,736 | 96,995\nTotal assets | 364,980 | 352,583"
CHUNKS = TEXT.split("\n")
QUERIES = ["total revenue net sales", "net income attributable", "total assets", "unrelated words"]


def fake_encode(texts):
    """Deterministic bag-of-letters vectors: enough to rank, no model download."""
    out = np.zeros((len(texts), 26), dtype=np.float32)
    for r, t in enumerate(texts):
        for ch in t.lower():
            if "a" <= ch <= "z":
                out[r, ord(ch) - 97] += 1
    return out


def no_encode(texts):
    raise AssertionError("encoder called: the index should have come from the cache")


def test_text_hash_is_stable_and_content_sensitive():
    assert text_hash(TEXT) == text_hash(TEXT)
    assert text_hash(TEXT) != text_hash(TEXT + " ")
    assert len(text_hash(TEXT)) == 64


def test_bm25_miss_then_hit_gives_identical_results(tmp_path):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    built = cache.bm25(h, CHUNKS)
    assert cache.stats == {"hit": 0, "miss": 1, "invalidated": 0}
    assert cache.bm25_path(h).exists()

    fresh = IndexCache(tmp_path)  # a new process would start with an empty IndexCache
    loaded = fresh.bm25(h, CHUNKS)
    assert fresh.stats == {"hit": 1, "miss": 0, "invalidated": 0}
    assert loaded.tokens is None  # loaded, not re-tokenised
    for q in QUERIES:
        assert loaded.search(q, k=3) == built.search(q, k=3) == BM25(CHUNKS).search(q, k=3)
        assert [loaded.score(q, i) for i in range(len(CHUNKS))] == [built.score(q, i) for i in range(len(CHUNKS))]


def test_bm25_changed_filing_is_a_miss(tmp_path):
    cache = IndexCache(tmp_path)
    cache.bm25(text_hash(TEXT), CHUNKS)
    other = TEXT.replace("391,035", "391,036")
    cache.bm25(text_hash(other), other.split("\n"))
    assert cache.stats["miss"] == 2 and cache.stats["hit"] == 0
    assert len(list(tmp_path.iterdir())) == 2  # one entry per filing hash


@pytest.mark.parametrize("change", ["chunks", "params", "format", "corrupt"])
def test_bm25_stale_entry_is_invalidated_and_rebuilt(tmp_path, change):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    cache.bm25(h, CHUNKS)
    path = cache.bm25_path(h)
    chunks, k1 = CHUNKS, 1.5
    if change == "chunks":  # same filing, different chunker output
        chunks = [TEXT]
    elif change == "params":
        k1 = 1.2
    elif change == "format":
        state = json.loads(path.read_text(encoding="utf-8"))
        state["format"] = "bm25-v0"
        path.write_text(json.dumps(state), encoding="utf-8")
    else:
        path.write_text('{"format": "' + BM25_FORMAT + '", "tf": [', encoding="utf-8")
    index = cache.bm25(h, chunks, k1=k1)
    assert cache.stats["invalidated"] == 1 and cache.stats["hit"] == 0
    assert index.k1 == k1 and index.docs == chunks
    # The rebuilt index was saved over the stale one, so the next load is a hit.
    assert IndexCache(tmp_path).load_bm25(h, chunks, k1=k1) is not None
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["chunks_sha256"] == chunks_hash(chunks) and saved["k1"] == k1


def test_embeddings_miss_then_hit_skips_the_encoder(tmp_path):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    first = EmbeddingRetriever(CHUNKS, model="fake/model", encode=fake_encode, cache=cache, filing_hash=h)
    assert not first.from_cache and cache.stats["miss"] == 1
    npy, meta = cache.embed_paths(h, "fake/model")
    assert npy.exists() and meta.exists() and "/" not in npy.name

    # Chunks are loaded without encoding; only the query is encoded at search time.
    fresh = IndexCache(tmp_path)
    second = EmbeddingRetriever(CHUNKS, model="fake/model", encode=no_encode, cache=fresh, filing_hash=h)
    assert second.from_cache and fresh.stats["hit"] == 1
    assert np.array_equal(second.emb, first.emb)
    second._encode = fake_encode
    for q in QUERIES:
        assert second.search(q, k=3) == first.search(q, k=3)


def test_embeddings_are_keyed_by_model_and_invalidated_by_chunks(tmp_path):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    EmbeddingRetriever(CHUNKS, model="fake/a", encode=fake_encode, cache=cache, filing_hash=h)
    EmbeddingRetriever(CHUNKS, model="fake/b", encode=fake_encode, cache=cache, filing_hash=h)
    assert cache.stats["miss"] == 2  # another model is another index
    r = EmbeddingRetriever(CHUNKS[:2], model="fake/a", encode=fake_encode, cache=cache, filing_hash=h)
    assert cache.stats["invalidated"] == 1 and not r.from_cache and r.emb.shape[0] == 2


def test_embeddings_missing_metadata_is_a_miss(tmp_path):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    EmbeddingRetriever(CHUNKS, model="m", encode=fake_encode, cache=cache, filing_hash=h)
    cache.embed_paths(h, "m")[1].unlink()  # crash between the .npy and .json writes
    r = EmbeddingRetriever(CHUNKS, model="m", encode=fake_encode, cache=cache, filing_hash=h)
    assert not r.from_cache and cache.stats["miss"] == 2


def test_hybrid_and_make_retriever_use_the_cache(tmp_path):
    cache, h = IndexCache(tmp_path), text_hash(TEXT)
    built = make_retriever("hybrid", CHUNKS, cache=cache, filing_hash=h, model="m", encode=fake_encode)
    assert isinstance(built, HybridRetriever) and cache.stats["miss"] == 2  # BM25 + embeddings
    loaded = make_retriever("hybrid", CHUNKS, cache=cache, filing_hash=h, model="m", encode=fake_encode)
    assert cache.stats["hit"] == 2 and loaded.bm25.tokens is None and loaded.embed.from_cache
    for q in QUERIES:
        assert loaded.search(q, k=3) == built.search(q, k=3)
    bm = make_retriever("bm25", CHUNKS, cache=cache, filing_hash=h)
    assert cache.stats["hit"] == 3 and bm.tokens is None
    assert make_retriever("bm25", CHUNKS).tokens is not None  # no cache: built in memory


def test_extract_pipeline_writes_and_reuses_the_index(tmp_path):
    """extract_filing loads the BM25 index from the cache on the second run of a filing."""
    from finextract.extract import extract_filing
    from finextract.llm import HeuristicProvider

    html = tmp_path / "f.html"
    html.write_text("<html><body><table><tr><td>Total assets</td><td>364,980</td></tr></table></body></html>",
                    encoding="utf-8")
    rec = {"id": "X_1", "ticker": "X", "path": str(html)}
    cache = IndexCache(tmp_path / "index")
    kw = {"cache": cache}
    extract_filing(rec, HeuristicProvider(), k=2, text_cache=str(tmp_path / "text"), retriever_kw=kw)
    extract_filing(rec, HeuristicProvider(), k=2, text_cache=str(tmp_path / "text"), retriever_kw=kw)
    assert cache.stats == {"hit": 1, "miss": 1, "invalidated": 0}
