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

    async def test_legacy_delivery_uses_imported_id_and_fresh_username_before_membership_check(self):
        from telethon.tl.types import User
        from telethon.errors import UserNotParticipantError
        for present in (False, True):
            with self.subTest(present=present):
                gateway = TelegramCampaignGateway({}, {'one': {}}, ())
                membership = SimpleNamespace(participant=SimpleNamespace()) if present else UserNotParticipantError(None)
                client = AsyncMock(side_effect=[SimpleNamespace(users=[User(id=123, access_hash=789)]), membership])
                client.get_input_entity.side_effect = ValueError('not cached')
                gateway.peer = AsyncMock(return_value=(client, 'destination'))
                result = await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
                    'id': 9, 'resolved_id': None, 'resolved_hash': None, 'session_name': 'one',
                    'lead_payload': '{"id":123,"username":"current_user"}'})
                self.assertEqual(result, present)
                self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                                 ['ResolveUsernameRequest', 'GetParticipantRequest'])
                self.assertEqual(client.await_args.args[0].participant.user_id, 123)
                self.assertEqual(client.await_args.args[0].participant.access_hash, 789)

    async def test_changed_username_and_empty_member_list_do_not_prove_legacy_absence(self):
        from telethon.tl.types import User
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        client = AsyncMock(side_effect=[SimpleNamespace(users=[User(id=999, access_hash=789)]), SimpleNamespace(participants=[])])
        client.get_input_entity.side_effect = ValueError('not cached')
        gateway.peer = AsyncMock(return_value=(client, 'destination'))
        result = await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
            'id': 9, 'resolved_id': None, 'session_name': 'one',
            'lead_payload': {'id': 123, 'username': 'changed_user'}})
        self.assertIsNone(result)
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list], ['ResolveUsernameRequest', 'GetParticipantsRequest'])
        self.assertIn('não corresponde', gateway.confirmation_detail(9))

    async def test_legacy_check_uses_only_hash_collected_for_the_checking_account(self):
        from telethon.errors import UserNotParticipantError
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        gateway.lookup_lead_reference = lambda name, uid: 789 if name == 'one' else None
        client = AsyncMock(side_effect=UserNotParticipantError(None))
        gateway.peer = AsyncMock(return_value=(client, 'destination'))
        result = await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
            'id': 9, 'resolved_id': None, 'session_name': 'old_account',
            'lead_payload': {'id':123,'access_hash':999}})
        self.assertFalse(result)
        self.assertEqual(client.await_args.args[0].participant.access_hash, 789)
        client.get_input_entity.assert_not_awaited()

    async def test_pending_contacts_share_bounded_member_scan_and_advance_pages(self):
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        client = AsyncMock()
        client.get_input_entity.side_effect = ValueError('not cached')
        client.side_effect = [
            SimpleNamespace(participants=[SimpleNamespace(user_id=uid) for uid in range(1, 201)]),
            SimpleNamespace(participants=[SimpleNamespace(user_id=201)])]
        gateway.peer = AsyncMock(return_value=(client, 'destination'))
        group = {'id': 1, 'creator': 'one'}
        async def check(uid):
            return await gateway.check_delivery(group, {
                'id': uid, 'session_name': 'one', 'lead_payload': {'id': uid}})
        self.assertTrue(await check(123))
        self.assertIsNone(await check(201))
        self.assertTrue(await check(150))
        client.assert_awaited_once()
        self.assertEqual(type(client.await_args.args[0]).__name__, 'GetParticipantsRequest')
        self.assertEqual((client.await_args.args[0].limit, client.await_args.args[0].offset), (200, 0))
        gateway.confirmation_member_pages[(1, 'one')]['next_at'] = 0
        self.assertTrue(await check(201))
        self.assertEqual((client.await_args.args[0].limit, client.await_args.args[0].offset), (200, 200))
        self.assertIsNone(await check(999))
        self.assertEqual(client.await_count, 2)

    async def test_failed_member_scan_is_not_repeated_for_every_pending_contact(self):
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        client = AsyncMock()
        client.get_input_entity.side_effect = ValueError('not cached')
        client.side_effect = TimeoutError('slow group')
        gateway.peer = AsyncMock(return_value=(client, 'destination'))
        for uid in (123, 456):
            self.assertIsNone(await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
                'id': uid, 'session_name': 'one', 'lead_payload': {'id': uid}}))
        self.assertEqual(client.await_count, 1)

    async def test_confirmation_paging_uses_real_telethon_client_api_without_network(self):
        from telethon import TelegramClient
        from telethon.sessions import MemorySession
        from telethon.tl.types import InputChannel, ChannelParticipant
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        client = TelegramClient(MemorySession(), 123, 'test-only')
        # Keep the real public client methods/signatures. Mock only transport.
        client._call = AsyncMock(return_value=SimpleNamespace(
            participants=[ChannelParticipant(123, datetime.now())]))
        gateway.peer = AsyncMock(return_value=(client, InputChannel(42, 789)))
        result = await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
            'id': 9, 'session_name': 'one', 'lead_payload': {'id': 123}})
        self.assertTrue(result)
        request = client._call.await_args.args[1]
        self.assertEqual(type(request).__name__, 'GetParticipantsRequest')
        self.assertEqual((request.channel.channel_id, request.offset, request.limit), (42, 0, 200))
        self.assertFalse(client.is_connected())

    async def test_auth_failure_is_not_repeated_by_concurrent_pending_checks(self):
        import tempfile
        from telethon.errors import AuthKeyUnregisteredError
        with tempfile.TemporaryDirectory() as directory:
            gateway = TelegramCampaignGateway({'data_dir': directory}, {'one': {}}, ())
            gateway.peer = AsyncMock(side_effect=AuthKeyUnregisteredError(None))
            results = await asyncio.gather(*(gateway.check_delivery({'id': 1, 'creator': 'one'}, {
                'id': uid, 'session_name': 'one', 'lead_payload': {'id': uid}}) for uid in (123, 456, 789)))
            self.assertEqual(results, [None, None, None])
            self.assertEqual(gateway.peer.await_count, 1)

    async def test_page_users_without_matching_participants_are_not_confirmation(self):
        from telethon.tl.types import User, ChannelParticipantLeft, PeerUser
        gateway = TelegramCampaignGateway({}, {'one': {}}, ())
        client = AsyncMock(return_value=SimpleNamespace(
            users=[User(id=123, access_hash=789)], participants=[ChannelParticipantLeft(PeerUser(123))]))
        client.get_input_entity.side_effect = ValueError('not cached')
        gateway.peer = AsyncMock(return_value=(client, 'destination'))
        self.assertIsNone(await gateway.check_delivery({'id': 1, 'creator': 'one'}, {
            'id': 9, 'session_name': 'one', 'lead_payload': {'id': 123}}))
