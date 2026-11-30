#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["opensearch-py"]
# ///
"""Read a running cluster's k-NN indexes (read-only) and recommend memory, shard and mapping changes.

Three subcommands:
  collect   Run the read-only requests against a cluster and save each response as JSON in --out.
  commands  Print the same requests as curl commands, for a user who runs them and saves the files.
  analyze   Read the saved files from --from and print findings with recommendations.

Only GET requests are sent, plus POST <index>/_count with an exists query. Nothing is changed.

Auth for collect: OPENSEARCH_USER and OPENSEARCH_PASSWORD for basic auth, or no auth when they are unset.
Optional, for a cluster behind AWS SigV4 only: --aws-region, run with `uv run --with boto3` so boto3 is
available. Without --aws-region nothing AWS-related is loaded.

Examples:
  uv run python scripts/inspect_cluster.py collect --endpoint https://localhost:9200 --out ./knn-inspect
  uv run python scripts/inspect_cluster.py commands --endpoint https://my-cluster:9200 --out ./knn-inspect
  uv run python scripts/inspect_cluster.py commands --endpoint https://my-cluster:9200 --out ./knn-inspect --counts
  uv run python scripts/inspect_cluster.py analyze --from ./knn-inspect

Exit codes: 0 ok, 1 a critical finding, 2 bad input or a failed request.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from knn_model import (  # noqa: E402
    DEFAULT_CB_LIMIT, DEFAULT_HEADROOM, GiB, MAPPINGS, MAX_SHARD_GB, NodeSize, disk_per_vector, fit,
    hnsw_pq_memory_bytes, ivf_binary_memory_bytes, ivf_memory_bytes, ivf_pq_memory_bytes, knn_budget_gb,
    memory_per_vector,
)

# --- the requests ------------------------------------------------------------------------------------------

BASE_REQUESTS = {  # file name -> (path, query string)
    "root.json": ("/", ""),
    "nodes_stats.json": ("/_nodes/stats/jvm,os", ""),
    "cluster_settings.json": ("/_cluster/settings", "include_defaults=true&flat_settings=true"),
    "cat_indices.json": ("/_cat/indices", "format=json&bytes=b&h=index,health,pri,rep,docs.count,docs.deleted,"
                                          "pri.store.size,store.size"),
    "index_settings.json": ("/_all/_settings", "flat_settings=true"),
    "mappings.json": ("/_mapping", ""),
    "cat_shards.json": ("/_cat/shards", "format=json&bytes=b&h=index,shard,prirep,state,node,store"),
    "knn_stats.json": ("/_plugins/_knn/stats", ""),
    "cat_segments.json": ("/_cat/segments", "format=json&bytes=b&h=index,shard,prirep,segment"),
}
OPTIONAL_FILES = {"knn_stats.json", "cat_segments.json"}   # cat_segments.json is needed only for PQ fields
ALLOWED_GET = {path for path, _ in BASE_REQUESTS.values()}
COUNT_PATH = re.compile(r"^/[^/_][^/]*/_count$")
MODEL_PATH = re.compile(r"^/_plugins/_knn/models/(?!\.\.?$)[^/_][^/]*$")   # one model by id, never _train etc.
MODELS_PREFIX = "/_plugins/_knn/models/"
MODEL_QUERY = "filter_path=-model_blob"        # the serialized model is large and not needed


def count_file(index: str, field: str) -> str:
    return f"count__{index}__{field}.json"


def model_file(model_id: str) -> str:
    return "model__" + re.sub(r"[^A-Za-z0-9._-]", "_", model_id) + ".json"


def model_path(model_id: str) -> str:
    return MODELS_PREFIX + quote(model_id, safe="")


def model_ids(fields_by_index: dict[str, list[dict]]) -> list[str]:
    """Distinct model ids of the trained-model fields, in mapping order."""
    found: dict[str, None] = {}
    for fields in fields_by_index.values():
        for field in fields:
            if "model_id" in field["spec"]:
                found[str(field["spec"]["model_id"])] = None
    return list(found)


def count_body(field: str, nested_path: str | None) -> dict:
    exists = {"exists": {"field": field}}
    return {"query": {"nested": {"path": nested_path, "query": exists}}} if nested_path else {"query": exists}


def check_request(method: str, path: str) -> None:
    """Refuse anything but the fixed read-only requests: GET on BASE_REQUESTS, GET one k-NN model by id,
    POST <index>/_count."""
    if method == "GET" and (path in ALLOWED_GET or MODEL_PATH.match(path)):
        return
    if method == "POST" and COUNT_PATH.match(path):
        return
    raise PermissionError(f"refused {method} {path}: this script only sends its fixed read-only requests")


class ReadOnlyClient:
    def __init__(self, endpoint: str, aws_region: str = "", aws_service: str = ""):
        from opensearchpy import OpenSearch
        u = urlparse(endpoint if "://" in endpoint else f"https://{endpoint}")
        use_ssl = u.scheme == "https"
        kwargs: dict = {"hosts": [{"host": u.hostname, "port": u.port or (443 if use_ssl else 80)}],
                        "use_ssl": use_ssl, "verify_certs": use_ssl, "ssl_show_warn": False}
        if aws_region:
            import boto3
            from opensearchpy import AWSV4SignerAuth, RequestsHttpConnection
            creds = boto3.Session(region_name=aws_region).get_credentials()
            kwargs.update(http_auth=AWSV4SignerAuth(creds, aws_region, aws_service or "es"),
                          connection_class=RequestsHttpConnection)
        elif os.getenv("OPENSEARCH_USER") and os.getenv("OPENSEARCH_PASSWORD"):
            kwargs["http_auth"] = (os.environ["OPENSEARCH_USER"], os.environ["OPENSEARCH_PASSWORD"])
        self._client = OpenSearch(**kwargs)

    def request(self, method: str, path: str, query: str = "", body: dict | None = None):
        check_request(method, path)
        params = dict(p.split("=", 1) for p in query.split("&")) if query else None
        return self._client.transport.perform_request(method, path, params=params, body=body)


def knn_fields_from_mappings(mappings: dict, index_settings: dict) -> dict[str, list[dict]]:
    """index -> its knn_vector fields, for indexes with index.knn true."""
    out = {}
    for index, body in mappings.items():
        st = index_settings.get(index, {}).get("settings", {})
        if str(st.get("index.knn", "false")).lower() != "true":
            continue
        fields = list(walk_knn_fields(body.get("mappings", {}).get("properties", {})))
        if fields:
            out[index] = fields
    return out


def walk_knn_fields(props: dict, prefix: str = "", nested: str | None = None):
    for name, spec in props.items():
        path = f"{prefix}{name}"
        if spec.get("type") == "knn_vector":
            yield {"path": path, "nested": nested, "spec": spec}
        elif "properties" in spec:
            inner_nested = path if spec.get("type") == "nested" else nested
            yield from walk_knn_fields(spec["properties"], path + ".", inner_nested)


def cmd_collect(a: argparse.Namespace) -> int:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    client = ReadOnlyClient(a.endpoint, a.aws_region, a.aws_service)
    for name, (path, query) in BASE_REQUESTS.items():
        try:
            data = client.request("GET", path, query)
        except PermissionError:
            raise
        except Exception as e:  # noqa: BLE001 - report every failed read, keep the optional ones going
            if name in OPTIONAL_FILES:
                print(f"SKIPPED {name}: {type(e).__name__}: {e}")
                continue
            print(f"FAILED {name}: {type(e).__name__}: {e}")
            return 2
        (out / name).write_text(json.dumps(data, indent=1))
        print(f"WROTE {out / name}")
    fields = knn_fields_from_mappings(load(out, "mappings.json"), load(out, "index_settings.json"))
    for index, fs in fields.items():
        for f in fs:
            data = client.request("POST", f"/{index}/_count", body=count_body(f["path"], f["nested"]))
            (out / count_file(index, f["path"])).write_text(json.dumps(data))
            print(f"WROTE {out / count_file(index, f['path'])}")
    for model_id in model_ids(fields):
        target = out / model_file(model_id)
        try:
            data = client.request("GET", model_path(model_id), MODEL_QUERY)
        except Exception as error:  # noqa: BLE001 - analyze reports the field as not estimated
            print(f"SKIPPED {target.name}: {type(error).__name__}: {error}")
            continue
        target.write_text(json.dumps(data, indent=1))
        print(f"WROTE {target}")
    print(f"NEXT uv run python scripts/inspect_cluster.py analyze --from {out}")
    return 0


def cmd_commands(a: argparse.Namespace) -> int:
    base = a.endpoint.rstrip("/")
    auth = '-u "$OPENSEARCH_USER:$OPENSEARCH_PASSWORD" '
    out = a.out.rstrip("/")
    if not a.counts:
        print(f"mkdir -p {out}")
        for name, (path, query) in BASE_REQUESTS.items():
            url = base + path + (f"?{query}" if query else "")
            print(f"curl -s {auth}'{url}' -o {out}/{name}")
        print(f"# then: inspect_cluster.py commands --endpoint {base} --out {out} --counts  (counts and models)")
        return 0
    try:
        fields = knn_fields_from_mappings(load(Path(out), "mappings.json"), load(Path(out), "index_settings.json"))
    except FileNotFoundError as e:
        print(f"MISSING {e.filename}: run the commands without --counts first")
        return 2
    for index, fs in fields.items():
        for f in fs:
            body = json.dumps(count_body(f["path"], f["nested"]))
            print(f"curl -s {auth}-H 'Content-Type: application/json' -X POST '{base}/{quote(index)}/_count' "
                  f"-d '{body}' -o '{out}/{count_file(index, f['path'])}'")
    for model_id in model_ids(fields):
        print(f"curl -s {auth}'{base}{model_path(model_id)}?{MODEL_QUERY}' -o '{out}/{model_file(model_id)}'")
    return 0


# --- analysis ----------------------------------------------------------------------------------------------

def load(d: Path, name: str):
    return json.loads((d / name).read_text())


def parse_bytes(v: str) -> float | None:
    """'40gb' -> bytes; None for a percentage or an unparseable value."""
    m = re.fullmatch(r"\s*([\d.]+)\s*(b|kb|mb|gb|tb)?\s*", str(v).lower())
    if not m:
        return None
    mult = {"b": 1, None: 1, "kb": 2 ** 10, "mb": 2 ** 20, "gb": 2 ** 30, "tb": 2 ** 40}[m.group(2)]
    return float(m.group(1)) * mult


def cluster_setting(cs: dict, key: str, default=None):
    for scope in ("transient", "persistent", "defaults"):
        if key in cs.get(scope, {}):
            return cs[scope][key]
    return default


def field_model(spec: dict, st: dict) -> dict:
    """Engine, memory manager, bytes-per-dimension compression and M for one knn_vector field with a method
    in its mapping. Trained-model (model_id) fields go through model_variant instead."""
    notes = []
    method = spec.get("method") or {}
    engine = method.get("engine") or ("lucene" if spec.get("mode") == "on_disk" and
                                      spec.get("compression_level") == "4x" else "faiss")
    if not method.get("engine"):
        notes.append("engine not in the mapping; assumed " + engine)
    params = method.get("parameters") or {}
    m = int(params.get("m", 16))
    algo = method.get("name", "hnsw")
    dtype = spec.get("data_type", "float")
    mode = spec.get("mode", "in_memory")
    level = spec.get("compression_level")
    base = {"float": 1, "half_float": 2, "byte": 4, "binary": 32}.get(dtype, 1)
    if level:
        comp = base * int(level.rstrip("x"))
    elif mode == "on_disk":
        comp = 32
    else:
        enc = (params.get("encoder") or {})
        etype = (enc.get("parameters") or {}).get("type")
        if enc.get("name") == "sq" and engine == "faiss":
            comp = 4 if etype == "int8" else 2
        elif enc.get("name") == "sq" and engine == "lucene":
            comp = 4
        elif enc.get("name") in ("binary", "pq"):
            comp = 32
            notes.append(f"encoder {enc.get('name')}: compression assumed 32x")
        else:
            comp = base
    mos = str(st.get("index.knn.memory_optimized_search", "false")).lower() == "true"
    if mode == "on_disk" and (level == "1x" or comp == 1):
        mos = True
    mmap = engine == "lucene" or mos
    return {"engine": engine, "mode": mode, "algo": algo, "m": m, "compression": comp, "dataType": dtype,
            "mmap": mmap, "memoryOptimizedSearch": mos, "notes": notes}


# Defaults from the Faiss method and encoder parameter tables, used when the model definition leaves one out.
IVF_NLIST_DEFAULT = 4
HNSW_M_DEFAULT = 16
PQ_M_DEFAULT = 1
PQ_CODE_SIZE_DEFAULT = 8
HNSW_MODEL_COMPRESSION = {"float": 1, "byte": 4, "binary": 32}   # flat vectors, by data type


def model_variant(model: dict) -> dict:
    """What a trained model holds, read from its GET _plugins/_knn/models/<id> response: method, encoder, their
    parameters, and the documented formula that sizes it. When no documented formula applies, 'formula' is None
    and 'reason' says why; the field is then not estimated (never sized with HNSW defaults)."""
    definition = model.get("model_definition")
    data_type = model.get("data_type", "float")
    engine = model.get("engine", "faiss")
    variant = {"engine": engine, "dimension": int(model.get("dimension") or 0), "dataType": data_type,
               "spaceType": model.get("space_type"), "algo": None, "encoder": None, "label": "unknown",
               "parameters": {}, "compression": None, "formula": None, "reason": None}
    if not isinstance(definition, dict) or not definition.get("name"):
        variant["reason"] = "the model response has no model_definition (method and parameters)"
        return variant
    method_name = str(definition["name"])
    method_params = definition.get("parameters") or {}
    encoder = method_params.get("encoder") or {}
    encoder_name = str(encoder.get("name", "flat"))
    encoder_params = encoder.get("parameters") or {}
    label = method_name if encoder_name == "flat" else f"{method_name}+{encoder_name}"
    shown: dict = {}
    if method_name == "ivf":
        shown["nlist"] = int(method_params.get("nlist", IVF_NLIST_DEFAULT))
    elif method_name == "hnsw":
        shown["m"] = int(method_params.get("m", HNSW_M_DEFAULT))
    if encoder_name == "pq":
        shown["pq_m"] = int(encoder_params.get("m", PQ_M_DEFAULT))
        shown["code_size"] = int(encoder_params.get("code_size", PQ_CODE_SIZE_DEFAULT))
    sq_bits = None
    if encoder_name == "sq":
        shown["sq_type"] = encoder_params.get("type", "fp16")
        if encoder_params.get("bits") is not None:
            sq_bits = int(encoder_params["bits"])
            shown["sq_bits"] = sq_bits
    variant.update(algo=method_name, encoder=encoder_name, label=label, parameters=shown)
    describe = f"{label} with data_type {data_type}"
    if encoder_name == "sq":
        describe += f" and sq bits={sq_bits}" if sq_bits is not None else f" and sq {shown['sq_type']}"
    mode, level = model.get("mode"), model.get("compression_level")
    sq_16_bit = encoder_name == "sq" and sq_bits in (None, 16) and data_type == "float"
    formula, compression = None, None
    if engine != "faiss":
        variant["reason"] = (f"engine {engine}: no documented formula for a trained {label} model, "
                             "can't be estimated yet")
        return variant
    if mode == "on_disk" or level not in (None, "1x"):
        variant["reason"] = (f"{describe} trained with mode={mode} compression_level={level}: no documented "
                             "formula, can't be estimated yet")
        return variant
    if method_name == "ivf":
        if encoder_name == "flat" and data_type in ("float", "byte"):
            formula = "ivf"
        elif encoder_name == "flat" and data_type == "binary":
            formula = "ivf_binary"
        elif sq_16_bit:
            formula = "ivf_sq16"
        elif encoder_name == "pq" and data_type == "float":
            formula = "ivf_pq"
    elif method_name == "hnsw":
        if encoder_name == "pq" and data_type == "float":
            formula = "hnsw_pq"
        elif encoder_name == "flat" and data_type in HNSW_MODEL_COMPRESSION:
            formula, compression = "hnsw", HNSW_MODEL_COMPRESSION[data_type]
        elif sq_16_bit:
            formula, compression = "hnsw", 2
    variant.update(formula=formula, compression=compression)
    if formula is None:
        variant["reason"] = f"{describe}: no documented formula, can't be estimated yet"
    return variant


def needs_segments(variant: dict) -> bool:
    return variant["formula"] in ("ivf_pq", "hnsw_pq")


def model_memory_bytes(variant: dict, vectors: int, segment_count: int) -> float:
    """k-NN memory of one copy of a trained-model field, from the documented formula for its variant."""
    dimension, params, formula = variant["dimension"], variant["parameters"], variant["formula"]
    if formula == "ivf":
        bytes_per_dimension = 1 if variant["dataType"] == "byte" else 4
        return ivf_memory_bytes(dimension, vectors, params["nlist"], bytes_per_dimension)
    if formula == "ivf_sq16":
        return ivf_memory_bytes(dimension, vectors, params["nlist"], 2)
    if formula == "ivf_binary":
        return ivf_binary_memory_bytes(dimension, vectors, params["nlist"])
    if formula == "ivf_pq":
        return ivf_pq_memory_bytes(dimension, vectors, params["nlist"], params["pq_m"], params["code_size"],
                                   segment_count)
    if formula == "hnsw_pq":
        return hnsw_pq_memory_bytes(dimension, vectors, params["m"], params["pq_m"], params["code_size"],
                                    segment_count)
    if formula == "hnsw":
        return memory_per_vector(dimension, params["m"], variant["compression"]) * vectors
    raise ValueError(f"no formula for {variant['label']}")


def primary_segment_counts(cat_segments: list[dict]) -> dict[str, int]:
    """index -> number of segments over all its primary shards."""
    counts: dict[str, int] = {}
    for segment in cat_segments:
        if segment.get("prirep") == "p":
            counts[segment["index"]] = counts.get(segment["index"], 0) + 1
    return counts


def variant_text(variant: dict) -> str:
    """e.g. 'method=ivf+pq nlist=128 pq_m=64 code_size=8' for the FIELD line."""
    return " ".join([f"method={variant['label']}"] + [f"{name}={value}" for name, value in
                                                       variant["parameters"].items()])


def source_keeps_vector(index_mapping: dict, st: dict, field: str, major: int) -> bool:
    src = index_mapping.get("mappings", {}).get("_source", {})
    if src.get("enabled") is False:
        return False
    if any(field == e or (e.endswith("*") and field.startswith(e[:-1])) for e in src.get("excludes", [])):
        return False
    derived = st.get("index.knn.derived_source.enabled")
    if derived is None:
        return major < 3          # 3.x: derived source is on by default for k-NN indexes
    return str(derived).lower() != "true"


def model_field_entry(data_dir: Path, spec: dict, index_settings: dict, vectors: int, index: str,
                      primary_segments: dict[str, int] | None) -> dict:
    """The field entry for a trained-model (model_id) field. 'estimated' is False, with a reason and a
    recommendation, when the model file or (for PQ) the segments file is missing or no documented formula
    fits; such a field is left out of every memory total and check."""
    model_id = str(spec["model_id"])
    entry = {"modelId": model_id, "engine": "faiss", "mode": "in_memory", "algo": None, "m": None,
             "compression": None, "dataType": None, "dimension": int(spec.get("dimension") or 0), "vectors": vectors,
             "mmap": False, "memoryOptimizedSearch": False, "notes": [], "variant": None, "segments": None,
             "estimated": False, "notEstimatedReason": None, "knnGBPerCopy": None, "knnGBTotal": None,
             "recommendation": ""}
    model_path_on_disk = data_dir / model_file(model_id)
    if not model_path_on_disk.exists():
        entry["notEstimatedReason"] = f"model {model_id}: {model_path_on_disk.name} is missing, can't be estimated"
        entry["recommendation"] = (f"Save GET {model_path(model_id)}?{MODEL_QUERY} as {model_path_on_disk.name} "
                                   "(collect and commands --counts do this) and analyze again. This field is left out "
                                   "of every memory total and check until then.")
        return entry
    variant = model_variant(load(data_dir, model_path_on_disk.name))
    entry.update(engine=variant["engine"], algo=variant["algo"], dataType=variant["dataType"],
                 dimension=variant["dimension"] or entry["dimension"], compression=variant["compression"],
                 variant=variant_text(variant), m=variant["parameters"].get("m"))
    if variant["reason"]:
        entry["notEstimatedReason"] = f"model {model_id}: {variant['reason']}"
        entry["recommendation"] = ("Size this field by hand. It is left out of every memory total and check, so the "
                                   "node totals above are too low by its memory.")
        return entry
    segment_count = 0
    if needs_segments(variant):
        if primary_segments is None:
            entry["notEstimatedReason"] = (f"model {model_id} ({variant['label']}): cat_segments.json is missing; PQ "
                                           "memory depends on the segment count, can't be estimated")
            entry["recommendation"] = ("Save GET /_cat/segments?format=json&bytes=b&h=index,shard,prirep,segment as "
                                       "cat_segments.json and analyze again. This field is left out of every memory "
                                       "total and check until then.")
            return entry
        segment_count = primary_segments.get(index, 0)
        entry["segments"] = segment_count
    if variant["formula"] == "hnsw":
        entry["memoryOptimizedSearch"] = str(index_settings.get("index.knn.memory_optimized_search",
                                                                "false")).lower() == "true"
        entry["mmap"] = entry["memoryOptimizedSearch"]     # IVF and PQ always load into native memory
    per_copy_gb = model_memory_bytes(variant, vectors, segment_count) / GiB
    entry.update(estimated=True, knnGBPerCopy=round(per_copy_gb, 2))
    return entry


def analyze(d: Path, headroom: float = DEFAULT_HEADROOM) -> dict:
    root = load(d, "root.json")
    version = root.get("version", {}).get("number", "0")
    major = int(version.split(".")[0] or 0)
    nodes_stats = load(d, "nodes_stats.json")["nodes"]
    cs = load(d, "cluster_settings.json")
    cat_idx = {r["index"]: r for r in load(d, "cat_indices.json")}
    settings = load(d, "index_settings.json")
    mappings = load(d, "mappings.json")
    shards = load(d, "cat_shards.json")
    knn_stats = load(d, "knn_stats.json") if (d / "knn_stats.json").exists() else None
    primary_segments = (primary_segment_counts(load(d, "cat_segments.json"))
                        if (d / "cat_segments.json").exists() else None)

    findings: list[dict] = []

    def add(fid, sev, subject, evidence, rec):
        findings.append({"id": fid, "severity": sev, "subject": subject, "evidence": evidence,
                         "recommendation": rec})

    # data nodes
    data_nodes = {}
    for nid, n in nodes_stats.items():
        if not any(r.startswith("data") for r in n.get("roles", [])):
            continue
        data_nodes[n["name"]] = {"id": nid, "ramGB": n["os"]["mem"]["total_in_bytes"] / GiB,
                                 "heapGB": n["jvm"]["mem"]["heap_max_in_bytes"] / GiB}
    cb_raw = str(cluster_setting(cs, "knn.memory.circuit_breaker.limit", "50%"))
    cb_abs = parse_bytes(cb_raw) if not cb_raw.endswith("%") else None
    cb_frac = float(cb_raw.rstrip("%")) / 100 if cb_raw.endswith("%") else DEFAULT_CB_LIMIT
    if cb_raw not in ("50%", "50.0%"):
        add("CB_LIMIT_CUSTOM", "info", "cluster", f"knn.memory.circuit_breaker.limit={cb_raw}",
            "Budgets below use this limit. The default is 50%.")
    for name, n in data_nodes.items():
        n["cbBudgetGB"] = cb_abs / GiB if cb_abs else knn_budget_gb(n["ramGB"], False, n["heapGB"], cb_frac)
        n["mmapBudgetGB"] = knn_budget_gb(n["ramGB"], True, n["heapGB"])
        n["cbGB"] = n["mmapGB"] = 0.0
        if n["heapGB"] > 32:
            add("HEAP_OVER_32GB", "warn", name, f"heap {n['heapGB']:.1f} GB",
                "Set the heap to about 31 GB or less: above that the JVM loses compressed object pointers, and "
                "the extra heap comes out of the native memory the k-NN graphs need.")

    # k-NN indexes and fields
    indexes = []
    fields_by_index = knn_fields_from_mappings(mappings, settings)
    for index, fields in fields_by_index.items():
        st = settings[index]["settings"]
        ci = cat_idx.get(index, {})
        pri, rep = int(ci.get("pri", 1)), int(ci.get("rep", 0))
        docs, deleted = int(ci.get("docs.count") or 0), int(ci.get("docs.deleted") or 0)
        pri_store_gb = float(ci.get("pri.store.size") or 0) / GiB
        idx = {"index": index, "primaries": pri, "replicas": rep, "docs": docs, "deleted": deleted,
               "priStoreGB": round(pri_store_gb, 1), "fields": []}
        for f in fields:
            spec = f["spec"]
            cf = d / count_file(index, f["path"])
            if cf.exists():
                live = int(load(d, cf.name).get("count", 0))
                basis = "nested parent count (a lower bound)" if f["nested"] else "_count exists"
            else:
                live = docs
                basis = "docs.count (no _count file; includes nested documents)"
            vectors = live + deleted
            if "model_id" in spec:
                fe = model_field_entry(d, spec, st, vectors, index, primary_segments)
                fe.update(field=f["path"], nested=f["nested"], vectorBasis=basis)
                if not fe["estimated"]:
                    add("FIELD_NOT_ESTIMATED", "warn", f"{index}.{f['path']}", fe["notEstimatedReason"],
                        fe.pop("recommendation"))
                else:
                    fe.pop("recommendation")
                    fe["knnGBTotal"] = round(fe["knnGBPerCopy"] * (1 + rep), 2)
            else:
                fm = field_model(spec, st)
                dim = int(spec.get("dimension", 0))
                per_copy_gb = memory_per_vector(dim, fm["m"], fm["compression"]) * vectors / GiB
                fe = dict(fm, field=f["path"], nested=f["nested"], dimension=dim, vectors=vectors,
                          vectorBasis=basis, estimated=True, knnGBPerCopy=round(per_copy_gb, 2),
                          knnGBTotal=round(per_copy_gb * (1 + rep), 2))
            idx["fields"].append(fe)
            if fe["engine"] == "nmslib":
                add("NMSLIB_DEPRECATED", "warn", f"{index}.{f['path']}", "engine nmslib",
                    "nmslib is deprecated. Reindex into a faiss field.")
            if source_keeps_vector(mappings[index], st, f["path"], major):
                add("VECTOR_IN_SOURCE", "warn", f"{index}.{f['path']}",
                    f"vectors are stored in _source (OpenSearch {version})",
                    "Exclude the vector from _source to cut disk: on 3.x keep index.knn.derived_source.enabled "
                    "true (the default); on 2.x add the field to _source.excludes. Needs a reindex.")
            for n in fe["notes"]:
                add("FIELD_NOTE", "info", f"{index}.{f['path']}", n, "Check the estimate for this field by hand.")
        indexes.append(idx)

        # shard size, deletes, replicas
        if pri and pri_store_gb / pri > MAX_SHARD_GB:
            need = math.ceil(pri_store_gb / MAX_SHARD_GB)
            add("SHARD_TOO_LARGE", "warn", index, f"{pri_store_gb / pri:.1f} GB per primary shard",
                f"Keep primaries at or under {MAX_SHARD_GB} GB: use at least {need} primaries "
                "(the _split API or a reindex), rounded so the copies spread evenly over the data nodes.")
        if docs and deleted / (docs + deleted) > 0.1:
            add("DELETED_DOCS", "warn", index, f"{deleted} deleted of {docs + deleted} documents",
                "Deleted vectors stay in the graphs and use memory until their segments merge. Consider a force "
                "merge with only_expunge_deletes=true at a quiet time.")
        if rep == 0:
            add("NO_REPLICAS", "info", index, "0 replicas", "One node loss makes this index unavailable.")
        copies = pri * (1 + rep)
        if data_nodes and copies >= len(data_nodes) and copies % len(data_nodes):
            add("SHARDS_UNEVEN", "info", index, f"{copies} shard copies over {len(data_nodes)} data nodes",
                "Some nodes hold more of this index than others. Pick a primary count whose copies divide "
                "evenly by the data node count.")

    # per node k-NN memory from shard placement
    per_shard = {}
    for idx in indexes:
        for fe in idx["fields"]:
            if not fe["estimated"]:
                continue
            kind = "mmapGB" if fe["mmap"] else "cbGB"
            per_shard.setdefault(idx["index"], {"cbGB": 0.0, "mmapGB": 0.0})[kind] += \
                fe["knnGBPerCopy"] / max(1, idx["primaries"])
    for s in shards:
        if s.get("state") != "STARTED" or s["index"] not in per_shard or s.get("node") not in data_nodes:
            continue
        for k, v in per_shard[s["index"]].items():
            data_nodes[s["node"]][k] += v

    total_cb = sum(n["cbGB"] for n in data_nodes.values())
    total_mmap = sum(n["mmapGB"] for n in data_nodes.values())
    for name, n in data_nodes.items():
        if n["cbGB"]:
            u = n["cbGB"] / n["cbBudgetGB"] if n["cbBudgetGB"] else math.inf
            n["cbUtilization"] = round(u, 3)
            if u > 0.9:
                add("BREAKER_CRITICAL", "critical", name, f"{n['cbGB']:.1f} of {n['cbBudgetGB']:.1f} GB k-NN budget",
                    "The circuit breaker will evict graphs or block loads. Add data nodes, use larger nodes, or move "
                    "to a compressed mapping (see COMPRESSION_OPTION).")
            elif u > 0.8:
                add("BREAKER_AT_RISK", "warn", name, f"{n['cbGB']:.1f} of {n['cbBudgetGB']:.1f} GB k-NN budget",
                    "Little room for growth or merges. Plan more capacity or compression.")
        need = n["heapGB"] + n["cbGB"] + n["mmapGB"]
        if n["mmapGB"] and need > n["ramGB"]:
            add("PAGE_CACHE_SHORT", "warn", name,
                f"heap {n['heapGB']:.1f} + k-NN {n['cbGB'] + n['mmapGB']:.1f} GB > RAM {n['ramGB']:.1f} GB",
                "mmap-backed vectors (lucene or memory-optimized search) will page-fault and slow down searches. "
                "Add memory or compress.")
    loads = [n["cbGB"] + n["mmapGB"] for n in data_nodes.values()]
    if loads and sum(loads):
        avg = sum(loads) / len(loads)
        ratio = max(loads) / avg
        if ratio > 1.2:
            hot = max(data_nodes, key=lambda k: data_nodes[k]["cbGB"] + data_nodes[k]["mmapGB"])
            add("MEMORY_IMBALANCE", "critical" if ratio > 1.5 and data_nodes[hot].get("cbUtilization", 0) > 0.8
                else "warn", hot, f"hottest node holds {ratio:.2f}x the average k-NN memory",
                "Spread k-NN shard copies evenly: fix the primary count (SHARDS_UNEVEN), or set "
                "index.routing.allocation.total_shards_per_node on the k-NN indexes.")

    # k-NN stats from the plugin, if present
    if knn_stats:
        if knn_stats.get("circuit_breaker_triggered"):
            add("BREAKER_TRIGGERED", "critical", "cluster", "circuit_breaker_triggered=true",
                "The k-NN circuit breaker has tripped. See the BREAKER findings for which nodes are over budget.")
        id_to_name = {n["id"]: name for name, n in data_nodes.items()}
        for nid, ns in knn_stats.get("nodes", {}).items():
            name = id_to_name.get(nid)
            if name:
                data_nodes[name]["observedGraphGB"] = round(ns.get("graph_memory_usage", 0) / 2 ** 20, 2)
                if ns.get("eviction_count", 0) and ns.get("cache_capacity_reached"):
                    add("GRAPH_EVICTIONS", "warn", name, f"eviction_count={ns['eviction_count']}",
                        "Graphs are being evicted because the cache is full. Searches reload them from disk.")

    # right-sizing and compression options at the current node size
    if data_nodes and indexes:
        ram = min(n["ramGB"] for n in data_nodes.values())
        heap = min(n["heapGB"] for n in data_nodes.values())
        size = [NodeSize(f"{ram:.0f}GB", ram, None)]
        reps = max(i["replicas"] for i in indexes)
        cur_nodes = len(data_nodes)
        cb_primary = sum(f["knnGBPerCopy"] for i in indexes for f in i["fields"] if f["estimated"] and not f["mmap"])
        disk_primary = sum(i["priStoreGB"] for i in indexes)
        skipped = sum(1 for i in indexes for f in i["fields"] if not f["estimated"])
        skipped_note = f" (leaves out {skipped} field(s) not estimated)" if skipped else ""
        if cb_primary and not total_mmap:
            now = fit(cb_primary, disk_primary, reps, size, False, heap, cb_frac, headroom, max_nodes=200)
            if now and now.nodes < cur_nodes:
                add("RIGHT_SIZE", "info", "cluster",
                    f"k-NN memory fits on {now.nodes} of the {cur_nodes} data nodes"
                    + (f" with {headroom:.0%} headroom" if headroom else "") + skipped_note,
                    "The cluster has spare k-NN memory. If nothing else needs the nodes, it can shrink.")
        # HNSW mapping fields only: trained-model (IVF/PQ) fields are never compression candidates
        uncompressed = [(i, f) for i in indexes for f in i["fields"] if "modelId" not in f
                        and f["compression"] <= 2 and not f["mmap"] and f["algo"] == "hnsw"]
        if uncompressed:
            def gb(fn, comp):
                return sum(fn(f["dimension"], f["m"], comp) * f["vectors"] / GiB for _, f in uncompressed)
            cur_disk = sum(disk_per_vector(f["dimension"], f["m"], f["compression"]) * f["vectors"] / GiB
                           for _, f in uncompressed)
            other_disk = max(0.0, disk_primary - cur_disk)      # everything that is not these vector fields
            for key in ("8x", "16x", "32x"):
                mp = MAPPINGS[key]
                primary = cb_primary - sum(f["knnGBPerCopy"] for _, f in uncompressed) + \
                    gb(memory_per_vector, mp.compression)
                disk = other_disk + gb(disk_per_vector, mp.compression)
                shape = fit(primary, disk, reps, size, False, heap, cb_frac, headroom, max_nodes=200)
                if shape and shape.nodes < cur_nodes:
                    add("COMPRESSION_OPTION", "info", ", ".join(f"{i['index']}.{f['field']}" for i, f in uncompressed),
                        f"on_disk {key}: k-NN memory {primary * (1 + reps):.1f} GB, fits {shape.nodes} x "
                        f"{size[0].label} nodes (now {cur_nodes})" + skipped_note,
                        f"Reindex into an on_disk mapping with compression_level {key} to run on fewer nodes. "
                        "Test recall on your own queries first; rescoring reads full-precision vectors from disk.")
                    break

    sev_rank = {"critical": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda f: sev_rank[f["severity"]])
    return {"version": version, "dataNodes": {k: {kk: (round(vv, 2) if isinstance(vv, float) else vv)
                                                  for kk, vv in v.items()} for k, v in data_nodes.items()},
            "cbLimit": cb_raw, "totalKnnGB": {"circuitBreaker": round(total_cb, 1), "mmap": round(total_mmap, 1)},
            "indexes": indexes, "findings": findings}


def cmd_analyze(a: argparse.Namespace) -> int:
    d = Path(a.from_dir)
    missing = [n for n in BASE_REQUESTS if n not in OPTIONAL_FILES and not (d / n).exists()]
    if missing:
        print("MISSING " + ", ".join(missing))
        return 2
    out = analyze(d, a.headroom)
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"CLUSTER version={out['version']} dataNodes={len(out['dataNodes'])} cbLimit={out['cbLimit']} "
              f"knnGB(cb)={out['totalKnnGB']['circuitBreaker']} knnGB(mmap)={out['totalKnnGB']['mmap']}")
        for name, n in out["dataNodes"].items():
            print(f"NODE {name} ram={n['ramGB']}GB heap={n['heapGB']}GB knn(cb)={n['cbGB']}/{n['cbBudgetGB']}GB "
                  f"knn(mmap)={n['mmapGB']}GB" + (f" observed={n['observedGraphGB']}GB"
                                                  if "observedGraphGB" in n else ""))
        for i in out["indexes"]:
            for f in i["fields"]:
                if "modelId" in f:
                    knn_text = f"knnGB={f['knnGBTotal']}" if f["estimated"] else "knnGB=not-estimated"
                    segments_text = f" segments={f['segments']}" if f["segments"] is not None else ""
                    print(f"FIELD {i['index']}.{f['field']} dim={f['dimension']} engine={f['engine']} "
                          f"model={f['modelId']} {f['variant'] or 'method=unknown'}{segments_text} "
                          f"vectors={f['vectors']} shards={i['primaries']}p/{i['replicas']}r {knn_text} "
                          f"({f['vectorBasis']})")
                    continue
                print(f"FIELD {i['index']}.{f['field']} dim={f['dimension']} engine={f['engine']} mode={f['mode']} "
                      f"compression={f['compression']}x m={f['m']} vectors={f['vectors']} "
                      f"shards={i['primaries']}p/{i['replicas']}r knnGB={f['knnGBTotal']} ({f['vectorBasis']})")
        for f in out["findings"]:
            print(f"FINDING {f['severity'].upper()} {f['id']} [{f['subject']}] {f['evidence']} -> "
                  f"{f['recommendation']}")
    return 1 if any(f["severity"] == "critical" for f in out["findings"]) else 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="run the read-only requests and save the responses")
    c.add_argument("--endpoint", required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--aws-region", default="")
    c.add_argument("--aws-service", default="es", choices=["es"])
    k = sub.add_parser("commands", help="print the requests as curl commands")
    k.add_argument("--endpoint", required=True)
    k.add_argument("--out", required=True)
    k.add_argument("--counts", action="store_true", help="print the _count commands (needs mappings.json)")
    z = sub.add_parser("analyze", help="analyze saved responses")
    z.add_argument("--from", dest="from_dir", required=True)
    z.add_argument("--headroom", type=float, default=DEFAULT_HEADROOM,
                   help="spare k-NN budget per node for the RIGHT_SIZE and COMPRESSION_OPTION checks (default 0)")
    z.add_argument("--json", action="store_true")
    a = p.parse_args(sys.argv[1:] if argv is None else argv)
    return {"collect": cmd_collect, "commands": cmd_commands, "analyze": cmd_analyze}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
