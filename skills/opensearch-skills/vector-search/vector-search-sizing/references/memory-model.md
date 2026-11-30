# Memory model

How `scripts/knn_model.py` turns a vector count into memory, disk, shards and nodes. Sizing covers HNSW
fields on the faiss and lucene engines. Tuning also estimates trained-model (IVF and PQ) fields, see
[Trained-model fields](#trained-model-fields-ivf-and-pq).

## Memory per vector

```
memory_per_vector = 1.1 * (dimension * 4 / compression + 8 * m)     bytes
```

- `dimension * 4` is a float32 vector. Compression divides only this part.
- `8 * m` is the HNSW graph: about 2m neighbor IDs of 4 bytes each in the bottom layer.
- `1.1` covers the upper graph layers and other index structures.
- Each replica loads its own copy: `total = memory_per_vector * vectors * (1 + replicas)`.
- Deleted documents still count until their segments merge, so a running cluster uses
  `live vectors + docs.deleted`.

## Disk per vector

```
disk_per_vector = dimension * 4 + memory_per_vector + other_bytes
```

The full-precision vector is always on disk, whatever the compression, because it is used for exact search
and rescoring. It takes exactly `dimension * 4` bytes, so it gets no overhead factor. The k-NN index file adds the quantized vector and the graph. `other_bytes` is the document's
other fields. Vectors are assumed to be excluded from `_source` (the default for k-NN indexes on 3.x). With
vectors in `_source`, disk grows by the vector's JSON text, which is often several times `dimension * 4`.

## Budget per node

| Memory manager | Applies to | Budget |
|---|---|---|
| k-NN circuit breaker | faiss without memory-optimized search | `(RAM - heap) * knn.memory.circuit_breaker.limit` |
| Page cache (mmap) | lucene, or `index.knn.memory_optimized_search: true` | `RAM - heap` |

- The heap defaults to min(50% of RAM, 32 GB). The breaker limit defaults to 50%.
- Going over the circuit breaker budget is a hard failure: graphs are evicted and new loads are blocked.
- Going over a page cache budget is a soft failure: searches page-fault and latency rises.

## Shards and nodes

1. `min primaries = ceil(primary disk / 50 GB)`.
2. For each node size, in order of RAM, find the fewest nodes (at least replicas + 1) where
   `total k-NN memory / nodes * (1 + headroom) <= budget`. Headroom is 0 unless the user sets it, for
   example `--headroom 0.2` to keep 20% of each node's budget free for growth and merges.
3. Raise the primary count until the copies divide evenly by the node count.
4. Pick the shape with the least total RAM, then the fewest nodes.

## Worked example: 100M vectors, 768 dimensions, m 16, 1 replica, fp32

```
memory per vector = 1.1 * (768 * 4 + 8 * 16) = 1.1 * 3,200 = 3,520 B
one copy          = 3,520 B * 100,000,000 / 2^30 = 327.8 GB
with 1 replica    = 327.8 * 2 = 655.7 GB

disk per vector   = 3,072 + 3,520 = 6,592 B
primary disk      = 6,592 B * 100,000,000 / 2^30 = 613.9 GB  ->  at least 13 primaries
```

On r7g.12xlarge (384 GB RAM, 32 GB heap), the budget is `(384 - 32) * 0.5 = 176 GB`:

| Nodes | k-NN per node | Fits 176 GB? |
|---|---|---|
| 3 | 218.6 GB | No |
| 4 | 163.9 GB | Yes |

13 primaries give 26 copies, which don't divide by 4 nodes, so the primary count rises to 14 (28 copies,
7 per node, 43.9 GB per primary). Across all sizes the script picks 3 x r7g.16xlarge instead (15
primaries): it has the same 1,536 GB of total RAM with one node fewer. With `--headroom 0.2`, it picks
5 x r7g.12xlarge with 15 primaries.

The same workload at on_disk 16x needs `1.1 * (3,072 / 16 + 128) = 352 B` per vector, or 65.6 GB with the
replica, and fits on 2 x r7g.4xlarge.

## Trained-model fields (IVF and PQ)

Tuning mode only. A field with `model_id` has no `method` in its mapping, so `inspect_cluster.py` reads the
model with `GET _plugins/_knn/models/<model_id>?filter_path=-model_blob` (the model blob is large and not
needed). It uses `dimension`, `engine`, `data_type`, `mode`, `compression_level` and `model_definition`:
`name` is the method (`ivf` or `hnsw`), and `parameters` holds `nlist` or `m` and the `encoder` (`name`
`flat`, `sq` or `pq`, with `pq` parameters `m` and `code_size`, and `sq` parameters `type` and `bits`). A
parameter missing from the definition takes its documented default: `nlist` 4, HNSW `m` 16, `pq` `m` 1,
`code_size` 8.

Only the formulas in the OpenSearch documentation are used. `n` is the vector count, `d` the dimension,
all in bytes for one copy:

| Variant | Formula | Source (documentation-website) |
|---|---|---|
| IVF, float | `1.1 * ((4 * d * n) + (4 * nlist * d))` | `_mappings/supported-field-types/knn-methods-engines.md` |
| IVF, byte | `1.1 * ((d * n) + (4 * nlist * d))` | `_mappings/supported-field-types/knn-memory-optimized.md` |
| IVF, binary (`d` in bits) | `1.1 * (((d / 8) * n) + (nlist * d / 8))` | `_mappings/supported-field-types/knn-memory-optimized.md` |
| IVF + sq 16-bit (fp16 or bf16) | `1.1 * ((2 * d * n) + (4 * nlist * d))` | `_vector-search/optimizing-storage/faiss-scalar-quantization.md` |
| IVF + pq | `1.1 * (((code_size / 8) * pq_m + 24) * n + segments * (2^code_size * 4 * d + 4 * nlist * d))` | `_vector-search/optimizing-storage/faiss-product-quantization.md` |
| HNSW + pq | `1.1 * (((code_size / 8) * pq_m + 24 + 8 * m) * n + segments * (2^code_size * 4 * d))` | `_vector-search/optimizing-storage/faiss-product-quantization.md` |
| HNSW model, flat or sq 16-bit | the HNSW formula above, compression 1 (float), 2 (sq 16-bit), 4 (byte) or 32 (binary) | `knn-methods-engines.md`, `knn-memory-optimized.md` |

IVF and PQ always load into native memory under the circuit breaker: memory-optimized search does not
support them. Any other variant (for example sq below 16 bits with IVF, pq on byte vectors, or a model
trained with `on_disk` mode or a `compression_level`) has no documented formula. Such a field gets a
`FIELD_NOT_ESTIMATED` finding and is left out of every total and check; it is never sized with HNSW
defaults.

**Segments.** PQ keeps a code book per segment, so the PQ formulas have a `segments` term. The script uses
the index's primary segment count from `_cat/segments` (`cat_segments.json`), the sum over all primary
shards. That gives one copy's memory, which is then divided evenly over the primaries like every other
field, and each replica loads its own copy. Merges change the segment count, so a PQ estimate holds as of
the time the files were collected: a force merge lowers it, heavy indexing raises it.

### Worked example: IVF + PQ, 10M vectors, 768 dimensions, 1 replica

`nlist` 1,024, `pq_m` 96, `code_size` 8, 3 primaries holding 60 segments in total:

```
per vector     = (8 / 8) * 96 + 24 = 120 B           ->  120 * 10,000,000 = 1,200,000,000 B
per segment    = 2^8 * 4 * 768 + 4 * 1,024 * 768 = 786,432 + 3,145,728 = 3,932,160 B
segments term  = 60 * 3,932,160 = 235,929,600 B
one copy       = 1.1 * (1,200,000,000 + 235,929,600) = 1,579,522,560 B = 1.47 GB
with 1 replica = 2.94 GB, or 0.49 GB per shard copy
```

After a force merge to one segment per shard (3 segments), one copy drops to 1.24 GB. The same field as
IVF with flat float vectors would need about 31.5 GB per copy.
