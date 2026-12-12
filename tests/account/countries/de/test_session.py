"""German GLS account session tests with synthetic identities and token values."""

from __future__ import annotations

import base64
import contextlib
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest

from custom_components.gls.account.countries import ACCOUNT_SOURCES
from custom_components.gls.account.countries.de import session as session_module
from custom_components.gls.account.countries.de.session import (
    GlsDeAccountApiError,
    GlsDeAccountAuthError,
    GlsDeAccountSession,
    has_verified_address,
)
from custom_components.gls.account.errors import GlsAccountFeedError
from custom_components.gls.account.feed import complete_items
from custom_components.gls.const import GlsLiveRefusedError
from tests.account.countries.pl.test_session import (
    _api_ctx,
    _async_cm,
    _CookieHeaders,
    _err_ctx,
    _text_ctx,
    _text_ctx_cookie,
)

_REAL_TOKEN_CLIENT = GlsDeAccountSession._token_client

UID = "de-user-synthetic"
EMAIL = "parcel@example.test"


@pytest.fixture(autouse=True)
def _token_on_shared_mock():
    """Route token calls through the mocked shared client."""

    @contextlib.asynccontextmanager
    async def shared(self):
        yield self._session

    with patch.object(GlsDeAccountSession, "_token_client", shared):
        yield


def _jwt(sub=UID):
    payload = (
        base64.urlsafe_b64encode(json.dumps({"sub": sub, "email": EMAIL}).encode())
        .rstrip(b"=")
        .decode()
    )
    return f"hdr.{payload}.sig"


def _token_body(access=None, refresh="refresh-two", expires_in=3600):
    return {
        "access_token": access or _jwt(),
        "refresh_token": refresh,
        "expires_in": expires_in,
    }


def _page(rows, *, number=0, total=None, pages=1):
    return {
        "pageInfo": {
            "number": number,
            "size": 50,
            "totalElements": len(rows) if total is None else total,
            "totalPages": pages,
        },
        "trackings": rows,
    }


def _client(*, posts=(), gets=()):
    client = MagicMock()
    client.post = MagicMock(side_effect=list(posts))
    client.get = MagicMock(side_effect=list(gets))
    return client


# --- token lifecycle -------------------------------------------------------


async def test_refresh_rotates_the_token_and_writes_it_back():
    client = _client(posts=[_api_ctx(body=_token_body(refresh="r2"))])
    saved = []
    session = GlsDeAccountSession(
        client, uid=UID, refresh_token="r1", token_updated=saved.append
    )
    assert await session.async_get_token() == _jwt()
    assert session.refresh_token == "r2"
    assert saved == [{"uid": UID, "email": "", "refresh_token": "r2"}]
    sent = client.post.call_args.kwargs["data"]
    assert sent["grant_type"] == "refresh_token"
    assert sent["refresh_token"] == "r1"


async def test_an_unrotated_refresh_token_is_not_written_back():
    client = _client(posts=[_api_ctx(body={"access_token": _jwt()})])
    saved = []
    session = GlsDeAccountSession(
        client, uid=UID, refresh_token="r1", token_updated=saved.append
    )
    await session.async_get_token()
    assert saved == []


async def test_token_is_cached_until_expiry():
    client = _client(posts=[_api_ctx(body=_token_body())])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    assert await session.async_get_token() == await session.async_get_token()
    assert client.post.call_count == 1


async def test_restart_restores_uid_and_refresh_token_from_entry_data():
    data = {"source": "account", "uid": UID, "email": EMAIL, "refresh_token": "stored"}
    client = _client(posts=[_api_ctx(body=_token_body(refresh="rotated"))])
    session = ACCOUNT_SOURCES["DE"].create_session(client, data)
    await session.async_get_token()
    assert client.post.call_args.kwargs["data"]["refresh_token"] == "stored"
    # The email is learned at sign-in only, so the stored one is never blanked.
    assert ACCOUNT_SOURCES["DE"].persisted_state(session._state()) == {
        "uid": UID,
        "refresh_token": "rotated",
    }


async def test_missing_refresh_token_requires_sign_in():
    with pytest.raises(GlsDeAccountAuthError):
        await GlsDeAccountSession(MagicMock(), uid=UID).async_get_token()


@pytest.mark.parametrize("code", ["invalid_grant", "interaction_required"])
async def test_a_refused_refresh_token_is_reauth(code):
    client = _client(posts=[_api_ctx(status=400, body={"error": code})])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountAuthError):
        await session.async_get_token()


@pytest.mark.parametrize(
    "ctx",
    [
        _api_ctx(status=503, body={"error": "server_error"}),
        _api_ctx(status=400, body={"error": "temporarily_unavailable"}),
        _api_ctx(status=200, body=None),
        _api_ctx(status=500, body=None),
    ],
)
async def test_anything_but_a_real_refusal_is_retryable(ctx):
    session = GlsDeAccountSession(_client(posts=[ctx]), uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_token()
    assert not isinstance(err.value, GlsDeAccountAuthError)
    assert session.refresh_token == "r1"


async def test_an_unreadable_200_is_reported_apart_from_a_refusal():
    client = _client(posts=[_api_ctx(status=200, body=None)])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountApiError, match="not readable"):
        await session.async_get_token()


async def test_a_network_error_on_the_token_call_is_retryable():
    client = _client(posts=[_err_ctx(aiohttp.ClientError("down"))])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_token()
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_a_changed_identity_is_reauth():
    client = _client(posts=[_api_ctx(body=_token_body(access=_jwt(sub="someone")))])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountAuthError):
        await session.async_get_token()


@pytest.mark.parametrize(
    "body",
    [
        {"refresh_token": "r2"},
        {"access_token": "hdr." + "!!!" + ".sig"},
        {"access_token": "hdr." + base64.urlsafe_b64encode(b"[1]").decode() + ".s"},
        {
            "access_token": "hdr."
            + base64.urlsafe_b64encode(b'{"x":1}').rstrip(b"=").decode()
            + ".s"
        },
    ],
)
async def test_a_token_without_an_identity_is_not_a_refusal(body):
    session = GlsDeAccountSession(
        _client(posts=[_api_ctx(body=body)]), uid=UID, refresh_token="r1"
    )
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_token()
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_an_unusable_expiry_falls_back_to_an_hour():
    client = _client(posts=[_api_ctx(body={"access_token": _jwt(), "expires_in": "x"})])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    assert await session.async_get_token() == _jwt()


async def test_an_oversized_response_is_rejected():
    big = {"a": "x" * (5 * 1024 * 1024)}
    session = GlsDeAccountSession(
        _client(posts=[_api_ctx(body=big)]), uid=UID, refresh_token="r1"
    )
    with pytest.raises(GlsDeAccountApiError):
        await session.async_get_token()


def _cookieless_cm(body):
    return _async_cm(_client(posts=[_api_ctx(body=body)]))


def _assert_cookieless(factory, shared):
    kwargs = factory.call_args.kwargs
    assert isinstance(kwargs["cookie_jar"], aiohttp.DummyCookieJar)
    assert kwargs["connector"] is shared.connector
    assert kwargs["connector_owner"] is False
    shared.post.assert_not_called()


async def test_refresh_carries_no_shared_cookies():
    shared = MagicMock()
    session = GlsDeAccountSession(shared, uid=UID, refresh_token="r1")
    with (
        patch.object(GlsDeAccountSession, "_token_client", _REAL_TOKEN_CLIENT),
        patch.object(
            session_module.aiohttp,
            "ClientSession",
            return_value=_cookieless_cm(_token_body()),
        ) as factory,
    ):
        assert await session.async_get_token() == _jwt()
    _assert_cookieless(factory, shared)


async def test_code_exchange_carries_no_shared_cookies():
    shared = MagicMock()
    session = GlsDeAccountSession(shared)
    with (
        patch.object(GlsDeAccountSession, "_token_client", _REAL_TOKEN_CLIENT),
        patch.object(
            GlsDeAccountSession,
            "_b2c_authorize",
            AsyncMock(return_value=("code", "verifier")),
        ),
        patch.object(
            session_module.aiohttp,
            "ClientSession",
            side_effect=[_async_cm(MagicMock()), _cookieless_cm(_token_body())],
        ) as factory,
    ):
        await session.async_login(EMAIL, "secret")
    _assert_cookieless(factory, shared)


# --- sign-in ---------------------------------------------------------------

_SETTINGS = (
    '<html><script>var SETTINGS = {"csrf":"CSRF","transId":'
    '"StateProperties=eyJ4IjoxfQ"};</script></html>'
)


def _browser(gets, posts):
    browser = MagicMock()
    browser.get = MagicMock(side_effect=list(gets))
    browser.post = MagicMock(side_effect=list(posts))
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=browser)
    cm.__aexit__ = AsyncMock(return_value=False)
    return browser, cm


async def test_full_sign_in_chain():
    browser, browser_cm = _browser(
        gets=[
            _text_ctx_cookie(text=_SETTINGS, set_cookie=["x-ms-cpim-csrf=abc; path=/"]),
            _text_ctx(
                location="msauth://com.gls.glsappde.consumer/x?code=AUTH&state=s"
            ),
        ],
        posts=[_text_ctx(text='{"status":"200"}')],
    )
    client = _client(posts=[_api_ctx(body=_token_body(refresh="r1"))])
    session = GlsDeAccountSession(client)
    with patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm):
        state = await session.async_login(EMAIL, "secret-password")
    assert state == {"uid": UID, "email": EMAIL, "refresh_token": "r1"}
    assert "secret-password" not in json.dumps(state)

    authorize_url = str(browser.get.call_args_list[0].args[0])
    split = urlsplit(authorize_url)
    assert split.path == (
        "/login.gls-group.net/B2C_1A_PROD_DE_DF_SOCIAL_DEFAULT/oauth2/v2.0/authorize"
    )
    query = parse_qs(split.query)
    assert query["client_id"] == ["b990fae6-1647-426b-b0a9-d51fcfed4fc8"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["prompt"] == ["login"]
    assert "GLSAPP-READ" in query["scope"][0]
    assert "GLSAPP-WRITE" in query["scope"][0]
    # Double-encoded, exactly as the app sends it.
    assert "%253D" in authorize_url
    assert query["redirect_uri"][0].endswith("Esy8%3D")

    post = browser.post.call_args
    assert str(post.args[0]).startswith(
        "https://login.gls-group.net/login.gls-group.net/"
        "B2C_1A_PROD_DE_DF_SOCIAL_DEFAULT/SelfAsserted?tx=StateProperties=eyJ4IjoxfQ"
    )
    assert post.kwargs["data"] == {
        "request_type": "RESPONSE",
        "signInName": EMAIL,
        "password": "secret-password",
    }
    assert post.kwargs["headers"]["X-CSRF-TOKEN"] == "CSRF"
    assert "x-ms-cpim-csrf=abc" in post.kwargs["headers"]["Cookie"]

    confirmed = str(browser.get.call_args_list[1].args[0])
    assert (
        "/api/CombinedSigninAndSignup/confirmed?rememberMe=false&csrf_token=CSRF"
        in (confirmed)
    )
    exchange = client.post.call_args
    assert str(exchange.args[0]).endswith(
        "/B2C_1A_PROD_DE_DF_SOCIAL_DEFAULT/oauth2/v2.0/token"
    )
    assert exchange.kwargs["data"]["code"] == "AUTH"
    assert exchange.kwargs["data"]["grant_type"] == "authorization_code"


async def test_a_sign_in_refusal_is_reauth():
    _, browser_cm = _browser(
        gets=[_text_ctx(text=_SETTINGS)],
        posts=[_text_ctx(text='{"status":"400","message":"x"}')],
    )
    session = GlsDeAccountSession(MagicMock())
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountAuthError),
    ):
        await session.async_login(EMAIL, "wrong")


@pytest.mark.parametrize(
    "verdict", ['{"status":"429"}', '{"status":"500"}', "<html>oops</html>", "[]"]
)
async def test_any_other_sign_in_answer_is_retryable(verdict):
    _, browser_cm = _browser(
        gets=[_text_ctx(text=_SETTINGS)], posts=[_text_ctx(text=verdict)]
    )
    session = GlsDeAccountSession(MagicMock())
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountApiError) as err,
    ):
        await session.async_login(EMAIL, "x")
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_changed_sign_in_markup_is_retryable_not_a_wrong_password():
    _, browser_cm = _browser(gets=[_text_ctx(text="<html>none</html>")], posts=[])
    session = GlsDeAccountSession(MagicMock())
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountApiError) as err,
    ):
        await session.async_login(EMAIL, "x")
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_a_confirmation_without_a_code_is_retryable():
    _, browser_cm = _browser(
        gets=[_text_ctx(text=_SETTINGS), _text_ctx(location="msauth://x?error=boom")],
        posts=[_text_ctx(text='{"status":"200"}')],
    )
    session = GlsDeAccountSession(MagicMock())
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountApiError) as err,
    ):
        await session.async_login(EMAIL, "x")
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_a_refused_code_exchange_is_a_flow_fault_not_a_password():
    _, browser_cm = _browser(
        gets=[_text_ctx(text=_SETTINGS), _text_ctx(location="msauth://x?code=C")],
        posts=[_text_ctx(text='{"status":"200"}')],
    )
    client = _client(posts=[_api_ctx(status=400, body={"error": "invalid_grant"})])
    session = GlsDeAccountSession(client)
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountApiError) as err,
    ):
        await session.async_login(EMAIL, "x")
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_a_network_error_during_sign_in_is_retryable():
    _, browser_cm = _browser(gets=[_err_ctx(aiohttp.ClientError("down"))], posts=[])
    session = GlsDeAccountSession(MagicMock())
    with (
        patch.object(session_module.aiohttp, "ClientSession", return_value=browser_cm),
        pytest.raises(GlsDeAccountApiError),
    ):
        await session.async_login(EMAIL, "x")


def test_cookie_collection_keeps_each_cookie_by_name():
    response = MagicMock()
    response.history = ()
    response.headers = _CookieHeaders(set_cookie=["a=1; path=/", "b=2", "=skipped"])
    jar: dict[str, str] = {}
    GlsDeAccountSession._collect_cookies(response, jar)
    assert jar == {"a": "1", "b": "2"}


# --- inbox -----------------------------------------------------------------


def _api_session(gets):
    client = _client(posts=[_api_ctx(body=_token_body())], gets=gets)
    return client, GlsDeAccountSession(client, uid=UID, refresh_token="r1")


async def test_the_b2c_token_is_the_bearer_and_nothing_is_written():
    client, session = _api_session([_api_ctx(body=_page([]))])
    await session.async_get_parcels()
    call = client.get.call_args
    assert call.kwargs["headers"]["Authorization"] == f"Bearer {_jwt()}"
    assert call.kwargs["headers"]["Accept-Language"] == "de-DE"
    assert call.args[0] == (
        "https://gls-pakete-de-backend-app.ooh.glsnxt.com/api/v1/trackings"
    )
    assert call.kwargs["params"] == {"page": 0, "size": 50}
    client.request.assert_not_called()


async def test_every_page_is_read_before_the_feed_is_handed_over():
    rows = [{"parcelNumber": f"P{i}"} for i in range(5)]
    client, session = _api_session(
        [
            _api_ctx(body=_page(rows[:2], number=0, total=5, pages=3)),
            _api_ctx(body=_page(rows[2:4], number=1, total=5, pages=3)),
            _api_ctx(body=_page(rows[4:], number=2, total=5, pages=3)),
        ]
    )
    feed = await session.async_get_parcels()
    assert feed == {"items": rows, "totalElements": 5}
    assert [c.kwargs["params"]["page"] for c in client.get.call_args_list] == [0, 1, 2]


async def test_hitting_the_page_cap_warns_once_and_the_gate_rejects(caplog):
    cap = 3

    def pages():
        return [
            _api_ctx(
                body=_page([{"parcelNumber": f"P{n}"}], number=n, total=9, pages=9)
            )
            for n in range(cap)
        ]

    with patch.object(session_module, "_MAX_PAGES", cap):
        for _ in range(2):
            _, session = _api_session(pages())
            with caplog.at_level(logging.WARNING):
                feed = await session.async_get_parcels()
            with pytest.raises(GlsAccountFeedError):
                complete_items(feed, "totalElements")
    lines = [r.getMessage() for r in caplog.records if "pages" in r.getMessage()]
    assert len(lines) == 1
    assert str(cap) in lines[0]


async def test_paging_stops_on_an_empty_page_even_if_more_are_promised():
    _, session = _api_session(
        [
            _api_ctx(body=_page([{"parcelNumber": "P"}], total=9, pages=4)),
            _api_ctx(body=_page([], number=1, total=9, pages=4)),
        ]
    )
    feed = await session.async_get_parcels()
    assert feed["totalElements"] == 9
    assert len(feed["items"]) == 1


async def test_a_missing_page_count_still_ends_the_loop():
    body = {"pageInfo": {"totalElements": 1}, "trackings": [{"parcelNumber": "P"}]}
    _, session = _api_session([_api_ctx(body=body), _api_ctx(body=_page([]))])
    assert (await session.async_get_parcels())["items"] == [{"parcelNumber": "P"}]


@pytest.mark.parametrize(
    "body",
    [
        ["nope"],
        {"trackings": []},
        {"pageInfo": {}, "trackings": "x"},
        {"pageInfo": [], "trackings": []},
    ],
)
async def test_a_page_of_an_unknown_shape_is_a_retryable_failure(body):
    _, session = _api_session([_api_ctx(body=body)])
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_parcels()
    assert not isinstance(err.value, GlsDeAccountAuthError)


async def test_a_rejected_bearer_gets_one_forced_refresh_then_succeeds():
    client = _client(
        posts=[
            _api_ctx(body=_token_body(refresh="r2")),
            _api_ctx(body=_token_body(access=_jwt() + "x", refresh="r3")),
        ],
        gets=[_api_ctx(status=401), _api_ctx(body=_page([]))],
    )
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    assert (await session.async_get_parcels())["items"] == []
    assert client.get.call_count == 2
    assert client.post.call_count == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_a_rejection_that_survives_the_refresh_is_not_reauth(status):
    client = _client(
        posts=[
            _api_ctx(body=_token_body()),
            _api_ctx(body=_token_body(access=_jwt() + "x")),
        ],
        gets=[_api_ctx(status=status), _api_ctx(status=status)],
    )
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_parcels()
    assert not isinstance(err.value, GlsDeAccountAuthError)
    assert err.value.status_code == status
    assert client.get.call_count == 2  # never refreshed again per request


async def test_a_server_error_is_not_retried():
    client, session = _api_session([_api_ctx(status=500)])
    with pytest.raises(GlsDeAccountApiError) as err:
        await session.async_get_parcels()
    assert err.value.status_code == 500
    assert client.get.call_count == 1


async def test_a_network_error_on_the_inbox_is_retryable():
    _, session = _api_session([_err_ctx(aiohttp.ClientError("down"))])
    with pytest.raises(GlsDeAccountApiError):
        await session.async_get_parcels()


# --- verified addresses ----------------------------------------------------


def _addresses(*statuses):
    return [
        {"emailAddress": f"a{i}@example.test", "createdAt": "x", "status": status}
        for i, status in enumerate(statuses)
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ([], False),
        (_addresses("VERIFIED"), True),
        (_addresses("UNVERIFIED", "VERIFIED"), True),
        (_addresses("UNVERIFIED", "UNVERIFIED"), False),
    ],
)
async def test_a_verified_address_is_what_makes_the_account_useful(body, expected):
    _, session = _api_session([_api_ctx(body=body)])
    assert await session.async_has_verified_address() is expected


async def test_the_session_keeps_the_statuses_it_read_but_not_the_addresses():
    body = [*_addresses("UNVERIFIED", "VERIFIED"), {"emailAddress": "b@example.test"}]
    _, session = _api_session([_api_ctx(body=body)])
    assert session.address_statuses is None
    await session.async_has_verified_address()
    assert session.address_statuses == ["UNVERIFIED", "VERIFIED", None]


async def test_an_unparseable_address_list_is_unknown_not_missing():
    _, session = _api_session([_api_ctx(body={"x": 1})])
    assert await session.async_has_verified_address() is None
    assert session.address_statuses is None


async def test_the_address_route_is_the_read_only_list():
    client, session = _api_session([_api_ctx(body=[])])
    await session.async_has_verified_address()
    assert client.get.call_args.args[0].endswith(
        "/api/v1/trackings/auto-discovery/email-addresses"
    )


@pytest.mark.parametrize(
    "ctx",
    [_api_ctx(status=500), _err_ctx(aiohttp.ClientError("x")), _api_ctx(status=403)],
)
async def test_a_failed_address_request_is_unknown_not_missing(ctx):
    posts = [_api_ctx(body=_token_body()), _api_ctx(body=_token_body())]
    client = _client(posts=posts, gets=[ctx, ctx])
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    session.address_statuses = ["VERIFIED"]
    assert await session.async_has_verified_address() is None
    assert session.address_statuses is None


def test_an_unknown_address_status_counts_as_not_verified_and_warns_once(caplog):
    body = [{"emailAddress": "who@example.test", "status": "PENDING_REVIEW"}]
    with caplog.at_level(logging.WARNING):
        assert has_verified_address(body) is False
        assert has_verified_address(body) is False
    warnings = [r for r in caplog.records if "email-address status" in r.message]
    assert len(warnings) == 1
    assert "PENDING_REVIEW" in warnings[0].getMessage()
    assert "example.test" not in caplog.text


@pytest.mark.parametrize("body", [{"x": 1}, "text", None, ["not-an-object"]])
def test_an_unexpected_address_list_shape_warns_once_and_is_unknown(body, caplog):
    with caplog.at_level(logging.WARNING):
        assert has_verified_address(body) is None
        assert has_verified_address(body) is None
    assert len([r for r in caplog.records if "email-address list" in r.message]) == 1


def test_a_known_non_verified_status_does_not_warn(caplog):
    with caplog.at_level(logging.WARNING):
        assert has_verified_address(_addresses("UNVERIFIED")) is False
    assert not caplog.records


@pytest.mark.parametrize("status", ["NORMAL", "ISLAND", "INVALID", "BLACKLISTED"])
def test_a_postcode_type_is_not_an_address_status(status, caplog):
    with caplog.at_level(logging.WARNING):
        assert has_verified_address(_addresses(status)) is False
    assert status in caplog.text


def test_a_missing_status_is_reported_without_the_address(caplog):
    with caplog.at_level(logging.WARNING):
        assert has_verified_address([{"emailAddress": "who@example.test"}]) is False
    assert "who@example.test" not in caplog.text


# --- live tracking ---------------------------------------------------------


async def test_live_lookup_uses_the_account_bearer_and_the_app_session_id():
    answer = {"status": {"type": "OUT_FOR_DELIVERY"}}
    client, session = _api_session([_api_ctx(body=answer)])
    assert await session.async_get_live("P 1") == answer
    call = client.get.call_args
    assert call.args[0].endswith("/rtt/data/countries/de/parcels/P%201")
    assert call.kwargs["headers"]["Authorization"] == f"Bearer {_jwt()}"
    assert call.kwargs["headers"]["x-session-id"] == "KMP-APP-Session"


@pytest.mark.parametrize("status", [204, 404, 500])
async def test_live_lookup_without_data_or_failing_is_none(status):
    _, session = _api_session([_api_ctx(status=status)])
    assert await session.async_get_live("P1") is None


async def test_live_lookup_403_holds_for_the_round_without_a_refresh():
    client, session = _api_session(
        [_api_ctx(status=403), _api_ctx(body={"status": {}})]
    )
    with pytest.raises(GlsLiveRefusedError) as err:
        await session.async_get_live("P1")
    assert err.value.for_round
    assert client.get.call_count == 1
    assert client.post.call_count == 1  # the sign-in token only


def _live_client(*gets):
    return _client(
        posts=[
            _api_ctx(body=_token_body(refresh="r2")),
            _api_ctx(body=_token_body(access=_jwt() + "x", refresh="r3")),
        ],
        gets=list(gets),
    )


async def test_live_lookup_401_refreshes_once_like_the_app():
    answer = {"status": {"type": "OUT_FOR_DELIVERY"}}
    client = _live_client(_api_ctx(status=401), _api_ctx(body=answer))
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    assert await session.async_get_live("P1") == answer
    assert client.get.call_count == 2
    assert client.post.call_count == 2


async def test_live_lookup_401_after_the_refresh_waits_for_a_new_token():
    client = _live_client(_api_ctx(status=401), _api_ctx(status=401))
    session = GlsDeAccountSession(client, uid=UID, refresh_token="r1")
    with pytest.raises(GlsLiveRefusedError) as err:
        await session.async_get_live("P1")
    assert not err.value.for_round
    # Same token: not offered again, no request, no refresh.
    with pytest.raises(GlsLiveRefusedError):
        await session.async_get_live("P1")
    assert client.get.call_count == 2
    assert client.post.call_count == 2


async def test_live_lookup_with_a_body_that_is_no_object_is_none():
    _, session = _api_session([_api_ctx(body=[1, 2])])
    assert await session.async_get_live("P1") is None
