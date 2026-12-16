import copy
import json
import tempfile
import unittest
from pathlib import Path

import platforms

EXPECTED = {'xiaohongshu', 'weibo', 'zhihu', 'toutiao', 'bilibili', 'baijiahao', 'sohu', 'netease',
            'jianshu', 'yiche', 'xueqiu', 'douban'}


class PlatformRulesTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(platforms.PATH.read_text(encoding='utf-8'))

    def load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'platforms.json'
            path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            return platforms.load(path)

    def test_all_twelve_platforms_load(self):
        loaded = platforms.load()
        self.assertEqual(set(loaded), EXPECTED)
        for entry in loaded.values():
            self.assertTrue(entry['login']['entry_url'].startswith('https://'))
            self.assertTrue(entry['publish']['guide'])
            self.assertTrue(entry['login']['evidence'])

    def test_rule_coverage_matches_source(self):
        loaded = platforms.load()
        without = {p for p, e in loaded.items() if not e['login']['signed_in']}
        self.assertEqual(without, {'baijiahao', 'netease', 'jianshu', 'yiche'})

    def test_url_outside_domain_is_rejected(self):
        data = copy.deepcopy(self.data)
        data['weibo']['publish']['start_url'] = 'https://evil.example/weibo.com/'
        with self.assertRaises(platforms.PlatformError):
            self.load(data)

    def test_lookalike_host_is_rejected(self):
        data = copy.deepcopy(self.data)
        data['zhihu']['login']['entry_url'] = 'https://notzhihu.com/'
        with self.assertRaises(platforms.PlatformError):
            self.load(data)

    def test_unknown_rule_field_is_rejected(self):
        data = copy.deepcopy(self.data)
        data['weibo']['login']['signed_in'][0]['script'] = 'alert(1)'
        with self.assertRaises(platforms.PlatformError):
            self.load(data)

    def test_rule_host_outside_platform_is_rejected(self):
        data = copy.deepcopy(self.data)
        data['douban']['login']['signed_in'][0]['hosts'] = ['douban.com.evil.example']
        with self.assertRaises(platforms.PlatformError):
            self.load(data)

    def test_on_platform(self):
        self.assertTrue(platforms.on_platform('weibo', 'https://passport.weibo.com/sso/signin'))
        self.assertTrue(platforms.on_platform('weibo', 'https://m.weibo.cn/detail/1'))
        self.assertFalse(platforms.on_platform('weibo', 'http://weibo.com/'))
        self.assertFalse(platforms.on_platform('weibo', 'https://weibo.com.evil.example/'))
        with self.assertRaises(platforms.PlatformError):
            platforms.get('myspace')


if __name__ == '__main__':
    unittest.main()
