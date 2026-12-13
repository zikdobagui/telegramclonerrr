import unittest
from concurrent.futures import ThreadPoolExecutor

from extraction_state import ExtractionState


class ExtractionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.state = ExtractionState()
        self.process = dict(id='job-1', type='extraction', status='running', current=0, total=3)
        self.state.record('alice', 'process_update', self.process)

    def test_reloaded_client_recovers_progress_and_logs(self):
        self.state.record('alice', 'extract_log', dict(message='Grupo iniciado', type='info'))
        self.state.record('alice', 'process_update', dict(self.process, current=2))
        snapshot = self.state.snapshot('alice')
        self.assertEqual(snapshot['process']['current'], 2)
        self.assertEqual(snapshot['logs'][0]['message'], 'Grupo iniciado')
        snapshot['logs'].clear()
        self.assertEqual(len(self.state.snapshot('alice')['logs']), 1)

    def test_accounts_are_isolated(self):
        self.assertIsNone(self.state.snapshot('bob'))
        self.state.record('bob', 'process_update', dict(self.process, id='bob-job'))
        self.state.record('bob', 'extract_log', dict(message='private'))
        self.assertEqual(self.state.snapshot('alice')['logs'], [])

    def test_completion_and_failure_survive_client_disconnect(self):
        for status in ('completed', 'error', 'cancelled'):
            self.state.record('alice', 'process_update', dict(self.process, status=status))
            self.assertEqual(self.state.snapshot('alice')['process']['status'], status)

    def test_new_extraction_replaces_old_logs(self):
        self.state.record('alice', 'extract_log', dict(message='old'))
        self.state.record('alice', 'process_update', dict(self.process, id='job-2'))
        self.assertEqual(self.state.snapshot('alice')['logs'], [])

    def test_parallel_group_logs_are_bounded_and_sequenced(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n: self.state.record('alice', 'extract_log', dict(message=str(n))), range(300)))
        snapshot = self.state.snapshot('alice')
        self.assertEqual(len(snapshot['logs']), 200)
        sequences = [item['sequence'] for item in snapshot['logs']]
        self.assertEqual(sequences, sorted(set(sequences)))
        self.assertEqual(snapshot['revision'], 301)


if __name__ == '__main__':
    unittest.main()
