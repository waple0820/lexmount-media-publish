"""Step 2: show the cloud browser to the customer and relay their clicks, drags and keys back.

The server holds the CDP WebSocket. The browser page only ever receives pictures (JPEG
screenshots, or optionally an H.264 stream) and tab titles, and sends normalized input
coordinates; the CDP URL never leaves this process.

Run:  python3 login_relay.py --platform weibo --context <context_id>
      python3 login_relay.py --demo-url https://example.com      (no Context, for a smoke test)
"""
import argparse
import json
import logging
import math
import re
import secrets
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import contexts
from contexts import SessionEnded

log = logging.getLogger(__name__)
ROOT = Path(__file__).parent
VIEW_TTL = 20 * 60        # seconds a login window stays open
UNRESPONSIVE_AFTER = 20   # seconds of uninterrupted frame failures
DRAG_POINTS = 240         # samples per drag, enough for a slider the user drags by hand
DRAG_MS = 10000           # longest drag replayed, in milliseconds
KEYS = {'Enter': 13, 'Tab': 9, 'Backspace': 8, 'Escape': 27}


class Unresponsive(RuntimeError):
    """The session still exists, but its browser has stopped answering."""


def drag_path(points):
    """Validate a recorded drag: [{x, y, t}] with x, y in [0, 1] and t in ms, non-decreasing."""
    if not isinstance(points, list) or not 2 <= len(points) <= DRAG_POINTS:
        raise ValueError('invalid drag')
    path, last = [], 0
    for p in points:
        if not isinstance(p, dict):
            raise ValueError('invalid drag')
        x, y, t = p.get('x'), p.get('y'), p.get('t')
        if any(type(n) not in (float, int) or not math.isfinite(n) for n in (x, y, t)) or \
                not (0 <= x <= 1 and 0 <= y <= 1 and last <= t <= DRAG_MS):
            raise ValueError('invalid drag')
        path.append((x, y, t))
        last = t
    return path


def input_events(body, width, height):
    """CDP (method, params, delay_s) for one validated user action on a width x height viewport."""
    cmd = body.get('type')
    if cmd == 'drag':
        # Replay the user's own path and timing, sample by sample.
        path, events, previous = drag_path(body.get('points')), [], 0
        for i, (x, y, t) in enumerate(path):
            kind = 'mousePressed' if i == 0 else 'mouseReleased' if i == len(path) - 1 else 'mouseMoved'
            event = dict(type=kind, x=x * width, y=y * height, button='left', buttons=0 if kind == 'mouseReleased' else 1)
            if kind != 'mouseMoved':
                event['clickCount'] = 1
            events.append(('Input.dispatchMouseEvent', event, (t - previous) / 1000))
            previous = t
        return events
    if cmd in {'click', 'scroll'}:
        x, y = body.get('x'), body.get('y')
        if any(type(n) not in (float, int) or not 0 <= n <= 1 for n in (x, y)):
            raise ValueError('invalid coordinates')
        point = dict(x=x * width, y=y * height)
        if cmd == 'scroll':
            dy = body.get('dy')
            if type(dy) not in (int, float) or not math.isfinite(dy):
                raise ValueError('invalid scroll')
            return [('Input.dispatchMouseEvent', dict(type='mouseWheel', deltaX=0, deltaY=max(-900, min(900, dy)), **point), 0)]
        return [('Input.dispatchMouseEvent', dict(type=state, button='left', clickCount=1, **point), 0)
                for state in ('mousePressed', 'mouseReleased')]
    if cmd == 'text':
        value = body.get('value')
        if not isinstance(value, str) or not 1 <= len(value) <= 64:
            raise ValueError('invalid text')
        return [('Input.insertText', {'text': value}, 0)]
    if cmd == 'key' and body.get('key') in KEYS:
        key = body['key']
        return [('Input.dispatchKeyEvent', dict(type=state, key=key, windowsVirtualKeyCode=KEYS[key]), 0)
                for state in ('keyDown', 'keyUp')]
    raise ValueError('unsupported action')


# ---------- optional H.264 screencast (Lexmount.startScreencast) ----------
STREAM_WINDOW = 6                     # frames in flight before the page must ACK
STREAM_FPS, STREAM_SIZE = 25, (1280, 720)
STREAM_OUTCOMES = {'displayed', 'dropped', 'decode-error'}
MAX_STREAM_PACKET = 8 * 1024 * 1024
KEEPALIVE = 10                        # seconds; an empty packet tells a closed page from a still one


class StreamUnsupported(ValueError):
    """The browser or gateway does not offer H.264; the page stays on screenshots."""


def negotiate(caps, window=STREAM_WINDOW):
    """Pick the flow control both the browser and the gateway announce, or raise StreamUnsupported."""
    peers = [caps, (caps or {}).get('gateway')]
    if not all(isinstance(p, dict) and p.get('version') == 1 and p.get('binary') is True and
               'h264' in (p.get('formats') or []) for p in peers):
        raise StreamUnsupported('H.264 screencast not announced')
    limits = [p.get('maxInFlightFrames') for p in peers]
    if window > 1 and all('credit-window-v1' in (p.get('flowControls') or []) for p in peers) and \
            all(isinstance(n, int) and n >= 1 for n in limits):
        window = min(window, 8, *limits)
        if window > 1:
            return 'credit-window-v1', window
    return 'credit-v1', 1


def frame_header(packet, stream_id):
    """Header of one binary screencast packet: 4-byte big-endian length, JSON, Annex B access unit."""
    if not isinstance(packet, bytes) or not 6 <= len(packet) <= MAX_STREAM_PACKET:
        return None
    size = struct.unpack('>I', packet[:4])[0]
    if not 1 <= size <= 16 * 1024 or 4 + size >= len(packet):
        return None
    try:
        header = json.loads(packet[4:4 + size])
    except ValueError:
        return None
    if not isinstance(header, dict) or header.get('streamId') != stream_id or header.get('type') != 'screencastFrame' or \
            header.get('mimeType') != 'video/h264' or type(header.get('frameId')) is not int:
        return None
    return header


class Viewer:
    """One login window: a frame socket, a separate input socket, and an optional stream socket."""

    def __init__(self, session_id, domains):
        self.session_id, self.domains = session_id, tuple(domains)
        self.lock = threading.Lock()
        self.ws = None
        self.seq = 0
        self.pages = {}
        self.tab = None
        self.attachment = None
        self.closed = False
        self.connect_url = None
        self.tabs_at = 0.0
        self.failing_since = None
        self.input_channel = None
        self.input_lock = threading.Lock()
        self.stream_ws = None
        self.stream_id = self.stream_session = None
        self.stream_lock = threading.Lock()
        self.stream_seq = 0

    def close(self):
        self.closed = True
        self.end_stream()
        with self.input_lock:
            if self.input_channel:
                self.input_channel.close()
        with self.lock:
            self.disconnect()

    def disconnect(self):
        ws, self.ws = self.ws, None
        self.attachment = None
        self.tabs_at = 0.0
        if ws:
            try:
                ws.close()
            except Exception:
                pass

    def endpoint(self):
        if self.closed:
            raise SessionEnded('Login view closed')
        if not self.connect_url:
            self.connect_url = contexts.connect_url(self.session_id)
        return self.connect_url

    def connect(self):
        if self.ws:
            return
        from websockets.sync.client import connect
        try:
            self.ws = connect(self.endpoint(), open_timeout=3, close_timeout=1,
                              ping_interval=10, ping_timeout=15, max_size=5 * 1024 * 1024)
        except Exception:
            self.connect_url = None   # look it up again next time
            raise

    def call(self, method, params=None, session=None):
        self.seq += 1
        request = dict(id=self.seq, method=method, params=params or {})
        if session:
            request['sessionId'] = session
        self.ws.send(json.dumps(request))
        deadline = time.monotonic() + (7 if method == 'Page.captureScreenshot' else 5)
        while True:
            result = json.loads(self.ws.recv(timeout=max(0, deadline - time.monotonic())))
            if result.get('id') == self.seq:
                if 'error' in result:
                    raise RuntimeError('Browser command was not confirmed')
                return result['result']

    def _allowed(self, url):
        parts = urlsplit(url)
        host = parts.hostname or ''
        return parts.scheme == 'https' and any(host == d or host.endswith('.' + d) for d in self.domains)

    def read_tabs(self):
        # Only the platform's own https tabs are shown or accept input.
        self.pages = {t['targetId']: {'id': t['targetId'], 'title': t.get('title', '')[:60] or 'page',
                                      'host': urlsplit(t.get('url', '')).hostname or ''}
                      for t in self.call('Target.getTargets')['targetInfos']
                      if t['type'] == 'page' and self._allowed(t.get('url', ''))}

    def _frame(self, capture=True):
        self.connect()
        if time.monotonic() - self.tabs_at > 2 or not self.pages:
            self.read_tabs()
            self.tabs_at = time.monotonic()
        if self.tab not in self.pages:
            self.tab = next(reversed(self.pages), None)
            self.attachment = None
        if not self.tab:
            raise RuntimeError('No platform tab')
        tabs = [{'id': p['id'], 'title': p['title']} for p in self.pages.values()]
        if not capture:
            return dict(tabs=tabs, tab=self.tab)
        if not self.attachment:
            self.attachment = self.call('Target.attachToTarget', {'targetId': self.tab, 'flatten': True})['sessionId']
        image = self.call('Page.captureScreenshot', {'format': 'jpeg', 'quality': 60, 'fromSurface': True,
                                                       'optimizeForSpeed': True}, self.attachment)['data']
        return dict(image=image, tabs=tabs, tab=self.tab)

    def frame(self, capture=True):
        """{image (base64 JPEG), tabs, tab}; retries once on a transport failure."""
        with self.lock:
            if self.closed:
                raise SessionEnded('Login view closed')
            for attempt in (1, 2):
                try:
                    snapshot = self._frame(capture)
                    self.failing_since = None
                    return snapshot
                except SessionEnded:
                    self.disconnect()
                    raise
                except Exception as exc:
                    # No URLs, page contents or key presses in logs.
                    log.warning('frame failure session=%s error=%s', self.session_id[-8:], type(exc).__name__)
                    self.disconnect()
                    self.connect_url = None
                    if attempt == 2:
                        now = time.monotonic()
                        self.failing_since = self.failing_since or now
                        if now - self.failing_since >= UNRESPONSIVE_AFTER:
                            raise Unresponsive('Browser stopped answering') from None
                        raise

    def action(self, body):
        if self.closed:
            raise SessionEnded('Login view closed')
        tab = body.get('tab')
        if not isinstance(tab, str) or tab not in self.pages:
            raise ValueError('tab unavailable, wait for the picture to update')
        if body.get('type') == 'tab':
            with self.lock:
                if tab != self.tab:
                    if self.ws and self.attachment:
                        try:
                            self.call('Target.detachFromTarget', {'sessionId': self.attachment})
                        except Exception:
                            self.disconnect()
                    self.tab, self.attachment = tab, None
            return
        if tab != self.tab:
            raise ValueError('the picture changed tab, try again')
        # The frame socket can be busy with a multi-second screenshot; input uses its own socket.
        with self.input_lock:
            if self.closed:
                raise SessionEnded('Login view closed')
            if self.input_channel is None:
                self.input_channel = Viewer(self.session_id, self.domains)
                self.input_channel.connect_url = self.connect_url
            self.input_channel.send_input(tab, body)

    def send_input(self, tab, body):
        if not isinstance(body.get('type'), str):
            raise ValueError('unsupported action')
        try:
            self.connect()
            self.read_tabs()
            if tab not in self.pages:
                raise ValueError('the platform page changed, wait for the picture to update')
            if tab != self.tab or not self.attachment:
                if self.attachment:
                    self.call('Target.detachFromTarget', {'sessionId': self.attachment})
                    self.attachment = None
                self.attachment = self.call('Target.attachToTarget', {'targetId': tab, 'flatten': True})['sessionId']
                self.tab = tab
            view = self.call('Page.getLayoutMetrics', session=self.attachment)['cssVisualViewport']
            started, elapsed = time.monotonic(), 0
            for method, params, delay in input_events(body, view['clientWidth'] - 1, view['clientHeight'] - 1):
                elapsed += delay
                wait = elapsed - (time.monotonic() - started)
                if wait > 0:
                    time.sleep(wait)
                self.call(method, params, self.attachment)
        except ValueError:
            raise
        except Exception:
            self.disconnect()
            raise

    # ---------- H.264 ----------
    def stream(self, ready, write):
        """Relay the current tab's H.264 screencast until it ends.

        ready() runs once the browser accepted the stream; write(bytes) forwards one
        length-prefixed packet (an empty packet is a keepalive). The page ACKs each frame via ack().
        """
        from websockets.sync.client import connect

        with self.lock:
            if not self.tab:
                self._frame(capture=False)
            tab = self.tab
        self.end_stream()  # one stream per window
        ws = connect(self.endpoint(), open_timeout=5, close_timeout=1, ping_interval=10, ping_timeout=15,
                     max_size=MAX_STREAM_PACKET + 1024)
        with self.stream_lock:
            self.stream_ws, self.stream_id, self.stream_seq = ws, None, 0
        try:
            session = self._stream_call('Target.attachToTarget', {'targetId': tab, 'flatten': True})['sessionId']
            caps = self._stream_call('Lexmount.getCapabilities', session=session).get('screencast')
            flow, window = negotiate(caps)
            reply = self._stream_call('Lexmount.startScreencast', dict(
                version=1, format='h264', flowControl=flow, maxFramesPerSecond=STREAM_FPS, everyNthFrame=1,
                maxWidth=STREAM_SIZE[0], maxHeight=STREAM_SIZE[1], **({'maxInFlightFrames': window} if window > 1 else {})),
                session=session)
            if reply.get('format') != 'h264' or reply.get('flowControl') != flow or \
                    reply.get('maxInFlightFrames') != window or not isinstance(reply.get('streamId'), str):
                raise ValueError('Screencast reply does not match the request')
            with self.stream_lock:
                self.stream_id, self.stream_session = reply['streamId'], session
            ready()
            quiet = time.monotonic()
            host = (self.pages.get(tab) or {}).get('host')
            # A redirect to another host can move the tab to a new renderer and freeze the
            # screencast; the page keeps polling /tabs, so end on a host change and let it restart.
            while not self.closed and self.stream_ws is ws and self.tab == tab and \
                    (self.pages.get(tab) or {}).get('host') == host:
                try:
                    message = ws.recv(timeout=1)
                except TimeoutError:
                    if time.monotonic() - quiet >= KEEPALIVE:
                        write(struct.pack('>I', 0))
                        quiet = time.monotonic()
                    continue
                if isinstance(message, bytes):
                    if frame_header(message, reply['streamId']) is not None:
                        write(struct.pack('>I', len(message)) + message)
                        quiet = time.monotonic()
                    continue
                event = json.loads(message)
                if event.get('method') == 'Lexmount.screencastStopped' and \
                        (event.get('params') or {}).get('streamId') == reply['streamId']:
                    break
                if 'error' in event and event.get('id'):
                    break  # an ACK was refused; the page restarts the stream
        finally:
            self.end_stream(ws)

    def _stream_call(self, method, params=None, session=None):
        with self.stream_lock:
            ws = self.stream_ws
            self.stream_seq += 1
            seq = self.stream_seq
            request = dict(id=seq, method=method, params=params or {})
            if session:
                request['sessionId'] = session
            ws.send(json.dumps(request))
        deadline = time.monotonic() + 8
        while True:
            message = ws.recv(timeout=max(0, deadline - time.monotonic()))
            if isinstance(message, bytes):
                continue
            result = json.loads(message)
            if result.get('id') == seq:
                if 'error' in result:
                    raise StreamUnsupported(f'{method} was refused') if method == 'Lexmount.getCapabilities' \
                        else RuntimeError(f'{method} was refused')
                return result['result']

    def ack(self, body):
        """Forward the page's ACK for one frame; never waits for the reply."""
        stream_id, frame_id, outcome = body.get('streamId'), body.get('frameId'), body.get('outcome')
        if type(frame_id) is not int or frame_id < 1 or outcome not in STREAM_OUTCOMES:
            raise ValueError('invalid ACK')
        with self.stream_lock:
            if not self.stream_ws or not self.stream_id or stream_id != self.stream_id:
                raise ValueError('stream ended')
            self.stream_seq += 1
            self.stream_ws.send(json.dumps(dict(id=self.stream_seq, method='Lexmount.ackScreencastFrame',
                                                sessionId=self.stream_session,
                                                params=dict(streamId=stream_id, frameId=frame_id, outcome=outcome))))

    def end_stream(self, ws=None):
        with self.stream_lock:
            if ws is not None and ws is not self.stream_ws:
                ws.close()
                return
            ws, stream_id, session = self.stream_ws, self.stream_id, self.stream_session
            self.stream_ws = self.stream_id = None
            if ws and stream_id:
                try:
                    self.stream_seq += 1
                    ws.send(json.dumps(dict(id=self.stream_seq, method='Lexmount.stopScreencast', sessionId=session,
                                            params=dict(streamId=stream_id))))
                except Exception:
                    pass
        if ws:
            ws.close()


# ---------- HTTP relay ----------

class Window:
    """A registered login window: unguessable token -> viewer, owning the session until completed."""

    def __init__(self, viewer, platform=None, context_id=None):
        self.viewer, self.platform, self.context_id = viewer, platform, context_id
        self.result = None
        self.lock = threading.Lock()
        self.expiry = threading.Timer(VIEW_TTL, self.complete)
        self.expiry.daemon = True
        self.expiry.start()

    def complete(self):
        """Check the login (read-only), close the session so the Context saves it, wait for the save."""
        with self.lock:
            if self.result:
                return self.result
            self.expiry.cancel()
            state = 'unknown'
            if self.platform:
                import login_check
                state = login_check.known_login_state(self.platform, self.viewer.session_id)
            self.viewer.close()
            contexts.release(self.viewer.session_id)
            saved = False
            if self.context_id:
                try:
                    contexts.wait_context_available(self.context_id)
                    saved = True
                except contexts.ContextStillLocked:
                    pass
            self.result = {'login': state, 'saved': saved}
            return self.result


WINDOWS = {}
_ROUTE = re.compile(r'/view/([a-f0-9]{32})(?:/(frame|tabs|stream|ack|action|complete|relay\.js)?)?')


def register(viewer, platform=None, context_id=None):
    token = secrets.token_hex(16)
    WINDOWS[token] = Window(viewer, platform, context_id)
    return token


class Handler(BaseHTTPRequestHandler):
    server_version = 'login-relay'

    def log_message(self, fmt, *args):
        pass  # request paths carry the window token

    def send_json(self, code, value):
        self.send_bytes(code, json.dumps(value, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def send_bytes(self, code, data, kind):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        match = _ROUTE.fullmatch(urlsplit(self.path).path)
        window = WINDOWS.get(match[1]) if match else None
        if not window:
            self.send_json(404, {'error': 'window not found'})
            return None, None
        return window, match[2]

    def do_GET(self):
        window, part = self.route()
        if not window:
            return
        if part is None and not urlsplit(self.path).path.endswith('/'):
            # The page loads relay.js relative to its own path.
            self.send_response(301)
            self.send_header('Location', urlsplit(self.path).path + '/')
            self.send_header('Content-Length', '0')
            self.end_headers()
        elif part is None:
            self.send_bytes(200, (ROOT / 'login_relay.html').read_bytes(), 'text/html; charset=utf-8')
        elif part == 'relay.js':
            self.send_bytes(200, (ROOT / 'login_relay.js').read_bytes(), 'text/javascript; charset=utf-8')
        elif window.result:
            self.send_json(410, {'error': 'window closed'})
        elif part in {'frame', 'tabs'}:
            try:
                self.send_json(200, window.viewer.frame(capture=part == 'frame'))
            except SessionEnded:
                self.send_json(410, {'error': 'cloud session ended'})
            except Unresponsive:
                self.send_json(503, {'error': '云浏览器无响应'})
            except Exception:
                self.send_json(503, {'error': 'picture not available yet'})
        elif part == 'stream':
            self.relay_stream(window.viewer)
        else:
            self.send_json(405, {'error': 'method not allowed'})

    def do_POST(self):
        window, part = self.route()
        if not window:
            return
        # Refuse cross-site form posts: JSON only, and same origin when the browser says where it came from.
        origin = self.headers.get('Origin')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json' or \
                origin and origin != f'http://{self.headers.get("Host")}':
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(min(length, 64 * 1024)) or b'{}')
            if not isinstance(body, dict):
                raise ValueError('invalid body')
        except ValueError:
            self.send_json(400, {'error': 'invalid body'})
            return
        if part == 'complete':
            self.send_json(200, window.complete())
            return
        if window.result:
            self.send_json(410, {'error': 'window closed'})
            return
        try:
            if part == 'action':
                window.viewer.action(body)
            elif part == 'ack':
                window.viewer.ack(body)
            else:
                self.send_json(405, {'error': 'method not allowed'})
                return
            self.send_json(200, {})
        except SessionEnded:
            self.send_json(410, {'error': 'cloud session ended'})
        except ValueError as exc:
            self.send_json(409, {'error': str(exc)})
        except Exception:
            self.send_json(503, {'error': '操作未确认'})

    def relay_stream(self, viewer):
        started = []

        def ready():
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Cache-Control', 'no-store, no-transform')
            self.send_header('X-Accel-Buffering', 'no')   # behind nginx, unbuffered frames
            self.send_header('Connection', 'close')
            self.end_headers()
            started.append(True)

        def write(chunk):
            self.wfile.write(chunk)
            self.wfile.flush()

        self.close_connection = True
        try:
            viewer.stream(ready, write)
        except StreamUnsupported:
            if not started:
                self.send_json(501, {'error': 'H.264 not available'})
        except SessionEnded:
            if not started:
                self.send_json(410, {'error': 'cloud session ended'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            if not started:
                self.send_json(503, {'error': 'stream unavailable'})


def serve(host='127.0.0.1', port=8765):
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main():
    import platforms
    parser = argparse.ArgumentParser(description='Relay a cloud browser login window to a local web page.')
    parser.add_argument('--platform', help='platform key in platforms.json')
    parser.add_argument('--context', help='Context ID of this customer and platform')
    parser.add_argument('--demo-url', help='open this https URL in a session without a Context (smoke test)')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    if args.demo_url:
        parts = urlsplit(args.demo_url)
        if parts.scheme != 'https' or not parts.hostname:
            parser.error('--demo-url must be an https URL')
        with contexts.sdk() as client:
            session = client.sessions.create(browser_mode='normal', recording={'persistent': False},
                                             poll_interval_sec=0.5, poll_timeout_sec=30)
        try:
            _open(session.connect_url, args.demo_url)
        except Exception:
            contexts.release(session.id)
            raise
        token = register(Viewer(session.id, (parts.hostname,)))
    elif args.platform and args.context:
        entry = platforms.get(args.platform)
        session = contexts.open_login_session(args.context)
        try:
            contexts.open_login_page(args.platform, session)
        except Exception:
            contexts.release(session.id)
            raise
        token = register(Viewer(session.id, (entry['domain'], *entry.get('extra_domains', ()))), args.platform, args.context)
    else:
        parser.error('give --platform and --context, or --demo-url')
    server = serve(args.host, args.port)
    print(f'Login window: http://{args.host}:{args.port}/view/{token}/', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for window in WINDOWS.values():
            window.complete()
        server.server_close()


def _open(endpoint, url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(endpoint, timeout=10000)
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(url, wait_until='domcontentloaded', timeout=15000)


if __name__ == '__main__':
    main()
