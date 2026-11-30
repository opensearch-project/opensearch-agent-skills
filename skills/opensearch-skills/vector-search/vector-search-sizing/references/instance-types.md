# Node sizes

## EC2 (memory-optimized r families)

`size_cluster.py` sizes with one family at a time: `r7g` by default (Graviton), or `r7i` with
`--arch x86_64`. Other families: `--family r8g`, `r6g` or `r6i`.

| Size | vCPU | RAM (GB) | Heap (GB) | Circuit breaker budget (GB) | Page cache budget (GB) |
|---|---|---|---|---|---|
| xlarge | 4 | 32 | 16 | 8 | 16 |
| 2xlarge | 8 | 64 | 32 | 16 | 32 |
| 4xlarge | 16 | 128 | 32 | 48 | 96 |
| 8xlarge | 32 | 256 | 32 | 112 | 224 |
| 12xlarge | 48 | 384 | 32 | 176 | 352 |
| 16xlarge | 64 | 512 | 32 | 240 | 480 |

The budgets assume the default heap (min(50% of RAM, 32 GB)) and a 50% circuit breaker limit. The script
skips nodes under 64 GB unless `--min-ram 32` is given, because a 32 GB node leaves only 8 GB for graphs.

**Local NVMe variants** (`r7gd`, `r6gd`, `r8gd`, `r6id`) have the same RAM and vCPU plus instance storage.
They suit on_disk mappings, where rescoring reads full-precision vectors from disk. Instance storage is lost
when an instance stops, so these clusters rely on replicas and snapshots.

## Other hardware

`--platform generic` picks from a ladder of 64, 128, 256, 384 and 512 GB nodes, with 1 vCPU per 8 GB of RAM
(the ratio of the r families). The vCPU count is only that ratio: this skill does not size CPU for query
load.

If the user's node size is fixed (for example a Kubernetes node pool), pass `--node-ram <GB>` and
optionally `--node-vcpu <n>`, and the script returns how many of those nodes are needed. Leave room for the
operating system and anything else on the node: pass the RAM available to OpenSearch, not the machine's
total.
