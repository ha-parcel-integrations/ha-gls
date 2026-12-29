"""One Polish myGLS account's sign-in and renewable session.

Unlike Denmark's Firebase login, Poland authenticates through Azure AD B2C: an
OAuth authorization-code + PKCE flow that the mobile app drives through a
hidden web view. We reproduce it headlessly — fetch the authorize page, read
its ``csrf``/``transId``, post the phone and password to ``SelfAsserted``,
follow ``confirmed`` to the authorization code, and exchange it at the token
endpoint. The refresh token lives 90 days; the password is never kept.

Every myGLS API call carries the bearer token, a ``SessionId`` and the request
headers GLS asks integrations for. The backend keeps a server-side session, so
a token is only accepted after the device session is registered once —
``POST /user/session`` with a client-minted ``sessionId`` UUID (the backend
validates it under the field name ``deviceId``, but the JSON key is
``sessionId``). That id is persisted: GLS wants one per account, reused.

The B2C browser flow is run on a throwaway, cookie-isolated client session:
its anti-forgery cookies carry a ``|`` in their names, which the shared Home
Assistant cookie jar drops, and the ``tx``/``csrf_token`` query values must be
sent with a literal ``=`` rather than ``%3D``. Both quirks stay contained
here; the API calls use the shared session.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import AsyncIterator, Callable
import contextlib
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit
import uuid

import aiohttp
import yarl

from ....const import CONF_ACCOUNT_REFRESH_TOKEN, CONF_ACCOUNT_UID
from ...errors import GlsAccountApiError, GlsAccountAuthError

_LOGGER = logging.getLogger(__name__)

_B2C_HOST = "https://login.gls-group.net"
_TENANT = "glsgroup.onmicrosoft.com"
_POLICY = "B2C_1A_PL_LOCAL_PHONE_SI"
_CLIENT_ID = "79ba7504-1b19-4145-8251-09e4fca2ec31"
# MSAL registers the signature hash already percent-encoded, so the literal
# redirect URI contains %2B/%2F/%3D; normal encoding sends them as %252B etc.,
# which is exactly what the app does.
_REDIRECT_URI = "msauth://pl.gls.mygls/9H%2B2MXEWxpwphWNe%2Bd%2Fxmm9CpFw%3D"
_SCOPE = f"openid offline_access https://{_TENANT}/{_CLIENT_ID}/default"
_AUTHORIZE = f"{_B2C_HOST}/{_TENANT}/oauth2/v2.0/authorize"
_SELF_ASSERTED = f"{_B2C_HOST}/{_TENANT}/{_POLICY}/SelfAsserted"
_CONFIRMED = f"{_B2C_HOST}/{_TENANT}/{_POLICY}/api/CombinedSigninAndSignup/confirmed"
_TOKEN = f"{_B2C_HOST}/{_TENANT}/oauth2/v2.0/token?p={_POLICY.lower()}"

_API_BASE = "https://mygls.gls-poland.com.pl/api/v1"
_SESSION_URL = f"{_API_BASE}/ha/user/session"
_FEED_URL = f"{_API_BASE}/ha/tracking/shipment/paged"
_DETAILS_URL = f"{_API_BASE}/ha/tracking/shipment/details"

# GLS Poland asks integrations to name themselves rather than pose as its app.
# One identity for every request, the B2C browser steps included.
_USER_AGENT = "ha-gls (Home Assistant)"
_API_KEY = "dev_mobile_E7TW5Kd04e1xUcGvLf3TFPN8csa15oMdXCMQGqqLKs="
_API_SIGNER = b"Qhb7YyatnA60UoKGiTgdhn1fU0BvD"

_MAX_BODY_BYTES = 4 * 1024 * 1024
_TIMEOUT = 20
# The session-state key, and the ``entry.data`` key, holding the sign-in phone.
LOGIN_FIELD = "phone"
# Likewise for the registered device session.
SESSION_ID_FIELD = "session_id"
_REFRESH_MARGIN = 60
# The key under which each feed row carries its fetched details payload.
DETAILS_KEY = "_gls_details"
_PAGE_SIZE = 50
_MAX_PAGES = 20
_REJECTED_STATUSES = (401, 403)
# The feed's ``progressBarIdent`` for a parcel whose details no longer change.
_DELIVERED_IDENT = "DELIVERED"
# The body of the 500 the backend answers for a ``sessionid`` it no longer knows.
_UNKNOWN_SESSION_BODY = b"404 page not found"
# ``SelfAsserted`` answers 200 with a JSON ``status``: "200" accepts the
# credentials and "400" is B2C's credential-validation refusal (unknown number,
# wrong password). Any other value — throttling, a server fault — is transient
# and must not send the user to reauth.
_SELF_ASSERTED_REFUSED = "400"
# The token endpoint's OAuth error codes that mean "sign in again"; any other
# refusal is retried later.
_AUTH_ERROR_CODES = frozenset(
    {
        "invalid_grant",
        "unauthorized_client",
        "interaction_required",
        "AADB2C90225",  # bad username/password
    }
)


class GlsPlApiError(GlsAccountApiError):
    """A transient Polish request or invalid response."""


class GlsPlAuthError(GlsPlApiError, GlsAccountAuthError):
    """The Polish account needs the user to sign in again."""


class _GlsPlSessionLost(GlsPlApiError):
    """The backend no longer knows the registered device session."""


@contextlib.asynccontextmanager
async def _guarded(failure: str) -> AsyncIterator[None]:
    """Bound one request in time and turn transport faults into ``failure``."""
    try:
        async with asyncio.timeout(_TIMEOUT):
            yield
    except (aiohttp.ClientError, TimeoutError):
        raise GlsPlApiError(failure) from None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jwt_claim(token: str, claim: str) -> str | None:
    """Read one claim from a JWT without verifying it (identity only)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, binascii.Error):
        return None
    value = data.get(claim)
    return value if isinstance(value, str) and value else None


def _signed_headers(method: str, url: str) -> dict[str, str]:
    """Headers for one request; ``url`` must be exactly what goes on the wire."""
    timestamp = str(int(time.time()))
    nonce = str(uuid.uuid4())
    message = f"{method}\n{url}\n{timestamp}\n{nonce}".encode()
    digest = hmac.new(_API_SIGNER, message, hashlib.sha256).digest()
    return {
        "X-Api-Key": _API_KEY,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": base64.b64encode(digest).decode(),
    }


class GlsPlSession:
    """Own one account's B2C tokens and server-side session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        uid: str | None = None,
        refresh_token: str | None = None,
        token_updated: Callable[[dict[str, str]], None] | None = None,
    ) -> None:
        """Restore refresh credentials while keeping access tokens process-local."""
        self._session = session
        self.uid = uid
        # Learned at sign-in only; a restored session leaves the stored phone
        # alone, because ``persisted_state`` never overwrites with an empty one.
        self.phone: str | None = None
        self.refresh_token = refresh_token
        self._token_updated = token_updated
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._session_id: str | None = None
        self._registered = False
        self._lock = asyncio.Lock()
        # Last good details per ``trackingUid``, so a transient details failure
        # keeps a parcel's weight and history instead of blanking them.
        self._details_cache: dict[str, dict] = {}
        # ``stateDate`` of each delivered parcel whose details are complete.
        self._details_final: dict[str, Any] = {}

    def restore_session_id(self, session_id: str) -> None:
        """Reuse the device session registered before the last restart."""
        self._session_id = session_id
        self._registered = True

    def _state(self) -> dict[str, str]:
        """Return only what the owner must persist across restarts."""
        return {
            CONF_ACCOUNT_UID: self.uid or "",
            LOGIN_FIELD: self.phone or "",
            CONF_ACCOUNT_REFRESH_TOKEN: self.refresh_token or "",
            SESSION_ID_FIELD: self._session_id or "",
        }

    # --- low-level request helpers -------------------------------------------

    async def _read_body(self, response: aiohttp.ClientResponse) -> bytes:
        """Read a response body of bounded size."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(16384):
            size += len(chunk)
            if size > _MAX_BODY_BYTES:
                raise GlsPlApiError("GLS Poland response is too large")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _read_json(self, response: aiohttp.ClientResponse) -> Any:
        """Read a bounded JSON body, or None when it is not JSON."""
        try:
            return json.loads(await self._read_body(response))
        except (ValueError, UnicodeError):
            return None

    async def _api_request(self, method: str, url: str, **kwargs: Any) -> Any:
        """One authenticated API call, retried once after a rejection."""
        token = await self.async_get_token()
        try:
            return await self._raw_api(method, url, token, **kwargs)
        except _GlsPlSessionLost:
            _LOGGER.debug("GLS Poland dropped the device session; registering anew")
            self._session_id = None
        except GlsPlApiError as err:
            if err.status_code not in _REJECTED_STATUSES:
                raise
            # A 401/403 can mean an expired token or a dropped session.
            token = await self.async_get_token(rejected_token=token)
        self._registered = False
        return await self._raw_api(method, url, token, **kwargs)

    async def _raw_api(
        self, method: str, url: str, token: str, *, params: dict[str, Any]
    ) -> Any:
        """Issue one API request with the bearer and session headers."""
        await self._ensure_session(token)
        # ``encoded`` keeps yarl from rewriting the URL after it is signed.
        target = yarl.URL(f"{url}?{urlencode(params)}", encoded=True)
        headers = self._api_headers(method, str(target), token)
        async with (
            _guarded("GLS Poland request failed"),
            self._session.request(
                method, target, headers=headers, allow_redirects=False
            ) as response,
        ):
            status = response.status
            content = await self._read_body(response)
        if status == 500 and content.strip() == _UNKNOWN_SESSION_BODY:
            raise _GlsPlSessionLost(
                "GLS Poland dropped the device session", status_code=status
            )
        if status != 200:
            raise GlsPlApiError("GLS Poland request was rejected", status_code=status)
        try:
            return json.loads(content)
        except (ValueError, UnicodeError):
            return None

    # --- token lifecycle -----------------------------------------------------

    async def async_get_token(self, *, rejected_token: str | None = None) -> str:
        """Refresh the access token once per expiry or rejected token."""
        async with self._lock:
            cached = self._access_token
            if (
                cached
                and cached != rejected_token
                and self._expires_at - time.monotonic() > _REFRESH_MARGIN
            ):
                return cached
            if not self.refresh_token:
                raise GlsPlAuthError("GLS Poland sign-in is required")
            body = await self._b2c_token(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                    "client_id": _CLIENT_ID,
                    "scope": _SCOPE,
                    "redirect_uri": _REDIRECT_URI,
                }
            )
            return self._apply_tokens(body)

    def _apply_tokens(self, body: dict) -> str:
        """Validate a token response and store the rotated credentials."""
        access = body.get("access_token")
        refresh = body.get("refresh_token")
        if not isinstance(access, str) or not access:
            raise GlsPlApiError("GLS Poland returned no access token")
        uid = _jwt_claim(access, "sub")
        if uid is None:
            raise GlsPlApiError("GLS Poland token carried no identity")
        if self.uid is not None and uid != self.uid:
            raise GlsPlAuthError("GLS Poland session identity changed")
        try:
            lifetime = int(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            lifetime = 3600
        self.uid = uid
        self._access_token = access
        self._expires_at = time.monotonic() + max(60, min(lifetime, 7 * 86400))
        previous = self.refresh_token
        if isinstance(refresh, str) and refresh:
            self.refresh_token = refresh
        if self._token_updated is not None and self.refresh_token != previous:
            self._token_updated(self._state())
        return access

    @contextlib.asynccontextmanager
    async def _token_client(self) -> AsyncIterator[aiohttp.ClientSession]:
        """A cookieless client for the token endpoint, on the shared pool.

        Home Assistant's shared cookie jar keeps B2C's SSO cookie
        (``x-ms-cpim-sso:…``) and sends it back. With it attached, a valid
        refresh token was seen (2026-11-21) to get B2C's HTML exception page,
        status 200, on every try until Home Assistant restarted. The app sends
        no cookies to this endpoint, so neither do we. (The sign-in's browser
        steps keep their own throwaway client: they carry B2C's cookies by hand
        and live only for one sign-in.)
        """
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            connector=self._session.connector,
            connector_owner=False,
        ) as client:
            yield client

    async def _b2c_token(self, data: dict[str, str]) -> dict:
        """POST the token endpoint and sort auth failures from transient ones."""
        async with (
            self._token_client() as client,
            _guarded("GLS Poland token request failed"),
            client.post(
                _TOKEN,
                data=data,
                headers={"User-Agent": _USER_AGENT, "Accept": "*/*"},
                allow_redirects=False,
            ) as response,
        ):
            status = response.status
            content_type = response.content_type
            body = await self._read_json(response)
        if status == 200 and isinstance(body, dict):
            return body
        if status == 200:
            # A success status without a JSON object is not a refusal (B2C
            # serves its HTML exception page this way): report it apart so it
            # cannot be mistaken for one. Only the content type is logged —
            # the body may hold tokens.
            _LOGGER.debug(
                "GLS Poland token endpoint answered 200 with %s, not JSON",
                content_type,
            )
            raise GlsPlApiError("GLS Poland token response was not readable")
        code = body.get("error") if isinstance(body, dict) else None
        if isinstance(code, str) and code in _AUTH_ERROR_CODES:
            raise GlsPlAuthError("GLS Poland credentials were rejected")
        raise GlsPlApiError("GLS Poland token request was rejected", status_code=status)

    # --- interactive sign-in (Azure AD B2C) ----------------------------------

    async def async_login(self, phone: str, password: str) -> dict[str, str]:
        """Sign in with phone and password; never retain the password."""
        async with self._lock:
            jar = aiohttp.DummyCookieJar()
            async with aiohttp.ClientSession(cookie_jar=jar) as browser:
                code, verifier = await self._b2c_authorize(browser, phone, password)
            try:
                body = await self._b2c_token(
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "code_verifier": verifier,
                        "client_id": _CLIENT_ID,
                        "redirect_uri": _REDIRECT_URI,
                    }
                )
            except GlsPlAuthError:
                # SelfAsserted already accepted the credentials; a refused code
                # exchange (PKCE, a reused code) is a flow fault, not a password.
                raise GlsPlApiError("GLS Poland sign-in did not complete") from None
            # Keep the 9-digit dialling form SelfAsserted accepted, never the
            # token's "+48…" name claim: reauth sends it back to SelfAsserted.
            self.phone = phone
            self._apply_tokens(body)
            self._registered = False
            return self._state()

    async def _b2c_authorize(
        self, browser: aiohttp.ClientSession, phone: str, password: str
    ) -> tuple[str, str]:
        """Drive the B2C web flow to an authorization code and PKCE verifier."""
        verifier = _b64url(secrets.token_bytes(32))
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        params = {
            "p": _POLICY,
            "client_id": _CLIENT_ID,
            "nonce": secrets.token_urlsafe(24),
            "scope": _SCOPE,
            "response_type": "code",
            "prompt": "login",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": secrets.token_urlsafe(24),
            "ui_locales": "pl",
            # Already percent-encoded on purpose; ``urlencode`` encodes it once
            # more, which is exactly what the app sends.
            "redirect_uri": _REDIRECT_URI,
        }
        cookies: dict[str, str] = {}
        html = await self._browser_request(
            browser,
            "GET",
            yarl.URL(f"{_AUTHORIZE}?{urlencode(params)}", encoded=True),
            cookies,
        )
        match = re.search(
            r"SETTINGS\s*=\s*(\{.*?\})\s*;?\s*(?:</script>|$)", html, re.DOTALL
        )
        if not match:
            match = re.search(r"SETTINGS\s*=\s*(\{.*\})", html, re.DOTALL)
        try:
            settings = json.loads(match.group(1)) if match else {}
            csrf = settings["csrf"]
            trans_id = settings["transId"]
        except (ValueError, KeyError, AttributeError):
            # Changed markup is our problem to fix, not the user's password.
            raise GlsPlApiError("GLS Poland sign-in page was not understood") from None

        status_body = await self._browser_request(
            browser,
            "POST",
            self._raw_url(_SELF_ASSERTED, {"tx": trans_id, "p": _POLICY}),
            cookies,
            data={
                "request_type": "RESPONSE",
                "phoneNumber": phone,
                "password": password,
            },
            headers={
                "X-CSRF-TOKEN": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Origin": _B2C_HOST,
                "Referer": f"{_AUTHORIZE}?p={_POLICY}",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
        )
        try:
            verdict = json.loads(status_body)
        except ValueError:
            verdict = None
        status = verdict.get("status") if isinstance(verdict, dict) else None
        if status == _SELF_ASSERTED_REFUSED:
            raise GlsPlAuthError("GLS Poland rejected the credentials")
        if status != "200":
            raise GlsPlApiError("GLS Poland sign-in response was not understood")

        location = await self._browser_request(
            browser,
            "GET",
            self._raw_url(
                _CONFIRMED,
                {
                    "rememberMe": "false",
                    "csrf_token": csrf,
                    "tx": trans_id,
                    "p": _POLICY,
                },
            ),
            cookies,
            want_location=True,
        )
        code = parse_qs(urlsplit(location).query).get("code", [None])[0]
        if not code:
            # The credentials were already accepted above; this is a flow fault.
            raise GlsPlApiError("GLS Poland sign-in did not complete")
        return code, verifier

    @staticmethod
    def _raw_url(base: str, params: dict[str, str]) -> yarl.URL:
        """Keep B2C state values' ``=`` literal, as the app sends them."""
        query = "&".join(f"{k}={quote(v, safe='=')}" for k, v in params.items())
        return yarl.URL(f"{base}?{query}", encoded=True)

    @staticmethod
    def _collect_cookies(response: aiohttp.ClientResponse, jar: dict[str, str]) -> None:
        for hop in (*response.history, response):
            for header in hop.headers.getall("Set-Cookie", []):
                name, _, value = header.split(";", 1)[0].partition("=")
                if name.strip():
                    jar[name.strip()] = value.strip()

    async def _browser_request(
        self,
        browser: aiohttp.ClientSession,
        method: str,
        url: yarl.URL,
        cookies: dict[str, str],
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        want_location: bool = False,
    ) -> str:
        """One B2C web step, carrying the hand-kept cookies; body or Location."""
        sent = {"User-Agent": _USER_AGENT, **(headers or {})}
        if cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        send = browser.post if method == "POST" else browser.get
        async with (
            _guarded("GLS Poland sign-in request failed"),
            send(url, data=data, headers=sent, allow_redirects=False) as response,
        ):
            self._collect_cookies(response, cookies)
            if want_location:
                return response.headers.get("Location", "")
            return await response.text()

    # --- server-side session + parcel feed -----------------------------------

    def _api_headers(self, method: str, url: str, token: str) -> dict[str, str]:
        """The headers every myGLS API call carries."""
        return {
            "Authorization": f"Bearer {token}",
            "SessionId": self._session_id or "",
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            # The status maps match GLS's Polish wording.
            "Accept-Language": "pl",
            "Content-Type": "application/json",
            **_signed_headers(method, url),
        }

    async def _ensure_session(self, token: str) -> None:
        """Register the device session once so the API accepts the token."""
        if self._registered:
            return
        if self._session_id is None:
            self._session_id = str(uuid.UUID(bytes=secrets.token_bytes(16)))
        payload = {
            "deviceName": "Home Assistant (ha-gls)",
            "deviceType": "ANDROID",
            "sessionId": self._session_id,
        }
        headers = self._api_headers("POST", _SESSION_URL, token)
        async with (
            _guarded("GLS Poland session registration failed"),
            self._session.post(
                _SESSION_URL, json=payload, headers=headers, allow_redirects=False
            ) as response,
        ):
            status = response.status
        if status not in (200, 201, 204):
            raise GlsPlApiError(
                "GLS Poland session registration was rejected", status_code=status
            )
        self._registered = True
        if self._token_updated is not None:
            self._token_updated(self._state())

    async def async_get_parcels(self) -> dict:
        """Fetch the incoming feed, enriching each parcel with its details."""
        items: list[dict] = []
        total: int | None = None
        for page in range(_MAX_PAGES):
            body = await self._api_request(
                "GET",
                _FEED_URL,
                params={"page": page, "size": _PAGE_SIZE, "archive": "false"},
            )
            if not isinstance(body, dict):
                raise GlsPlApiError("GLS Poland returned an invalid parcel list")
            content = body.get("content")
            if not isinstance(content, list):
                raise GlsPlApiError("GLS Poland returned an invalid parcel page")
            items.extend(item for item in content if isinstance(item, dict))
            total = body.get("totalElements")
            if body.get("last") is True or not content:
                break
        tracked: set[str] = set()
        for item in items:
            uid = item.get("trackingUid")
            if isinstance(uid, str) and uid:
                tracked.add(uid)
                item[DETAILS_KEY] = await self._details_for(uid, item)
        # Forget parcels that left the feed, so the cache stays bounded.
        for uid in self._details_cache.keys() - tracked:
            del self._details_cache[uid]
            self._details_final.pop(uid, None)
        return {"items": items, "totalElements": total}

    async def _details_for(self, uid: str, item: dict) -> dict | None:
        """Details for one feed row; a delivered parcel's are fetched once.

        GLS asks integrations to fetch details only for parcels on the way.
        """
        delivered = item.get("progressBarIdent") == _DELIVERED_IDENT
        moment = item.get("stateDate")
        if (
            delivered
            and uid in self._details_final
            and self._details_final[uid] == moment
        ):
            return self._details_cache.get(uid)
        self._details_final.pop(uid, None)
        details, fresh = await self._fetch_details(uid)
        if delivered and fresh:
            self._details_final[uid] = moment
        return details

    async def _fetch_details(self, tracking_uid: str) -> tuple[dict | None, bool]:
        """Fetch one parcel's details and whether they are fresh.

        A transient failure reuses the last good ones.

        A failed sign-in is not transient: it propagates so the account goes to
        reauth rather than quietly losing every parcel's details. Nor is a
        rejection that survives the forced refresh: it fails the whole poll.
        """
        try:
            body = await self._api_request(
                "GET",
                f"{_DETAILS_URL}/{quote(tracking_uid, safe='')}",
                params={"archive": "false"},
            )
        except GlsPlAuthError:
            raise
        except GlsPlApiError as err:
            # A 401/403 that survived ``_api_request``'s one forced refresh is
            # the backend refusing the session, not a blip: fail the poll (an
            # ordinary UpdateFailed) rather than refresh again for every parcel.
            # A redirect is the gateway refusing the headers, no blip either.
            status = err.status_code
            if status in _REJECTED_STATUSES or (status and 300 <= status < 400):
                raise
            return self._details_cache.get(tracking_uid), False
        if not isinstance(body, dict):
            return self._details_cache.get(tracking_uid), False
        self._details_cache[tracking_uid] = body
        return body, True
