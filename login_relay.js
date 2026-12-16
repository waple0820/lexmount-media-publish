'use strict';
// Login window front end. Talks only to the relay under this page's path; it never sees the CDP URL.
const $ = id => document.getElementById(id);
const frame = $('frame'), canvas = $('canvas'), paint = canvas.getContext('2d', {alpha: false});
const base = location.pathname.replace(/\/$/, '');
let tab, ended = false, finishing = false, wait = 650, tabList = '', generation = 0;
let lastFrame = 0, timer, inFlight = false, redraw = false, failedInput = false, sending = false;
const queue = [];
function status(message) { if ($('status').textContent !== message) $('status').textContent = message; }
function inputStatus(message) { $('input-status').hidden = !message; $('input-status').textContent = message; }
function stop(message) {
  ended = true; queue.length = 0; clearTimeout(timer); if (live) endStream(live);
  frame.hidden = true; canvas.hidden = true; $('tabs').replaceChildren(); $('finish').disabled = true; status(message);
}
function refresh(delay = 0) {
  if (ended || finishing) return;
  clearTimeout(timer);
  if (inFlight) { redraw = true; return; }
  timer = setTimeout(draw, delay);
}
function showTabs(data) {
  tab = data.tab;
  const key = JSON.stringify([data.tabs, tab]);
  if (key === tabList) return;
  tabList = key;
  $('tabs').replaceChildren(...data.tabs.map(t => {
    const button = document.createElement('button'); button.type = 'button';
    button.textContent = t.title; button.setAttribute('aria-pressed', String(t.id === tab));
    button.onclick = () => enqueue({type: 'tab', tab: t.id}); return button;
  }));
}
// Screenshot polling is the baseline. While the H.264 picture is live, only the tab list is polled.
async function draw() {
  if (ended || finishing || inFlight) return;
  if (document.hidden) { refresh(800); return; }
  const started = generation, streaming = live?.shown ? live : null;
  inFlight = true;
  try {
    const reply = await fetch(`${base}/${streaming ? 'tabs' : 'frame'}`, {cache: 'no-store', signal: AbortSignal.timeout(30000)});
    if (reply.status === 410) { stop('云浏览器会话已结束。'); return; }
    if (!reply.ok) throw Error((await reply.json().catch(() => ({}))).error || '');
    const data = await reply.json();
    if (ended || finishing || generation !== started) return;
    if (streaming) {
      showTabs(data);
      if (data.tab !== streaming.tab) endStream(streaming);
      wait = 1500;
    } else {
      const next = `data:image/jpeg;base64,${data.image}`;
      if (frame.src !== next) { const preload = new Image(); preload.src = next; await preload.decode(); frame.src = next; }
      if (!live?.shown) { canvas.hidden = true; frame.hidden = false; lastFrame = Date.now(); }
      showTabs(data);
      wait = 650; status(live?.shown ? '已连接 · 实时画面' : '已连接');
      startStream();
    }
    if (failedInput) { failedInput = false; inputStatus('画面已更新，请确认上次操作是否生效。'); }
  } catch (err) {
    status(err?.message === '云浏览器无响应' ? err.message : '画面暂未恢复，正在重试…');
    wait = Math.min(wait * 2, 2600);
  } finally {
    inFlight = false;
    const delay = redraw ? 0 : wait; redraw = false; refresh(delay);
  }
}
// One action at a time; a failed action is never resent automatically.
function enqueue(body) {
  if (ended || finishing || !tab) return;
  if (failedInput) { inputStatus('请等画面更新后再操作。'); return; }
  if (['click', 'scroll', 'drag'].includes(body.type) && Date.now() - lastFrame > 12000) {
    inputStatus('画面过旧，暂不发送坐标，请等画面更新。'); return;
  }
  if (queue.some(x => x.type === 'tab') || queue.length >= 16) {
    if (body.type !== 'scroll') inputStatus('正在处理上一项操作，请稍候。');
    return;
  }
  const tail = queue.at(-1);
  if (body.type === 'scroll' && tail?.type === 'scroll' && tail.tab === body.tab) {
    tail.dy = Math.max(-900, Math.min(900, tail.dy + body.dy));
  } else if (body.type === 'text' && tail?.type === 'text' && tail.tab === body.tab && tail.value.length + body.value.length <= 64) {
    tail.value += body.value;
  } else queue.push(body);
  sendNext();
}
async function sendNext() {
  if (sending || !queue.length || ended || finishing) return;
  sending = true; inputStatus('');
  const body = queue.shift();
  try {
    const res = await fetch(`${base}/action`, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body), signal: AbortSignal.timeout(22000)});
    if (res.status === 410) { stop('云浏览器会话已结束。'); return; }
    if (!res.ok) throw Error((await res.json().catch(() => ({}))).error || '操作未确认');
    if (body.type === 'tab') {
      generation++; tab = undefined; lastFrame = 0; frame.hidden = true; queue.length = 0;
      if (live) endStream(live, true);
    }
  } catch (error) {
    failedInput = true; queue.length = 0;
    inputStatus(`${error.name === 'TypeError' || error.name === 'TimeoutError' ? '操作结果未确认' : error.message}。未自动重发。`);
  } finally {
    sending = false; refresh(80);
    if (queue.length) sendNext();
  }
}
function point(event) {
  const r = event.currentTarget.getBoundingClientRect();
  return {x: (event.clientX - r.left) / r.width, y: (event.clientY - r.top) / r.height, tab};
}
// A short press is a click; a longer move is replayed in the cloud browser with the same path and timing.
let drag = null;
function endDrag(e, cancelled) {
  if (!drag) return;
  const d = drag; drag = null;
  if (cancelled || d.tab !== tab) { inputStatus(''); return; }
  if (!d.moved) { enqueue({type: 'click', x: d.points[0].x, y: d.points[0].y, tab}); return; }
  const p = point(e), t = Math.min(10000, Math.max(d.points.at(-1).t + 1, Math.round(performance.now() - d.start)));
  d.points.push({x: Math.min(1, Math.max(0, p.x)), y: Math.min(1, Math.max(0, p.y)), t});
  enqueue({type: 'drag', points: d.points, tab});
}
for (const surface of [frame, canvas]) {
  surface.addEventListener('dragstart', e => e.preventDefault());
  surface.addEventListener('pointerdown', e => {
    if (e.button !== 0 || !tab) return;
    e.preventDefault(); surface.focus(); surface.setPointerCapture(e.pointerId);
    const p = point(e);
    drag = {start: performance.now(), sx: e.clientX, sy: e.clientY, moved: false, points: [{x: p.x, y: p.y, t: 0}], tab};
  });
  surface.addEventListener('pointermove', e => {
    if (!drag) return;
    if (!drag.moved && Math.hypot(e.clientX - drag.sx, e.clientY - drag.sy) < 6) return;
    if (!drag.moved) { drag.moved = true; inputStatus('松开后会按你的拖动轨迹在云浏览器里重放。'); }
    const t = Math.round(performance.now() - drag.start), last = drag.points.at(-1);
    if (t - last.t < 12 || drag.points.length >= 239 || t > 10000) return;
    const p = point(e);
    drag.points.push({x: Math.min(1, Math.max(0, p.x)), y: Math.min(1, Math.max(0, p.y)), t});
  });
  surface.addEventListener('pointerup', e => endDrag(e, false));
  surface.addEventListener('pointercancel', e => endDrag(e, true));
  surface.addEventListener('wheel', e => { if (!tab) return; e.preventDefault(); enqueue({type: 'scroll', ...point(e), dy: e.deltaY}); }, {passive: false});
  surface.addEventListener('keydown', e => {
    if (e.metaKey || e.ctrlKey || e.altKey || e.isComposing) return;
    if (['Enter', 'Tab', 'Backspace', 'Escape'].includes(e.key) && !e.shiftKey) { e.preventDefault(); enqueue({type: 'key', key: e.key, tab}); }
    else if (e.key.length === 1) { e.preventDefault(); enqueue({type: 'text', value: e.key, tab}); }
  });
  surface.addEventListener('paste', e => {
    const value = e.clipboardData?.getData('text/plain');
    if (!value || value.length > 64) return;
    e.preventDefault(); enqueue({type: 'text', value, tab});
  });
}
$('finish').onclick = async () => {
  if (ended || finishing) return;
  if (sending) { inputStatus('正在处理上一项操作，请稍后再点登录完成。'); return; }
  finishing = true; $('finish').disabled = true; status('正在确认登录并保存…');
  try {
    const res = await fetch(`${base}/complete`, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
      signal: AbortSignal.timeout(60000)});
    if (!res.ok) throw Error();
    const result = await res.json();
    stop(result.login === 'logged_in' ? (result.saved ? '已登录，登录态已保存。' : '已登录，登录态仍在保存，稍后可复查。')
      : '窗口已关闭；未能确认登录，请稍后复查登录状态。');
  } catch {
    finishing = false; $('finish').disabled = false;
    inputStatus('结果未确认，请稍后复查登录状态。'); refresh();
  }
};
// ---------- optional H.264 picture (needs WebCodecs: VideoDecoder, and a secure context) ----------
// Packets: 4-byte length, then the browser's packet (4-byte header length, JSON header, Annex B access unit).
// Each frame is ACKed once drawn. Without WebCodecs, or if the relay answers 501, screenshots stay.
const canStream = Boolean(globalThis.VideoDecoder && globalThis.EncodedVideoChunk && globalThis.isSecureContext);
const utf8 = new TextDecoder('utf-8', {fatal: true});
let live = null, streamFailures = 0, streamAfter = 0, unsupported = false;
class Unsupported extends Error {}
async function startStream() {
  if (!canStream || unsupported || live || ended || finishing || !tab || Date.now() < streamAfter) return;
  const s = live = {tab, ctrl: new AbortController(), id: null, decoder: null, config: null, decoding: new Map(), lastId: 0, lastTs: -1, shown: false};
  try {
    const res = await fetch(`${base}/stream`, {cache: 'no-store', signal: s.ctrl.signal});
    if (res.status === 410) { stop('云浏览器会话已结束。'); return; }
    if (res.status === 501) throw new Unsupported();
    if (!res.ok || !res.body) throw Error('stream refused');
    const reader = res.body.getReader();
    let buf = new Uint8Array(0);
    while (live === s) {
      const {value, done} = await reader.read();
      if (done) break;
      const joined = new Uint8Array(buf.length + value.length); joined.set(buf); joined.set(value, buf.length); buf = joined;
      while (buf.length >= 4 && live === s) {
        const size = new DataView(buf.buffer, buf.byteOffset, 4).getUint32(0);
        if (size > 8 * 1024 * 1024) throw Error('packet too large');
        if (buf.length < 4 + size) break;
        const packet = buf.subarray(4, 4 + size);
        buf = buf.slice(4 + size);
        if (size) await receive(s, packet);  // in order: frames may reference earlier ones
      }
    }
  } catch (err) { if (err instanceof Unsupported) unsupported = true; }
  endStream(s);
}
async function receive(s, packet) {
  const view = new DataView(packet.buffer, packet.byteOffset, packet.byteLength), size = view.getUint32(0);
  const h = JSON.parse(utf8.decode(packet.subarray(4, 4 + size))), bytes = packet.subarray(4 + size);
  s.id ??= h.streamId;
  const {frameId, timestampUs, keyFrame, codec, codedWidth, codedHeight} = h;
  if (h.streamId !== s.id || h.version !== 1 || h.mimeType !== 'video/h264' || !Number.isSafeInteger(frameId) || frameId <= s.lastId ||
      !Number.isSafeInteger(timestampUs) || timestampUs <= s.lastTs || typeof keyFrame !== 'boolean' || !/^avc1\.[0-9a-f]{6}$/i.test(codec) ||
      ![codedWidth, codedHeight].every(n => Number.isInteger(n) && n >= 16 && n <= 2048 && n % 2 === 0)) throw Error('bad frame header');
  s.lastId = frameId; s.lastTs = timestampUs;
  if (s.config && (codec !== s.config.codec || codedWidth !== s.config.codedWidth || codedHeight !== s.config.codedHeight)) resetDecoder(s, 'dropped');
  if (!s.decoder && !keyFrame) { ack(s, frameId, 'dropped'); return; }
  if (!s.decoder) {
    const {supported} = await VideoDecoder.isConfigSupported({codec, codedWidth, codedHeight, optimizeForLatency: true}).catch(() => ({supported: false}));
    if (live !== s) return;
    if (!supported) throw new Unsupported();
  }
  s.decoding.set(timestampUs, frameId);
  try {
    if (!s.decoder) createDecoder(s, {codec, codedWidth, codedHeight});
    s.decoder.decode(new EncodedVideoChunk({type: keyFrame ? 'key' : 'delta', timestamp: timestampUs, data: bytes}));
  } catch { resetDecoder(s, 'decode-error'); }
}
function createDecoder(s, config) {
  const decoder = new VideoDecoder({
    output(picture) {
      try {
        if (s.decoder !== decoder || live !== s) return;
        const frameId = s.decoding.get(picture.timestamp);
        if (frameId === undefined) return;
        if (canvas.width !== picture.displayWidth) canvas.width = picture.displayWidth;
        if (canvas.height !== picture.displayHeight) canvas.height = picture.displayHeight;
        paint.drawImage(picture, 0, 0);
        s.decoding.delete(picture.timestamp);
        ack(s, frameId, 'displayed');
        lastFrame = Date.now();
        if (!s.shown && s.tab === tab) { s.shown = true; streamFailures = 0; canvas.hidden = false; frame.hidden = true; status('已连接 · 实时画面'); }
      } catch { if (s.decoder === decoder) resetDecoder(s, 'decode-error'); }
      finally { picture.close(); }
    },
    error() { if (s.decoder === decoder && live === s) resetDecoder(s, 'decode-error'); },
  });
  decoder.configure({...config, optimizeForLatency: true});  // Annex B: SPS/PPS travel in band
  s.decoder = decoder; s.config = config;
}
function resetDecoder(s, outcome) {
  const old = s.decoder; s.decoder = s.config = null;
  if (old && old.state !== 'closed') old.close();
  for (const frameId of s.decoding.values()) ack(s, frameId, outcome);
  s.decoding.clear();
}
function ack(s, frameId, outcome) {
  if (live !== s) return;
  fetch(`${base}/ack`, {method: 'POST', headers: {'Content-Type': 'application/json'}, keepalive: true,
    body: JSON.stringify({streamId: s.id, frameId, outcome}), signal: AbortSignal.timeout(5000)})
    .then(res => { if (!res.ok && live === s) endStream(s); }, () => { if (live === s) endStream(s); });
}
function endStream(s, switching = false) {
  if (live !== s) return;
  live = null; s.ctrl.abort();
  const old = s.decoder; s.decoder = null; s.decoding.clear();
  if (old && old.state !== 'closed') old.close();
  // A stream that showed pictures reconnects soon; one that never did backs off toward screenshots only.
  if (s.shown) streamAfter = Date.now() + (switching ? 0 : 500);
  else streamAfter = Date.now() + Math.min(60000, 3000 * 2 ** streamFailures++);
  if (switching) canvas.hidden = true;
  if (!ended && !finishing) { status('已连接'); refresh(0); }
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
refresh();
