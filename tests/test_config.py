import copy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lite.config import ConfigStore, migrate, parse_legacy_schedule
from lite.init import initialize


class FreshInstallTest(unittest.TestCase):
    def test_initial_config_is_private_and_never_overwritten(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            initialize(path, 'test-password', 'Asia/Shanghai')
            config = ConfigStore(path).load()
            self.assertEqual(config['webui'], {'username': 'admin', 'password': 'test-password'})
            self.assertEqual(config['cookie'], '')
            self.assertEqual(config['tasks'], [])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                initialize(path, 'different', 'UTC')
            self.assertEqual(ConfigStore(path).load(), config)

    def test_invalid_initialization_does_not_create_config(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            with self.assertRaises(ValueError):
                initialize(path, '', 'UTC')
            self.assertFalse(path.exists())


class MigrationTest(unittest.TestCase):
    def example(self):
        return {'cookie': ['secret-cookie'], 'webui': {'username': 'me', 'password': 'secret'},
                'crontab': '0,1,2,3,4,5,6,7,8,9,10 20 * * *',
                'tasklist': [{'taskname': '测试', 'shareurl': 'https://pan.quark.cn/s/abcd',
                              'savepath': '动漫/示例', 'runweek': [7],
                              'pattern': r'^(?:16[6-9]|1[7-9]\d|[2-9]\d{2}|\d{4,})', 'shareurl_ban': 'invalid'}]}

    def test_migration_preserves_schedule_threshold_and_credentials(self):
        old = self.example()
        config = migrate(old)
        t = config['tasks'][0]
        self.assertEqual((t['start_episode'], t['dest_path'], t['weekdays']), (166, '/动漫/示例', [7]))
        self.assertTrue(t['issue'])
        self.assertEqual(config['window'], {'start': '20:00', 'end': '20:10', 'interval_minutes': 1})
        self.assertEqual(config['cookie'], old['cookie'][0])
        self.assertEqual(config['webui'], old['webui'])
        self.assertEqual(config['crontab'],old['crontab'])
        self.assertEqual(t['id'], migrate(old)['tasks'][0]['id'])

    def test_all_live_rules(self):
        rules = [(r'(?i)^(?:1[5-9]\d|[2-9]\d{2,}).*\.mp4$',150), (r'^(?:4\d|[5-9]\d|\d{3,})',40),
                 (r'^(?:24\d|2[5-9]\d|[3-9]\d{2}|\d{4,})',240), (r'^(?:1[6-9]\d|[2-9]\d{2}|\d{4,})',160),
                 (r'^(?:[1-9]\d|\d{3,})',10), ('',0), (r'^(?:10[3-9]|1[1-9]\d|[2-9]\d{2,}).',103),
                 (r'^(?:20[8-9]|2[1-9]\d|[3-9]\d{2,})',208)]
        for rule, value in rules:
            old = self.example()
            old['tasklist'][0]['pattern'] = rule
            self.assertEqual(migrate(old)['tasks'][0]['start_episode'], value)

    def test_unsupported_filters_stop_migration(self):
        old = self.example()
        old['tasklist'][0]['pattern'] = 'unrecognized-rule'
        with self.assertRaises(ValueError): migrate(old)
        with self.assertRaises(ValueError): parse_legacy_schedule('1 10,20 * * MON')

    def test_atomic_edits_and_secret_permissions(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            store = ConfigStore(path)
            config = migrate(self.example())
            store.create(config)
            with self.assertRaises(FileExistsError): store.create(config)
            def fail(c):
                c['cookie']='modified'
                raise ValueError()
            with self.assertRaises(ValueError): store.edit(fail)
            self.assertEqual(store.load(),config)
            new = copy.deepcopy(config)
            new['cookie'] = 'newsecret'
            store.edit(lambda c: c.update(cookie='newsecret'))
            self.assertEqual(store.load(),new)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
