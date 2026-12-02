"""Exercise the real changed functions without connecting to a database."""
import ast
import hashlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock, patch

ROOT = Path('/app') if Path('/app/daemon.py').exists() else Path(__file__).resolve().parents[1] / 'src'


def load_functions(path, names, assignments=()):
    tree = ast.parse(path.read_text())
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            nodes.append(node)
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in assignments for t in node.targets
        ):
            nodes.append(node)
    return compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), str(path), 'exec')


class WarmIngestTest(unittest.TestCase):
    def run_ingest(self, flag=None, count=12, fail=False):
        events = []
        analyzer = Mock()
        analyzer.max_block_number.return_value = 10

        def insert(block, new, deleted, before_write=None):
            if before_write is not None:
                before_write()
            block = block['height']
            events.append(('insert', block))
            analyzer.max_block_number.return_value = block
            new[block] = 'utxo'
            if fail:
                raise RuntimeError('injected import failure')

        def warm(name):
            return lambda *args: events.append(('warm', name, args))

        analyzer.piechart_data.side_effect = warm('pie')
        analyzer.mining_difficulty.side_effect = warm('difficulty')
        analyzer.transaction_volume.side_effect = warm('volume')
        cache = Mock()
        cache.get_update_state.return_value = SimpleNamespace(generation='initial', ready=True)
        cache.try_begin_update.return_value = 'next'
        cache.finish_verification.return_value = True

        def tip():
            h = analyzer.max_block_number()
            return count, SimpleNamespace(height=h, hash=str(h))

        ns = {
            'os': os, 'analyzer': analyzer, 'get_block_count': lambda: count,
            '_verify_stored_tip': tip, 'query_cache': cache, 'RPCError': RuntimeError,
            '_NonCanonicalTip': ValueError, '_PollReadError': RuntimeError,
            'BlockLookupError': ConnectionError, '_GenerationLost': LookupError,
            'get_block': lambda i: dict(height=i, hash=str(i), previousblockhash=str(i-1)),
            'insert_block': insert,
            'update_analyzer': lambda: events.append(('update_analyzer',)),
            'update_addresses': lambda n, d: events.append(('addresses', dict(n), dict(d))),
            'logging': Mock(),
        }
        code = load_functions(ROOT / 'daemon.py',
                              ['_crop_params', 'period_to_block_range_and_interval', '_poll_read',
                               '_verify_completed_update', 'update_blockchain'],
                              ['MAX_CHUNK_SIZE', 'period_block_map', 'PREWARM_ALL_STATS'])
        with patch.dict(os.environ, {}, clear=True):
            if flag is not None:
                os.environ['PREWARM_ALL_STATS'] = flag
            exec(code, ns)
            if fail:
                with self.assertRaises(RuntimeError):
                    ns['update_blockchain']()
            else:
                ns['update_blockchain']()
        return events, ns

    def test_disable_preserves_ingestion_and_short_period_warming(self):
        enabled, _ = self.run_ingest()
        disabled, _ = self.run_ingest('false')
        self.assertEqual([e for e in enabled if e[0] != 'warm'],
                         [e for e in disabled if e[0] != 'warm'])
        self.assertEqual([e[1] for e in disabled if e[0] == 'insert'], [11, 12])
        self.assertEqual(sum(e[0] == 'warm' for e in enabled), 7)
        self.assertEqual(sum(e[0] == 'warm' for e in disabled), 5)
        address_pos = next(i for i, e in enumerate(disabled) if e[0] == 'addresses')
        self.assertTrue(all(i > address_pos for i, e in enumerate(disabled) if e[0] == 'warm'))

    def test_no_new_blocks_does_not_warm(self):
        events, _ = self.run_ingest('false', count=10)
        self.assertFalse(any(e[0] in ['insert', 'warm'] for e in events))

    def test_failed_import_never_warms(self):
        events, _ = self.run_ingest('false', fail=True)
        self.assertFalse(any(e[0] == 'warm' for e in events))

    def test_false_values_and_default_enabled(self):
        for value in ['false', '0', 'no', ' FALSE ']:
            self.assertFalse(self.run_ingest(value)[1]['PREWARM_ALL_STATS'])
        self.assertTrue(self.run_ingest()[1]['PREWARM_ALL_STATS'])
        self.assertTrue(self.run_ingest('true')[1]['PREWARM_ALL_STATS'])


class CacheReadTest(unittest.TestCase):
    def make(self, hit):
        entries = Mock()
        entry = Mock()
        entry.result = [{'cached': True}]
        entries.objects.return_value.first.return_value = entry if hit == 1 else None
        collection = Mock()
        collection._document._meta = {'id_field': 'hash'}
        collection._collection.read_preference = 'primary'
        collection._collection.full_name = 'db.block'
        collection.aggregate.return_value = [{'computed': True}]
        # Exercise the real v2 hit/miss path. The Mongo suite verifies the BSON
        # encoder, unique _id and TTL index with the actual drivers.
        gen = Mock(return_value='initial')
        encode = Mock(side_effect=lambda payload: json.dumps(payload).encode())
        ns = {'os': os, 'ReadPreference': SimpleNamespace(PRIMARY='primary'),
              '_generation_or_none': gen, 'BSON': SimpleNamespace(encode=encode),
              'QueryCacheEntry': entries, 'datetime': datetime, 'timedelta': timedelta,
              'CACHE_TTL_SECONDS': 3600, 'hashlib': hashlib, 'logging': logging,
              'PyMongoError': RuntimeError, 'OperationError': ValueError}
        exec(load_functions(ROOT / 'db' / 'query_cache.py', ['execute']), ns)
        db_ns = {'query_cache': SimpleNamespace(execute=ns['execute']),
                 'OperationFailure': RuntimeError,
                 'get_cache': Mock(side_effect=AssertionError('legacy cache lookup'))}
        exec(load_functions(ROOT / 'db' / 'db.py', ['execute_query']), db_ns)
        return db_ns['execute_query'], entries, gen, collection, encode

    def test_hit_uses_one_indexed_lookup_and_no_write(self):
        f, entries, gen, c, encode = self.make(1)
        self.assertEqual(f([], c, type='x', params=[1]), [{'cached': True}])
        entries.objects.assert_called_once()
        self.assertEqual(len(entries.objects.call_args.kwargs['id']), 64)
        entries.objects.return_value.first.assert_called_once()
        entries.objects.return_value.update_one.assert_not_called()
        c.aggregate.assert_not_called()

    def test_miss_computes_once_and_upserts_under_the_lookup_key(self):
        f, entries, gen, c, encode = self.make(0)
        self.assertEqual(f([], c, type='x', params=[1]), [{'computed': True}])
        c.aggregate.assert_called_once_with([])
        lookup, write = entries.objects.call_args_list
        self.assertEqual(write.kwargs['id'], lookup.kwargs['id'])
        self.assertTrue(entries.objects.return_value.update_one.call_args.kwargs['upsert'])

    def test_legacy_duplicates_are_not_consulted(self):
        f, entries, gen, c, _ = self.make(0)
        self.assertEqual(f([], c, type='x', params=[]), [{'computed': True}])
        c.aggregate.assert_called_once()

    def test_queries_without_cache_metadata_are_unchanged(self):
        f, entries, gen, c, _ = self.make(1)
        self.assertEqual(f([], c), [{'computed': True}])
        entries.objects.assert_not_called()
        gen.assert_not_called()

    def test_chart_key_contains_full_ordered_bounds(self):
        f, entries, gen, c, encode = self.make(1)
        for params in ([6, 1, 9000], (144, 4670, 9000), [1, 6, 9000]):
            self.assertEqual(f([], c, type='miningdifficulty', params=params), [{'cached': True}])
            self.assertEqual(encode.call_args.args[0], dict(
                generation='initial', collection='db.block', type='miningdifficulty',
                pipeline=[], params=params))
        self.assertEqual(len({call.kwargs['id'] for call in entries.objects.call_args_list}), 3)

    def test_non_chart_keys_preserve_typed_params(self):
        f, entries, gen, c, encode = self.make(1)
        for params in ([], [1], [1, 2], [1, 2, 3, 4], [1, '2', 3], [True, 2, 3], None):
            self.assertEqual(f([], c, type='custom', params=params), [{'cached': True}])
            self.assertEqual(encode.call_args.args[0]['params'], params)

    def test_hit_overlapping_handoff_is_recomputed_but_not_saved(self):
        f, entries, gen, c, _ = self.make(1)
        gen.side_effect = ['initial', None, None]
        self.assertEqual(f([], c, type='x', params=[]), [{'computed': True}])
        entries.objects.return_value.update_one.assert_not_called()

    def test_secondary_and_verify_only_readers_do_not_consult_or_write_cache(self):
        for preference, mode in [('secondary', 'manage'), ('primary', 'verify')]:
            f, entries, gen, c, _ = self.make(1)
            c._collection.read_preference = preference
            with patch.dict(os.environ, {'API_BLOCK_INDEX_MODE': mode}):
                self.assertEqual(f([], c, type='x', params=[]), [{'computed': True}])
            entries.objects.assert_not_called()
            gen.assert_not_called()

    def test_existence_check_does_not_materialize_the_full_document(self):
        class Collection:
            _document = type('Document', (), {'_meta': {'id_field': 'hash'}})

            def __bool__(self):
                raise AssertionError('unprojected truthiness would load the large block')

            def only(self, field):
                if field != 'hash':
                    raise AssertionError('expected the primary key projection')
                return True

            def aggregate(self, *pipeline):
                return [{'value': 7}]

        f, q, e, c, m = self.make(1)
        self.assertEqual(f([], Collection()), [{'value': 7}])

    def test_empty_collection_preserves_defaults_and_errors(self):
        f, q, e, c, m = self.make(1)
        c.only.return_value = False
        self.assertEqual(f([], c, default=[{'height': -1}]), [{'height': -1}])
        c.aggregate.assert_not_called()
        with self.assertRaisesRegex(Exception, 'empty collection'):
            f([], c)

    def test_none_collection_preserves_defaults_and_errors(self):
        f, q, e, c, m = self.make(1)
        self.assertEqual(f([], None, default=[]), [])
        with self.assertRaisesRegex(Exception, 'empty collection'):
            f([], None)


if __name__ == '__main__':
    unittest.main(verbosity=2)
