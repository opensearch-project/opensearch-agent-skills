import copy
import importlib.util
import pathlib
import unittest

spec = importlib.util.spec_from_file_location('check', pathlib.Path(__file__).parents[1] / "skills" / "opensearch-skills" / "operations" / "cluster-best-practices" / "scripts" / "check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def index(name, **values):
    return {'name': name, 'system': False, 'open': True, 'replicas': 1, 'shards': 1, 'fields': 1, 'limit': 1000, 'documents': 5, **values}


def snapshot(**values):
    return {'cluster_name': 'c', 'cluster_uuid': 'u', 'indices': [], 'shards': [], 'templates': [], 'policies': {}, 'retention': set(),
            'transient': {}, 'warnings': [], 'skipped': {}, **values}


def config(*enabled, allowed=()):
    result = copy.deepcopy(check.DEFAULTS)
    for rule, values in result['rules'].items():
        values['enabled'] = rule in enabled
    result['rectify']['allowed_rules'] = list(allowed)
    return result


def ids(snap, cfg):
    return [f['id'] for f in check.evaluate(snap, cfg)]


class FakeClient(check.Client):
    def __init__(self, responses):
        self.responses, self.writes, self.writable = responses, [], False

    def request(self, method, path, body=None):
        if method != 'GET':
            if not self.writable:
                raise RuntimeError('write from read-only command')
            self.writes.append((method, path, body))
            return {}
        for prefix, response in self.responses.items():
            if path.startswith(prefix):
                return response
        raise check.ApiError(method, path, 404, 'missing')


class Rules(unittest.TestCase):
    def test_system_dot_and_excluded_indices_are_ignored(self):
        cfg = config('missing_replicas')
        cfg['rules']['missing_replicas']['exclusions'] = ['skip-?', 'temp*']
        snap = snapshot(indices=[index(n, replicas=0) for n in ('.hidden', 'skip-1', 'temp-a', 'keep')] + [index('sys', replicas=0, system=True)])
        self.assertEqual(ids(snap, cfg), ['missing_replicas:keep'])

    def test_retention_needs_a_policy_with_delete(self):
        snap = snapshot(indices=[index('none'), index('keeps'), index('deletes')], policies={'keeps': 'a', 'deletes': 'b'}, retention={'b'})
        self.assertEqual(ids(snap, config('retention_policy')), ['retention_policy:none', 'retention_policy:keeps'])

    def test_empty_ignores_closed_indices_without_statistics(self):
        snap = snapshot(indices=[index('closed', documents=None), index('empty', documents=0)])
        self.assertEqual(ids(snap, config('empty_indices')), ['empty_indices:empty'])

    def test_small_shards_uses_each_primary_once_and_needs_all(self):
        shards = [{'index': 'a', 'id': 0, 'node': 'n', 'size': 10, 'primary': True}, {'index': 'a', 'id': 1, 'node': 'n', 'size': 10, 'primary': True},
                  {'index': 'a', 'id': 1, 'node': 'm', 'size': 10 ** 12, 'primary': False}, {'index': 'b', 'id': 0, 'node': 'n', 'size': 10, 'primary': True}]
        snap = snapshot(indices=[index('a', shards=2), index('b', shards=2)], shards=shards)
        self.assertEqual(ids(snap, config('small_shards')), ['small_shards:a'])

    def test_dated_names_follow_the_backend(self):
        for name in ('app-2026.11.19', 'app-2026-11-19', 'app_20261119', 'my-app-2026_11_19'):
            self.assertEqual(check.dated(name)[1], 'daily', name)
        self.assertEqual(check.dated('my-app-2026_11_19')[0], 'my-app-*')
        self.assertEqual([check.dated(n)[1] for n in ('app-2026.11', 'app-202611', 'app-2026')], ['monthly', 'monthly', 'yearly'])
        for name in ('app-000001', 'app', 'app-2026.13', 'app-2026.11.32', 'app-2026.11-19', 'app-1234', '2026.11.19'):
            self.assertIsNone(check.dated(name), name)

    def test_small_daily_series_is_reported_once_without_its_newest_index(self):
        mib = 1024 ** 2
        names = [f'app-2026.11.{day:02d}' for day in range(1, 6)] + [f'big-2026.11.{day:02d}' for day in range(1, 5)]
        size = lambda n: 900 * 1024 * mib if n == 'app-2026.11.05' else 2048 * mib if n.startswith('big') else 3 * mib
        shards = [{'index': n, 'id': 0, 'node': 'n', 'size': size(n), 'primary': True} for n in names]
        found = check.evaluate(snapshot(indices=[index(n) for n in names], shards=shards), config('small_shards'))
        self.assertEqual([(f['resource_type'], f['resource']) for f in found], [('index_series', 'app-*')])
        self.assertEqual(found[0]['actual'], 3 * mib)
        self.assertEqual(found[0]['message'], '5 daily indices with an average primary shard size below the configured minimum')
        self.assertIn('from daily to monthly indices', found[0]['recommendation'])
        self.assertIn('GET /_cat/indices/app-*?v', check.console_text(found[0]))

    def test_series_recommendations_and_minimum_length(self):
        def run(names, shards=1):
            snaps = [{'index': n, 'id': s, 'node': 'n', 'size': 10, 'primary': True} for n in names for s in range(shards)]
            return check.evaluate(snapshot(indices=[index(n, shards=shards) for n in names], shards=snaps), config('small_shards'))
        self.assertIn('from monthly to yearly', run([f'app-2026-{m:02d}' for m in range(1, 5)])[0]['recommendation'])
        self.assertIn('one index for the whole use case', run(['app-2023', 'app-2024', 'app-2025'])[0]['recommendation'])
        self.assertEqual(run(['app-2026.11.01', 'app-2026.11.02']), [])
        single = {f['resource']: f['recommendation'] for f in run(['app-2026.11.01', 'plain'], shards=3)}
        self.assertIn('future daily indices', single['app-2026.11.01'])
        self.assertNotIn('data stream', single['plain'])
        self.assertEqual([f['resource'] for f in run([f'app-2026.11.{d:02d}' for d in range(1, 4)], shards=3)], ['app-*'])

    def test_oversized_reports_each_copy(self):
        size = 50 * 1024 ** 3 + 1
        shards = [{'index': 'a', 'id': 0, 'node': 'n', 'size': size, 'primary': True}, {'index': 'a', 'id': 0, 'node': 'm', 'size': 50 * 1024 ** 3, 'primary': False}]
        self.assertEqual(ids(snapshot(indices=[index('a')], shards=shards), config('oversized_shards')), ['oversized_shards:a/0@n'])

    def test_mapping_threshold_and_zero_limit(self):
        snap = snapshot(indices=[index('at', fields=900), index('below', fields=899), index('zero', limit=0)])
        self.assertEqual(ids(snap, config('mapping_fields')), ['mapping_fields:at', 'mapping_fields:zero'])

    def test_count_fields_includes_objects_and_multi_fields(self):
        mapping = {'_doc': {'properties': {'a': {'type': 'text', 'fields': {'raw': {'type': 'keyword'}}}, 'b': {'properties': {'c': {'type': 'long'}}}}}}
        self.assertEqual(check.count_fields(mapping), 4)

    def test_template_glob_is_not_a_regex(self):
        self.assertTrue(check.glob('a?c*', 'abcd'))
        self.assertFalse(check.glob('a.c', 'abc'))
        self.assertFalse(check.glob('abc', 'abcd'))

    def test_score_floors_and_skips_unchecked_rules(self):
        cfg = config('missing_replicas', 'empty_indices', 'transient_settings', 'missing_ism')
        snap = snapshot(indices=[index('a', replicas=0)], skipped={'missing_ism': 'denied'})
        result = check.summarize(snap, cfg, check.evaluate(snap, cfg))
        self.assertEqual((result['score'], result['evaluated_rules'], result['failing_rules']), (66, 3, 1))
        self.assertEqual([r['status'] for r in result['rules'] if r['id'] == 'missing_ism'], ['skipped'])

    def test_batches_stay_within_url_limits(self):
        batches = list(check.explain_batches([f'{i}-' + 'x' * 200 for i in range(100)]))
        self.assertGreater(len(batches), 1)
        self.assertTrue(all(len(','.join(b)) <= check.BATCH_URL_CHARS + 210 for b in batches))
        self.assertEqual(sum(map(len, batches)), 100)


class Changes(unittest.TestCase):
    def changes(self, snap, cfg, nodes=3):
        return check.build_changes(snap, check.evaluate(snap, cfg), cfg, nodes)

    def test_only_allowed_rules_get_tokens(self):
        snap = snapshot(indices=[index('a', replicas=0)], transient={'x.y': '1'})
        cfg = config('missing_replicas', 'transient_settings', allowed=['transient_settings'])
        tokens = {c['rule_id']: c.get('token') for c in self.changes(snap, cfg)}
        self.assertIsNone(tokens['missing_replicas'])
        self.assertTrue(tokens['transient_settings'].startswith('fix-'))

    def test_propose_only_rules_never_have_requests(self):
        snap = snapshot(indices=[index('a', documents=0)])
        for change in self.changes(snap, config('empty_indices', 'missing_ism', 'retention_policy', allowed=check.APPLICABLE_RULES)):
            self.assertEqual(change['tier'], 'propose')
            self.assertNotIn('requests', change)
            self.assertNotIn('token', change)

    def test_replicas_blocked_without_enough_nodes(self):
        change = self.changes(snapshot(indices=[index('a', replicas=0)]), config('missing_replicas', allowed=['missing_replicas']), nodes=1)[0]
        self.assertIn('data nodes', change['blocked'])
        self.assertNotIn('token', change)

    def test_transient_keeps_its_value_when_persisted(self):
        snap = snapshot(transient={'x.y': '1'})
        change = self.changes(snap, config('transient_settings', allowed=['transient_settings']))[0]
        self.assertEqual(change['requests'][0]['body'], {'persistent': {'x.y': '1'}, 'transient': {'x.y': None}})

    def test_templates_are_shared_and_never_overwrite(self):
        snap = snapshot(indices=[index('logs-2026-01'), index('logs-2026-02')])
        changes = self.changes(snap, config('index_template', allowed=['index_template']))
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]['resources'], ['logs-2026-01', 'logs-2026-02'])
        self.assertTrue(changes[0]['requests'][0]['path'].endswith('/_index_template/logs?create=true'))
        self.assertEqual(changes[0]['requests'][0]['body']['index_patterns'], ['logs-*'])

    def test_token_depends_on_the_cluster_and_request(self):
        cfg = config('transient_settings', allowed=['transient_settings'])
        token = lambda **values: self.changes(snapshot(**values), cfg)[0]['token']
        self.assertNotEqual(token(transient={'x': '1'}), token(transient={'x': '2'}))
        self.assertNotEqual(token(transient={'x': '1'}), token(transient={'x': '1'}, cluster_uuid='other'))


class Commands(unittest.TestCase):
    STATE = {'cluster_name': 'c', 'metadata': {'cluster_uuid': 'u', 'indices': {
        'a': {'state': 'open', 'settings': {'index': {'number_of_replicas': '0', 'number_of_shards': '1'}}, 'mappings': {}}}}}

    def responses(self):
        return {'/_cluster/state': self.STATE, '/_cluster/settings': {'transient': {}},
                '/_all/_stats': {'_shards': {'failed': 0}, 'indices': {'a': {'shards': {'0': [{'routing': {'primary': True, 'state': 'STARTED', 'node': 'n'}, 'docs': {'count': 1}, 'store': {'size_in_bytes': 5}}]}}}},
                '/_cluster/health': {'number_of_data_nodes': 3},
                '/_plugins/_ism/explain': {'a': {'policy_id': None, 'enabled': None}}, '/_plugins/_ism/policies': {'policies': [], 'total_policies': 0}}

    def config(self):
        return config('missing_replicas', allowed=['missing_replicas'])

    def test_report_and_plan_cannot_write(self):
        client = FakeClient(self.responses())
        with self.assertRaises(RuntimeError):
            client.request('PUT', '/x', {})
        check.plan_changes(client, self.config())
        self.assertEqual(client.writes, [])

    def test_plugin_indices_are_ignored_unless_disabled(self):
        responses = self.responses()
        state = copy.deepcopy(self.STATE)
        state['metadata']['indices']['top_queries-2026.11.04-1'] = state['metadata']['indices']['a']
        responses['/_cluster/state'] = state
        cfg = self.config()
        self.assertEqual([f['resource'] for f in check.scan(FakeClient(responses), cfg)[1]['findings']], ['a'])
        cfg['ignore_plugin_indices'] = False
        self.assertEqual([f['resource'] for f in check.scan(FakeClient(responses), cfg)[1]['findings']], ['a', 'top_queries-2026.11.04-1'])

    def test_missing_ism_plugin_skips_its_rules(self):
        responses = self.responses()
        del responses['/_plugins/_ism/explain'], responses['/_plugins/_ism/policies']
        snap, result = check.scan(FakeClient(responses), config('missing_ism', 'missing_replicas'))
        self.assertEqual(set(snap['skipped']), {'missing_ism', 'retention_policy'})
        self.assertEqual(result['evaluated_rules'], 1)

    def rectify(self, client, tokens):
        class Args:
            approve = tokens
        output = check.cmd_rectify(client, self.config(), Args, {})
        return output, Args

    def test_applies_only_the_approved_change(self):
        client = FakeClient(self.responses())
        token = check.plan_changes(client, self.config())[2][0]['token']
        self.rectify(client, [token])
        self.assertEqual(client.writes, [('PUT', '/a/_settings', {'index': {'number_of_replicas': 1}})])
        self.assertFalse(client.writable)

    def test_writes_are_switched_off_after_an_unexpected_error(self):
        class Failing(FakeClient):
            def request(self, method, path, body=None):
                if method != 'GET' and self.writable:
                    raise OSError('connection reset')
                return super().request(method, path, body)
        client = Failing(self.responses())
        token = check.plan_changes(client, self.config())[2][0]['token']
        with self.assertRaises(OSError):
            self.rectify(client, [token])
        self.assertFalse(client.writable)

    def test_policy_pages_continue_without_a_total(self):
        deletes = {'states': [{'actions': [{'delete': {}}]}]}
        pages = {0: [{'_id': f'p{i}', 'policy': {'states': []}} for i in range(check.PAGE - 1)] + [{'_id': 'first', 'policy': deletes}],
                 check.PAGE: [{'_id': 'second', 'policy': deletes}]}

        class Paged(FakeClient):
            def get(self, path):
                if path.startswith('/_plugins/_ism/policies'):
                    start = int(check.urllib.parse.parse_qs(check.urllib.parse.urlparse(path).query)['from'][0])
                    return {'policies': pages.get(start, [])}
                return super().get(path)
        _, retention = check.collect_ism(Paged(self.responses()), [], config('retention_policy')['rules'])
        self.assertEqual(retention, {'first', 'second'})

    def test_unknown_token_applies_nothing(self):
        client = FakeClient(self.responses())
        token = check.plan_changes(client, self.config())[2][0]['token']
        with self.assertRaises(check.UsageError):
            self.rectify(client, [token, 'fix-000000000000'])
        self.assertEqual(client.writes, [])

    def test_notification_omits_resource_names(self):
        cfg = self.config()
        snap = snapshot(indices=[index('secret-index', replicas=0)])
        payload = check.notification(check.summarize(snap, cfg, check.evaluate(snap, cfg)))
        self.assertNotIn('secret-index', payload['text'])
        self.assertIn('Missing replicas (1 violation)', payload['text'])

    def test_notify_conditions(self):
        result = {'score': 80, 'failing_rules': 1}
        self.assertTrue(check.should_notify(result, 'failing', None))
        self.assertFalse(check.should_notify({'score': 100, 'failing_rules': 0}, 'failing', None))
        self.assertTrue(check.should_notify({'score': 100, 'failing_rules': 0}, 'always', None))
        self.assertFalse(check.should_notify(result, 'always', 50))


class Connection(unittest.TestCase):
    def test_insecure_is_loopback_only(self):
        with self.assertRaises(check.UsageError):
            check.Client('https://cluster.example', {}, insecure=True)
        check.Client('https://localhost:9200', {}, insecure=True)

    def test_credentials_in_the_url_are_refused(self):
        with self.assertRaises(check.UsageError):
            check.Client('https://user:secret@cluster.example', {})

    def test_config_rejects_unknown_rules_and_propose_only_fixes(self):
        import json, os, tempfile
        for bad in ({'rules': {'nope': {}}}, {'rules': {'missing_ism': {'typo': 1}}}, {'rectify': {'allowed_rules': ['empty_indices']}}):
            with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as file:
                json.dump(bad, file)
            with self.assertRaises(check.UsageError):
                check.load_config(file.name)
            os.unlink(file.name)


class ActivityRules(unittest.TestCase):
    NOW = check.datetime.datetime(2026, 12, 3, 12, tzinfo=check.datetime.timezone.utc)
    MIB = 1024 ** 2

    def merge(self, name, rolled_over=False, blocked=False, primaries=1, segments=40, size=500 * 1024 ** 2, rate=None):
        return index(name, shards=primaries, rolled_over=rolled_over, write_blocked=blocked, refresh_ms=None,
                     activity={'primaries': primaries, 'segments': segments, 'bytes': size, 'indexed_per_second': rate,
                               'seconds_between_refreshes': None if rate is None else 1.0, 'window_seconds': 60 if rate is not None else 0})

    def test_force_merge_follows_the_backend(self):
        indices = [self.merge('rolled-000001', rolled_over=True, primaries=2, segments=60, size=4096 * self.MIB, rate=0.0),
                   self.merge('blocked', blocked=True, segments=11, size=200 * self.MIB), self.merge('logs-2026.12.01'),
                   self.merge('logs-2026.12.02'), self.merge('logs-2026.11'), self.merge('still-written', rolled_over=True, rate=12.0),
                   self.merge('tiny', rolled_over=True, size=10 * self.MIB), self.merge('merged', rolled_over=True, primaries=2, segments=20, size=4096 * self.MIB),
                   self.merge('live'), self.merge('logs-2026.02.30')]
        found = check.evaluate(snapshot(indices=indices, now=self.NOW), config('force_merge'))
        self.assertEqual(sorted(f['resource'] for f in found), ['blocked', 'logs-2026.11', 'logs-2026.12.01', 'rolled-000001'])
        rolled = next(f for f in found if f['resource'] == 'rolled-000001')
        self.assertEqual((rolled['actual'], rolled['expected']), (30, 10))
        self.assertEqual(rolled['message'], 'No longer written (rolled over) but has 30 segments per primary shard on average')

    def test_refresh_interval_follows_the_backend(self):
        def refreshing(name, setting, rate, between):
            return index(name, shards=2, refresh_ms=setting, rolled_over=False, write_blocked=False,
                         activity={'primaries': 2, 'segments': 0, 'bytes': 0, 'indexed_per_second': rate, 'seconds_between_refreshes': between, 'window_seconds': 60})
        indices = [refreshing('default', None, 4200, 1.02), refreshing('explicit-1s', 1000, 2000, 1.0), refreshing('explicit-30s', 30000, 4200, 30),
                   refreshing('disabled', -1, 4200, float('inf')), refreshing('idle', None, 4200, 45), refreshing('quiet', None, 50, 1),
                   index('no-window', refresh_ms=None, activity={'primaries': 2, 'segments': 0, 'bytes': 0, 'indexed_per_second': None,
                                                                 'seconds_between_refreshes': None, 'window_seconds': 0})]
        found = check.evaluate(snapshot(indices=indices), config('refresh_interval'))
        self.assertEqual(sorted(f['resource'] for f in found), ['default', 'explicit-1s'])
        first = next(f for f in found if f['resource'] == 'default')
        self.assertEqual((first['actual'], first['expected']), (1020, 30000))
        self.assertEqual(first['message'], 'Indexed 4,200 documents per second and refreshed every 1.0 s on average over the last 60 seconds (default refresh interval)')

    def test_activity_is_sampled_twice_and_skipped_without_a_wait(self):
        samples = iter([
            {'indices': {'logs': {'shards': {'0': [{'routing': {'primary': True, 'state': 'STARTED'}, 'indexing': {'index_total': 1000},
                                                    'refresh': {'external_total': 10}, 'segments': {'count': 5}, 'store': {'size_in_bytes': 9}}]}}}},
            {'indices': {'logs': {'shards': {'0': [{'routing': {'primary': True, 'state': 'STARTED'}, 'indexing': {'index_total': 61000},
                                                    'refresh': {'external_total': 70}, 'segments': {'count': 6}, 'store': {'size_in_bytes': 9}},
                                                   {'routing': {'primary': False, 'state': 'STARTED'}, 'indexing': {'index_total': 10 ** 9}}]}}}}])

        class Sampling(FakeClient):
            def get(self, path):
                return next(samples) if path.startswith('/_all/_stats/indexing') else super().get(path)
        slept = []
        original, check.time.sleep = check.time.sleep, slept.append
        try:
            by_name, snap = {'logs': index('logs')}, snapshot()
            cfg = config('refresh_interval')
            cfg['activity_seconds'] = 60
            check.collect_activity(Sampling({}), cfg, by_name, snap)
        finally:
            check.time.sleep = original
        self.assertEqual(slept, [60])
        activity = by_name['logs']['activity']
        self.assertEqual(activity['indexed_per_second'], 1000)
        self.assertEqual(activity['seconds_between_refreshes'], 1.0)
        self.assertEqual(activity['segments'], 6)
        snap, cfg = snapshot(), config('refresh_interval')
        check.collect_activity(FakeClient({'/_all/_stats/indexing': {'indices': {}}}), cfg, {}, snap)
        self.assertIn('refresh_interval', snap['skipped'])

    def test_time_values_and_period_ends(self):
        self.assertEqual([check.time_value_ms(v) for v in (None, '1s', '500ms', '-1', '2m', 'soon')], [None, 1000, 500, -1, 120000, None])
        utc = check.datetime.timezone.utc
        self.assertEqual(check.period_end('a-2026.12.01'), check.datetime.datetime(2026, 12, 2, tzinfo=utc))
        self.assertEqual(check.period_end('a-2026-12'), check.datetime.datetime(2027, 1, 1, tzinfo=utc))
        self.assertEqual(check.period_end('a-2026'), check.datetime.datetime(2027, 1, 1, tzinfo=utc))
        self.assertIsNone(check.period_end('a-000001'))
        self.assertEqual(check.period_end('a-2028.02.29'), check.datetime.datetime(2028, 3, 1, tzinfo=utc))
        self.assertIsNone(check.period_end('a-2026.02.29'))
        self.assertIsNone(check.dated('a-2026-04-31'))


if __name__ == '__main__':
    unittest.main()
