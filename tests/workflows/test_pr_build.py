"""The aggregate PR check must not lose either parent's test jobs on merge."""
from pathlib import Path
from io import BytesIO
import runpy
import tarfile
import unittest

import yaml


class PrBuildTest(unittest.TestCase):
    def test_matrix_recipes_and_discovery_have_separate_runners(self):
        root = Path(__file__).resolve().parents[2]
        raw = (root / '.github/workflows/build.yml').read_text()
        keys = [key.value for key, _ in yaml.compose(raw).value]
        self.assertEqual(len(set(keys)), len(keys))
        jobs = yaml.load(raw, Loader=yaml.BaseLoader)['jobs']
        matrix = jobs['build']
        self.assertEqual(matrix['strategy']['matrix']['mongodb'], ['4.2.24', '6.0.13'])
        matrix_run = '\n'.join(step.get('run', '') for step in matrix['steps'])
        self.assertIn('api-cache-tests tests/cache ', matrix_run)
        recipes = jobs['release-recipes']['steps']
        self.assertEqual(recipes[0]['with']['fetch-depth'], '0')
        runs = [step.get('run', '') for step in recipes]
        for index, command in enumerate(('docker build -t bitcoin-vault-api-ci',
                                         'test_pr_recipes.sh', 'unittest discover',
                                         'tests/run_daemon_recovery.py'), 1):
            self.assertIn(command, runs[index])
        required = jobs['build-required']
        self.assertEqual(required['name'], 'build')
        self.assertEqual(set(required['needs']), {'build', 'release-recipes'})
        step, = required['steps']
        self.assertIn('needs.build.result', step['env']['MATRIX_RESULT'])
        self.assertIn('needs.release-recipes.result', step['env']['RECIPES_RESULT'])
        self.assertEqual(step['run'], 'test "$MATRIX_RESULT" = success && test "$RECIPES_RESULT" = success')

    def test_vault_mongo_suite_is_in_standalone_packet_not_cache_matrix(self):
        root = Path(__file__).resolve().parents[2]
        runner = runpy.run_path(str(root / 'tests/run_daemon_recovery.py'))
        with tarfile.open(fileobj=BytesIO(runner['sources'](None))) as packet:
            case = 'test_vault_journal_mongo.py'
            self.assertEqual(packet.extractfile(case).read(), (root / 'tests' / case).read_bytes())
        self.assertFalse((root / 'tests/cache' / case).exists())
