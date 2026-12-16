import json
import struct
import threading
import unittest
from http.client import HTTPConnection

import login_check
import login_relay


class FakeLocator:
    first = property(lambda self: self)

    def wait_for(self, **kwargs):
        pass


class FakePage:
    def __init__(self, url, matches):
        self.url, self.matches, self.evaluated = url, matches, []

    def locator(self, selector):
        return FakeLocator()

    def evaluate(self, script, rule):
        self.evaluated.append(rule['selector'])
        return rule['selector'] in self.matches


class LoginCheckTest(unittest.TestCase):
    def test_rule_on_platform_tab(self):
        rule = {'selector': '.avatar', 'hosts': ['www.douban.com']}
        page = FakePage('https://www.douban.com/', {'.avatar'})
        self.assertEqual(login_check.check_pages('douban', [page], [rule]), 'logged_in')

    def test_other_sites_and_hosts_are_ignored(self):
        rule = {'selector': '.avatar', 'hosts': ['www.douban.com']}
        elsewhere = FakePage('https://example.com/', {'.avatar'})
        other_host = FakePage('https://accounts.douban.com/', {'.avatar'})
        self.assertEqual(login_check.check_pages('douban', [elsewhere, other_host], [rule]), 'unknown')
        self.assertEqual(elsewhere.evaluated + other_host.evaluated, [])

    def test_no_rules_is_unknown(self):
        self.assertEqual(login_check.check_pages('netease', [FakePage('https://mp.163.com/', {'x'})]), 'unknown')


class InputTest(unittest.TestCase):
    def test_drag_replays_path_and_timing(self):
        points = [{'x': 0, 'y': 0.5, 't': 0}, {'x': 0.5, 'y': 0.5, 't': 120}, {'x': 1, 'y': 0.5, 't': 300}]
        events = login_relay.input_events({'type': 'drag', 'points': points}, 100, 50)
        self.assertEqual([e[1]['type'] for e in events], ['mousePressed', 'mouseMoved', 'mouseReleased'])
        self.assertEqual([round(e[2], 3) for e in events], [0, 0.12, 0.18])
        self.assertEqual((events[2][1]['x'], events[2][1]['y']), (100, 25))

    def test_drag_validation(self):
        for points in ([{'x': 0, 'y': 0, 't': 0}], [{'x': 0, 'y': 0, 't': 5}, {'x': 2, 'y': 0, 't': 6}],
                       [{'x': 0, 'y': 0, 't': 5}, {'x': 0, 'y': 0, 't': 1}], [{'x': 0, 'y': 0, 't': 0}] * 241,
                       [{'x': 0, 'y': 0, 't': 0}, {'x': float('nan'), 'y': 0, 't': 1}]):
            with self.assertRaises(ValueError):
                login_relay.drag_path(points)

    def test_click_scroll_text_key(self):
        click = login_relay.input_events({'type': 'click', 'x': 0.5, 'y': 1}, 200, 100)
        self.assertEqual([e[1]['type'] for e in click], ['mousePressed', 'mouseReleased'])
        self.assertEqual(click[0][1]['x'], 100)
        scroll = login_relay.input_events({'type': 'scroll', 'x': 0, 'y': 0, 'dy': 5000}, 10, 10)
        self.assertEqual(scroll[0][1]['deltaY'], 900)
        self.assertEqual(login_relay.input_events({'type': 'text', 'value': 'ab'}, 1, 1)[0][0], 'Input.insertText')
        self.assertEqual(len(login_relay.input_events({'type': 'key', 'key': 'Enter'}, 1, 1)), 2)
        for body in ({'type': 'click', 'x': 2, 'y': 0}, {'type': 'text', 'value': 'x' * 65},
                     {'type': 'key', 'key': 'F12'}, {'type': 'eval'}):
            with self.assertRaises(ValueError):
                login_relay.input_events(body, 1, 1)


class StreamTest(unittest.TestCase):
    CAPS = {'version': 1, 'binary': True, 'formats': ['h264'], 'flowControls': ['credit-window-v1'], 'maxInFlightFrames': 4}

    def test_negotiate(self):
        self.assertEqual(login_relay.negotiate({**self.CAPS, 'gateway': dict(self.CAPS)}), ('credit-window-v1', 4))
        self.assertEqual(login_relay.negotiate({**self.CAPS, 'gateway': {**self.CAPS, 'flowControls': ['credit-v1']}}),
                         ('credit-v1', 1))
        with self.assertRaises(login_relay.StreamUnsupported):
            login_relay.negotiate({**self.CAPS, 'gateway': {**self.CAPS, 'formats': ['vp8']}})
        with self.assertRaises(login_relay.StreamUnsupported):
            login_relay.negotiate(None)

    def test_frame_header(self):
        header = json.dumps({'streamId': 's1', 'type': 'screencastFrame', 'mimeType': 'video/h264', 'frameId': 1}).encode()
        packet = struct.pack('>I', len(header)) + header + b'\x00\x00\x00\x01'
        self.assertEqual(login_relay.frame_header(packet, 's1')['frameId'], 1)
        self.assertIsNone(login_relay.frame_header(packet, 's2'))
        self.assertIsNone(login_relay.frame_header(packet[:4 + len(header)], 's1'))


class FakeViewer:
    session_id = 'session-secret-id'

    def __init__(self):
        self.actions, self.closed = [], False

    def frame(self, capture=True):
        return {'image': 'AAAA', 'tabs': [{'id': 't1', 'title': 'Example'}], 'tab': 't1'} if capture else \
            {'tabs': [{'id': 't1', 'title': 'Example'}], 'tab': 't1'}

    def action(self, body):
        self.actions.append(body)

    def close(self):
        self.closed = True


class RelayHttpTest(unittest.TestCase):
    def setUp(self):
        self.server = login_relay.serve('127.0.0.1', 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.viewer = FakeViewer()
        self.token = login_relay.register(self.viewer)
        self.addCleanup(lambda: login_relay.WINDOWS[self.token].expiry.cancel())
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def test_page_frame_and_unknown_token(self):
        response, _ = self.request('GET', f'/view/{self.token}')
        self.assertEqual((response.status, response.getheader('Location')), (301, f'/view/{self.token}/'))
        response, data = self.request('GET', f'/view/{self.token}/')
        self.assertEqual(response.status, 200)
        self.assertIn(b'relay.js', data)
        response, data = self.request('GET', f'/view/{self.token}/frame')
        self.assertEqual(json.loads(data)['image'], 'AAAA')
        self.assertNotIn(b'session-secret-id', data)
        self.assertEqual(self.request('GET', '/view/' + '0' * 32 + '/frame')[0].status, 404)

    def test_action_requires_json_and_same_origin(self):
        path = f'/view/{self.token}/action'
        body = json.dumps({'type': 'click', 'x': 0.1, 'y': 0.1, 'tab': 't1'})
        self.assertEqual(self.request('POST', path, body, {'Content-Type': 'text/plain'})[0].status, 403)
        self.assertEqual(self.request('POST', path, body, {'Content-Type': 'application/json',
                                                           'Origin': 'https://evil.test'})[0].status, 403)
        self.assertEqual(self.request('POST', path, body, {'Content-Type': 'application/json'})[0].status, 200)
        self.assertEqual(self.viewer.actions[0]['type'], 'click')


if __name__ == '__main__':
    unittest.main()
