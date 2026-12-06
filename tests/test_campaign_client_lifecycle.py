import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from group_campaigns import TelegramCampaignGateway


class FakeClient:
    def __init__(self, connected=False):
        self.connected = connected
        self.connect = AsyncMock(side_effect=self._connect)
        self.disconnect = AsyncMock(side_effect=self._disconnect)
        self.is_user_authorized = AsyncMock(return_value=True)

    def is_connected(self):
        return self.connected

    async def _connect(self):
        self.connected = True

    async def _disconnect(self):
        self.connected = False


class ClientLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def gateway(self):
        return TelegramCampaignGateway({'sessions_dir': 'unused-test-sessions'}, {'one': {}}, (1, 'test'))

    async def test_disconnected_cached_client_reconnects_and_rechecks_authorization(self):
        gateway = self.gateway()
        client = FakeClient(connected=False)
        gateway.clients['one'] = client
        self.assertIs(await gateway.client('one'), client)
        self.assertTrue(client.connected)
        client.connect.assert_awaited_once()
        client.is_user_authorized.assert_awaited_once()
        self.assertIs(await gateway.client('one'), client)
        self.assertEqual(client.connect.await_count, 1)
        self.assertEqual(client.is_user_authorized.await_count, 1)

    async def test_cancelled_connect_and_authorization_cannot_poison_the_shared_cache(self):
        for phase in ('connect', 'is_user_authorized'):
            with self.subTest(phase=phase):
                gateway = self.gateway()
                first, second = FakeClient(), FakeClient()
                entered = asyncio.Event()
                async def blocked():
                    entered.set()
                    await asyncio.Event().wait()
                getattr(first, phase).side_effect = blocked
                with patch('telethon.TelegramClient', side_effect=[first, second]) as factory:
                    operation = asyncio.create_task(gateway.client('one'))
                    await asyncio.wait_for(entered.wait(), 1)
                    self.assertNotIn('one', gateway.clients)
                    operation.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await operation
                    first.disconnect.assert_awaited_once()
                    self.assertNotIn('one', gateway.clients)
                    self.assertIs(await gateway.client('one'), second)
                    self.assertEqual(factory.call_count, 2)
                    self.assertTrue(second.connected)
                    second.is_user_authorized.assert_awaited_once()

    async def test_network_failure_discards_incomplete_client_and_next_attempt_recovers(self):
        gateway = self.gateway()
        first, second = FakeClient(), FakeClient()
        first.connect.side_effect = ConnectionError('connection interrupted')
        with patch('telethon.TelegramClient', side_effect=[first, second]):
            with self.assertRaises(ConnectionError):
                await gateway.client('one')
            self.assertNotIn('one', gateway.clients)
            first.disconnect.assert_awaited_once()
            self.assertIs(await gateway.client('one'), second)

    async def test_unauthorized_client_is_not_published(self):
        gateway = self.gateway()
        client = FakeClient()
        client.is_user_authorized.return_value = False
        with patch('telethon.TelegramClient', return_value=client):
            with self.assertRaisesRegex(ValueError, 'não autorizada'):
                await gateway.client('one')
        self.assertNotIn('one', gateway.clients)
        client.disconnect.assert_awaited_once()

    async def test_busy_sender_is_skipped_without_false_network_timeout(self):
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {'sender': {}, 'owner': {}}, ())
        owner = AsyncMock(return_value=SimpleNamespace(participant=SimpleNamespace()))
        owner.get_input_entity.return_value = InputUser(123, 789)
        gateway.peer = AsyncMock(return_value=(owner, 'destination'))
        logs = []
        gateway.audit = logs.append
        lock = gateway.operation_locks['sender'] = asyncio.Lock()
        await lock.acquire()
        try:
            result = await asyncio.wait_for(gateway.check_delivery({'id': 1, 'creator': 'owner'},
                {'id': 1, 'resolved_id': '123', 'resolved_hash': '456', 'session_name': 'sender'}), .5)
        finally:
            lock.release()
        self.assertTrue(result)
        self.assertEqual(gateway.peer.await_args.args[1], 'owner')
        self.assertFalse(any('TimeoutError' in log for log in logs))

    async def test_invite_renewal_preserves_real_network_error(self):
        gateway = self.gateway()
        gateway.peer = AsyncMock(side_effect=ConnectionError('connection interrupted'))
        with self.assertRaisesRegex(ConnectionError, 'connection interrupted'):
            await gateway.renew_invite({'id': 1, 'creator': 'one', 'slot': 1})

    async def test_existing_membership_does_not_depend_on_expired_invite(self):
        from telethon.tl.types import InputPeerChannel, ChannelParticipantSelf
        gateway = self.gateway()
        client = AsyncMock(return_value=SimpleNamespace(participant=ChannelParticipantSelf(123, 123, datetime.now())))
        client.get_input_entity.return_value = InputPeerChannel(42, 789)
        gateway.client = AsyncMock(return_value=client)
        gateway.resolve = AsyncMock(side_effect=AssertionError('Expired invite must not be used'))
        gateway.renew_invite = AsyncMock(side_effect=AssertionError('Owner must not be required'))
        group = {'id': 1, 'creator': 'owner', 'channel_id': '42', 'access_hash': '100',
                 'invite': 'https://t.me/+expired', 'reference': ''}
        resolved_client, peer = await gateway.peer(group, 'one')
        self.assertIs(resolved_client, client)
        self.assertEqual((peer.channel_id, peer.access_hash), (42, 789))
        self.assertEqual(type(client.await_args.args[0]).__name__, 'GetParticipantRequest')
        gateway.resolve.assert_not_awaited()
        gateway.renew_invite.assert_not_awaited()
