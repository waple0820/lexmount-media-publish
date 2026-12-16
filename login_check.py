"""Step 3: decide whether the open session is signed in, from the platform's declarative rules.

Read-only: it attaches to the tabs that are already open, never clicks, navigates or reads cookies.
Returns 'logged_in' when any rule matches, otherwise 'unknown' (never 'logged_out': a missing
element can also mean a slow page). Platforms without rules always return 'unknown' unless the
caller passes its own `vision` callback.
"""
from urllib.parse import urlsplit

import platforms

# Fixed evaluator for one rule. Rules are data; this code never changes per platform.
RULE_CHECK = r"""rule => {
  const shown = e => {
    const s = getComputedStyle(e), r = e.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0' && r.width > 0 && r.height > 0;
  };
  const ok = [...document.querySelectorAll(rule.selector)].some(e => {
    if (!shown(e)) return false;
    const r = e.getBoundingClientRect();
    if (rule.min_size && (r.width < rule.min_size || r.height < rule.min_size)) return false;
    if (rule.max_bottom != null && (r.top < 0 || r.bottom > rule.max_bottom)) return false;
    if (rule.image_loaded) {
      const img = e.matches('img') ? e : e.querySelector('img');
      if (!img || !img.complete || !img.naturalWidth) return false;
    }
    if (rule.href_pattern) {
      const a = e.closest('a[href]');
      if (!a) return false;
      const url = new URL(a.href, location.href);
      if (url.origin !== location.origin || !new RegExp(rule.href_pattern).test(url.pathname)) return false;
    }
    return true;
  });
  if (!ok) return false;
  const text = document.body ? document.body.innerText : '';
  if ((rule.page_text_any || []).length && !rule.page_text_any.some(t => text.includes(t))) return false;
  for (const word of rule.absent_text || []) {
    if ([...document.querySelectorAll('body *')].some(e => e.innerText && e.innerText.trim() === word && shown(e))) return false;
  }
  return true;
}"""


def rule_matches(page, rule):
    """True when one rule holds on this Playwright page."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    if rule.get('wait_ms'):
        try:
            page.locator(rule['selector']).first.wait_for(state='visible', timeout=rule['wait_ms'])
        except PlaywrightTimeout:
            return False
    return bool(page.evaluate(RULE_CHECK, rule))


def check_pages(platform, pages, rules=None):
    """Apply the rules to already-open pages (anything with .url, .evaluate and .locator)."""
    rules = platforms.get(platform)['login']['signed_in'] if rules is None else rules
    for page in pages:
        if not platforms.on_platform(platform, page.url):
            continue
        hostname = urlsplit(page.url).hostname or ''
        for rule in rules:
            if rule.get('hosts') and hostname not in rule['hosts']:
                continue
            try:
                if rule_matches(page, rule):
                    return 'logged_in'
            except Exception:
                continue
    return 'unknown'


def _masked_screenshot(page):
    # Mask form fields and QR codes before an image leaves the session.
    mask = page.locator('input, textarea, canvas, img[src*="qrcode" i], img[src*="qr-code" i]')
    return page.screenshot(type='jpeg', quality=62, scale='css', timeout=8500, mask=[mask])


def known_login_state(platform, session_id, *, vision=None):
    """'logged_in' or 'unknown' for the platform tab in this session.

    vision: optional callable(platform, jpeg_bytes, evidence_text) -> bool, implemented and
    configured by the caller (e.g. its own vision model). Off by default; only consulted
    when no rule matched.
    """
    from playwright.sync_api import sync_playwright
    import contexts
    entry = platforms.get(platform)
    try:
        endpoint = contexts.connect_url(session_id)
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(endpoint, timeout=6500)
            pages = [p for c in browser.contexts for p in c.pages if not p.is_closed()]
            if check_pages(platform, pages, entry['login']['signed_in']) == 'logged_in':
                return 'logged_in'
            if vision:
                tabs = [p for p in pages if platforms.on_platform(platform, p.url)]
                if tabs and vision(platform, _masked_screenshot(tabs[-1]), entry['login']['evidence']) is True:
                    return 'logged_in'
    except Exception:
        pass
    return 'unknown'
