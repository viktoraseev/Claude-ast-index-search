import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from audit import Fixture, InvocationOracle, SCHEMA, Unsupported, SearchCollectionCap, restore_oracle_evidence
from common import StreamableHttpMcpClient, ToolError, canonical_json, connect
from oracle_store import Metrics, OracleStore
from replay import StoredOracle


class OracleStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = connect(self.root / 'evidence.sqlite')
        self.addCleanup(self.state.close)
        self.state.executescript(SCHEMA)
        with self.state:
            self.state.executemany("INSERT INTO checks(id,feature,subject) VALUES (?,'class',?)",
                                   [('first', 'Example'), ('second', 'Other')])
        self.client = Mock()
        self.client.call.return_value = {'classes': [{'name': 'Example', 'file': 'Example.java', 'line': 1}]}

    def test_fresh_audit_reuses_exact_complete_requests_without_previous_verdicts(self):
        metadata = {'project_root': str(self.root), 'snapshot_sha256': 'sources',
                    'inventory_sha256': 'inventory', 'mcp_idea_model': 'model',
                    'mcp_idea_model_sha256': 'module-data'}
        server = {'serverInfo': {'name': 'fixture'}}
        with self.state:
            self.state.executemany('INSERT INTO metadata VALUES (?,?)', (
                *metadata.items(), ('mcp_server', canonical_json(server)),
            ))
            self.state.execute("UPDATE checks SET status='complete',verdict='pass'")
        oracle = InvocationOracle(self.client, self.state)
        request = {'project_path': str(self.root), 'query': 'Example'}
        oracle.call('ide_find_class', request)
        self.client.call.return_value = {'classes': [], 'nextCursor': 'private-cursor', 'hasMore': True}
        oracle.call('ide_find_class', {**request, 'query': 'Other'})
        destination = connect(self.root / 'next.sqlite')
        self.addCleanup(destination.close)
        destination.executescript(SCHEMA)
        with self.assertRaisesRegex(ToolError, 'different source or MCP snapshot'):
            restore_oracle_evidence(destination, self.root / 'evidence.sqlite',
                                    {**metadata, 'inventory_sha256': 'changed'}, server)
        restore_oracle_evidence(destination, self.root / 'evidence.sqlite', metadata, server)
        self.assertEqual(destination.execute('SELECT count(*) FROM checks').fetchone()[0], 0)
        self.assertEqual(destination.execute('SELECT count(*) FROM oracle_cache').fetchone()[0], 1)
        live = Mock()
        live.call.return_value = {'classes': []}
        replay = InvocationOracle(live, destination)
        self.assertEqual(replay.call('ide_find_class', request)['classes'][0]['name'], 'Example')
        live.call.assert_not_called()
        replay.call('ide_find_class', {**request, 'query': 'Other'})
        live.call.assert_called_once()
        with self.state:
            self.state.execute("UPDATE oracle_responses SET response_json='{}'")
        with self.assertRaisesRegex(ToolError, 'identity does not match'):
            restore_oracle_evidence(destination, self.root / 'evidence.sqlite', metadata, server)

    def test_repeated_captures_store_one_payload_and_preserve_all_ordered_operations(self):
        oracle = InvocationOracle(self.client, self.state)
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, oracle)
        arguments = {'project_path': str(self.root), 'query': 'Example', 'scope': 'project_files'}
        with self.state:
            for _ in range(100):
                fixture.paginated('first', 'ide_find_class', arguments, 'classes')
        self.client.call.assert_called_once()
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 1)
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages').fetchone()[0], 100)
        stored = StoredOracle(self.state, 'first')
        for _ in range(100):
            self.assertEqual(stored.call('ide_find_class', arguments), self.client.call.return_value)
        stored.assert_consumed()
        summary = oracle.metrics.summary()
        self.assertEqual(summary['oracle.memory_hit']['count'], 99)
        self.assertEqual(summary['mcp.tool.ide_find_class']['count'], 1)

    def test_capped_broad_navigation_refines_before_requesting_unused_cursor_pages(self):
        # On the real large target the broad prefix returned 500 rows and a
        # cursor; collecting more pages failed before name refinement ran.
        for tool, field in [('ide_find_symbol', 'symbols'), ('ide_find_class', 'classes'),
                            ('ide_find_file', 'files')]:
            with self.subTest(tool=tool):
                self.client.reset_mock()
                self.client.call.side_effect = [
                    {field: [{'name': 'Other'}] * 500, 'hasMore': True, 'nextCursor': 'unused'},
                    AssertionError('capped broad answer must not be paginated'),
                ]
                fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, self.client)
                with self.assertRaises(SearchCollectionCap):
                    fixture.paginated('first', tool, {'query': 'E'}, field)
                self.client.call.assert_called_once()

    def test_symbol_refinement_uses_only_the_complete_narrow_answer(self):
        exact = {'name': 'Example', 'file': 'Example.java', 'line': 1, 'kind': 'CLASS'}
        self.client.call.side_effect = [
            {'symbols': [{'name': 'Unrelated'}] * 500, 'hasMore': True, 'nextCursor': 'unused'},
            {'symbols': [exact], 'hasMore': False},
        ]
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, self.client)
        self.assertEqual(fixture.oracle_symbols({'id': 'first'}, 'Example'), [exact])
        self.assertEqual([call.args[1] for call in self.client.call.call_args_list], [
            {'project_path': str(self.root), 'query': query, 'language': 'Java',
             'scope': 'project_files', 'includeGenerated': False, 'pageSize': 500}
            for query in ('E', 'Ex')])

    def test_bounded_prefix_proof_is_reused_only_as_a_partition_trigger(self):
        self.client.call.return_value = {
            'symbols': [{'name': 'Unrelated'}] * 500, 'hasMore': True, 'nextCursor': 'never-used'}
        oracle = InvocationOracle(self.client, self.state)
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, oracle)
        for check_id in ('first', 'second'):
            with self.assertRaises(SearchCollectionCap):
                fixture.paginated(check_id, 'ide_find_symbol', {'query': 'E'}, 'symbols')
        self.client.call.assert_called_once()
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages').fetchone()[0], 2)
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 1)

    def test_usable_cursor_answers_are_not_cached(self):
        self.client.call.return_value = {
            'symbols': [{'name': 'Example'}] * 499, 'hasMore': True, 'nextCursor': 'live'}
        oracle = InvocationOracle(self.client, self.state)
        for _ in range(2):
            oracle.call('ide_find_symbol', {'query': 'E'})
        self.assertEqual(self.client.call.call_count, 2)
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_cache').fetchone()[0], 0)

    def test_definition_scope_probe_reuses_reply_and_preserves_both_operations(self):
        response = {'file': 'Example.java', 'line': 1, 'symbolName': 'Example'}
        self.client.call.return_value = response
        args = {'project_path': str(self.root), 'language': 'Java', 'symbol': 'fixture.Example'}
        for check in ('first', 'second'):
            oracle = InvocationOracle(self.client, self.state)
            result = oracle.call('ide_find_definition', args)
            self.assertEqual(result, response)
            with self.state:
                oracle.store.page(check, 0, 'ide_find_definition', args, result)
        self.client.call.assert_called_once_with('ide_find_definition', args)
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages').fetchone()[0], 2)
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 1)

    def test_incomplete_definition_is_retried(self):
        complete = {'file': 'Example.java', 'line': 1, 'symbolName': 'Example'}
        self.client.call.side_effect = [{**complete, 'incomplete': True}, complete]
        args = {'project_path': str(self.root), 'language': 'Java', 'symbol': 'fixture.Example'}
        oracle = InvocationOracle(self.client, self.state)
        self.assertTrue(oracle.call('ide_find_definition', args)['incomplete'])
        self.assertEqual(oracle.call('ide_find_definition', args), complete)
        self.assertEqual(oracle.call('ide_find_definition', args), complete)
        self.assertEqual(self.client.call.call_count, 2)

    def test_memory_hits_do_not_reparse_json_and_replies_cannot_be_mutated(self):
        oracle = InvocationOracle(self.client, self.state)
        response = oracle.call('ide_find_class', {'query': 'Example'})
        with patch('audit.json.loads', side_effect=AssertionError('unnecessary JSON parse')):
            self.assertIs(oracle.call('ide_find_class', {'query': 'Example'}), response)
        with self.assertRaises(TypeError):
            response['classes'][0]['name'] = 'corrupted'
        with self.assertRaises(TypeError):
            response['classes'].append({})

    def test_memory_eviction_falls_back_to_disk_without_another_mcp_call(self):
        oracle = InvocationOracle(self.client, self.state, max_entries=1)
        first = oracle.call('ide_find_class', {'query': 'Example'})
        oracle.call('ide_find_class', {'query': 'Other'})
        self.assertEqual(oracle.call('ide_find_class', {'query': 'Example'}), first)
        self.assertEqual(self.client.call.call_count, 2)
        self.assertLessEqual(len(oracle.memory.entries), 1)

    def test_byte_budget_disables_oversize_memory_entries_without_losing_disk_evidence(self):
        oracle = InvocationOracle(self.client, self.state, max_bytes=100)
        for _ in range(2):
            oracle.call('ide_find_class', {'query': 'Example'})
        self.assertEqual(oracle.memory.bytes, 0)
        self.client.call.assert_called_once()
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 1)

    def test_different_scopes_and_different_answers_are_not_merged(self):
        store = OracleStore(self.state)
        response = {'classes': []}
        with self.state:
            store.page('first', 0, 'ide_find_class', {'scope': 'project_files'}, response)
            store.page('first', 1, 'ide_find_class', {'scope': 'libraries'}, response)
            store.page('first', 2, 'ide_find_class', {'scope': 'libraries'}, {'classes': [{'name': 'Other'}]})
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 3)

    def test_cache_reset_keeps_captured_evidence_but_forces_fresh_mcp_requests(self):
        oracle = InvocationOracle(self.client, self.state)
        reply = oracle.call('ide_find_class', {'query': 'Example'})
        with self.state:
            oracle.store.page('first', 0, 'ide_find_class', {'query': 'Example'}, reply)
            self.state.execute('DELETE FROM invocation_cache')
        InvocationOracle(self.client, self.state).call('ide_find_class', {'query': 'Example'})
        self.assertEqual(self.client.call.call_count, 2)
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages').fetchone()[0], 1)

    def test_rollback_drops_only_uncommitted_page_links(self):
        store = OracleStore(self.state)
        with self.state:
            store.page('first', 0, 'ide_find_class', {}, {'classes': []})
            self.state.execute("UPDATE checks SET status='complete',verdict='pass' WHERE id='first'")
        store.page('second', 0, 'ide_find_class', {}, {'classes': []})
        self.state.rollback()
        self.assertEqual(self.state.execute('SELECT check_id FROM pages').fetchall()[0][0], 'first')
        self.assertEqual(self.state.execute('SELECT count(*) FROM pages').fetchone()[0], 1)

    def test_legacy_capture_tables_remain_readable_without_migration(self):
        legacy = connect(self.root / 'legacy.sqlite')
        self.addCleanup(legacy.close)
        legacy.executescript('CREATE TABLE checks(id TEXT,feature TEXT); CREATE TABLE pages(check_id TEXT,page INTEGER,request_json TEXT,response_json TEXT,tool TEXT);')
        with legacy:
            legacy.execute("INSERT INTO checks VALUES ('case','class')")
            legacy.execute('INSERT INTO pages VALUES (?,?,?,?,?)', ('case', 0, '{}', '{"classes":[]}', 'ide_find_class'))
        oracle = StoredOracle(legacy, 'case')
        self.assertEqual(oracle.call('ide_find_class', {}), {'classes': []})
        oracle.assert_consumed()

    def test_http_and_json_timings_do_not_contain_queries_or_payloads(self):
        metrics = Metrics(self.state)
        client = StreamableHttpMcpClient('http://example.invalid', metrics=metrics)
        response = Mock()
        response.headers = {'Content-Type': 'application/json'}
        response.read.return_value = canonical_json({'jsonrpc': '2.0', 'id': 1, 'result': {
            'content': [{'type': 'text', 'text': '{"classes":[{"name":"SECRET"}]}'}]}}).encode()
        transport = Mock()
        transport.__enter__ = Mock(return_value=response)
        transport.__exit__ = Mock(return_value=False)
        with patch('common.urllib_request.urlopen', return_value=transport):
            client.call('ide_find_class', {'query': 'SECRET'})
        summary = metrics.summary()
        self.assertEqual(summary['mcp.http']['count'], 1)
        self.assertEqual(summary['mcp.payload_decode']['count'], 1)
        self.assertNotIn('SECRET', json.dumps(summary))

    def test_bounded_prefetch_keeps_sqlite_on_the_owner_thread_and_replay_in_demand_order(self):
        gate = threading.Barrier(2)
        lock = threading.Lock()
        concurrency = {'active': 0, 'peak': 0}

        def reply(tool, arguments):
            with lock:
                concurrency['active'] += 1
                concurrency['peak'] = max(concurrency['peak'], concurrency['active'])
            gate.wait(timeout=2)
            with lock:
                concurrency['active'] -= 1
            return {'classes': [{'name': arguments['query']}]}

        self.client.parallel_safe = True
        self.client.call.side_effect = reply
        oracle = InvocationOracle(self.client, self.state)
        requests = [{'query': name} for name in ('A', 'B', 'C', 'D')]
        oracle.prefetch('ide_find_class', requests, workers=2)
        self.assertEqual(concurrency['peak'], 2)
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, oracle)
        with self.state:
            for arguments in reversed(requests):
                fixture.paginated('first', 'ide_find_class', arguments, 'classes')
        self.assertEqual(self.client.call.call_count, 4)
        stored = StoredOracle(self.state, 'first')
        for arguments in reversed(requests):
            self.assertEqual(stored.call('ide_find_class', arguments)['classes'][0]['name'], arguments['query'])
        stored.assert_consumed()

    def test_prefetch_refills_an_idle_worker_before_a_slow_peer_finishes(self):
        first_started = threading.Event()
        next_started = threading.Event()

        def reply(tool, arguments):
            continued = True
            if arguments['query'] == 'A':
                first_started.set()
                continued = next_started.wait(timeout=2)
            elif arguments['query'] == 'B':
                self.assertTrue(first_started.wait(timeout=2))
            else:
                next_started.set()
            return {'classes': [{'name': arguments['query']}], 'continued': continued}

        self.client.parallel_safe = True
        self.client.call.side_effect = reply
        oracle = InvocationOracle(self.client, self.state)
        requests = [{'query': name} for name in ('A', 'B', 'C')]
        oracle.prefetch('ide_find_class', iter(requests), workers=2)
        self.assertTrue(oracle.call('ide_find_class', requests[0])['continued'])
        self.assertEqual(self.client.call.call_count, 3)
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], 3)

    def test_streamed_prefetch_retains_every_reply_with_bounded_lookahead(self):
        self.client.parallel_safe = True
        self.client.call.side_effect = lambda tool, arguments: {'classes': [{'name': arguments['query']}]}
        oracle = InvocationOracle(self.client, self.state)
        requests = [{'query': f'PublicProbe{index}'} for index in range(37)]

        def streamed_requests():
            for produced, arguments in enumerate(requests, 1):
                captured = self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0]
                self.assertLessEqual(produced - captured, 4)
                yield arguments

        oracle.prefetch('ide_find_class', streamed_requests())
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_responses').fetchone()[0], len(requests))
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, oracle)
        for arguments in reversed(requests):
            fixture.paginated('first', 'ide_find_class', arguments, 'classes')
        stored = StoredOracle(self.state, 'first')
        for arguments in reversed(requests):
            self.assertEqual(stored.call('ide_find_class', arguments),
                             {'classes': [{'name': arguments['query']}]})
        stored.assert_consumed()
        oracle.prefetch('ide_find_class', iter(requests))
        self.assertEqual(self.client.call.call_count, len(requests))

    def test_prefetch_rejects_mutations_cursors_and_unbounded_worker_counts(self):
        oracle = InvocationOracle(self.client, self.state)
        from common import ToolError
        for tool, requests, workers in [('write_file', [{}], 2), ('ide_find_class', [{}], 5),
                                        ('ide_find_class', [{'cursor': 'next'}], 2)]:
            with self.subTest(tool=tool, workers=workers):
                with self.assertRaises(ToolError):
                    oracle.prefetch(tool, requests, workers=workers)
        self.client.call.assert_not_called()

    def test_prefetch_does_not_hide_stale_responses_with_an_unrecorded_retry(self):
        self.client.parallel_safe = True
        self.client.call.return_value = {'symbols': [], 'stale': True}
        for workers in (1, 2):
            with self.subTest(workers=workers):
                self.client.reset_mock()
                oracle = InvocationOracle(self.client, self.state)
                with self.assertRaisesRegex(Unsupported, 'stale'):
                    oracle.prefetch('ide_find_symbol', [{'query': 'A'}], workers=workers)
                self.client.call.assert_called_once()
        self.assertEqual(self.state.execute('SELECT count(*) FROM oracle_cache').fetchone()[0], 0)

    def test_outline_does_not_query_literals_but_keeps_dollar_and_unicode_identifiers(self):
        (self.root / 'Example.java').write_text('class Example { int $0 = 123; int Ⅷvalue = 0xFF; }')
        self.client.call.return_value = {'symbols': []}
        fixture = Fixture(self.root, self.root / 'binary', self.root / 'index', self.state, self.client)
        fixture.cli = Mock(return_value={'symbols': []})
        fixture.outline_check({'id': 'first', 'subject': 'Example.java'})
        queries = [call.args[1]['query'] for call in self.client.call.call_args_list]
        self.assertTrue(all(not query[0].isdigit() for query in queries))
        self.assertIn('$', queries)
        self.assertIn('Ⅷ', queries)

    def test_parallel_http_requests_have_distinct_ids_and_thread_safe_metrics(self):
        from concurrent.futures import ThreadPoolExecutor
        metrics = Metrics(self.state)
        client = StreamableHttpMcpClient('http://example.invalid', metrics=metrics)
        ids, lock = [], threading.Lock()

        class Response:
            headers = {'Content-Type': 'application/json'}
            def __init__(self, request):
                self.request = json.loads(request.data)
                with lock:
                    ids.append(self.request['id'])
            def read(self, size=-1):
                body = canonical_json({'id': self.request['id'], 'result': {}}).encode()
                return body if size < 0 else body[:size]
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        with patch('common.urllib_request.urlopen', side_effect=lambda request, **kwargs: Response(request)):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda _: client.send('tools/list'), range(32)))
        self.assertEqual(sorted(ids), list(range(1, 33)))
        self.assertEqual(metrics.summary()['mcp.http']['count'], 32)


if __name__ == '__main__':
    unittest.main()
