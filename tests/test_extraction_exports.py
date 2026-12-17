"""Export integrity, latest-run API and Telegram visibility permissions; no live accounts."""
import ast
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from flask import Flask, jsonify
from data_store import load_json_file
from extractor import MemberExtractor

ROOT = Path(__file__).resolve().parents[1]


class ExportIntegrityTests(unittest.TestCase):
    def test_14000_unique_members_replace_old_export_and_match_all_batches(self):
        with tempfile.TemporaryDirectory() as folder:
            extractor = MemberExtractor(1, 'test', folder)
            extractor.export_to_file([{'id': -1}], 'old')
            files = []
            for number, ids in enumerate([range(1, 8001), range(7001, 14001)]):
                members = [{'id': member_id} for member_id in ids]
                name = f'group-{number}.json'
                Path(folder, name).write_text(json.dumps({'members': members, 'total_members': len(members)}))
                files.append({'filename': name, 'total_members': len(members)})
            members, records = extractor.export_group_files_to_file(files, timestamp='20261217_120000')
            complete = json.loads(Path(folder, 'members_export.json').read_text())
            self.assertEqual(records, 15000)
            self.assertEqual(len(members), 14000)
            self.assertEqual(complete['total_members'], len(complete['members']))
            self.assertEqual({m['id'] for m in complete['members']}, set(range(1, 14001)))
            batches, _ = extractor.export_batches_to_files(members, 'list', 3)
            saved = [json.loads(Path(item['path']).read_text()) for item in batches]
            self.assertEqual(sum(len(item['members']) for item in saved), 14000)
            self.assertTrue(all(item['total_members'] == len(item['members']) for item in saved))

    def test_inconsistent_group_count_does_not_replace_complete_export(self):
        with tempfile.TemporaryDirectory() as folder:
            extractor = MemberExtractor(1, 'test', folder)
            extractor.export_to_file([{'id': 99}], 'old')
            Path(folder, 'bad.json').write_text(json.dumps({'members': [{'id': 1}], 'total_members': 14000}))
            with self.assertRaisesRegex(ValueError, 'inconsistente'):
                extractor.export_group_files_to_file([{'filename': 'bad.json', 'total_members': 14000}], timestamp='20261217_120000')
            self.assertEqual(load_json_file(Path(folder, 'members_export.json'), {})['members'], [{'id': 99}])


class LatestRunTests(unittest.TestCase):
    def test_latest_run_keeps_its_groups_and_batches_only(self):
        # Load the actual Flask handler without starting the application's workers.
        tree = ast.parse((ROOT / 'app.py').read_text(encoding='utf-8'))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'list_batch_files')
        function.decorator_list = []
        with tempfile.TemporaryDirectory() as folder:
            namespace = dict(os=os, re=re, json=json, jsonify=jsonify, load_json_file=load_json_file,
                             get_user_paths=lambda: {'data_dir': folder})
            exec(compile(ast.Module(body=[function], type_ignores=[]), 'app.py', 'exec'), namespace)
            for timestamp in ['20261216_120000', '20261217_120000']:
                Path(folder, f'members_export_lote_1_de_1_{timestamp}.json').write_text('{}')
                Path(folder, f'members_export_lista_index_{timestamp}.json').write_text(json.dumps({'files': [], 'total_members': 0}))
            app = Flask(__name__)
            with app.test_request_context():
                payload = namespace['list_batch_files']().get_json()
                self.assertEqual([x['timestamp'] for x in payload['extractions']], ['20261217_120000'])
                self.assertEqual([x['timestamp'] for x in payload['list_extractions']], ['20261217_120000'])
                # An unsplit extraction must not expose batches from a previous run.
                Path(folder, 'members_export.json').write_text(json.dumps({'extraction_timestamp': '20261217_130000'}))
                payload = namespace['list_batch_files']().get_json()
                self.assertEqual(payload['extractions'], [])
                self.assertEqual(payload['list_extractions'], [])


class HiddenMembersTests(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_list_requires_permission(self):
        from telethon.tl.types import Channel
        group = Channel(id=1, title='Test', photo=None, date=None)
        extractor = MemberExtractor(1, 'test')
        client = AsyncMock(return_value=SimpleNamespace(full_chat=SimpleNamespace(participants_hidden=True, can_view_participants=False)))
        with self.assertRaisesRegex(RuntimeError, 'não tem permissão'):
            await extractor._check_hidden_participants_access(client, group)
        client.return_value.full_chat.can_view_participants = True
        await extractor._check_hidden_participants_access(client, group)


if __name__ == '__main__':
    unittest.main()
