import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from lite.config import ConfigStore
from lite.scheduler import Scheduler
from lite.service import Service
from lite.web import UserError


class ServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ConfigStore(Path(tmp.name) / 'config.json')
        cfg = {'cookie':'secret-test-only', 'tasks':[], 'timezone':'Asia/Shanghai',
               'window':{'start':'20:00','end':'20:10','interval_minutes':1}}
        self.store.create(cfg)
        self.worker = Scheduler(Path(tmp.name) / 'state.db', self.store.load, Mock(return_value={'saved':1}))
        self.addCleanup(self.worker.stop)
        self.service = Service(self.store,self.worker)
        self.service.save_task(dict(name='动漫',share_url='https://pan.quark.cn/s/abcd',dest_path='番剧',
                                    start_episode=150,weekdays=[7],enabled=True))
        self.task = self.store.load()['tasks'][0]

    def test_consistent_snapshot_after_manual_run(self):
        self.assertTrue(self.service.run_now(self.task['id']))
        with self.assertRaises(UserError): self.service.delete_task(self.task['id'])
        self.worker.tick()
        state=self.service.snapshot()
        self.assertEqual(state['tasks'][0]['last_run']['state'],'ok')
        self.assertEqual(state['status']['runs'][0]['summary'],'已转存 1 个文件')
        self.assertNotIn('secret-test-only',repr(state))
        self.service.delete_task(self.task['id'])
        self.assertEqual(self.store.load()['tasks'],[])

    def test_settings_keep_blank_cookie_and_reject_invalid_window_atomically(self):
        self.service.save_settings({'cookie':'','interval_minutes':2})
        cfg = self.store.load()
        self.assertEqual(cfg['cookie'],'secret-test-only')
        with self.assertRaises(UserError):
            self.service.save_settings({'cookie':'newcookie','window_end':'18:05'})
        self.assertEqual(cfg,self.store.load())

    def test_cookie_check_reads_saved_cookie_without_running_tasks(self):
        before = self.store.load()
        with patch('lite.service.QuarkClient') as client:
            for status in ('valid', 'invalid', 'unknown'):
                client.return_value.check_cookie.return_value = status
                self.assertEqual(self.service.check_cookie(), status)
                client.assert_called_with(before['cookie'])
        self.assertEqual(self.store.load(), before)
        self.worker.run_task.assert_not_called()

    def test_unconfigured_cookie_does_not_contact_quark(self):
        self.store.edit(lambda c: c.update(cookie=''))
        with patch('lite.service.QuarkClient') as client:
            self.assertEqual(self.service.check_cookie(), 'missing')
            client.assert_not_called()

    def test_changed_cookie_discards_stale_result(self):
        def change_cookie():
            self.store.edit(lambda c: c.update(cookie='replacement'))
            return 'valid'
        with patch('lite.service.QuarkClient') as client:
            client.return_value.check_cookie.side_effect = change_cookie
            with self.assertRaises(UserError):
                self.service.check_cookie()

    def test_invalid_edit_keeps_original_subscription(self):
        # Empty or malformed subscription inputs never replace a migrated subscription.
        with self.assertRaises(UserError):
            self.service.save_task({**self.task,'share_url':'https://other.example/s/share'})
        self.assertEqual(self.store.load()['tasks'][0],self.task)

    def test_pending_transfer_blocks_changed_share_or_target(self):
        def uncertain(cookie,task,checkpoint):
            checkpoint({'names':['test.mp4'],'task_id':None,'dest_fid':'unique'})
            raise RuntimeError('interrupted')
        self.worker.run_task=uncertain
        self.service.run_now(self.task['id'])
        self.worker.tick()
        with self.assertRaises(UserError): self.service.save_task({**self.task,'dest_path':'/different'})
        with self.assertRaises(UserError): self.service.delete_task(self.task['id'])
