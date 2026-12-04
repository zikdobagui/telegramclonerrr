import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from group_campaigns import CampaignConnectionPool, TelegramCampaignGateway


class ConnectionPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = CampaignConnectionPool()

    async def asyncTearDown(self):
        self.pool.loop.call_soon_threadsafe(self.pool.loop.stop)
        self.pool.thread.join(2)
        self.pool.loop.close()

    async def test_shared_connection_survives_first_task_pause(self):
        first = self.pool.attach(TelegramCampaignGateway({}, {'same': {}}, (1, 'test')))
        second = self.pool.attach(TelegramCampaignGateway({}, {'same': {}}, (1, 'test')))
        client = SimpleNamespace(disconnect=AsyncMock())
        self.pool.clients['same'] = client
        self.assertIs(first.clients, second.clients)
        await first.close()
        client.disconnect.assert_not_awaited()
        self.assertIn('same', second.clients)
        await second.close()
        client.disconnect.assert_awaited_once()
        self.assertEqual(self.pool.clients, {})

    async def test_operations_use_one_loop_and_queue_without_overlap(self):
        active = 0
        peak = 0
        loops = []
        class Gateway:
            sessions = {'same': {}}
            async def invite(self):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                loops.append(asyncio.get_running_loop())
                await asyncio.sleep(0.01)
                active -= 1
                return True
            async def close(self):
                pass
        first = self.pool.attach(Gateway())
        second = self.pool.attach(Gateway())
        self.assertEqual(await asyncio.gather(first.invite(), second.invite()), [True, True])
        self.assertEqual(peak, 1)
        self.assertTrue(all(loop is self.pool.loop for loop in loops))
        await first.close()
        await second.close()

    async def test_different_accounts_execute_invites_concurrently(self):
        active = 0
        peak = 0
        ready = asyncio.Event()
        class Gateway:
            sessions = {'one': {}, 'two': {}}
            async def invite(self, group, name):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), timeout=1)
                active -= 1
                return name
            async def close(self):
                pass
        gateway = self.pool.attach(Gateway())
        try:
            self.assertEqual(await asyncio.gather(gateway.invite({}, 'one'), gateway.invite({}, 'two')), ['one', 'two'])
            self.assertEqual(peak, 2)
        finally:
            await gateway.close()

    async def test_monitoring_and_source_preparation_do_not_lock_unrelated_accounts(self):
        import threading
        for method, args in (
            ('member_count', ({'creator': 'one'},)),
            ('check_delivery', ({'creator': 'one'}, {})),
            ('prepare_sources', (None, 1, ['one', 'two'])),
        ):
            with self.subTest(method=method):
                entered = threading.Event()
                class Gateway:
                    sessions = {'one': {}, 'two': {}}
                    release = None
                    async def blocked(self, *args):
                        self.release = asyncio.Event()
                        entered.set()
                        await self.release.wait()
                        return True
                    member_count = blocked
                    check_delivery = blocked
                    prepare_sources = blocked
                    async def invite(self, group, name):
                        return name
                    async def close(self):
                        pass
                raw = Gateway()
                gateway = self.pool.attach(raw)
                pending = asyncio.create_task(getattr(gateway, method)(*args))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    self.assertEqual(await asyncio.wait_for(gateway.invite({}, 'two'), .5), 'two')
                finally:
                    if raw.release:
                        self.pool.loop.call_soon_threadsafe(raw.release.set)
                    await pending
                    await gateway.close()

    async def test_closing_one_task_does_not_wait_for_accounts_reserved_by_another(self):
        import threading
        first = self.pool.attach(TelegramCampaignGateway({}, {'same': {}}, (1, 'test')))
        second = self.pool.attach(TelegramCampaignGateway({}, {'same': {}}, (1, 'test')))
        client = SimpleNamespace(disconnect=AsyncMock())
        self.pool.clients['same'] = client
        entered = threading.Event()
        release = None
        async def hold_account():
            nonlocal release
            release = asyncio.Event()
            async with self.pool.operation_locks.setdefault('same', asyncio.Lock()):
                entered.set()
                await release.wait()
        future = asyncio.run_coroutine_threadsafe(hold_account(), self.pool.loop)
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            await asyncio.wait_for(first.close(), .5)
            client.disconnect.assert_not_awaited()
        finally:
            if release:
                self.pool.loop.call_soon_threadsafe(release.set)
            await asyncio.wrap_future(future)
            await second.close()
        client.disconnect.assert_awaited_once()
