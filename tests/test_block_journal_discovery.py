"""Exercise the journal test module's optional import in a fresh interpreter."""
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys
import unittest


@unittest.skipUnless(all(find_spec(name) for name in ('bson', 'mongoengine', 'pymongo')),
                     'requires database dependencies to reach the RPC import')
class BlockJournalDiscoveryTests(unittest.TestCase):
    def test_missing_rpc_dependency_is_optional_only_without_integration_opt_in(self):
        journal_test = Path(__file__).with_name('test_block_journal.py').resolve()
        # Mask just requests; the production database modules still import normally.
        probe = """
import runpy, sys
sys.modules['requests'] = None
try:
    module = runpy.run_path(sys.argv[1])
except ModuleNotFoundError as error:
    if sys.argv[2] != 'required' or error.name != 'requests':
        raise
else:
    if sys.argv[2] != 'optional' or module['recovery'] is not None:
        raise AssertionError('unexpected journal discovery result')
"""
        for mode in ('optional', 'required'):
            with self.subTest(mode=mode):
                env = os.environ.copy()
                env.pop('DAEMON_RECOVERY_TEST_MONGO', None)
                if mode == 'required':
                    env['DAEMON_RECOVERY_TEST_MONGO'] = '1'
                result = subprocess.run([sys.executable, '-B', '-c', probe, str(journal_test), mode],
                                        env=env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
