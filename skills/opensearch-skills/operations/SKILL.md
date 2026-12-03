---
name: operations
description: >
  Check and maintain how an OpenSearch cluster is configured and used. Use this
  skill when the user wants to audit, health-check or score a cluster against
  best practices, find misconfigured indices (missing replicas, no ISM or
  retention policy, no index template, shards that are too small or too large,
  empty indices, mappings near their field limit, transient settings), get
  those findings reported or sent to a channel, or fix them after approval.
compatibility: Requires Python 3.9+ and an OpenSearch cluster reachable over HTTP.
metadata:
  author: opensearch-project
  version: "1.0"
---

# Operations

Category skill for checking and maintaining a running OpenSearch cluster.

## Skills

| Skill | Description |
|---|---|
| [cluster-best-practices](cluster-best-practices/SKILL.md) | Score a cluster against eleven best-practice rules, then report, notify a webhook, or apply approved fixes |

## When to Use

| User Intent | Skill |
|---|---|
| Audit or score a cluster, find what is misconfigured, check replicas, ISM coverage, retention, templates, shard sizes, mapping limits, segment counts or refresh intervals | [cluster-best-practices](cluster-best-practices/SKILL.md) |
| Send best-practice findings to a Mattermost or Slack webhook on a schedule | [cluster-best-practices](cluster-best-practices/SKILL.md) |
| Fix best-practice violations after reviewing a plan | [cluster-best-practices](cluster-best-practices/SKILL.md) |
