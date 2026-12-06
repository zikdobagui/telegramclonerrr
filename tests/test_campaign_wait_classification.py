import json
import tempfile
import unittest
from pathlib import Path

from telethon.errors import AuthKeyDuplicatedError, PeerFloodError, FloodWaitError
from group_campaigns import place_session_on_wait, session_wait_details, session_wait_until


class SessionWaitClassificationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def test_invalid_authorization_deadline_is_not_presented_as_recovery(self):
        place_session_on_wait(self.directory, 'one', AuthKeyDuplicatedError(None))
        detail = session_wait_details(self.directory, ['one'])[0]
        self.assertTrue(detail['requires_review'])
        self.assertIn('Reconectar', detail['review_label'])
        self.assertIn('não recupera', detail['review_label'])
        self.assertIsNotNone(session_wait_until(self.directory, 'one'))

    def test_spam_restriction_has_no_promised_release_date(self):
        place_session_on_wait(self.directory, 'one', PeerFloodError(None))
        detail = session_wait_details(self.directory, ['one'])[0]
        self.assertTrue(detail['requires_review'])
        self.assertIn('@SpamBot', detail['review_label'])
        self.assertIn('sem prazo de liberação', detail['review_label'])
        with open(Path(self.directory) / 'session_floods.json', encoding='utf-8') as source:
            self.assertIsInstance(json.load(source)['one'], str)

    def test_telegram_floodwait_keeps_its_actual_retry_deadline(self):
        until = place_session_on_wait(self.directory, 'one', FloodWaitError(None, capture=90))
        detail = session_wait_details(self.directory, ['one'])[0]
        self.assertFalse(detail['requires_review'])
        self.assertEqual(detail['until'], until.timestamp())
        self.assertEqual(detail['kind'], 'FloodWaitError')
