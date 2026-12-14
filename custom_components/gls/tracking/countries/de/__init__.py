"""GLS Germany: bearer ``POST`` transport, payload mapping and status map.

Built before any *in-transit* parcel was seen: only two *delivered* AWBs
have ever been captured, and both came back with
``latestStatusText: ""`` and no status field at all. So the
status map below is **derivation-first**, not enum-first: the enum table
has never been seen on the wire and is wired in only as a fallback layer, not
the primary mechanism. Every unconfirmed-data WARNING obligation is implemented in
full — that logging is how this branch gets corrected once a
real in-transit parcel is finally captured, without a second build session.

Germany needs its own nested package (rather than a flat ``tracking/countries/de.py``)
because it also needs a session/token lifecycle module with no NL
equivalent — see :mod:`.session`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

from ....const import (
    GLS_DE_RTT_SESSION_ID,
    GLS_DE_RTT_URL,
    GLS_DE_TRACKING_DETAIL_URL,
    GLS_DE_TRACKINGS_ADD_URL,
    HISTORY_MAX_EVENTS,
    TRACKING_URL,
    GlsApiError,
    GlsLiveRefusedError,
    ParcelStatus,
)
from ....delivery_window import is_pickup
from ....live_delivery import with_stops_away
from .session import GlsDeSession, GlsDeSessionError

_LOGGER = logging.getLogger(__name__)

_BERLIN = ZoneInfo("Europe/Berlin")

_NEW_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-gls/issues/new"
    "?template=unrecognised_status.yml"
)

# Pin one locale for the (never-used-for-logic) event text:
# `Accept-Language` changes `deliveryEvents[].description`, and mixing
# locales would make the one-shot `latestStatusText` pairing log noisier
# than it needs to be.
_ACCEPT_LANGUAGE = "de-DE"


# ---------------------------------------------------------------------------
# Transport — bearer POST/GET, no keyless route
# ---------------------------------------------------------------------------

# trackingReference -> parcelNumber, learned from the first successful add
# (POST -> 200). A repeat POST for an already-tracked parcel answers 409
# with no usable body, so later polls use GET-by-parcelNumber instead — one
# poll per parcel. Seeded from persisted state by the coordinator before
# every poll; a 409 without a known number is recovered from the
# instance's tracked list (see `_async_find_tracked_parcel_number`).
_known_parcel_numbers: dict[str, str] = {}


def _mentions_recaptcha(text: str, headers: Any) -> bool:
    """Whether a response body or headers mention reCAPTCHA."""
    if "recaptcha" in text.lower():
        return True
    return any(str(key).lower() == "x-recaptcha-token" for key in headers)


_recaptcha_warned = False


def _warn_recaptcha_once() -> None:
    """One-shot, loud warning: any mention of reCAPTCHA means the surface may close."""
    global _recaptcha_warned  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _recaptcha_warned:
        return
    _recaptcha_warned = True
    _LOGGER.warning(
        "GLS Germany's parcel backend response mentions reCAPTCHA — the "
        "guest-account surface may be closing. Open an issue: %s",
        _NEW_ISSUE_URL,
    )


async def _async_do_request(
    session: aiohttp.ClientSession,
    method: str,
    url: str,
    token: str,
    json_body: dict[str, Any] | None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """One HTTP call against the DE parcel backend; returns (body, status)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept-Language": _ACCEPT_LANGUAGE,
        **(extra_headers or {}),
    }
    async with session.request(
        method, url, headers=headers, json=json_body
    ) as response:
        text = await response.text()
        if _mentions_recaptcha(text, response.headers):
            _warn_recaptcha_once()
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = None
        return body, response.status


async def _async_request(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Request with the session's bearer, refreshing once on a 401.

    Never loops: one retry, then whatever the retry returned (success or
    not) is final.
    """
    token = await de_session.async_get_token()
    body, status = await _async_do_request(
        session, method, url, token, json_body, extra_headers
    )
    if status == 401:
        token = await de_session.async_handle_unauthorized()
        body, status = await _async_do_request(
            session, method, url, token, json_body, extra_headers
        )
    return body, status


# The live lookup is an extra; it must never hold up or fail the poll.
_RTT_TIMEOUT_SECONDS = 15


async def async_get_rtt_de(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    parcel_number: str,
) -> dict[str, Any] | None:
    """The real-time tracking answer for one parcel, or ``None`` without one.

    ``204`` is "no live data". Every failure is ``None`` too, with one debug
    line naming only the kind of failure: the answer is near the
    recipient's address, so nothing of it is ever logged. A 401 gets one token
    refresh and one retry, as in the GLS app; refused again, that token is
    not offered to the service until it has changed. A 401/403 raises
    ``GlsLiveRefusedError``.
    """
    url = GLS_DE_RTT_URL.format(parcel_number=quote(parcel_number, safe=""))
    headers = {"Accept": "application/json", "x-session-id": GLS_DE_RTT_SESSION_ID}
    try:
        async with asyncio.timeout(_RTT_TIMEOUT_SECONDS):
            token = await de_session.async_get_token()
            if token == de_session.rtt_refused_token:
                raise GlsLiveRefusedError(for_round=False)
            body, status = await _async_do_request(
                session, "GET", url, token, None, headers
            )
            if status == 401:
                # As the GLS app does: one token refresh, one retry.
                token = await de_session.async_handle_unauthorized(token)
                body, status = await _async_do_request(
                    session, "GET", url, token, None, headers
                )
                if status == 401:
                    de_session.rtt_refused_token = token
    except (aiohttp.ClientError, TimeoutError, GlsDeSessionError) as err:
        _LOGGER.debug("GLS Germany live tracking unavailable: %s", type(err).__name__)
        return None
    if status in (401, 403):
        _LOGGER.debug("GLS Germany live tracking refused the token (HTTP %s)", status)
        raise GlsLiveRefusedError(for_round=status == 403)
    if status == 200 and isinstance(body, dict):
        return body
    if status != 204:
        _LOGGER.debug("GLS Germany live tracking answered HTTP %s", status)
    return None


async def _async_add_parcel(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    tracking_reference: str,
    postal_code: str,
) -> dict[str, Any] | None:
    """``POST /api/v1/trackings`` — add-and-fetch for a not-yet-tracked parcel."""
    body, status = await _async_request(
        session,
        de_session,
        "POST",
        GLS_DE_TRACKINGS_ADD_URL,
        json_body={"trackingReference": tracking_reference, "postcode": postal_code},
    )
    if status == 200:
        return body
    if status == 404:
        # Semantic not-found (wrong number, or the check-digit variant the
        # backend can't resolve) — mirrors NL's 204 -> None.
        return None
    if status == 409:
        # Already tracked, and nothing in a 409 body identifies the parcel.
        # The instance's own tracked list does, while it is not archived.
        parcel_number = await _async_find_tracked_parcel_number(
            session, de_session, tracking_reference
        )
        if parcel_number is None:
            raise GlsApiError(status)
        return await _async_get_by_parcel_number(session, de_session, parcel_number)
    raise GlsApiError(status)


async def _async_find_tracked_parcel_number(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    tracking_reference: str,
) -> str | None:
    """``GET /api/v1/trackings`` — this instance's tracked list, searched by code.

    A user may have added the short ``parcelNumber`` rather than the
    ``trackingReference``: the add still answers 409 for it, so both match.
    """
    body, status = await _async_request(
        session, de_session, "GET", GLS_DE_TRACKINGS_ADD_URL
    )
    if status != 200 or not isinstance(body, dict):
        return None
    wanted = tracking_reference.strip().upper()
    for item in body.get("trackings") or []:
        if not isinstance(item, dict):
            continue
        parcel_number = str(item.get("parcelNumber") or "").strip()
        if not parcel_number:
            continue
        reference = str(item.get("trackingReference") or "").strip().upper()
        if wanted in (reference, parcel_number.upper()):
            return parcel_number
    return None


async def _async_get_by_parcel_number(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    parcel_number: str,
) -> dict[str, Any] | None:
    """``GET /api/v1/trackings/{parcelNumber}`` — the steady-state poll."""
    url = GLS_DE_TRACKING_DETAIL_URL.format(parcel_number=parcel_number)
    body, status = await _async_request(session, de_session, "GET", url)
    if status == 200:
        return body
    if status == 404:
        return None
    raise GlsApiError(status)


async def async_get_parcel_de(
    session: aiohttp.ClientSession,
    de_session: GlsDeSession,
    tracking_reference: str,
    postal_code: str,
) -> dict[str, Any] | None:
    """Fetch one DE parcel's tracking details.

    Adds the parcel on first use (``POST``, which returns the full body in
    the same response), then polls it by ``parcelNumber`` on every later
    call (``GET``) — a repeat ``POST`` only returns ``409`` with no body,
    and the inbox is not a reliable poll source.
    """
    known_parcel_number = _known_parcel_numbers.get(tracking_reference)
    if known_parcel_number is not None:
        body = await _async_get_by_parcel_number(
            session, de_session, known_parcel_number
        )
    else:
        body = await _async_add_parcel(
            session, de_session, tracking_reference, postal_code
        )

    if body is not None:
        parcel_number = body.get("parcelNumber")
        if parcel_number:
            _known_parcel_numbers[tracking_reference] = parcel_number
    return body


# ---------------------------------------------------------------------------
# Status mapping — derivation-first (maintainer decision, build past the gate)
# ---------------------------------------------------------------------------

# The account inbox's ``estimate`` status values; the anonymous routes carry no
# enum. Stage one of the precedence in ``map_parcel_status_de``: a collection
# point or return value beats ``deliveredAt``, any other value only fills in
# when the dates and flags leave the status open. Do NOT borrow the
# `rstt029` vocabulary: different mechanism, different
# strings (`OUT_FOR_DELIVERY` vs `INDELIVERY`).
_ENUM_MAP: dict[str, ParcelStatus] = {
    "OUT_FOR_DELIVERY": ParcelStatus.OUT_FOR_DELIVERY,
    "DELIVERED": ParcelStatus.DELIVERED,
    "NOT_DELIVERED": ParcelStatus.PROBLEM,
    "BLOCKED": ParcelStatus.PROBLEM,
    "UNKNOWN": ParcelStatus.UNKNOWN,
    # The finer ``estimate.updatedDeliveryStatus`` / ``deliveryStatus`` enum an
    # account's inbox rows carry; one member has been seen on the wire. A
    # parcel shop or locker handover is a collection point, not a person, so
    # those stay ``at_pickup_point`` until the ``PICKED_UP_FROM_*`` pair.
    "PREADVICE": ParcelStatus.REGISTERED,
    "ESTIMATE_AVAILABLE_SOON": ParcelStatus.IN_TRANSIT,
    "DELIVERY_IN_TWO_OR_MORE_DAYS__ESTIMATE_PENDING": ParcelStatus.IN_TRANSIT,
    "DELIVERY_IN_TWO_OR_MORE_DAYS__ESTIMATE_CONFIRMED": ParcelStatus.IN_TRANSIT,
    "DELIVERY_IN_ONE_DAY": ParcelStatus.IN_TRANSIT,
    "DELIVERY_TODAY": ParcelStatus.OUT_FOR_DELIVERY,
    "DELIVERED_TO_RECIPIENT": ParcelStatus.DELIVERED,
    "DELIVERED_TO_NEIGHBOR": ParcelStatus.DELIVERED,
    "DELIVERED_TO_LETTERBOX": ParcelStatus.DELIVERED,
    "DELIVERED_TO_DROPOFF": ParcelStatus.DELIVERED,
    "DELIVERED_TO_PARCEL_SHOP": ParcelStatus.AT_PICKUP_POINT,
    "DELIVERED_TO_PARCEL_LOCKER": ParcelStatus.AT_PICKUP_POINT,
    "PICKED_UP_FROM_SHOP": ParcelStatus.DELIVERED,
    "PICKED_UP_FROM_LOCKER": ParcelStatus.DELIVERED,
    "DELIVERY_FINALIZED": ParcelStatus.DELIVERED,
    "DELIVERY_UNSUCCESSFUL": ParcelStatus.PROBLEM,
    "DELIVERY_DECLINED_BY_CONSIGNEE": ParcelStatus.PROBLEM,
    "DELIVERY_CANCELLED": ParcelStatus.PROBLEM,
    "COULD_NOT_BE_DELIVERED_TO_OCCUPIED_PARCEL_LOCKER": ParcelStatus.PROBLEM,
    "DELIVERY_SENT_BACK_TO_WAREHOUSE": ParcelStatus.RETURNING,
    "RETURNED_TO_DEPOT_FOR_PICKUP": ParcelStatus.AT_PICKUP_POINT,
    "RETURNED_TO_PARCEL_SHOP_FOR_PICKUP": ParcelStatus.AT_PICKUP_POINT,
}

# States ``deliveredAt`` must not override: it can be set when a parcel reaches
# a collection point or goes back, and neither is a delivery to the recipient.
_NOT_OVERRIDDEN_BY_DELIVERED_AT = frozenset(
    {ParcelStatus.AT_PICKUP_POINT, ParcelStatus.RETURNING}
)

# `raw_status` texts whose meaning a user confirmed against the GLS app.
# Matched exactly and only in the pinned `de-DE` locale; never extended by
# translation or substring, since unseen wording must stay `unknown` and
# keep reaching the pairing log.
_STATUS_TEXT_MAP: dict[str, ParcelStatus] = {
    "Das Paket wird voraussichtlich im Laufe des Tages zugestellt.": (
        ParcelStatus.OUT_FOR_DELIVERY
    ),
    "Die Paketdaten wurden im GLS IT-System erfasst; das Paket wurde noch "
    "nicht an GLS übergeben.": ParcelStatus.REGISTERED,
    "Das Paket wurde durch GLS übernommen.": ParcelStatus.IN_TRANSIT,
    "Das Paket ist im Paketzentrum eingetroffen.": ParcelStatus.IN_TRANSIT,
    "Das Paket wurde erfolgreich zugestellt.": ParcelStatus.DELIVERED,
}

# A `DELIVERED_TO_*` member mentioning one of these is the ParcelShop variant
# (still awaiting collection); the exact member names were never fully
# recovered, so this matches by substring rather than an exact set.
_SHOP_HINTS = ("SHOP", "PARCELSHOP", "PICKUP")
_HANDOVER_HINTS = ("NEIGHBOUR", "NEIGHBOR", "DEPOSIT")

_unmapped_enum_logged: set[str] = set()
_unmapped_delivered_to_logged: set[str] = set()
_status_text_pairs_logged: set[str] = set()
_unexpected_keys_logged: set[str] = set()
_time_frame_type_logged = False


def _warn_unmapped_enum(value: str) -> None:
    """One-shot warning for a DE status enum value outside the known table."""
    if value in _unmapped_enum_logged:
        return
    _unmapped_enum_logged.add(value)
    _LOGGER.warning(
        "Unrecognised GLS Germany status value — help us map it. Open an "
        "issue and paste this line: %s\n  value=%s → reported as 'unknown'",
        _NEW_ISSUE_URL,
        value,
    )


def _warn_unmapped_delivered_to(value: str) -> None:
    """One-shot warning for a DELIVERED_TO_* member the shop/neighbour branch misses."""
    if value in _unmapped_delivered_to_logged:
        return
    _unmapped_delivered_to_logged.add(value)
    _LOGGER.warning(
        "Unrecognised GLS Germany DELIVERED_TO_* member — help us classify "
        "it as a shop handover or a direct one. Open an issue and paste "
        "this line: %s\n  value=%s → reported as 'delivered'",
        _NEW_ISSUE_URL,
        value,
    )


def _warn_status_text_pairing(raw_status: str | None, status: ParcelStatus) -> None:
    """Log every distinct canonical ``raw_status`` once, paired with the inferred status.

    ``raw_status`` is ``latestStatusText``, falling back to the newest
    ``deliveryEvents[].description`` when that's empty — the canonical
    mapping, in which the fallback is not optional. This is the only
    mechanism that will ever build a real DE
    status vocabulary, since no in-transit capture exists yet.
    """
    key = repr(raw_status)
    if key in _status_text_pairs_logged:
        return
    _status_text_pairs_logged.add(key)
    _LOGGER.warning(
        "GLS Germany raw_status/status pairing seen for the first "
        "time — please tell us what the GLS app showed at this moment. "
        "Open an issue: %s\n  raw_status=%s → inferred status=%s",
        _NEW_ISSUE_URL,
        key,
        status,
    )


_KNOWN_TOP_LEVEL_KEYS = {
    # Captured on the wire 2026-08-10:
    "id",
    "trackingReference",
    "parcelNumber",
    "name",
    "parcelIcon",
    "deliveryDirection",
    "deliveredAt",
    "latestStatusText",
    "unlocked",
    "archived",
    "hasDeliveryAttemptFailed",
    "updatedAt",
    "addedAt",
    "deliveryEvents",
    # Dex-reconstructed, mostly never captured — still "known" (expected once
    # `unlocked`/in-transit), so these do not warn.
    # `isInternational` is the exception: captured 2026-08-16 alongside
    # `international` (both `false`) — a real key after all, just not the
    # one the 2026-08-11 signal was about.
    "trackId",
    "isInternational",
    "additionalIds",
    "realTimeTrackingInformation",
    "depotInformation",
    "shopInformation",
    "consigneeInformation",
    "senderInformation",
    # Reported via this WARNING itself (ha-gls#2, 2026-08-11/13) — key names
    # and types only, no captured values.
    # `international` is the real name the dex guess `isInternational` above
    # got wrong. `recipientName` is mapped into `receiver` (see
    # `_receiver_name`); the rest are silenced only to stop the per-restart
    # noise on a known-real DE parcel, still unmapped:
    "failedDeliveryAttempt",
    "isEvDelivery",
    "recipientName",
    "pickedUpFromDepot",
    "international",
    # Fifth real capture, 2026-08-16 (a full delivered payload, not just a
    # WARNING-log line): confirmed `isInternational` co-occurs with
    # `international` as its own distinct key (both `false`) — the "wrong
    # dex name" note above is corrected to "an *additional* real key", not a
    # replacement. Also surfaced one genuinely new field, still only ever
    # seen `null`:
    "changeDeliveryUrl",
    # Reported via this WARNING (ha-gls#24), key names and types only:
    "hasAIRerouted",
    "unlockKey",
}


def _warn_unexpected_top_level_keys(
    raw: dict, known_extra: frozenset[str] = frozenset()
) -> None:
    """One-shot-per-key warning for a ``TrackingDetailsDto`` key outside the known set.

    This is how the status enum's own field name — never observed on the
    wire — would eventually be discovered: it would show up here first.
    ``path: type`` lines only, safe to paste into a public issue.
    """
    for key, value in raw.items():
        if (
            key in _KNOWN_TOP_LEVEL_KEYS
            or key in known_extra
            or key in _unexpected_keys_logged
        ):
            continue
        _unexpected_keys_logged.add(key)
        _LOGGER.warning(
            "GLS Germany response has an unrecognised top-level field — "
            "help us map it. Open an issue and paste this line: %s\n"
            "  %s: %s",
            _NEW_ISSUE_URL,
            key,
            type(value).__name__,
        )


def _warn_time_frame_type(value: Any) -> None:
    """Log ``realTimeTrackingInformation.timeFrame``'s first-ever value/type once.

    Decides whether DE has an ETA at all. Inventing a window from a prose
    string is forbidden, so this is observational only, never parsed into ``planned_from``/``planned_to``.
    """
    global _time_frame_type_logged  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _time_frame_type_logged:
        return
    _time_frame_type_logged = True
    _LOGGER.warning(
        "GLS Germany returned a realTimeTrackingInformation.timeFrame for "
        "the first time — please tell us what it looked like. Open an "
        "issue: %s\n  type=%s value=%r",
        _NEW_ISSUE_URL,
        type(value).__name__,
        value,
    )


def _map_delivered_to_variant(value: str) -> ParcelStatus:
    """``DELIVERED_TO_*`` → ``delivered``, except a shop variant → ``at_pickup_point``.

    The exact member names were never fully recovered — match by
    whether the member mentions a shop/pickup point or a neighbour/deposit
    handover, and warn on one that fits neither so it gets reported. A
    `DELIVERED_TO_*` prefix always means *some* handover happened, so an
    unrecognised member still defaults to `delivered` rather than `unknown`.
    """
    if any(hint in value for hint in _SHOP_HINTS):
        return ParcelStatus.AT_PICKUP_POINT
    if any(hint in value for hint in _HANDOVER_HINTS):
        return ParcelStatus.DELIVERED
    _warn_unmapped_delivered_to(value)
    return ParcelStatus.DELIVERED


def _map_enum_de(value: str) -> ParcelStatus | None:
    """Map one DE status enum value."""
    mapped = _ENUM_MAP.get(value)
    if mapped is not None:
        return mapped
    if value.startswith("DELIVERED_TO_"):
        return _map_delivered_to_variant(value)
    _warn_unmapped_enum(value)
    return None


def map_parcel_status_de(
    enum_value: str | None,
    *,
    delivered_at: str | None,
    has_delivery_attempt_failed: bool,
    raw_status: str | None = None,
) -> ParcelStatus:
    """Map a DE parcel to a canonical status.

    Anonymous responses carry no status enum, so the dates and flags decide
    there. An account row's enum can say what they cannot: ``deliveredAt`` is
    also stamped when a parcel reaches a collection point or goes back, so
    precedence is::

        1. enum says at_pickup_point / returning  -> that (beats delivered_at)
        2. delivered_at is not None               -> delivered
        3. has_delivery_attempt_failed            -> problem
        4. any other enum value                   -> that
        5. a confirmed raw_status text            -> that
        6. otherwise                              -> unknown
    """
    mapped_enum = _map_enum_de(enum_value) if enum_value else None
    if mapped_enum in _NOT_OVERRIDDEN_BY_DELIVERED_AT:
        return mapped_enum
    if delivered_at is not None:
        return ParcelStatus.DELIVERED
    if has_delivery_attempt_failed:
        return ParcelStatus.PROBLEM
    if mapped_enum is not None:
        return mapped_enum
    if raw_status:
        mapped = _STATUS_TEXT_MAP.get(raw_status.strip())
        if mapped is not None:
            return mapped
    return ParcelStatus.UNKNOWN


# ---------------------------------------------------------------------------
# Payload mapping
# ---------------------------------------------------------------------------


def _parse_de_timestamp(value: str | None) -> str | None:
    """Parse a DE ``"%Y-%m-%d %H:%M:%S"`` timestamp into a canonical ISO string.

    DE timestamps carry no timezone (a space, not a ``T``); they are German
    wall-clock time, so the result gets Berlin's offset and the generic list
    helpers (``sort_parcels_by_ts``, the delivered-retention filter) sort it
    correctly. Never hand the raw string to a naive ISO parser — it isn't one.
    """
    if not value:
        return None
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_BERLIN)
    except ValueError:
        return None
    return dt.isoformat()


def _sender_name(raw: dict) -> str | None:
    """Best-effort sender name — ``senderInformation``'s sub-shape is unverified.

    The parcel's top-level ``name`` comes last: GLS fills it with the shipper
    (ha-gls#38), but the user can rename the parcel in the GLS app.
    """
    info = raw.get("senderInformation")
    if isinstance(info, dict):
        name = info.get("name")
        if name:
            return name
    real_time = raw.get("realTimeTrackingInformation")
    if isinstance(real_time, dict) and real_time.get("senderName"):
        return real_time["senderName"]
    label = raw.get("name")
    if isinstance(label, str) and label.strip():
        return label.strip()
    return None


def _receiver_name(raw: dict) -> str | None:
    """Best-effort receiver name.

    ``recipientName`` is a confirmed real top-level key (ha-gls#2,
    2026-08-11/13 WARNING log) — only ever seen ``null`` so far, but a flat
    string field. Prefer it over ``consigneeInformation``, whose nested shape
    is still dex-only and has never once appeared on the wire.
    """
    name = raw.get("recipientName")
    if name:
        return name
    info = raw.get("consigneeInformation")
    if isinstance(info, dict):
        return info.get("name")
    return None


def _pickup(raw: dict) -> tuple[bool, str | None]:
    """Best-effort pickup / pickup_point from ``shopInformation``."""
    shop = raw.get("shopInformation")
    if isinstance(shop, dict):
        return True, shop.get("name")
    if isinstance(shop, str) and shop:
        return True, shop
    return False, None


def _build_history_de(
    events: list[dict], *, max_events: int = HISTORY_MAX_EVENTS
) -> list[dict]:
    """Build the canonical ``history`` from DE's ``deliveryEvents`` (already oldest-first).

    ``status`` is intentionally always ``None`` — ``at_pickup_point`` must
    never be inferred from event description text: it is localized by ``Accept-Language`` and would break the moment the locale
    changes. ``raw_status`` is the event's own ``description``.
    """
    entries: list[dict] = []
    for event in events:
        timestamp = _parse_de_timestamp(event.get("occurrenceDateTime"))
        if timestamp is None:
            continue
        entries.append(
            {
                "timestamp": timestamp,
                "status": None,
                "raw_status": event.get("description"),
            }
        )
    return entries[-max_events:]


def normalize_parcel_de(
    raw: dict,
    *,
    postal_code: str | None = None,
    country: str = "DE",
    include_history: bool = False,
    parcel_no: str | None = None,
    status_enum: str | None = None,
    known_keys: frozenset[str] = frozenset(),
) -> dict:
    """Return a carrier-agnostic parcel dict for a DE ``TrackingDetailsDto``.

    ``status_enum`` is the account inbox's ``estimate`` status, which the
    anonymous routes never carry; ``known_keys`` are top-level keys only that
    source sends, so they are not reported as unexpected.

    A payload without ``trackingReference`` is the coordinator's pending
    placeholder for a parcel GLS does not know yet, not a GLS response: it
    takes its barcode from ``parcel_no`` and stays out of the field and
    pairing warnings.

    ``weight``/``dimensions`` are always ``None`` — not in the DTO (captured,
    confirmed absent — a visible regression from NL, named in the release
    notes). No top-level field of the anonymous routes carries the status
    enum, so the manual transport leaves ``status_enum`` unset.
    """
    is_payload = "trackingReference" in raw
    if is_payload:
        _warn_unexpected_top_level_keys(raw, known_keys)

    real_time = raw.get("realTimeTrackingInformation")
    if isinstance(real_time, dict) and "timeFrame" in real_time:
        _warn_time_frame_type(real_time.get("timeFrame"))

    # Canonical mapping: latestStatusText, else the newest
    # deliveryEvents[].description — the fallback is not optional. Two
    # captures had latestStatusText == "" (raw_status came out None with no
    # fallback, a bug); a third real capture (2026-08-11) had it non-empty,
    # which is what exposed the missing fallback.  deliveryEvents is
    # newest-first on the wire at this point (reversal for `history` happens
    # below), so [0] is the newest entry.
    raw_status = raw.get("latestStatusText") or None
    if raw_status is None:
        events_newest_first = raw.get("deliveryEvents") or []
        if events_newest_first:
            raw_status = events_newest_first[0].get("description")

    delivered_at = _parse_de_timestamp(raw.get("deliveredAt"))
    has_delivery_attempt_failed = bool(raw.get("hasDeliveryAttemptFailed"))
    status = map_parcel_status_de(
        status_enum,
        delivered_at=delivered_at,
        has_delivery_attempt_failed=has_delivery_attempt_failed,
        raw_status=raw_status,
    )
    if is_payload and (raw_status or "").strip() not in _STATUS_TEXT_MAP:
        _warn_status_text_pairing(raw_status, status)

    events = list(raw.get("deliveryEvents") or [])
    events.reverse()  # newest-first on the wire -> oldest-first canonical
    history = _build_history_de(events) if include_history else None

    shop_flag, pickup_point = _pickup(raw)
    pickup = is_pickup(shop_flag, status)

    barcode = raw.get("trackingReference") or parcel_no
    parcel_number = raw.get("parcelNumber") or barcode
    url = TRACKING_URL.format(parcel_no=parcel_number) if parcel_number else None

    return {
        "carrier": "GLS",
        "barcode": barcode,
        "sender": _sender_name(raw),
        "receiver": _receiver_name(raw),
        "contents": None,
        "status": status,
        "raw_status": raw_status,
        "delivered": status is ParcelStatus.DELIVERED,
        "delivered_at": delivered_at if status is ParcelStatus.DELIVERED else None,
        "planned_from": None,
        "planned_to": None,
        "pickup": pickup,
        "pickup_point": pickup_point if pickup else None,
        "url": url,
        "weight": None,
        "dimensions": None,
        "history": history,
        "raw": with_stops_away(raw, "realTimeTrackingInformation", "position", status),
    }


__all__ = [
    "GlsDeSession",
    "async_get_parcel_de",
    "async_get_rtt_de",
    "map_parcel_status_de",
    "normalize_parcel_de",
]
