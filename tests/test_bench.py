"""`finextract bench`: structure and arithmetic of the latency benchmark. Offline; fake encoder."""
import json

import pytest

np = pytest.importorskip("numpy")

from finextract.bench import MIN_QUERIES, markdown, percentile, query_set, run_bench, summarize, write_report  # noqa: E402
from finextract.cli import main  # noqa: E402
from finextract.config import FIELDS  # noqa: E402

HTML = """<html><body><p>(In millions, except per share amounts)</p><table>
<tr><td>Total net sales</td><td>{rev}</td></tr><tr><td>Net income</td><td>{ni}</td></tr>
<tr><td>Total assets</td><td>{ta}</td></tr><tr><td>Cash and cash equivalents</td><td>{cash}</td></tr>
</table></body></html>"""


def fake_encode(texts):
    out = np.zeros((len(texts), 26), dtype=np.float32)
    for r, t in enumerate(texts):
        for ch in t.lower():
            if "a" <= ch <= "z":
                out[r, ord(ch) - 97] += 1
    return out


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "data"
    (d / "raw").mkdir(parents=True)
    recs = []
    for i, t in enumerate(["AAA", "BBB", "CCC"]):
        html = d / "raw" / f"{t}.html"
        html.write_text(HTML.format(rev=100 + i, ni=10 + i, ta=500 + i, cash=50 + i), encoding="utf-8")
        recs.append({"id": f"{t}_1", "ticker": t, "path": str(html)})
    (d / "filings.jsonl").write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    return d


def test_percentile_matches_linear_interpolation():
    xs = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    assert percentile(xs, 50) == pytest.approx(5.5)
    assert percentile(xs, 95) == pytest.approx(9.55)
    assert percentile([3], 95) == 3
    assert percentile(list(reversed(xs)), 0) == 1
    s = summarize([0.001, 0.003])
    assert s["n"] == 2 and s["p50_ms"] == pytest.approx(2.0) and s["total_ms"] == pytest.approx(4.0)


def test_query_set_covers_every_field_and_cycles():
    filings = [{}, {}]
    qs = query_set(filings, 200)
    assert len(qs) == 200
    assert qs[: 2 * len(FIELDS)] == [(fi, f.query) for fi in range(2) for f in FIELDS]
    assert len(query_set([{}] * 30, 200)) == 30 * len(FIELDS)  # never fewer than one pass


def test_run_bench_measures_all_retrievers_without_llm(data_dir):
    r = run_bench(str(data_dir), n_queries=MIN_QUERIES, k=3, model="fake", encode=fake_encode)
    assert r["llm_calls"] == 0 and r["n_filings"] == 3 and r["n_queries"] == 200
    assert set(r["query_latency"]) == {"bm25", "embed", "hybrid"}
    assert all(v["n"] == 200 and 0 <= v["p50_ms"] <= v["p95_ms"] <= v["max_ms"] for v in r["query_latency"].values())
    assert set(r["build"]) == set(r["cold_load"]) == {"bm25", "embed"}
    assert all(v["n"] == 3 for v in r["build"].values())
    # Cold load came from the cache for every index, and building missed it for every index.
    assert r["cache_stats"]["load"] == {"hit": 6, "miss": 0, "invalidated": 0}
    assert r["cache_stats"]["build"]["hit"] == 0
    assert r["model_load_s"] is None  # injected encoder: no model loaded
    assert r["machine"]["python"] and r["machine"]["logical_cpus"]
    md = markdown(r)
    assert "n = 200 queries each" in md and "Hybrid RRF" in md and "Machine:" in md


def test_bench_refuses_too_few_queries(data_dir):
    with pytest.raises(SystemExit):
        run_bench(str(data_dir), n_queries=50, encode=fake_encode)


def test_bench_cli_bm25_only_writes_reports(data_dir, tmp_path, capsys):
    reports = tmp_path / "reports"
    main(["--data-dir", str(data_dir), "bench", "--no-embed", "--reports-dir", str(reports)])
    r = json.loads((reports / "bench.json").read_text(encoding="utf-8"))
    assert set(r["query_latency"]) == {"bm25"} and r["n_queries"] == 200
    assert (reports / "bench.md").read_text(encoding="utf-8").startswith("# Retrieval latency benchmark")
    assert "written:" in capsys.readouterr().out
    assert write_report(r, reports).name == "bench.md"
