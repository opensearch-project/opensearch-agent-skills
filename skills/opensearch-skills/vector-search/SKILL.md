---
name: vector-search
description: >
  Plan and tune OpenSearch vector search (k-NN) clusters. Use this skill when the user asks how many
  shards, data nodes or which instance types a vector index needs, how much memory vectors use, whether
  to use compression or on_disk mode, why the k-NN circuit breaker trips, or how to make a vector search
  cluster cheaper. Activate even if the user says capacity planning, cluster sizing, HNSW memory,
  quantization, knn memory, or vector index cost.
compatibility: Requires uv and Python 3.11+.
metadata:
  author: opensearch-project
  version: "1.0"
---

# Vector Search

Category skill for running vector search workloads on OpenSearch.

## Skills

| Skill | Description |
|---|---|
| [vector-search-sizing](vector-search-sizing/SKILL.md) | Size a new k-NN workload by memory (shards, nodes, node size per mapping option), or check a running cluster's k-NN memory, shards and mappings |

## When to Use

Read [vector-search-sizing/SKILL.md](vector-search-sizing/SKILL.md) when the user wants to:
- Estimate the memory, shards and data nodes for a vector index
- Choose EC2 instance types, or node RAM and heap, for a k-NN workload
- Compare compression levels and on_disk mode by cluster size
- Find out why a cluster hits k-NN memory limits, or whether it can shrink

To build a search application (choose a search strategy, set up embeddings), use
[opensearch-launchpad](../search/opensearch-launchpad/SKILL.md) instead.
