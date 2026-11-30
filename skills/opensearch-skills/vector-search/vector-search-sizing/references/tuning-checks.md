# Tuning checks

The findings `inspect_cluster.py analyze` prints, what each means, and what to recommend. The user applies
every change. The skill never changes the cluster.

| Finding | Severity | Meaning | Recommend |
|---|---|---|---|
| `BREAKER_CRITICAL` | critical | A node's k-NN memory is over 90% of its circuit breaker budget | Add data nodes, use larger nodes, or compress (`COMPRESSION_OPTION`) |
| `BREAKER_AT_RISK` | warn | Over 80% of the budget | Plan capacity before the next growth or merge |
| `BREAKER_TRIGGERED` | critical | The k-NN plugin reports the breaker has tripped | Same as `BREAKER_CRITICAL`, on the nodes it names |
| `GRAPH_EVICTIONS` | warn | Graphs are evicted because the cache is full | Searches reload graphs from disk. Add memory or compress |
| `PAGE_CACHE_SHORT` | warn | Heap plus k-NN memory is more than a node's RAM, with mmap-backed fields (lucene or memory-optimized search) | Add memory or compress. Expect page faults and higher latency until then |
| `MEMORY_IMBALANCE` | warn or critical | The hottest node holds over 1.2x the average k-NN memory | Fix the primary count (`SHARDS_UNEVEN`), or set `index.routing.allocation.total_shards_per_node` |
| `SHARDS_UNEVEN` | info | An index's shard copies don't divide evenly by the data node count | Pick a primary count whose copies divide evenly |
| `SHARD_TOO_LARGE` | warn | A primary shard is over 50 GB | More primaries, through `_split` (a multiple of the current count) or a reindex |
| `DELETED_DOCS` | warn | Over 10% of documents are deleted | Deleted vectors use graph memory until merged. Force merge with `only_expunge_deletes=true` at a quiet time |
| `VECTOR_IN_SOURCE` | warn | Vectors are stored in `_source` | Exclude them (see mapping-options.md). Needs a reindex |
| `HEAP_OVER_32GB` | warn | Heap above 32 GB | About 31 GB keeps compressed object pointers, and leaves more native memory for graphs |
| `NMSLIB_DEPRECATED` | warn | A field uses the deprecated nmslib engine | Reindex into faiss |
| `NO_REPLICAS` | info | A k-NN index has no replicas | One node loss makes it unavailable. Adding a replica doubles its k-NN memory |
| `CB_LIMIT_CUSTOM` | info | `knn.memory.circuit_breaker.limit` is not 50% | The budgets use the configured value |
| `RIGHT_SIZE` | info | All k-NN memory fits on fewer of the current nodes | The cluster could shrink if nothing else needs the nodes |
| `COMPRESSION_OPTION` | info | The least compressed on_disk mapping (8x, 16x, 32x) that fits on fewer of the current nodes | Reindex into that mapping after testing recall |
| `FIELD_NOTE` | info | A field the model sizes on an assumption (for example, the engine is not in the mapping) | Check that field's estimate by hand |
| `FIELD_NOT_ESTIMATED` | warn | A trained-model (`model_id`) field that can't be estimated: its `model__<id>.json` is missing, `cat_segments.json` is missing for a PQ field, or its variant has no documented formula. The evidence names the reason | Save the missing file and analyze again, or size the field by hand. It is left out of every memory total and check, so node totals, `BREAKER_*` and `RIGHT_SIZE` are too low by its memory |

`COMPRESSION_OPTION` considers only HNSW mapping fields. Trained-model (IVF and PQ) fields are never
candidates.

## Files

`collect` (or the `commands` output) saves one JSON file per request. Besides the base files:

| File | Request | Needed for |
|---|---|---|
| `cat_segments.json` | `GET _cat/segments?format=json&bytes=b&h=index,shard,prirep,segment` | PQ fields only (optional otherwise) |
| `model__<model_id>.json` | `GET _plugins/_knn/models/<model_id>?filter_path=-model_blob`, one per distinct model id in the mappings | Every trained-model field. Characters outside `A-Z a-z 0-9 . _ -` in the id become `_` in the file name |
| `count__<index>__<field>.json` | `POST <index>/_count` with an `exists` query | Exact vector counts |

The `cat_segments.json` request is printed with the base commands; the model requests are printed by
`commands --counts`, because the model ids come from `mappings.json`.

## Caveats

- **Vector counts.** Without a `_count` file, a field's vector count is `docs.count` from `_cat/indices`,
  which includes nested documents and documents with no vector. For nested fields, `_count` returns the
  parent document count, so the estimate is a lower bound. Ask for the average number of vectors per parent.
- **Shard memory** is the index's memory divided evenly by its primaries. A skewed routing key makes some
  shards larger.
- **PQ and segments.** PQ memory grows with the segment count, taken from the primaries in
  `cat_segments.json`. Merges change it, so the estimate holds as of collection time (see
  memory-model.md).
- **Observed memory.** When `_plugins/_knn/stats` is available, each node's `observed` graph memory is
  printed next to the estimate. Graphs load lazily, so observed memory below the estimate is normal right
  after a restart or before the first searches.
