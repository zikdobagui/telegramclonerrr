import asyncio
import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

from flask import Flask
from group_campaigns import (CampaignStore, TelegramCampaignGateway, admin_repair_error,
                             campaign_loop, creator_session_available, day_key,
                             has_full_group_admin_rights, register_campaign_routes)


class InviteResultTests(unittest.IsolatedAsyncioTestCase):
    async def test_username_timeout_can_use_account_reference_for_same_id(self):
        from telethon.tl.types import InputUser, PeerUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()

        async def input_entity(reference):
            if isinstance(reference, PeerUser):
                return InputUser(reference.user_id, 987)
            raise TimeoutError()

        client.get_input_entity.side_effect = input_entity
        user = await gateway.resolve_lead(client, 'conta', {'id': 123, 'username': 'contato'})
        self.assertEqual((user.user_id, user.access_hash), (123, 987))

    async def test_destination_timeout_defers_only_one_contact_before_account_wait(self):
        from group_campaigns import parallel_group_additions
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Teste', 'count': 1}, ['conta'],
                               lead_upload=('leads.txt', b'@contato_um\n@contato_dois'))
            group = store.groups(cid)[0]
            store.group_update(group['id'], status='ready')
            store.state(cid, 'running')
            gateway = TelegramCampaignGateway({}, {'conta': {}}, ())
            gateway.peer = AsyncMock(side_effect=TimeoutError('destino atrasou'))
            settings = store.get(cid)['settings']
            batch = asyncio.create_task(parallel_group_additions(store, cid, group, gateway, ['conta'], settings))
            try:
                async with asyncio.timeout(5):
                    while not getattr(gateway, 'session_retry_at', {}).get('conta'):
                        await asyncio.sleep(0.01)
                self.assertEqual(gateway.peer.await_count, 1)
            finally:
                store.state(cid, 'paused')
                await asyncio.wait_for(batch, timeout=3)
            with store.db() as conn:
                rows = conn.execute('SELECT status,error FROM deliveries WHERE campaign_id=?', (cid,)).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['status'], 'retry')
                self.assertIn('destino atrasou', rows[0]['error'])

    def _use_source_members(self, gateway, client):
        async def page(client, peer, offset):
            if offset:
                return [], 0
            members = await client.get_participants(peer, limit=None)
            return members, len(members)
        gateway.source_page = AsyncMock(side_effect=page)
        interval = patch('group_campaigns.SOURCE_PAGE_INTERVAL', 0)
        interval.start()
        self.addCleanup(interval.stop)

    async def test_username_resolution_falls_back_to_telegram_when_account_cache_misses(self):
        from telethon.tl.types import User, PeerUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(return_value=SimpleNamespace(
            users=[User(id=123, access_hash=789)], peer=PeerUser(123)))
        client.get_input_entity.side_effect = ValueError('entity not cached')

        user = await gateway.resolve_lead(client, 'account-1', {
            'id': 123, 'username': '@example_user'})

        self.assertEqual((user.user_id, user.access_hash), (123, 789))
        self.assertEqual(type(client.await_args.args[0]).__name__, 'ResolveUsernameRequest')

    async def test_unknown_delivery_without_resolved_identity_stays_unconfirmed(self):
        gateway = TelegramCampaignGateway({}, {}, ())
        self.assertIsNone(await gateway.check_delivery(
            {'creator': 'owner'}, {'id': 1, 'resolved_id': None}))

    def test_admin_repair_accepts_waiting_creator_sessions(self):
        self.assertTrue(creator_session_available({'active': True, 'status': 'flood'}))
        self.assertTrue(creator_session_available({'active': True, 'status': 'waiting'}))
        self.assertFalse(creator_session_available({'active': True, 'status': 'corrupted'}))
        self.assertFalse(creator_session_available(None))

    def test_admin_repair_skips_admins_that_already_have_full_group_rights(self):
        rights = SimpleNamespace(**{field: True for field in __import__('group_campaigns').GROUP_ADMIN_RIGHTS})
        self.assertTrue(has_full_group_admin_rights(SimpleNamespace(admin_rights=rights)))
        rights.add_admins = False
        self.assertFalse(has_full_group_admin_rights(SimpleNamespace(admin_rights=rights)))

    def test_admin_repair_translates_spam_restriction(self):
        error = RuntimeError("You're spamreported, you can't create channels or chats")
        self.assertIn('limitada por spam', admin_repair_error(error))

    async def test_expired_link_is_renewed_once_for_parallel_sessions_and_persisted(self):
        from telethon.errors import InviteHashExpiredError
        gateway = TelegramCampaignGateway({}, {}, ())
        owner = AsyncMock(return_value=SimpleNamespace(link='https://t.me/+fresh'))
        clients = {'owner': owner, 'one': AsyncMock(), 'two': AsyncMock()}
        gateway.client = AsyncMock(side_effect=lambda name: clients[name])
        group = {'id': 1, 'slot': 1, 'creator': 'owner', 'channel_id': '42',
                 'access_hash': '123', 'invite': 'https://t.me/+expired', 'reference': ''}
        persisted = []
        gateway.persist_group = lambda gid, **values: persisted.append((gid, values))

        async def resolve(client, reference):
            await asyncio.sleep(0)
            if reference.endswith('expired'):
                raise InviteHashExpiredError(None)
            return SimpleNamespace(id=42)

        gateway.resolve = AsyncMock(side_effect=resolve)
        results = await asyncio.gather(gateway.peer(group, 'one'), gateway.peer(group, 'two'))
        self.assertEqual([peer.id for client, peer in results], [42, 42])
        self.assertEqual(owner.await_count, 1)
        self.assertEqual(persisted, [(1, {'invite': 'https://t.me/+fresh'})])
        self.assertEqual(type(owner.await_args.args[0]).__name__, 'ExportChatInviteRequest')

    async def test_link_for_another_group_is_rejected(self):
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.client = AsyncMock(return_value=AsyncMock())
        gateway.resolve = AsyncMock(return_value=SimpleNamespace(id=99))
        group = {'id': 1, 'creator': 'owner', 'channel_id': '42', 'access_hash': '123',
                 'invite': 'https://t.me/+wrong', 'reference': ''}
        with self.assertRaisesRegex(ValueError, 'outro grupo'):
            await gateway.peer(group, 'one')
        self.assertNotIn((1, 'one'), gateway.peers)

    async def test_expired_link_without_owner_permission_is_actionable(self):
        from telethon.errors import InviteHashExpiredError, ChatAdminRequiredError
        from group_campaigns import GroupAccessError
        gateway = TelegramCampaignGateway({}, {}, ())
        owner = AsyncMock(side_effect=ChatAdminRequiredError(None))
        gateway.client = AsyncMock(side_effect=lambda name: owner if name == 'owner' else AsyncMock())
        gateway.resolve = AsyncMock(side_effect=InviteHashExpiredError(None))
        group = {'id': 1, 'slot': 1, 'creator': 'owner', 'channel_id': '42', 'access_hash': '123',
                 'invite': 'https://t.me/+expired', 'reference': ''}
        with self.assertRaisesRegex(GroupAccessError, 'sessão criadora'):
            await gateway.peer(group, 'one')

    async def test_invitation_verifies_before_and_after_sending(self):
        from telethon.errors import UserNotParticipantError
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[UserNotParticipantError(None), SimpleNamespace(),
                                       SimpleNamespace(participant=SimpleNamespace())])
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertTrue(await gateway.invite({}, 'one', {'username': 'example'}, lambda uid: True))
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                         ['GetParticipantRequest', 'InviteToChannelRequest', 'GetParticipantRequest'])

    async def test_invalid_participant_precheck_refreshes_user_before_invitation(self):
        from telethon.errors import ParticipantIdInvalidError, UserNotParticipantError
        from telethon.tl.types import InputUser, User, PeerUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[ParticipantIdInvalidError(None),
            SimpleNamespace(users=[User(id=123, access_hash=789)], peer=PeerUser(123)),
            UserNotParticipantError(None), SimpleNamespace(),
            SimpleNamespace(participant=SimpleNamespace())])
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertTrue(await gateway.invite({}, 'one', {'username': 'example'}, lambda uid: True))
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                         ['GetParticipantRequest', 'ResolveUsernameRequest', 'GetParticipantRequest',
                          'InviteToChannelRequest', 'GetParticipantRequest'])
        self.assertEqual(client.await_args_list[3].args[0].users[0].access_hash, 789)

    async def test_invalid_invite_refreshes_reference_once_before_retry(self):
        from telethon.errors import UserNotParticipantError, UserIdInvalidError
        from telethon.tl.types import InputUser, User, PeerUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[UserNotParticipantError(None), UserIdInvalidError(None),
            SimpleNamespace(users=[User(id=123, access_hash=789)], peer=PeerUser(123)),
            SimpleNamespace(), SimpleNamespace(participant=SimpleNamespace())])
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertTrue(await gateway.invite({}, 'one', {'id': 123, 'username': 'example'}, lambda uid: True))
        invites = [call.args[0] for call in client.await_args_list if type(call.args[0]).__name__ == 'InviteToChannelRequest']
        self.assertEqual([request.users[0].access_hash for request in invites], [456, 789])

    async def test_id_only_lead_without_source_does_not_blindly_reinvite_after_rejection(self):
        from telethon.errors import ParticipantIdInvalidError
        from telethon.tl.types import InputUser
        from group_campaigns import LeadReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=ParticipantIdInvalidError(None))
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        with self.assertRaises(LeadReferenceInvalidError):
            await gateway.invite({}, 'one', {'id': 123, 'access_hash': 456}, lambda uid: True)
        self.assertEqual(client.await_count, 1)

    async def test_lead_resolution_joins_source_group_to_refresh_exported_hash(self):
        from telethon.tl.types import InputUser, User
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'source refresh', 'count': 1}, ['one'])
            store.import_leads('source.json', json.dumps({'source_group_link': 'https://t.me/source', 'members': [
                {'id': 123, 'access_hash': 456}, {'id': 124, 'access_hash': 457}]}).encode(), cid=cid)
            gateway = TelegramCampaignGateway({}, {}, ())
            gateway.persist_lead_references = lambda name, refs: store.update_lead_access_hashes(cid, name, refs)
            gateway.lookup_lead_reference = lambda name, uid: store.lookup_lead_access_hash(cid, name, uid)
            gateway.resolve_source_group = AsyncMock(return_value='source-peer')
            client = AsyncMock()
            client.get_input_entity.side_effect = ValueError('not cached')
            client.get_entity.side_effect = ValueError('hash rejected')
            client.get_participants.return_value = [User(id=123, access_hash=789), User(id=124, access_hash=790)]
            self._use_source_members(gateway, client)
            user = await gateway.resolve_lead(client, 'one', {
                'id': 123, 'access_hash': 456, 'source_group_link': 'https://t.me/source'
            })
            self.assertEqual((user.user_id, user.access_hash), (123, 789))
            self.assertEqual(store.lookup_lead_access_hash(cid, 'one', 124), '790')
            client.get_input_entity.assert_awaited_once()
            client.get_entity.assert_not_awaited()
            gateway.resolve_source_group.assert_awaited_once_with(client, 'https://t.me/source')
            client.get_participants.assert_awaited_once_with('source-peer', limit=None)

    async def test_shared_gateway_refreshes_source_before_parallel_invites(self):
        await self._assert_shared_source_refresh(parallel=True)

    async def test_shared_gateway_refreshes_source_before_sequential_invites(self):
        await self._assert_shared_source_refresh(parallel=False)

    async def _assert_shared_source_refresh(self, parallel):
        from group_campaigns import CampaignConnectionPool
        from telethon.errors import UserNotParticipantError
        from telethon.tl.types import User
        pool = CampaignConnectionPool()
        try:
            with tempfile.TemporaryDirectory() as directory:
                store = CampaignStore(directory)
                names = ['collector', 'other']
                cid = store.create({'name': 'Source preflight', 'count': 1, 'warming': False,
                                    'parallel_sessions': parallel}, names)
                group = store.groups(cid)[0]
                store.group_update(group['id'], status='ready', channel_id='42')
                store.state(cid, 'running')
                store.import_leads('source.json', json.dumps({
                    'source_group_link': 'https://t.me/source',
                    'members': [{'id': 123, 'access_hash': 456}, {'id': 124, 'access_hash': 457}]
                }).encode(), cid=cid)
                # Both contacts were exhausted by the broken previous release.
                for uid in (123, 124):
                    delivery = store.claim(cid, group['id'])
                    for name in names:
                        store.reference_failed(delivery['id'], name, names, 'old hash invalid')
                self.assertEqual(store.export_leads(cid), [])
                gateway = TelegramCampaignGateway({}, dict.fromkeys(names, {}), ())
                client = AsyncMock()
                client.get_participants.return_value = [
                    User(id=123, access_hash=-789), User(id=124, access_hash=790)]
                self._use_source_members(gateway, client)
                gateway.client = AsyncMock(return_value=client)
                gateway.peer = AsyncMock(return_value=(client, 'destination'))
                gateway.member_count = AsyncMock(return_value=0)
                gateway.resolve_source_group = AsyncMock(return_value='source-peer')
                invitations = []

                async def request(request):
                    kind = type(request).__name__
                    if kind == 'InviteToChannelRequest':
                        # Both references must already be persisted before any invite.
                        self.assertEqual(store.lookup_lead_access_hash(cid, 'collector', 123), '-789')
                        self.assertEqual(store.lookup_lead_access_hash(cid, 'collector', 124), '790')
                        self.assertIsNone(store.lookup_lead_access_hash(cid, 'other', 123))
                        invitations.append(request.users[0])
                        return SimpleNamespace()
                    if kind == 'GetParticipantRequest':
                        if not invitations:
                            raise UserNotParticipantError(None)
                        store.state(cid, 'paused')
                        return SimpleNamespace(participant=SimpleNamespace())
                    raise AssertionError(kind)

                client.side_effect = request
                shared = pool.attach(gateway)
                await asyncio.wait_for(campaign_loop(store, cid, shared), timeout=5)
                self.assertEqual([(user.user_id, user.access_hash) for user in invitations], [(123, -789)])
                self.assertEqual(store.snapshot()['campaigns'][0]['counts'].get('added'), 1)
                self.assertNotIn('unknown', store.snapshot()['campaigns'][0]['counts'])
                self.assertEqual(store.get_source_collector(cid, 'https://t.me/source'), 'collector')
                self.assertEqual(store.source_scan_progress(cid, 'https://t.me/source', 'collector')['complete'], 1)
                self.assertLessEqual(client.get_participants.await_count, len(names))
                self.assertTrue(any('coleta da origem concluída' in event['message']
                                    for event in store.snapshot()['campaigns'][0]['events']))
                audits = [event for event in store.snapshot()['campaigns'][0]['events'] if 'enviando convite ao Telegram' in event['message']]
                self.assertTrue(audits)
                self.assertEqual(audits[0]['context']['session'], 'collector' if 'collector' in audits[0]['message'] else 'other')
                self.assertTrue(audits[0]['context']['contact_name'])
                client.get_entity.assert_not_awaited()
        finally:
            pool.loop.call_soon_threadsafe(pool.loop.stop)
            pool.thread.join(2)
            pool.loop.close()

    async def test_flood_wait_preserves_pages_and_resumes_after_restart_at_saved_offset(self):
        from telethon.errors import FloodWaitError
        from telethon.tl.types import User
        from group_campaigns import SourceLookupPendingError
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Resumable source', 'count': 1}, ['one'])
            source = 'https://t.me/source'
            store.import_leads('source.json', json.dumps({'source_group_link': source,
                'members': [{'id': 123}, {'id': 124}, {'id': 125}]}).encode(), cid=cid)

            def gateway():
                instance = TelegramCampaignGateway({}, {}, ())
                instance.resolve_source_group = AsyncMock(return_value='source-peer')
                instance.register_source_collector = lambda source, name: store.register_source_collector(cid, source, name)
                instance.get_source_collector = lambda source: store.get_source_collector(cid, source)
                instance.clear_source_collector = lambda source, name: store.clear_source_collector(cid, source, name)
                instance.persist_lead_references = lambda name, refs: store.update_lead_access_hashes(cid, name, refs)
                instance.lookup_lead_reference = lambda name, uid: store.lookup_lead_access_hash(cid, name, uid)
                instance.load_source_scan_progress = lambda source, name: store.source_scan_progress(cid, source, name)
                instance.save_source_scan_progress = lambda source, name, state: store.save_source_scan_progress(cid, source, name, state)
                return instance

            offsets = []
            async def request(request):
                offsets.append(request.offset)
                self.assertEqual(request.limit, 200)
                if request.offset == 0:
                    return SimpleNamespace(users=[User(id=123, access_hash=-789), User(id=124, access_hash=790)],
                                           participants=[object()] * 200)
                raise FloodWaitError(None, capture=27)

            first = gateway()
            client = AsyncMock(side_effect=request)
            payload = {'id': 123, 'source_group_link': source, '_collect_source_only': True}
            with patch('group_campaigns.time.time', return_value=1000), patch('group_campaigns.SOURCE_PAGE_INTERVAL', 0):
                with self.assertRaises(SourceLookupPendingError) as pending:
                    await first.resolve_lead(client, 'one', payload)
            self.assertEqual(pending.exception.retry_after, 29)
            self.assertEqual(offsets, [0, 200])
            self.assertEqual(store.lookup_lead_access_hash(cid, 'one', 123), '-789')
            self.assertEqual(store.lookup_lead_access_hash(cid, 'one', 124), '790')
            self.assertEqual(store.get_source_collector(cid, source), 'one')
            progress = store.source_scan_progress(cid, source, 'one')
            self.assertEqual((progress['offset'], progress['refreshed'], progress['complete']), (200, 2, 0))

            # A fresh gateway must consult persisted cooldown before any Telegram request.
            restarted = gateway()
            with patch('group_campaigns.time.time', return_value=1028):
                with self.assertRaises(SourceLookupPendingError):
                    await restarted.resolve_lead(client, 'one', payload)
            restarted.resolve_source_group.assert_not_awaited()
            self.assertEqual(offsets, [0, 200])

            async def remaining(request):
                offsets.append(request.offset)
                if request.offset == 200:
                    return SimpleNamespace(users=[User(id=125, access_hash=-791)], participants=[object()])
                self.assertEqual(request.offset, 201)
                return SimpleNamespace(users=[], participants=[])

            client.side_effect = remaining
            with patch('group_campaigns.time.time', return_value=1030), patch('group_campaigns.SOURCE_PAGE_INTERVAL', 0):
                user = await restarted.resolve_lead(client, 'one', payload)
            self.assertEqual((user.user_id, user.access_hash), (123, -789))
            self.assertEqual(offsets, [0, 200, 200, 201])
            self.assertEqual(store.lookup_lead_access_hash(cid, 'one', 125), '-791')
            self.assertEqual(store.source_scan_progress(cid, source, 'one')['complete'], 1)

    async def test_prepare_sources_rechecks_session_wait_before_next_source(self):
        from telethon.errors import FloodWaitError
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Shared wait', 'count': 1}, ['one'])
            store.state(cid, 'running')
            store.import_leads('leads.json', json.dumps([
                {'id': 123, 'source_group_link': 'https://t.me/first'},
                {'id': 124, 'source_group_link': 'https://t.me/second'}]).encode(), cid=cid)
            gateway = TelegramCampaignGateway({}, {}, ())
            gateway.client = AsyncMock(return_value=AsyncMock(side_effect=FloodWaitError(None, capture=27)))
            gateway.resolve_source_group = AsyncMock(return_value='source-peer')
            gateway.register_source_collector = lambda source, name: store.register_source_collector(cid, source, name)
            gateway.get_source_collector = lambda source: store.get_source_collector(cid, source)
            self.assertFalse(await gateway.prepare_sources(store, cid, ['one']))
            gateway.resolve_source_group.assert_awaited_once()
            gateway.client.assert_awaited_once()
            events = store.snapshot()['campaigns'][0]['events']
            self.assertTrue(any('aguardando liberação do Telegram' in event['message'] for event in events))
            self.assertFalse(any('coleta da origem não concluída' in event['message'] for event in events))

    async def test_source_timeout_cools_failed_session_and_releases_hash_collector(self):
        from group_campaigns import SourceLookupPendingError, session_wait_until
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Source timeout'}, ['offline', 'healthy'])
            store.state(cid, 'running')
            source = 'https://t.me/source'
            store.import_leads('leads.json', json.dumps([{
                'id': 123, 'source_group_link': source,
            }]).encode(), cid=cid)
            store.register_source_collector(cid, source, 'offline')
            gateway = TelegramCampaignGateway({'data_dir': directory}, {'offline': {}, 'healthy': {}}, ())
            gateway.client = AsyncMock(return_value=AsyncMock())
            gateway.get_source_collector = lambda link: store.get_source_collector(cid, link)
            gateway.register_source_collector = lambda link, name: store.register_source_collector(cid, link, name)
            gateway.clear_source_collector = lambda link, name: store.clear_source_collector(cid, link, name)
            calls = []

            async def resolve(client, name, payload):
                calls.append(name)
                if name == 'offline':
                    raise SourceLookupPendingError('Consulta interrompida', retry_after=30) from TimeoutError('conexão caiu')

            gateway.resolve_lead = AsyncMock(side_effect=resolve)

            self.assertFalse(await gateway.prepare_sources(store, cid, ['offline', 'healthy']))
            self.assertIsNotNone(session_wait_until(directory, 'offline'))
            self.assertIsNone(store.get_source_collector(cid, source))

            self.assertTrue(await gateway.prepare_sources(store, cid, ['offline', 'healthy']))
            self.assertEqual(calls, ['offline', 'healthy'])

    async def test_removed_source_collector_is_replaced_without_sharing_references(self):
        source = 'https://t.me/source'
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Coleta', 'count': 1}, ['new'])
            store.state(cid, 'running')
            store.import_leads('leads.json', json.dumps([{'id': 123, 'source_group_link': source}]).encode(), cid=cid)
            store.register_source_collector(cid, source, 'old')
            store.save_source_scan_progress(cid, source, 'old', {'offset': 200})
            store.update_lead_access_hash(cid, 'old', 123, 789)
            gateway = TelegramCampaignGateway({}, {'old': {}, 'new': {}}, ())
            gateway.client = AsyncMock(return_value=object())
            gateway.resolve_lead = AsyncMock()
            self.assertFalse(await gateway.prepare_sources(store, cid, ['new']))
            gateway.client.assert_not_awaited()
            self.assertEqual(store.get_source_collector(cid, source), 'old')

            gateway.sessions.pop('old')
            self.assertTrue(await gateway.prepare_sources(store, cid, ['new']))
            gateway.client.assert_awaited_once_with('new')
            self.assertEqual(store.get_source_collector(cid, source), 'new')
            self.assertEqual(store.source_scan_progress(cid, source, 'old')['offset'], 200)
            self.assertEqual(store.lookup_lead_access_hash(cid, 'old', 123), '789')
            self.assertIsNone(store.lookup_lead_access_hash(cid, 'new', 123))

    async def test_source_access_error_is_not_rewrapped_as_a_hash_error(self):
        from group_campaigns import LeadReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.resolve_source_group = AsyncMock(side_effect=ValueError('origem inacessível'))
        with self.assertRaises(LeadReferenceInvalidError) as error:
            await gateway.resolve_lead(AsyncMock(), 'one', {'id': 123, 'source_group_link': 'https://t.me/source'})
        self.assertEqual(str(error.exception).count('origem inacessível'), 1)
        self.assertNotIn('ID/access_hash', str(error.exception))

    async def test_source_contact_is_usable_as_soon_as_its_page_is_saved(self):
        from telethon.tl.types import User
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.resolve_source_group = AsyncMock(return_value='source-peer')
        gateway.source_page = AsyncMock(side_effect=[([User(id=123, access_hash=-789)], 200), AssertionError('No second page needed for this invitation')])
        client = AsyncMock()
        client.get_input_entity.side_effect = ValueError('not cached')
        user = await gateway.resolve_lead(client, 'one', {'id': 123, 'source_group_link': 'https://t.me/source'})
        self.assertEqual(user.access_hash, -789)
        gateway.source_page.assert_awaited_once()
        self.assertFalse(gateway.source_scan_state[('https://t.me/source', 'one')]['complete'])
        self.assertEqual(gateway.source_scan_state[('https://t.me/source', 'one')]['offset'], 200)

    async def test_source_resume_does_not_repeat_an_unresolvable_username(self):
        from telethon.tl.types import User
        from group_campaigns import SourceLookupPendingError, LeadReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.resolve_source_group = AsyncMock(return_value='source-peer')
        gateway.source_page = AsyncMock(side_effect=[([User(id=999, access_hash=789)], 200)] * 5 + [([], 0)])
        client = AsyncMock(return_value=SimpleNamespace(users=[]))
        client.get_input_entity.side_effect = ValueError('not cached')
        payload = {'id': 123, 'username': 'old_username', 'source_group_link': 'https://t.me/source'}
        with patch('group_campaigns.SOURCE_PAGE_INTERVAL', 0):
            with self.assertRaises(SourceLookupPendingError):
                await gateway.resolve_lead(client, 'one', payload)
            with self.assertRaises(LeadReferenceInvalidError):
                await gateway.resolve_lead(client, 'one', payload)
        client.assert_awaited_once()
        self.assertEqual(gateway.source_page.await_count, 6)

    async def test_legacy_unknown_advances_only_after_absence_is_confirmed_in_telegram(self):
        from telethon.tl.types import InputUser
        from telethon.errors import UserNotParticipantError
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Legacy recovery', 'count': 1, 'daily_limit': 1}, ['one'])
            group = store.groups(cid)[0]
            store.group_update(group['id'], status='ready')
            store.state(cid, 'running')
            store.import_leads('leads.json', b'[{"id":123,"username":"current_user","first_name":"Maria"}]', cid=cid)
            delivery = store.claim(cid, group['id'])
            store.finish(delivery['id'], 'unknown', 'Cannot send requests while disconnected')
            gateway = TelegramCampaignGateway({}, {'one': {}}, ())
            client = AsyncMock()
            client.get_input_entity.return_value = InputUser(123, 789)
            gateway.peer = AsyncMock(return_value=(client, 'destination'))
            sent = []
            async def request(request):
                kind = type(request).__name__
                if kind == 'GetParticipantRequest':
                    if not sent:
                        raise UserNotParticipantError(None)
                    store.state(cid, 'paused')
                    return SimpleNamespace(participant=SimpleNamespace())
                self.assertEqual(kind, 'InviteToChannelRequest')
                self.assertTrue(any(type(call.args[0]).__name__ == 'GetParticipantRequest' for call in client.await_args_list))
                sent.append(request.users[0].user_id)
                return SimpleNamespace()
            client.side_effect = request
            await asyncio.wait_for(campaign_loop(store, cid, gateway), 2)
            self.assertEqual(sent, [123])
            self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 1})
            self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                ['GetParticipantRequest', 'GetParticipantRequest', 'InviteToChannelRequest', 'GetParticipantRequest'])

    async def test_source_scan_reuses_all_members_without_scanning_per_contact(self):
        from telethon.tl.types import User
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.resolve_source_group = AsyncMock(return_value='source-peer')
        client = AsyncMock()
        client.get_participants.return_value = [
            User(id=123, access_hash=-789), User(id=124, access_hash=790)]
        self._use_source_members(gateway, client)
        first = await gateway.resolve_lead(client, 'one', {'id': 123, 'source_group_link': 'https://t.me/source'})
        second = await gateway.resolve_lead(client, 'one', {'id': 124, 'source_group_link': 'https://t.me/source'})
        self.assertEqual((first.access_hash, second.access_hash), (-789, 790))
        client.get_participants.assert_awaited_once()
        gateway.resolve_source_group.assert_awaited_once()

    async def test_source_scan_does_not_use_partial_or_deleted_user_hashes(self):
        from telethon.tl.types import User
        from group_campaigns import LeadReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.resolve_source_group = AsyncMock(return_value='source-peer')
        gateway.persist_lead_references = lambda name, refs: saved.extend(refs) or len(refs)
        saved = []
        client = AsyncMock()
        client.get_participants.return_value = [User(id=123, access_hash=456, min=True),
            User(id=124, access_hash=-789), User(id=125, access_hash=987, deleted=True)]
        self._use_source_members(gateway, client)
        with self.assertRaises(LeadReferenceInvalidError):
            await gateway.resolve_lead(client, 'one', {'id': 123, 'source_group_link': 'https://t.me/source'})
        self.assertEqual(saved, [(124, -789)])

    async def test_missing_exported_user_falls_back_to_source_after_key_error(self):
        from telethon.tl.types import User
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()
        client.get_input_entity.side_effect = KeyError(123)
        client.get_entity.side_effect = KeyError(123)
        client.get_participants.return_value = [User(id=123, access_hash=789)]
        self._use_source_members(gateway, client)
        gateway.resolve_source_group = AsyncMock(return_value='source-peer')
        user = await gateway.resolve_lead(client, 'one', {
            'id': 123, 'access_hash': 456, 'source_group_link': 'https://t.me/source'})
        self.assertEqual((user.user_id, user.access_hash), (123, 789))
        gateway.resolve_source_group.assert_awaited_once()

    async def test_refresh_rescans_completed_source_for_rejected_hash(self):
        from telethon.tl.types import User
        gateway = TelegramCampaignGateway({}, {}, ())
        source = 'https://t.me/source'
        gateway.source_scan_state[(source, 'one')] = {
            'session': 'one', 'peer': 'source-peer', 'complete': True, 'refreshed': 0}
        gateway.lookup_lead_reference = lambda name, uid: None
        client = AsyncMock()
        client.get_participants.return_value = [User(id=123, access_hash=789)]
        self._use_source_members(gateway, client)
        user = await gateway.resolve_lead(client, 'one', {
            'id': 123, 'source_group_link': source}, refresh=True)
        self.assertEqual(user.access_hash, 789)
        client.get_participants.assert_awaited_once_with('source-peer', limit=None)

    async def test_refresh_does_not_reuse_rejected_session_reference(self):
        from telethon.tl.types import User, PeerUser
        gateway = TelegramCampaignGateway({}, {}, ())
        gateway.lookup_lead_reference = lambda name, uid: '456'
        client = AsyncMock(return_value=SimpleNamespace(
            users=[User(id=123, access_hash=789)], peer=PeerUser(123)))
        user = await gateway.resolve_lead(client, 'one', {
            'id': 123, 'username': 'example'}, refresh=True)
        self.assertEqual(user.access_hash, 789)
        client.assert_awaited_once()
        client.get_input_entity.assert_not_awaited()

    async def test_source_group_failure_is_reported_instead_of_misleading_hash_error(self):
        from telethon.tl.types import InputUser
        from group_campaigns import LeadReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()
        client.get_input_entity.side_effect = ValueError('not cached')
        client.get_entity.side_effect = ValueError('hash rejected')
        gateway.resolve_source_group = AsyncMock(side_effect=RuntimeError('user is not a member'))
        with self.assertRaises(LeadReferenceInvalidError) as raised:
            await gateway.resolve_lead(client, 'one', {
                'id': 123, 'access_hash': 456, 'source_group_link': 'https://t.me/source'
            })
        self.assertIn('grupo de origem', str(raised.exception))
        self.assertIn('user is not a member', str(raised.exception))

    async def test_public_source_group_is_resolved_by_username_and_joined_once(self):
        from telethon.errors import UserAlreadyParticipantError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[
            SimpleNamespace(chats=[SimpleNamespace(id=100, access_hash=200, title='Source', broadcast=False, megagroup=True)]),
            UserAlreadyParticipantError(None),
        ])
        source = await gateway.resolve_source_group(client, 'https://t.me/source_group')
        self.assertEqual(source.id, 100)
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                         ['ResolveUsernameRequest', 'JoinChannelRequest'])

    async def test_renamed_source_is_recovered_by_exact_group_id_in_own_cache(self):
        from telethon.errors import UsernameNotOccupiedError
        gateway = TelegramCampaignGateway({}, {}, ())
        chat = SimpleNamespace(id=100, access_hash=200, megagroup=True)
        client = AsyncMock(side_effect=[UsernameNotOccupiedError(None), SimpleNamespace()])
        client.get_entity.return_value = chat
        resolved = await gateway.resolve_source_group(client, 'https://t.me/old_group', source_id=100)
        self.assertIs(resolved, chat)
        self.assertEqual(client.get_entity.await_args.args[0].channel_id, 100)
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                         ['ResolveUsernameRequest', 'JoinChannelRequest'])

    async def test_renamed_source_dialog_fallback_uses_id_instead_of_title(self):
        from telethon.errors import UsernameNotOccupiedError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[UsernameNotOccupiedError(None), SimpleNamespace()])
        client.get_entity.side_effect = ValueError('not cached')
        expected = SimpleNamespace(id=100, megagroup=True)
        async def dialogs():
            yield SimpleNamespace(entity=SimpleNamespace(id=999, title='same title'), is_group=True)
            yield SimpleNamespace(entity=expected, is_group=True)
        client.iter_dialogs = dialogs
        self.assertIs(await gateway.resolve_source_group(client, '@old_group', source_id=100), expected)

    async def test_invalid_source_explains_which_link_needs_correction(self):
        from telethon.errors import UsernameNotOccupiedError
        from group_campaigns import SourceReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=UsernameNotOccupiedError(None))
        with self.assertRaises(SourceReferenceInvalidError) as error:
            await gateway.resolve_source_group(client, 'https://t.me/missing_group')
        self.assertIn('https://t.me/missing_group', str(error.exception))
        self.assertIn('link atual', str(error.exception))
        client.assert_awaited_once()

    async def test_reassigned_source_username_cannot_join_a_different_group(self):
        from group_campaigns import SourceReferenceInvalidError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(return_value=SimpleNamespace(chats=[SimpleNamespace(id=999)]))
        with self.assertRaises(SourceReferenceInvalidError):
            await gateway.resolve_source_group(client, 'https://t.me/old_group', source_id=100)
        client.assert_awaited_once()

    async def test_collected_username_is_shared_but_hash_is_resolved_by_each_account(self):
        from telethon.tl.types import User, InputUser
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Shared public profiles', 'count': 1}, ['collector', 'other'])
            group = store.groups(cid)[0]
            store.group_update(group['id'], status='ready')
            store.state(cid, 'running')
            source = 'https://t.me/source'
            store.import_leads('leads.json', json.dumps({'source_group_link': source,
                'members': [{'id': 123, 'access_hash': 456}]}).encode(), cid=cid)
            gateway = TelegramCampaignGateway({}, {}, ())
            gateway.persist_lead_references = lambda name, refs: store.update_lead_access_hashes(cid, name, refs)
            gateway.persist_lead_profiles = lambda profiles: store.update_lead_profiles(cid, profiles)
            gateway.lookup_lead_reference = lambda name, uid: store.lookup_lead_access_hash(cid, name, uid)
            gateway.resolve_source_group = AsyncMock(return_value='source-peer')
            gateway.source_page = AsyncMock(side_effect=[([User(id=123, access_hash=-789, username='current_name')], 1), ([], 0)])
            with patch('group_campaigns.SOURCE_PAGE_INTERVAL', 0):
                await gateway.resolve_lead(AsyncMock(), 'collector', {
                    'id': 123, 'source_group_link': source, '_collect_source_only': True})
            claimed = store.claim(cid, group['id'], session_name='other')
            self.assertEqual(claimed['payload']['username'], 'current_name')
            self.assertEqual(claimed['payload']['access_hash'], 456)
            other_client = AsyncMock()
            other_client.get_input_entity.return_value = InputUser(123, 790)
            user = await gateway.resolve_lead(other_client, 'other', claimed['payload'])
            self.assertEqual(user.access_hash, 790)
            self.assertEqual(gateway.resolve_source_group.await_count, 1)
            self.assertEqual(gateway.source_page.await_count, 2)
            self.assertIsNone(store.lookup_lead_access_hash(cid, 'other', 123))

    async def test_all_42_accounts_can_invite_using_their_own_references(self):
        from group_campaigns import parallel_group_additions
        from telethon.tl.types import InputUser
        from telethon.errors import UserNotParticipantError
        with tempfile.TemporaryDirectory() as directory:
            names = [f'account-{index}' for index in range(42)]
            store = CampaignStore(directory)
            cid = store.create({'name': '42 accounts', 'count': 1, 'daily_limit': 42,
                                'parallel_sessions': True}, names)
            group = store.groups(cid)[0]
            store.group_update(group['id'], status='ready')
            group = store.groups(cid)[0]
            store.state(cid, 'running')
            store.import_leads('leads.json', json.dumps({'source_group_link': 'https://t.me/source',
                'members': [{'id': uid, 'username': f'person_{uid}'} for uid in range(1000, 1042)]}).encode(), cid=cid)
            store.register_source_collector(cid, 'https://t.me/source', names[0])
            store.update_lead_access_hash(cid, names[0], 1000, -999)
            gateway = TelegramCampaignGateway({}, dict.fromkeys(names, {}), ())
            gateway.lookup_lead_reference = lambda name, uid: store.lookup_lead_access_hash(cid, name, uid)
            sent = []
            clients = {}
            for index, name in enumerate(names):
                invited = set()
                async def request(request, name=name, index=index, invited=invited):
                    if type(request).__name__ == 'InviteToChannelRequest':
                        user = request.users[0]
                        self.assertEqual(user.access_hash, -999 if name == names[0] and user.user_id == 1000 else (index + 1) * 100000 + user.user_id)
                        sent.append((name, user.user_id))
                        invited.add(user.user_id)
                        return SimpleNamespace()
                    if request.participant.user_id not in invited:
                        raise UserNotParticipantError(None)
                    return SimpleNamespace(participant=SimpleNamespace())
                client = AsyncMock(side_effect=request)
                async def entity(username, index=index):
                    uid = int(username.split('_')[-1])
                    return InputUser(uid, (index + 1) * 100000 + uid)
                client.get_input_entity.side_effect = entity
                clients[name] = client
            gateway.peer = AsyncMock(side_effect=lambda group, name: (clients[name], 'destination'))
            settings = {**store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
            await asyncio.wait_for(parallel_group_additions(store, cid, group, gateway, names, settings), timeout=20)
            self.assertEqual(len(sent), 42)
            self.assertEqual(len({uid for _, uid in sent}), 42)
            self.assertEqual({name for name, _ in sent}, set(names))
            self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 42})

    async def test_confirmation_uses_healthy_session_when_owner_is_frozen(self):
        from telethon.errors import FrozenMethodInvalidError
        from telethon.tl.types import InputUser
        from group_campaigns import frozen_sessions
        with tempfile.TemporaryDirectory() as directory:
            gateway = TelegramCampaignGateway({'data_dir': directory}, {'owner': {}, 'sender': {}}, ())
            owner = AsyncMock(side_effect=FrozenMethodInvalidError(None))
            owner.get_input_entity.return_value = InputUser(123, 111)
            sender = AsyncMock(return_value=SimpleNamespace(participant=SimpleNamespace()))
            gateway.peer = AsyncMock(side_effect=lambda group, name: (owner if name == 'owner' else sender, 'peer'))
            delivery = {'resolved_id': '123', 'resolved_hash': '456', 'session_name': 'sender'}
            self.assertTrue(await gateway.check_delivery({'creator': 'owner'}, delivery))
            self.assertEqual([call.args[1] for call in gateway.peer.await_args_list], ['sender'])
            owner.assert_not_awaited()
            self.assertEqual(type(sender.await_args.args[0]).__name__, 'GetParticipantRequest')

    async def test_slow_sender_does_not_prevent_confirmation_by_another_account(self):
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {'sender': {}, 'owner': {}}, ())
        owner = AsyncMock(return_value=SimpleNamespace(participant=SimpleNamespace()))
        owner.get_input_entity.return_value = InputUser(123, 789)
        async def peer(group, name):
            if name == 'sender':
                await asyncio.Event().wait()
            return owner, 'destination'
        gateway.peer = AsyncMock(side_effect=peer)
        with patch('group_campaigns.CONFIRMATION_ACCOUNT_TIMEOUT', .01):
            result = await asyncio.wait_for(gateway.check_delivery({'id': 1, 'creator': 'owner'},
                {'id': 1, 'resolved_id': '123', 'resolved_hash': '456', 'session_name': 'sender'}), .5)
        self.assertTrue(result)
        self.assertEqual([call.args[1] for call in gateway.peer.await_args_list], ['sender', 'owner'])
        self.assertEqual(type(owner.await_args.args[0]).__name__, 'GetParticipantRequest')

    async def test_confirmation_timeout_persists_short_session_cooldown_and_rotates(self):
        from telethon.tl.types import InputUser
        from group_campaigns import session_wait_until
        with tempfile.TemporaryDirectory() as directory:
            gateway = TelegramCampaignGateway({'data_dir': directory}, {'offline': {}, 'healthy': {}}, ())
            healthy = AsyncMock(return_value=SimpleNamespace(participant=SimpleNamespace()))
            healthy.get_input_entity.return_value = InputUser(123, 456)

            async def peer(group, name):
                if name == 'offline':
                    raise TimeoutError('tempo limite excedido')
                return healthy, 'peer'

            gateway.peer = AsyncMock(side_effect=peer)
            confirmed = await gateway.check_delivery(
                {'creator': 'offline'},
                {'id': 7, 'resolved_id': '123', 'session_name': 'offline'})

            self.assertTrue(confirmed)
            self.assertEqual([call.args[1] for call in gateway.peer.await_args_list], ['offline', 'healthy'])
            self.assertIsNotNone(session_wait_until(directory, 'offline'))
            self.assertEqual(type(healthy.await_args.args[0]).__name__, 'GetParticipantRequest')


    async def test_identity_timeout_is_temporary_not_an_invalid_lead(self):
        from group_campaigns import SourceLookupPendingError
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()
        client.get_input_entity.side_effect = TimeoutError()
        with self.assertRaises(SourceLookupPendingError) as error:
            await gateway.resolve_lead(client, 'one', {'username': 'example'})
        self.assertEqual(error.exception.retry_after, 30)

    async def test_existing_member_is_not_counted_as_new_addition(self):
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(return_value=SimpleNamespace(participant=SimpleNamespace()))
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertIsNone(await gateway.invite({}, 'one', {'username': 'example'}, lambda uid: True))
        self.assertEqual(client.await_count, 1)

    async def test_lost_invite_response_checks_membership(self):
        from telethon.errors import UserNotParticipantError
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[UserNotParticipantError(None), TimeoutError(),
                                       SimpleNamespace(participant=SimpleNamespace())])
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertTrue(await gateway.invite({}, 'one', {'username': 'example'}, lambda uid: True))

    async def test_unconfirmed_invite_does_not_claim_success(self):
        from telethon.errors import UserNotParticipantError
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[UserNotParticipantError(None), SimpleNamespace(),
                                       UserNotParticipantError(None)])
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertFalse(await gateway.invite({}, 'one', {'username': 'example'}, lambda uid: True))

    def test_flood_wait_is_an_account_restriction(self):
        from telethon.errors import FloodWaitError
        from group_campaigns import session_restriction
        self.assertTrue(session_restriction(FloodWaitError(None, capture=42)))

    async def test_admin_promotion_uses_creator_and_full_rights(self):
        from telethon.tl.types import InputUser
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()
        client.get_input_entity.return_value = InputUser(123, 456)
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        group = {'creator': 'owner.session'}
        await gateway.promote_admin(group, 'example_user')
        gateway.peer.assert_awaited_once_with(group, 'owner.session')
        request = client.await_args.args[0]
        self.assertTrue(request.admin_rights.ban_users)
        self.assertTrue(request.admin_rights.add_admins)
        self.assertTrue(request.admin_rights.manage_topics)
        self.assertTrue(request.admin_rights.post_stories)
        self.assertTrue(request.admin_rights.manage_direct_messages)
        from telethon.tl.types import ChatAdminRights
        for field in ('manage_ranks', 'manage_linked_peers', 'manage_welcome_messages'):
            if hasattr(ChatAdminRights(), field):
                self.assertTrue(getattr(request.admin_rights, field))
        bytes(request.admin_rights)  # Verify the installed Telegram schema can serialize these rights.
        client.get_input_entity.assert_awaited_once_with('@example_user')

    async def test_member_count_uses_full_channel_and_does_not_guess_missing_count(self):
        from telethon.tl.functions.channels import GetFullChannelRequest
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(return_value=SimpleNamespace(full_chat=SimpleNamespace(participants_count=0)))
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        self.assertEqual(await gateway.member_count({'creator': 'owner'}), 0)
        self.assertIsInstance(client.await_args.args[0], GetFullChannelRequest)
        client.return_value = SimpleNamespace(full_chat=SimpleNamespace(participants_count=None))
        with self.assertRaises(ValueError):
            await gateway.member_count({'creator': 'owner'})

    async def test_warm_sends_selected_image(self):
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock()
        gateway.peer = AsyncMock(return_value=(client, 'peer'))
        await gateway.warm({}, 'one.session', '', image='selected.png')
        client.send_file.assert_awaited_once_with('peer', 'selected.png')
        client.send_message.assert_not_awaited()

    async def test_legacy_and_wrapped_join_results(self):
        chat = SimpleNamespace(id=123)
        legacy = SimpleNamespace(chats=[chat], updates=[])
        wrapped = type('ChatInviteJoinResultOk', (), {'updates': legacy})()
        gateway = TelegramCampaignGateway({}, {}, ())
        for result in (legacy, wrapped):
            with self.subTest(result=type(result).__name__):
                client = AsyncMock(side_effect=[SimpleNamespace(), result])
                self.assertIs(await gateway.resolve(client, 'https://t.me/+example'), chat)
                self.assertEqual(client.await_count, 2)

    async def test_missing_chats_rechecks_membership_without_rejoining(self):
        from telethon.tl.types import ChatInviteAlready
        chat = SimpleNamespace(id=123)
        client = AsyncMock(side_effect=[SimpleNamespace(), SimpleNamespace(updates=[]), ChatInviteAlready(chat)])
        gateway = TelegramCampaignGateway({}, {}, ())
        self.assertIs(await gateway.resolve(client, 'https://t.me/+example'), chat)
        self.assertEqual([type(call.args[0]).__name__ for call in client.await_args_list],
                         ['CheckChatInviteRequest', 'ImportChatInviteRequest', 'CheckChatInviteRequest'])

    async def test_pending_verification_is_not_treated_as_joined(self):
        gateway = TelegramCampaignGateway({}, {}, ())
        client = AsyncMock(side_effect=[SimpleNamespace(), SimpleNamespace(), SimpleNamespace()])
        with self.assertRaisesRegex(ValueError, 'ainda não confirmada'):
            await gateway.resolve(client, 'https://t.me/+example')


class CampaignStoreTests(unittest.TestCase):
    def test_admin_username_is_validated_and_saved(self):
        cid = self.store.create({'name': 'Admin', 'admin_username': ' @example_user '}, ['one'])
        self.assertEqual(self.store.get(cid)['settings']['admin_usernames'], ['example_user'])
        with self.assertRaises(ValueError):
            self.store.create({'name': 'Invalid', 'admin_username': 'https://t.me/example'}, ['one'])

    def test_multiple_admins_accept_separators_and_deduplicate(self):
        for value in ('@admin_one, @admin_two\n@ADMIN_ONE; @admin_three',
                      ['@admin_one', 'admin_two', 'ADMIN_ONE', '@admin_three']):
            cid = self.store.create({'name': 'Admins', 'admin_usernames': value}, ['one'])
            self.assertEqual(self.store.get(cid)['settings']['admin_usernames'],
                             ['admin_one', 'admin_two', 'admin_three'])
        with self.assertRaises(ValueError):
            self.store.create({'name': 'Invalid', 'admin_usernames': '@valid_user, invalid!'}, ['one'])

    def test_resume_generic_request_error_preserves_uncertain_delivery(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'unknown')
        for group in groups:
            self.store.group_update(group['id'], status='error', channel_id='123', access_hash='456',
                                    creator='one.session', invite='https://t.me/+existing',
                                    error='Request was unsuccessful 1 time(s)')
        self.store.state(cid, 'paused')
        self.store.prepare_start(cid)
        self.assertTrue(all(g['status'] == 'ready' for g in self.store.groups(cid)))
        replacement = self.store.claim(cid, groups[0]['id'])
        self.assertNotEqual(replacement['lead_id'], delivery['lead_id'])
        self.assertEqual(self.store.snapshot()['campaigns'][0]['counts'], {'unknown': 1, 'sending': 1})

    def test_resume_recovers_saved_group_after_invite_peer_cast_error(self):
        cid, groups = self.task()
        for group in groups:
            self.store.group_update(
                group['id'], status='error', channel_id=str(1000 + group['id']),
                access_hash='456', creator='one.session', invite='https://t.me/+existing',
                error='Cannot cast NoneType to InputPeer (caused by InviteToChannelRequest)'
            )
        self.store.state(cid, 'paused')

        self.store.prepare_start(cid)

        self.assertEqual(self.store.get(cid)['status'], 'running')
        self.assertTrue(all(group['status'] == 'ready' and not group['error'] for group in self.store.groups(cid)))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CampaignStore(self.temp.name)

    def task(self, **values):
        cid = self.store.create(dict(name='Teste', count=2, daily_limit=1, **values), ['one.session', 'two.session'])
        for group in self.store.groups(cid):
            self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        return cid, self.store.groups(cid)

    def leads(self, count=10):
        return self.store.import_leads('leads.json', json.dumps({'members': [{'id': 100 + n, 'username': f'lead_{n}', 'access_hash': 9000000000000000000 + n} for n in range(count)]}).encode(), cid=next(iter(self.store.snapshot()['campaigns']), {}).get('id'))

    def test_compact_list_keeps_progress_and_skips_task_history(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        self.store.event(cid, 'Evento da tarefa aberta')
        other_id, _ = self.task()
        self.store.event(other_id, 'Evento de outra tarefa')
        with patch.object(self.store, 'present_events', side_effect=AssertionError('A lista não deve carregar histórico')):
            listing = self.store.task_list()['campaigns']
        selected = next(task for task in listing if task['id'] == cid)
        self.assertTrue(selected['summary_only'])
        self.assertEqual(selected['counts'], {'added': 1})
        self.assertEqual(selected['groups'][0]['today_added'], 1)
        self.assertNotIn('events', selected)
        detail = self.store.snapshot(cid)['campaigns']
        self.assertEqual([task['id'] for task in detail], [cid])
        self.assertIn('Evento da tarefa aberta', [event['message'] for event in detail[0]['events']])

    def test_delivery_counts_use_indexed_lookup_for_large_selected_base(self):
        cid, groups = self.task()
        group = groups[0]
        self.leads(1703)
        with self.store.db() as conn:
            first_id = conn.execute('SELECT min(id) FROM leads').fetchone()[0]
            alias_id = conn.execute("INSERT INTO leads(payload,canonical_id,created) VALUES('{}',?,?)",
                                    (first_id, time.time())).lastrowid
            conn.execute('UPDATE campaign_leads SET lead_id=? WHERE campaign_id=? AND lead_id=?',
                         (alias_id, cid, first_id))
            conn.execute("""INSERT INTO deliveries(campaign_id,group_id,slot,lead_id,scope,day,status)
                            SELECT ?,?,?,id,0,'historic','added' FROM leads WHERE id<>?""",
                         (cid, group['id'], group['slot'], alias_id))

        with self.store.db() as conn:
            # Count virtual-machine steps, rather than relying on a wall-clock deadline.
            callbacks = iter(range(100))
            conn.set_progress_handler(lambda: next(callbacks, None) is None, 5000)
            try:
                self.assertEqual(self.store._delivery_counts(conn, cid), {'added': 1703})
                self.assertEqual(self.store._lead_progress(conn, cid)['completed'], 1703)
            finally:
                conn.set_progress_handler(None, 0)
        self.assertEqual(self.store.task_list()['campaigns'][0]['counts'], {'added': 1703})
        self.assertEqual(self.store.dashboard_summary()['campaigns'][0]['counts'], {'added': 1703})

    def test_legacy_quota_read_does_not_upgrade_concurrent_wal_snapshot(self):
        cid, groups = self.task()
        self.leads(2)
        group = groups[0]
        today = day_key()
        with self.store.db() as conn:
            lead_id = conn.execute('SELECT min(id) FROM leads').fetchone()[0]
            conn.execute("""INSERT INTO deliveries(campaign_id,group_id,slot,lead_id,scope,day,status)
                            VALUES(?,?,?,?,0,?,'added')""", (cid, group['id'], group['slot'], lead_id, today))

        with self.store.db() as reader:
            reader.execute('BEGIN')
            self.assertEqual(self.store._delivery_counts(reader, cid), {'added': 1})
            with self.store.db() as writer:
                writer.execute('UPDATE campaigns SET name=? WHERE id=?', ('Atualizado', cid))
            self.assertEqual(self.store.quota_cycle(reader, cid, group['slot']), (today, None))

        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)
        self.assertIsNone(self.store.claim(cid, group['id']))
        with self.store.db() as conn:
            token = conn.execute('SELECT token FROM quota_cycles WHERE campaign_id=?', (cid,)).fetchone()[0]
            self.assertEqual(conn.execute('SELECT day FROM deliveries WHERE lead_id=?', (lead_id,)).fetchone()[0], token)

    def test_import_extraction_index_loads_all_groups_and_counts_duplicates(self):
        cid, _ = self.task()
        files = []
        for number, ids in enumerate(([101, 102], [102, 103]), 1):
            name = f'members_export_grupo_{number:02}_test.json'
            Path(self.temp.name, name).write_text(json.dumps({
                'source_group_link': f'https://t.me/source{number}',
                'members': [{'id': uid} for uid in ids],
            }), encoding='utf-8')
            files.append({'filename': name})
        stats = self.store.import_leads('index.json', json.dumps({'files': files}).encode(), cid=cid)
        self.assertEqual(stats['read'], 4)
        self.assertEqual(stats['task_total'], 3)
        self.assertEqual(stats['duplicates'], 1)
        self.assertTrue(all(row.get('source_group_link') for row in self.store.export_leads(cid)))
        self.assertTrue(any('4 registros lidos' in event['message'] for event in self.store.snapshot()['campaigns'][0]['events']))

    def test_import_extraction_index_rejects_missing_or_unsafe_files_without_replacing(self):
        cid, _ = self.task()
        self.leads(2)
        for name in ('members_export_grupo_missing.json', '../members_export_grupo_test.json',
                     'members_export_grupo_..\\outside.json'):
            with self.assertRaises(ValueError):
                self.store.import_leads('index.json', json.dumps({'files': [{'filename': name}]}).encode(), cid=cid)
            self.assertEqual(self.store.lead_count(cid), 2)

    def test_recovery_releases_legacy_contacts_confirmed_absent(self):
        cid, groups = self.task()
        self.leads(1)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'failed', 'Reconciliação: lead não participa do grupo; vaga liberada sem reenviar o convite.')
        self.store.recover()
        self.assertEqual(self.store.claim(cid, groups[0]['id'])['id'], delivery['id'])

    def test_retry_follows_task_scope_to_another_group(self):
        cid, groups = self.task(dedup='task')
        self.leads(1)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'retry')
        second = self.store.claim(cid, groups[1]['id'])
        self.assertEqual(second['id'], first['id'])
        with self.store.db() as conn:
            row = conn.execute('SELECT group_id,slot FROM deliveries WHERE id=?', (second['id'],)).fetchone()
        self.assertEqual((row['group_id'], row['slot']), (groups[1]['id'], groups[1]['slot']))

    def test_retry_follows_replaced_group_slot(self):
        cid, groups = self.task(dedup='group')
        self.leads(1)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'retry')
        self.store.state(cid, 'paused')
        self.store.edit_group(cid, groups[0]['id'], {'replace': True})
        replacement = self.store.groups(cid)[0]
        self.store.group_update(replacement['id'], status='ready')
        self.store.state(cid, 'running')
        self.assertEqual(self.store.claim(cid, replacement['id'])['id'], first['id'])

    def test_member_access_failure_marks_group_unavailable(self):
        from telethon.errors import ChannelPrivateError
        cid, groups = self.task()
        gateway = SimpleNamespace(member_count=AsyncMock(side_effect=ChannelPrivateError(None)))
        asyncio.run(self.store.refresh_member_count(groups[0], gateway))
        saved = self.store.groups(cid)[0]
        self.assertEqual(saved['status'], 'error')
        self.assertIn('[ACESSO]', saved['error'])
        self.assertEqual(self.store.groups(cid)[1]['status'], 'ready')

    def test_full_quota_group_is_still_monitored_for_access_failure(self):
        from telethon.errors import ChannelPrivateError
        cid, groups = self.task()
        self.leads(1)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        store = self.store
        checked = []

        async def member_count(group):
            checked.append(group['id'])
            if group['id'] == groups[0]['id']:
                raise ChannelPrivateError(None)
            store.state(cid, 'paused')
            return 10

        gateway = SimpleNamespace(member_count=member_count, close=AsyncMock())
        for group in groups:
            store.group_update(group['id'], channel_id=str(group['id']), creator='one.session')
        asyncio.run(campaign_loop(store, cid, gateway))
        self.assertEqual(checked, [group['id'] for group in groups])
        self.assertEqual(store.groups(cid)[0]['status'], 'error')

    def test_member_network_failure_does_not_mark_group_unavailable(self):
        cid, groups = self.task()
        gateway = SimpleNamespace(member_count=AsyncMock(side_effect=TimeoutError()))
        asyncio.run(self.store.refresh_member_count(groups[0], gateway))
        self.assertEqual(self.store.groups(cid)[0]['status'], 'ready')

    def test_timing_uses_confirmations_and_survives_log_clear(self):
        cid, groups = self.task(limit_scope='task')
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        timing = self.store.snapshot()['campaigns'][0]['timing']
        self.assertIsNotNone(timing['cycle_started_at'])
        self.assertIsNone(timing['goal_reached_at'])
        self.store.finish(delivery['id'], 'added')
        timing = self.store.snapshot()['campaigns'][0]['timing']
        self.assertGreaterEqual(timing['goal_reached_at'], timing['cycle_started_at'])
        self.store.clear_events(cid)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['timing'], timing)
        with self.store.db() as conn:
            conn.execute('UPDATE deliveries SET confirmed_at=NULL')
        self.assertIsNone(self.store.snapshot()['campaigns'][0]['timing']['goal_reached_at'])

    def test_clear_logs_preserves_deliveries_quota_and_other_campaign(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        other = self.store.create({'name': 'Other'}, ['one.session'])
        self.store.event(other, 'Keep this')
        before = next(t for t in self.store.snapshot()['campaigns'] if t['id'] == cid)
        cutoff = self.store.clear_events(cid)
        after = next(t for t in self.store.snapshot()['campaigns'] if t['id'] == cid)
        self.assertEqual(after['events'], [])
        for key in ('counts', 'groups', 'settings', 'status', 'lead_count'):
            self.assertEqual(before[key], after[key])
        self.store.event(cid, 'New event')
        tasks = {t['id']: t for t in CampaignStore(self.temp.name).snapshot()['campaigns']}
        self.assertEqual(tasks[cid]['logs_cleared_through'], cutoff)
        self.assertGreater(tasks[cid]['events'][0]['id'], cutoff)
        self.assertEqual(tasks[other]['events'][0]['message'], 'Keep this')
        with self.assertRaises(ValueError):
            self.store.clear_events(99999)

    def test_resume_recovers_invite_error_without_resetting_leads_or_quota(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'unknown')
        for group in groups:
            self.store.group_update(group['id'], status='error', channel_id=str(1000 + group['id']),
                                    access_hash='123', creator='one.session', invite='https://t.me/+existing',
                                    error="'ChatInviteJoinResultOk' object has no attribute 'chats'")
        self.store.state(cid, 'paused', 'Todos os grupos precisam de revisão ou substituição.')
        self.store.prepare_start(cid)
        self.assertEqual(self.store.get(cid)['status'], 'running')
        self.assertTrue(all(group['status'] == 'ready' and not group['error'] for group in self.store.groups(cid)))
        self.assertEqual([group['id'] for group in self.store.groups(cid)], [group['id'] for group in groups])
        replacement = self.store.claim(cid, groups[0]['id'])
        self.assertNotEqual(replacement['lead_id'], delivery['lead_id'])
        self.assertEqual(self.store.snapshot()['campaigns'][0]['counts'], {'unknown': 1, 'sending': 1})

    def test_resume_preserves_warmup_and_restarts_groups_in_review(self):
        import time
        cid, groups = self.task(warming=True, messages='Olá')
        until = time.time() + 3600
        self.store.group_update(groups[0]['id'], status='error', channel_id='123', access_hash='456',
                                creator='one.session', invite='https://t.me/+existing', warm_until=until,
                                error="'ChatInviteJoinResultOk' object has no attribute 'chats'")
        self.store.group_update(groups[1]['id'], status='error', error='CHANNEL_PRIVATE')
        self.store.state(cid, 'paused')
        self.store.prepare_start(cid)
        current = self.store.groups(cid)
        self.assertEqual(current[0]['status'], 'warming')
        self.assertEqual(current[0]['warm_until'], until)
        self.assertEqual(current[1]['status'], 'pending')
        self.assertFalse(current[1]['error'])

    def test_custom_group_names_override_count_and_preserve_exact_titles(self):
        cid = self.store.create({'name': 'Minha tarefa', 'count': 10, 'group_names': '\ufeffOfertas VIP\r\n\r\n Tecnologia & Amigos 🎉 \n'}, ['one.session'])
        self.assertEqual([group['title'] for group in self.store.groups(cid)], ['Ofertas VIP', 'Tecnologia & Amigos 🎉'])
        for names in [['a'] * 31, ['x' * 101], [123], ['Nome\nOutro']]:
            with self.assertRaises(ValueError):
                self.store.create({'name': 'Invalid', 'group_names': names}, ['one.session'])

    def test_delay_range_and_legacy_fixed_interval(self):
        cid, _ = self.task(delay_min=1, delay_max=29)
        settings = self.store.get(cid)['settings']
        self.assertEqual((settings['delay_min'], settings['delay_max']), (1, 29))
        legacy, _ = self.task(delay=45)
        settings = self.store.get(legacy)['settings']
        self.assertEqual((settings['delay_min'], settings['delay_max']), (45, 45))
        for minimum, maximum in [(0, 29), (30, 29), (1, 3601)]:
            with self.assertRaises(ValueError):
                self.task(delay_min=minimum, delay_max=maximum)

    def test_each_campaign_only_consumes_its_own_file(self):
        first, first_groups = self.task()
        second, second_groups = self.task()
        self.store.import_leads('first.txt', b'@first_person', cid=first)
        self.store.import_leads('second.txt', b'@second_person', cid=second)
        self.assertEqual(self.store.claim(first, first_groups[0]['id'])['payload']['username'], 'first_person')
        self.assertEqual(self.store.claim(second, second_groups[0]['id'])['payload']['username'], 'second_person')
        tasks = {task['id']: task for task in self.store.snapshot()['campaigns']}
        self.assertEqual(tasks[first]['lead_source']['filename'], 'first.txt')
        self.assertEqual(tasks[second]['lead_count'], 1)

    def test_append_keeps_existing_contacts_and_other_task_isolated(self):
        first, groups = self.task()
        second, _ = self.task()
        self.store.import_leads('first.txt', b'@first_person', cid=first)
        self.store.import_leads('other.txt', b'@other_person', cid=second)
        result = self.store.import_leads('more.txt', b'@FIRST_PERSON\n@new_person\n@new_person', cid=first, mode='append')
        self.assertEqual(result['task_total'], 2)
        self.assertEqual(result['added'], 1)
        self.assertEqual(result['duplicates'], 2)
        self.assertEqual({row['username'] for row in self.store.export_leads(first)}, {'first_person', 'new_person'})
        self.assertEqual([row['username'] for row in self.store.export_leads(second)], ['other_person'])
        delivery = self.store.claim(first, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        self.store.import_leads('again.txt', b'@first_person\n@new_person', cid=first, mode='append')
        next_delivery = self.store.claim(first, groups[1]['id'])
        self.assertNotEqual(next_delivery['payload']['username'], delivery['payload']['username'])
        with self.assertRaises(ValueError):
            self.store.import_leads('empty.txt', b'', cid=first, mode='append')
        self.assertEqual(len(self.store.export_leads(first)), 2)
        with self.assertRaises(ValueError):
            self.store.import_leads('file.txt', b'@valid_person', cid=first, mode='invalid')

    def test_snapshot_counts_only_history_from_current_lead_base(self):
        cid, groups = self.task()
        self.store.import_leads('old.txt', b'@old_person', cid=cid)
        old_delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(old_delivery['id'], 'added')

        self.store.import_leads('new.txt', b'@new_person', cid=cid, mode='replace')
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)

        self.assertEqual(task['lead_count'], 1)
        self.assertEqual(task['counts'], {})

    def test_old_shared_bank_is_not_assigned_to_any_task(self):
        self.store.import_leads('old.txt', b'@old_person')
        cid, groups = self.task()
        self.assertIsNone(self.store.claim(cid, groups[0]['id']))
        self.assertIsNone(self.store.snapshot()['campaigns'][0]['lead_source'])

    def test_replacing_file_preserves_delivery_history_and_other_task_list(self):
        first, groups = self.task()
        second, other_groups = self.task()
        self.store.import_leads('one.txt', b'@already_used\n@old_unused', cid=first)
        delivery = self.store.claim(first, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        self.store.import_leads('two.txt', b'@other_person', cid=second)
        self.store.import_leads('replacement.txt', b'@already_used\n@new_person', cid=first)
        self.assertEqual(self.store.claim(first, groups[1]['id'])['payload']['username'], 'new_person')
        self.assertEqual(self.store.claim(second, other_groups[0]['id'])['payload']['username'], 'other_person')
        with self.assertRaises(ValueError):
            self.store.import_leads('empty.txt', b'', cid=first)
        task = next(t for t in self.store.snapshot()['campaigns'] if t['id'] == first)
        self.assertEqual(task['lead_source']['filename'], 'replacement.txt')
        self.assertEqual(task['counts']['added'], 1)

    def test_import_is_additive_and_deduplicates_aliases(self):
        self.assertEqual(self.leads(3)['added'], 3)
        self.assertEqual(self.leads(5)['added'], 2)
        self.assertEqual(self.store.import_leads('leads.txt', b'@LEAD_0\nhttps://t.me/lead_1\nnot valid')['duplicates'], 2)
        self.assertEqual(self.store.snapshot()['total_leads'], 5)
        with self.store.db() as conn:
            payload = json.loads(conn.execute('SELECT payload FROM leads LIMIT 1').fetchone()[0])
            self.assertEqual(payload['access_hash'], 9000000000000000000)

    def test_parallel_claims_respect_daily_quota_and_unique_leads(self):
        cid, groups = self.task()
        self.leads()
        with ThreadPoolExecutor(max_workers=8) as pool:
            reservations = list(pool.map(lambda index: self.store.claim(cid, groups[index % 2]['id']), range(20)))
        reserved = [item for item in reservations if item]
        self.assertEqual(len(reserved), 2)
        self.assertEqual(len({item['lead_id'] for item in reserved}), 2)

    def test_enriched_import_merges_identities_without_reusing_delivered_lead(self):
        cid, groups = self.task()
        self.store.import_leads('leads.json', b'[{"id":123}]', cid=cid)
        self.store.import_leads('leads.txt', b'@same_lead', cid=cid)
        reserved = self.store.claim(cid, groups[0]['id'])
        self.store.finish(reserved['id'], 'added')
        self.store.import_leads('leads.json', b'[{"id":123,"username":"same_lead"}]', cid=cid)
        self.assertEqual(self.store.snapshot()['total_leads'], 1)
        self.assertIsNone(self.store.claim(cid, groups[1]['id']))

    def test_replacement_preserves_history_and_daily_quota(self):
        cid, groups = self.task()
        self.leads()
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'added')
        self.store.state(cid, 'paused')
        self.store.edit_group(cid, groups[0]['id'], {'replace': True, 'reference': 'https://t.me/+example'})
        new_group = self.store.groups(cid)[0]
        self.store.group_update(new_group['id'], status='ready')
        self.store.state(cid, 'running')
        self.assertIsNone(self.store.claim(cid, new_group['id']))
        with patch('group_campaigns.time.time', return_value=__import__('time').time() + 86401):
            second = self.store.claim(cid, new_group['id'])
        self.assertNotEqual(first['lead_id'], second['lead_id'])
        with self.store.db() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM groups').fetchone()[0], 3)

    def test_banned_group_replacement_keeps_other_slots_and_records_reason(self):
        cid, groups = self.task()
        self.store.state(cid, 'paused')
        self.store.group_update(groups[0]['id'], status='error', error='ChannelPrivateError')
        self.store.edit_group(cid, groups[0]['id'], {'replace': True, 'replacement_reason': 'banned'})
        current = self.store.groups(cid)
        replacement = next(group for group in current if group['slot'] == groups[0]['slot'])
        self.assertNotEqual(replacement['id'], groups[0]['id'])
        self.assertEqual(replacement['status'], 'pending')
        self.assertEqual(replacement['reference'], '')
        self.assertIn(groups[1]['id'], [group['id'] for group in current])
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertTrue(any('indicação de banimento' in event['message'] for event in task['events']))

    def test_per_group_dedup_allows_one_delivery_in_each_slot(self):
        cid, groups = self.task(dedup='group')
        self.leads(1)
        first = self.store.claim(cid, groups[0]['id'])
        second = self.store.claim(cid, groups[1]['id'])
        self.assertEqual(first['lead_id'], second['lead_id'])

    def test_task_daily_limit_spans_groups(self):
        cid, groups = self.task(limit_scope='task')
        self.leads()
        self.assertIsNotNone(self.store.claim(cid, groups[0]['id']))
        self.assertIsNone(self.store.claim(cid, groups[1]['id']))

    def test_resolved_telegram_identity_cannot_be_sent_twice(self):
        cid, groups = self.task()
        self.leads(2)
        first = self.store.claim(cid, groups[0]['id'])
        second = self.store.claim(cid, groups[1]['id'])
        self.assertTrue(self.store.reserve_identity(first['id'], 123456))
        self.assertFalse(self.store.reserve_identity(second['id'], 123456))

    def test_restart_keeps_unknown_leads_reserved(self):
        cid, groups = self.task()
        self.leads()
        first = self.store.claim(cid, groups[0]['id'])
        self.store.group_update(groups[1]['id'], status='creating')
        restarted = CampaignStore(self.temp.name)
        restarted.recover()
        self.assertEqual(restarted.get(cid)['status'], 'running')
        self.assertEqual(restarted.groups(cid)[1]['status'], 'error')
        self.assertEqual(restarted.snapshot()['campaigns'][0]['counts'], {'unknown': 1})
        restarted.state(cid, 'running')
        with patch('group_campaigns.time.time', return_value=__import__('time').time() + 86401):
            second = restarted.claim(cid, groups[0]['id'])
        self.assertNotEqual(first['lead_id'], second['lead_id'])

    def test_new_leads_can_be_consumed_by_waiting_task(self):
        cid, groups = self.task()
        self.assertIsNone(self.store.claim(cid, groups[0]['id']))
        self.leads(1)
        self.assertIsNotNone(self.store.claim(cid, groups[0]['id']))

    def test_user_databases_are_isolated(self):
        self.leads()
        other = CampaignStore(str(Path(self.temp.name) / 'other'))
        self.assertEqual(other.snapshot()['total_leads'], 0)

    def test_cannot_replace_running_or_foreign_group(self):
        cid, groups = self.task()
        with self.assertRaises(ValueError):
            self.store.edit_group(cid, groups[0]['id'], {'replace': True})
        other, _ = self.task()
        self.store.state(other, 'paused')
        with self.assertRaises(ValueError):
            self.store.edit_group(other, groups[0]['id'], {'replace': True})

    def test_runner_creates_warms_and_distributes(self):
        cid = self.store.create({'name': 'Teste', 'count': 1, 'warming': True, 'messages': 'Olá\nBem-vindo',
                                 'admin_usernames': '@admin_one, @admin_two', 'delay_min': 1, 'delay_max': 29}, ['one.session'])
        self.leads(1)
        self.store.state(cid, 'running')
        store = self.store
        calls = []

        class Gateway:
            async def create(self, group, name, persist):
                calls.append('create')
                persist(channel_id='100', access_hash='123', creator=name)
                return {'channel_id': '100', 'access_hash': '123', 'creator': name, 'invite': 'https://t.me/+test'}

            async def promote_admin(self, group, username):
                calls.append(username)
                if username == 'admin_one':
                    raise ValueError('Usuário indisponível')

            async def warm(self, group, name, phrase):
                calls.append('warm')
                store.group_update(group['id'], warm_until=1)

            async def invite(self, group, name, payload, reserve_identity):
                calls.append('invite')
                assert reserve_identity(payload['id'])
                store.state(cid, 'paused')
                return True

            async def close(self):
                calls.append('close')

        # Fast-forward waits; no Telegram requests are made.
        with patch('group_campaigns.time.monotonic', side_effect=(n * 10000 for n in range(1000))), patch('group_campaigns.random.randint', return_value=7) as choose_delay:
            asyncio.run(campaign_loop(store, cid, Gateway()))
        self.assertGreaterEqual(choose_delay.call_count, 2)
        choose_delay.assert_called_with(1, 29)
        self.assertEqual(calls, ['create', 'admin_one', 'admin_two', 'warm', 'invite', 'close'])
        events = self.store.snapshot()['campaigns'][0]['events']
        self.assertTrue(any('não foi possível promover @admin_one' in event['message'] for event in events))
        self.assertTrue(any('@admin_two definido como administrador' in event['message'] for event in events))
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 1})

    def test_deactivated_account_is_excluded_only_for_its_task(self):
        cid, groups = self.task(dedup='group')
        other, other_groups = self.task(dedup='group')
        self.leads(2)
        source = json.dumps({'members': self.store.export_leads(other)}).encode()
        self.store.import_leads('leads.json', source, cid=cid)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'failed', 'Conta desativada', error_kind='InputUserDeactivatedError')
        next_delivery = self.store.claim(cid, groups[1]['id'])
        self.assertNotEqual(next_delivery['lead_id'], first['lead_id'])
        self.assertEqual(len(self.store.export_leads(cid)), 1)
        self.assertEqual(len(self.store.export_leads(other)), 2)
        self.assertEqual(self.store.claim(other, other_groups[0]['id'])['lead_id'], first['lead_id'])
        self.store.import_leads('leads.json', source, cid=cid)  # Same-file reimport keeps exclusions.
        self.assertEqual(len(self.store.export_leads(cid)), 1)
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['excluded_lead_count'], 1)
        self.assertTrue(any('retirado da base ativa' in event['message'] for event in task['events']))

    def test_privacy_restrictions_and_unknown_results_are_not_excluded(self):
        cid, groups = self.task(dedup='group')
        self.leads(3)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'failed', 'Privacy restriction', error_kind='UserPrivacyRestrictedError')
        second = self.store.claim(cid, groups[0]['id'])
        self.store.finish(second['id'], 'unknown', 'Timed out', error_kind='TimeoutError')
        self.assertEqual(len(self.store.export_leads(cid)), 3)
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['excluded_lead_count'], 0)

    def test_import_preserves_source_group_as_metadata_without_excluding_lead(self):
        cid, groups = self.task()
        self.store.import_leads('source.json', json.dumps({'source_group_link': 'https://t.me/source',
            'members': [{'id': 123, 'access_hash': 456}]}).encode(), cid=cid)
        self.assertEqual(self.store.export_leads(cid)[0]['source_group_link'], 'https://t.me/source')
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.reference_failed(delivery['id'], 'one.session', ['one.session'], 'Referência rejeitada')
        self.assertEqual(len(self.store.export_leads(cid)), 0)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['active_lead_count'], 0)

    def test_legacy_reference_exclusions_are_restored_on_recovery(self):
        cid, groups = self.task(dedup='group')
        self.leads(2)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'failed', 'Referência indisponível')
        with self.store.db() as conn:
            conn.execute('INSERT INTO campaign_lead_exclusions VALUES(?,?,?,?)', (cid, first['lead_id'], 'LeadReferenceInvalidError', 1))
        self.assertEqual(len(self.store.export_leads(cid)), 1)
        self.store.recover()
        self.assertEqual(len(self.store.export_leads(cid)), 2)
        with self.store.db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM deliveries WHERE id=?', (first['id'],)).fetchone()['status'], 'retry')
        self.store.recover()
        self.assertEqual(len(self.store.export_leads(cid)), 2)

    def test_reference_retries_use_all_selected_accounts_then_continue_with_next_lead(self):
        names = [f'account-{index}' for index in range(58)]
        cid = self.store.create({'name': 'Bounded retries', 'count': 1, 'daily_limit': 35}, names)
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(4)
        ids = []
        for index, name in enumerate(names):
            delivery = self.store.claim(cid, group['id'], session_name=name)
            ids.append(delivery['id'])
            self.assertEqual(self.store.reference_failed(delivery['id'], name, names, 'hash indisponível'), index == len(names) - 1)
        self.assertEqual(len(set(ids)), 1)
        following = self.store.claim(cid, group['id'], session_name=names[3])
        self.assertNotEqual(following['id'], ids[0])
        self.assertEqual(len(self.store.export_leads(cid)), 3)
        self.store.state(cid, 'paused')
        self.store.prepare_start(cid)
        with self.store.db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM deliveries WHERE id=?', (ids[0],)).fetchone()['status'], 'failed')
        self.assertEqual(len(self.store.export_leads(cid)), 3)

    def test_parallel_batch_tries_unresolved_reference_with_all_selected_accounts(self):
        from group_campaigns import parallel_group_additions, LeadReferenceInvalidError
        names = [f'account-{index}' for index in range(58)]
        cid = self.store.create({'name': 'Retry cap', 'count': 1, 'daily_limit': 35}, names)
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(1)
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                raise LeadReferenceInvalidError('referência indisponível')

        asyncio.run(parallel_group_additions(self.store, cid, group, Gateway(), names, self.store.get(cid)['settings']))
        self.assertEqual(len(calls), len(names))
        self.assertEqual(len(set(calls)), len(names))
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['counts'], {'failed': 1})
        self.assertEqual(task['excluded_lead_count'], 1)
        self.assertEqual(task['groups'][0]['today'], 0)
        self.assertEqual(len(self.store.export_leads(cid)), 0)

    def test_unknown_replacement_respects_parallel_quota_and_keeps_original_lead(self):
        for scope in ('task', 'group'):
            with self.subTest(scope=scope):
                cid, groups = self.task(limit_scope=scope)
                self.leads(20)
                first = self.store.claim(cid, groups[0]['id'])
                self.store.finish(first['id'], 'unknown', 'Resposta perdida')
                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(lambda _: self.store.claim(cid, groups[0]['id']), range(16)))
                replacements = [r for r in results if r]
                self.assertEqual(len(replacements), 1)
                self.assertNotEqual(replacements[0]['lead_id'], first['lead_id'])
                self.store.finish(replacements[0]['id'], 'added')
                self.assertIsNone(self.store.claim(cid, groups[0]['id']))
                task = next(t for t in self.store.snapshot()['campaigns'] if t['id'] == cid)
                self.assertEqual(task['counts'], {'unknown': 1, 'added': 1})
                self.assertEqual(task['groups'][0]['today_added'], 1)

    def test_full_reservations_are_not_reported_as_confirmed_goal(self):
        for status in ('sending', 'unknown', 'added'):
            with self.subTest(status=status):
                cid, groups = self.task()
                self.leads(2)
                first = self.store.claim(cid, groups[0]['id'])
                if status != 'sending':
                    self.store.finish(first['id'], status)
                delivery, reason = self.store.claim(cid, groups[0]['id'], diagnose=True)
                if status == 'unknown':
                    self.assertIsNotNone(delivery)
                    self.assertNotEqual(delivery['lead_id'], first['lead_id'])
                    continue
                self.assertIsNone(delivery)
                if status == 'added':
                    self.assertIn('concluída', reason)
                    self.assertIn('1/1 adições confirmadas', reason)
                else:
                    self.assertIn('temporariamente reservadas', reason)
                    self.assertIn('0/1 confirmados', reason)
                    self.assertIn('ainda não foi concluída', reason)
                    self.assertNotIn('foi atingida', reason)

    def test_empty_claim_diagnosis_counts_unique_contacts_once(self):
        cid, groups = self.task()
        self.store.import_leads('first.txt', b'@same_person', cid=cid)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'failed', 'recusado')

        self.store.import_leads(
            'second.json', json.dumps({'members': [{'id': 999}]}).encode(),
            cid=cid, mode='append')
        second = self.store.claim(cid, groups[0]['id'])
        self.store.finish(second['id'], 'unresolved', 'referência pendente')

        self.store.import_leads(
            'merge.json', json.dumps({'members': [
                {'id': 999, 'username': 'same_person'}
            ]}).encode(), cid=cid, mode='append')
        with self.store.db() as conn:
            conn.execute('UPDATE leads SET canonical_id=? WHERE id=?',
                         (first['lead_id'], second['lead_id']))
        # Importing a richer reference reopens unresolved deliveries; restore
        # the terminal history used by this diagnosis scenario.
        self.store.finish(second['id'], 'unresolved', 'referência pendente')

        delivery, reason = self.store.claim(cid, groups[0]['id'], diagnose=True)
        self.assertIsNone(delivery)
        self.assertEqual(self.store.lead_count(cid), 1)
        self.assertIn('1 contato único', reason)
        self.assertIn('1 com referência pendente', reason)
        self.assertNotIn('1 recusados', reason)

    def test_parallel_exhausted_group_with_blocked_sessions_does_not_repeat_wait_log(self):
        from group_campaigns import parallel_group_additions
        names = [f'account-{n}.session' for n in range(33)]
        cid = self.store.create({'name': 'Grupo 4 sem contatos disponíveis', 'count': 4,
                                 'dedup': 'group', 'parallel_sessions': True}, names)
        group = self.store.groups(cid)[3]
        self.store.group_update(group['id'], status='ready')
        self.leads(3820)
        counts = {'added': 2385, 'unknown': 653, 'unresolved': 12, 'failed': 767, 'skipped': 3}
        history = [status for status, count in counts.items() for _ in range(count)]
        with self.store.db() as conn:
            leads = conn.execute('SELECT lead_id FROM campaign_leads WHERE campaign_id=? ORDER BY lead_id', (cid,))
            conn.executemany('INSERT INTO deliveries(campaign_id,group_id,slot,lead_id,scope,day,status) VALUES(?,?,4,?,4,?,?)',
                             [(cid, group['id'], lead['lead_id'], 'previous-cycle', status)
                              for lead, status in zip(leads, history)])
        until = (datetime.now() + timedelta(hours=1)).isoformat()
        Path(self.temp.name, 'session_floods.json').write_text(
            json.dumps({name: until for name in names[-5:]}), encoding='utf-8')
        settings = self.store.get(cid)['settings']
        gateway = SimpleNamespace(invite=AsyncMock())
        real_wait = asyncio.wait

        async def short_monitor(tasks, timeout):
            return await real_wait(tasks, timeout=0.05)

        async def round_with_waiting_sessions():
            self.store.state(cid, 'running')
            with patch.object(self.store, 'claim', wraps=self.store.claim) as claim:
                async def pause_after_checks():
                    while claim.call_count < 28:
                        await asyncio.sleep(0.01)
                    self.store.state(cid, 'paused')

                attempts, _ = await asyncio.wait_for(asyncio.gather(
                    parallel_group_additions(self.store, cid, group, gateway, names, settings),
                    pause_after_checks()), timeout=10)
                self.assertEqual(attempts, 0)
                self.assertEqual(claim.call_count, 28)

        with patch('group_campaigns.asyncio.wait', new=short_monitor):
            asyncio.run(round_with_waiting_sessions())
            with self.store.db() as conn:
                conn.execute('UPDATE events SET created=created-600 WHERE campaign_id=?', (cid,))
            asyncio.run(round_with_waiting_sessions())

        task = self.store.snapshot()['campaigns'][0]
        events = task['events']
        waits = [event for event in events if 'aguardando porque' in event['message']]
        gateway.invite.assert_not_awaited()
        self.assertEqual(len(task['session_waits']), 5)
        self.assertEqual(task['counts'], counts)
        self.assertEqual(len(waits), 1)
        self.assertIn('3820 contatos únicos', waits[0]['message'])
        self.assertIn('653 aguardando confirmação', waits[0]['message'])
        self.assertFalse(any('executor ativo' in event['message'] or 'rodada' in event['message']
                             or 'execução simultânea iniciada' in event['message'] for event in events))

    def test_reference_failure_is_retried_only_by_a_different_session(self):
        cid, groups = self.task()
        self.leads(1)
        first = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.assertFalse(self.store.reference_failed(first['id'], 'one.session', ['one.session', 'two.session'], 'hash rejeitado'))
        self.assertIsNone(self.store.claim(cid, groups[0]['id'], session_name='one.session'))
        second = self.store.claim(cid, groups[0]['id'], session_name='two.session')
        self.assertEqual(first['id'], second['id'])
        self.assertTrue(self.store.reference_failed(second['id'], 'two.session', ['one.session', 'two.session'], 'hash rejeitado'))
        self.assertIsNone(self.store.claim(cid, groups[0]['id']))
        self.assertEqual(len(self.store.export_leads(cid)), 0)
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['counts'], {'failed': 1})
        self.assertEqual(task['excluded_lead_count'], 1)
        self.assertEqual(task['active_lead_count'], 0)
        self.assertEqual(len(self.store.export_leads(cid)), 0)

    def test_reimporting_exhausted_lead_reactivates_it_for_corrected_reference(self):
        cid, groups = self.task()
        self.store.import_leads('bad.json', json.dumps([{'id': 123, 'access_hash': 456}]).encode(), cid=cid)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.reference_failed(delivery['id'], 'one.session', ['one.session'], 'hash inválido')
        self.assertEqual(self.store.export_leads(cid), [])
        self.store.import_leads('fixed.json', json.dumps([{'id': 123, 'access_hash': 789}]).encode(), cid=cid)
        exported = self.store.export_leads(cid)
        self.assertEqual(exported[0]['access_hash'], 789)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['active_lead_count'], 1)
        with self.store.db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM deliveries WHERE id=?', (delivery['id'],)).fetchone()['status'], 'retry')

    def test_source_hash_refresh_preserves_confirmed_unknown_and_privacy_results(self):
        cid, groups = self.task()
        self.leads(4)
        rows = []
        # Create terminal histories without retaining the per-day reservation.
        for status in ('failed', 'added', 'unknown'):
            delivery = self.store.claim(cid, groups[0]['id'])
            if delivery is None:
                with self.store.db() as conn:
                    conn.execute("UPDATE deliveries SET day='old-cycle' WHERE campaign_id=?", (cid,))
                delivery = self.store.claim(cid, groups[0]['id'])
            self.store.finish(delivery['id'], status, 'Privacy restriction' if status == 'failed' else '')
            rows.append((delivery['id'], delivery['payload']['id'], status))
            with self.store.db() as conn:
                conn.execute("UPDATE deliveries SET day='old-cycle' WHERE campaign_id=?", (cid,))
        self.assertEqual(self.store.update_lead_access_hashes(cid, 'one.session',
            [(uid, -789) for _, uid, _ in rows]), 3)
        with self.store.db() as conn:
            for did, uid, status in rows:
                self.assertEqual(conn.execute('SELECT status FROM deliveries WHERE id=?', (did,)).fetchone()[0], status)
                self.assertEqual(self.store.lookup_lead_access_hash(cid, 'one.session', uid), '-789')

    def test_invalid_source_is_skipped_without_blocking_other_sources(self):
        cid, groups = self.task()
        self.store.import_leads('leads.json', json.dumps([
            {'id': 123, 'source_group_link': 'https://t.me/broken'},
            {'id': 124, 'source_group_link': 'https://t.me/healthy'}]).encode(), cid=cid)
        waiting = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.finish(waiting['id'], 'retry', 'Origem inválida; convite não enviado')
        result = self.store.claim(cid, groups[0]['id'], session_name='one.session',
                                  blocked_sources=['https://t.me/broken'])
        self.assertEqual(result['payload']['id'], 124)
        other = self.store.claim(cid, groups[1]['id'], session_name='two.session')
        self.assertEqual(other['payload']['id'], 123)

    def test_log_events_include_contact_and_group_names_in_snapshot_and_stream_format(self):
        cid, groups = self.task()
        self.store.import_leads('named.json', json.dumps([{'id': 123, 'first_name': 'Maria',
            'last_name': 'Silva', 'username': 'maria_silva'}]).encode(), cid=cid)
        delivery = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.event(cid, f"Grupo {groups[0]['slot']}: sessão one.session · lead #{delivery['lead_id']}: adicionado e confirmado.")
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        event = task['events'][0]
        self.assertEqual(event['context']['contact_name'], 'Maria Silva')
        self.assertEqual(event['context']['group_name'], groups[0]['title'])
        self.assertEqual(event['context']['session'], 'one.session')
        self.assertEqual(event['context']['username'], 'maria_silva')
        with self.store.db() as conn:
            streamed = self.store.present_events(conn, conn.execute('SELECT * FROM events WHERE id=?', (event['id'],)))
        self.assertEqual(streamed[0]['context'], event['context'])

    def test_source_metadata_is_inherited_from_json_header(self):
        cid, groups = self.task()
        self.store.import_leads('leads.json', json.dumps({'source_group_link': 'https://t.me/old_group',
            'source_group_id': 100, 'source_group_access_hash': -456,
            'members': [{'id': 123}]}).encode(), cid=cid)
        exported = self.store.export_leads(cid)[0]
        self.assertEqual(exported['source_group_id'], 100)
        self.assertEqual(exported['source_group_access_hash'], -456)

    def test_refreshed_source_hash_is_saved_and_not_reused_by_other_sessions(self):
        names = ['collector.session', 'other.session']
        cid = self.store.create({'name': 'Source cache', 'count': 1, 'daily_limit': 3}, names)
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.store.import_leads('source.json', json.dumps({'source_group_link': 'https://t.me/source',
            'members': [{'id': 123, 'access_hash': 456}]}).encode(), cid=cid)
        first = self.store.claim(cid, group['id'], session_name='collector.session')
        self.assertTrue(self.store.update_lead_access_hash(cid, 'collector.session', 123, 789))
        self.store.finish(first['id'], 'retry', 'Vai tentar novamente')
        retry = self.store.claim(cid, group['id'], session_name='other.session')
        self.assertNotIn('_reference_session', retry['payload'])
        self.assertEqual(retry['payload']['access_hash'], 456)
        self.store.finish(retry['id'], 'retry')
        retry = self.store.claim(cid, group['id'], session_name='collector.session')
        self.assertEqual(retry['payload']['access_hash'], '789')

    def test_designated_source_collector_does_not_block_other_accounts(self):
        names = ['collector.session', 'other.session']
        cid = self.store.create({'name': 'Single source collector', 'count': 1, 'daily_limit': 3}, names)
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.store.import_leads('source.json', json.dumps({'source_group_link': 'https://t.me/source',
            'members': [{'id': 123}, {'id': 124}]}).encode(), cid=cid)
        self.assertEqual(self.store.register_source_collector(cid, 'https://t.me/source', 'collector.session'),
                         'collector.session')
        other = self.store.claim(cid, group['id'], session_name='other.session')
        self.assertEqual(other['payload']['id'], 123)
        claimed = self.store.claim(cid, group['id'], session_name='collector.session')
        self.assertEqual(claimed['payload']['id'], 124)

    def test_parallel_reference_error_allows_another_session_to_add_same_lead(self):
        from group_campaigns import parallel_group_additions, LeadReferenceInvalidError
        cid, groups = self.task(parallel_sessions=True)
        self.leads(1)
        calls = []
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append((name, payload['id']))
                if name == 'one.session':
                    raise LeadReferenceInvalidError('hash inválido nesta conta')
                return True

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual([name for name, uid in calls], ['one.session', 'two.session'])
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)
        self.assertEqual(len(self.store.export_leads(cid)), 1)

    def test_sequential_reference_failure_immediately_rotates_to_other_session(self):
        from group_campaigns import LeadReferenceInvalidError
        cid, groups = self.task()
        self.leads(1)
        store = self.store
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if name == 'one.session':
                    raise LeadReferenceInvalidError('hash indisponível')
                store.state(cid, 'paused')
                return True

            async def close(self):
                pass

        asyncio.run(campaign_loop(store, cid, Gateway()))
        self.assertEqual(calls, ['one.session', 'two.session'])
        self.assertEqual(store.groups(cid)[0]['today_added'], 1)

    def test_resume_retries_only_proven_pre_invite_expired_link_failures(self):
        cid = self.store.create({'name': 'Recover link', 'count': 1, 'daily_limit': 3}, ['one.session'])
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready', channel_id='42', access_hash='123', creator='one.session')
        self.store.state(cid, 'running')
        self.leads(3)
        expired = 'The chat the user tried to join has expired and is not valid anymore (caused by CheckChatInviteRequest)'
        for error in (expired, 'Resposta perdida (caused by InviteToChannelRequest)'):
            delivery = self.store.claim(cid, group['id'])
            self.store.finish(delivery['id'], 'unknown', error)
        self.store.group_update(group['id'], status='error', error=expired)
        self.store.prepare_start(cid)
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['counts'], {'retry': 1, 'unknown': 1})
        self.assertEqual(task['groups'][0]['status'], 'ready')

    def test_parallel_permission_failure_does_not_stop_healthy_session(self):
        from group_campaigns import parallel_group_additions
        from telethon.errors import ChatAdminRequiredError
        cid, groups = self.task(parallel_sessions=True)
        self.leads(4)
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if name == 'one.session':
                    raise ChatAdminRequiredError(None)
                return True

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(calls, ['one.session', 'two.session'])
        self.assertEqual(self.store.groups(cid)[0]['status'], 'ready')
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)

    def test_all_sessions_without_group_access_mark_only_that_group_error(self):
        from group_campaigns import parallel_group_additions
        from telethon.errors import ChatAdminRequiredError
        cid, groups = self.task(parallel_sessions=True)
        self.leads(4)
        settings = self.store.get(cid)['settings']

        class Gateway:
            async def invite(self, *args):
                raise ChatAdminRequiredError(None)

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        updated = self.store.groups(cid)
        self.assertEqual(updated[0]['status'], 'error')
        self.assertIn('ChatAdminRequiredError', updated[0]['error'])
        self.assertEqual(updated[1]['status'], 'ready')
        self.assertEqual(updated[0]['today'], 0)

    def test_three_consecutive_session_errors_trigger_rotation(self):
        from group_campaigns import parallel_group_additions
        cid, groups = self.task(parallel_sessions=True)
        self.leads(5)
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
        store = self.store
        calls = []

        class Gateway:
            async def invite(self, *args):
                calls.append(1)
                return False

        gateway = Gateway()
        async def stop_after_rotation(seconds):
            if gateway.session_retry_at.get('one.session', 0):
                store.state(cid, 'paused')

        with patch('group_campaigns.asyncio.sleep', new=stop_after_rotation):
            asyncio.run(parallel_group_additions(store, cid, groups[0], gateway, ['one.session'], settings))
        self.assertEqual(len(calls), 3)
        self.assertGreater(gateway.session_retry_at['one.session'], 0)
        self.assertEqual(store.groups(cid)[0]['status'], 'ready')

    def test_duplicated_authorization_key_rotates_session_without_harming_group(self):
        from group_campaigns import parallel_group_additions, session_wait_details
        from telethon.errors import AuthKeyDuplicatedError
        cid, groups = self.task()
        self.leads(3)
        settings = self.store.get(cid)['settings']
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if name == 'one.session':
                    raise AuthKeyDuplicatedError(None)
                return True

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(calls, ['one.session', 'two.session'])
        task = self.store.snapshot()['campaigns'][0]
        self.assertEqual(task['groups'][0]['status'], 'ready')
        self.assertEqual(task['groups'][0]['today_added'], 1)
        self.assertEqual(task['counts'], {'added': 1})
        self.assertEqual(session_wait_details(self.temp.name, ['one.session'])[0]['kind'], 'AuthKeyDuplicatedError')

    def test_wrapped_owner_authorization_error_is_not_group_access_failure(self):
        from group_campaigns import parallel_group_additions, GroupAccessError, session_wait_details
        from telethon.errors import AuthKeyDuplicatedError
        cid, groups = self.task()
        self.leads(2)
        settings = self.store.get(cid)['settings']

        class Gateway:
            async def invite(self, *args):
                cause = AuthKeyDuplicatedError(None)
                cause.session_name = 'owner.session'
                raise GroupAccessError('Não foi possível renovar o convite') from cause

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(self.store.groups(cid)[0]['status'], 'ready')
        self.assertEqual(session_wait_details(self.temp.name, ['owner.session'])[0]['kind'], 'AuthKeyDuplicatedError')

    def test_saved_false_group_error_is_recovered_without_replacing_group(self):
        from telethon.errors import AuthKeyDuplicatedError
        cid, groups = self.task()
        group = groups[0]
        self.store.group_update(group['id'], status='error', error=str(AuthKeyDuplicatedError(None)), channel_id='123', access_hash='456', creator='one.session')
        recovered = self.store.groups(cid)[0]
        self.assertEqual(recovered['id'], group['id'])
        self.assertEqual(recovered['channel_id'], '123')
        self.assertEqual(recovered['status'], 'ready')
        self.assertEqual(recovered['error'], '')

    def test_creation_session_auth_error_preserves_pending_group_and_rotates(self):
        from telethon.errors import AuthKeyDuplicatedError
        cid = self.store.create({'name': 'Create', 'count': 1}, ['one.session', 'two.session'])
        self.store.state(cid, 'running')
        store = self.store
        calls = []

        class Gateway:
            async def create(self, group, name, persist):
                calls.append(name)
                if name == 'one.session':
                    raise AuthKeyDuplicatedError(None)
                store.state(cid, 'paused')
                return {'channel_id': '123', 'access_hash': '456', 'creator': name, 'invite': 'https://t.me/+ok'}

            async def close(self):
                pass

        import itertools
        tick = itertools.count(step=30)
        with patch('group_campaigns.time', SimpleNamespace(time=__import__('time').time, monotonic=lambda: next(tick))):
            asyncio.run(asyncio.wait_for(campaign_loop(store, cid, Gateway()), timeout=2))
        self.assertEqual(calls, ['one.session', 'two.session'])
        self.assertEqual(store.groups(cid)[0]['status'], 'ready')

    def test_frozen_session_is_suspended_without_marking_group_error(self):
        from group_campaigns import parallel_group_additions, frozen_sessions, session_wait_details
        from telethon.errors import FrozenMethodInvalidError
        cid, groups = self.task()
        self.leads(2)
        settings = self.store.get(cid)['settings']
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if name == 'one.session':
                    raise FrozenMethodInvalidError(None)
                return True

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(calls, ['one.session', 'two.session'])
        self.assertIn('one.session', frozen_sessions(self.temp.name))
        details = session_wait_details(self.temp.name, ['one.session'])
        self.assertTrue(details[0]['requires_review'])
        self.assertIsNone(details[0]['until'])
        self.assertEqual(self.store.groups(cid)[0]['status'], 'ready')
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)

    def test_slow_monitoring_and_source_preparation_cannot_prevent_first_invite(self):
        cid, groups = self.task()
        self.leads(1)
        store = self.store
        calls = []
        for group in groups:
            store.group_update(group['id'], channel_id=str(group['id']), creator='one.session')
        class Gateway:
            async def member_count(self, group):
                await asyncio.Event().wait()
            async def prepare_sources(self, *args):
                await asyncio.Event().wait()
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                store.state(cid, 'paused')
                return True
            async def close(self):
                pass
        with patch('group_campaigns.GROUP_MONITOR_TIMEOUT', .01), patch('group_campaigns.SOURCE_PREPARATION_TIMEOUT', .01):
            asyncio.run(asyncio.wait_for(campaign_loop(store, cid, Gateway()), 2))
        self.assertEqual(calls, [100])
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 1})
        self.assertTrue(any('contagens demorou' in event['message'] for event in store.snapshot()['campaigns'][0]['events']))

    def test_unknown_only_base_is_presented_as_reconciliation_and_not_resent(self):
        cid, groups = self.task()
        self.leads(1)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'unknown', 'Resposta antiga não confirmada')
        store = self.store
        task = store.snapshot()['campaigns'][0]
        self.assertEqual(task['execution_state'], 'reconciling')
        self.assertIn('Sem contatos novos', task['execution_reason'])
        self.assertTrue(store.current_base_exhausted(cid, task['settings']['sessions'], ignore_unknown=True))
        self.assertFalse(store.current_base_exhausted(cid, task['settings']['sessions']))
        calls = []
        class Gateway:
            async def check_delivery(self, group, row):
                calls.append(row['id'])
                asyncio.get_running_loop().call_later(.02, store.state, cid, 'paused')
                return None
            async def prepare_sources(self, *args):
                raise AssertionError('No new contacts need source collection')
            async def invite(self, *args):
                raise AssertionError('An uncertain invitation must not be resent')
            async def close(self):
                pass
        asyncio.run(asyncio.wait_for(campaign_loop(store, cid, Gateway()), 2))
        self.assertEqual(calls, [delivery['id']])
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'unknown': 1})
        self.assertTrue(any('Verificando resultados anteriores' in event['message'] for event in store.snapshot()['campaigns'][0]['events']))

    def test_pending_identity_does_not_starve_other_contacts(self):
        from group_campaigns import parallel_group_additions, SourceLookupPendingError
        cid, groups = self.task()
        self.leads(2)
        calls = []
        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                if payload['id'] == 100:
                    raise SourceLookupPendingError('Coleta parcial preservada', 30)
                return True
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
        asyncio.run(asyncio.wait_for(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings), 3))
        self.assertEqual(calls.count(100), 1)
        self.assertIn(101, calls)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['counts'], {'added': 1, 'retry': 1})

    def test_lookup_deferral_survives_restart_and_releases_after_deadline(self):
        cid, groups = self.task()
        self.leads(2)
        first = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.defer_reference(first['id'], 'Consulta pendente', 60)
        restarted = CampaignStore(self.temp.name)
        next_lead = restarted.claim(cid, groups[0]['id'], session_name='two.session')
        self.assertNotEqual(next_lead['lead_id'], first['lead_id'])
        restarted.finish(next_lead['id'], 'failed', 'Telegram recusou')
        with patch('group_campaigns.time.time', return_value=time.time() + 61):
            resumed = restarted.claim(cid, groups[0]['id'], session_name='one.session')
        self.assertEqual(resumed['id'], first['id'])

    def test_wait_on_one_session_does_not_reserve_contact_against_another(self):
        cid, groups = self.task()
        self.leads(1)
        gid = groups[0]['id']
        first = self.store.claim(cid, gid, session_name='one.session')
        self.assertIsNone(self.store.claim(cid, gid, session_name='two.session'))
        self.store.defer_reference(first['id'], 'Consulta temporariamente indisponível', 60,
                                   session_name='one.session')

        self.assertIsNone(self.store.claim(cid, gid, session_name='one.session'))
        second = self.store.claim(cid, gid, session_name='two.session')
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['lead_id'], first['lead_id'])
        self.store.finish(second['id'], 'unknown')
        self.assertIsNone(self.store.claim(cid, gid, session_name='one.session'))
        self.assertIsNone(self.store.claim(cid, gid, session_name='two.session'))

    def test_sequential_pending_lookup_advances_to_another_contact(self):
        from group_campaigns import SourceLookupPendingError
        cid, groups = self.task()
        self.leads(2)
        store = self.store
        calls = []
        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                if payload['id'] == 100:
                    raise SourceLookupPendingError('Consulta pendente', 30)
                store.state(cid, 'paused')
                return True
            async def close(self):
                pass
        asyncio.run(asyncio.wait_for(campaign_loop(store, cid, Gateway()), 3))
        self.assertEqual(calls, [100, 101])
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 1, 'retry': 1})

    def test_deferred_only_contact_reports_when_it_will_resume(self):
        cid, groups = self.task()
        self.leads(1)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.defer_reference(first['id'], 'Consulta pendente', 60)
        delivery, reason = self.store.claim(cid, groups[0]['id'], diagnose=True)
        self.assertIsNone(delivery)
        self.assertIn('aguardando atualização dos dados', reason)
        self.assertIn('próxima retomada', reason)

    def test_ready_new_contact_precedes_unresolved_retry(self):
        cid, groups = self.task()
        self.leads(2)
        first = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.finish(first['id'], 'retry', 'Sem referência nesta conta')
        self.store.update_lead_access_hash(cid, 'one.session', 101, 789)
        ready = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.assertEqual(ready['payload']['id'], 101)

    def test_same_hash_cannot_erase_reference_failures_and_another_account_cannot_reset_them(self):
        cid, groups = self.task()
        self.leads(1)
        self.store.update_lead_access_hash(cid, 'one.session', 100, 789)
        first = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.reference_failed(first['id'], 'one.session', ['one.session', 'two.session'], 'Hash rejeitado')
        self.store.update_lead_access_hash(cid, 'one.session', 100, 789)
        self.assertEqual(self.store.reference_attempts(first['id']), {'one.session'})
        self.store.update_lead_access_hash(cid, 'two.session', 100, 790)
        self.assertEqual(self.store.reference_attempts(first['id']), {'one.session'})
        self.store.update_lead_access_hash(cid, 'one.session', 100, 791)
        self.assertEqual(self.store.reference_attempts(first['id']), set())

    def test_timeout_before_invite_is_retry_but_timeout_after_send_remains_unknown(self):
        from group_campaigns import parallel_group_additions
        for error_type, sent in ((kind, sent) for kind in (TimeoutError, ConnectionError) for sent in (False, True)):
            with self.subTest(sent=sent, error_type=error_type):
                cid, groups = self.task()
                self.store.import_leads('leads.json', json.dumps([{'id': 700}, {'id': 701}]).encode(), cid=cid)
                class Gateway:
                    async def invite(self, group, name, payload, reserve_identity):
                        if payload['id'] == 700:
                            reserve_identity.tracks_request_start = True
                            reserve_identity.request_started = sent
                            raise error_type()
                        return True
                settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
                asyncio.run(asyncio.wait_for(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings), 3))
                task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
                self.assertEqual(task['counts'], {'added': 1, 'unknown' if sent else 'retry': 1})

    def test_source_temporary_failure_retries_without_discarding_lead(self):
        from group_campaigns import parallel_group_additions, SourceLookupPendingError
        cid, groups = self.task()
        self.leads(1)
        calls = []
        settings = self.store.get(cid)['settings']

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                if len(calls) == 1:
                    raise SourceLookupPendingError('Consulta parcial preservada', retry_after=0)
                return True

        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(calls, [100, 100])
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(task['counts'], {'added': 1})
        self.assertEqual(task['excluded_lead_count'], 0)
        self.assertEqual(len(self.store.export_leads(cid)), 1)

    def test_large_import_with_retry_history_selects_next_lead_with_bounded_sql_work(self):
        from contextlib import contextmanager
        cid = self.store.create({'name': 'Large history', 'count': 1, 'daily_limit': 35}, ['one'])
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        with self.store.db() as conn:
            conn.executemany('INSERT INTO leads(id,payload,created) VALUES(?,?,0)', [(uid, json.dumps({'id': uid})) for uid in range(1, 26506)])
            conn.executemany('INSERT INTO campaign_leads VALUES(?,?)', [(cid, uid) for uid in range(1, 26506)])
            conn.executemany("INSERT INTO deliveries(campaign_id,group_id,slot,lead_id,scope,day,status) VALUES(?,?,1,?,0,'legacy','retry')", [(cid, group['id'], uid) for uid in range(1, 12001)])
            conn.executemany("INSERT INTO delivery_reference_failures VALUES(?,'one','already attempted')", [(uid,) for uid in range(1, 12001)])
        original_db = self.store.db
        steps = [0]

        def budget():
            steps[0] += 1
            return int(steps[0] > 10000)  # 10 million VM instructions, no wall-clock flakiness.

        @contextmanager
        def bounded_db():
            with original_db() as conn:
                conn.set_progress_handler(budget, 1000)
                yield conn

        with patch.object(self.store, 'db', bounded_db):
            delivery = self.store.claim(cid, group['id'], session_name='one')
        self.assertEqual(delivery['lead_id'], 12001)
        self.assertLess(steps[0], 10000)

    def test_start_converts_orphaned_sending_to_unknown_without_resending(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        self.store.state(cid, 'paused')
        self.store.prepare_start(cid)
        with self.store.db() as conn:
            row = conn.execute('SELECT status,error FROM deliveries WHERE id=?', (delivery['id'],)).fetchone()
            self.assertEqual(row['status'], 'unknown')
            self.assertIn('reconciliação', row['error'])
        self.assertEqual(self.store.groups(cid)[0]['today'], 0)
        self.assertEqual(self.store.groups(cid)[0]['unconfirmed'], 1)

    def test_orphaned_sending_at_full_quota_is_reconciled_without_stalling(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'], session_name='one.session')
        store = self.store
        checked = []

        class Gateway:
            async def check_delivery(self, group, row):
                checked.append(row['id'])
                store.state(cid, 'paused')
                return False

            async def close(self):
                pass

        asyncio.run(campaign_loop(store, cid, Gateway()))
        self.assertEqual(checked, [delivery['id']])
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT status FROM deliveries WHERE id=?', (delivery['id'],)).fetchone()['status'], 'retry')
        self.assertEqual(store.groups(cid)[0]['today'], 0)

    def test_parallel_snapshot_reports_inflight_attempt_without_monitor_log(self):
        from group_campaigns import parallel_group_additions
        cid, groups = self.task()
        self.leads(1)
        settings = self.store.get(cid)['settings']
        active_snapshots = []

        class Gateway:
            async def invite(gateway, group, name, *args):
                task = self.store.snapshot()['campaigns'][0]
                active_snapshots.append(task['active_sessions'])
                return True

        name = settings['sessions'][0]
        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), [name], settings))
        task = next(task for task in self.store.snapshot()['campaigns'] if task['id'] == cid)
        self.assertEqual(active_snapshots, [[name]])
        self.assertEqual(task['active_sessions'], [])
        self.assertFalse(any('executor ativo' in event['message'] for event in task['events']))
        self.assertEqual(task['groups'][0]['today_added'], 1)

    def test_idle_parallel_session_reuses_slot_freed_by_slow_failure(self):
        from group_campaigns import parallel_group_additions
        cid = self.store.create({'name': 'Reuse slots', 'count': 1, 'daily_limit': 2}, ['one.session', 'two.session'])
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(5)
        calls = []
        settings = self.store.get(cid)['settings']

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if name == 'two.session':
                    await asyncio.sleep(0.01)
                    return False
                await asyncio.sleep(0)
                return True

        with patch('group_campaigns.random.randint', side_effect=[0, 60]):
            asyncio.run(parallel_group_additions(self.store, cid, group, Gateway(), settings['sessions'], settings))
        self.assertEqual(calls, ['one.session', 'two.session', 'one.session'])
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 2)

    def test_parallel_workers_replace_unknown_with_new_lead_and_stop_at_confirmed_goal(self):
        from group_campaigns import parallel_group_additions
        cid, groups = self.task(limit_scope='group')
        self.leads(8)
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                if len(calls) == 1:
                    raise TimeoutError('Resposta perdida')
                return True

        settings = self.store.get(cid)['settings']
        with patch('group_campaigns.random.randint', return_value=0):
            asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(set(calls)), 2)
        task = self.store.snapshot()['campaigns'][0]
        self.assertEqual(task['counts'], {'unknown': 1, 'added': 1})
        self.assertEqual(task['groups'][0]['today_added'], 1)

    def test_many_sessions_launch_concurrently_and_reserve_only_remaining_slots(self):
        from group_campaigns import parallel_group_additions
        names = [f'account-{index}' for index in range(12)]
        cid = self.store.create({'name': 'Concurrent start', 'count': 1, 'daily_limit': 5}, names)
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(20)
        store = self.store
        calls = []
        gate = asyncio.Event()
        active = peak = 0
        settings = store.get(cid)['settings']

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                nonlocal active, peak
                calls.append(name)
                active += 1
                peak = max(peak, active)
                if len(calls) >= 5:
                    gate.set()
                await asyncio.wait_for(gate.wait(), timeout=2)
                await asyncio.sleep(0)
                active -= 1
                return True

        asyncio.run(parallel_group_additions(store, cid, group, Gateway(), names, settings))
        self.assertEqual(peak, 5)
        self.assertEqual(len(calls), 5)
        self.assertEqual(len(set(calls)), 5)
        self.assertEqual(store.groups(cid)[0]['today_added'], 5)

    def test_start_upgrades_legacy_sequential_multi_session_task(self):
        cid, groups = self.task()
        with self.store.db() as conn:
            settings = self.store.get(cid)['settings']
            settings['parallel_sessions'] = False
            conn.execute('UPDATE campaigns SET settings=? WHERE id=?', (json.dumps(settings), cid))
        self.store.state(cid, 'paused')
        self.store.prepare_start(cid)
        self.assertTrue(self.store.get(cid)['settings']['parallel_sessions'])
        self.assertTrue(all(group['status'] == 'ready' for group in self.store.groups(cid)))

    def test_parallel_sessions_overlap_without_exceeding_group_goal(self):
        from group_campaigns import parallel_group_additions
        cid = self.store.create({'name': 'Parallel', 'count': 2, 'daily_limit': 3,
                                 'parallel_sessions': True}, ['one.session', 'two.session'])
        groups = self.store.groups(cid)
        for group in groups:
            self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(8)
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
        calls = []
        gate = asyncio.Event()
        active = peak = 0

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                nonlocal active, peak
                self_test.assertTrue(reserve_identity(payload['id']))
                calls.append((name, payload['id']))
                active += 1
                peak = max(peak, active)
                if len(calls) >= 2:
                    gate.set()
                await asyncio.wait_for(gate.wait(), timeout=2)
                await asyncio.sleep(0)
                active -= 1
                return True

        self_test = self
        asyncio.run(parallel_group_additions(self.store, cid, groups[0], Gateway(), settings['sessions'], settings))
        self.assertEqual(peak, 2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({uid for name, uid in calls}), 3)
        updated = self.store.groups(cid)
        self.assertEqual(updated[0]['today_added'], 3)
        self.assertEqual(updated[1]['today'], 0)

    def test_parallel_flood_wait_retries_after_expiry(self):
        from group_campaigns import parallel_group_additions, session_wait_until
        from telethon.errors import FloodWaitError
        cid, groups = self.task(limit_scope='group', parallel_sessions=True)
        self.leads(2)
        settings = {**self.store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                reserve_identity(payload['id'])
                calls.append(payload['id'])
                if len(calls) == 1:
                    raise FloodWaitError(None, capture=2)
                return True

        gateway = Gateway()
        async def run():
            await parallel_group_additions(self.store, cid, groups[0], gateway, ['one.session'], settings)
            self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)
            self.assertIsNone(session_wait_until(self.temp.name, 'one.session'))
        asyncio.run(run())
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)

    def test_campaign_loop_does_not_wait_for_blocked_sessions_when_one_is_available(self):
        from group_campaigns import (campaign_loop, parallel_group_additions,
                                     place_session_on_wait)
        from telethon.errors import FloodWaitError
        cid, groups = self.task(limit_scope='group', parallel_sessions=True)
        self.leads(1)
        place_session_on_wait(self.temp.name, 'two.session',
                              FloodWaitError(None, capture=120))
        returned = asyncio.Event()
        calls = []

        class Gateway:
            sessions = {'one.session': {}, 'two.session': {}}

            async def invite(gateway, group, name, payload, reserve_identity):
                calls.append(name)
                return False

            async def close(gateway):
                pass

        async def observed_parallel(*args, **kwargs):
            result = await parallel_group_additions(*args, **kwargs)
            returned.set()
            self.store.state(cid, 'paused')
            return result

        async def run():
            with patch('group_campaigns.parallel_group_additions', new=observed_parallel), \
                    patch('group_campaigns.random.randint', return_value=0):
                await asyncio.wait_for(campaign_loop(self.store, cid, Gateway()), timeout=1)

        asyncio.run(run())
        self.assertTrue(returned.is_set())
        self.assertEqual(calls, ['one.session'])

    def test_group_scope_skips_exhausted_group_and_processes_next_group(self):
        from group_campaigns import campaign_loop
        cid, groups = self.task(limit_scope='group', dedup='group', parallel_sessions=True)
        self.leads(1)
        exhausted = self.store.claim(cid, groups[0]['id'])
        self.store.finish(exhausted['id'], 'failed', 'recusado')
        calls = []

        class Gateway:
            sessions = {'one.session': {}, 'two.session': {}}

            async def invite(gateway, group, name, payload, reserve_identity):
                calls.append(group['slot'])
                self.store.state(cid, 'paused')
                return True

            async def close(gateway):
                pass

        async def run():
            with patch('group_campaigns.random.randint', return_value=0):
                await asyncio.wait_for(campaign_loop(self.store, cid, Gateway()), timeout=1)

        asyncio.run(run())
        self.assertEqual(calls, [2])
        self.assertEqual(self.store.groups(cid)[1]['today_added'], 1)

    def test_campaign_loop_pauses_when_current_base_is_exhausted(self):
        from group_campaigns import campaign_loop
        cid, groups = self.task(limit_scope='group', parallel_sessions=True)
        self.store.import_leads('old.txt', b'@old_person', cid=cid)
        old = self.store.claim(cid, groups[0]['id'])
        self.store.finish(old['id'], 'retry', 'retry antigo')
        self.store.import_leads('current.txt', b'@current_person', cid=cid, mode='replace')
        current = self.store.claim(cid, groups[0]['id'])
        self.store.finish(current['id'], 'failed', 'resultado terminal')

        class Gateway:
            sessions = {'one.session': {}, 'two.session': {}}

            async def close(gateway):
                pass

        asyncio.run(asyncio.wait_for(campaign_loop(self.store, cid, Gateway()), timeout=1))

        task = self.store.snapshot()['campaigns'][0]
        self.assertEqual(task['status'], 'paused')
        self.assertIn('base atual', task['error'].lower())
        exhausted = [event for event in task['events'] if 'base atual' in event['message'].lower()]
        self.assertEqual(len(exhausted), 1)
        self.assertIn('importe novos contatos', exhausted[0]['message'].lower())

    def test_current_base_is_not_exhausted_during_group_setup_or_eligible_retry(self):
        cid, groups = self.task(limit_scope='group', parallel_sessions=True)
        self.leads(1)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'failed', 'terminal')
        names = self.store.get(cid)['settings']['sessions']

        self.store.group_update(groups[1]['id'], status='pending')
        self.assertFalse(self.store.current_base_exhausted(cid, names))
        self.store.group_update(groups[1]['id'], status='warming', warm_until=time.time() + 60)
        self.assertFalse(self.store.current_base_exhausted(cid, names))
        self.store.group_update(groups[1]['id'], status='ready')
        self.store.finish(delivery['id'], 'retry', 'pode tentar novamente')
        self.assertFalse(self.store.current_base_exhausted(cid, names))

    def test_start_wait_notice_distinguishes_timed_flood_from_spam_review(self):
        from group_campaigns import session_start_wait_message
        message = session_start_wait_message('one.session')
        self.assertIn('FloodWait com prazo', message)
        self.assertIn('retoma automaticamente', message)
        self.assertIn('PeerFlood', message)
        self.assertIn('@SpamBot', message)

    def test_parallel_pause_drains_inflight_without_new_leads(self):
        from group_campaigns import parallel_group_additions
        cid = self.store.create({'name': 'Parallel pause', 'count': 1, 'daily_limit': 5}, ['one.session', 'two.session'])
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(8)
        store = self.store
        calls = []
        gate = asyncio.Event()
        settings = {**store.get(cid)['settings'], 'delay_min': 0, 'delay_max': 0}

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(name)
                if len(calls) >= 2:
                    gate.set()
                await asyncio.wait_for(gate.wait(), timeout=2)
                store.state(cid, 'paused')
                return True

        asyncio.run(parallel_group_additions(store, cid, group, Gateway(), settings['sessions'], settings))
        self.assertEqual(len(calls), 2)
        self.assertEqual(store.groups(cid)[0]['today_added'], 2)

    def test_quota_renews_after_24_hours_not_calendar_midnight(self):
        cid, groups = self.task()
        self.leads(3)
        started = 1800000000.0
        with patch('group_campaigns.time.time', return_value=started), patch('group_campaigns.day_key', return_value='2026-11-09'):
            first = self.store.claim(cid, groups[0]['id'])
            self.store.finish(first['id'], 'added')
            self.assertEqual(self.store.groups(cid)[0]['quota_resets_at'], started + 86400)
        with patch('group_campaigns.time.time', return_value=started + 1200), patch('group_campaigns.day_key', return_value='2026-11-10'):
            self.assertIsNone(self.store.claim(cid, groups[0]['id']))
            self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)
        with patch('group_campaigns.time.time', return_value=started + 86401):
            self.assertEqual(self.store.groups(cid)[0]['today'], 0)
            self.assertIsNotNone(self.store.claim(cid, groups[0]['id']))

    def test_pending_checks_do_not_compete_for_the_same_account(self):
        cid, groups = self.task()
        self.leads(3)
        for _ in range(3):
            delivery = self.store.claim(cid, groups[0]['id'])
            self.store.finish(delivery['id'], 'unknown')
        store = self.store

        class Gateway:
            active = 0
            peak = 0
            checked = 0

            async def check_delivery(self, group, delivery):
                self.active += 1
                self.peak = max(self.peak, self.active)
                try:
                    await asyncio.sleep(.001)
                    return True
                finally:
                    self.active -= 1
                    self.checked += 1
                    if self.checked == 3:
                        store.state(cid, 'paused')

            async def close(self):
                pass

        gateway = Gateway()
        asyncio.run(campaign_loop(store, cid, gateway))
        self.assertEqual(gateway.peak, 1)
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'added': 3})

    def test_confirmation_round_has_one_total_deadline_and_preserves_unchecked_contacts(self):
        cid, groups = self.task()
        self.leads(3)
        for _ in range(3):
            delivery = self.store.claim(cid, groups[0]['id'])
            self.store.finish(delivery['id'], 'unknown')
        store = self.store

        class Gateway:
            checked = 0

            async def check_delivery(self, group, delivery):
                self.checked += 1
                try:
                    await asyncio.Event().wait()
                finally:
                    store.state(cid, 'paused')

            async def close(self):
                pass

        gateway = Gateway()
        with patch('group_campaigns.CONFIRMATION_TIMEOUT', .01):
            asyncio.run(campaign_loop(store, cid, gateway))
        self.assertEqual(gateway.checked, 1)
        self.assertEqual(store.snapshot()['campaigns'][0]['counts'], {'unknown': 3})

    def test_pending_confirmation_releases_or_confirms_last_quota_slot(self):
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                cid, groups = self.task()
                self.leads(3)
                delivery = self.store.claim(cid, groups[0]['id'])
                self.store.reserve_identity(delivery['id'], 100)
                self.store.finish(delivery['id'], 'unknown', 'Resposta perdida')
                store = self.store
                checks = []

                class Gateway:
                    async def check_delivery(self, group, delivery):
                        checks.append(delivery['id'])
                        store.state(cid, 'paused')
                        return confirmed

                    async def close(self):
                        pass

                asyncio.run(campaign_loop(store, cid, Gateway()))
                self.assertEqual(checks, [delivery['id']])
                task = next(task for task in store.snapshot()['campaigns'] if task['id'] == cid)
                self.assertNotIn('unknown', task['counts'])
                self.assertEqual(task['groups'][0]['today_added'], int(confirmed))
                self.assertEqual(task['groups'][0]['today'], int(confirmed))

    def test_old_pending_confirmation_review_is_released_without_waiting_for_cycle(self):
        cid, groups = self.task()
        self.leads(2)
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'unknown')
        self.store.group_update(groups[0]['id'], status='error', error='[CONFIRMACAO_PENDENTE] Verificação indisponível')
        self.assertEqual(self.store.groups(cid)[0]['status'], 'ready')
        with patch('group_campaigns.time.time', return_value=__import__('time').time() + 86401):
            group = self.store.groups(cid)[0]
            self.assertEqual(group['status'], 'ready')
            self.assertEqual(group['today'], 0)

    def test_unknown_confirmation_preserves_group_ready_for_replacements(self):
        cid, groups = self.task()
        self.leads(2)
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.reserve_identity(delivery['id'], 100)
        self.store.finish(delivery['id'], 'unknown')
        store = self.store

        class Gateway:
            async def check_delivery(self, *args):
                store.state(cid, 'paused')
                return None

            async def close(self):
                pass

        asyncio.run(campaign_loop(store, cid, Gateway()))
        updated = store.groups(cid)
        self.assertEqual(updated[0]['status'], 'ready')
        self.assertEqual(updated[0]['today'], 0)
        self.assertEqual(updated[0]['unconfirmed'], 1)
        self.assertEqual(updated[1]['status'], 'ready')

    def test_error_group_is_skipped_but_unknown_quota_uses_another_lead(self):
        for blocked in ('error', 'unknown'):
            with self.subTest(blocked=blocked):
                cid, groups = self.task(limit_scope='group')
                self.leads(5)
                if blocked == 'error':
                    self.store.group_update(groups[0]['id'], status='error', error='Permissão insuficiente')
                else:
                    delivery = self.store.claim(cid, groups[0]['id'])
                    self.store.finish(delivery['id'], 'unknown', 'Resposta perdida')
                store = self.store
                calls = []

                class Gateway:
                    async def invite(self, *args):
                        calls.append(args)
                        return True

                    async def close(self):
                        pass

                async def stop_on_wait(seconds):
                    store.state(cid, 'paused')

                with patch('group_campaigns.asyncio.sleep', new=stop_on_wait):
                    asyncio.run(campaign_loop(store, cid, Gateway()))
                self.assertEqual([args[0]['id'] for args in calls], [groups[1]['id']] if blocked == 'error' else [groups[0]['id']])
                task = next(task for task in store.snapshot()['campaigns'] if task['id'] == cid)
                self.assertEqual(task['groups'][1]['today'], 1 if blocked == 'error' else 0)

    def test_sequential_attempts_do_not_add_fixed_fifteen_second_wait(self):
        cid, groups = self.task()
        self.leads(3)
        with self.store.db() as conn:
            settings = self.store.get(cid)['settings']
            settings.update(delay_min=1, delay_max=1)
            conn.execute('UPDATE campaigns SET settings=? WHERE id=?', (json.dumps(settings), cid))
        calls = []
        sleeps = []
        store = self.store

        class Gateway:
            async def invite(self, *args):
                calls.append(1)
                if len(calls) == 2:
                    store.state(cid, 'paused')
                return True

            async def close(self):
                pass

        async def sleep(seconds):
            if len(calls) == 1:
                sleeps.append(seconds)

        with patch('group_campaigns.asyncio.sleep', new=sleep), patch('group_campaigns.time.monotonic', side_effect=__import__('itertools').count(0, 2)):
            asyncio.run(campaign_loop(store, cid, Gateway()))
        self.assertEqual(len(calls), 2)
        self.assertFalse(any(seconds > 0 for seconds in sleeps))

    def test_loop_keeps_failed_attempts_in_same_group_until_goal(self):
        cid, groups = self.task(limit_scope='group')
        self.leads(5)
        store = self.store
        with store.db() as conn:
            settings = store.get(cid)['settings']
            settings.update(delay_min=0, delay_max=0)
            conn.execute('UPDATE campaigns SET settings=? WHERE id=?', (json.dumps(settings), cid))
        calls = []

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                calls.append(group['id'])
                if len(calls) == 3:
                    store.state(cid, 'paused')
                return len(calls) != 1

            async def close(self):
                pass

        async def no_wait(seconds):
            pass

        with patch('group_campaigns.asyncio.sleep', new=no_wait), patch('group_campaigns.time.monotonic', side_effect=__import__('itertools').count(0, 30)):
            asyncio.run(campaign_loop(store, cid, Gateway()))
        self.assertEqual(calls, [groups[0]['id'], groups[0]['id'], groups[1]['id']])
        snapshot = store.snapshot()['campaigns'][0]
        self.assertEqual(snapshot['groups'][0]['today_added'], 1)
        self.assertEqual(snapshot['counts'], {'added': 2, 'failed': 1})
        self.assertTrue(any('sessão one.session' in event['message'] and 'iniciando adição' in event['message'] for event in snapshot['events']))

    def test_unknown_invite_result_is_not_retried(self):
        cid = self.store.create({'name': 'Teste', 'count': 1}, ['one.session'])
        group = self.store.groups(cid)[0]
        self.store.group_update(group['id'], status='ready')
        self.store.state(cid, 'running')
        self.leads(1)

        class Gateway:
            async def invite(self, group, name, payload, reserve_identity):
                assert reserve_identity(payload['id'])
                raise TimeoutError('Resposta perdida')

            async def close(self):
                pass

        async def run_briefly():
            with patch('group_campaigns.time.sleep', return_value=None):
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(campaign_loop(self.store, cid, Gateway()), timeout=0.05)

        asyncio.run(run_briefly())
        self.assertEqual(self.store.get(cid)['status'], 'running')
        self.assertEqual(self.store.snapshot()['campaigns'][0]['counts'], {'unknown': 1})
        self.store.state(cid, 'running')
        self.store.group_update(group['id'], status='ready')
        with patch('group_campaigns.time.time', return_value=__import__('time').time() + 86401):
            self.assertIsNone(self.store.claim(cid, group['id']))

    def test_unknown_delivery_retries_only_after_telegram_confirms_contact_is_absent(self):
        from group_campaigns import campaign_loop
        cid, groups = self.task()
        self.leads(1)
        calls = []

        class Gateway:
            async def invite(gateway, group, name, payload, reserve_identity):
                calls.append(payload['id'])
                if len(calls) == 1:
                    raise TimeoutError('Resposta perdida')
                self.store.state(cid, 'paused')
                return True

            async def check_delivery(gateway, group, delivery):
                return False

            async def close(gateway):
                pass

        with patch('group_campaigns.random.randint', return_value=0):
            asyncio.run(asyncio.wait_for(campaign_loop(self.store, cid, Gateway()), timeout=2))
        self.assertEqual(calls, [calls[0], calls[0]])
        self.assertEqual(self.store.groups(cid)[0]['today_added'], 1)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['counts'], {'added': 1})


class CampaignApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app = Flask(__name__)
        app.secret_key = 'test-only'
        self.app = app
        from functools import wraps
        from flask import session, jsonify

        def authenticated(function):
            @wraps(function)
            def wrapped(*args, **kwargs):
                if 'username' not in session:
                    return jsonify(success=False), 401
                return function(*args, **kwargs)
            return wrapped

        class Sessions:
            def load_sessions(self, **kwargs):
                return [
                    {'session_name': 'one.session', 'active': True},
                    {'session_name': 'two.session', 'active': True},
                ]

            def is_session_flooded(self, name):
                return False

        self.worker_idle = threading.Event()
        self.worker_idle.set()
        self.lock_state = {}

        def set_test_lock(kind, active, **kwargs):
            self.lock_state[kind] = active
            if active:
                self.worker_idle.clear()
            else:
                self.worker_idle.set()

        register_campaign_routes(app, authenticated,
                                 lambda username: {'data_dir': str(Path(self.temp.name) / username), 'sessions_dir': self.temp.name},
                                 lambda username: Sessions(), lambda: (1, 'test'),
                                 lambda *args, **kwargs: (True, 'OK'), set_test_lock,
                                 lambda username: self.lock_state)
        self.client = app.test_client()

    def login(self, username):
        with self.client.session_transaction() as session:
            session['username'] = username

    def test_delay_can_be_saved_in_panel_without_changing_daily_goal(self):
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={'name': 'Delay', 'sessions': ['one.session'], 'daily_limit': 35}).json['id']
        path = f'/api/group-campaigns/{cid}/settings'
        self.assertEqual(self.client.put(path, json={'delay_min': 2, 'delay_max': 2}).status_code, 200)
        task = self.client.get('/api/group-campaigns').json['campaigns'][0]
        self.assertEqual(task['settings']['delay_min'], 2)
        self.assertEqual(task['settings']['delay_max'], 2)
        self.assertEqual(task['settings']['daily_limit'], 35)
        self.assertEqual(self.client.put(path, json={'delay_min': 0, 'delay_max': 2}).status_code, 400)
        self.assertEqual(self.client.put(path, json={'delay_min': 5, 'delay_max': 2}).status_code, 400)
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        store.state(cid, 'running')
        self.assertEqual(self.client.put(path, json={'delay_min': 1, 'delay_max': 1}).status_code, 400)

    def test_lead_export_is_private_and_importable_in_another_login(self):
        path = '/api/group-campaigns/1/leads/export'
        self.assertEqual(self.client.get(path).status_code, 401)
        self.login('alice')
        self.client.get('/api/group-campaigns')
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        cid = store.create({'name': 'Export'}, ['one.session'])
        other = store.create({'name': 'Other'}, ['one.session'])
        source = [{'id': 123, 'username': 'lead_export', 'access_hash': 9000000000000000001}]
        store.import_leads('source.json', json.dumps(source).encode(), cid=cid)
        store.import_leads('other.txt', b'@other_contact', cid=other)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertIn('attachment;', response.headers['Content-Disposition'])
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        members = response.json['members']
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]['access_hash'], source[0]['access_hash'])
        self.login('bob')
        self.assertEqual(self.client.get(path).status_code, 400)
        self.client.get('/api/group-campaigns')
        target = CampaignStore(str(Path(self.temp.name) / 'bob'))
        target_id = target.create({'name': 'Imported'}, ['one.session'])
        result = target.import_leads('export.json', response.data, cid=target_id)
        self.assertEqual(result['task_total'], 1)
        self.assertEqual(target.export_leads(target_id), members)

    def test_clear_logs_auth_isolation_and_stream_reconnect(self):
        url = '/api/group-campaigns/1/logs/clear'
        self.assertEqual(self.client.post(url).status_code, 401)
        self.login('alice')
        self.client.post('/api/group-campaigns', json={'name': 'Logs', 'sessions': ['one.session']})
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        store.event(1, 'Old event')
        self.login('bob')
        self.assertEqual(self.client.post(url).status_code, 400)
        self.login('alice')
        cutoff = self.client.post(url).json['logs_cleared_through']
        self.assertEqual(self.client.get('/api/group-campaigns').json['campaigns'][0]['events'], [])
        response = self.client.get('/api/group-campaigns/events/stream', headers={'Last-Event-ID': str(cutoff - 1)}, buffered=False)
        try:
            chunk = next(iter(response.response)).decode()
            self.assertIn('logs_cleared_through', chunk)
            self.assertNotIn('Old event', chunk)
        finally:
            response.close()
        store.event(1, 'New live event')
        response = self.client.get('/api/group-campaigns/events/stream', headers={'Last-Event-ID': str(cutoff)}, buffered=False)
        try:
            self.assertIn('New live event', next(iter(response.response)).decode())
        finally:
            response.close()

    def test_event_stream_is_authenticated_isolated_and_resumes(self):
        self.assertEqual(self.client.get('/api/group-campaigns/events/stream').status_code, 401)
        self.login('alice')
        self.client.get('/api/group-campaigns')
        alice = CampaignStore(str(Path(self.temp.name) / 'alice'))
        cid = alice.create({'name': 'Live'}, ['one.session'])
        alice.event(cid, 'Primeiro evento')
        alice.event(cid, 'Segundo evento')
        bob = CampaignStore(str(Path(self.temp.name) / 'bob'))
        other = bob.create({'name': 'Private'}, ['one.session'])
        bob.event(other, 'Evento privado de Bob')
        with alice.db() as conn:
            first = conn.execute('SELECT min(id) FROM events').fetchone()[0]
        response = self.client.get('/api/group-campaigns/events/stream',
                                   headers={'Last-Event-ID': str(first)}, buffered=False)
        try:
            self.assertEqual(response.mimetype, 'text/event-stream')
            chunk = next(iter(response.response)).decode()
            self.assertIn('Segundo evento', chunk)
            streamed = json.loads(next(line[6:] for line in chunk.splitlines() if line.startswith('data: ')))
            self.assertEqual(streamed[-1]['lead_progress'],
                             {'total': 0, 'completed': 0, 'remaining': 0, 'mode': 'one_group'})
            self.assertNotIn('Primeiro evento', chunk)
            self.assertNotIn('Evento privado de Bob', chunk)
        finally:
            response.close()

    def test_task_activity_fallback_and_heartbeat_use_selected_task_cursor(self):
        self.assertEqual(self.client.get('/api/group-campaigns/1/events').status_code, 401)
        self.login('alice')
        self.client.get('/api/group-campaigns?view=compact')
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        selected = store.create({'name': 'Selected'}, ['one.session'])
        other = store.create({'name': 'Other'}, ['one.session'])
        store.event(selected, 'Already shown')
        with store.db() as conn:
            cursor = conn.execute('SELECT max(id) FROM events').fetchone()[0]
        store.event(other, 'Other task event')
        path = f'/api/group-campaigns/events/stream?task={selected}&after={cursor}'
        stream = self.client.get(path, buffered=False)
        try:
            self.assertIn('event: heartbeat', next(iter(stream.response)).decode())
        finally:
            stream.close()
        store.event(selected, 'New event after reconnect')
        result = self.client.get(f'/api/group-campaigns/{selected}/events?after={cursor}')
        self.assertEqual([row['message'] for row in result.json['events']], ['New event after reconnect'])

    def test_task_and_leads_are_saved_together_for_two_tasks(self):
        self.login('alice')
        ids = []
        for name in ('First', 'Second'):
            response = self.client.post('/api/group-campaigns', data={
                'payload': json.dumps({'name': name, 'count': 1, 'sessions': ['one.session']}),
                'file': (io.BytesIO(b'@shared_person'), name + '.txt')})
            self.assertEqual(response.status_code, 200, response.json)
            self.assertEqual(response.json['lead_count'], 1)
            ids.append(response.json['id'])
        tasks = self.client.get('/api/group-campaigns').json['campaigns']
        self.assertEqual(len(set(ids)), 2)
        self.assertTrue(all(task['lead_count'] == 1 and task['lead_source'] for task in tasks))
        for cid in ids:
            group = CampaignStore(str(Path(self.temp.name) / 'alice')).groups(cid)[0]
            store = CampaignStore(str(Path(self.temp.name) / 'alice'))
            store.group_update(group['id'], status='ready')
            store.state(cid, 'running')
            self.assertIsNotNone(store.claim(cid, group['id']))

    def test_edit_with_invalid_file_preserves_saved_settings_and_leads(self):
        self.login('alice')
        created = self.client.post('/api/group-campaigns', data={
            'payload': json.dumps({'name': 'Original', 'count': 1, 'sessions': ['one.session']}),
            'file': (io.BytesIO(b'@saved_person'), 'original.txt')})
        cid = created.json['id']
        response = self.client.put(f'/api/group-campaigns/{cid}', data={
            'payload': json.dumps({'name': 'Changed', 'count': 1, 'sessions': ['one.session']}),
            'file': (io.BytesIO(b'not valid'), 'invalid.txt')})
        self.assertEqual(response.status_code, 400)
        task = self.client.get('/api/group-campaigns').json['campaigns'][0]
        self.assertEqual(task['name'], 'Original')
        self.assertEqual(task['lead_count'], 1)
        self.assertEqual(task['lead_source']['filename'], 'original.txt')

    def test_invalid_upload_does_not_leave_task_without_leads(self):
        self.login('alice')
        response = self.client.post('/api/group-campaigns', data={
            'payload': json.dumps({'name': 'Invalid', 'sessions': ['one.session']}),
            'file': (io.BytesIO(b'not valid'), 'leads.txt')})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get('/api/group-campaigns').json['campaigns'], [])

    def test_missing_selected_upload_does_not_create_a_task(self):
        self.login('alice')
        payload = {'name': 'Missing upload', 'sessions': ['one.session']}
        for options in (
            {'data': {'payload': json.dumps(payload)}, 'content_type': 'multipart/form-data'},
            {'json': {**payload, 'lead_file_selected': True}},
        ):
            with self.subTest(options=options):
                response = self.client.post('/api/group-campaigns', **options)
                self.assertEqual(response.status_code, 400)
                self.assertIn('arquivo de leads', response.json['error'])
        self.assertEqual(self.client.get('/api/group-campaigns').json['campaigns'], [])

    def test_authentication_validation_import_and_user_isolation(self):
        self.assertEqual(self.client.get('/api/group-campaigns').status_code, 401)
        self.login('alice')
        bad = self.client.post('/api/group-campaigns', json={'name': 'Task', 'sessions': ['invalid']})
        self.assertEqual(bad.status_code, 400)
        created = self.client.post('/api/group-campaigns', json={'name': 'Task', 'count': 10, 'sessions': ['one.session']})
        self.assertTrue(created.json['success'])
        imported = self.client.post('/api/group-campaigns/leads', data={'campaign_id': created.json['id'], 'file': (io.BytesIO(b'@some_lead'), 'leads.txt')})
        self.assertEqual(imported.json['added'], 1)
        appended = self.client.post('/api/group-campaigns/leads', data={
            'campaign_id': created.json['id'], 'mode': 'append',
            'file': (io.BytesIO(b'@some_lead\n@another_lead'), 'more.txt')})
        self.assertEqual(appended.json['task_total'], 2)
        replaced = self.client.post('/api/group-campaigns/leads', data={
            'campaign_id': created.json['id'], 'mode': 'replace',
            'file': (io.BytesIO(b'@replacement_lead'), 'replacement.txt')})
        self.assertEqual(replaced.json['task_total'], 1)
        invalid = self.client.post('/api/group-campaigns/leads', data={
            'campaign_id': created.json['id'], 'mode': 'invalid',
            'file': (io.BytesIO(b'@another_lead'), 'more.txt')})
        self.assertEqual(invalid.status_code, 400)
        snapshot = self.client.get('/api/group-campaigns').json
        self.assertEqual(len(snapshot['campaigns'][0]['groups']), 10)
        self.login('bob')
        self.assertEqual(self.client.get('/api/group-campaigns').json['total_leads'], 0)
        self.assertEqual(self.client.post('/api/group-campaigns/1/pause').status_code, 400)

    def test_images_upload_persistence_and_isolation(self):
        self.login('alice')
        uploaded = self.client.post('/api/group-campaigns/images', data={'images': (io.BytesIO(b'\x89PNG\r\n\x1a\nexample'), 'photo.png')})
        self.assertEqual(uploaded.status_code, 200)
        images = uploaded.json['images']
        payload = {'name': 'Photos', 'count': 1, 'sessions': ['one.session'], 'warming': True, 'images': images}
        created = self.client.post('/api/group-campaigns', json=payload)
        self.assertEqual(created.status_code, 200)
        cid = created.json['id']
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json=payload).status_code, 200)
        self.assertEqual(self.client.get('/api/group-campaigns').json['campaigns'][0]['settings']['images'], images)
        self.login('bob')
        self.assertEqual(self.client.post('/api/group-campaigns', json=payload).status_code, 400)
        self.assertEqual(self.client.post('/api/group-campaigns/images', data={'images': (io.BytesIO(b'bad'), 'fake.png')}).status_code, 400)
        payload['images'] = ['../secret.png']
        self.assertEqual(self.client.post('/api/group-campaigns', json=payload).status_code, 400)

    def test_dc_error_recovery_keeps_existing_group(self):
        from group_campaigns import transient_request
        from telethon.errors import InterdcCallErrorError
        error = InterdcCallErrorError(request=None, capture=4)
        self.assertTrue(transient_request(error))
        self.assertTrue(transient_request(str(error)))
        self.assertFalse(transient_request('CHAT_WRITE_FORBIDDEN'))
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={'name': 'DC', 'count': 1, 'sessions': ['one.session'], 'warming': True, 'messages': 'Olá'}).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        group = store.groups(cid)[0]
        import time
        store.group_update(group['id'], status='error', error=str(error), channel_id='123', access_hash='456', creator='one.session', invite='https://t.me/+test', warm_until=time.time() + 86400)
        store.prepare_start(cid)
        recovered = store.groups(cid)[0]
        self.assertEqual(recovered['id'], group['id'])
        self.assertEqual(recovered['status'], 'warming')
        self.assertEqual(recovered['error'], '')

    def test_member_count_refresh_is_real_throttled_and_preserves_last_success(self):
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={'name': 'Counts', 'count': 1, 'sessions': ['one.session']}).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        gid = store.groups(cid)[0]['id']
        store.group_update(gid, status='ready', channel_id='123', access_hash='456', creator='one.session')
        url = f'/api/group-campaigns/{cid}/groups/{gid}/members'
        gateway = SimpleNamespace(member_count=AsyncMock(return_value=237), close=AsyncMock())
        with patch('group_campaigns.TelegramCampaignGateway', return_value=gateway):
            response = self.client.post(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['members']['count'], 237)
            self.assertGreater(response.json['members']['updated'], 0)
            self.assertEqual(self.client.post(url).json['members']['count'], 237)
            gateway.member_count.assert_awaited_once()
            with store.db() as conn:
                conn.execute('UPDATE group_member_counts SET next_check=0')
            gateway.member_count.side_effect = TimeoutError('unavailable')
            result = self.client.post(url).json['members']
            self.assertEqual(result['count'], 237)
            self.assertTrue(result['error'])
            self.assertEqual(store.groups(cid)[0]['status'], 'ready')
            self.login('bob')
            self.assertEqual(self.client.post(url).status_code, 400)

    def test_member_count_during_running_task_uses_existing_gateway(self):
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={'name': 'Counts', 'count': 1, 'sessions': ['one.session']}).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        gid = store.groups(cid)[0]['id']
        store.group_update(gid, status='ready', channel_id='123', access_hash='456', creator='one.session')
        gateway = SimpleNamespace(sessions={'one.session': {}}, member_count=AsyncMock(return_value=42), close=AsyncMock())
        started, stopped = threading.Event(), threading.Event()

        async def fake_loop(store, task_id, gateway):
            started.set()
            while store.get(task_id)['status'] == 'running':
                await asyncio.sleep(0.01)
            stopped.set()

        with patch('group_campaigns.campaign_loop', fake_loop), patch('group_campaigns.TelegramCampaignGateway', return_value=gateway) as factory:
            self.assertEqual(self.client.post(f'/api/group-campaigns/{cid}/start').status_code, 200)
            self.assertTrue(started.wait(5))
            try:
                response = self.client.post(f'/api/group-campaigns/{cid}/groups/{gid}/members')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json['members']['count'], 42)
                factory.assert_called_once()
                gateway.close.assert_not_awaited()
            finally:
                self.client.post(f'/api/group-campaigns/{cid}/pause')
                self.assertTrue(stopped.wait(5))
                self.assertTrue(self.worker_idle.wait(5))

    def test_edit_delete_and_isolation(self):
        self.login('alice')
        payload = {'name': 'Original', 'count': 2, 'sessions': ['one.session']}
        cid = self.client.post('/api/group-campaigns', json=payload).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        store.import_leads('leads.txt', b'@some_lead', cid=cid)
        group = store.groups(cid)[0]
        store.group_update(group['id'], status='ready')
        store.state(cid, 'running')
        delivery = store.claim(cid, group['id'])
        store.state(cid, 'paused')
        updated = {**payload, 'name': 'Editada', 'daily_limit': 42, 'messages': 'Bom dia', 'warming': True}
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json=updated).status_code, 200)
        task = store.snapshot()['campaigns'][0]
        self.assertEqual(task['name'], 'Editada')
        self.assertEqual(task['settings']['daily_limit'], 42)
        self.assertEqual(task['groups'][0]['id'], group['id'])
        self.assertEqual(task['counts'], {'sending': 1})
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json={**updated, 'dedup': 'group'}).status_code, 400)
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json={**updated, 'count': 3}).status_code, 400)
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json={**updated, 'sessions': ['missing']}).status_code, 400)
        self.login('bob')
        self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json=updated).status_code, 400)
        self.assertEqual(self.client.delete(f'/api/group-campaigns/{cid}').status_code, 400)
        self.login('alice')
        self.assertEqual(self.client.delete(f'/api/group-campaigns/{cid}').status_code, 200)
        self.assertEqual(store.snapshot()['campaigns'], [])
        self.assertEqual(store.snapshot()['total_leads'], 1)
        with store.db() as conn:
            for table in ('groups', 'deliveries', 'events'):
                self.assertEqual(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.assertEqual(self.client.delete(f'/api/group-campaigns/{cid}').status_code, 400)

    def test_replace_paused_task_ignores_other_workers_but_waits_for_its_own(self):
        import time
        self.login('alice')
        ids = [self.client.post('/api/group-campaigns', json={'name': name, 'sessions': ['one.session']}).json['id']
               for name in ('Replace', 'Keep running')]
        started = {cid: threading.Event() for cid in ids}
        release = threading.Event()

        async def fake_loop(store, task_id, gateway):
            started[task_id].set()
            while store.get(task_id)['status'] == 'running':
                await asyncio.sleep(.01)
            if task_id == ids[0]:
                while not release.is_set():
                    await asyncio.sleep(.01)

        with patch('group_campaigns.campaign_loop', fake_loop), patch('group_campaigns.TelegramCampaignGateway'):
            try:
                for cid in ids:
                    self.assertEqual(self.client.post(f'/api/group-campaigns/{cid}/start').status_code, 200)
                    self.assertTrue(started[cid].wait(5))
                task = next(t for t in self.client.get('/api/group-campaigns').json['campaigns'] if t['id'] == ids[0])
                path = f"/api/group-campaigns/{ids[0]}/groups/{task['groups'][0]['id']}"
                self.assertEqual(self.client.put(path, json={'replace': True}).status_code, 400)
                self.client.post(f'/api/group-campaigns/{ids[0]}/pause')
                draining = self.client.put(path, json={'replace': True})
                self.assertEqual(draining.status_code, 400)
                self.assertIn('já está pausada', draining.json['error'])
                release.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    snapshot = self.client.get('/api/group-campaigns').json
                    if ids[0] not in snapshot['active_worker_ids']:
                        break
                    time.sleep(.01)
                self.assertIn(ids[1], snapshot['active_worker_ids'])
                response = self.client.put(path, json={'replace': True, 'title': 'Substituto'})
                self.assertEqual(response.status_code, 200, response.json)
                saved = self.client.get('/api/group-campaigns').json['campaigns']
                replaced = next(t for t in saved if t['id'] == ids[0])
                self.assertEqual(replaced['status'], 'paused')
                self.assertEqual(replaced['groups'][0]['title'], 'Substituto')
                self.assertEqual(next(t for t in saved if t['id'] == ids[1])['status'], 'running')
            finally:
                release.set()
                for cid in ids:
                    self.client.post(f'/api/group-campaigns/{cid}/pause')
                self.assertTrue(self.worker_idle.wait(5))

    def test_admin_repair_reuses_creator_session_running_in_other_task(self):
        self.login('alice')
        target = self.client.post('/api/group-campaigns', json={
            'name': 'Repair', 'sessions': ['one.session']}).json['id']
        running = self.client.post('/api/group-campaigns', json={
            'name': 'Running', 'sessions': ['one.session']}).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        group = store.groups(target)[0]
        store.group_update(group['id'], status='ready', channel_id='42',
                           access_hash='123', creator='one.session')
        started = threading.Event()

        async def fake_loop(current_store, task_id, gateway):
            started.set()
            while current_store.get(task_id)['status'] == 'running':
                await asyncio.sleep(.01)

        gateway = SimpleNamespace(
            repair_admins=AsyncMock(return_value={'updated': 1, 'errors': []}),
            close=AsyncMock())
        with patch('group_campaigns.campaign_loop', fake_loop), \
                patch('group_campaigns.TelegramCampaignGateway', return_value=gateway):
            try:
                self.assertEqual(self.client.post(f'/api/group-campaigns/{running}/start').status_code, 200)
                self.assertTrue(started.wait(5))
                response = self.client.post(f"/api/group-campaigns/{target}/repair-admins")
                self.assertEqual(response.status_code, 202, response.json)
                deadline = __import__('time').monotonic() + 5
                while __import__('time').monotonic() < deadline:
                    response = self.client.get(f"/api/group-campaigns/{target}/repair-admins")
                    if response.json['status'] == 'complete':
                        break
                    __import__('time').sleep(.01)
                self.assertEqual(response.json['status'], 'complete')
                self.assertEqual(response.json['updated'], 1)
                self.assertEqual(response.json['successful'], 1)
                active = self.client.get('/api/group-campaigns').json['active_worker_ids']
                self.assertIn(running, active)
            finally:
                self.client.post(f'/api/group-campaigns/{running}/pause')
                deadline = __import__('time').monotonic() + 5
                while __import__('time').monotonic() < deadline:
                    active = self.client.get('/api/group-campaigns').json['active_worker_ids']
                    if running not in active:
                        break
                    __import__('time').sleep(.01)
                self.assertNotIn(running, active)

    def test_admin_repair_button_is_scoped_to_its_task_worker(self):
        script = (Path(__file__).parents[1] / 'static' / 'group_campaigns.js').read_text(encoding='utf-8')
        self.assertIn('const adminRepairBlocked = busy;', script)
        self.assertNotIn('const adminRepairBlocked = busy || data.worker_active;', script)

    def test_bulk_admin_repair_reports_partial_failures_without_http_errors(self):
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={
            'name': 'Bulk repair', 'count': 2, 'sessions': ['one.session']}).json['id']
        store = CampaignStore(str(Path(self.temp.name) / 'alice'))
        groups = store.groups(cid)
        for index, group in enumerate(groups, 1):
            store.group_update(group['id'], status='ready', channel_id=str(40 + index),
                               access_hash=str(120 + index), creator='one.session')
        gateway = SimpleNamespace(
            repair_admins=AsyncMock(side_effect=[
                {'updated': 2, 'unchanged': 1, 'errors': []},
                {'updated': 0, 'unchanged': 0, 'errors': ['Conta limitada pelo Telegram.']},
            ]),
            close=AsyncMock())
        with patch('group_campaigns.TelegramCampaignGateway', return_value=gateway):
            response = self.client.post(f'/api/group-campaigns/{cid}/repair-admins')
            self.assertEqual(response.status_code, 202, response.json)
            deadline = __import__('time').monotonic() + 5
            while __import__('time').monotonic() < deadline:
                response = self.client.get(f'/api/group-campaigns/{cid}/repair-admins')
                if response.json['status'] == 'complete':
                    break
                __import__('time').sleep(.01)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['status'], 'complete')
            self.assertEqual(response.json['completed'], 2)
            self.assertEqual(response.json['successful'], 1)
            self.assertEqual(response.json['updated'], 2)
            self.assertEqual(response.json['unchanged'], 1)
            self.assertEqual(len(response.json['failures']), 1)

    def test_start_and_pause_control_worker_without_telegram(self):
        self.login('alice')
        cid = self.client.post('/api/group-campaigns', json={'name': 'Task', 'sessions': ['one.session']}).json['id']
        started, stopped = threading.Event(), threading.Event()

        async def fake_loop(store, task_id, gateway):
            started.set()
            while store.get(task_id)['status'] == 'running':
                await asyncio.sleep(0.01)
            stopped.set()

        with patch('group_campaigns.campaign_loop', fake_loop), patch('group_campaigns.TelegramCampaignGateway'):
            self.assertTrue(self.client.post(f'/api/group-campaigns/{cid}/start').json['success'])
            self.assertTrue(started.wait(5))
            try:
                self.assertEqual(self.client.post(f'/api/group-campaigns/{cid}/start').status_code, 400)
                self.assertEqual(self.client.delete(f'/api/group-campaigns/{cid}').status_code, 400)
                self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}', json={}).status_code, 400)
                self.assertEqual(self.client.put(f'/api/group-campaigns/{cid}/groups/1', json={'replace': True}).status_code, 400)
            finally:
                self.assertTrue(self.client.post(f'/api/group-campaigns/{cid}/pause').json['success'])
                self.assertTrue(stopped.wait(5))
                self.assertTrue(self.worker_idle.wait(5))


class CampaignStoreConcurrencyTests(unittest.TestCase):
    def test_diagnostic_event_drops_busy_write_instead_of_blocking_executor(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Write contention'}, ['one'])
            lock_held = threading.Event()
            release_lock = threading.Event()

            def hold_writer_lock():
                store._write_lock.acquire()
                lock_held.set()
                release_lock.wait(3)
                store._write_lock.release()

            with ThreadPoolExecutor(max_workers=1) as pool:
                holder = pool.submit(hold_writer_lock)
                self.assertTrue(lock_held.wait(2))
                started = time.monotonic()
                self.assertFalse(store.event_recent(cid, 'diagnostic only', seconds=30))
                self.assertLess(time.monotonic() - started, 1.5)
                # Read-only task state stays available while a writer is queued.
                self.assertEqual(store.get(cid)['status'], 'paused')
                release_lock.set()
                holder.result(timeout=2)

    def test_parallel_event_writes_share_one_campaign_database_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CampaignStore(directory)
            cid = store.create({'name': 'Parallel events'}, ['one'])

            def write_batch(index):
                for offset in range(20):
                    store.event(cid, f'{index}:{offset}')

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(write_batch, range(12)))
            with store.db() as conn:
                count = conn.execute('SELECT count(*) FROM events WHERE campaign_id=?', (cid,)).fetchone()[0]
            self.assertEqual(count, 240)


if __name__ == '__main__':
    unittest.main()
