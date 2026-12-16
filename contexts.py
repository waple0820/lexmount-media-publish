"""Contexts and login sessions: one Context per (customer, platform).

Step 1 and the open/close half of step 2 of the integration guide. Reads
LEXMOUNT_API_KEY, LEXMOUNT_PROJECT_ID and LEXMOUNT_BASE_URL from the environment.
"""
from contextlib import contextmanager
import os
import re
import time

DEFAULT_BASE_URL = 'https://api-beijing.lexmount.cn'
_LABEL = re.compile(r'[A-Za-z0-9._:-]{1,64}')
# Session states after which the browser is gone for good.
TERMINAL = {'closed', 'expired', 'deleted', 'terminated', 'create_failed'}


@contextmanager
def sdk():
    from lexmount import Lexmount
    client = Lexmount(api_key=os.environ.get('LEXMOUNT_API_KEY') or None,
                      project_id=os.environ.get('LEXMOUNT_PROJECT_ID') or None,
                      base_url=os.environ.get('LEXMOUNT_BASE_URL') or DEFAULT_BASE_URL, timeout=12)
    try:
        yield client
    finally:
        client.close()


def create_context(customer, platform):
    """New Context tagged with the owning customer and platform; returns its ID.

    Store the ID on your side keyed by (customer, platform); the SDK does not look it up for you.
    """
    import platforms
    platforms.get(platform)
    if not isinstance(customer, str) or not _LABEL.fullmatch(customer):
        raise ValueError('customer must match [A-Za-z0-9._:-]{1,64}')
    with sdk() as client:
        return client.contexts.create(metadata={'customer': customer, 'platform': platform}).id


class AllocationCleanupRequired(RuntimeError):
    """The session was created but could not be deleted after a failure; delete it later."""

    def __init__(self, session_id):
        super().__init__('Session cleanup pending')
        self.session_id = session_id


def open_login_session(context_id):
    """Read-write session on the Context. Close it with release() once the user has signed in.

    If creation fails after the platform has already assigned an ID, delete that session so it
    does not hold the Context's write lock until it times out.
    """
    from lexmount.exceptions import SessionNotFoundError

    with sdk() as client:
        sessions = client.sessions
        original_get = sessions.get
        allocated_id = None

        def remember(session_id, *args, **kwargs):
            nonlocal allocated_id
            # The SDK calls get after the POST has returned the new ID but
            # before it returns the active SessionInfo to our caller.
            allocated_id = session_id
            return original_get(session_id, *args, **kwargs)

        sessions.get = remember
        try:
            return sessions.create(browser_mode='normal',
                                   context={'id': context_id, 'mode': 'read_write'},
                                   recording={'persistent': False},
                                   poll_interval_sec=0.5, poll_timeout_sec=30)
        except Exception:
            if allocated_id:
                try:
                    sessions.delete(session_id=allocated_id)
                except SessionNotFoundError:
                    pass
                except Exception:
                    raise AllocationCleanupRequired(allocated_id) from None
            raise
        finally:
            sessions.get = original_get


def connect_url(session_id):
    """CDP WebSocket URL of a live session. Keep it on the server; never send it to a browser."""
    from lexmount.exceptions import SessionNotFoundError
    with sdk() as client:
        try:
            session = client.sessions.get(session_id)
        except SessionNotFoundError:
            raise SessionEnded('Session not found') from None
    if session.status in TERMINAL:
        raise SessionEnded('Session reached a terminal state')
    return session.connect_url


class SessionEnded(RuntimeError):
    """The platform says the session no longer exists."""


def open_login_page(platform, session):
    """Navigate the session's tab to the platform's login entry (follows the platform's redirects)."""
    from urllib.parse import urlsplit
    from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright
    import platforms
    login = platforms.get(platform)['login']
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(session.connect_url, timeout=10000)
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        # A third-party script can delay DOMContentLoaded even after the
        # visible sign-in form appears; wait for the document and visible content.
        try:
            response = page.goto(login['entry_url'], wait_until='commit', timeout=15000)
        except PlaywrightTimeout as exc:
            raise RuntimeError('Platform navigation timed out') from exc
        if not response or response.status >= 400:
            raise RuntimeError(f'Login page not loaded (HTTP {response.status if response else "none"})')
        page.wait_for_function('''() => document.body && !!document.body.innerText.trim() &&
            document.querySelector('a, button, input, img, canvas, [role=button]')''', timeout=10000)
        for redirect in login.get('redirects', []):
            if urlsplit(page.url).path.startswith(redirect['path_prefix']):
                page.goto(redirect['url'], wait_until='domcontentloaded', timeout=12000)
                if redirect.get('wait_selector'):
                    page.wait_for_selector(redirect['wait_selector'], timeout=6000)
                break
        if not platforms.on_platform(platform, page.url):
            raise RuntimeError('Platform page unavailable')
    # Closing the Playwright connection does not close the session.


def release(session_id):
    """Close the session. A read-write session saves the login state into its Context on close."""
    from lexmount.exceptions import SessionNotFoundError
    with sdk() as client:
        try:
            client.sessions.delete(session_id=session_id)
        except SessionNotFoundError:
            pass


class ContextStillLocked(RuntimeError):
    """The previous session has not released the Context's write lock yet."""


def wait_context_available(context_id, timeout=40):
    """Block until the Context is unlocked (the saved login is committed) or raise ContextStillLocked."""
    deadline = time.monotonic() + timeout
    with sdk() as client:
        while True:
            if client.contexts.get(context_id).status == 'available':
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ContextStillLocked('Context was not released in time')
            time.sleep(min(1, remaining))


def delete_context(context_id):
    """Delete a Context (e.g. the customer unbinds the account). Never force-unlocks it."""
    from lexmount.exceptions import ContextNotFoundError
    with sdk() as client:
        try:
            client.contexts.delete(context_id)
            return
        except ContextNotFoundError:
            return
        except Exception:
            # The delete may have taken effect and lost its response: confirm with a read.
            pass
        try:
            client.contexts.get(context_id)
        except ContextNotFoundError:
            return
        raise RuntimeError('Context deletion not confirmed; retry later')
