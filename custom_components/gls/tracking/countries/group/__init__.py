"""GLS group-leaf countries: the pan-EU transport, payload mapping and status map.

Serves every ``COUNTRIES`` row whose numbering lives in the pan-EU group
tracking index (``rstt028``/``rstt029``), rather
than a national backend: CZ (1.5.0), then AT/IE/FR/SI/HR/IT. Nothing below
is hardcoded to any one
country: ``host``/``group_locale``/the tracking-url template/the preferred
``type=`` value all come from ``COUNTRIES[country]``, exactly like NL's
``host``/``culture``. A later group-leaf country is meant to be one more
``COUNTRIES`` row pointing at this same package, not a copy of it.

Packaged as ``tracking/countries/group/`` (not a flat ``tracking/countries/group.py``) for
structural symmetry with ``tracking/countries/de/`` — this transport needs no
lifecycle submodule of its own (keyless, no session), same as NL.
"""

from __future__ import annotations

from datetime import datetime, tzinfo
import html
import itertools
import json
import logging
import re
import time
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp

from ....const import (
    COUNTRIES,
    GLS_GROUP_RSTT028_URL,
    GLS_GROUP_RSTT029_URL,
    GROUP_RSTT028_CONFIRMED,
    HISTORY_MAX_EVENTS,
    TRACKING_URL,
    GlsApiError,
    ParcelStatus,
)
from ....delivery_window import is_pickup
from ....timeutils import country_zone
from ..it import async_get_history_it

_LOGGER = logging.getLogger(__name__)

_NEW_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-gls/issues/new"
    "?template=unrecognised_status.yml"
)

# Reports about which *country* a leaf answered for go to their own template,
# not the status one — the question is coverage, not an unmapped code.
_COVERAGE_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-gls/issues/new"
    "?template=country_coverage.yml"
)


def _coverage_issue_url(country: str, finding: str) -> str:
    """Build a ``country_coverage.yml`` link with the report already written.

    GitHub's issue forms prefill from query parameters keyed on each field's
    ``id``, so the user lands on a form they only have to submit — far more
    reports arrive that way than from "please tell us what you saw".

    Carries the country and the observed field summary only. The tracking
    number is deliberately **not** prefilled: the template asks for it in its
    own optional field, where the user can decline, and none of these findings
    need it to be useful.
    """
    # ``quote_via=quote`` so spaces encode as %20 rather than "+": both are
    # legal in a query string, but only one of them is unambiguous in every
    # parser that might sit between the log line and the issue form.
    params = urlencode({"country": country, "finding": finding}, quote_via=quote)
    return f"{_COVERAGE_ISSUE_URL}&{params}"


class GlsGroupMaintenanceError(GlsApiError):
    """Raised when a GLS group leaf serves its maintenance page instead of JSON.

    Both group hosts can go down together and answer every path — including
    one known to return real data — with an ``HTTP/1.0 200 OK``
    ``text/html`` "Maintenance" page. Subclassing
    :class:`~....const.GlsApiError` means ``tracking/coordinator.py``'s existing
    ``except (GlsApiError, aiohttp.ClientError)`` branch treats this exactly
    like any other transient failure — cached data kept, retried next poll —
    without ever surfacing it as an unmapped status or a parse failure.
    """

    def __init__(self) -> None:
        """Set a message describing the outage rather than a bare status code."""
        self.status_code = 200
        Exception.__init__(
            self, "GLS group leaf served a maintenance page (non-JSON 200 body)"
        )


# ---------------------------------------------------------------------------
# One-shot WARNING state
# ---------------------------------------------------------------------------

_outage_warned = False
_postcode_mismatch_warned: set[str] = set()
_unmapped_status_logged: set[str] = set()
_unmapped_event_logged: set[str] = set()
_unexpected_keys_logged: set[str] = set()
_history_order_warned = False
_unparseable_timestamp_warned = False
_weight_format_logged: set[str] = set()
_unexpected_info_type_logged: set[str] = set()
# These three apply to every group country, same as the ones above, so CZ
# gets them too.
_e800_warned: set[str] = set()
_type_retry_warned: set[str] = set()
_unexpected_5xx_warned = False
# Keyed on the *country*, not the parcel: the question it reports is about the
# country's detail leaf, so a second parcel from the same country adds nothing.
_rstt028_unconfirmed_warned: set[str] = set()


def _warn_outage_once() -> None:
    """One-shot: the first time a group leaf answers with its maintenance page."""
    global _outage_warned  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _outage_warned:
        return
    _outage_warned = True
    _LOGGER.warning(
        "GLS's group tracking service appears to be down (a non-JSON "
        "response on a 200) — this is GLS, not the integration. Cached "
        "parcel data will keep showing until it recovers. Open an issue if "
        "it doesn't clear on its own: %s",
        _NEW_ISSUE_URL,
    )


def _warn_postcode_mismatch_once(parcel_no: str) -> None:
    """One-shot per parcel: an E609 means the stored postcode doesn't match this AWB."""
    if parcel_no in _postcode_mismatch_warned:
        return
    _postcode_mismatch_warned.add(parcel_no)
    _LOGGER.warning(
        "GLS reports the postal code for parcel %s does not match its "
        "delivery address — status will still update, but history and "
        "weight need the correct postcode to show. Open an issue if you "
        "believe the postcode is right: %s",
        parcel_no,
        _NEW_ISSUE_URL,
    )


def _warn_e800_once(parcel_no: str, country: str) -> None:
    """One-shot per parcel: ``rstt028`` said E800 but ``rstt029`` resolved it.

    E800 reads as "this leaf does not carry the consignment", and that is
    what it usually means. One Spanish code proved it isn't always true, and
    a real Romanian parcel showed why: ``rstt028`` is keyed on the group
    ``tuNo``, so the longer code printed on an RO label answers E800 there
    while ``rstt029`` resolves it by AWB alone (both forms resolve there, and
    a wrong check digit resolves on neither). Reaching this warning means
    status is live but history and weight are not, so it names that cost
    rather than asking the user whether the parcel exists.
    """
    if parcel_no in _e800_warned:
        return
    _e800_warned.add(parcel_no)
    finding = (
        f"country={country} rstt028=E800 rstt029=200 (status only, no weight/history)"
    )
    _LOGGER.warning(
        "GLS's detailed lookup does not recognise parcel %s, but its "
        "overview lookup does — status will keep updating, while history "
        "and weight stay empty for this parcel. Please open this pre-filled "
        "issue and submit it (%s), or paste this line into one: %s",
        parcel_no,
        _coverage_issue_url(country, finding),
        finding,
    )


def _warn_rstt028_unconfirmed_once(country: str, body: dict[str, Any]) -> None:
    """Report a detail leaf answering for a country it never had, once.

    Nothing is wrong here — this is the good case. It is a WARNING anyway, and
    deliberately: an INFO line is invisible in a default Home Assistant log,
    and this is the one observation the project cannot make for itself. The
    detail leaf needs the recipient's own postcode, so only the person
    receiving the parcel can ever confirm it works, and for most group
    countries nobody has. Reporting one turns a guess in the docs into a fact.

    The summary names what the response actually carried, because "it answered"
    and "it answered with history and weight" are different findings. No
    tracking number and no address go into it.
    """
    if country in _rstt028_unconfirmed_warned:
        return
    _rstt028_unconfirmed_warned.add(country)
    history = body.get("history") or []
    # A presence check, not ``_extract_weight_kg`` — that one logs its own
    # one-shot warnings as a side effect, and this line only needs to say
    # whether the field was there at all.
    has_weight = any(
        (info or {}).get("type") == "WEIGHT" for info in body.get("infos") or []
    )
    finding = (
        f"country={country} rstt028=200 "
        f"history={len(history)} events "
        f"weight={'yes' if has_weight else 'no'} "
        f"references={'yes' if body.get('references') else 'no'}"
    )
    _LOGGER.warning(
        "Good news worth reporting: GLS's detailed lookup answered for %s, "
        "which has never been confirmed before — only someone receiving a "
        "parcel there can confirm it, which is why you are seeing this. "
        "Please open this pre-filled issue and submit it (%s), or paste this "
        "line into one: %s",
        country,
        _coverage_issue_url(country, finding),
        finding,
    )


def _warn_type_retry_once(parcel_no: str) -> None:
    """One-shot per parcel: the empty-``type=`` call failed and ``type=NAT`` resolved it.

    The only way to learn whether the ``NAT`` requirement is a code-format
    or a per-country thing.
    """
    if parcel_no in _type_retry_warned:
        return
    _type_retry_warned.add(parcel_no)
    _LOGGER.warning(
        "GLS's group leaf only resolved parcel %s after retrying with a "
        "different lookup type — this helps us understand when that retry "
        "is needed. Open an issue and mention this: %s",
        parcel_no,
        _NEW_ISSUE_URL,
    )


def _warn_unexpected_5xx_once() -> None:
    """One-shot: the first ``5xx`` seen from either group leaf."""
    global _unexpected_5xx_warned  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _unexpected_5xx_warned:
        return
    _unexpected_5xx_warned = True
    _LOGGER.warning(
        "GLS's group tracking service returned an unexpected server error — "
        "this is GLS, not the integration. Open an issue if it keeps "
        "happening: %s",
        _NEW_ISSUE_URL,
    )


def _warn_unmapped_status_once(value: str) -> None:
    """One-shot per distinct ``statusInfo`` value outside the status map."""
    if value in _unmapped_status_logged:
        return
    _unmapped_status_logged.add(value)
    _LOGGER.warning(
        "Unrecognised GLS status — help us map it. Open an issue and paste "
        "this line: %s\n  statusInfo=%s → reported as 'unknown'",
        _NEW_ISSUE_URL,
        value,
    )


def _warn_unmapped_event_once(evt_no: str) -> None:
    """One-shot per distinct ``history[].evtNo`` value outside ``_EVENT_STATUS_MAP``."""
    if evt_no in _unmapped_event_logged:
        return
    _unmapped_event_logged.add(evt_no)
    _LOGGER.warning(
        "Unrecognised GLS history event code — help us map it. Open an "
        "issue and paste this line: %s\n  evtNo=%s → reported with no "
        "status",
        _NEW_ISSUE_URL,
        evt_no,
    )


def _warn_unexpected_top_level_keys(raw: dict) -> None:
    """One-shot-per-key warning for a group-leaf body key outside the known set.

    ``path: type`` lines only, safe to paste into a public issue — same
    convention as ``tracking/countries/de``'s equivalent.
    """
    for key, value in raw.items():
        if key in _KNOWN_TOP_LEVEL_KEYS or key in _unexpected_keys_logged:
            continue
        _unexpected_keys_logged.add(key)
        _LOGGER.warning(
            "GLS group-leaf response has an unrecognised top-level field — "
            "help us map it. Open an issue and paste this line: %s\n  "
            "%s: %s",
            _NEW_ISSUE_URL,
            key,
            type(value).__name__,
        )


def _warn_history_order_once() -> None:
    """One-shot: the first body whose ``history[]`` isn't newest-first on the wire."""
    global _history_order_warned  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _history_order_warned:
        return
    _history_order_warned = True
    _LOGGER.warning(
        "GLS returned a parcel history that is not newest-first — the "
        "reversal this integration relies on may be wrong for this "
        "parcel. Open an issue: %s",
        _NEW_ISSUE_URL,
    )


def _warn_unparseable_timestamp_once(date_value: Any, time_value: Any) -> None:
    """One-shot: the first ``date``/``time`` pair that fails to parse."""
    global _unparseable_timestamp_warned  # noqa: PLW0603 - module-level one-shot flag, reset by tests
    if _unparseable_timestamp_warned:
        return
    _unparseable_timestamp_warned = True
    _LOGGER.warning(
        "GLS returned a date/time that could not be parsed — please tell "
        "us what it looked like. Open an issue: %s\n  date=%r time=%r",
        _NEW_ISSUE_URL,
        date_value,
        time_value,
    )


def _warn_weight_format_once(value: Any) -> None:
    """One-shot per distinct malformed ``infos[]`` WEIGHT value."""
    key = repr(value)
    if key in _weight_format_logged:
        return
    _weight_format_logged.add(key)
    _LOGGER.warning(
        "GLS returned a weight value in an unexpected format — please "
        "tell us what it looked like. Open an issue: %s\n  value=%r",
        _NEW_ISSUE_URL,
        value,
    )


def _warn_unexpected_info_type_once(info_type: Any) -> None:
    """One-shot per distinct ``infos[].type`` other than ``WEIGHT``."""
    key = repr(info_type)
    if key in _unexpected_info_type_logged:
        return
    _unexpected_info_type_logged.add(key)
    _LOGGER.warning(
        "GLS returned an infos[] entry of an unrecognised type "
        "(dimensions, maybe?) — help us map it. Open an issue: %s\n  "
        "type=%r",
        _NEW_ISSUE_URL,
        info_type,
    )


# ---------------------------------------------------------------------------
# Transport — rstt028 primary, rstt029 fallback on a postcode mismatch
# ---------------------------------------------------------------------------


def _parse_json_or_none(text: str) -> dict[str, Any] | None:
    """Parse a response body as JSON, or ``None`` when it isn't JSON at all.

    The group leaves' maintenance page is an HTML ``200`` — indistinguishable
    from a real response on the status line alone, so JSON-parseability (not
    the status code) is what decides "outage" here.
    """
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


async def _async_get_json(
    session: aiohttp.ClientSession, url: str
) -> tuple[dict[str, Any] | None, int]:
    """One GET, returning the parsed JSON body (or ``None``) and the HTTP status."""
    async with session.get(url) as response:
        status = response.status
        text = await response.text()
    return _parse_json_or_none(text), status


async def _async_get_parcel_group_fallback(
    session: aiohttp.ClientSession,
    host: str,
    group_locale: str,
    parcel_no: str,
    country: str,
) -> dict[str, Any] | None:
    """``rstt029`` — the AWB-only fallback used on an ``E609`` postcode mismatch.

    Returns the same shape ``rstt028`` uses for ``progressBar`` (so status
    mapping is unaffected) but with no ``history``/``infos``/``references`` —
    ``normalize_parcel_group`` reports those as absent exactly as it would
    for any body missing those keys.

    ``type=`` is retried once: most codes
    resolve on the first value tried, but a non-plain-numeric AWB can need
    the other one — an ``HTTP 5xx`` or a ``404 lastError E206`` is the
    trigger, not a per-country prediction. ``COUNTRIES[country]["group_type"]``
    (default ``""``) picks which value goes first; Italy sets it to
    ``"NAT"`` so it stops paying for a wasted ``500`` round trip on every
    poll. Two attempts at most either way.
    """
    preferred_type = COUNTRIES.get(country, {}).get("group_type", "")
    other_type = "" if preferred_type == "NAT" else "NAT"
    type_candidates = [preferred_type, other_type]

    for attempt, type_value in enumerate(type_candidates):
        url = GLS_GROUP_RSTT029_URL.format(
            host=host,
            group_locale=group_locale,
            awb=parcel_no,
            type=type_value,
            millis=int(time.time() * 1000),
        )
        body, status = await _async_get_json(session, url)
        if body is None:
            _warn_outage_once()
            raise GlsGroupMaintenanceError

        last_error = body.get("lastError")
        is_5xx = status >= 500
        needs_retry = is_5xx or (status == 404 and last_error == "E206")
        has_more_candidates = attempt < len(type_candidates) - 1

        if needs_retry:
            if is_5xx:
                _warn_unexpected_5xx_once()
            if has_more_candidates:
                continue
            if is_5xx:
                # Both candidates faulted — a server-side problem, not a
                # "not found", so the coordinator's transient handling
                # (cached data kept, retried next poll) is the right home.
                raise GlsApiError(status)
            return None  # E206 on the last candidate: a structural rejection

        if last_error:
            return None
        tu_status = body.get("tuStatus") or []
        if not tu_status:
            return None
        if attempt > 0:
            _warn_type_retry_once(parcel_no)
        return dict(tu_status[0])
    return None  # pragma: no cover - loop always returns/raises above


async def async_get_parcel_group(
    session: aiohttp.ClientSession,
    host: str,
    group_locale: str,
    parcel_no: str,
    postal_code: str,
    *,
    country: str = "CZ",
) -> dict[str, Any] | None:
    """Fetch one group-leaf parcel's tracking details.

    ``rstt028`` is the only call per poll in the common case — it carries
    everything ``rstt029`` does plus history, weight and references. Two coded
    errors fall back to ``rstt029``: an ``E609`` (AWB right, postcode wrong),
    so a parcel with a stale stored postcode still shows its status, and an
    ``E800`` (code not in this leaf's index), because that is not absence on
    its own — the longer code on a Romanian label is not the ``tuNo``
    ``rstt028`` indexes. The ``E800`` fallback keeps the one-shot WARNING,
    but fires it only when ``rstt029`` disagrees: an absent parcel answers
    both leaves and stays silent.

    CZ can also return a JSON 404 with only ``exceptionText`` while the
    overview still knows the parcel. Try ``rstt029`` for that response too;
    the missing details must not prevent the basic status from updating.

    ``E206`` (malformed reference) reports as ``None``, the same "not found"
    signal NL's ``204`` uses. Any other non-2xx status raises
    :class:`~....const.GlsApiError`; a non-JSON body raises
    :class:`GlsGroupMaintenanceError`.
    """
    url = GLS_GROUP_RSTT028_URL.format(
        host=host,
        group_locale=group_locale,
        awb=parcel_no,
        millis=int(time.time() * 1000),
        postal_code=postal_code.replace(" ", ""),
    )
    body, status = await _async_get_json(session, url)
    if body is None:
        _warn_outage_once()
        raise GlsGroupMaintenanceError

    last_error = body.get("lastError")
    if last_error == "E609":
        _warn_postcode_mismatch_once(parcel_no)
        return await _async_fallback_with_italian_history(
            session, host, group_locale, parcel_no, country
        )
    if last_error == "E800":
        # Not absence on its own: ``rstt028`` is keyed on the group ``tuNo``,
        # and a Romanian label code carries one more check digit than that,
        # so it answers E800 here while ``rstt029`` resolves it. Prove
        # absence on the AWB-only leaf before reporting it.
        fallback = await _async_fallback_with_italian_history(
            session, host, group_locale, parcel_no, country
        )
        if fallback is not None:
            _warn_e800_once(parcel_no, country)
        return fallback
    if last_error:
        # E206 (malformed reference) — a semantic "we don't have this", not
        # a postcode problem.
        return None
    if status == 404 and body.get("exceptionText"):
        # A detail lookup miss is not proof the overview has no status.
        # Do not match the human-readable text: GLS localises it.
        return await _async_fallback_with_italian_history(
            session, host, group_locale, parcel_no, country
        )
    if status != 200:
        if status >= 500:
            _warn_unexpected_5xx_once()
        raise GlsApiError(status)
    if country not in GROUP_RSTT028_CONFIRMED:
        _warn_rstt028_unconfirmed_once(country, body)
    await _async_fill_italian_history(session, host, parcel_no, country, body)
    return body


async def _async_fallback_with_italian_history(
    session: aiohttp.ClientSession,
    host: str,
    group_locale: str,
    parcel_no: str,
    country: str,
) -> dict[str, Any] | None:
    """``rstt029``, then Italy's history fill — the pairing both leaves need.

    The fallback leaf carries no history at all, which is exactly the gap
    ``rstt030`` exists to close, and ``rstt030`` needs no postcode. So an
    Italian parcel that falls back *because* its postcode does not match is
    the case that benefits most, and it used to be the one case that missed
    out: the fill only ran on ``rstt028``'s success path. Every other country
    is unaffected — the fill returns immediately unless ``country == "IT"``.
    """
    body = await _async_get_parcel_group_fallback(
        session, host, group_locale, parcel_no, country
    )
    if body is not None:
        await _async_fill_italian_history(session, host, parcel_no, country, body)
    return body


async def _async_fill_italian_history(
    session: aiohttp.ClientSession,
    host: str,
    parcel_no: str,
    country: str,
    body: dict[str, Any],
) -> None:
    """Fill an Italian body's empty ``history`` from the national leaf.

    Italy keeps its *status* here — ``progressBar.statusInfo`` is a complete
    machine vocabulary, and the national leaf has no event codes at all — but
    this leaf's overview carries no history, and ``rstt028``'s history needs a
    matching postcode. ``rstt030`` returns the whole history without one, in
    the same ``date``/``time``/``evtDscr`` row shape read below, so the rows
    drop in untranslated. See ``tracking/countries/it/``.

    **Only ever fills a gap, never replaces.** A history that came back from
    ``rstt028`` carries per-event ``evtNo`` codes, which the national rows do
    not, so the group's own answer is strictly richer whenever it exists and
    is kept. This is also what keeps the change additive: an Italian parcel
    that works today is unaffected except for history it did not have.
    """
    if country != "IT" or body.get("history"):
        return
    rows = await async_get_history_it(session, host, parcel_no)
    if rows:
        body["history"] = rows


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------

_STATUS_MAP: dict[str, ParcelStatus] = {
    "PREADVICE": ParcelStatus.REGISTERED,
    "PROCESSING": ParcelStatus.REGISTERED,
    "INTRANSIT": ParcelStatus.IN_TRANSIT,
    "INWAREHOUSE": ParcelStatus.IN_TRANSIT,
    "INPICKUP": ParcelStatus.IN_TRANSIT,
    "MULTIPACK": ParcelStatus.IN_TRANSIT,
    "INDELIVERY": ParcelStatus.OUT_FOR_DELIVERY,
    "DELIVEREDPS": ParcelStatus.AT_PICKUP_POINT,
    "DELIVERED": ParcelStatus.DELIVERED,
    "NOTPICKEDUP": ParcelStatus.RETURNING,
    "RETURNED": ParcelStatus.RETURNING,
    "NOTDELIVERED": ParcelStatus.PROBLEM,
    "CANCELLED": ParcelStatus.PROBLEM,
    "CANCELED": ParcelStatus.PROBLEM,
    "UNAVAILABLE": ParcelStatus.PROBLEM,
}


def map_parcel_status_group(
    status_info: str | None,
    *,
    retour_flag: bool = False,
    fallback: ParcelStatus | None = None,
) -> ParcelStatus:
    """Map ``progressBar.statusInfo`` to a canonical status — this package's own function.

    Kept entirely separate from NL's numeric ``_STATE_MAP`` and DE's
    derivation-based path — a different mechanism, a different vocabulary,
    no shared dict. Country-independent: the sweep found no shape
    difference across CZ/AT/IE/FR/SI/HR/IT.

    ``retour_flag`` (``progressBar.retourFlag``) overrides to ``returning``
    unconditionally, whatever ``status_info`` says — checked first here,
    which is equivalent to "after the table" since it always wins either way.

    ``DELIVEREDPS`` contains the substring ``DELIVERED``; the dict lookup
    below is an exact match, never ``in``/``startswith``, so a ParcelShop
    arrival is never silently reported as delivered.

    An unmapped ``status_info`` reports ``fallback`` (the newest mappable
    history event) when there is one, else ``unknown`` with a one-shot warning.
    """
    if retour_flag:
        return ParcelStatus.RETURNING
    if not status_info:
        return ParcelStatus.UNKNOWN
    mapped = _STATUS_MAP.get(status_info)
    if mapped is not None:
        return mapped
    if fallback is not None:
        return fallback
    _warn_unmapped_status_once(status_info)
    return ParcelStatus.UNKNOWN


# ``history[].evtNo`` — an observed subset, not a documented enum (nothing
# published enumerates the full code space), so this maps only what's been
# seen on a real capture and reports anything else with a one-shot warning,
# the same convention DHL's ``map_event_status`` uses. ``3.896``'s ``evtDscr``
# ("The parcel has been delivered into the ParcelLocker.") unambiguously
# describes *that event* as a pickup-point moment, so it maps here even
# though whether a parcel *sitting* in a locker reports parcel-level
# ``at_pickup_point`` is a separate, still-open question that this per-event
# map does not answer — ``map_parcel_status_group`` (parcel-level, keyed on
# ``progressBar.statusInfo``) is untouched.
_EVENT_STATUS_MAP: dict[str, ParcelStatus] = {
    "0.100": ParcelStatus.REGISTERED,  # parcel data entered, not yet handed over
    "0.0": ParcelStatus.IN_TRANSIT,  # handed over to GLS
    "2.0": ParcelStatus.IN_TRANSIT,  # reached a parcel center
    "11.0": ParcelStatus.OUT_FOR_DELIVERY,
    "17.0": ParcelStatus.IN_TRANSIT,  # picked up from the sender by the courier
    "3.0": ParcelStatus.DELIVERED,
    "3.896": ParcelStatus.AT_PICKUP_POINT,  # deposited into a ParcelLocker
}


def map_event_status_group(evt_no: str | None) -> ParcelStatus | None:
    """Map one ``history[].evtNo`` to a canonical status, or ``None`` if unmapped.

    Unlike :func:`map_parcel_status_group`, an unmapped code reports as
    ``None`` (the history entry keeps ``status: null``) rather than falling
    back to ``ParcelStatus.UNKNOWN`` — mirroring DHL's per-event convention,
    since a single parcel's status is a required field but any one history
    entry's status is inherently optional.
    """
    if not evt_no:
        return None
    mapped = _EVENT_STATUS_MAP.get(evt_no)
    if mapped is not None:
        return mapped
    _warn_unmapped_event_once(evt_no)
    return None


# ---------------------------------------------------------------------------
# Payload mapping
# ---------------------------------------------------------------------------

_KNOWN_TOP_LEVEL_KEYS = {
    # rstt028's own shape:
    "tuNo",
    "referenceNo",
    "date",
    "postalCode",
    "status",
    "natSysOwnerCode",
    "deliveryOwnerCode",
    "owners",
    "emailNotificationCard",
    "signature",
    "infos",
    "references",
    "progressBar",
    "history",
    # rstt029's tuStatus[] entry shape (the E609 fallback body) — a subset,
    # plus arrivalTime in place of the fields rstt028-only carries:
    "arrivalTime",
    # Seen on a real Swedish parcel (2026-11-14) and deliberately unused. The
    # first two are Delivery-Manager affordances this integration does not
    # offer; ``parcelNo`` duplicates the number the body is keyed on (``tuNo``
    # stays the identifier — see the barcode rule in CLAUDE.md) and ``state``
    # arrived as null with the mapped ``status``/``progressBar`` populated, so
    # nothing is lost by ignoring it. Listed here rather than mapped: the
    # warning exists to ask what a field is, and these three are answered.
    "changeDeliveryPossible",
    "parcelNo",
    "state",
}

# ``infos[]`` types that are not ``WEIGHT`` and carry nothing the contract
# wants — the service and product descriptors a real Swedish parcel revealed
# (2026-11-14). They are skipped silently; any *other* type still warns,
# because that is how dimensions would first show up.
_IGNORED_INFO_TYPES = frozenset({"PRODUCT", "SERVICES"})

_WEIGHT_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*([A-Za-z]+)\s*$")


def _parse_group_datetime(date_value: Any, time_value: Any, zone: tzinfo) -> str | None:
    """Parse a ``date`` + ``time`` pair into an ISO string in ``zone``.

    The pair is the destination country's wall-clock time, so it gets that
    country's offset (see ``timeutils.country_zone``).

    Defensive against an unconfirmed ``YY-MM-DD`` variant existing alongside
    the ``YYYY-MM-DD`` seen on the captured CZ parcel —
    tries both, warns once on total failure rather than raising.
    """
    if not date_value or not time_value:
        return None
    for date_fmt in ("%Y-%m-%d", "%y-%m-%d"):
        try:
            parsed = datetime.strptime(
                f"{date_value} {time_value}", f"{date_fmt} %H:%M:%S"
            )
        except ValueError:
            continue
        return parsed.replace(tzinfo=zone).isoformat()
    _warn_unparseable_timestamp_once(date_value, time_value)
    return None


def _check_history_order(parsed_timestamps: list[str]) -> None:
    """Warn once if consecutive parsed timestamps aren't newest-first on the wire."""
    for earlier, later in itertools.pairwise(parsed_timestamps):
        if later > earlier:
            _warn_history_order_once()
            return


def _build_history_group(
    raw_history: list[dict], zone: tzinfo, *, max_events: int = HISTORY_MAX_EVENTS
) -> list[dict]:
    """Build the canonical ``history`` from ``history[]`` (wire newest-first).

    ``status`` is derived per event from ``evtNo`` via
    :func:`map_event_status_group` — the same "map what's been seen, warn on
    the rest" convention DHL's history uses. ``evtNo`` repeats across
    entries, so it is never used as a dedup key either — every entry the
    wire sends is kept.
    """
    parsed_timestamps: list[str] = []
    canonical: list[dict] = []
    for event in raw_history:
        timestamp = _parse_group_datetime(event.get("date"), event.get("time"), zone)
        if timestamp is not None:
            parsed_timestamps.append(timestamp)
        raw_status = event.get("evtDscr")
        canonical.append(
            {
                "timestamp": timestamp,
                "status": map_event_status_group(event.get("evtNo")),
                "raw_status": html.unescape(raw_status) if raw_status else None,
            }
        )
    _check_history_order(parsed_timestamps)
    canonical.reverse()  # wire newest-first -> canonical oldest-first
    return canonical[-max_events:]


def _extract_weight_kg(infos: list[dict] | None) -> float | None:
    """Return the parsed ``kg`` weight from ``infos[]``, or ``None``.

    The value is a unit-suffixed display string (``"0.9 kg"``), not a
    number — the numeric part is parsed and the ``kg`` suffix is asserted
    rather than assumed. Any ``infos[]`` entry whose ``type`` isn't
    ``WEIGHT`` (dimensions might show up here one day) is reported, never
    silently skipped.
    """
    weight_kg: float | None = None
    for info in infos or []:
        info_type = info.get("type")
        if info_type != "WEIGHT":
            if info_type not in _IGNORED_INFO_TYPES:
                _warn_unexpected_info_type_once(info_type)
            continue
        value = info.get("value")
        match = _WEIGHT_RE.match(value) if isinstance(value, str) else None
        if not match:
            _warn_weight_format_once(value)
            continue
        number, unit = match.groups()
        if unit.lower() != "kg":
            _warn_weight_format_once(value)
            continue
        try:
            weight_kg = float(number.replace(",", "."))
        except ValueError:
            _warn_weight_format_once(value)
    return weight_kg


def _tracking_url_group(parcel_no: str | None, country: str) -> str | None:
    """Return the consumer tracking deep-link, from ``COUNTRIES[country]``."""
    if not parcel_no:
        return None
    template = COUNTRIES.get(country, {}).get("tracking_url") or TRACKING_URL
    return template.format(parcel_no=parcel_no)


def normalize_parcel_group(
    raw: dict,
    *,
    postal_code: str | None = None,
    country: str = "CZ",
    include_history: bool = False,
    parcel_no: str | None = None,
) -> dict:
    """Return a carrier-agnostic parcel dict for a GLS group-leaf body.

    ``parcel_no`` is the AWB the caller looked up (threaded from
    ``tracking/coordinator.py`` through ``tracking/parcels.py``'s dispatcher) and is what
    ``barcode`` is built from — never trusted from the response's own
    ``tuNo``/``referenceNo``. Those happened to equal the AWB for the
    captured Czech consignment but are an unrelated identifier for a Danish
    one (and a space-inserted variant for an Italian one) on the same leaves,
    so they are only a last-resort fallback here, for a caller that has no
    AWB of its own to pass.

    ``sender``/``receiver``/``pickup_point``/``planned_from``/``planned_to``/
    ``dimensions`` are always ``None`` — neither group leaf carries them.
    ``weight`` is populated (unlike DE) from ``infos[]``. Top-level ``date``
    is the consignment date, never used for ``delivered_at`` — that comes
    from the newest ``history[]`` entry that maps to delivered.
    """
    _warn_unexpected_top_level_keys(raw)

    progress = raw.get("progressBar") or {}
    status_info = progress.get("statusInfo")
    retour_flag = bool(progress.get("retourFlag"))
    raw_history = raw.get("history") or []
    zone = country_zone(country)
    status = map_parcel_status_group(
        status_info,
        retour_flag=retour_flag,
        fallback=next(
            (
                mapped
                for mapped in (
                    _EVENT_STATUS_MAP.get(event.get("evtNo")) for event in raw_history
                )
                if mapped is not None
            ),
            None,
        ),
    )

    # DELIVEREDPS contains the substring DELIVERED — exact match only. A
    # returning parcel never counts: nothing shows what DELIVERED means once
    # the return flag is up.
    delivered = status is ParcelStatus.DELIVERED
    pickup = is_pickup(
        status_info == "DELIVEREDPS",
        status,
        (_EVENT_STATUS_MAP.get(event.get("evtNo")) for event in raw_history),
    )
    newest_event = raw_history[0] if raw_history else None
    delivered_at = None
    if delivered:
        delivery_event = next(
            (
                event
                for event in raw_history
                if _EVENT_STATUS_MAP.get(event.get("evtNo")) is ParcelStatus.DELIVERED
            ),
            None,
        )
        if delivery_event:
            delivered_at = _parse_group_datetime(
                delivery_event.get("date"), delivery_event.get("time"), zone
            )

    history = _build_history_group(raw_history, zone) if include_history else None

    # progressBar.statusText is the progress bar's heading ("Delivered"),
    # not a description of the latest event — it stays "Delivered" once a
    # ParcelLocker drop-off (DELIVEREDPS) is reached, contradicting the
    # canonical at_pickup_point status (ha-gls#6). The newest history[]
    # entry's evtDscr is the precise, per-event wording instead.
    event_status_text = newest_event.get("evtDscr") if newest_event else None
    status_text = event_status_text or progress.get("statusText")
    raw_status = html.unescape(status_text) if status_text else None

    barcode = parcel_no or raw.get("referenceNo") or raw.get("tuNo")

    return {
        "carrier": "GLS",
        "barcode": barcode,
        "sender": None,
        "receiver": None,
        "contents": None,
        "status": status,
        "raw_status": raw_status,
        "delivered": delivered,
        "delivered_at": delivered_at,
        "planned_from": None,
        "planned_to": None,
        "pickup": pickup,
        "pickup_point": None,
        "url": _tracking_url_group(barcode, country),
        "weight": _extract_weight_kg(raw.get("infos")),
        "dimensions": None,
        "history": history,
        "raw": raw,
    }


__all__ = [
    "GlsGroupMaintenanceError",
    "async_get_parcel_group",
    "map_event_status_group",
    "map_parcel_status_group",
    "normalize_parcel_group",
]
