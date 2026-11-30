"""Exercise writer handoff ordering with the actual source and no database."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_io_relief import ROOT, load_functions


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.states = Mock()
        self.ns = {'_mode_state': lambda: self.states}
        exec(load_functions(ROOT / 'db' / 'query_cache.py',
                            ['enter_journal_mode', 'leave_journal_mode'],
                            ['STATE_ID', 'JOURNAL_GENERATION']), self.ns)
        self.marker = dict(_id='blockchain', generation='journal-bypass',
                           ready=False, writes_complete=False)

    def test_new_journal_and_restart_keep_bypass(self):
        self.states.find_one.side_effect = [None, self.marker]
        self.ns['enter_journal_mode']()
        self.ns['enter_journal_mode']()
        self.states.insert_one.assert_called_once_with(self.marker)
        self.states.replace_one.assert_not_called()

    def test_ready_generation_retired_before_replay_or_ingest(self):
        ready = dict(_id='blockchain', ready=True, generation='legacy')
        self.states.find_one.return_value = dict(ready, writes_complete=True, verification_height=7)
        self.states.replace_one.return_value.matched_count = 1
        cache = SimpleNamespace(enter_journal_mode=self.ns['enter_journal_mode'])
        journal = Mock()
        journal.apply_pending.side_effect = ValueError('fixture replay stopped')
        self.ns.update(query_cache=cache, block_recovery=journal)
        exec(load_functions(ROOT / 'daemon.py', ['update_with_journal']), self.ns)
        with self.assertRaisesRegex(ValueError, 'replay stopped'):
            self.ns['update_with_journal']()
        self.states.replace_one.assert_called_once_with(ready, self.marker)

        self.states.replace_one.return_value.matched_count = 0
        journal.reset_mock()
        with self.assertRaisesRegex(RuntimeError, 'generation changed'):
            self.ns['update_with_journal']()
        journal.apply_pending.assert_not_called()
        journal.ingest_block.assert_not_called()

    def test_neither_partial_nor_verifiable_legacy_batch_can_be_replaced(self):
        for complete in (False, True):
            self.states.find_one.return_value = dict(_id='blockchain', ready=False,
                                                     generation='legacy', writes_complete=complete)
            with self.assertRaisesRegex(RuntimeError, 'Unfinished'):
                self.ns['enter_journal_mode']()
        self.states.replace_one.assert_not_called()
        self.states.delete_one.assert_not_called()

    def test_legacy_releases_only_journal_marker_and_never_publishes(self):
        self.states.find_one.side_effect = [None, self.marker, self.marker]
        self.states.delete_one.return_value.deleted_count = 1
        self.ns['leave_journal_mode']()
        self.states.delete_one.assert_not_called()
        self.ns['leave_journal_mode']()
        self.states.delete_one.assert_called_once_with(self.marker)
        self.states.delete_one.return_value.deleted_count = 0
        with self.assertRaisesRegex(RuntimeError, 'marker changed'):
            self.ns['leave_journal_mode']()
        self.states.replace_one.assert_not_called()

    def test_legacy_guard_precedes_release_and_poll(self):
        journal, cache, poll = Mock(), Mock(), Mock()
        journal.require_legacy_compatible.side_effect = ValueError('outstanding vault reservation')
        ns = dict(os=os, try_to_connect=Mock(), block_recovery=journal, query_cache=cache,
                  update_analyzer=Mock(), update_blockchain=poll)
        exec(load_functions(ROOT / 'daemon.py', ['prepare_writer', 'run']), ns)
        with patch.dict(os.environ, {'DAEMON_RECOVERY_MODE': 'legacy'}):
            with self.assertRaisesRegex(ValueError, 'outstanding'):
                ns['run']()
        cache.leave_journal_mode.assert_not_called()
        poll.assert_not_called()
