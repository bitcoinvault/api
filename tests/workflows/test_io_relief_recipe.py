"""Static selective-overlay check. Run on the checkout, not inside the image."""
import shlex
import unittest
from pathlib import Path


class IoReliefRecipe(unittest.TestCase):
    def test_current_runtime_sources_are_copied_to_import_paths(self):
        root = Path(__file__).resolve().parents[2]
        copies = [shlex.split(line)[1:] for line in
                  (root / 'Dockerfile.io-relief').read_text().splitlines()
                  if line.startswith('COPY ')]
        for module in ('api.py', 'daemon.py', 'blockchain/rpc.py',
                       'blockchain/blockchain_analyzer.py', 'db/db.py',
                       'db/models.py', 'db/query_cache.py', 'db/reader_index.py',
                       'db/block_recovery.py'):
            with self.subTest(module=module):
                self.assertTrue((root / 'src' / module).is_file())
                self.assertEqual(copies.count(['src/' + module, '/app/' + module]), 1)


if __name__ == '__main__':
    unittest.main()
