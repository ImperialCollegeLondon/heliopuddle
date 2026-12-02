"""UI login throttling (AUTH-16, AUTH-06)."""

from __future__ import annotations

import pytest

from heliopuddle.client import (
    AuthenticationError,
)
from heliopuddle.settings import Settings
from tests.unit._ui_auth_helpers import SECRET, AuthFactory, login, ui

pytestmark = pytest.mark.req("AUTH-16")


@pytest.mark.req("AUTH-18")
def test_ui_login_is_not_limited_per_client_address() -> None:
    # Everyone behind one proxy or NAT shares an address: failures for other
    # usernames must not lock anyone else out.
    browser = ui(AuthFactory())
    for i in range(150):
        assert login(browser, username=f"user{i}", password="not-the-password-1").status_code == 401
    assert login(browser).status_code == 303


@pytest.mark.req("AUTH-18")
def test_ui_login_refuses_a_blocked_username_without_asking_the_api() -> None:
    from heliopuddle.server.auth.throttle import get_throttle

    factory = AuthFactory()
    browser = ui(factory)
    throttle = get_throttle(Settings(**{"auth_mode": "local", "auth_secret_key": SECRET}))
    for _ in range(throttle.max_failures):
        throttle.record_failure("Ann")  # counted by the API in this process
    made = len(factory.made)
    blocked = login(browser)  # the right password is refused too
    assert blocked.status_code == 429
    assert "Too many failed logins" in blocked.text
    assert "set-cookie" not in blocked.headers
    assert int(blocked.headers["retry-after"]) > 0
    assert len(factory.made) == made
    assert login(browser, username="bob", password="x").status_code == 401


@pytest.mark.req("AUTH-18")
def test_ui_login_shows_the_apis_throttle_as_a_friendly_error() -> None:
    factory = AuthFactory(login_error=AuthenticationError(429, "too many failed logins"))
    response = login(ui(factory))
    assert response.status_code == 429
    assert "Too many failed logins" in response.text
