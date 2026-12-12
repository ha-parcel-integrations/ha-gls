"""One German GLS account's sign-in and renewable session.

Germany authenticates through the same Azure AD B2C tenant as Poland, under
its own policy: an OAuth authorization-code + PKCE flow that the mobile app
drives through a hidden web view. We reproduce it headlessly — fetch the
authorize page, read its ``csrf``/``transId``, post the email and password to
``SelfAsserted``, follow ``confirmed`` to the authorization code and exchange
it at the token endpoint. The refresh token lives 90 days, rotates on every
refresh, and is all we persist.

The B2C access token itself is the bearer the parcel backend accepts, so there
is no further session to register. The integration only reads: the inbox, and
the account's email addresses, to tell whether automatic tracking can find
anything at all.

The B2C browser flow runs on a throwaway, cookie-isolated client session: its
anti-forgery cookies carry a ``|`` in their names, which the shared Home
Assistant cookie jar drops, and the ``tx``/``csrf_token`` query values must be
sent with a literal ``=`` rather than ``%3D``. Both quirks stay contained here.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import AsyncIterator, Callable
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import aiohttp
import yarl

from ....const import (
    CONF_ACCOUNT_REFRESH_TOKEN,
    CONF_ACCOUNT_UID,
    GLS_DE_RTT_SESSION_ID,
    GLS_DE_RTT_URL,
    GLS_DE_TRACKINGS_ADD_URL,
    GlsLiveRefusedError,
)
from ...errors import GlsAccountApiError, GlsAccountAuthError

_LOGGER = logging.getLogger(__name__)

_NEW_ISSUE_URL = "https://github.com/ha-parcel-integrations/ha-gls/issues/new"

_B2C_HOST = "https://login.gls-group.net"
_POLICY = "B2C_1A_PROD_DE_DF_SOCIAL_DEFAULT"
_BASE = f"{_B2C_HOST}/login.gls-group.net/{_POLICY}"
_CLIENT_ID = "b990fae6-1647-426b-b0a9-d51fcfed4fc8"
# MSAL registers the signature hash already percent-encoded, so the literal
# redirect URI contains a %3D; normal encoding sends it as %253D, which is
# exactly what the app does.
_REDIRECT_URI = "msauth://com.gls.glsappde.consumer/ulmVfvzqq5hHvhon9Kh4lu9Esy8%3D"
_API_SCOPE = "https://glsgroup.onmicrosoft.com/1635def9-6f7b-4720-be2d-7b49f8298756"
_SCOPE = f"openid offline_access {_API_SCOPE}/GLSAPP-READ {_API_SCOPE}/GLSAPP-WRITE"
_AUTHORIZE = f"{_BASE}/oauth2/v2.0/authorize"
_SELF_ASSERTED = f"{_BASE}/SelfAsserted"
_CONFIRMED = f"{_BASE}/api/CombinedSigninAndSignup/confirmed"
_TOKEN = f"{_BASE}/oauth2/v2.0/token"

_INBOX_URL = GLS_DE_TRACKINGS_ADD_URL
_ADDRESSES_URL = f"{GLS_DE_TRACKINGS_ADD_URL}/auto-discovery/email-addresses"

_APP_UA = "Home Assistant"
# The manual German route pins this too, so event wording stays one language.
_ACCEPT_LANGUAGE = "de-DE"

_MAX_BODY_BYTES = 4 * 1024 * 1024
_TIMEOUT = 20
# The session-state key, and the ``entry.data`` key, holding the sign-in email.
LOGIN_FIELD = "email"
_REFRESH_MARGIN = 60
_PAGE_SIZE = 50
_MAX_PAGES = 40
_page_cap_logged = False
_REJECTED_STATUSES = (401, 403)
# ``SelfAsserted`` answers 200 with a JSON ``status``: "200" accepts the
# credentials and "400" is B2C's credential-validation refusal. Any other
# value — throttling, a server fault — is transient and must not send the user
# to reauth.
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

# EmailStatusDto: the app knows these two only; anything else is not verified.
_ADDRESS_STATUSES = frozenset({"UNVERIFIED", "VERIFIED"})
_unseen_address_statuses_logged: set[str] = set()
_address_shape_logged = False


class GlsDeAccountApiError(GlsAccountApiError):
    """A transient German account request or invalid response."""


class GlsDeAccountAuthError(GlsDeAccountApiError, GlsAccountAuthError):
    """The German account needs the user to sign in again."""


@contextlib.asynccontextmanager
async def _guarded(failure: str) -> AsyncIterator[None]:
    """Bound one request in time and turn transport faults into ``failure``."""
    try:
        async with asyncio.timeout(_TIMEOUT):
            yield
    except (aiohttp.ClientError, TimeoutError):
        raise GlsDeAccountApiError(failure) from None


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
    value = data.get(claim) if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def has_verified_address(body: Any) -> bool | None:
    """Whether the email-address list holds a ``VERIFIED`` entry.

    A body that is not the expected list of ``{status}`` objects is "unknown"
    (``None``) and logs one WARNING, so a drifted shape never raises a setup
    hint or Repairs issue. A status outside the known enum counts as not
    verified with its own WARNING: the shape was reconstructed from the app,
    never read off a populated account. Addresses themselves are never logged.
    """
    global _address_shape_logged  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
        if not _address_shape_logged:
            _address_shape_logged = True
            _LOGGER.warning(
                "GLS Germany returned an email-address list in a shape this "
                "integration does not know (%s) — whether an address is "
                "verified is treated as unknown. Open an issue: %s",
                type(body).__name__,
                _NEW_ISSUE_URL,
            )
        return None
    verified = False
    for item in body:
        status = item.get("status")
        if status == "VERIFIED":
            verified = True
        elif (not isinstance(status, str) or status not in _ADDRESS_STATUSES) and repr(
            status
        )[:40] not in _unseen_address_statuses_logged:
            _unseen_address_statuses_logged.add(repr(status)[:40])
            _LOGGER.warning(
                "GLS Germany returned an unrecognised email-address status "
                "(%s) — it is treated as not verified. Open an issue: %s",
                repr(status)[:40],
                _NEW_ISSUE_URL,
            )
    return verified


class GlsDeAccountSession:
    """Own one account's B2C tokens and read its inbox."""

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
        # Learned at sign-in only; a restored session leaves the stored email
        # alone, because ``persisted_state`` never overwrites with an empty one.
        self.email: str | None = None
        self.refresh_token = refresh_token
        self._token_updated = token_updated
        self._access_token: str | None = None
        self._expires_at = 0.0
        # The token the live lookup refused even after a refresh: not offered
        # to it again until the token has changed.
        self._rtt_refused_token: str | None = None
        # The statuses of the last email-address list read, never the
        # addresses: diagnostics show them, the list is otherwise invisible.
        self.address_statuses: list[str | None] | None = None
        self._lock = asyncio.Lock()

    def _state(self) -> dict[str, str]:
        """Return only what the owner must persist across restarts."""
        return {
            CONF_ACCOUNT_UID: self.uid or "",
            LOGIN_FIELD: self.email or "",
            CONF_ACCOUNT_REFRESH_TOKEN: self.refresh_token or "",
        }

    # --- low-level request helpers -------------------------------------------

    async def _read_json(self, response: aiohttp.ClientResponse) -> Any:
        """Read a bounded JSON body, or None when it is not JSON."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(16384):
            size += len(chunk)
            if size > _MAX_BODY_BYTES:
                raise GlsDeAccountApiError("GLS Germany response is too large")
            chunks.append(chunk)
        try:
            return json.loads(b"".join(chunks))
        except (ValueError, UnicodeError):
            return None

    async def _api_request(
        self, url: str, *, extra_headers: dict[str, str] | None = None, **kwargs: Any
    ) -> Any:
        """One authenticated GET, refreshing a rejected token once."""
        token = await self.async_get_token()
        try:
            return await self._raw_api(url, token, extra_headers, **kwargs)
        except GlsDeAccountApiError as err:
            if err.status_code not in _REJECTED_STATUSES:
                raise
        token = await self.async_get_token(rejected_token=token)
        return await self._raw_api(url, token, extra_headers, **kwargs)

    async def _raw_api(
        self,
        url: str,
        token: str,
        extra_headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Issue one read-only request with the bearer."""
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": _APP_UA,
            "Accept": "application/json",
            "Accept-Language": _ACCEPT_LANGUAGE,
            **(extra_headers or {}),
        }
        async with (
            _guarded("GLS Germany request failed"),
            self._session.get(
                url, headers=headers, allow_redirects=False, **kwargs
            ) as response,
        ):
            status = response.status
            body = await self._read_json(response)
        if status != 200:
            raise GlsDeAccountApiError(
                "GLS Germany request was rejected", status_code=status
            )
        return body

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
                raise GlsDeAccountAuthError("GLS Germany sign-in is required")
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
            raise GlsDeAccountApiError("GLS Germany returned no access token")
        uid = _jwt_claim(access, "sub")
        if uid is None:
            raise GlsDeAccountApiError("GLS Germany token carried no identity")
        if self.uid is not None and uid != self.uid:
            raise GlsDeAccountAuthError("GLS Germany session identity changed")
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

        Home Assistant's shared cookie jar keeps B2C's SSO cookie and sends it
        back; with it attached, a valid refresh token was seen to get B2C's
        HTML exception page, status 200, on every try until Home Assistant
        restarted. The app sends no cookies to this endpoint, so neither do we.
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
            _guarded("GLS Germany token request failed"),
            client.post(
                _TOKEN,
                data=data,
                headers={"User-Agent": _APP_UA, "Accept": "*/*"},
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
            # serves its HTML exception page this way). Only the content type
            # is logged — the body may hold tokens.
            _LOGGER.debug(
                "GLS Germany token endpoint answered 200 with %s, not JSON",
                content_type,
            )
            raise GlsDeAccountApiError("GLS Germany token response was not readable")
        code = body.get("error") if isinstance(body, dict) else None
        if isinstance(code, str) and code in _AUTH_ERROR_CODES:
            raise GlsDeAccountAuthError("GLS Germany credentials were rejected")
        raise GlsDeAccountApiError(
            "GLS Germany token request was rejected", status_code=status
        )

    # --- interactive sign-in (Azure AD B2C) ----------------------------------

    async def async_login(self, email: str, password: str) -> dict[str, str]:
        """Sign in with email and password; never retain the password."""
        async with self._lock:
            jar = aiohttp.DummyCookieJar()
            async with aiohttp.ClientSession(cookie_jar=jar) as browser:
                code, verifier = await self._b2c_authorize(browser, email, password)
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
            except GlsDeAccountAuthError:
                # SelfAsserted already accepted the credentials; a refused code
                # exchange (PKCE, a reused code) is a flow fault, not a password.
                raise GlsDeAccountApiError(
                    "GLS Germany sign-in did not complete"
                ) from None
            self.email = email
            self._apply_tokens(body)
            return self._state()

    async def _b2c_authorize(
        self, browser: aiohttp.ClientSession, email: str, password: str
    ) -> tuple[str, str]:
        """Drive the B2C web flow to an authorization code and PKCE verifier."""
        verifier = _b64url(secrets.token_bytes(32))
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        params = {
            "client_id": _CLIENT_ID,
            "nonce": secrets.token_urlsafe(24),
            "scope": _SCOPE,
            "response_type": "code",
            "prompt": "login",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": secrets.token_urlsafe(24),
            "ui_locales": "de",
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
            raise GlsDeAccountApiError(
                "GLS Germany sign-in page was not understood"
            ) from None

        status_body = await self._browser_request(
            browser,
            "POST",
            self._raw_url(_SELF_ASSERTED, {"tx": trans_id, "p": _POLICY}),
            cookies,
            data={
                "request_type": "RESPONSE",
                "signInName": email,
                "password": password,
            },
            headers={
                "X-CSRF-TOKEN": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Origin": _B2C_HOST,
                "Referer": _AUTHORIZE,
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
        )
        try:
            verdict = json.loads(status_body)
        except ValueError:
            verdict = None
        status = verdict.get("status") if isinstance(verdict, dict) else None
        if status == _SELF_ASSERTED_REFUSED:
            raise GlsDeAccountAuthError("GLS Germany rejected the credentials")
        if status != "200":
            raise GlsDeAccountApiError(
                "GLS Germany sign-in response was not understood"
            )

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
            raise GlsDeAccountApiError("GLS Germany sign-in did not complete")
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
        sent = {"User-Agent": _APP_UA, **(headers or {})}
        if cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        send = browser.post if method == "POST" else browser.get
        async with (
            _guarded("GLS Germany sign-in request failed"),
            send(url, data=data, headers=sent, allow_redirects=False) as response,
        ):
            self._collect_cookies(response, cookies)
            if want_location:
                return response.headers.get("Location", "")
            return await response.text()

    # --- inbox and verified addresses ----------------------------------------

    async def async_get_parcels(self) -> dict:
        """Fetch every inbox page; the feed gate checks the count it states."""
        items: list[Any] = []
        total: int | None = None
        for page in range(_MAX_PAGES):
            body = await self._api_request(
                _INBOX_URL, params={"page": page, "size": _PAGE_SIZE}
            )
            info = body.get("pageInfo") if isinstance(body, dict) else None
            rows = body.get("trackings") if isinstance(body, dict) else None
            if not isinstance(info, dict) or not isinstance(rows, list):
                raise GlsDeAccountApiError(
                    "GLS Germany returned an invalid parcel page"
                )
            items.extend(rows)
            total = info.get("totalElements")
            pages = info.get("totalPages")
            if not rows or type(pages) is not int or page + 1 >= pages:
                break
        else:
            global _page_cap_logged  # noqa: PLW0603 - module-level one-shot flag, reset by tests
            if not _page_cap_logged:
                _page_cap_logged = True
                _LOGGER.warning(
                    "GLS Germany inbox has more than %d pages of %d parcels; "
                    "the list is treated as incomplete",
                    _MAX_PAGES,
                    _PAGE_SIZE,
                )
        return {"items": items, "totalElements": total}

    async def async_get_live(self, parcel_number: str) -> dict | None:
        """The real-time tracking answer for one parcel, or ``None`` without one.

        The inbox rows carry no live block, so a parcel out for delivery is
        looked up here, with the account's own token. ``204`` and every
        failure are ``None``: the lookup is an extra and never fails the poll,
        and nothing of the answer is logged (it is near the address). A 401 gets
        one token refresh and one retry, as in the GLS app; refused again,
        that token is not offered to the service until it has changed. A
        401/403 raises ``GlsLiveRefusedError``.
        """
        url = GLS_DE_RTT_URL.format(parcel_number=quote(parcel_number, safe=""))
        headers = {"x-session-id": GLS_DE_RTT_SESSION_ID}
        try:
            token = await self.async_get_token()
            if token == self._rtt_refused_token:
                raise GlsLiveRefusedError(for_round=False)
            try:
                body = await self._raw_api(url, token, headers)
            except GlsDeAccountApiError as err:
                if err.status_code != 401:
                    raise
                # As the GLS app does: one token refresh, one retry.
                token = await self.async_get_token(rejected_token=token)
                try:
                    body = await self._raw_api(url, token, headers)
                except GlsDeAccountApiError as again:
                    if again.status_code == 401:
                        self._rtt_refused_token = token
                    raise
        except GlsDeAccountApiError as err:
            if err.status_code in (401, 403):
                _LOGGER.debug(
                    "GLS Germany live tracking refused the token (HTTP %s)",
                    err.status_code,
                )
                raise GlsLiveRefusedError(for_round=err.status_code == 403) from None
            if err.status_code != 204:
                _LOGGER.debug(
                    "GLS Germany live tracking unavailable (HTTP %s)", err.status_code
                )
            return None
        return body if isinstance(body, dict) else None

    async def async_has_verified_address(self) -> bool | None:
        """Whether the account has a verified email address; ``None`` if unknown.

        A failed request is "unknown", never "no address": the caller must not
        raise a setup hint or a Repairs issue for a network blip.
        """
        try:
            body = await self._api_request(_ADDRESSES_URL)
        except GlsDeAccountApiError:
            self.address_statuses = None
            return None
        verified = has_verified_address(body)
        self.address_statuses = (
            None
            if verified is None
            else [
                status[:40] if isinstance(status := item.get("status"), str) else None
                for item in body
            ]
        )
        return verified
