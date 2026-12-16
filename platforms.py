"""Load and validate platforms.json: login entry, signed-in rules, publish page and guide per platform.

The rules are data. login_check.py and publish.py execute them with fixed code, so a rule
change never needs a code change. Every URL and host must stay inside the platform's domain.
"""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

PATH = Path(__file__).with_name('platforms.json')
RULE_KEYS = {'selector', 'hosts', 'wait_ms', 'image_loaded', 'min_size', 'max_bottom', 'href_pattern',
             'page_text_any', 'absent_text', 'note'}


class PlatformError(ValueError):
    pass


def _domains(entry):
    return (entry['domain'], *entry.get('extra_domains', ()))


def _host_ok(host, domains):
    return isinstance(host, str) and any(host == d or host.endswith('.' + d) for d in domains)


def _https_within(url, domain, *, allow_empty=False):
    if url == '' and allow_empty:
        return
    if not isinstance(url, str) or re.search(r'[\s\x00-\x1f\x7f\\]', url):
        raise PlatformError(f'invalid URL: {url!r}')
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.username or parts.password or not _host_ok(parts.hostname or '', (domain,)):
        raise PlatformError(f'URL must be https under {domain}: {url}')


def validate_rule(rule, domains):
    if not isinstance(rule, dict) or set(rule) - RULE_KEYS or not isinstance(rule.get('selector'), str) \
            or not rule['selector'].strip() or '\n' in rule['selector']:
        raise PlatformError('invalid signed-in rule')
    for host in rule.get('hosts', []):
        if not _host_ok(host, domains):
            raise PlatformError(f'rule host outside platform: {host!r}')
    for key, top in (('wait_ms', 8000), ('min_size', 400), ('max_bottom', 3000)):
        if key in rule and (type(rule[key]) is not int or not 0 <= rule[key] <= top):
            raise PlatformError(f'{key} must be an integer in 0..{top}')
    if 'image_loaded' in rule and type(rule['image_loaded']) is not bool:
        raise PlatformError('image_loaded must be a boolean')
    if 'href_pattern' in rule:
        re.compile(rule['href_pattern'])
    for key in ('page_text_any', 'absent_text'):
        values = rule.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v for v in values):
            raise PlatformError(f'{key} must be a list of strings')


def validate(platform, entry):
    domain = entry.get('domain')
    if not isinstance(domain, str) or not re.fullmatch(r'[a-z0-9.-]+', domain):
        raise PlatformError(f'{platform}: invalid domain')
    domains = _domains(entry)
    login, publish = entry['login'], entry['publish']
    _https_within(login['entry_url'], domain)
    for redirect in login.get('redirects', []):
        _https_within(redirect['url'], domain)
    if not isinstance(login['signed_in'], list):
        raise PlatformError(f'{platform}: signed_in must be a list')
    for rule in login['signed_in']:
        validate_rule(rule, domains)
    _https_within(publish['start_url'], domain)
    _https_within(publish.get('start_url_with_images', ''), domain, allow_empty=True)
    _https_within(publish['works_url'], domain)
    link = publish['post_link']
    for host in link['hosts']:
        if not _host_ok(host, domains):
            raise PlatformError(f'{platform}: post link host outside platform: {host!r}')
    if link['path']:
        re.compile(link['path'])
    if not isinstance(publish['guide'], str) or not publish['guide'].strip():
        raise PlatformError(f'{platform}: empty publish guide')
    return entry


def load(path=PATH):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    return {platform: validate(platform, entry) for platform, entry in data.items()}


_cache = None


def all_platforms():
    global _cache
    if _cache is None:
        _cache = load()
    return _cache


def get(platform):
    try:
        return all_platforms()[platform]
    except (KeyError, TypeError):
        raise PlatformError(f'unknown platform: {platform!r}') from None


def on_platform(platform, url):
    """True when url is an https page on the platform's domain (or one of its sibling domains)."""
    parts = urlsplit(url or '')
    return parts.scheme == 'https' and _host_ok(parts.hostname or '', _domains(get(platform)))
