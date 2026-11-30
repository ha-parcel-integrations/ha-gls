"""Live delivery data in a parcel's ``raw``: the stop count, never the driver's position."""

from __future__ import annotations

from typing import Any

from .const import ParcelStatus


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
