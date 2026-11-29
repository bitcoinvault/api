from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
try:
    from db import reader_index as reader
    from pymongo.errors import OperationFailure
except ModuleNotFoundError as error:
    if error.name not in ('bson', 'pymongo', 'mongoengine'):
        raise
    reader = None


@unittest.skipUnless(reader, 'requires API runtime dependencies')
class ReaderIndexTests(unittest.TestCase):
    def setUp(self):
        reader.require_block_index.cache_clear()
        self.addCleanup(reader.require_block_index.cache_clear)
        self.models = []
        for name in ('Block', 'Address', 'UTXO'):
            model_patch = patch.object(reader, name)
            model = model_patch.start()
            self.addCleanup(model_patch.stop)
            model._meta = {}
            self.models.append(model)
        client_patch = patch.object(reader, 'MongoClient')
        self.make_client = client_patch.start()
        self.addCleanup(client_patch.stop)
        db = self.make_client.return_value.__enter__.return_value.get_default_database.return_value
        self.collection = db.__getitem__.return_value
        self.collection.read_preference = reader.ReadPreference.PRIMARY
        self.collection.name = 'block'
        self.ready = {'name': 'custom_height', 'key': {'height': 1}}

    def catalog(self, *rows):
        cursor = MagicMock()
        cursor.__enter__.return_value = rows
        self.collection.list_indexes.return_value = cursor

    def test_configure_does_not_connect_or_change_the_default(self):
        self.assertIsNone(reader.configure_block_index('manage'))
        with self.assertRaises(ValueError):
            reader.configure_block_index('other')
        for model in self.models:
            self.assertEqual(model._meta, {})
        self.assertIs(reader.configure_block_index('verify'), reader.require_block_index)
        for model in self.models:
            self.assertIs(model._meta['auto_create_index'], False)
            model._get_collection.assert_not_called()
        self.make_client.assert_not_called()

    def test_only_complete_visible_height_index_is_eligible(self):
        for row in ({}, {'key': {'height': -1}}, {'key': {'height': 1, 'hash': 1}},
                    {'sparse': True}, {'hidden': True}, {'partialFilterExpression': {}},
                    {'buildUUID': 'in-progress'}, {'collation': {'locale': 'en'}}):
            self.catalog(*([dict(self.ready, **row)] if row else []))
            with self.subTest(row=row), self.assertRaisesRegex(reader.ReaderIndexUnavailable, 'missing or unusable'):
                reader.require_block_index(100)
        self.collection.find_one.assert_not_called()

    def test_success_is_cached_per_worker_even_on_empty_collection(self):
        self.catalog(self.ready)
        self.collection.find_one.return_value = None
        for pid in (100, 100, 101):
            reader.require_block_index(pid)
        self.assertEqual(self.collection.list_indexes.call_count, 2)
        self.assertEqual(self.collection.find_one.call_count, 2)
        self.assertEqual(self.make_client.return_value.__exit__.call_count, 2)
        self.make_client.assert_called_with(reader.get_db_uri(), connect=False, retryReads=False,
                                            serverSelectionTimeoutMS=1500, connectTimeoutMS=1500,
                                            socketTimeoutMS=2500, waitQueueTimeoutMS=1500)
        self.collection.find_one.assert_called_with({}, {'_id': 0, 'height': 1},
                                                  hint='custom_height', sort=[('height', -1)], max_time_ms=2000)

    def test_failed_catalog_or_hint_is_not_cached(self):
        self.catalog(self.ready)
        self.collection.list_indexes.side_effect = OperationFailure('private error')
        with self.assertRaisesRegex(reader.ReaderIndexUnavailable, '^Cannot verify the block height index$'):
            reader.require_block_index(100)
        self.collection.list_indexes.side_effect = None
        self.collection.find_one.side_effect = OperationFailure('private error')
        with self.assertRaisesRegex(reader.ReaderIndexUnavailable, '^Cannot verify the block height index$'):
            reader.require_block_index(100)
        self.collection.find_one.side_effect = None
        reader.require_block_index(100)
        self.assertEqual(self.collection.list_indexes.call_count, 3)

    def test_replica_catalog_uses_the_same_preference_as_the_hinted_read(self):
        pref = reader.ReadPreference.SECONDARY
        self.collection.read_preference = pref
        command = self.collection.database.command
        for response, error in (({'id': 17, 'firstBatch': [self.ready]}, 'Cannot verify'),
                                ({'id': 0, 'firstBatch': []}, 'missing or unusable')):
            command.return_value = {'cursor': response}
            with self.assertRaisesRegex(reader.ReaderIndexUnavailable, error):
                reader.require_block_index(100)
        self.collection.find_one.assert_not_called()
        command.return_value = {'cursor': {'id': 0, 'firstBatch': [self.ready]}}
        reader.require_block_index(100)
        command.assert_called_with('listIndexes', 'block', cursor={'batchSize': 65},
                                   read_preference=pref, maxTimeMS=2000)
        self.collection.list_indexes.assert_not_called()
        self.collection.find_one.assert_called_once()
