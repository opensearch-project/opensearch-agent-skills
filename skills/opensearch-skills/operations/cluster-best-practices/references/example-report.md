# Best practices: docker-cluster

Score **27**: 8 of 11 rules failing, 57 violations.

| Rule | Status | Violations |
|---|---|---|
| Empty indices | failing | 8 |
| Force merge candidates | failing | 1 |
| Frequent refreshes | failing | 1 |
| Indexes without index template | failing | 13 |
| Indexes without retention policy | failing | 14 |
| Mapping field limit | passing | 0 |
| Missing ISM policy | failing | 13 |
| Missing replicas | failing | 5 |
| Oversized shards | passing | 0 |
| Small shards | failing | 2 |
| Transient settings | passing | 0 |

## Empty indices

Check with the index owner whether low data volume or testing explains this index. Delete it only if there are no plans to use it

- `demo-excluded-1`: Index contains no documents
- `demo-lifecycle-excluded`: Index contains no documents
- `demo-lifecycle-fixed`: Index contains no documents
- `demo-logs-000001`: Index contains no documents
- `demo-managed`: Index contains no documents
- `demo-no-policy`: Index contains no documents
- `demo-no-replicas`: Index contains no documents
- `demo-template-only-1`: Index contains no documents

## Force merge candidates

Force-merge the index to one segment per shard off-peak (POST /<index>/_forcemerge?max_num_segments=1) and keep it read-only. The merge is I/O-heavy and needs free disk space for a copy of each shard. Run it once, after writes have stopped: the merged segment is too large for normal merging to reclaim if the index is written again. An ISM force_merge action in a state after rollover does this automatically for future indices

- `demo-merge-sealed`: No longer written (write-blocked) but has 20 segments per primary shard on average

## Frequent refreshes

If searches on this index do not need new documents within a second, set an explicit refresh_interval, for example 30s, in the index settings and its index template. Fewer refreshes create fewer small segments and less merging, and an explicit interval also avoids the slow first search after an idle period. For a one-off bulk load, set -1 during the load and restore the interval afterwards

- `demo-refresh-busy`: Indexed 1,500 documents per second and refreshed every 1.2 s on average over the last 60 seconds (refresh_interval 1s)

## Indexes without index template

Create an index template for this index naming pattern, so new indices get consistent settings, mappings and lifecycle

- `demo-daily-2026.11.01`: Index matches no index template
- `demo-daily-2026.11.02`: Index matches no index template
- `demo-daily-2026.11.03`: Index matches no index template
- `demo-daily-2026.11.04`: Index matches no index template
- `demo-daily-2026.11.05`: Index matches no index template
- `demo-excluded-1`: Index matches no index template
- `demo-lifecycle-excluded`: Index matches no index template
- `demo-lifecycle-fixed`: Index matches no index template
- `demo-managed`: Index matches no index template
- `demo-merge-sealed`: Index matches no index template
- `demo-no-policy`: Index matches no index template
- `demo-no-replicas`: Index matches no index template
- `demo-refresh-busy`: Index matches no index template

## Indexes without retention policy

Attach an ISM policy whose last state deletes the index after its retention period

- `demo-daily-2026.11.01`: Index has no ISM policy, so it is never deleted
- `demo-daily-2026.11.02`: Index has no ISM policy, so it is never deleted
- `demo-daily-2026.11.03`: Index has no ISM policy, so it is never deleted
- `demo-daily-2026.11.04`: Index has no ISM policy, so it is never deleted
- `demo-daily-2026.11.05`: Index has no ISM policy, so it is never deleted
- `demo-excluded-1`: Index has no ISM policy, so it is never deleted
- `demo-lifecycle-excluded`: Index has no ISM policy, so it is never deleted
- `demo-lifecycle-fixed`: Index has no ISM policy, so it is never deleted
- `demo-managed`: ISM policy demo-retention never deletes this index
- `demo-merge-sealed`: Index has no ISM policy, so it is never deleted
- `demo-no-policy`: Index has no ISM policy, so it is never deleted
- `demo-no-replicas`: Index has no ISM policy, so it is never deleted
- `demo-refresh-busy`: Index has no ISM policy, so it is never deleted
- `demo-template-only-1`: Index has no ISM policy, so it is never deleted

## Missing ISM policy

Attach and enable an appropriate ISM policy

- `demo-daily-2026.11.01`: Index has no active ISM policy
- `demo-daily-2026.11.02`: Index has no active ISM policy
- `demo-daily-2026.11.03`: Index has no active ISM policy
- `demo-daily-2026.11.04`: Index has no active ISM policy
- `demo-daily-2026.11.05`: Index has no active ISM policy
- `demo-excluded-1`: Index has no active ISM policy
- `demo-lifecycle-excluded`: Index has no active ISM policy
- `demo-lifecycle-fixed`: Index has no active ISM policy
- `demo-merge-sealed`: Index has no active ISM policy
- `demo-no-policy`: Index has no active ISM policy
- `demo-no-replicas`: Index has no active ISM policy
- `demo-refresh-busy`: Index has no active ISM policy
- `demo-template-only-1`: Index has no active ISM policy

## Missing replicas

Configure sufficient replicas for your availability requirements; check allocation separately

- `demo-excluded-1`: Configured replica count is below the minimum
- `demo-lifecycle-excluded`: Configured replica count is below the minimum
- `demo-merge-sealed`: Configured replica count is below the minimum
- `demo-no-replicas`: Configured replica count is below the minimum
- `demo-refresh-busy`: Configured replica count is below the minimum

## Small shards

A new index every day keeps these shards small. Write through a data stream, or an alias with an ISM rollover on size (min_primary_shard_size), so new indices are created by size instead of by date, or switch from daily to monthly indices. Reindex or delete the old small indices to bring the shard count down

- `demo-daily-*`: 5 daily indices with an average primary shard size below the configured minimum
- `demo-no-replicas`: Average primary shard size is below the configured minimum

