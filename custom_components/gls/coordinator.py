"""Shared coordinator machinery for the GLS parcel tracker integration.

Dynamic polling, change events and the active/delivered split live here; each
source (``tracking/`` and ``account/``) subclasses it and only supplies the
fetch.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_INCLUDE_HISTORY,
    CONF_LIVE_TRACKING,
    DEFAULT_INCLUDE_HISTORY,
    DEFAULT_LIVE_TRACKING,
    DOMAIN,
    HOT_INTERVAL_MINUTES,
    HOT_LOOKAHEAD_HOURS,
    LIVE_INTERVAL_MINUTES,
    LIVE_STAGGER_SECONDS,
    MID_INTERVAL_MINUTES,
    QUIET_WINDOW_END_HOUR,
    QUIET_WINDOW_START_HOUR,
    STAGGER_MINUTES,
    GlsLiveRefusedError,
    ParcelStatus,
    supports_live_tracking,
)
from .contents import ContentsStore, normalize_code
from .live_delivery import driver_position, live_answer_position, live_answer_window
from .parcels import _apply_delivered_filter, sort_parcels_by_ts

_LOGGER = logging.getLogger(__name__)


def _stagger_minutes(entry_id: str) -> int:
    """Deterministic per-install offset, stable across restarts."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return int(digest, 16) % STAGGER_MINUTES


def live_poll_interval(entry_id: str) -> timedelta:
    """The interval while a driver is shown, with a per-install offset in seconds."""
    digest = hashlib.sha256(entry_id.encode()).hexdigest()
    return timedelta(
        minutes=LIVE_INTERVAL_MINUTES, seconds=int(digest, 16) % LIVE_STAGGER_SECONDS
    )


def _in_quiet_window(moment: datetime) -> bool:
    """Whether ``moment`` (local time) falls in the no-polling window."""
    return QUIET_WINDOW_START_HOUR <= moment.hour < QUIET_WINDOW_END_HOUR


def _next_anchor(now: datetime) -> datetime:
    """Return the next of the two daily anchors (00:00 / 06:00 local)."""
    six_today = now.replace(
        hour=QUIET_WINDOW_END_HOUR, minute=0, second=0, microsecond=0
    )
    if now < six_today:
        return six_today
    return (now + timedelta(days=1)).replace(
        hour=QUIET_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
    )


def _hottest_tier_minutes(active_parcels: list[dict], now: datetime) -> int | None:
    """Tier for the barcode-based model.

    ``None`` means "stop polling entirely" — nothing is tracked, or every
    tracked parcel is already delivered (already filtered out of
    ``active_parcels`` by the caller).
    """
    if not active_parcels:
        return None

    for parcel in active_parcels:
        if parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
            continue
        planned_from = parcel.get("planned_from")
        if not planned_from:
            return HOT_INTERVAL_MINUTES
        planned_dt = dt_util.parse_datetime(planned_from)
        if planned_dt is None:
            return HOT_INTERVAL_MINUTES
        if dt_util.as_utc(now) >= dt_util.as_utc(planned_dt) - timedelta(
            hours=HOT_LOOKAHEAD_HOURS
        ):
            return HOT_INTERVAL_MINUTES

    return MID_INTERVAL_MINUTES


# Home Assistant floors the loop time when it schedules a refresh, so a poll
# aimed exactly at an anchor can fire up to a second early, land just outside
# the quiet window and reschedule itself for the same anchor in a tight loop.
_ANCHOR_SLACK = timedelta(seconds=2)


def _next_update_interval(
    now: datetime, tier_minutes: int | None, entry_id: str
) -> timedelta | None:
    """Turn a tier into the coordinator's next ``update_interval``.

    ``None`` fully suspends scheduling (``DataUpdateCoordinator`` honours
    this natively). Otherwise, clamp the naive next-due time forward to the
    next anchor whenever it would land inside the quiet window — including
    when ``now`` itself is already inside it (an anchor poll computing its
    own follow-up).
    """
    if tier_minutes is None:
        return None

    if _in_quiet_window(now):
        return _next_anchor(now) - now + _ANCHOR_SLACK

    stagger = timedelta(minutes=_stagger_minutes(entry_id))
    candidate = now + timedelta(minutes=tier_minutes) + stagger
    if _in_quiet_window(candidate):
        return _next_anchor(now) - now + _ANCHOR_SLACK
    return candidate - now


class GlsBaseCoordinator(DataUpdateCoordinator[list[dict]]):
    """Publishes the canonical parcel lists; subclasses supply the fetch.

    ``coordinator.data`` is the active (not-yet-delivered) parcels,
    ``self.delivered`` the rest.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            # Recomputed at the end of every refresh — start with the hot
            # cadence so the very first poll, right after setup, happens
            # promptly regardless of what it finds.
            update_interval=timedelta(minutes=HOT_INTERVAL_MINUTES),
        )
        self.contents_store = ContentsStore(hass, entry.entry_id)
        # Every code this entry lists, delivered ones past the retention filter
        # included: update_contents asks which entry a code belongs to.
        self.known_codes: frozenset[str] = frozenset()
        self.delivered: list[dict] = []
        # id(published parcel) -> the code its contents were looked up under: a
        # response may carry another barcode or none at all.
        self._parcel_codes: dict[int, str] = {}
        # parcel_no values confirmed delivered on a prior refresh — excluded
        # from the fetch this cycle since a delivered parcel's payload can
        # never change again. Lives for the integration's lifetime (resets on
        # restart).
        self._delivered_codes: set[str] = set()
        # barcode -> last seen ParcelStatus / (planned_from, planned_to).
        # ``None`` on the first refresh so events are suppressed for parcels
        # that already existed when the integration started.
        self._known_state: dict[str, ParcelStatus] | None = None
        self._known_delivery_times: dict[str, tuple[str | None, str | None]] | None = (
            None
        )
        # Cached device id, attached to every fired event so device-trigger
        # automations can filter to this GLS device.
        self._cached_device_id: str | None = None
        # Timestamp of the last successful poll (diagnostic sensor).
        self.last_success_time: datetime | None = None
        # Tier last computed by _hottest_tier_minutes — surfaced in
        # diagnostics. None before the first refresh, and whenever polling is
        # fully suspended (nothing tracked, or everything delivered).
        self._current_tier_minutes: int | None = None
        # barcode -> where the driver bringing it is (``driver_position``), for
        # the parcels out for delivery that GLS tracks live. Empty unless the
        # live-tracking option is on. Kept out of ``raw``, events, the log and
        # diagnostics: only the device trackers read it.
        self.live: dict[str, dict] = {}
        # False after a poll that could not fetch everything: a parcel missing
        # from an incomplete ``live`` may still be on the van.
        self.live_complete = True
        # Codes whose live lookup refused the token this round: not asked again
        # while the parcel stays out for delivery (no refresh, no retry).
        self._live_refused: set[str] = set()

    @property
    def current_tier_minutes(self) -> int | None:
        """Tier minutes computed on the last refresh (diagnostics only)."""
        return self._current_tier_minutes

    @property
    def delivered_codes(self) -> set[str]:
        """Parcel numbers currently skipped from the fetch (diagnostics only).

        Always empty for an account entry, whose feed is read whole every poll.
        """
        return self._delivered_codes

    def _device_id(self) -> str | None:
        """Resolve (and cache) this entry's device id for event payloads."""
        if self._cached_device_id is not None:
            return self._cached_device_id
        registry = dr.async_get(self.hass)
        device = next(
            iter(
                dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            ),
            None,
        )
        if device is not None:
            self._cached_device_id = device.id
        return self._cached_device_id

    @property
    def _live_tracking(self) -> bool:
        """Whether the opt-in live-tracking option is enabled."""
        return supports_live_tracking(self.config_entry) and bool(
            self.config_entry.options.get(CONF_LIVE_TRACKING, DEFAULT_LIVE_TRACKING)
        )

    @property
    def _include_history(self) -> bool:
        """Whether the opt-in per-parcel history option is enabled."""
        return bool(
            self.config_entry.options.get(CONF_INCLUDE_HISTORY, DEFAULT_INCLUDE_HISTORY)
        )

    def _apply_contents(self, parcel: dict, code: str) -> None:
        """Put the user's own contents text over the carrier's, when there is one."""
        user_value = self.contents_store.get(code)
        if user_value is not None:
            parcel["contents"] = user_value

    @callback
    def async_reapply_contents(self) -> None:
        """Re-read the contents store into the published parcels, without a poll.

        Publishes new dicts: Home Assistant's current states hold the old ones,
        so changing those in place would look like no change at all.
        """
        codes: dict[int, str] = {}

        def reapplied(parcels: list[dict]) -> list[dict]:
            fresh = []
            for parcel in parcels:
                code = self._parcel_codes.get(id(parcel), parcel.get("barcode") or "")
                copy = {**parcel, "contents": None}
                self._apply_contents(copy, code)
                codes[id(copy)] = code
                fresh.append(copy)
            return fresh

        self.data = reapplied(self.data or [])
        self.delivered = reapplied(self.delivered)
        self._parcel_codes = codes
        self.async_update_listeners()

    def _apply_delivered_filter(self, parcels: list[dict]) -> list[dict]:
        """Trim the delivered list per the configured retention option."""
        return _apply_delivered_filter(parcels, self.config_entry)

    async def _async_update_data(self) -> list[dict]:
        try:
            return await self._async_poll()
        except Exception:
            # The base class keeps the last interval after a failure, which
            # after an overnight poll is the whole quiet window.
            now = dt_util.now()
            tier = _hottest_tier_minutes(self.data or [], now)
            self.update_interval = _next_update_interval(
                now,
                tier if tier is not None else MID_INTERVAL_MINUTES,
                self.config_entry.entry_id,
            )
            raise

    async def _async_poll(self) -> list[dict]:
        raise NotImplementedError

    async def _async_fetch_live(self, code: str, raw: dict) -> dict | None:
        """The carrier's own live lookup for one parcel out for delivery.

        ``None`` where the source has none; the parcel's payload then is the
        only place the driver can come from.
        """
        return None

    async def _async_live_answers(
        self, entries: list[tuple[str, dict]], raws: dict[str, dict]
    ) -> dict[str, dict]:
        """Live lookups for the parcels out for delivery, with the option on.

        Only then: nothing extra is requested for anyone else. A failed
        lookup is no answer and never fails the poll.
        """
        if not self._live_tracking:
            return {}
        on_round = {
            code
            for code, parcel in entries
            if code in raws
            and parcel.get("barcode")
            and parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
        }
        # A refusal holds for the round; a parcel off the van starts afresh.
        self._live_refused &= on_round
        wanted = [
            (code, raws[code])
            for code, _parcel in entries
            if code in on_round and code not in self._live_refused
        ]
        results = await asyncio.gather(
            *(self._async_fetch_live(code, raw) for code, raw in wanted),
            return_exceptions=True,
        )
        answers: dict[str, dict] = {}
        for (code, _raw), result in zip(wanted, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                if isinstance(result, GlsLiveRefusedError):
                    # A 403 holds for the round; a 401 the transport answers
                    # itself (one refresh, then not until the token changes).
                    if result.for_round:
                        self._live_refused.add(code)
                    continue
                _LOGGER.debug(
                    "GLS live tracking lookup failed: %s", type(result).__name__
                )
                continue
            if result is not None:
                answers[code] = result
        return answers

    def _finish_update(
        self,
        entries: list[tuple[str, dict]],
        *,
        successful: bool,
        discovery_minutes: int | None = None,
        raws: dict[str, dict] | None = None,
        live_answers: dict[str, dict] | None = None,
    ) -> list[dict]:
        """Publish a complete normalized snapshot using the shared parcel lifecycle.

        ``raws`` maps each entry's code to the payload it was normalized from,
        ``live_answers`` to the carrier's own live lookup
        (``_async_live_answers``); only the live-tracking option reads the
        driver's position from them.
        """
        for code, parcel in entries:
            self._apply_contents(parcel, code)
        # The live lookup's arrival window is the parcel's own planned window
        # while it is out for delivery, so the next-delivery sensor, the
        # calendar and the events get it too (as NL's payload already does).
        if self._live_tracking:
            for code, parcel in entries:
                answer = (live_answers or {}).get(code)
                if answer is None or parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY:
                    continue
                planned_from, planned_to = live_answer_window(answer)
                if planned_from is not None:
                    parcel["planned_from"] = planned_from
                    parcel["planned_to"] = planned_to
        self._parcel_codes = {id(parcel): code for code, parcel in entries}
        self.known_codes = frozenset(
            normalize_code(value)
            for code, parcel in entries
            for value in (code, parcel.get("barcode"))
            if value
        )
        active = [p for _, p in entries if not p["delivered"]]
        delivered = [p for _, p in entries if p["delivered"]]

        delivered_sorted = sort_parcels_by_ts(
            delivered, "delivered_at", descending=True
        )
        self.delivered = self._apply_delivered_filter(delivered_sorted)
        normalized_active = sort_parcels_by_ts(active, "planned_from")

        # Events and remembered state cover every parcel; the retention option
        # only limits what the delivered sensor shows.
        incoming = normalized_active + delivered_sorted
        self._fire_change_events(incoming)
        self._known_state = {
            p["barcode"]: p["status"] for p in incoming if p.get("barcode")
        }
        self._known_delivery_times = {
            p["barcode"]: (p.get("planned_from"), p.get("planned_to"))
            for p in incoming
            if p.get("barcode")
        }

        # Only stamp the diagnostic timestamp when at least one fetch actually
        # succeeded (or nothing needed fetching) — a poll that was served
        # entirely from cache must not present itself as a successful update.
        if successful:
            self.last_success_time = datetime.now(UTC)

        self.live = self._live_positions(entries, raws or {}, live_answers or {})
        self.live_complete = successful

        now = dt_util.now()
        self._current_tier_minutes = (
            _hottest_tier_minutes(normalized_active, now) or discovery_minutes
        )
        self.update_interval = _next_update_interval(
            now, self._current_tier_minutes, self.config_entry.entry_id
        )
        if self.live:
            # The driver's position is the point of the option; at the hot
            # tier it would only jump every quarter of an hour.
            self.update_interval = live_poll_interval(self.config_entry.entry_id)

        return normalized_active

    def _live_positions(
        self,
        entries: list[tuple[str, dict]],
        raws: dict[str, dict],
        live_answers: dict[str, dict],
    ) -> dict[str, dict]:
        """Where the driver is for each parcel out for delivery, with the option on."""
        if not self._live_tracking:
            return {}
        live: dict[str, dict] = {}
        for code, parcel in entries:
            barcode = parcel.get("barcode")
            raw = raws.get(code)
            if (
                not barcode
                or raw is None
                or parcel["status"] != ParcelStatus.OUT_FOR_DELIVERY
            ):
                continue
            # The live lookup wins, as in the GLS app; the payload's own live
            # block is the fallback while the lookup settles nothing.
            settled, position = live_answer_position(live_answers.get(code))
            if not settled:
                position = driver_position(raw)
            if position is not None:
                live[barcode] = position
        return live

    def _fire_change_events(self, parcels: list[dict]) -> None:
        """Fire registered / status-changed / delivered / delivery-time events.

        Silent on the very first refresh — we cannot know which parcels are
        genuinely new vs. already present before HA started. Mirrors the other
        suite carriers, including the ``device_id`` on every payload and the
        ``value → null`` ETA transitions staying intentionally silent. The
        parcels span active + delivered, so the terminal hop is visible: a
        change **to** ``DELIVERED`` fires only ``gls_parcel_delivered``
        (never also ``_status_changed``), a barcode first seen
        already-delivered fires nothing, and ``registered`` only fires for
        not-yet-delivered new barcodes.
        """
        if self._known_state is None:
            return

        known_times = self._known_delivery_times or {}
        device_id = self._device_id()

        for parcel in parcels:
            barcode = parcel.get("barcode")
            if not barcode:
                continue
            new_status = parcel["status"]
            if barcode not in self._known_state:
                if new_status != ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_registered",
                        {**parcel, "device_id": device_id},
                    )
                continue

            if self._known_state[barcode] != new_status:
                if new_status == ParcelStatus.DELIVERED:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_delivered",
                        {**parcel, "device_id": device_id},
                    )
                else:
                    self.hass.bus.async_fire(
                        f"{DOMAIN}_parcel_status_changed",
                        {
                            **parcel,
                            "device_id": device_id,
                            "old_status": self._known_state[barcode],
                            "new_status": new_status,
                        },
                    )

            old_from, old_to = known_times.get(barcode, (None, None))
            new_from = parcel.get("planned_from")
            new_to = parcel.get("planned_to")
            from_changed = new_from is not None and new_from != old_from
            to_changed = new_to is not None and new_to != old_to
            if from_changed or to_changed:
                self.hass.bus.async_fire(
                    f"{DOMAIN}_parcel_delivery_time_changed",
                    {
                        **parcel,
                        "device_id": device_id,
                        "old_planned_from": old_from,
                        "new_planned_from": new_from,
                        "old_planned_to": old_to,
                        "new_planned_to": new_to,
                    },
                )
