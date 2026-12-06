import json
import tempfile
import unittest

from group_campaigns import CampaignStore


class LeadProgressTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = CampaignStore(directory.name)

    def task(self, dedup='task'):
        cid = self.store.create({'name': 'Progress', 'count': 2, 'daily_limit': 10, 'dedup': dedup}, ['one'])
        for group in self.store.groups(cid):
            self.store.group_update(group['id'], status='ready')
        self.store.import_leads('members.json', json.dumps({'members': [{'id': uid} for uid in (123, 456)]}).encode(), cid=cid)
        self.store.state(cid, 'running')
        return cid, self.store.groups(cid)

    def progress(self, cid):
        with self.store.db() as conn:
            return self.store._lead_progress(conn, cid)

    def test_only_confirmed_additions_reduce_remaining_and_original_list_is_preserved(self):
        cid, groups = self.task()
        delivery = self.store.claim(cid, groups[0]['id'])
        self.assertEqual(self.progress(cid)['remaining'], 2)
        self.store.finish(delivery['id'], 'unknown')
        self.assertEqual(self.progress(cid)['remaining'], 2)
        self.store.finish(delivery['id'], 'added')
        self.assertEqual(self.progress(cid), {'total': 2, 'completed': 1, 'remaining': 1, 'mode': 'one_group'})
        self.assertEqual(self.store.lead_count(cid), 2)
        self.assertEqual(len(self.store.export_leads(cid)), 2)
        self.store.clear_events(cid)
        self.assertEqual(self.store.snapshot()['campaigns'][0]['lead_progress']['remaining'], 1)

    def test_all_groups_distribution_completes_contact_only_after_each_target(self):
        cid, groups = self.task('group')
        first = self.store.claim(cid, groups[0]['id'])
        self.store.finish(first['id'], 'added')
        self.assertEqual(self.progress(cid)['remaining'], 2)
        second = self.store.claim(cid, groups[1]['id'])
        self.assertEqual(first['lead_id'], second['lead_id'])
        self.store.finish(second['id'], 'added')
        self.assertEqual(self.progress(cid), {'total': 2, 'completed': 1, 'remaining': 1, 'mode': 'all_groups'})

    def test_replaced_list_does_not_subtract_confirmations_of_removed_contacts(self):
        cid, groups = self.task()
        delivery = self.store.claim(cid, groups[0]['id'])
        self.store.finish(delivery['id'], 'added')
        self.store.import_leads('new.json', b'{"members":[{"id":789}]}', cid=cid, mode='replace')
        self.assertEqual(self.progress(cid), {'total': 1, 'completed': 0, 'remaining': 1, 'mode': 'one_group'})
        self.store.import_leads('again.json', b'{"members":[{"id":123}]}', cid=cid, mode='append')
        self.assertEqual(self.progress(cid)['remaining'], 1)
