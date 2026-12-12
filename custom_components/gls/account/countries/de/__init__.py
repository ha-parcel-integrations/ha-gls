"""Canonical parcels from the German GLS account inbox.

The inbox (``GET /api/v1/trackings``) lists the parcels GLS found for the
account's verified email addresses, in the same shape the anonymous routes
answer with plus an ``estimate`` block that carries the status enum. Status,
history and pickup therefore go through ``tracking/countries/de/`` — one map,
not two — and this module only validates the feed, reads ``estimate`` and
keeps what the account adds out of ``raw``.

The row shape was reconstructed, not read off an account with parcels: a shape
or value that is not recognised logs one WARNING and the parcel still
publishes with what could be read.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ....live_delivery import with_stops_away
from ....tracking.countries.de import normalize_parcel_de
from ...errors import GlsAccountFeedError
from ...feed import complete_items
from ...normalize import scrub
from .session import GlsDeAccountSession

if TYPE_CHECKING:
    from .. import AccountSession

_LOGGER = logging.getLogger(__name__)

_NEW_ISSUE_URL = "https://github.com/ha-parcel-integrations/ha-gls/issues/new"

# The unlock key opens the parcel in the app; links are dropped by ``scrub``.
_WITHHELD_KEYS = frozenset({"unlockKey"})
# Top-level keys only the inbox sends: the status enum block.
_ACCOUNT_ROW_KEYS = frozenset({"estimate"})
_KNOWN_DIRECTIONS = frozenset({"UNKNOWN", "INCOMING", "OUTGOING"})

_unseen_directions_logged: set[str] = set()
_row_shapes_logged: set[str] = set()


def normalize_email_de(value: str) -> str | None:
    """Return the typed email trimmed, or ``None`` when it cannot be an address."""
    email = value.strip()
    local, at, domain = email.partition("@")
    return email if local and at and "." in domain and " " not in email else None


def parse_feed_de(feed: Any, uid: str | None) -> list[tuple[str, dict]]:
    """Return ``(code, row)`` pairs from a complete inbox — or raise.

    The inbox is scoped to the bearer, so no row carries an owner to compare
    with the signed-in identity. Completeness is checked against the page
    object's ``totalElements`` before archived rows are dropped, so a partial
    page can never replace the snapshot. A repeated code keeps the first row.
    """
    entries: list[tuple[str, dict]] = []
    seen: set[str] = set()
    for item in complete_items(feed, "totalElements"):
        if item.get("archived") is True:
            continue
        code = _code(item)
        if code is None:
            raise GlsAccountFeedError("GLS account parcel number could not be verified")
        if code in seen:
            _LOGGER.debug("GLS Germany inbox repeated a parcel; keeping the first row")
            continue
        seen.add(code)
        entries.append((code, item))
    return entries


def _code(row: dict) -> str | None:
    """The code the user would recognise: the tracking reference, else the number."""
    for key in ("trackingReference", "parcelNumber"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _warn_row_shape(field: str, value: Any) -> None:
    """One WARNING per drifted field; names and types only, never values."""
    if field in _row_shapes_logged:
        return
    _row_shapes_logged.add(field)
    _LOGGER.warning(
        "GLS Germany inbox row has an unexpected shape — help us map it. "
        "Open an issue and paste this line: %s\n  %s: %s",
        _NEW_ISSUE_URL,
        field,
        type(value).__name__,
    )


def _warn_direction(value: str) -> None:
    if value in _unseen_directions_logged:
        return
    _unseen_directions_logged.add(value)
    _LOGGER.warning(
        "GLS Germany inbox row has an unrecognised deliveryDirection — help "
        "us map it. Open an issue and paste this line: %s\n  value=%s",
        _NEW_ISSUE_URL,
        value[:40],
    )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _usable(row: dict) -> dict:
    """Copy ``row`` without ``unlockKey``/links, drifted fields neutralised for the mapper."""
    safe = scrub(row, _WITHHELD_KEYS)
    for key in ("latestStatusText", "deliveredAt"):
        if key in safe and not isinstance(safe[key], (str, type(None))):
            _warn_row_shape(key, safe[key])
            safe[key] = None
    events = safe.get("deliveryEvents")
    if events is not None and not (
        isinstance(events, list) and all(isinstance(event, dict) for event in events)
    ):
        _warn_row_shape("deliveryEvents", events)
        safe["deliveryEvents"] = []
    elif events:
        safe["deliveryEvents"] = [
            {
                **event,
                "description": _str_or_none(event.get("description")),
                "occurrenceDateTime": _str_or_none(event.get("occurrenceDateTime")),
            }
            for event in events
        ]
    recipient = safe.get("recipientName")
    if recipient is not None and not isinstance(recipient, str):
        _warn_row_shape("recipientName", recipient)
        safe["recipientName"] = None
    for key, field in (
        ("senderInformation", "name"),
        ("shopInformation", "name"),
        ("consigneeInformation", "name"),
        ("realTimeTrackingInformation", "senderName"),
    ):
        info = safe.get(key)
        if isinstance(info, dict):
            name = info.get(field)
            if name is not None and not isinstance(name, str):
                _warn_row_shape(f"{key}.{field}", name)
                safe[key] = {**info, field: None}
    estimate = safe.get("estimate")
    if estimate is not None and not isinstance(estimate, dict):
        _warn_row_shape("estimate", estimate)
        safe["estimate"] = None
    direction = safe.get("deliveryDirection")
    if isinstance(direction, str) and direction not in _KNOWN_DIRECTIONS:
        _warn_direction(direction)
    return safe


def _status_enum(row: dict) -> str | None:
    """``estimate.updatedDeliveryStatus``, else ``estimate.deliveryStatus``."""
    estimate = row.get("estimate")
    if not isinstance(estimate, dict):
        return None
    for key in ("updatedDeliveryStatus", "deliveryStatus"):
        value = estimate.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def normalize_parcel_de_account(raw: dict, *, include_history: bool = False) -> dict:
    """Normalize an inbox row; ``raw`` is the row minus unlock keys and links."""
    safe = _usable(raw)
    parcel = normalize_parcel_de(
        safe,
        include_history=include_history,
        parcel_no=_code(raw),
        status_enum=_status_enum(safe),
        known_keys=_ACCOUNT_ROW_KEYS,
    )
    parcel["raw"] = with_stops_away(
        scrub(raw, _WITHHELD_KEYS),
        "realTimeTrackingInformation",
        "position",
        parcel["status"],
    )
    return parcel


async def verified_address_de(session: AccountSession) -> bool | None:
    """Whether the account has a verified email address; ``None`` when unknown."""
    if not isinstance(session, GlsDeAccountSession):
        return None
    return await session.async_has_verified_address()


def diagnostics_de(session: AccountSession) -> dict[str, Any]:
    """The email-address statuses last read; the addresses never leave the session."""
    if not isinstance(session, GlsDeAccountSession):
        return {}
    return {"email_address_statuses": session.address_statuses}


async def live_de(session: AccountSession, row: dict) -> dict | None:
    """The real-time tracking answer for one inbox row out for delivery."""
    number = row.get("parcelNumber")
    if not isinstance(session, GlsDeAccountSession) or not isinstance(number, str):
        return None
    number = number.strip()
    return await session.async_get_live(number) if number else None
