"""Tests for the GL.iNet Comet API client (login, auth retry, errors)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp
import pytest

from custom_components.glinet_comet.api import (
    CometApiClient,
    CometApiError,
    CometAuthError,
    CometConnectionError,
    CometUnsupportedError,
    CometRateLimitError,
)


class _FakeResp:
    """Fake aiohttp response usable as an async context manager."""

    def __init__(self, status: int, payload=None, *, is_json: bool = True):
        self.status = status
        self._payload = payload
        self._is_json = is_json
        self.headers: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        if not self._is_json:
            raise ValueError("not JSON")
        return self._payload

    async def text(self):
        if self._is_json:
            return json.dumps(self._payload)
        return self._payload

    async def read(self):
        if isinstance(self._payload, bytes):
            return self._payload
        if self._is_json:
            return json.dumps(self._payload).encode()
        return str(self._payload).encode()


def _ok(result: dict) -> _FakeResp:
    return _FakeResp(200, {"ok": True, "result": result})


def _login_ok(token: str = "TOK1") -> _FakeResp:
    return _ok({"token": token})


class _FakeSession:
    """Records every request/ws_connect call and returns scripted responses."""

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.requests: list[tuple[str, str, dict]] = []
        self._ws_responses: list = []
        self.ws_calls: list[tuple[str, dict]] = []

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def queue_ws(self, item) -> None:
        self._ws_responses.append(item)

    async def ws_connect(self, url, **kwargs):
        self.ws_calls.append((url, kwargs))
        item = self._ws_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _client(session, **kwargs) -> CometApiClient:
    kwargs.setdefault("verify_ssl", False)
    return CometApiClient(session, "10.0.0.5", "admin", "hunter2", **kwargs)


# --- Login form / TOTP ---


@pytest.mark.asyncio
async def test_login_appends_fresh_totp_code(monkeypatch):
    monkeypatch.setattr("pyotp.TOTP.now", lambda self: "123456")
    session = _FakeSession([_login_ok()])
    client = _client(session, totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")

    await client.async_login()

    method, url, kwargs = session.requests[0]
    assert method == "POST"
    assert url == "https://10.0.0.5/api/auth/login"
    assert kwargs["data"] == {"user": "admin", "passwd": "hunter2123456", "expire": "0"}


@pytest.mark.asyncio
async def test_login_disables_redirects():
    # A 307/308 redirect would silently re-send the login form (with
    # credentials) elsewhere -- an extra attempt against the device's
    # 10-failure lockout counter for no reason.
    session = _FakeSession([_login_ok()])
    client = _client(session)

    await client.async_login()

    _, _, kwargs = session.requests[0]
    assert kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_logout_disables_redirects():
    session = _FakeSession([_login_ok("TOK"), _ok({})])
    client = _client(session)
    await client.async_login()

    await client.async_logout()

    _, _, kwargs = session.requests[-1]
    assert kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_login_without_totp_secret_sends_plain_password():
    session = _FakeSession([_login_ok()])
    client = _client(session, totp_secret="")

    await client.async_login()

    _, _, kwargs = session.requests[0]
    assert kwargs["data"]["passwd"] == "hunter2"


@pytest.mark.asyncio
async def test_login_with_invalid_totp_secret_raises_auth_error_without_post():
    session = _FakeSession([_login_ok()])
    client = _client(session, totp_secret="!!notbase32!!")

    with pytest.raises(CometAuthError):
        await client.async_login()

    assert session.requests == []


@pytest.mark.asyncio
async def test_login_computes_fresh_code_every_call(monkeypatch):
    codes = iter(["111111", "222222"])
    monkeypatch.setattr("pyotp.TOTP.now", lambda self: next(codes))
    session = _FakeSession([_login_ok("A"), _login_ok("B")])
    client = _client(session, totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")

    await client.async_login()
    await client.async_login()

    assert session.requests[0][2]["data"]["passwd"] == "hunter2111111"
    assert session.requests[1][2]["data"]["passwd"] == "hunter2222222"


# --- Envelope / status-code error handling ---


@pytest.mark.asyncio
async def test_200_ok_false_raises_api_error():
    session = _FakeSession(
        [
            _login_ok(),
            _FakeResp(
                200,
                {"ok": False, "result": {"error": "Busy", "error_msg": "device busy"}},
            ),
        ]
    )
    client = _client(session)

    with pytest.raises(CometApiError, match="Busy: device busy") as exc_info:
        await client.get_atx()
    assert exc_info.value.status == 200


@pytest.mark.asyncio
async def test_500_plain_text_raises_api_error_without_json_decode_error():
    session = _FakeSession(
        [_login_ok(), _FakeResp(500, "internal server error", is_json=False)]
    )
    client = _client(session)

    with pytest.raises(CometApiError) as exc_info:
        await client.atx_click("power")
    assert exc_info.value.status == 500


@pytest.mark.asyncio
async def test_400_dict_error_body_carries_status():
    session = _FakeSession(
        [
            _login_ok(),
            _FakeResp(
                400,
                {"ok": False, "result": {"error": "ValidatorError", "error_msg": "bad"}},
            ),
        ]
    )
    client = _client(session)

    with pytest.raises(CometApiError) as exc_info:
        await client.get_hostname()
    assert exc_info.value.status == 400


@pytest.mark.asyncio
async def test_invalid_json_body_raises_api_error_with_no_status():
    session = _FakeSession(
        [_login_ok(), _FakeResp(200, "not actually json", is_json=False)]
    )
    client = _client(session)

    with pytest.raises(CometApiError) as exc_info:
        await client.get_atx()
    assert exc_info.value.status is None


@pytest.mark.asyncio
async def test_login_missing_token_raises_api_error_status_200():
    session = _FakeSession([_ok({})])
    client = _client(session)

    with pytest.raises(CometApiError) as exc_info:
        await client.async_login()
    assert exc_info.value.status == 200


@pytest.mark.asyncio
async def test_two_step_required_raises_auth_error():
    session = _FakeSession(
        [_ok({"token": "T", "two_step_required": True})]
    )
    client = _client(session)

    with pytest.raises(CometAuthError, match="two-step"):
        await client.async_login()


@pytest.mark.asyncio
async def test_login_403_raises_auth_error():
    session = _FakeSession([_FakeResp(403, {"ok": False, "result": {}})])
    client = _client(session)

    with pytest.raises(CometAuthError):
        await client.async_login()


@pytest.mark.asyncio
async def test_login_429_raises_rate_limit_error_with_remaining_time():
    session = _FakeSession(
        [_FakeResp(429, {"ok": False, "result": {"remaining_time": 42}})]
    )
    client = _client(session)

    with pytest.raises(CometRateLimitError) as exc_info:
        await client.async_login()
    assert exc_info.value.remaining_time == 42
    # No retry: exactly one request was made.
    assert len(session.requests) == 1


# --- 401/403 re-login-once-and-retry ---


@pytest.mark.asyncio
async def test_401_triggers_one_relogin_and_retry_then_succeeds():
    session = _FakeSession(
        [
            _login_ok("TOK1"),
            _FakeResp(401, {"ok": False, "result": {}}),
            _login_ok("TOK2"),
            _ok({"connected": True}),
        ]
    )
    client = _client(session)

    result = await client.get_hid()

    assert result == {"connected": True}
    # First auth call used the stale token, retry used the refreshed one.
    assert session.requests[1][2]["headers"]["Token"] == "TOK1"
    assert session.requests[3][2]["headers"]["Token"] == "TOK2"


@pytest.mark.asyncio
async def test_second_401_after_retry_raises_auth_error():
    session = _FakeSession(
        [
            _login_ok("TOK1"),
            _FakeResp(401, {"ok": False, "result": {}}),
            _login_ok("TOK2"),
            _FakeResp(403, {"ok": False, "result": {}}),
        ]
    )
    client = _client(session)

    with pytest.raises(CometAuthError):
        await client.get_hid()


@pytest.mark.asyncio
async def test_rate_limit_during_relogin_propagates_untouched():
    session = _FakeSession(
        [
            _login_ok("TOK1"),
            _FakeResp(401, {"ok": False, "result": {}}),
            _FakeResp(429, {"ok": False, "result": {"remaining_time": 99}}),
        ]
    )
    client = _client(session)

    with pytest.raises(CometRateLimitError) as exc_info:
        await client.get_hid()
    assert exc_info.value.remaining_time == 99


# --- Token reuse across concurrent re-auth (lock semantics) ---


@pytest.mark.asyncio
async def test_reauth_reuses_token_refreshed_by_another_caller():
    session = _FakeSession([_login_ok("SHOULD_NOT_BE_USED")])
    client = _client(session)
    client._token = "NEW"  # another coroutine already refreshed it

    token = await client._reauth("OLD")

    assert token == "NEW"
    assert session.requests == []  # no login request was made


@pytest.mark.asyncio
async def test_reauth_logs_in_when_token_still_stale():
    session = _FakeSession([_login_ok("FRESH")])
    client = _client(session)
    client._token = "OLD"

    token = await client._reauth("OLD")

    assert token == "FRESH"
    assert len(session.requests) == 1


# --- Login rejection counter and hold ---


@pytest.mark.asyncio
async def test_login_rejections_count_and_reset_on_success():
    session = _FakeSession([_FakeResp(403), _FakeResp(401), _login_ok()])
    client = _client(session)
    for expected in (1, 2):
        with pytest.raises(CometAuthError):
            await client.async_login()
        assert client.login_rejections == expected
    await client.async_login()
    assert client.login_rejections == 0


@pytest.mark.asyncio
async def test_non_rejections_do_not_count():
    session = _FakeSession(
        [aiohttp.ClientConnectionError("x"), _ok({"two_step_required": True})]
    )
    client = _client(session)
    with pytest.raises(CometConnectionError):
        await client.async_login()
    with pytest.raises(CometAuthError):
        await client.async_login()
    assert client.login_rejections == 0


@pytest.mark.asyncio
async def test_hold_login_blocks_post_for_any_caller_until_expiry(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("custom_components.glinet_comet.api.monotonic", lambda: now[0])
    session = _FakeSession([_FakeResp(403), _login_ok("FRESH")])
    client = _client(session)
    client._token = "OLD"
    with pytest.raises(CometAuthError):
        await client._reauth("OLD")
    client.hold_login(120)
    client._token = None
    now[0] += 60  # past the share window, still held
    with pytest.raises(CometAuthError):
        await client._reauth(None)
    with pytest.raises(CometAuthError):
        await client._reauth("OLD")
    assert len(session.requests) == 1
    now[0] += 61
    assert await client._reauth("OLD") == "FRESH"
    assert len(session.requests) == 2
    assert client._login_hold_until is None


@pytest.mark.asyncio
async def test_explicit_login_ignores_hold():
    session = _FakeSession([_login_ok("T")])
    client = _client(session)
    client.hold_login(120)
    await client.async_login()
    assert client._token == "T"


# --- GPIO actions ---


@pytest.mark.asyncio
async def test_gpio_switch_sends_channel_and_state_on():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.gpio_switch("out_switch", True)

    method, url, _ = session.requests[-1]
    assert method == "POST"
    assert urlsplit(url).path == "/api/gpio/switch"
    query = parse_qs(urlsplit(url).query)
    assert query == {"channel": ["out_switch"], "state": ["1"]}


@pytest.mark.asyncio
async def test_gpio_switch_sends_state_off():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.gpio_switch("out_switch", False)

    query = parse_qs(urlsplit(session.requests[-1][1]).query)
    assert query == {"channel": ["out_switch"], "state": ["0"]}


@pytest.mark.asyncio
async def test_gpio_pulse_sends_channel_and_default_delay():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.gpio_pulse("out_pulse")

    method, url, _ = session.requests[-1]
    assert method == "POST"
    assert urlsplit(url).path == "/api/gpio/pulse"
    query = parse_qs(urlsplit(url).query)
    assert query == {"channel": ["out_pulse"], "delay": ["0"]}


@pytest.mark.asyncio
async def test_gpio_pulse_sends_custom_delay():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.gpio_pulse("out_pulse", delay=0.5)

    query = parse_qs(urlsplit(session.requests[-1][1]).query)
    assert query == {"channel": ["out_pulse"], "delay": ["0.5"]}


# --- Upgrade actions ---


@pytest.mark.asyncio
async def test_reboot_uses_get_not_post():
    # glkvm registers /upgrade/reboot as @exposed_http("GET", ...); POST 405s.
    # This must stay GET even though it's a destructive, state-changing call.
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.reboot()

    method, url, _ = session.requests[-1]
    assert method == "GET"
    assert urlsplit(url).path == "/api/upgrade/reboot"


@pytest.mark.asyncio
async def test_upgrade_download_returns_size_and_uses_get():
    session = _FakeSession([_login_ok(), _ok({"size": 123})])
    client = _client(session)
    assert await client.upgrade_download() == 123
    method, url, _ = session.requests[-1]
    assert method == "GET" and urlsplit(url).path == "/api/upgrade/download"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"size": 0}, {"size": "x"}])
async def test_upgrade_download_bad_size(payload):
    client = _client(_FakeSession([_login_ok(), _ok(payload)]))
    with pytest.raises(CometApiError):
        await client.upgrade_download()


@pytest.mark.asyncio
async def test_get_upgrade_download_info():
    session = _FakeSession([_login_ok(), _ok({"size": 1, "total_size": 2})])
    client = _client(session)
    assert await client.get_upgrade_download_info() == {"size": 1, "total_size": 2}
    assert urlsplit(session.requests[-1][1]).path == "/api/upgrade/download_info"


@pytest.mark.asyncio
async def test_upgrade_start_ok_posts_without_flags():
    session = _FakeSession([_login_ok(), _ok({"status": "Upgrade started"})])
    client = _client(session)
    await client.upgrade_start()
    method, url, _ = session.requests[-1]
    assert method == "POST"
    assert urlsplit(url).path == "/api/upgrade/start" and urlsplit(url).query == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,text",
    [
        ({"status": "Upgrade failed", "message": "bad sig"}, "bad sig"),
        ({"status": "Upgrade failed", "stderr": "oops"}, "oops"),
    ],
)
async def test_upgrade_start_failure_in_200(payload, text):
    client = _client(_FakeSession([_login_ok(), _ok(payload)]))
    with pytest.raises(CometApiError, match=text):
        await client.upgrade_start()


# --- Snapshot ---


@pytest.mark.asyncio
async def test_non_jpeg_snapshot_returns_none():
    session = _FakeSession([_login_ok(), _FakeResp(200, b"not a jpeg", is_json=False)])
    client = _client(session)

    assert await client.get_snapshot() is None


@pytest.mark.asyncio
async def test_jpeg_snapshot_returns_bytes():
    jpeg = b"\xff\xd8\xff\xe0rest-of-jpeg"
    session = _FakeSession([_login_ok(), _FakeResp(200, jpeg, is_json=False)])
    client = _client(session)

    assert await client.get_snapshot() == jpeg


@pytest.mark.asyncio
async def test_snapshot_url_never_sends_preview_param():
    session = _FakeSession([_login_ok(), _FakeResp(200, b"\xff\xd8", is_json=False)])
    client = _client(session)

    await client.get_snapshot()

    _, url, _ = session.requests[-1]
    query = parse_qs(urlsplit(url).query)
    assert "preview" not in query
    assert query["allow_offline"] == ["1"]


# --- Header / ssl kwarg assertions ---


@pytest.mark.asyncio
async def test_token_header_sent_on_authenticated_calls():
    session = _FakeSession([_login_ok("ABC"), _ok({"state": True})])
    client = _client(session)

    await client.get_atx()

    _, _, kwargs = session.requests[-1]
    assert kwargs["headers"]["Token"] == "ABC"


@pytest.mark.asyncio
async def test_ssl_false_when_verify_ssl_disabled():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session, verify_ssl=False)

    await client.get_atx()

    for _, _, kwargs in session.requests:
        assert kwargs["ssl"] is False


@pytest.mark.asyncio
async def test_ssl_none_when_verify_ssl_enabled():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session, verify_ssl=True)

    await client.get_atx()

    for _, _, kwargs in session.requests:
        assert kwargs["ssl"] is None


# --- Host normalization ---


def test_host_scheme_and_trailing_slash_are_stripped():
    session = _FakeSession([])
    client = _client(session)
    client._host = client._normalize_host("https://10.0.0.5/")
    assert client._host == "10.0.0.5"
    assert CometApiClient._normalize_host("http://foo.bar/") == "foo.bar"
    assert CometApiClient._normalize_host("foo.bar") == "foo.bar"


# --- WebSocket ---


@pytest.mark.asyncio
async def test_connect_ws_uses_token_and_no_preview():
    # kvmd only runs video capture while a stream=1 WS client is connected,
    # so the default connect_ws() must request stream=1.
    fake_ws = object()
    session = _FakeSession([_login_ok("WSTOK")])
    session.queue_ws(fake_ws)
    client = _client(session)

    ws = await client.connect_ws()

    assert ws is fake_ws
    url, kwargs = session.ws_calls[0]
    assert url == "wss://10.0.0.5/api/ws?stream=1&auth_token=WSTOK"
    assert kwargs["ssl"] is False
    assert kwargs["heartbeat"] == 30


@pytest.mark.asyncio
async def test_connect_ws_stream_false_uses_stream_zero():
    fake_ws = object()
    session = _FakeSession([_login_ok("WSTOK")])
    session.queue_ws(fake_ws)
    client = _client(session)

    ws = await client.connect_ws(stream=False)

    assert ws is fake_ws
    url, _ = session.ws_calls[0]
    assert url == "wss://10.0.0.5/api/ws?stream=0&auth_token=WSTOK"


@pytest.mark.asyncio
async def test_connect_ws_401_relogins_and_retries():
    fake_ws = object()
    session = _FakeSession([_login_ok("TOK1"), _login_ok("TOK2")])
    handshake_err = aiohttp.WSServerHandshakeError(
        request_info=None, history=(), status=401
    )
    session.queue_ws(handshake_err)
    session.queue_ws(fake_ws)
    client = _client(session)

    ws = await client.connect_ws()

    assert ws is fake_ws
    assert session.ws_calls[0][0].endswith("auth_token=TOK1")
    assert session.ws_calls[1][0].endswith("auth_token=TOK2")


def _ws_handshake_error(url: str, status: int) -> aiohttp.WSServerHandshakeError:
    """Build a WSServerHandshakeError whose request_info.real_url carries the URL.

    Mirrors real aiohttp: ClientResponseError.__str__ renders
    ``url={self.request_info.real_url!r}``, so if a wss:// URL with
    ``auth_token=<token>`` in its query string is ever chained via
    ``raise ... from err``, the token leaks into any logged traceback.
    """
    request_info = aiohttp.RequestInfo(url=url, method="GET", headers={}, real_url=url)
    return aiohttp.WSServerHandshakeError(
        request_info=request_info, history=(), status=status, message="Unauthorized"
    )


@pytest.mark.asyncio
async def test_connect_ws_auth_error_does_not_leak_token_via_traceback():
    token = "SUPER-SECRET-WS-TOKEN"  # noqa: S105 - test fixture value, not a real secret
    url = f"wss://10.0.0.5/api/ws?stream=0&auth_token={token}"
    session = _FakeSession([_login_ok(token), _login_ok(token)])
    session.queue_ws(_ws_handshake_error(url, 401))
    session.queue_ws(_ws_handshake_error(url, 401))
    client = _client(session)

    with pytest.raises(CometAuthError) as exc_info:
        await client.connect_ws()

    exc = exc_info.value
    assert exc.__cause__ is None
    assert token not in str(exc)
    assert token not in repr(exc)
    full_traceback = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    assert token not in full_traceback


@pytest.mark.asyncio
async def test_connect_ws_non_auth_handshake_error_does_not_leak_token():
    token = "SUPER-SECRET-WS-TOKEN"  # noqa: S105 - test fixture value, not a real secret
    url = f"wss://10.0.0.5/api/ws?stream=0&auth_token={token}"
    session = _FakeSession([_login_ok(token)])
    session.queue_ws(_ws_handshake_error(url, 500))
    client = _client(session)

    with pytest.raises(CometConnectionError) as exc_info:
        await client.connect_ws()

    exc = exc_info.value
    assert exc.__cause__ is None
    assert token not in str(exc)
    assert token not in repr(exc)
    full_traceback = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    assert token not in full_traceback


@pytest.mark.asyncio
async def test_connect_lws_reauths_once_on_401():
    fake_ws = object()
    session = _FakeSession([_login_ok("TOK1"), _login_ok("TOK2")])
    session.queue_ws(_ws_handshake_error("wss://x/lws/ws", 401))
    session.queue_ws(fake_ws)
    client = _client(session)

    assert await client.connect_lws() is fake_ws
    assert session.ws_calls[0][0] == "wss://10.0.0.5/lws/ws?auth_token=TOK1"
    assert session.ws_calls[1][0].endswith("auth_token=TOK2")
    assert session.ws_calls[0][1]["heartbeat"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 502])
async def test_connect_lws_unsupported_without_token_leak(status):
    token = "SUPER-SECRET-LWS-TOKEN"  # noqa: S105
    url = f"wss://10.0.0.5/lws/ws?auth_token={token}"
    session = _FakeSession([_login_ok(token)])
    session.queue_ws(_ws_handshake_error(url, status))
    client = _client(session)

    with pytest.raises(CometUnsupportedError) as exc_info:
        await client.connect_lws()

    exc = exc_info.value
    assert exc.status == status
    assert exc.__cause__ is None
    assert token not in str(exc)
    assert token not in "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )


@pytest.mark.asyncio
async def test_connect_lws_other_status_is_connection_error():
    session = _FakeSession([_login_ok()])
    session.queue_ws(_ws_handshake_error("wss://x/lws/ws", 500))
    with pytest.raises(CometConnectionError):
        await _client(session).connect_lws()


# --- test_connection ---


@pytest.mark.asyncio
async def test_connection_logs_in_and_returns_info_result():
    session = _FakeSession([_login_ok(), _ok({"model": "Comet"})])
    client = _client(session)

    result = await client.test_connection()

    assert result == {"model": "Comet"}
    method, url, _ = session.requests[-1]
    assert method == "GET"
    assert url.startswith("https://10.0.0.5/api/info")
    query = parse_qs(urlsplit(url).query)
    assert query["fields"] == ["system"]


@pytest.mark.asyncio
async def test_connection_info_403_raises_auth_error_without_a_second_login():
    """test_connection must not relogin-and-retry the info call.

    A 401/403 on get_info() right after a fresh async_login() is a real
    auth failure, not a stale token -- retrying would be a second login
    attempt counted toward the device's 10-failure lockout, for a single
    connection validation.
    """
    session = _FakeSession(
        [
            _login_ok("TOK1"),
            _FakeResp(403, {"ok": False, "result": {}}),
        ]
    )
    client = _client(session)

    with pytest.raises(CometAuthError):
        await client.test_connection()

    login_requests = [
        r for r in session.requests if urlsplit(r[1]).path == "/api/auth/login"
    ]
    assert len(login_requests) == 1


# --- login generation guard / rate-limit coercion / result shape -------------


class _SlowResp(_FakeResp):
    async def __aenter__(self):
        await asyncio.sleep(0.01)
        return self


class _RouteSession(_FakeSession):
    """Session routing by URL: login responses queued, others always 401/ok."""

    def __init__(self, logins: list, other):
        super().__init__([])
        self._logins = list(logins)
        self._other = other

    def request(self, method, url, **kwargs):
        self.requests.append((method, url, kwargs))
        r = self._logins.pop(0) if url.endswith("/api/auth/login") else self._other(kwargs)
        slow = _SlowResp(r.status, r._payload)
        return slow


def _login_posts(session) -> int:
    return sum(1 for _, u, _ in session.requests if u.endswith("/api/auth/login"))


@pytest.mark.asyncio
async def test_concurrent_401s_with_failing_login_post_login_once():
    session = _RouteSession(
        [_FakeResp(403, {"ok": False, "result": {}})],
        lambda kw: _FakeResp(401, {"ok": False, "result": {}}),
    )
    client = _client(session)
    client._token = "OLD"

    results = await asyncio.gather(
        *(client.get_hid() for _ in range(5)), return_exceptions=True
    )

    assert all(isinstance(r, CometAuthError) for r in results)
    assert _login_posts(session) == 1


@pytest.mark.asyncio
async def test_concurrent_401s_with_successful_login_share_one_token():
    session = _RouteSession(
        [_login_ok("NEW")],
        lambda kw: (
            _ok({"connected": True})
            if kw["headers"]["Token"] == "NEW"
            else _FakeResp(401, {"ok": False, "result": {}})
        ),
    )
    client = _client(session)
    client._token = "OLD"

    results = await asyncio.gather(*(client.get_hid() for _ in range(5)))

    assert results == [{"connected": True}] * 5
    assert _login_posts(session) == 1


@pytest.mark.asyncio
async def test_straggler_401_after_failed_login_shares_failure(monkeypatch):
    """A 401 arriving after a login already failed for the same stale token
    must not cost a second login attempt (device lockout counter)."""
    session = _RouteSession(
        [_FakeResp(403, {"ok": False, "result": {}})],
        lambda kw: _FakeResp(401, {"ok": False, "result": {}}),
    )
    client = _client(session)
    client._token = "OLD"

    with pytest.raises(CometAuthError):
        await client.get_hid()
    with pytest.raises(CometAuthError):
        await client.get_hid()  # straggler: lock was free, gen unchanged
    assert _login_posts(session) == 1

    # Once the share window has passed, a fresh attempt is allowed again.
    client._login_failed_at -= 1000
    session._logins.append(_FakeResp(403, {"ok": False, "result": {}}))
    with pytest.raises(CometAuthError):
        await client.get_hid()
    assert _login_posts(session) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,expected",
    [("30", 30), (0, 1), (None, 600), (12.7, 12), ("abc", 600)],
)
async def test_429_remaining_time_is_coerced(raw, expected):
    session = _FakeSession(
        [_FakeResp(429, {"ok": False, "result": {"remaining_time": raw}})]
    )
    with pytest.raises(CometRateLimitError) as exc_info:
        await _client(session).async_login()
    assert exc_info.value.remaining_time == expected


@pytest.mark.asyncio
async def test_ok_body_with_non_dict_result_raises_api_error():
    session = _FakeSession([_login_ok(), _FakeResp(200, {"ok": True, "result": []})])
    with pytest.raises(CometApiError) as exc_info:
        await _client(session).get_hid()
    assert exc_info.value.status == 200


@pytest.mark.asyncio
async def test_error_body_with_non_dict_result_raises_api_error():
    session = _FakeSession([_login_ok(), _FakeResp(200, {"ok": False, "result": "boom"})])
    with pytest.raises(CometApiError):
        await _client(session).get_hid()
    session = _FakeSession([_login_ok(), _FakeResp(500, {"ok": False, "result": "boom"})])
    with pytest.raises(CometApiError):
        await _client(session).get_hid()


@pytest.mark.asyncio
async def test_get_switch_url():
    session = _FakeSession([_login_ok(), _ok({"summary": {}})])
    client = _client(session)

    assert await client.get_switch() == {"summary": {}}
    method, url, _ = session.requests[-1]
    assert method == "GET"
    assert urlsplit(url).path == "/api/switch"


@pytest.mark.asyncio
async def test_switch_set_active_encodes_port():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.switch_set_active("1.2")
    method, url, _ = session.requests[-1]
    assert method == "POST"
    parts = urlsplit(url)
    assert parts.path == "/api/switch/set_active"
    assert parse_qs(parts.query) == {"port": ["1.2"]}


@pytest.mark.asyncio
async def test_switch_atx_click_params():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.switch_atx_click("1.2", "power_long")
    method, url, _ = session.requests[-1]
    assert method == "POST"
    parts = urlsplit(url)
    assert parts.path == "/api/switch/atx/click"
    assert parse_qs(parts.query) == {"port": ["1.2"], "button": ["power_long"]}


@pytest.mark.asyncio
async def test_set_hid_mouse_output_params():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session)

    await client.set_hid_mouse_output("usb_rel")
    method, url, _ = session.requests[-1]
    assert method == "POST"
    parts = urlsplit(url)
    assert parts.path == "/api/hid/set_params"
    assert parse_qs(parts.query) == {"mouse_output": ["usb_rel"]}


@pytest.mark.asyncio
async def test_type_text_timeout_scales_with_length():
    session = _FakeSession([_login_ok(), _ok({})])
    client = _client(session, http_timeout=10)
    await client.type_text("x" * 1000)
    kw = session.requests[-1][2]
    assert kw["timeout"].total == pytest.approx(10 + 1000 * 0.05)


@pytest.mark.asyncio
async def test_ws_connect_handshake_is_bounded():
    import asyncio as _a

    class Hang(_FakeSession):
        async def ws_connect(self, url, **kwargs):
            await _a.sleep(10)

    session = Hang([_login_ok()])
    client = _client(session, http_timeout=0.05)
    with pytest.raises(CometConnectionError):
        await client.connect_ws()
