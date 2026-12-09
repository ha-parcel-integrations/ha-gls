"""The driver's position stays out of ``raw``; the stop count goes in."""

from __future__ import annotations

import pytest

from custom_components.gls import live_delivery
from custom_components.gls.account.countries.de import normalize_parcel_de_account
from custom_components.gls.const import ParcelStatus
from custom_components.gls.live_delivery import driver_position, with_stops_away
from custom_components.gls.tracking.countries.nl import normalize_parcel_nl
from tests.account.countries.de.test_de import inbox_row
from tests.payloads import active_sample, delivered_sample

_POSITION = {"latitude": 52.1, "longitude": 5.1}


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [(4, 4), (0, 0), ("7", 7), (None, None), (-1, None), (True, None), ("x", None)],
)
def test_stops_away_reads_remaining_stops(remaining, expected):
    raw = {"live": {"remainingStops": remaining}}
    published = with_stops_away(raw, "live", "pos", ParcelStatus.OUT_FOR_DELIVERY)
    assert published["stops_away"] == expected


def test_no_stop_count_outside_a_delivery_round():
    raw = {"live": {"remainingStops": 0}}
    published = with_stops_away(raw, "live", "pos", ParcelStatus.IN_TRANSIT)
    assert published["stops_away"] is None


def test_no_live_block_still_sets_the_key():
    published = with_stops_away({}, "live", "pos", ParcelStatus.OUT_FOR_DELIVERY)
    assert published == {"stops_away": None}


def test_the_position_is_dropped_and_the_input_left_alone():
    raw = {"live": {"pos": _POSITION, "remainingStops": 3}}
    published = with_stops_away(raw, "live", "pos", ParcelStatus.OUT_FOR_DELIVERY)
    assert published["live"] == {"remainingStops": 3}
    assert raw["live"]["pos"] == _POSITION


def test_nl_publishes_stops_without_the_driver_position():
    raw = active_sample()
    raw["deliveryStatus"].update(driverPosition=_POSITION, remainingStops=5)
    parcel = normalize_parcel_nl(raw)
    assert parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw"]["stops_away"] == 5
    assert "driverPosition" not in parcel["raw"]["deliveryStatus"]
    assert "52.1" not in str(parcel["raw"])


def test_nl_delivered_parcel_has_no_stop_count():
    raw = delivered_sample()
    raw["deliveryStatus"].update(driverPosition=None, remainingStops=0)
    assert normalize_parcel_nl(raw)["raw"]["stops_away"] is None


def test_de_account_publishes_stops_without_the_position():
    row = inbox_row(
        realTimeTrackingInformation={"position": _POSITION, "remainingStops": 2}
    )
    parcel = normalize_parcel_de_account(row)
    assert parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["raw"]["stops_away"] == 2
    assert parcel["raw"]["realTimeTrackingInformation"] == {"remainingStops": 2}
    assert "unlockKey" not in parcel["raw"]


# ---------------------------------------------------------------------------
# driver_position — the device tracker's source, never published
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        {"latitude": 52.1, "longitude": 5.1},
        {"lat": 52.1, "lng": 5.1},
        {"lat": "52.1", "lon": "5.1"},
        [52.1, 5.1],
    ],
)
def test_driver_position_reads_the_likely_shapes(value):
    raw = {"deliveryStatus": {"driverPosition": value, "remainingStops": 4}}
    assert driver_position(raw) == {
        "latitude": 52.1,
        "longitude": 5.1,
        "stops_away": 4,
    }


def test_driver_position_reads_germany():
    raw = {"realTimeTrackingInformation": {"position": _POSITION, "remainingStops": 2}}
    assert driver_position(raw) == {"latitude": 52.1, "longitude": 5.1, "stops_away": 2}


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"deliveryStatus": None},
        {"deliveryStatus": {"driverPosition": None}},
        {"realTimeTrackingInformation": {"remainingStops": 3}},
    ],
)
def test_no_position_means_no_driver(raw):
    assert driver_position(raw) is None


@pytest.mark.parametrize(
    "value",
    [
        {"latitude": 0, "longitude": 0},
        {"latitude": 95, "longitude": 5},
        {"latitude": True, "longitude": 5},
        {"latitude": "x", "longitude": 5},
        {"latitude": float("nan"), "longitude": 5},
        [52.1],
        "52.1,5.1",
    ],
)
def test_unreadable_position_is_no_driver(value, caplog):
    raw = {"deliveryStatus": {"driverPosition": value}}
    assert driver_position(raw) is None


def test_unreadable_shape_warns_once_with_keys_never_values(caplog, monkeypatch):
    monkeypatch.setattr(live_delivery, "_warned_shapes", set())
    raw = {"realTimeTrackingInformation": {"position": {"x": 52.123, "y": 5.456}}}
    assert driver_position(raw) is None
    assert driver_position(raw) is None
    warnings = [r for r in caplog.records if "driver's position" in r.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "realTimeTrackingInformation.position: {x, y}" in message
    assert "52.123" not in message and "5.456" not in message
    assert "unrecognised_status.yml" in message
