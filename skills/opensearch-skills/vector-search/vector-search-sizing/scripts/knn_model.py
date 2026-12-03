"""Memory, disk and node-shape model for k-NN vector indexes (HNSW, plus IVF and PQ for trained-model fields).

Shared by size_cluster.py (sizing a new workload) and inspect_cluster.py (tuning a running cluster).
No third-party dependencies. See references/memory-model.md for the formulas and a worked example.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

GiB = 2 ** 30
MAX_SHARD_GB = 50          # primary shard size cap (on disk)
DEFAULT_HEADROOM = 0.0     # spare k-NN budget kept on every node; the user decides, none by default
DEFAULT_CB_LIMIT = 0.5     # knn.memory.circuit_breaker.limit default (50%)


@dataclass(frozen=True)
class Mapping:
    """One knn_vector mapping option, ordered from least to most compressed in MAPPINGS."""
    key: str
    mode: str               # in_memory | on_disk
    engine: str             # faiss | lucene
    compression: int        # 1, 2, 4, 8, 16, 32
    mmap: bool              # True: memory comes from the OS page cache (no k-NN circuit breaker)

    @property
    def compression_level(self) -> str:
        return f"{self.compression}x"


MAPPINGS: dict[str, Mapping] = {
    "fp32": Mapping("fp32", "in_memory", "faiss", 1, False),
    "fp16": Mapping("fp16", "in_memory", "faiss", 2, False),
    "4x": Mapping("4x", "on_disk", "lucene", 4, True),
    "8x": Mapping("8x", "on_disk", "faiss", 8, False),
    "16x": Mapping("16x", "on_disk", "faiss", 16, False),
    "32x": Mapping("32x", "on_disk", "faiss", 32, False),
}


def memory_per_vector(dim: int, m: int, compression: int) -> float:
    """Bytes of k-NN memory per vector: the (quantized) vector plus the HNSW links, plus 10% overhead.

    Compression divides only the vector part; the graph part (8 * M bytes) is the same at every level."""
    return 1.1 * (dim * 4 / compression + 8 * m)


def disk_per_vector(dim: int, m: int, compression: int, other_bytes: float = 0.0) -> float:
    """Bytes on disk per vector (one copy): the full-precision vector, which is always kept on disk
    (dim * 4, no overhead factor), plus the k-NN index file (quantized vector + graph, with its 10%
    overhead), plus the document's other fields.

    Assumes vectors are excluded from _source (the default for k-NN indexes on OpenSearch 3.x through
    index.knn.derived_source.enabled)."""
    return dim * 4 + memory_per_vector(dim, m, compression) + other_bytes


# --- trained-model (IVF and PQ) fields: the documented memory formulas, in bytes for one shard copy set ------
# Each returns the k-NN memory for `vectors` vectors held in `segment_count` segments (one copy of the index).
# PQ code books are stored once per segment, so the PQ formulas grow with the segment count.

def ivf_memory_bytes(dimension: int, vectors: int, nlist: int, bytes_per_dimension: float) -> float:
    """IVF with flat (or 16-bit sq) vectors: 1.1 * ((bytes_per_dimension * dimension * vectors)
    + (4 * nlist * dimension)). bytes_per_dimension is 4 for float, 2 for sq 16-bit and 1 for byte."""
    return 1.1 * (bytes_per_dimension * dimension * vectors + 4 * nlist * dimension)


def ivf_binary_memory_bytes(dimension: int, vectors: int, nlist: int) -> float:
    """IVF with binary vectors (dimension in bits): 1.1 * (((dimension / 8) * vectors) + (nlist * dimension / 8))."""
    return 1.1 * ((dimension / 8) * vectors + nlist * dimension / 8)


def ivf_pq_memory_bytes(dimension: int, vectors: int, nlist: int, pq_m: int, code_size: int,
                        segment_count: int) -> float:
    """IVF with PQ: 1.1 * (((code_size / 8) * pq_m + 24) * vectors
    + segment_count * (2^code_size * 4 * dimension + 4 * nlist * dimension))."""
    per_segment = 2 ** code_size * 4 * dimension + 4 * nlist * dimension
    return 1.1 * (((code_size / 8) * pq_m + 24) * vectors + segment_count * per_segment)


def hnsw_pq_memory_bytes(dimension: int, vectors: int, hnsw_m: int, pq_m: int, code_size: int,
                         segment_count: int) -> float:
    """HNSW with PQ: 1.1 * (((code_size / 8) * pq_m + 24 + 8 * hnsw_m) * vectors
    + segment_count * (2^code_size * 4 * dimension))."""
    return 1.1 * (((code_size / 8) * pq_m + 24 + 8 * hnsw_m) * vectors
                  + segment_count * (2 ** code_size * 4 * dimension))


def heap_gb(ram_gb: float, heap: float | None = None) -> float:
    """JVM heap: the given value, else min(50% of RAM, 32 GB)."""
    return float(heap) if heap is not None else min(ram_gb / 2, 32.0)


def knn_budget_gb(ram_gb: float, mmap: bool, heap: float | None = None,
                  cb_limit: float = DEFAULT_CB_LIMIT) -> float:
    """k-NN memory one node can hold.

    Circuit breaker (faiss without memory-optimized search): (RAM - heap) * cb_limit; above it the breaker
    evicts graphs and blocks new loads. mmap (lucene, or memory-optimized search): RAM - heap; above it
    searches page-fault and latency degrades."""
    free = max(0.0, ram_gb - heap_gb(ram_gb, heap))
    return free if mmap else free * cb_limit


@dataclass(frozen=True)
class NodeSize:
    label: str              # e.g. "r7g.4xlarge" or "128GB"
    ram_gb: float
    vcpu: int | None


EC2_SIZES = {  # size -> (RAM GB, vCPU) for the r (memory-optimized) families
    "xlarge": (32, 4), "2xlarge": (64, 8), "4xlarge": (128, 16), "8xlarge": (256, 32),
    "12xlarge": (384, 48), "16xlarge": (512, 64),
}
EC2_FAMILIES = {"arm64": ["r7g", "r8g", "r6g"], "x86_64": ["r7i", "r6i"]}
LOCAL_NVME = {"r7g": "r7gd", "r6g": "r6gd", "r8g": "r8gd", "r6i": "r6id"}
GENERIC_RAM_GB = [32, 64, 128, 256, 384, 512]      # generic ladder, 8 GB RAM per vCPU
MIN_RAM_GB = 64    # default smallest node: below it the heap leaves little k-NN budget and few vCPUs


def ec2_sizes(family: str, max_size: str = "16xlarge", min_ram_gb: float = MIN_RAM_GB) -> list[NodeSize]:
    cap = EC2_SIZES[max_size][0]
    return [NodeSize(f"{family}.{s}", r, v) for s, (r, v) in EC2_SIZES.items() if min_ram_gb <= r <= cap]


def generic_sizes(min_ram_gb: float = MIN_RAM_GB) -> list[NodeSize]:
    return [NodeSize(f"{r}GB", r, r // 8) for r in GENERIC_RAM_GB if r >= min_ram_gb]


def balanced_primaries(min_primaries: int, nodes: int, replicas: int) -> int:
    """Smallest primary count >= min_primaries whose shard copies spread evenly over the nodes
    (copies divisible by nodes, and at least one copy per node)."""
    copies = 1 + replicas
    step = nodes // math.gcd(nodes, copies)
    return max(step, math.ceil(min_primaries / step) * step)


@dataclass(frozen=True)
class Shape:
    node: NodeSize
    nodes: int
    primaries: int
    replicas: int
    per_node_knn_gb: float
    budget_gb: float
    heap_gb: float
    shard_gb: float
    per_node_disk_gb: float

    @property
    def total_ram_gb(self) -> float:
        return self.node.ram_gb * self.nodes

    @property
    def total_vcpu(self) -> int | None:
        return None if self.node.vcpu is None else self.node.vcpu * self.nodes

    @property
    def utilization(self) -> float:
        return self.per_node_knn_gb / self.budget_gb if self.budget_gb else math.inf


def fit(primary_knn_gb: float, primary_disk_gb: float, replicas: int, sizes: list[NodeSize], mmap: bool,
        heap: float | None = None, cb_limit: float = DEFAULT_CB_LIMIT, headroom: float = DEFAULT_HEADROOM,
        max_nodes: int = 24, shard_cap_gb: float = MAX_SHARD_GB) -> Shape | None:
    """The cheapest shape (least total RAM, then fewest nodes) that holds every shard copy's k-NN memory
    with headroom, with primaries of at most shard_cap_gb on disk spread evenly over the nodes."""
    total_knn = primary_knn_gb * (1 + replicas)
    min_primaries = max(1, math.ceil(primary_disk_gb / shard_cap_gb))
    best: tuple | None = None
    for size in sizes:
        budget = knn_budget_gb(size.ram_gb, mmap, heap, cb_limit)
        if budget <= 0:
            continue
        for nodes in range(1 + replicas, max_nodes + 1):
            per_node = total_knn / nodes
            if per_node * (1 + headroom) <= budget:
                p = balanced_primaries(min_primaries, nodes, replicas)
                shape = Shape(size, nodes, p, replicas, per_node, budget, heap_gb(size.ram_gb, heap),
                              primary_disk_gb / p, primary_disk_gb * (1 + replicas) / nodes)
                key = (shape.total_ram_gb, nodes)
                if best is None or key < best[0]:
                    best = (key, shape)
                break
    return best[1] if best else None
