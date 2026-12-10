"""Live delivery data: the stop count in ``raw``, the driver's position only for the tracker."""

from __future__ import annotations

from datetime import datetime
import logging
import math
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util

from .const import ParcelStatus
from .delivery_window import planned_window

_LOGGER = logging.getLogger(__name__)

NEW_ISSUE_URL = (
    "https://github.com/ha-parcel-integrations/ha-gls/issues/new"
    "?template=unrecognised_status.yml"
)


def _stop_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def with_stops_away(
    raw: dict, block: str, position_key: str, status: ParcelStatus
) -> dict:
    """A copy of ``raw`` without the driver's position, plus ``stops_away``.

    ``raw`` reaches attributes and recorded events, where a live position
    would place the van in the recipient's street. GLS reports
    ``remainingStops`` as 0 outside a delivery round, so the count only
    means something while the parcel is out for delivery.
    """
    published = dict(raw)
    stops = None
    live = raw.get(block)
    if isinstance(live, dict):
        published[block] = {
            key: value for key, value in live.items() if key != position_key
        }
        if status is ParcelStatus.OUT_FOR_DELIVERY:
            stops = _stop_count(live.get("remainingStops"))
    published["stops_away"] = stops
    return published


# Where each payload carries the driver: NL ``deliveryStatus.driverPosition``,
# DE (tracking and account inbox) ``realTimeTrackingInformation.position``.
_POSITION_BLOCKS = (
    ("deliveryStatus", "driverPosition"),
    ("realTimeTrackingInformation", "position"),
)
_LAT_KEYS = ("latitude", "lat")
_LON_KEYS = ("longitude", "lon", "lng")
_warned_shapes: set[str] = set()


def _coordinate(value: Any, limit: float) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, int | float) or not math.isfinite(value):
        return None
    value = float(value)
    return value if -limit <= value <= limit else None


def _lat_lon(value: Any) -> tuple[float, float] | None:
    """Read a position as GLS might send it: a mapping or a ``[lat, lon]`` pair."""
    if isinstance(value, dict):
        lat = next((value[k] for k in _LAT_KEYS if k in value), None)
        lon = next((value[k] for k in _LON_KEYS if k in value), None)
    elif isinstance(value, list | tuple) and len(value) == 2:
        lat, lon = value
    else:
        return None
    latitude, longitude = _coordinate(lat, 90), _coordinate(lon, 180)
    if latitude is None or longitude is None or (latitude, longitude) == (0, 0):
        return None
    return latitude, longitude


def _shape(value: Any) -> str:
    """The structure of a value, never the value itself (it is near an address)."""
    if isinstance(value, dict):
        return "{" + ", ".join(sorted(str(key) for key in value)) + "}"
    if isinstance(value, list | tuple):
        return f"list of {len(value)}"
    return type(value).__name__


def driver_position(raw: dict) -> dict | None:
    """Where the driver bringing a parcel is, from the unpublished payload.

    Only the opt-in device tracker reads this; the position never reaches
    ``raw``, events, the log or diagnostics. No populated position has been
    seen yet, so a shape this does not read is logged once — its keys, never
    its values.
    """
    for block, key in _POSITION_BLOCKS:
        live = raw.get(block)
        if not isinstance(live, dict) or live.get(key) is None:
            continue
        position = _lat_lon(live[key])
        if position is None:
            shape = f"{block}.{key}: {_shape(live[key])}"
            if shape not in _warned_shapes:
                _warned_shapes.add(shape)
                _LOGGER.warning(
                    "GLS sent the driver's position in a form this integration "
                    "does not read yet (%s), so the driver is not shown on the "
                    "map. Please report the field names (not the values): %s",
                    shape,
                    NEW_ISSUE_URL,
                )
            continue
        return {
            "latitude": position[0],
            "longitude": position[1],
            "stops_away": _stop_count(live.get("remainingStops")),
        }
    return None


def _warn_shape_once(shape: str) -> None:
    if shape in _warned_shapes:
        return
    _warned_shapes.add(shape)
    _LOGGER.warning(
        "GLS sent live tracking data in a form this integration does not read "
        "yet (%s). Please report the field names (not the values): %s",
        shape,
        NEW_ISSUE_URL,
    )


# ``status.type`` of the real-time tracking answer (GLS Germany). A driver is
# shown only while the parcel is on the round; once it is delivered, not
# delivered or blocked the answer settles that there is no driver to show,
# and the details' own live block is not consulted any more.
_LIVE_SHOWN = "OUT_FOR_DELIVERY"
_LIVE_ENDED = frozenset({"DELIVERED", "NOT_DELIVERED", "BLOCKED"})
_LIVE_TYPES = frozenset({_LIVE_SHOWN, "UNKNOWN", *_LIVE_ENDED})
_BERLIN = ZoneInfo("Europe/Berlin")


def _eta(status: dict, field: str) -> str | None:
    """An arrival bound as ISO 8601; its format is unconfirmed, so read defensively."""
    value = status.get(field)
    if value is None:
        return None
    parsed: datetime | None = None
    if isinstance(value, str):
        try:
            parsed = dt_util.parse_datetime(value)
        except ValueError:
            parsed = None
    if parsed is None:
        _warn_shape_once(f"status.{field}: {type(value).__name__}")
        return None
    if parsed.tzinfo is None:
        # Naive German carrier times are Berlin time (as in the details).
        parsed = parsed.replace(tzinfo=_BERLIN)
    return parsed.isoformat()


def live_answer_position(answer: Any) -> tuple[bool, dict | None]:
    """Read a carrier's live lookup: ``(settled, position)``.

    ``settled`` is True when the answer decides on its own whether a driver
    is shown — a position, or a status saying the round is over. Otherwise
    the caller falls back to the live block of the parcel's own payload.
    Like ``driver_position``, nothing of the answer is ever logged, only the
    names and types of fields this does not read.
    """
    status = answer.get("status") if isinstance(answer, dict) else None
    if not isinstance(status, dict):
        return False, None
    kind = status.get("type")
    if kind in _LIVE_ENDED:
        return True, None
    if kind not in _LIVE_TYPES:
        _warn_shape_once(
            f"status.type: {kind if isinstance(kind, str) else type(kind).__name__}"
        )
    # Like the GLS app, any answer that is not a finished round shows its
    # position, ``UNKNOWN`` included; only no position falls back.
    if status.get("position") is None:
        return False, None
    position = _lat_lon(status["position"])
    if position is None:
        _warn_shape_once(f"status.position: {_shape(status['position'])}")
        return False, None
    return True, {
        "latitude": position[0],
        "longitude": position[1],
        "stops_away": _stop_count(status.get("remainingStops")),
    }


def live_answer_window(answer: Any) -> tuple[str | None, str | None]:
    """The arrival window of a live lookup as ``(planned_from, planned_to)``.

    Any answer that is not a finished round carries it (the GLS app shows it
    for ``UNKNOWN`` too; the caller only asks while the parcel itself is out
    for delivery); the bounds go
    through the shared ``planned_window`` in Berlin time, so they take the
    canonical window shape of every other source.
    """
    status = answer.get("status") if isinstance(answer, dict) else None
    if not isinstance(status, dict) or status.get("type") in _LIVE_ENDED:
        return None, None
    return planned_window(
        _eta(status, "etaTimestampMin"),
        _eta(status, "etaTimestampMax"),
        zone=_BERLIN,
    )
