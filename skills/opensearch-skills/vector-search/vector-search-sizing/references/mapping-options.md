# Mapping options

The options `size_cluster.py` compares, from least to most compressed. `mode` and `compression_level`
need OpenSearch 2.17 or later. Print a complete index body with `--emit-mapping <option>`.

| Option | Mapping | Quantization | Memory manager | Default rescoring |
|---|---|---|---|---|
| fp32 | `mode: in_memory`, faiss | None | Circuit breaker | None |
| fp16 | `mode: in_memory`, `compression_level: 2x`, faiss | 16-bit | Circuit breaker | None |
| 4x | `mode: on_disk`, `compression_level: 4x`, lucene | 7-bit | Page cache | oversample 1.0 |
| 8x | `mode: on_disk`, `compression_level: 8x`, faiss | 4-bit | Circuit breaker | oversample 1.0 |
| 16x | `mode: on_disk`, `compression_level: 16x`, faiss | 2-bit | Circuit breaker | oversample 1.0 |
| 32x | `mode: on_disk`, faiss (32x is the on_disk default) | 1-bit | Circuit breaker | oversample 2.0 |

## Recall notes

Give these as guidance, not promises. Recall depends on the embedding model and the queries, so the user
should measure it on their own data.

- **fp32:** the recall baseline. Use it when memory is not the constraint.
- **fp16:** recall is usually very close to fp32. Half the vector memory, and no rescoring step.
- **4x:** small recall loss. It uses the lucene engine, so memory comes from the page cache rather than
  the k-NN circuit breaker.
- **8x and 16x:** a moderate loss, mostly won back by rescoring against the full-precision vectors.
- **32x:** the largest loss before rescoring. It works best on higher-dimension embeddings (768 and up), and
  may need a higher `oversample_factor`, which adds disk reads per query.

All on_disk options rescore by reading full-precision vectors from disk, so on_disk search depends on disk
speed. Local NVMe instances (the `nvme=` column) or fast block storage help.

## Example field (16x)

```json
"embedding": {
  "type": "knn_vector",
  "dimension": 768,
  "space_type": "cosinesimil",
  "mode": "on_disk",
  "compression_level": "16x",
  "method": { "name": "hnsw", "engine": "faiss", "parameters": { "m": 16 } }
}
```

## Keeping vectors out of _source

- OpenSearch 3.x: `index.knn.derived_source.enabled` defaults to `true` for k-NN indexes, which keeps
  vectors out of `_source` and rebuilds them when a document is read. Leave it on.
- OpenSearch 2.x: add the vector field to `"_source": { "excludes": ["embedding"] }`. Excluded vectors
  can't be returned in search results or reindexed from `_source`.
