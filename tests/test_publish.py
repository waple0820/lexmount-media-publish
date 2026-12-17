import io
import json
import unittest
from email import policy
from email.parser import BytesParser
from urllib.error import HTTPError

import publish

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 32
JPEG = b'\xff\xd8\xff' + b'1' * 32
ENV = {'LEXMOUNT_PROJECT_ID': 'proj-test', 'LEXMOUNT_API_KEY': 'key-test',
       'BROWSER_AGENT_URL': 'https://agent.test', 'LEXMOUNT_BASE_URL': 'https://browser.test'}


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Records requests; answers with the queued values (dicts, or exceptions to raise)."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, request, timeout=None):
        data = request.data
        if data is not None and not isinstance(data, bytes):
            data = b''.join(data)
        self.requests.append((request, data))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Response(json.dumps({'data': answer}).encode())


def agent(*answers):
    client = publish.BrowserAgent(ENV)
    client.opener = FakeOpener(*answers)
    return client


def parse_multipart(content_type, data):
    message = BytesParser(policy=policy.default).parsebytes(
        b'Content-Type: ' + content_type.encode() + b'\r\nMIME-Version: 1.0\r\n\r\n' + data)
    return [(part.get_param('name', header='content-disposition'), part.get_filename(),
             part.get_content_type(), part.get_payload(decode=True)) for part in message.iter_parts()]


class MultipartTest(unittest.TestCase):
    def test_request_then_files_in_order(self):
        body = {'query': '中文稿件', 'context_id': 'ctx'}
        kind, chunks, length = publish.encode_run(body, [('a.png', 'image/png', PNG), ('b.jpg', 'image/jpeg', JPEG)])
        data = b''.join(chunks)
        self.assertEqual(length, len(data))
        parts = parse_multipart(kind, data)
        self.assertEqual([p[0] for p in parts], ['request', 'files', 'files'])
        self.assertEqual(json.loads(parts[0][3]), body)
        self.assertEqual([(p[1], p[2], p[3]) for p in parts[1:]], [('a.png', 'image/png', PNG), ('b.jpg', 'image/jpeg', JPEG)])

    def test_image_limits(self):
        with self.assertRaises(ValueError):
            publish.check_images([('a.png', 'image/png', PNG)] * 21)
        with self.assertRaises(ValueError):
            publish.check_images([('a.png', 'image/png', PNG + b'0' * (5 * 1024 * 1024))])
        with self.assertRaises(ValueError):
            publish.check_images([('a.png', 'image/png', JPEG)])
        with self.assertRaises(ValueError):
            publish.check_images([('a.gif', 'image/gif', b'GIF89a')])
        with self.assertRaises(ValueError):
            publish.check_images([('../a.png', 'image/png', PNG)])
        self.assertEqual(len(publish.check_images([('a.png', 'image/png', PNG)] * 20)), 20)


class CreateRunTest(unittest.TestCase):
    def test_json_create_headers_and_payload(self):
        client = agent({'id': 'run_1'})
        self.assertEqual(client.create_run('weibo', 'ctx-1', '标题', '正文', 'post-0001'), 'run_1')
        request, data = client.opener.requests[0]
        self.assertEqual(request.full_url, 'https://agent.test/v2/browser-agent/runs')
        self.assertEqual(request.get_method(), 'POST')
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers['project-id'], 'proj-test')
        self.assertEqual(headers['api-key'], 'key-test')
        self.assertEqual(headers['base-url'], 'https://browser.test')
        self.assertEqual(headers['idempotency-key'], 'post-0001')
        self.assertEqual(headers['content-type'], 'application/json')
        payload = json.loads(data)
        self.assertEqual(payload['context_id'], 'ctx-1')
        self.assertEqual(payload['start_url'], 'https://weibo.com/')
        self.assertEqual(payload['metadata'], {'operation': 'publish', 'platform': 'weibo', 'mode': 'publish'})
        self.assertTrue(payload['human_intervention_enabled'])
        self.assertIn('"title": "标题"', payload['query'])

    def test_multipart_create_uses_image_start_page(self):
        client = agent({'id': 'run_2'})
        client.create_run('xiaohongshu', 'ctx-1', 't', 'b', 'post-0002', images=[('1.png', 'image/png', PNG)])
        request, data = client.opener.requests[0]
        parts = parse_multipart(request.get_header('Content-type'), data)
        payload = json.loads(parts[0][3])
        self.assertIn('target=image', payload['start_url'])
        self.assertEqual(payload['metadata']['image_upload'], 'sequential')
        self.assertIn('upload_run_image', payload['query'])
        self.assertEqual([p[0] for p in parts], ['request', 'files'])

    def test_idempotency_key_is_required_and_checked(self):
        for key in (None, '', 'short', 'has space key', 'x' * 129, 'bad/slash1'):
            client = agent()
            with self.assertRaises(ValueError):
                client.create_run('weibo', 'ctx', 't', 'b', key)
            self.assertEqual(client.opener.requests, [])   # nothing was sent
        self.assertTrue(publish.check_key(publish.new_idempotency_key()))

    def test_uncertain_create_vs_refused_create(self):
        for answer in (HTTPError('u', 502, 'bad gateway', {}, None), HTTPError('u', 408, 'timeout', {}, None),
                       TimeoutError(), {'no_id': True}):
            with self.assertRaises(publish.MutationUncertain):
                agent(answer).create_run('weibo', 'ctx', 't', 'b', 'post-0003')
        with self.assertRaises(publish.GatewayError) as caught:
            agent(HTTPError('u', 422, 'invalid', {}, None)).create_run('weibo', 'ctx', 't', 'b', 'post-0003')
        self.assertNotIsInstance(caught.exception, publish.MutationUncertain)

    def test_fill_only_query(self):
        query = publish.build_query('toutiao', 't', 'b', fill_only=True)
        self.assertIn('本次只填写不发布', query)
        self.assertIn('"status":"filled"', query)
        self.assertNotIn(publish.PUBLISH, query)
        client = agent({'id': 'run_3'})
        client.create_run('toutiao', 'ctx', 't', 'b', 'post-0004', fill_only=True)
        self.assertEqual(json.loads(client.opener.requests[0][1])['metadata']['mode'], 'fill_only')

    def test_query_too_long(self):
        with self.assertRaises(ValueError):
            publish.build_query('weibo', 't', '字' * 8000)

    def test_cancel_and_complete_use_stable_keys(self):
        client = agent({}, {}, {})
        client.cancel('run_1')
        client.complete_intervention('run_1', 'int_1')
        client.cancel('run_1')
        keys = [r.get_header('Idempotency-key') for r, _ in client.opener.requests]
        self.assertEqual(keys[0], keys[2])
        self.assertNotEqual(keys[0], keys[1])
        self.assertEqual(json.loads(client.opener.requests[1][1]), {'outcome': 'resolved'})
        self.assertTrue(client.opener.requests[1][0].full_url.endswith('/runs/run_1/interventions/int_1/complete'))

    def test_bad_configuration(self):
        for change in ({'BROWSER_AGENT_URL': 'http://agent.test'}, {'LEXMOUNT_API_KEY': ''},
                       {'LEXMOUNT_BASE_URL': 'https://browser.test/path'}):
            with self.assertRaises(ValueError):
                publish.BrowserAgent({**ENV, **change})


def run(status='succeeded', output=None, mode='publish', **extra):
    return {'id': 'run_1', 'status': status, 'stop_reason': 'completed', 'output': output,
            'metadata': {'operation': 'publish', 'platform': 'weibo', 'mode': mode}, **extra}


CLICK_SUBMIT = {'seq': 5, 'type': 'click', 'status': 'succeeded', 'text': '点击「发送」'}


class ParseRunTest(unittest.TestCase):
    def test_receipt_required_for_success(self):
        result = publish.parse_run(run(output={'status': 'published', 'receipt': '发布成功 https://weibo.com/123/AbCd'}))
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['post_url'], 'https://weibo.com/123/AbCd')
        self.assertEqual(publish.parse_run(run(output={'status': 'published', 'receipt': ' '}))['status'], 'unknown')
        self.assertEqual(publish.parse_run(run(output='not json'))['status'], 'unknown')

    def test_fenced_output_and_submitted(self):
        output = '```json\n{"status":"submitted","receipt":"审核中"}\n```'
        self.assertEqual(publish.parse_run(run(output=output))['status'], 'submitted')

    def test_failure_after_submit_click_is_unknown(self):
        result = publish.parse_run(run(output={'status': 'failed'}, actions=[CLICK_SUBMIT]))
        self.assertEqual(result['status'], 'unknown')
        result = publish.parse_run(run(status='timed_out', actions=[CLICK_SUBMIT], error={'code': 'execution_budget_reached'}))
        self.assertEqual(result['status'], 'unknown')
        result = publish.parse_run(run(status='timed_out', actions=[{**CLICK_SUBMIT, 'text': '点击「标题」'}]))
        self.assertEqual(result['status'], 'failed')

    def test_account_action_required_stays_failed(self):
        result = publish.parse_run(run(output={'status': 'failed', 'reason': 'account_action_required', 'detail': '请绑定手机号'},
                                       actions=[CLICK_SUBMIT]))
        self.assertEqual(result['status'], 'failed')
        self.assertIn('请绑定手机号', result['detail'])

    def test_fill_only(self):
        self.assertEqual(publish.parse_run(run(output={'status': 'filled'}, mode='fill_only'))['status'], 'filled')
        self.assertEqual(publish.parse_run(run(output={'status': 'filled'}))['status'], 'unknown')

    def test_running_and_intervention(self):
        self.assertEqual(publish.parse_run(run(status='queued'))['status'], 'running')
        result = publish.parse_run(run(status='waiting_for_human', intervention={
            'id': 'int_1', 'url': 'https://human.test/x', 'summary': '请完成滑块验证', 'expires_at': '2026-12-15T10:00:00Z'}))
        self.assertEqual(result['status'], 'waiting_for_human')
        self.assertEqual(result['intervention']['url'], 'https://human.test/x')
        bad = publish.parse_run(run(status='waiting_for_human', intervention={'id': 'i', 'url': 'javascript:alert(1)'}))
        self.assertEqual(bad['intervention']['url'], '')

    def test_context_locked(self):
        result = publish.parse_run(run(status='failed', error={'code': 'browser_session_creation_failed',
                                                               'details': {'upstream': {'message': 'context_lock_failed'}}}))
        self.assertEqual((result['status'], result['reason']), ('failed', 'context_locked'))

    def test_content_blocked(self):
        for kw in ({'stop_reason': 'blocked', 'error': {'code': 'internal_error'}},
                   {'error': {'code': 'internal_error', 'details': {'internal_code': 'runtime_rejected'}}},
                   {'stop_reason': 'blocked', 'error': {'code': 'content_moderation_blocked', 'details': {'stage': 'output'}}}):
            result = publish.parse_run(run(status='failed', **kw))
            self.assertEqual((result['status'], result['reason']), ('failed', 'content_blocked'))
        # blocked after the submit click may already have posted
        result = publish.parse_run(run(status='failed', stop_reason='blocked', error={'code': 'internal_error'},
                                       actions=[CLICK_SUBMIT]))
        self.assertEqual(result['status'], 'unknown')

    def test_post_link(self):
        self.assertEqual(publish.post_link('baijiahao', 'https://baijiahao.baidu.com/s?id=1790000000000&from=x#y'),
                         'https://baijiahao.baidu.com/s?id=1790000000000')
        self.assertEqual(publish.post_link('weibo', 'https://weibo.com/'), '')
        self.assertEqual(publish.post_link('weibo', 'https://evil.test/123/abc'), '')
        self.assertEqual(publish.post_link('yiche', 'https://mp.yiche.com/a/1'), '')   # no link rule
        self.assertEqual(publish.link_from_receipt('douban', '已发布：https://www.douban.com/note/123456/。'),
                         'https://www.douban.com/note/123456/')

    def test_wait_reports_intervention_once(self):
        client = agent(run(status='waiting_for_human', intervention={'id': 'int_1', 'url': 'https://h.test/'}),
                       run(status='waiting_for_human', intervention={'id': 'int_1', 'url': 'https://h.test/'}),
                       run(output={'status': 'submitted', 'receipt': 'ok'}))
        seen = []
        result = client.wait('run_1', interval=0, on_intervention=seen.append)
        self.assertEqual(result['status'], 'submitted')
        self.assertEqual([i['id'] for i in seen], ['int_1'])


if __name__ == '__main__':
    unittest.main()
