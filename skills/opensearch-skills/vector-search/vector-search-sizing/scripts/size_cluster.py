#!/usr/bin/env python3
"""Size a cluster for a new vector search workload from memory: one row per knn_vector mapping option.

For every mapping option (fp32, fp16, 4x, 8x, 16x, 32x) prints the k-NN memory, the disk, and the cheapest
node shape that holds it: EC2 instance type and count, a generic node size (RAM, heap, vCPU) and count, or a
count of the user's own node size. Shards are capped at 50 GB on disk and spread evenly over the nodes.
Sizing is memory-only: it does not size for query throughput (QPS).

Examples:
  uv run python scripts/size_cluster.py --vectors 100000000 --dim 768 --replicas 1
  uv run python scripts/size_cluster.py --vectors 100000000 --dim 768 --platform generic
  uv run python scripts/size_cluster.py --vectors 100000000 --dim 768 --node-ram 64 --node-vcpu 16
  uv run python scripts/size_cluster.py --vectors 100000000 --dim 768 --emit-mapping 16x --field embedding

Exit codes: 0 ok, 2 bad input, 3 no option fits within --max-nodes.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from knn_model import (  # noqa: E402
    DEFAULT_CB_LIMIT, DEFAULT_HEADROOM, EC2_FAMILIES, EC2_SIZES, GiB, LOCAL_NVME, MAPPINGS, MAX_SHARD_GB,
    MIN_RAM_GB, NodeSize, disk_per_vector, ec2_sizes, fit, generic_sizes, memory_per_vector,
)

SPACE_TYPES = ["l2", "cosinesimil", "innerproduct", "l1", "linf"]


def parse(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="\n".join(__doc__.split("\n")[6:]))
    p.add_argument("--vectors", type=int, required=True, help="total vectors to hold (plan for growth)")
    p.add_argument("--dim", type=int, required=True, help="vector dimension")
    p.add_argument("--m", type=int, default=16, help="HNSW m (default 16)")
    p.add_argument("--replicas", type=int, default=1, help="replica count (default 1)")
    p.add_argument("--mappings", default="all",
                   help=f"comma-separated subset of {','.join(MAPPINGS)} (default all)")
    p.add_argument("--other-bytes", type=float, default=0.0,
                   help="average on-disk bytes of each document's non-vector fields (default 0)")
    p.add_argument("--platform", choices=["ec2", "generic"], default="ec2",
                   help="ec2: instance types; generic: node RAM/vCPU from a 32-512 GB ladder")
    p.add_argument("--arch", choices=sorted(EC2_FAMILIES), default="arm64", help="EC2 architecture")
    p.add_argument("--family", help="EC2 family to size with (default: first of the --arch families)")
    p.add_argument("--max-size", choices=list(EC2_SIZES), default="16xlarge", help="largest EC2 size")
    p.add_argument("--min-ram", type=float, default=MIN_RAM_GB,
                   help="smallest node RAM (GB) to consider for ec2/generic (default 64; 32 allows xlarge)")
    p.add_argument("--node-ram", type=float, help="size for the user's own node with this RAM (GB)")
    p.add_argument("--node-vcpu", type=int, help="vCPU of --node-ram nodes, for the totals only")
    p.add_argument("--heap", type=float, help="JVM heap GB per node (default min(50%% of RAM, 32))")
    p.add_argument("--cb-limit", type=float, default=DEFAULT_CB_LIMIT,
                   help="knn.memory.circuit_breaker.limit as a fraction (default 0.5)")
    p.add_argument("--headroom", type=float, default=DEFAULT_HEADROOM,
                   help="spare k-NN budget per node as a fraction, e.g. 0.2 (default 0: none)")
    p.add_argument("--max-nodes", type=int, default=24, help="largest data node count to consider")
    p.add_argument("--emit-mapping", choices=list(MAPPINGS), help="print the index body for this option")
    p.add_argument("--field", default="embedding", help="vector field name for --emit-mapping")
    p.add_argument("--space-type", choices=SPACE_TYPES, default="l2", help="space type for --emit-mapping")
    p.add_argument("--json", action="store_true", help="print one JSON object")
    a = p.parse_args(argv)

    errs = []
    if a.vectors <= 0 or a.dim <= 0 or a.m <= 0:
        errs.append("--vectors, --dim and --m must be > 0")
    if a.replicas < 0 or a.max_nodes <= 0:
        errs.append("--replicas must be >= 0 and --max-nodes > 0")
    if not 0 < a.cb_limit <= 1 or not 0 <= a.headroom < 5:
        errs.append("--cb-limit must be in (0, 1] and --headroom in [0, 5)")
    if a.heap is not None and a.heap <= 0:
        errs.append("--heap must be > 0")
    if a.min_ram <= 0:
        errs.append("--min-ram must be > 0")
    if a.node_ram is not None and a.node_ram <= 0:
        errs.append("--node-ram must be > 0")
    if a.node_vcpu is not None and a.node_ram is None:
        errs.append("--node-vcpu needs --node-ram")
    if a.other_bytes < 0:
        errs.append("--other-bytes must be >= 0")
    keys = list(MAPPINGS) if a.mappings == "all" else [k.strip() for k in a.mappings.split(",")]
    bad = [k for k in keys if k not in MAPPINGS]
    if bad:
        errs.append(f"--mappings {','.join(bad)}: not one of {','.join(MAPPINGS)}")
    a.mapping_keys = [k for k in MAPPINGS if k in keys]
    if a.family and a.family not in EC2_FAMILIES[a.arch]:
        errs.append(f"--family {a.family}: not one of {','.join(EC2_FAMILIES[a.arch])} for {a.arch}")
    a.family = a.family or EC2_FAMILIES[a.arch][0]
    return a, errs


def node_sizes(a: argparse.Namespace) -> list[NodeSize]:
    if a.node_ram is not None:
        return [NodeSize(f"{a.node_ram:g}GB", a.node_ram, a.node_vcpu)]
    if a.platform == "generic":
        return generic_sizes(a.min_ram)
    return ec2_sizes(a.family, a.max_size, a.min_ram)


def size_option(a: argparse.Namespace, key: str) -> dict:
    mp = MAPPINGS[key]
    knn_gb = memory_per_vector(a.dim, a.m, mp.compression) * a.vectors / GiB
    disk_gb = disk_per_vector(a.dim, a.m, mp.compression, a.other_bytes) * a.vectors / GiB
    shape = fit(knn_gb, disk_gb, a.replicas, node_sizes(a), mp.mmap, a.heap, a.cb_limit, a.headroom,
                a.max_nodes)
    row = {"mapping": key, "mode": mp.mode, "engine": mp.engine, "compressionLevel": mp.compression_level,
           "memoryManager": "page cache (mmap)" if mp.mmap else "k-NN circuit breaker",
           "knnGBPerCopy": round(knn_gb, 1), "knnGBTotal": round(knn_gb * (1 + a.replicas), 1),
           "diskGBPrimary": round(disk_gb, 1), "shape": None}
    if shape:
        row["shape"] = {
            "node": shape.node.label, "nodes": shape.nodes, "ramGB": shape.node.ram_gb,
            "vcpu": shape.node.vcpu, "heapGB": round(shape.heap_gb, 1),
            "primaries": shape.primaries, "replicas": shape.replicas, "shardGB": round(shape.shard_gb, 1),
            "perNodeKnnGB": round(shape.per_node_knn_gb, 1), "budgetGB": round(shape.budget_gb, 1),
            "perNodeDataGB": round(shape.per_node_disk_gb, 1),
            "totalRamGB": shape.total_ram_gb, "totalVcpu": shape.total_vcpu,
        }
        fam = shape.node.label.split(".")[0]
        if mp.mode == "on_disk" and fam in LOCAL_NVME:
            row["shape"]["localNvmeAlternative"] = shape.node.label.replace(fam, LOCAL_NVME[fam], 1)
    return row


def mark_ties(rows: list[dict]) -> None:
    """Flag an option whose shape costs the same as a less-compressed option: it gives up recall for nothing."""
    seen: dict[tuple, str] = {}
    for r in rows:
        s = r["shape"]
        if not s:
            continue
        key = (s["node"], s["nodes"])
        if key in seen:
            r["sameShapeAs"] = seen[key]
        else:
            seen[key] = r["mapping"]


def index_body(a: argparse.Namespace, key: str, primaries: int | None) -> dict:
    mp = MAPPINGS[key]
    field = {"type": "knn_vector", "dimension": a.dim, "space_type": a.space_type, "mode": mp.mode,
             "method": {"name": "hnsw", "engine": mp.engine, "parameters": {"m": a.m}}}
    if mp.compression > 1:
        field["compression_level"] = mp.compression_level
    settings = {"knn": True, "number_of_replicas": a.replicas}
    if primaries:
        settings["number_of_shards"] = primaries
    return {"settings": {"index": settings}, "mappings": {"properties": {a.field: field}}}


def fmt_row(r: dict, totals_vcpu: bool) -> str:
    s = r["shape"]
    head = f"{r['mapping']:<5} knn={r['knnGBTotal']:>8.1f}GB disk={r['diskGBPrimary']:>8.1f}GB "
    if not s:
        return head + "NO_FIT"
    line = (head + f"{s['nodes']} x {s['node']} (heap {s['heapGB']:g}GB) shards={s['primaries']}p/{s['replicas']}r "
            f"shard={s['shardGB']:g}GB perNodeKnn={s['perNodeKnnGB']:g}/{s['budgetGB']:g}GB "
            f"totalRAM={s['totalRamGB']:g}GB")
    if totals_vcpu and s["totalVcpu"] is not None:
        line += f" totalVCPU={s['totalVcpu']}"
    if s.get("localNvmeAlternative"):
        line += f" nvme={s['localNvmeAlternative']}"
    if r.get("sameShapeAs"):
        line += f" SAME_SHAPE_AS={r['sameShapeAs']}"
    return line


def main(argv: list[str] | None = None) -> int:
    a, errs = parse(sys.argv[1:] if argv is None else argv)
    if errs:
        for e in errs:
            print("BAD_INPUT", e)
        return 2
    rows = [size_option(a, k) for k in a.mapping_keys]
    mark_ties(rows)
    platform = "custom" if a.node_ram is not None else a.platform
    out = {"vectors": a.vectors, "dim": a.dim, "m": a.m, "replicas": a.replicas, "otherBytes": a.other_bytes,
           "platform": platform, "family": a.family if platform == "ec2" else None,
           "shardCapGB": MAX_SHARD_GB, "headroom": a.headroom, "cbLimit": a.cb_limit, "options": rows}
    if a.emit_mapping:
        row = next((r for r in rows if r["mapping"] == a.emit_mapping), None) or size_option(a, a.emit_mapping)
        out["indexBody"] = index_body(a, a.emit_mapping, row["shape"]["primaries"] if row["shape"] else None)
    if a.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"WORKLOAD vectors={a.vectors} dim={a.dim} m={a.m} replicas={a.replicas} platform={platform}"
              + (f" family={a.family}" if platform == "ec2" else ""))
        for r in rows:
            print("OPTION " + fmt_row(r, totals_vcpu=True))
        if "indexBody" in out:
            print("INDEX_BODY " + json.dumps(out["indexBody"]))
    return 0 if any(r["shape"] for r in rows) else 3


if __name__ == "__main__":
    sys.exit(main())
