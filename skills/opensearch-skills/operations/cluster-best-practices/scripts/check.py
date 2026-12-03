#!/usr/bin/env python3
"""Check an OpenSearch cluster against best-practice rules, without any plugin. Standard library only.

report and plan only send GET requests. notify posts a summary to a webhook. rectify is the only
command that changes the cluster, and only for changes approved by token.
"""
import argparse
import base64
import copy
import datetime
import hashlib
import ipaddress
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LABELS = {
    'empty_indices': 'Empty indices',
    'force_merge': 'Force merge candidates',
    'refresh_interval': 'Frequent refreshes',
    'index_template': 'Indexes without index template',
    'retention_policy': 'Indexes without retention policy',
    'mapping_fields': 'Mapping field limit',
    'missing_ism': 'Missing ISM policy',
    'missing_replicas': 'Missing replicas',
    'oversized_shards': 'Oversized shards',
    'small_shards': 'Small shards',
    'transient_settings': 'Transient settings',
}
DEFAULTS = {
    'rules': {
        'missing_replicas': {'enabled': True, 'min_replicas': 1, 'exclusions': []},
        'missing_ism': {'enabled': True, 'exclusions': []},
        'oversized_shards': {'enabled': True, 'max_size_gb': 50, 'exclusions': []},
        'empty_indices': {'enabled': True, 'exclusions': []},
        'transient_settings': {'enabled': True},
        'mapping_fields': {'enabled': True, 'max_usage_percent': 90, 'exclusions': []},
        'small_shards': {'enabled': True, 'min_size_mb': 1024, 'exclusions': []},
        'retention_policy': {'enabled': True, 'exclusions': []},
        'index_template': {'enabled': True, 'exclusions': []},
        'force_merge': {'enabled': True, 'max_segments': 10, 'exclusions': []},
        'refresh_interval': {'enabled': True, 'min_indexing_rate': 1000, 'exclusions': []},
    },
    'ignore_plugin_indices': True,
    'rectify': {'allowed_rules': []},
}
# Created and managed by OpenSearch plugins, without the leading dot or system flag that would otherwise exclude them.
PLUGIN_INDICES = ('top_queries-*', 'security-auditlog-*')
# Only these rules can ever be applied. Every other fix needs a human decision, or is disruptive or destructive.
APPLICABLE_RULES = ('missing_replicas', 'transient_settings', 'index_template')
SERIES_RISK = 'Changes how the application names or writes its indices; reindexing copies data and adds load.'
PROPOSE_RISK = {
    'missing_ism': 'Someone has to choose the lifecycle for this data.',
    'retention_policy': 'A delete state removes data permanently; the retention period is a human decision.',
    'mapping_fields': 'Raising the limit increases memory use and usually hides a mapping problem.',
    'oversized_shards': 'Rollover needs a write alias, and reindexing is a heavy operation.',
    'small_shards': 'Shrink blocks writes and moves a copy of every shard onto one node.',
    'empty_indices': 'Deletion is permanent, and an empty index may be about to receive data.',
    'force_merge': 'I/O-heavy and needs free disk space for a copy of each shard; writing to the index afterwards undoes most of the benefit.',
    'refresh_interval': 'New documents become searchable later; check that nothing relies on seeing them within a second.',
}
DATED_GRACE_SECONDS = 86400
MIN_FORCE_MERGE_PRIMARY_BYTES = 100 * 1024 ** 2
MAX_SECONDS_BETWEEN_REFRESHES = 5
SUGGESTED_REFRESH_MS = 30000
FORCE_MERGE_RECOMMENDATION = (
    'Force-merge the index to one segment per shard off-peak (POST /<index>/_forcemerge?max_num_segments=1) and keep it read-only. '
    'The merge is I/O-heavy and needs free disk space for a copy of each shard. Run it once, after writes have stopped: the merged segment '
    'is too large for normal merging to reclaim if the index is written again. An ISM force_merge action in a state after rollover does '
    'this automatically for future indices')
REFRESH_RECOMMENDATION = (
    'If searches on this index do not need new documents within a second, set an explicit refresh_interval, for example 30s, in the index '
    'settings and its index template. Fewer refreshes create fewer small segments and less merging, and an explicit interval also avoids '
    'the slow first search after an idle period. For a one-off bulk load, set -1 during the load and restore the interval afterwards')
BATCH_NAMES, BATCH_URL_CHARS = 100, 3000
PAGE = 100


class UsageError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, method, path, status, detail):
        super().__init__(f'{method} {path.split("?")[0][:120]}: HTTP {status}: {detail[:300]}')
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would resend the Authorization header to another address."""
    def redirect_request(self, *args, **kwargs):
        return None


def is_loopback(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Client:
    """Refuses anything but GET until allow_writes is called, so read-only commands cannot change a cluster."""
    def __init__(self, url, env, insecure=False, timeout=30):
        parsed = urllib.parse.urlparse(url or '')
        if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
            raise UsageError('Set OPENSEARCH_URL or --url to an http(s) URL without credentials in it')
        if insecure and not is_loopback(parsed.hostname):
            raise UsageError('--insecure is only allowed for loopback addresses; set OPENSEARCH_CA_CERT instead')
        self.url, self.timeout, self.writable = url.rstrip('/'), timeout, False
        self.headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if env.get('OPENSEARCH_TOKEN'):
            self.headers['Authorization'] = 'Bearer ' + env['OPENSEARCH_TOKEN']
        elif env.get('OPENSEARCH_USERNAME'):
            secret = f"{env['OPENSEARCH_USERNAME']}:{env.get('OPENSEARCH_PASSWORD', '')}".encode()
            self.headers['Authorization'] = 'Basic ' + base64.b64encode(secret).decode()
        context = ssl.create_default_context(cafile=env.get('OPENSEARCH_CA_CERT') or None)
        if insecure:
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        self.opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), NoRedirect)

    def allow_writes(self):
        self.writable = True

    def request(self, method, path, body=None):
        if method != 'GET' and not self.writable:
            raise RuntimeError(f'Refusing {method} from a read-only command')
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method, headers=self.headers)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                payload = response.read()
        except urllib.error.HTTPError as error:
            raise ApiError(method, path, error.code, error.read().decode(errors='replace')) from None
        return json.loads(payload) if payload else {}

    def get(self, path):
        return self.request('GET', path)


# Configuration

def load_config(path):
    config = copy.deepcopy(DEFAULTS)
    if not path:
        return config
    try:
        with open(path, encoding='utf-8') as file:
            supplied = json.load(file)
    except (OSError, ValueError) as error:
        raise UsageError(f'Cannot read {path}: {error}')
    unknown = set(supplied) - set(DEFAULTS)
    if unknown:
        raise UsageError(f'Unknown configuration keys: {sorted(unknown)}')
    for rule, values in supplied.get('rules', {}).items():
        if rule not in LABELS:
            raise UsageError(f'Unknown rule: {rule}')
        extra = set(values) - set(DEFAULTS['rules'][rule])
        if extra:
            raise UsageError(f'Unknown settings for {rule}: {sorted(extra)}')
        for key, value in values.items():
            expected = type(DEFAULTS['rules'][rule][key])
            if type(value) is not expected:
                raise UsageError(f'{rule}.{key} must be {expected.__name__}')
        config['rules'][rule].update(values)
    ignore = supplied.get('ignore_plugin_indices', True)
    if not isinstance(ignore, bool):
        raise UsageError('ignore_plugin_indices must be a boolean')
    config['ignore_plugin_indices'] = ignore
    allowed = supplied.get('rectify', {})
    if set(allowed) - {'allowed_rules'}:
        raise UsageError('rectify supports allowed_rules only')
    rules = allowed.get('allowed_rules', [])
    if not isinstance(rules, list) or set(rules) - set(APPLICABLE_RULES):
        raise UsageError(f'rectify.allowed_rules can only contain: {", ".join(APPLICABLE_RULES)}')
    config['rectify']['allowed_rules'] = rules
    return config


# Collection

def quote(name):
    return urllib.parse.quote(name, safe='')


def glob_regex(pattern):
    return re.compile('.*'.join('.'.join(re.escape(q) for q in part.split('?')) for part in pattern.split('*')) + r'\Z', re.S)


def glob(pattern, text):
    return glob_regex(pattern).match(text) is not None


def eligible(index, rule_config):
    return not index['system'] and not index['name'].startswith('.') and \
        not any(glob(pattern, index['name']) for pattern in rule_config.get('exclusions', []))


def count_fields(mapping):
    """User field mappers, objects, aliases and multi-fields, excluding root metadata."""
    if 'properties' not in mapping and len(mapping) == 1:
        mapping = next(iter(mapping.values()))  # The cluster state nests the mapping under its type.
    pending, total = [mapping.get('properties')] if isinstance(mapping.get('properties'), dict) else [], 0
    while pending:
        for field in pending.pop().values():
            total += 1
            if isinstance(field, dict):
                pending.extend(field[key] for key in ('properties', 'fields') if isinstance(field.get(key), dict))
    return total


def explain_batches(names):
    batch, size = [], 0
    for name in names:
        quoted = quote(name)
        if batch and (len(batch) == BATCH_NAMES or size + len(quoted) > BATCH_URL_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(name)
        size += len(quoted) + 1
    if batch:
        yield batch


def collect_ism(client, indices, rules):
    policies = {}
    names = sorted(i['name'] for i in indices if eligible(i, rules['missing_ism']) or eligible(i, rules['retention_policy']))
    for batch in explain_batches(names):
        response = client.get(f"/_plugins/_ism/explain/{','.join(quote(n) for n in batch)}?size={BATCH_NAMES * 2}")
        for name in batch:
            entry = response.get(name)
            if not isinstance(entry, dict):
                raise ApiError('GET', '/_plugins/_ism/explain', 200, f'no result for {name}')
            policy = entry.get('policy_id') or entry.get('index.plugins.index_state_management.policy_id')
            if policy and entry.get('enabled') is True:
                policies[name] = policy
    retention, start = set(), 0
    while True:
        response = client.get(f'/_plugins/_ism/policies?size={PAGE}&from={start}')
        page = response.get('policies', [])
        for item in page:
            states = item.get('policy', {}).get('states', [])
            if any('delete' in action for state in states for action in state.get('actions', [])):
                retention.add(item.get('_id'))
        start += PAGE
        total = response.get('total_policies')  # A short page ends the list even if the total is missing.
        if len(page) < PAGE or (isinstance(total, int) and start >= total):
            return policies, retention


def collect(client, config):
    fields = ['state', 'system', 'settings.index.number_of_replicas', 'settings.index.number_of_shards',
              'settings.index.mapping.total_fields.limit', 'settings.index.refresh_interval', 'settings.index.blocks', 'rollover_info', 'mappings']
    filters = ['cluster_name', 'metadata.cluster_uuid', 'metadata.templates.*.index_patterns',
               'metadata.index_template.index_template.*.index_patterns'] + [f'metadata.indices.*.{f}' for f in fields]
    state = client.get('/_cluster/state/metadata?filter_path=' + ','.join(filters))
    metadata = state.get('metadata', {})
    indices = []
    for name, index in metadata.get('indices', {}).items():
        settings = index.get('settings', {}).get('index', {})
        limit = settings.get('mapping', {}).get('total_fields', {}).get('limit', 1000)
        plugin_owned = config['ignore_plugin_indices'] and any(glob(pattern, name) for pattern in PLUGIN_INDICES)
        blocks = settings.get('blocks', {})
        indices.append({'name': name, 'system': bool(index.get('system')) or plugin_owned, 'open': index.get('state', 'open') == 'open',
                        'replicas': int(settings.get('number_of_replicas', 1)), 'shards': int(settings.get('number_of_shards', 1)),
                        'fields': count_fields(index.get('mappings') or {}), 'limit': int(limit), 'documents': None,
                        'rolled_over': bool(index.get('rollover_info')),
                        'write_blocked': str(blocks.get('write')).lower() == 'true' or str(blocks.get('read_only')).lower() == 'true',
                        'refresh_ms': time_value_ms(settings.get('refresh_interval')), 'activity': None})
    indices.sort(key=lambda i: i['name'])
    snapshot = {'cluster_name': state.get('cluster_name'), 'cluster_uuid': metadata.get('cluster_uuid'), 'indices': indices, 'shards': [],
                'templates': sorted({p for t in metadata.get('templates', {}).values() for p in t.get('index_patterns', [])} |
                                    {p for t in metadata.get('index_template', {}).get('index_template', {}).values() for p in t.get('index_patterns', [])}),
                'policies': {}, 'retention': set(), 'warnings': [], 'skipped': {}}

    snapshot['transient'] = client.get('/_cluster/settings?flat_settings=true').get('transient', {})

    stats_filter = ','.join(['_shards.failed'] + [f'indices.*.shards.*.{f}' for f in
                                                  ('routing.primary', 'routing.state', 'routing.node', 'docs.count', 'store.size_in_bytes')])
    stats = client.get(f'/_all/_stats/docs,store?level=shards&expand_wildcards=open,hidden&filter_path={stats_filter}')
    if stats.get('_shards', {}).get('failed'):
        snapshot['warnings'].append(f"{stats['_shards']['failed']} shard(s) failed to report statistics; size and document checks may be incomplete")
    by_name = {i['name']: i for i in indices}
    for name, entry in stats.get('indices', {}).items():
        if name not in by_name:
            continue
        documents = {}
        for shard_id, copies in entry.get('shards', {}).items():
            for shard in copies:
                routing = shard.get('routing', {})
                if routing.get('primary') and routing.get('state') in ('STARTED', 'RELOCATING') and 'count' in shard.get('docs', {}):
                    documents.setdefault(shard_id, shard['docs']['count'])
                if 'size_in_bytes' in shard.get('store', {}):
                    snapshot['shards'].append({'index': name, 'id': int(shard_id), 'node': routing.get('node'),
                                               'size': shard['store']['size_in_bytes'], 'primary': bool(routing.get('primary'))})
        if len(documents) == by_name[name]['shards']:
            by_name[name]['documents'] = sum(documents.values())
        elif eligible(by_name[name], config['rules']['empty_indices']):
            snapshot['warnings'].append(f'{name}: not every primary shard is available, so it was not checked for documents')

    rules = config['rules']
    if rules['force_merge']['enabled'] or rules['refresh_interval']['enabled']:
        collect_activity(client, config, by_name, snapshot)
    if rules['missing_ism']['enabled'] or rules['retention_policy']['enabled']:
        try:
            snapshot['policies'], snapshot['retention'] = collect_ism(client, indices, rules)
        except ApiError as error:
            reason = f'ISM is unavailable or not permitted ({error.status})'
            snapshot['skipped'].update({'missing_ism': reason, 'retention_policy': reason})
    return snapshot


def time_value_ms(value):
    """An OpenSearch time value such as 1s, 500ms or -1, in milliseconds; None when it is not set or not understood."""
    if value is None:
        return None
    match = re.fullmatch(r'(-?\d+)(nanos|micros|ms|s|m|h|d)?', str(value).strip())
    if not match:
        return None
    number, unit = int(match.group(1)), match.group(2) or 'ms'
    if number < 0:
        return -1
    factor = {'nanos': 1e-6, 'micros': 1e-3, 'ms': 1, 's': 1000, 'm': 60000, 'h': 3600000, 'd': 86400000}[unit]
    return int(number * factor)


def primary_counters(client):
    """Indexing and refresh counters, segment counts and sizes, summed over each open index's started primary shards."""
    paths = ('routing.primary', 'routing.state', 'indexing.index_total', 'refresh.external_total', 'segments.count', 'store.size_in_bytes')
    stats = client.get('/_all/_stats/indexing,refresh,segments,store?level=shards&expand_wildcards=open,hidden&filter_path='
                       + ','.join(f'indices.*.shards.*.{p}' for p in paths))
    result = {}
    for name, entry in stats.get('indices', {}).items():
        primaries = {}
        for shard_id, copies in entry.get('shards', {}).items():
            for shard in copies:
                routing = shard.get('routing', {})
                if routing.get('primary') and routing.get('state') in ('STARTED', 'RELOCATING'):
                    primaries.setdefault(shard_id, shard)
        values = primaries.values()
        result[name] = {'primaries': len(primaries),
                        'indexed': sum(s.get('indexing', {}).get('index_total', 0) for s in values),
                        'refreshes': sum(s.get('refresh', {}).get('external_total', 0) for s in values),
                        'segments': sum(s.get('segments', {}).get('count', 0) for s in values),
                        'bytes': sum(s.get('store', {}).get('size_in_bytes', 0) for s in values)}
    return result


def collect_activity(client, config, by_name, snapshot):
    """Shard counters only count since each shard copy started, so rates come from two samples activity_seconds apart."""
    seconds = config.get('activity_seconds', 0)
    first = primary_counters(client)
    second = None
    if seconds > 0:
        time.sleep(seconds)
        second = primary_counters(client)
    elif config['rules']['refresh_interval']['enabled']:
        snapshot['skipped']['refresh_interval'] = 'Needs two samples of the indexing and refresh counters; run report or notify with --activity-seconds above 0'
    for name, counters in (second or first).items():
        index = by_name.get(name)
        if not index or counters['primaries'] != index['shards']:
            continue
        activity = {'primaries': counters['primaries'], 'segments': counters['segments'], 'bytes': counters['bytes'],
                    'indexed_per_second': None, 'seconds_between_refreshes': None, 'window_seconds': 0}
        before = (first or {}).get(name) if second else None
        if before and before['primaries'] == counters['primaries'] and counters['indexed'] >= before['indexed'] \
                and counters['refreshes'] >= before['refreshes']:
            per_shard = (counters['refreshes'] - before['refreshes']) / counters['primaries']
            activity.update(indexed_per_second=(counters['indexed'] - before['indexed']) / seconds, window_seconds=seconds,
                            seconds_between_refreshes=seconds / per_shard if per_shard else float('inf'))
        index['activity'] = activity


# Rules

def finding(rule, severity, resource_type, resource, message, actual, expected, recommendation):
    return {'id': f'{rule}:{resource}', 'rule_id': rule, 'severity': severity, 'resource_type': resource_type, 'resource': resource,
            'message': message, 'actual': actual, 'expected': expected, 'recommendation': recommendation}


def evaluate(snapshot, config):
    rules, found = config['rules'], []
    indices = snapshot['indices']
    enabled = lambda rule: rules[rule]['enabled'] and rule not in snapshot['skipped']
    if enabled('missing_replicas'):
        minimum = rules['missing_replicas']['min_replicas']
        found += [finding('missing_replicas', 'medium', 'index', i['name'], 'Configured replica count is below the minimum', i['replicas'], minimum,
                          'Configure sufficient replicas for your availability requirements; check allocation separately')
                  for i in indices if eligible(i, rules['missing_replicas']) and i['replicas'] < minimum]
    if enabled('missing_ism'):
        found += [finding('missing_ism', 'medium', 'index', i['name'], 'Index has no active ISM policy', None, 'Managed by ISM', 'Attach and enable an appropriate ISM policy')
                  for i in indices if eligible(i, rules['missing_ism']) and i['name'] not in snapshot['policies']]
    if enabled('oversized_shards'):
        maximum = rules['oversized_shards']['max_size_gb'] * 1024 ** 3
        names = {i['name'] for i in indices if eligible(i, rules['oversized_shards'])}
        found += [finding('oversized_shards', 'high', 'shard', f"{s['index']}/{s['id']}@{s['node']}", 'Shard storage exceeds the configured maximum', s['size'], maximum,
                          'Review indexing spikes and growth. Increase primary shards in the relevant template for future indices; existing shards require rollover or reindexing')
                  for s in snapshot['shards'] if s['index'] in names and s['size'] > maximum]
    if enabled('empty_indices'):
        found += [finding('empty_indices', 'medium', 'index', i['name'], 'Index contains no documents', 0, 'At least one document',
                          'Check with the index owner whether low data volume or testing explains this index. Delete it only if there are no plans to use it')
                  for i in indices if eligible(i, rules['empty_indices']) and i['documents'] == 0]
    if enabled('transient_settings'):
        found += [finding('transient_settings', 'medium', 'cluster_setting', name, 'Transient cluster setting is configured', 'Configured', 'No transient setting',
                          'Check with the setting owner. If no longer needed, remove this transient setting by setting its value to null; use persistent settings for required long-term configuration')
                  for name in sorted(snapshot['transient'])]
    if enabled('mapping_fields'):
        percent = rules['mapping_fields']['max_usage_percent']
        found += [finding('mapping_fields', 'medium', 'index', i['name'], 'Mapping field count is approaching or at its total-fields limit',
                          f"{i['fields']} / {i['limit']} fields", f'Below {percent}% of total-fields limit',
                          'Review dynamic mappings and index templates. Use explicit mappings or flat_object for arbitrary keys; increasing index.mapping.total_fields.limit requires reviewing memory impact')
                  for i in indices if eligible(i, rules['mapping_fields']) and
                  (i['fields'] > 0 if i['limit'] == 0 else i['fields'] * 100 >= i['limit'] * percent)]
    if enabled('small_shards'):
        found += small_shards(indices, snapshot['shards'], rules['small_shards'])
    if enabled('retention_policy'):
        for i in indices:
            policy = snapshot['policies'].get(i['name'])
            if eligible(i, rules['retention_policy']) and not (policy and policy in snapshot['retention']):
                found.append(finding('retention_policy', 'medium', 'index', i['name'],
                                     'Index has no ISM policy, so it is never deleted' if not policy else f'ISM policy {policy} never deletes this index',
                                     policy, 'ISM policy with a delete action', 'Attach an ISM policy whose last state deletes the index after its retention period'))
    if enabled('force_merge'):
        found += force_merge(indices, rules['force_merge'], snapshot.get('now') or datetime.datetime.now(datetime.timezone.utc))
    if enabled('refresh_interval'):
        found += refresh_interval(indices, rules['refresh_interval'])
    if enabled('index_template'):
        found += [finding('index_template', 'low', 'index', i['name'], 'Index matches no index template', None, 'Matches an index template',
                          'Create an index template for this index naming pattern, so new indices get consistent settings, mappings and lifecycle')
                  for i in indices if eligible(i, rules['index_template']) and not any(glob(p, i['name']) for p in snapshot['templates'])]
    return found


# Indices named after a period: app-2026.11.19 (daily), app-2026-11 (monthly), app-2026 (yearly).
DATED = re.compile(r'^(.+?)([-_.])((?:19|20)\d{2})(?:([-_.]?)(0[1-9]|1[0-2])(?:\4(0[1-9]|[12]\d|3[01]))?)?$')
PERIODS = {'daily': ('day', 'monthly'), 'monthly': ('month', 'yearly'), 'yearly': ('year', None)}
MIN_SERIES_INDICES = 3


def dated(name):
    """(series pattern, period, sortable date) for a date-named index, otherwise None."""
    match = DATED.match(name)
    if not match:
        return None
    if match.group(6):
        try:  # The pattern allows days 29-31 in every month, so app-2026.02.30 is not a date.
            datetime.date(int(match.group(3)), int(match.group(5)), int(match.group(6)))
        except ValueError:
            return None
    period = 'daily' if match.group(6) else 'monthly' if match.group(5) else 'yearly'
    return match.group(1) + match.group(2) + '*', period, match.group(3) + (match.group(5) or '00') + (match.group(6) or '00')


def series_recommendation(period):
    unit, coarser = PERIODS[period]
    change = f'or switch from {period} to {coarser} indices' if coarser else 'or keep one index for the whole use case'
    return (f'A new index every {unit} keeps these shards small. Write through a data stream, or an alias with an ISM rollover on size '
            f'(min_primary_shard_size), so new indices are created by size instead of by date, {change}. '
            'Reindex or delete the old small indices to bring the shard count down')


def small_shards(indices, shards, rule):
    """Small multi-shard indices, and date-named series that are small on average (reported once per series, newest index left out)."""
    minimum = rule['min_size_mb'] * 1024 ** 2
    primaries = {}
    for shard in shards:
        if shard['primary']:
            primaries.setdefault(shard['index'], {}).setdefault(shard['id'], shard['size'])
    measured = [i for i in indices if eligible(i, rule) and i['shards'] > 0 and len(primaries.get(i['name'], {})) == i['shards']]
    found, in_series, series = [], set(), {}
    for i in measured:
        parsed = dated(i['name'])
        if parsed:
            series.setdefault((parsed[0], parsed[1]), []).append((parsed[2], i['name'], i))
    for (pattern, period), members in sorted(series.items()):
        if len(members) < MIN_SERIES_INDICES:
            continue
        members.sort()
        complete = members[:-1]
        average = sum(sum(primaries[name].values()) for _, name, _ in complete) // sum(i['shards'] for _, _, i in complete)
        if average >= minimum:
            continue
        in_series.update(name for _, name, _ in members)
        found.append(finding('small_shards', 'low', 'index_series', pattern,
                             f'{len(members)} {period} indices with an average primary shard size below the configured minimum',
                             average, minimum, series_recommendation(period)))
    for i in measured:
        if i['shards'] < 2 or i['name'] in in_series:
            continue
        average = sum(primaries[i['name']].values()) // i['shards']
        if average >= minimum:
            continue
        parsed = dated(i['name'])
        recommendation = (f'Use fewer primary shards: lower number_of_shards in the index template for future {parsed[1]} indices, '
                          'or shrink existing indices. If each index stays small, also consider a data stream or fewer, longer-period indices'
                          if parsed else 'Use fewer primary shards for this workload: lower number_of_shards in the index template for future indices, or shrink existing indices')
        found.append(finding('small_shards', 'low', 'index', i['name'], 'Average primary shard size is below the configured minimum',
                             average, minimum, recommendation))
    return found


def period_end(name):
    """When the day, month or year a date-named index is named after ends, in UTC; None for other names."""
    parsed = dated(name)
    if not parsed:
        return None
    key, period = parsed[2], parsed[1]
    year, month, day = int(key[:4]), max(1, int(key[4:6])), max(1, int(key[6:8]))
    start = datetime.datetime(year, month, day, tzinfo=datetime.timezone.utc)
    if period == 'daily':
        return start + datetime.timedelta(days=1)
    if period == 'monthly':
        return start.replace(year=year + month // 12, month=month % 12 + 1)
    return start.replace(year=year + 1)


def finished(index, now):
    """Why an index no longer receives writes, or None when it may still."""
    if index['rolled_over']:
        return 'rolled over'
    if index['write_blocked']:
        return 'write-blocked'
    end = period_end(index['name'])
    if end and end + datetime.timedelta(seconds=DATED_GRACE_SECONDS) <= now:
        return f"its {PERIODS[dated(index['name'])[1]][0]} has ended"
    return None


def force_merge(indices, rule, now):
    found = []
    for i in indices:
        activity = i.get('activity')
        if not activity or not eligible(i, rule) or (activity['indexed_per_second'] or 0) > 0:
            continue
        reason = finished(i, now)
        if not reason or activity['bytes'] // activity['primaries'] < MIN_FORCE_MERGE_PRIMARY_BYTES:
            continue
        average = -(-activity['segments'] // activity['primaries'])
        if average > rule['max_segments']:
            found.append(finding('force_merge', 'low', 'index', i['name'],
                                 f'No longer written ({reason}) but has {average} segments per primary shard on average',
                                 average, rule['max_segments'], FORCE_MERGE_RECOMMENDATION))
    return found


def refresh_interval(indices, rule):
    found = []
    for i in indices:
        activity = i.get('activity')
        if not activity or activity['indexed_per_second'] is None or not eligible(i, rule):
            continue
        setting = i['refresh_ms']
        if setting is not None and (setting < 0 or setting > 1000):
            continue
        rate, between = activity['indexed_per_second'], activity['seconds_between_refreshes']
        if rate < rule['min_indexing_rate'] or between >= MAX_SECONDS_BETWEEN_REFRESHES:
            continue
        window = f"{activity['window_seconds']} seconds"
        configured = 'default refresh interval' if setting is None else f"refresh_interval {setting // 1000}s" if setting % 1000 == 0 else f'refresh_interval {setting}ms'
        found.append(finding('refresh_interval', 'low', 'index', i['name'],
                             f'Indexed {round(rate):,} documents per second and refreshed every {between:.1f} s on average over the last {window} ({configured})',
                             round(between * 1000), SUGGESTED_REFRESH_MS, REFRESH_RECOMMENDATION))
    return found


def summarize(snapshot, config, findings):
    counts = {}
    for item in findings:
        counts[item['rule_id']] = counts.get(item['rule_id'], 0) + 1
    rules = []
    for rule in sorted(LABELS, key=LABELS.get):
        if not config['rules'][rule]['enabled']:
            continue
        entry = {'id': rule, 'label': LABELS[rule], 'violations': counts.get(rule, 0)}
        if rule in snapshot['skipped']:
            entry.update(status='skipped', reason=snapshot['skipped'][rule])
        else:
            entry['status'] = 'failing' if counts.get(rule) else 'passing'
        rules.append(entry)
    evaluated = [r for r in rules if r['status'] != 'skipped']
    passing = sum(r['status'] == 'passing' for r in evaluated)
    return {'cluster_name': snapshot['cluster_name'], 'cluster_uuid': snapshot['cluster_uuid'],
            'evaluated_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'score': 100 * passing // len(evaluated) if evaluated else None,
            'evaluated_rules': len(evaluated), 'passing_rules': passing, 'failing_rules': len(evaluated) - passing,
            'violations': len(findings), 'rules': rules, 'warnings': snapshot['warnings'], 'findings': findings}


def scan(client, config):
    snapshot = collect(client, config)
    return snapshot, summarize(snapshot, config, evaluate(snapshot, config))


# Fixes

def index_of(item):
    return re.sub(r'/\d+@.*$', '', item['resource']) if item['resource_type'] == 'shard' else item['resource']


def ism_pattern(index):
    base = re.sub(r'[-_.]?\d[\d.\-_]*$', '', index)
    if not base or base == index:
        return f'{index}*'
    next_char = index[len(base)]
    return f"{base}{next_char if next_char in '-_.' else ''}*"


def policy_id(index):
    return (re.sub(r'[-_.]?\d[\d.\-_]*$', '', index) or index) + '-policy'


def console_text(item):
    """Requests for a person to review. These are never sent by this script."""
    name, encoded = index_of(item), quote(index_of(item))
    rule = item['rule_id']
    if rule == 'missing_ism':
        policy = {'policy': {'description': f'Lifecycle for {ism_pattern(name)} indices', 'default_state': 'hot',
                             'states': [{'name': 'hot', 'actions': [], 'transitions': []}],
                             'ism_template': [{'index_patterns': [ism_pattern(name)], 'priority': 100}]}}
        return (f'GET /_plugins/_ism/policies\n\n# Or create one, adjusting its states first.\nPUT /_plugins/_ism/policies/{quote(policy_id(name))}\n{json.dumps(policy, indent=2)}\n\n'
                f'# ism_template only applies to indices created later, so attach the policy too.\nPOST /_plugins/_ism/add/{encoded}\n{json.dumps({"policy_id": policy_id(name)})}\n')
    if rule == 'oversized_shards':
        return f'GET /_cat/shards/{encoded}?v&h=index,shard,prirep,store,node&s=store:desc\n\n# If written through an alias, roll over to a new index.\n# POST /replace-with-write-alias/_rollover\n'
    if rule == 'small_shards' and item['resource_type'] == 'index_series':
        base = re.sub(r'[-_.]?\*$', '', name)
        return (f'GET /_cat/indices/{quote(name).replace("%2A", "*")}?v&h=index,pri,docs.count,pri.store.size,creation.date.string&s=index\n\n'
                '# Option 1: write new data to a data stream that rolls over on size instead of by date. Every document needs\n'
                f'# an @timestamp field. Create an index template for {base}-stream* with "data_stream": {{}} and an ISM policy\n'
                '# whose hot state rolls over on min_primary_shard_size, then point the application at the data stream.\n'
                '# Option 2: keep date-named indices with a longer period (daily to monthly, monthly to yearly).\n'
                '# Then reindex the old small indices into fewer, larger ones, or delete them once they expire.\n')
    if rule == 'small_shards':
        return (f'GET /_cat/shards/{encoded}?v&h=index,shard,prirep,store,node\n\n# Shrinking needs a copy of every shard on one node and blocks writes.\n'
                f'# PUT /{encoded}/_settings\n# {{ "index.blocks.write": true }}\n# POST /{encoded}/_shrink/{encoded}-shrunk\n# {{ "settings": {{ "index.number_of_shards": 1, "index.blocks.write": null }} }}\n')
    if rule == 'empty_indices':
        return f'GET /_cat/indices/{encoded}?v&h=index,docs.count,creation.date.string\n\n# Delete only after confirming with the index owner.\n# DELETE /{encoded}\n'
    if rule == 'force_merge':
        return (f'GET /_cat/indices/{encoded}?v&h=index,pri,docs.count,pri.store.size,segments.count\n\n'
                f'# Optionally block writes first.\n# PUT /{encoded}/_settings\n# {{ "index.blocks.write": true }}\n'
                f'# Merge off-peak; it keeps running after the request times out.\n# POST /{encoded}/_forcemerge?max_num_segments=1\n')
    if rule == 'refresh_interval':
        return (f'GET /{encoded}/_settings/index.refresh_interval?include_defaults=true\n\n'
                f'# If searches can wait for new documents, refresh less often, and set the same in the index template.\n'
                f'# PUT /{encoded}/_settings\n# {{ "index": {{ "refresh_interval": "30s" }} }}\n')
    if rule == 'mapping_fields':
        return f'GET /{encoded}/_mapping\n\nGET /{encoded}/_settings/index.mapping.total_fields.limit?include_defaults=true\n'
    return (f'GET /_plugins/_ism/explain/{encoded}?show_policy=true\n\n# Add a delete state to that policy, or attach one that ends in delete. Example:\n'
            '# "states": [\n#   { "name": "hot", "actions": [], "transitions": [{ "state_name": "delete", "conditions": { "min_index_age": "30d" } }] },\n'
            '#   { "name": "delete", "actions": [{ "delete": {} }], "transitions": [] }\n# ]\n'
            f'# POST /_plugins/_ism/change_policy/{encoded}\n# {{ "policy_id": "replace-with-policy-id" }}\n')


def build_changes(snapshot, findings, config, data_nodes):
    """One change per fix. Only changes with a token can be applied, and the token covers the exact requests and cluster."""
    allowed = config['rectify']['allowed_rules']
    minimum = config['rules']['missing_replicas']['min_replicas']
    changes, templates = [], {}
    for item in findings:
        rule, name = item['rule_id'], index_of(item)
        if rule not in APPLICABLE_RULES:
            risk = SERIES_RISK if item['resource_type'] == 'index_series' else PROPOSE_RISK[rule]
            changes.append({'rule_id': rule, 'resources': [item['resource']], 'tier': 'propose', 'risk': risk, 'console': console_text(item)})
        elif rule == 'missing_replicas':
            change = {'rule_id': rule, 'resources': [name], 'tier': 'apply', 'risk': 'Adds disk use and recovery load while replicas are built.',
                      'requests': [{'method': 'PUT', 'path': f'/{quote(name)}/_settings', 'body': {'index': {'number_of_replicas': item['expected']}}}]}
            if item['expected'] > data_nodes - 1:
                change['blocked'] = f'{item["expected"]} replica(s) need {item["expected"] + 1} data nodes, and the cluster has {data_nodes}'
            changes.append(change)
        elif rule == 'transient_settings':
            changes.append({'rule_id': rule, 'resources': [name], 'tier': 'apply', 'risk': 'Moves the setting to persistent storage with the same value; it will now survive a full restart.',
                            'requests': [{'method': 'PUT', 'path': '/_cluster/settings',
                                          'body': {'persistent': {name: snapshot['transient'][name]}, 'transient': {name: None}}}]})
        else:
            pattern = ism_pattern(name)
            template = re.sub(r'[-_.]?\*$', '', pattern) or name
            if template in templates:
                templates[template]['resources'].append(name)
                continue
            templates[template] = {'rule_id': rule, 'resources': [name], 'tier': 'apply', 'risk': f'Applies to future indices matching {pattern}; existing indices are unchanged.',
                                   'requests': [{'method': 'PUT', 'path': f'/_index_template/{quote(template)}?create=true',
                                                 'body': {'index_patterns': [pattern], 'priority': 100,
                                                          'template': {'settings': {'number_of_replicas': minimum}}}}]}
            changes.append(templates[template])
    for change in changes:
        if change['tier'] != 'apply':
            continue
        if change['rule_id'] not in allowed:
            change['blocked'] = change.get('blocked') or 'Not listed in rectify.allowed_rules'
        if not change.get('blocked'):
            digest = json.dumps([snapshot['cluster_uuid'], change['rule_id'], change['resources'], change['requests']], sort_keys=True)
            change['token'] = 'fix-' + hashlib.sha256(digest.encode()).hexdigest()[:12]
    return changes


def plan_changes(client, config):
    snapshot, result = scan(client, config)
    nodes = client.get('/_cluster/health?filter_path=number_of_data_nodes').get('number_of_data_nodes', 1)
    return snapshot, result, build_changes(snapshot, result['findings'], config, nodes)


# Output

def markdown(result, limit=20):
    score = 'n/a' if result['score'] is None else result['score']
    lines = [f"# Best practices: {result['cluster_name']}", '',
             f"Score **{score}**: {result['failing_rules']} of {result['evaluated_rules']} rules failing, {result['violations']} violations.", '',
             '| Rule | Status | Violations |', '|---|---|---|']
    lines += [f"| {r['label']} | {r['status']} | {r['violations']} |" for r in result['rules']]
    for warning in result['warnings'] + [f"{r['label']} skipped: {r['reason']}" for r in result['rules'] if r['status'] == 'skipped']:
        lines += ['', f'Warning: {warning}']
    for rule in result['rules']:
        items = [f for f in result['findings'] if f['rule_id'] == rule['id']]
        if items:
            lines += ['', f"## {rule['label']}", '', items[0]['recommendation'], '']
            lines += [f"- `{f['resource']}`: {f['message']}" for f in items[:limit]]
            if len(items) > limit:
                lines.append(f'- and {len(items) - limit} more')
    return '\n'.join(lines) + '\n'


def notification(result):
    """Rule names and counts only: index names can be sensitive, and they are not needed to raise the alarm."""
    score = 'n/a' if result['score'] is None else result['score']
    lines = [f"**OpenSearch best practices: {result['cluster_name']}**",
             f"Score {score}: {result['failing_rules']} of {result['evaluated_rules']} rules failing, {result['violations']} violations."]
    lines += [f"- {r['label']} ({r['violations']} violation{'' if r['violations'] == 1 else 's'})" for r in result['rules'] if r['status'] == 'failing']
    skipped = [r['label'] for r in result['rules'] if r['status'] == 'skipped']
    if skipped:
        lines.append('Not checked: ' + ', '.join(skipped))
    return {'text': '\n'.join(lines)}


def send_webhook(url, payload, timeout=20):
    parsed = urllib.parse.urlparse(url or '')
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and is_loopback(parsed.hostname or '')):
        raise UsageError('BEST_PRACTICES_WEBHOOK_URL must be https (http is allowed for loopback only)')
    request = urllib.request.Request(url, data=json.dumps(payload).encode(), method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as error:  # The webhook URL is a secret, so it must not reach the message.
        raise UsageError(f'The webhook rejected the notification with HTTP {error.code}') from None
    except urllib.error.URLError as error:
        raise UsageError(f'The webhook could not be reached: {type(error.reason).__name__}') from None


def should_notify(result, when, min_score):
    if min_score is not None:
        return result['score'] is not None and result['score'] < min_score
    return when == 'always' or result['failing_rules'] > 0


# Commands

def cmd_report(client, config, args, env):
    _, result = scan(client, config)
    return markdown(result) if args.format == 'markdown' else json.dumps(result, indent=2)


def cmd_notify(client, config, args, env):
    _, result = scan(client, config)
    payload, send = notification(result), should_notify(result, args.when, args.min_score)
    outcome = {'score': result['score'], 'should_notify': send, 'sent': False}
    if args.dry_run:
        outcome['payload'] = payload
    elif send:
        if not env.get('BEST_PRACTICES_WEBHOOK_URL'):
            raise UsageError('Set BEST_PRACTICES_WEBHOOK_URL, or use report and send the summary with your own connector')
        outcome.update(status=send_webhook(env['BEST_PRACTICES_WEBHOOK_URL'], payload), sent=True)
    return json.dumps(outcome, indent=2)


def cmd_plan(client, config, args, env):
    _, result, changes = plan_changes(client, config)
    return json.dumps({'cluster_name': result['cluster_name'], 'cluster_uuid': result['cluster_uuid'], 'score': result['score'],
                       'allowed_rules': config['rectify']['allowed_rules'], 'warnings': result['warnings'],
                       'applicable': sum('token' in c for c in changes), 'changes': changes}, indent=2)


def cmd_rectify(client, config, args, env):
    if len(set(args.approve)) != len(args.approve):
        raise UsageError('Each --approve token can only be given once')
    _, before, changes = plan_changes(client, config)
    by_token = {c['token']: c for c in changes if 'token' in c}
    stale = [token for token in args.approve if token not in by_token]
    if stale:  # The approval covered exact requests, so nothing runs if the cluster or configuration has moved on.
        raise UsageError(f'Not applied, these tokens no longer match the cluster: {", ".join(stale)}. Run plan again and get a new approval.')
    client.allow_writes()
    results, failed = [], False
    try:
        for token in args.approve:
            change = by_token[token]
            entry = {'token': token, 'rule_id': change['rule_id'], 'resources': change['resources']}
            if failed:
                entry['status'] = 'not_attempted'
            else:
                try:
                    for request in change['requests']:
                        client.request(request['method'], request['path'], request['body'])
                    entry['status'] = 'applied'
                except ApiError as error:
                    entry.update(status='failed', error=str(error))
                    failed = True
            results.append(entry)
    finally:  # Read-only again whatever happened, before the score is measured again.
        client.writable = False
    _, after = scan(client, config)
    args.exit_code = 4 if failed else 0
    return json.dumps({'score_before': before['score'], 'score_after': after['score'], 'results': results}, indent=2)


def parser():
    root = argparse.ArgumentParser(description='Check an OpenSearch cluster against best-practice rules.')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--url', help='cluster URL; defaults to OPENSEARCH_URL')
    common.add_argument('--config', help='JSON configuration file')
    common.add_argument('--insecure', action='store_true', help='skip TLS verification; loopback addresses only')
    common.add_argument('--timeout', type=int, default=60, help='seconds per request')
    commands = root.add_subparsers(dest='command', required=True)
    sampling = argparse.ArgumentParser(add_help=False)
    sampling.add_argument('--activity-seconds', type=int, default=60,
                          help='seconds between two samples of indexing and refresh counters; 0 skips the refresh interval rule')
    report = commands.add_parser('report', parents=[common, sampling], help='score and violations; read-only')
    report.add_argument('--format', choices=['json', 'markdown'], default='json')
    notify = commands.add_parser('notify', parents=[common, sampling], help='post a summary to BEST_PRACTICES_WEBHOOK_URL')
    notify.add_argument('--when', choices=['failing', 'always'], default='failing')
    notify.add_argument('--min-score', type=int, help='notify only below this score; overrides --when')
    notify.add_argument('--dry-run', action='store_true', help='show the message without sending it')
    commands.add_parser('plan', parents=[common], help='list fixes and tokens; read-only')
    rectify = commands.add_parser('rectify', parents=[common], help='apply approved fixes')
    rectify.add_argument('--approve', nargs='+', required=True, metavar='TOKEN', help='tokens from plan')
    return root


COMMANDS = {'report': cmd_report, 'notify': cmd_notify, 'plan': cmd_plan, 'rectify': cmd_rectify}


def main(argv=None, env=None):
    env = os.environ if env is None else env
    args = parser().parse_args(argv)
    try:
        config = load_config(args.config)
        # plan and rectify only propose these rules' fixes, so they do not wait for a second sample.
        config['activity_seconds'] = getattr(args, 'activity_seconds', 0)
        if not 0 <= config['activity_seconds'] <= 3600:
            raise UsageError('--activity-seconds must be between 0 and 3600')
        client = Client(args.url or env.get('OPENSEARCH_URL'), env, args.insecure, args.timeout)
        output = COMMANDS[args.command](client, config, args, env)
    except UsageError as error:
        print(f'error: {error}', file=sys.stderr)
        return 2
    except (ApiError, urllib.error.URLError, OSError) as error:
        print(f'error: cluster request failed: {error}', file=sys.stderr)
        return 3
    print(output)
    return getattr(args, 'exit_code', 0)


if __name__ == '__main__':
    sys.exit(main())
