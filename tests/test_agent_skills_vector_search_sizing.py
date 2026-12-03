"""Tests for the vector-search-sizing skill scripts (knn_model, size_cluster, inspect_cluster).

No cluster is needed: inspect_cluster is tested on saved responses written to a temp directory.
"""
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = (Path(__file__).resolve().parents[1] / "skills" / "opensearch-skills" / "vector-search"
                / "vector-search-sizing" / "scripts")
sys.path.insert(0, str(_SCRIPTS_DIR))

import inspect_cluster  # noqa: E402
import knn_model  # noqa: E402
import size_cluster  # noqa: E402

GiB = 2 ** 30


# --- knn_model ---------------------------------------------------------------------------------------------

def test_memory_per_vector_fp32_768():
    # 1.1 * (768 * 4 + 8 * 16) = 3520 bytes
    assert knn_model.memory_per_vector(768, 16, 1) == pytest.approx(3520.0)


def test_compression_divides_only_the_vector_part():
    # 32x: 1.1 * (3072 / 32 + 128) = 246.4 bytes; the 8 * M graph part is not compressed
    assert knn_model.memory_per_vector(768, 16, 32) == pytest.approx(246.4)


def test_disk_keeps_full_precision_vector():
    assert knn_model.disk_per_vector(768, 16, 32) == pytest.approx(3072 + 246.4)
    assert knn_model.disk_per_vector(768, 16, 32, other_bytes=100) == pytest.approx(3072 + 346.4)


def test_heap_defaults_to_half_ram_capped_at_32():
    assert knn_model.heap_gb(64) == 32
    assert knn_model.heap_gb(384) == 32
    assert knn_model.heap_gb(32) == 16
    assert knn_model.heap_gb(384, heap=24) == 24


def test_budgets_circuit_breaker_and_mmap():
    assert knn_model.knn_budget_gb(384, mmap=False) == pytest.approx(176)    # (384 - 32) * 0.5
    assert knn_model.knn_budget_gb(384, mmap=True) == pytest.approx(352)     # 384 - 32
    assert knn_model.knn_budget_gb(128, mmap=False, cb_limit=0.6) == pytest.approx(57.6)


@pytest.mark.parametrize("min_p,nodes,replicas,expected", [
    (13, 5, 1, 15),   # 30 copies over 5 nodes
    (7, 2, 1, 7),     # 14 copies over 2 nodes
    (1, 4, 1, 2),     # at least one copy per node
    (3, 3, 0, 3),
    (4, 3, 0, 6),
])
def test_balanced_primaries(min_p, nodes, replicas, expected):
    p = knn_model.balanced_primaries(min_p, nodes, replicas)
    assert p == expected
    assert (p * (1 + replicas)) % nodes == 0


def test_fit_picks_least_total_ram():
    primary = knn_model.memory_per_vector(768, 16, 1) * 100_000_000 / GiB
    disk = knn_model.disk_per_vector(768, 16, 1) * 100_000_000 / GiB
    shape = knn_model.fit(primary, disk, 1, knn_model.ec2_sizes("r7g"), mmap=False)
    # no headroom by default: 3 x 512 GB and 4 x 384 GB tie on total RAM, so the fewer nodes win
    assert (shape.node.label, shape.nodes) == ("r7g.16xlarge", 3)
    assert shape.primaries == 15 and shape.shard_gb <= knn_model.MAX_SHARD_GB
    only_12xl = [s for s in knn_model.ec2_sizes("r7g") if s.label == "r7g.12xlarge"]
    shape = knn_model.fit(primary, disk, 1, only_12xl, mmap=False)
    assert (shape.nodes, shape.primaries) == (4, 14)
    assert shape.per_node_knn_gb <= shape.budget_gb


def test_fit_with_headroom():
    primary = knn_model.memory_per_vector(768, 16, 1) * 100_000_000 / GiB
    disk = knn_model.disk_per_vector(768, 16, 1) * 100_000_000 / GiB
    shape = knn_model.fit(primary, disk, 1, knn_model.ec2_sizes("r7g"), mmap=False, headroom=0.2)
    assert (shape.node.label, shape.nodes, shape.primaries) == ("r7g.12xlarge", 5, 15)
    assert shape.per_node_knn_gb * 1.2 <= shape.budget_gb


def test_fit_none_when_nothing_fits():
    assert knn_model.fit(100_000, 100_000, 1, knn_model.ec2_sizes("r7g"), mmap=False, max_nodes=4) is None


def test_ec2_sizes_respect_min_and_max():
    labels = [s.label for s in knn_model.ec2_sizes("r7g", max_size="8xlarge")]
    assert labels == ["r7g.2xlarge", "r7g.4xlarge", "r7g.8xlarge"]
    assert knn_model.ec2_sizes("r7g", min_ram_gb=32)[0].label == "r7g.xlarge"


# --- size_cluster ------------------------------------------------------------------------------------------

def run_size(capsys, *args):
    code = size_cluster.main([*args, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_size_all_options(capsys):
    code, out = run_size(capsys, "--vectors", "100000000", "--dim", "768")
    assert code == 0
    rows = {r["mapping"]: r for r in out["options"]}
    assert list(rows) == ["fp32", "fp16", "4x", "8x", "16x", "32x"]
    assert rows["fp32"]["knnGBTotal"] == pytest.approx(655.7, abs=0.1)
    assert rows["fp32"]["shape"]["node"] == "r7g.16xlarge" and rows["fp32"]["shape"]["nodes"] == 3
    assert rows["4x"]["memoryManager"].startswith("page cache")
    assert rows["16x"].get("sameShapeAs") == "4x"
    assert "sameShapeAs" not in rows["32x"]
    assert rows["16x"]["shape"]["localNvmeAlternative"] == "r7gd.4xlarge"
    assert "localNvmeAlternative" not in rows["fp32"]["shape"]
    for r in rows.values():
        assert r["shape"]["shardGB"] <= 50


def test_size_generic_and_custom_nodes(capsys):
    _, out = run_size(capsys, "--vectors", "100000000", "--dim", "768", "--platform", "generic",
                      "--mappings", "16x")
    assert out["options"][0]["shape"]["node"] == "128GB"
    assert out["options"][0]["shape"]["vcpu"] == 16
    _, out = run_size(capsys, "--vectors", "100000000", "--dim", "768", "--node-ram", "64", "--node-vcpu", "16",
                      "--mappings", "16x")
    s = out["options"][0]["shape"]
    assert out["platform"] == "custom" and s["node"] == "64GB" and s["nodes"] == 5 and s["totalVcpu"] == 80


def test_size_x86_family(capsys):
    _, out = run_size(capsys, "--vectors", "10000000", "--dim", "768", "--arch", "x86_64", "--mappings", "fp32")
    assert out["options"][0]["shape"]["node"].startswith("r7i.")


def test_size_emit_mapping(capsys):
    _, out = run_size(capsys, "--vectors", "100000000", "--dim", "768", "--emit-mapping", "16x",
                      "--field", "vec", "--space-type", "cosinesimil")
    body = out["indexBody"]
    field = body["mappings"]["properties"]["vec"]
    assert field["mode"] == "on_disk" and field["compression_level"] == "16x"
    assert field["method"]["engine"] == "faiss" and field["space_type"] == "cosinesimil"
    assert body["settings"]["index"]["number_of_shards"] == 7


def test_size_emit_mapping_fp32_has_no_compression_level(capsys):
    _, out = run_size(capsys, "--vectors", "1000000", "--dim", "128", "--emit-mapping", "fp32")
    field = out["indexBody"]["mappings"]["properties"]["embedding"]
    assert "compression_level" not in field and field["mode"] == "in_memory"


def test_size_bad_input(capsys):
    assert size_cluster.main(["--vectors", "0", "--dim", "768"]) == 2
    assert "BAD_INPUT" in capsys.readouterr().out
    assert size_cluster.main(["--vectors", "10", "--dim", "8", "--mappings", "64x"]) == 2


def test_size_no_fit_exit_3(capsys):
    assert size_cluster.main(["--vectors", "5000000000", "--dim", "1024", "--mappings", "fp32",
                              "--max-nodes", "4"]) == 3


def test_size_text_output(capsys):
    size_cluster.main(["--vectors", "100000000", "--dim", "768", "--mappings", "4x,16x"])
    text = capsys.readouterr().out
    assert text.startswith("WORKLOAD ")
    assert "SAME_SHAPE_AS=4x" in text


# --- inspect_cluster: request allowlist ---------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("GET", "/_cat/indices"), ("GET", "/_nodes/stats/jvm,os"), ("POST", "/products/_count"),
    ("GET", "/_cat/segments"), ("GET", "/_plugins/_knn/models/my-model"),
    ("GET", inspect_cluster.model_path("odd id/with:chars")),
])
def test_allowed_requests(method, path):
    inspect_cluster.check_request(method, path)


@pytest.mark.parametrize("method,path", [
    ("PUT", "/products"), ("DELETE", "/products"), ("POST", "/products/_search"),
    ("POST", "/products/_forcemerge"), ("GET", "/products/_search"), ("POST", "/_cluster/settings"),
    ("POST", "/_count"),
    ("DELETE", "/_plugins/_knn/models/my-model"), ("POST", "/_plugins/_knn/models/my-model/_train"),
    ("POST", "/_plugins/_knn/models/_train"), ("GET", "/_plugins/_knn/models/_search"),
    ("GET", "/_plugins/_knn/models/my-model/extra"), ("GET", "/_plugins/_knn/models/"),
    ("GET", "/_plugins/_knn/models/.."), ("POST", "/_cat/segments"),
])
def test_refused_requests(method, path):
    with pytest.raises(PermissionError):
        inspect_cluster.check_request(method, path)


def test_count_body_nested():
    assert inspect_cluster.count_body("v", None) == {"query": {"exists": {"field": "v"}}}
    assert inspect_cluster.count_body("c.v", "c") == {
        "query": {"nested": {"path": "c", "query": {"exists": {"field": "c.v"}}}}}


# --- inspect_cluster: analysis on saved responses -----------------------------------------------------------

def node(name, ram_gb=64, heap_gb=32):
    return {"name": name, "roles": ["data", "ingest"],
            "os": {"mem": {"total_in_bytes": ram_gb * GiB}}, "jvm": {"mem": {"heap_max_in_bytes": heap_gb * GiB}}}


def write_cluster(d: Path, *, version="2.19.0", field=None, index_settings=None, pri=3, rep=1, docs=6_000_000,
                  deleted=1_000_000, pri_store_gb=180, shards=None, nodes=3, cb="50%", count=None,
                  source=None, knn_stats=None, extra_fields=None):
    field = field or {"type": "knn_vector", "dimension": 768,
                      "method": {"name": "hnsw", "engine": "faiss", "parameters": {"m": 16}}}
    names = [f"n{i}" for i in range(nodes)]
    if shards is None:
        shards = []
        k = 0
        for s in range(pri):
            for prirep in ["p"] + ["r"] * rep:
                shards.append({"index": "products", "shard": str(s), "prirep": prirep, "state": "STARTED",
                               "node": names[k % nodes]})
                k += 1
    mapping = {"properties": {"vec": field, "title": {"type": "text"}, **(extra_fields or {})}}
    if source is not None:
        mapping["_source"] = source
    files = {
        "root.json": {"version": {"number": version}},
        "nodes_stats.json": {"nodes": {f"id-{n}": node(n) for n in names} | {
            "id-m": {"name": "m", "roles": ["cluster_manager"], "os": {"mem": {"total_in_bytes": 8 * GiB}},
                     "jvm": {"mem": {"heap_max_in_bytes": 4 * GiB}}}}},
        "cluster_settings.json": {"persistent": {}, "transient": {},
                                  "defaults": {"knn.memory.circuit_breaker.limit": cb}},
        "cat_indices.json": [{"index": "products", "pri": str(pri), "rep": str(rep), "docs.count": str(docs),
                              "docs.deleted": str(deleted), "pri.store.size": str(int(pri_store_gb * GiB)),
                              "store.size": str(int(pri_store_gb * GiB * (1 + rep)))},
                             {"index": "logs", "pri": "1", "rep": "0", "docs.count": "10",
                              "docs.deleted": "0", "pri.store.size": "1000", "store.size": "1000"}],
        "index_settings.json": {"products": {"settings": {"index.knn": "true", **(index_settings or {})}},
                                "logs": {"settings": {}}},
        "mappings.json": {"products": {"mappings": mapping},
                          "logs": {"mappings": {"properties": {"msg": {"type": "text"}}}}},
        "cat_shards.json": shards,
    }
    if knn_stats is not None:
        files["knn_stats.json"] = knn_stats
    if count is not None:
        files[inspect_cluster.count_file("products", "vec")] = {"count": count}
    for name, data in files.items():
        (d / name).write_text(json.dumps(data))


def ids(out):
    return {f["id"] for f in out["findings"]}


def test_analyze_overloaded_fp32_cluster(tmp_path):
    write_cluster(tmp_path)
    out = inspect_cluster.analyze(tmp_path)
    assert len(out["dataNodes"]) == 3                      # the cluster-manager node is not a data node
    f = out["indexes"][0]["fields"][0]
    assert f["vectors"] == 7_000_000                       # docs.count + deleted, no _count file
    assert f["knnGBTotal"] == pytest.approx(3520 * 7e6 / GiB * 2, abs=0.01)
    found = ids(out)
    assert {"BREAKER_CRITICAL", "SHARD_TOO_LARGE", "DELETED_DOCS", "VECTOR_IN_SOURCE",
            "COMPRESSION_OPTION"} <= found
    assert out["findings"][0]["severity"] == "critical"
    assert "logs" not in [i["index"] for i in out["indexes"]]


def test_analyze_uses_count_file(tmp_path):
    write_cluster(tmp_path, count=2_000_000, deleted=0)
    f = inspect_cluster.analyze(tmp_path)["indexes"][0]["fields"][0]
    assert f["vectors"] == 2_000_000 and f["vectorBasis"] == "_count exists"


def test_analyze_healthy_32x_on_3x(tmp_path):
    field = {"type": "knn_vector", "dimension": 768, "mode": "on_disk",
             "method": {"name": "hnsw", "engine": "faiss", "parameters": {"m": 16}}}
    write_cluster(tmp_path, version="3.1.0", field=field, deleted=0, pri_store_gb=30)
    out = inspect_cluster.analyze(tmp_path)
    f = out["indexes"][0]["fields"][0]
    assert f["compression"] == 32 and not f["mmap"]
    assert not {"BREAKER_CRITICAL", "BREAKER_AT_RISK", "VECTOR_IN_SOURCE", "SHARD_TOO_LARGE",
                "COMPRESSION_OPTION"} & ids(out)


def test_analyze_source_excluded_on_2x(tmp_path):
    write_cluster(tmp_path, source={"excludes": ["vec"]})
    assert "VECTOR_IN_SOURCE" not in ids(inspect_cluster.analyze(tmp_path))


def test_analyze_derived_source_disabled_on_3x(tmp_path):
    write_cluster(tmp_path, version="3.0.0", index_settings={"index.knn.derived_source.enabled": "false"})
    assert "VECTOR_IN_SOURCE" in ids(inspect_cluster.analyze(tmp_path))


def test_analyze_lucene_is_mmap(tmp_path):
    field = {"type": "knn_vector", "dimension": 768, "method": {"name": "hnsw", "engine": "lucene"}}
    write_cluster(tmp_path, field=field, docs=30_000_000, deleted=0)
    out = inspect_cluster.analyze(tmp_path)
    assert out["indexes"][0]["fields"][0]["mmap"]
    assert "PAGE_CACHE_SHORT" in ids(out)
    assert not {"BREAKER_CRITICAL", "BREAKER_AT_RISK"} & ids(out)


def test_analyze_memory_optimized_search_is_mmap(tmp_path):
    write_cluster(tmp_path, index_settings={"index.knn.memory_optimized_search": "true"}, docs=1000, deleted=0)
    assert inspect_cluster.analyze(tmp_path)["indexes"][0]["fields"][0]["mmap"]


def test_analyze_imbalance(tmp_path):
    shards = [{"index": "products", "shard": str(s), "prirep": "p", "state": "STARTED", "node": "n0"}
              for s in range(3)]
    write_cluster(tmp_path, pri=3, rep=0, shards=shards, docs=1_000_000, deleted=0, pri_store_gb=10)
    out = inspect_cluster.analyze(tmp_path)
    assert "MEMORY_IMBALANCE" in ids(out)
    assert out["dataNodes"]["n1"]["cbGB"] == 0


def test_analyze_right_size(tmp_path):
    write_cluster(tmp_path, docs=100_000, deleted=0, pri_store_gb=1, nodes=6, pri=6, rep=1)
    assert "RIGHT_SIZE" in ids(inspect_cluster.analyze(tmp_path))


def test_analyze_custom_cb_limit_and_heap(tmp_path):
    write_cluster(tmp_path, cb="60%", docs=1000, deleted=0)
    stats = json.loads((tmp_path / "nodes_stats.json").read_text())
    stats["nodes"]["id-n0"]["jvm"]["mem"]["heap_max_in_bytes"] = 40 * GiB
    (tmp_path / "nodes_stats.json").write_text(json.dumps(stats))
    out = inspect_cluster.analyze(tmp_path)
    assert {"CB_LIMIT_CUSTOM", "HEAP_OVER_32GB"} <= ids(out)
    assert out["dataNodes"]["n1"]["cbBudgetGB"] == pytest.approx((64 - 32) * 0.6)


def test_analyze_knn_stats(tmp_path):
    stats = {"circuit_breaker_triggered": True,
             "nodes": {"id-n0": {"graph_memory_usage": 2 * 2 ** 20, "eviction_count": 5,
                                 "cache_capacity_reached": True}}}
    write_cluster(tmp_path, knn_stats=stats, docs=1000, deleted=0)
    out = inspect_cluster.analyze(tmp_path)
    assert {"BREAKER_TRIGGERED", "GRAPH_EVICTIONS"} <= ids(out)
    assert out["dataNodes"]["n0"]["observedGraphGB"] == pytest.approx(2.0)


def test_field_model_encoders():
    fm = inspect_cluster.field_model({"method": {"engine": "faiss", "parameters": {
        "encoder": {"name": "sq", "parameters": {"type": "fp16"}}}}}, {})
    assert fm["compression"] == 2
    assert inspect_cluster.field_model({"data_type": "byte", "method": {"engine": "faiss"}}, {})["compression"] == 4
    assert inspect_cluster.field_model({"mode": "on_disk", "compression_level": "16x"}, {})["compression"] == 16
    nm = inspect_cluster.field_model({"method": {"engine": "nmslib"}}, {})
    assert nm["engine"] == "nmslib" and not nm["mmap"]


def test_nested_field_detected():
    props = {"chunks": {"type": "nested", "properties": {"vec": {"type": "knn_vector", "dimension": 8}}}}
    (f,) = list(inspect_cluster.walk_knn_fields(props))
    assert f["path"] == "chunks.vec" and f["nested"] == "chunks"


def test_cmd_analyze_exit_codes(tmp_path, capsys):
    write_cluster(tmp_path)
    assert inspect_cluster.main(["analyze", "--from", str(tmp_path)]) == 1          # a critical finding
    assert "FINDING CRITICAL" in capsys.readouterr().out
    (tmp_path / "mappings.json").unlink()
    assert inspect_cluster.main(["analyze", "--from", str(tmp_path)]) == 2
    assert "MISSING mappings.json" in capsys.readouterr().out


def test_cmd_commands(tmp_path, capsys):
    assert inspect_cluster.main(["commands", "--endpoint", "https://h:9200", "--out", str(tmp_path)]) == 0
    text = capsys.readouterr().out
    assert "_cat/indices?format=json" in text and "-X" not in text
    assert inspect_cluster.main(["commands", "--endpoint", "https://h:9200", "--out", str(tmp_path),
                                 "--counts"]) == 2
    write_cluster(tmp_path)
    assert inspect_cluster.main(["commands", "--endpoint", "https://h:9200", "--out", str(tmp_path),
                                 "--counts"]) == 0
    text = capsys.readouterr().out
    assert "/products/_count" in text and "logs" not in text


# --- trained-model (IVF / PQ) fields ------------------------------------------------------------------------

@pytest.mark.parametrize("estimate,expected_gib", [
    # the worked examples from the OpenSearch docs (1 million vectors, dimension 256)
    (knn_model.ivf_memory_bytes(256, 1_000_000, 128, 4), 1.1 * (4 * 256 * 1e6 + 4 * 128 * 256) / GiB),
    (knn_model.ivf_memory_bytes(256, 1_000_000, 128, 1), 1.1 * (256 * 1e6 + 4 * 128 * 256) / GiB),  # byte
    (knn_model.ivf_memory_bytes(256, 1_000_000, 128, 2), 0.563 * 1e9 / GiB),              # sq 16-bit: ~0.563 GB
    (knn_model.ivf_binary_memory_bytes(256, 1_000_000, 128), 1.1 * (32 * 1e6 + 128 * 32) / GiB),
    (knn_model.ivf_pq_memory_bytes(256, 1_000_000, 512, 64, 8, 100), 0.171),              # ~0.171 GB
    (knn_model.hnsw_pq_memory_bytes(256, 1_000_000, 16, 32, 8, 100), 0.215),              # ~0.215 GB
])
def test_trained_model_formulas_match_doc_examples(estimate, expected_gib):
    assert estimate / GiB == pytest.approx(expected_gib, rel=0.01)


def model_response(name="ivf", method_parameters=None, encoder=None, data_type="float", dimension=256, **extra):
    """A GET _plugins/_knn/models/<id> response with filter_path=-model_blob."""
    parameters = dict(method_parameters or {})
    if encoder is not None:
        parameters["encoder"] = encoder
    return {"model_id": "m1", "state": "created", "timestamp": "2026-01-01T00:00:00Z", "description": "",
            "error": "", "space_type": "l2", "dimension": dimension, "engine": "faiss",
            "training_node_assignment": "node-1",
            "model_definition": {"name": name, "parameters": parameters},
            "data_type": data_type, "model_version": "2.19.0", **extra}


PQ_ENCODER = {"name": "pq", "parameters": {"m": 64, "code_size": 8}}


def write_model_cluster(data_dir, model, *, segments=None, model_id="m1", pri=2, rep=1, **kwargs):
    """A cluster whose products.vec field is a trained-model field; segments = primary segment count."""
    write_cluster(data_dir, field={"type": "knn_vector", "model_id": model_id}, pri=pri, rep=rep,
                  docs=1_000_000, deleted=0, pri_store_gb=1, **kwargs)
    if model is not None:
        (data_dir / inspect_cluster.model_file(model_id)).write_text(json.dumps(model))
    if segments is not None:
        rows = []
        for segment_number in range(segments):
            shard = str(segment_number % pri)
            rows.append({"index": "products", "shard": shard, "prirep": "p", "segment": f"_{segment_number}"})
            rows.append({"index": "products", "shard": shard, "prirep": "r", "segment": f"_{segment_number}"})
        rows.append({"index": "logs", "shard": "0", "prirep": "p", "segment": "_0"})
        (data_dir / "cat_segments.json").write_text(json.dumps(rows))


def only_field(out):
    return out["indexes"][0]["fields"][0]


@pytest.mark.parametrize("model,segments,expected_bytes,variant", [
    (model_response(method_parameters={"nlist": 128}), None,
     1.1 * (4 * 256 * 1e6 + 4 * 128 * 256), "method=ivf nlist=128"),
    (model_response(method_parameters={"nlist": 128}, data_type="byte"), None,
     1.1 * (256 * 1e6 + 4 * 128 * 256), "method=ivf nlist=128"),
    (model_response(method_parameters={"nlist": 128}, data_type="binary"), None,
     1.1 * (256 / 8 * 1e6 + 128 * 256 / 8), "method=ivf nlist=128"),
    (model_response(method_parameters={"nlist": 128}, encoder={"name": "sq", "parameters": {"type": "fp16"}}),
     None, 1.1 * (2 * 256 * 1e6 + 4 * 128 * 256), "method=ivf+sq nlist=128 sq_type=fp16"),
    (model_response(method_parameters={"nlist": 128},
                    encoder={"name": "sq", "parameters": {"bits": 16, "type": "bf16"}}),
     None, 1.1 * (2 * 256 * 1e6 + 4 * 128 * 256), "method=ivf+sq nlist=128 sq_type=bf16 sq_bits=16"),
    (model_response(method_parameters={"nlist": 512}, encoder=PQ_ENCODER), 100,
     1.1 * ((8 / 8 * 64 + 24) * 1e6 + 100 * (2 ** 8 * 4 * 256 + 4 * 512 * 256)),
     "method=ivf+pq nlist=512 pq_m=64 code_size=8"),
    (model_response(name="hnsw", method_parameters={"m": 16},
                    encoder={"name": "pq", "parameters": {"m": 32, "code_size": 8}}), 100,
     1.1 * ((8 / 8 * 32 + 24 + 8 * 16) * 1e6 + 100 * (2 ** 8 * 4 * 256)), "method=hnsw+pq m=16 pq_m=32 code_size=8"),
    (model_response(name="hnsw", method_parameters={"m": 16}, data_type="byte"), None,
     1.1 * (256 + 8 * 16) * 1e6, "method=hnsw m=16"),
    (model_response(method_parameters={}), None,                       # documented defaults: nlist 4
     1.1 * (4 * 256 * 1e6 + 4 * 4 * 256), "method=ivf nlist=4"),
])
def test_analyze_trained_model_variants(tmp_path, model, segments, expected_bytes, variant):
    write_model_cluster(tmp_path, model, segments=segments)
    out = inspect_cluster.analyze(tmp_path)
    field = only_field(out)
    assert field["estimated"] and field["variant"] == variant and not field["mmap"]
    assert field["knnGBPerCopy"] == pytest.approx(expected_bytes / GiB, abs=0.005)
    assert field["knnGBTotal"] == pytest.approx(field["knnGBPerCopy"] * 2)          # one replica
    assert field["segments"] == segments
    node_total = sum(node_entry["cbGB"] for node_entry in out["dataNodes"].values())
    assert node_total == pytest.approx(field["knnGBTotal"], abs=0.02)      # per-node values are rounded
    assert not {"FIELD_NOT_ESTIMATED", "FIELD_NOTE", "COMPRESSION_OPTION"} & ids(out)


def test_pq_segment_term_uses_primary_segments_only(tmp_path):
    model = model_response(method_parameters={"nlist": 512}, encoder=PQ_ENCODER)
    write_model_cluster(tmp_path, model, segments=300)
    field = only_field(inspect_cluster.analyze(tmp_path))
    expected = knn_model.ivf_pq_memory_bytes(256, 1_000_000, 512, 64, 8, 300) / GiB
    assert field["segments"] == 300 and field["knnGBPerCopy"] == pytest.approx(expected, abs=0.005)


def test_model_variant_reads_model_definition():
    variant = inspect_cluster.model_variant(model_response(method_parameters={"nlist": 128, "nprobes": 2},
                                                           encoder=PQ_ENCODER))
    assert (variant["algo"], variant["encoder"], variant["formula"], variant["reason"]) == \
        ("ivf", "pq", "ivf_pq", None)
    assert variant["parameters"] == {"nlist": 128, "pq_m": 64, "code_size": 8}
    assert variant["dimension"] == 256 and variant["spaceType"] == "l2"
    assert inspect_cluster.variant_text(variant) == "method=ivf+pq nlist=128 pq_m=64 code_size=8"


def not_estimated(out):
    (finding,) = [finding for finding in out["findings"] if finding["id"] == "FIELD_NOT_ESTIMATED"]
    assert finding["severity"] == "warn" and finding["subject"] == "products.vec"
    return finding


def assert_left_out(out):
    field = only_field(out)
    assert not field["estimated"] and field["knnGBTotal"] is None
    assert all(node_entry["cbGB"] == 0 and node_entry["mmapGB"] == 0 for node_entry in out["dataNodes"].values())
    assert not {"BREAKER_CRITICAL", "BREAKER_AT_RISK", "COMPRESSION_OPTION", "FIELD_NOTE"} & ids(out)


def test_missing_model_file_is_not_estimated(tmp_path):
    write_model_cluster(tmp_path, None)
    out = inspect_cluster.analyze(tmp_path)
    assert_left_out(out)
    assert "model__m1.json is missing" in not_estimated(out)["evidence"]


def test_pq_without_segments_file_is_not_estimated(tmp_path):
    write_model_cluster(tmp_path, model_response(method_parameters={"nlist": 512}, encoder=PQ_ENCODER))
    out = inspect_cluster.analyze(tmp_path)
    assert_left_out(out)
    assert "cat_segments.json is missing" in not_estimated(out)["evidence"]


def test_ivf_flat_does_not_need_segments_file(tmp_path):
    write_model_cluster(tmp_path, model_response(method_parameters={"nlist": 128}))
    assert only_field(inspect_cluster.analyze(tmp_path))["estimated"]


@pytest.mark.parametrize("model,reason", [
    (model_response(method_parameters={"nlist": 128}, encoder={"name": "sq", "parameters": {"bits": 4}}),
     "ivf+sq with data_type float and sq bits=4: no documented formula, can't be estimated yet"),
    (model_response(method_parameters={"nlist": 128}, mode="on_disk", compression_level="32x"),
     "trained with mode=on_disk compression_level=32x: no documented formula"),
    (model_response(method_parameters={"nlist": 128}, encoder=PQ_ENCODER, data_type="byte"),
     "ivf+pq with data_type byte: no documented formula"),
    ({"model_id": "m1", "dimension": 256, "engine": "faiss", "space_type": "l2"},
     "no model_definition"),
])
def test_undocumented_variant_is_not_estimated(tmp_path, model, reason):
    write_model_cluster(tmp_path, model, segments=10)
    out = inspect_cluster.analyze(tmp_path)
    assert_left_out(out)
    assert reason in not_estimated(out)["evidence"]


def test_model_field_is_never_a_compression_candidate(tmp_path):
    hnsw_field = {"type": "knn_vector", "dimension": 768,
                  "method": {"name": "hnsw", "engine": "faiss", "parameters": {"m": 16}}}
    write_cluster(tmp_path, field={"type": "knn_vector", "model_id": "m1"}, extra_fields={"hnsw_vec": hnsw_field})
    (tmp_path / "model__m1.json").write_text(json.dumps(model_response(method_parameters={"nlist": 128})))
    out = inspect_cluster.analyze(tmp_path)
    (option,) = [finding for finding in out["findings"] if finding["id"] == "COMPRESSION_OPTION"]
    assert option["subject"] == "products.hnsw_vec"


def test_not_estimated_field_noted_on_right_size(tmp_path):
    hnsw_field = {"type": "knn_vector", "dimension": 768,
                  "method": {"name": "hnsw", "engine": "faiss", "parameters": {"m": 16}}}
    write_cluster(tmp_path, field={"type": "knn_vector", "model_id": "absent"}, extra_fields={"hnsw_vec": hnsw_field},
                  docs=100_000, deleted=0, pri_store_gb=1, nodes=6, pri=6, rep=1)
    out = inspect_cluster.analyze(tmp_path)
    (right_size,) = [finding for finding in out["findings"] if finding["id"] == "RIGHT_SIZE"]
    assert "leaves out 1 field(s) not estimated" in right_size["evidence"]


def test_model_file_name_is_sanitised():
    assert inspect_cluster.model_file("my-model_1.v2") == "model__my-model_1.v2.json"
    assert inspect_cluster.model_file("a/b c") == "model__a_b_c.json"
    assert inspect_cluster.model_path("a/b c") == "/_plugins/_knn/models/a%2Fb%20c"


def test_cmd_analyze_prints_model_variant(tmp_path, capsys):
    write_model_cluster(tmp_path, model_response(method_parameters={"nlist": 128}, encoder=PQ_ENCODER), segments=100)
    inspect_cluster.main(["analyze", "--from", str(tmp_path)])
    text = capsys.readouterr().out
    assert "FIELD products.vec dim=256 engine=faiss model=m1 method=ivf+pq nlist=128 pq_m=64 code_size=8 " \
           "segments=100 " in text
    (tmp_path / "model__m1.json").unlink()
    inspect_cluster.main(["analyze", "--from", str(tmp_path)])
    text = capsys.readouterr().out
    assert "knnGB=not-estimated" in text and "FINDING WARN FIELD_NOT_ESTIMATED" in text


def test_cmd_commands_prints_segments_and_model_requests(tmp_path, capsys):
    inspect_cluster.main(["commands", "--endpoint", "https://h:9200", "--out", str(tmp_path)])
    text = capsys.readouterr().out
    assert "_cat/segments?format=json&bytes=b&h=index,shard,prirep,segment" in text and "_knn/models" not in text
    write_cluster(tmp_path, field={"type": "knn_vector", "model_id": "m1"},
                  extra_fields={"other": {"type": "knn_vector", "model_id": "m1"},
                                "third": {"type": "knn_vector", "model_id": "m 2"}})
    assert inspect_cluster.main(["commands", "--endpoint", "https://h:9200", "--out", str(tmp_path),
                                 "--counts"]) == 0
    model_lines = [line for line in capsys.readouterr().out.splitlines() if "_knn/models" in line]
    assert model_lines == [
        (f"curl -s -u \"$OPENSEARCH_USER:$OPENSEARCH_PASSWORD\" 'https://h:9200/_plugins/_knn/models/m1"
         f"?filter_path=-model_blob' -o '{tmp_path}/model__m1.json'"),
        (f"curl -s -u \"$OPENSEARCH_USER:$OPENSEARCH_PASSWORD\" 'https://h:9200/_plugins/_knn/models/m%202"
         f"?filter_path=-model_blob' -o '{tmp_path}/model__m_2.json'"),
    ]


class FakeClient:
    """Serves saved responses by path and records every request, checking each against the allowlist."""

    def __init__(self, responses: dict, failing_paths=()):
        self.responses = responses
        self.failing_paths = set(failing_paths)
        self.requests: list[tuple[str, str, str]] = []

    def request(self, method, path, query="", body=None):
        inspect_cluster.check_request(method, path)
        self.requests.append((method, path, query))
        if path in self.failing_paths:
            raise RuntimeError("model not found")
        if path.endswith("/_count"):
            return {"count": 5}
        return self.responses[path]


def test_collect_fetches_segments_and_each_model_once(tmp_path, monkeypatch, capsys):
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    write_cluster(fixture_dir, field={"type": "knn_vector", "model_id": "m1"},
                  extra_fields={"other": {"type": "knn_vector", "model_id": "m1"},
                                "third": {"type": "knn_vector", "model_id": "missing"}})
    responses = {path: json.loads((fixture_dir / name).read_text())
                 for name, (path, _query) in inspect_cluster.BASE_REQUESTS.items() if (fixture_dir / name).exists()}
    responses["/_plugins/_knn/stats"] = {}
    responses["/_cat/segments"] = [{"index": "products", "shard": "0", "prirep": "p", "segment": "_0"}]
    responses["/_plugins/_knn/models/m1"] = model_response(method_parameters={"nlist": 128})
    fake = FakeClient(responses, failing_paths={"/_plugins/_knn/models/missing"})
    monkeypatch.setattr(inspect_cluster, "ReadOnlyClient", lambda *args, **kwargs: fake)
    out_dir = tmp_path / "out"
    assert inspect_cluster.main(["collect", "--endpoint", "https://h:9200", "--out", str(out_dir)]) == 0
    model_requests = [request for request in fake.requests if "/_knn/models/" in request[1]]
    assert model_requests == [("GET", "/_plugins/_knn/models/m1", "filter_path=-model_blob"),
                              ("GET", "/_plugins/_knn/models/missing", "filter_path=-model_blob")]
    assert ("GET", "/_cat/segments", "format=json&bytes=b&h=index,shard,prirep,segment") in fake.requests
    assert (out_dir / "model__m1.json").exists() and (out_dir / "cat_segments.json").exists()
    assert not (out_dir / "model__missing.json").exists()
    assert "SKIPPED model__missing.json" in capsys.readouterr().out
