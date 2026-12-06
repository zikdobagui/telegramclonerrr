import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from telethon.sessions import SQLiteSession
from telethon.crypto import AuthKey

from telegram_runtime import require_supported_telethon


class TelegramRuntimeTests(unittest.TestCase):
    def test_rejects_old_and_incompatible_versions_before_account_operations(self):
        for version in ('1.42.0', '1.45.0', '2.0.0', 'unknown'):
            with self.subTest(version=version), patch('telethon.__version__', version):
                with self.assertRaisesRegex(ValueError, 'requirements.txt'):
                    require_supported_telethon()
        with patch('telethon.__version__', '1.46.0'):
            require_supported_telethon()

    def test_supported_runtime_reopens_v8_session_without_losing_authentication(self):
        require_supported_telethon()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'example.session')
            session = SQLiteSession(path)
            session.set_dc(2, '149.154.167.51', 443)
            session.auth_key = AuthKey(bytes(range(256)))
            session.save()
            session.close()
            reopened = SQLiteSession(path)
            try:
                columns = reopened._conn.execute('PRAGMA table_info(sessions)').fetchall()
                self.assertEqual(len(columns), 6)
                self.assertEqual(reopened.dc_id, 2)
                self.assertEqual(reopened.auth_key.key, bytes(range(256)))
                reopened.takeout_id = 123
                reopened.save()
            finally:
                reopened.close()
