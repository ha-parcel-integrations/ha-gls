"""The driver's position stays out of ``raw``; the stop count goes in."""

from __future__ import annotations

import pytest

from custom_components.gls import live_delivery
from custom_components.gls.account.countries.de import normalize_parcel_de_account
from custom_components.gls.const import ParcelStatus
from custom_components.gls.live_delivery import (
    driver_position,
    live_answer_position,
    live_answer_window,
    with_stops_away,
)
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
    assert driver_position(raw) == {
        "latitude": 52.1,
        "longitude": 5.1,
        "stops_away": 2,
    }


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


# ---------------------------------------------------------------------------
# The carrier's own live lookup (GLS Germany's real-time tracking service)
# ---------------------------------------------------------------------------


def _answer(**status):
    return {"status": status}


def test_live_answer_reads_position_and_stops():
    settled, position = live_answer_position(
        _answer(
            type="OUT_FOR_DELIVERY",
            position={"latitude": 50.1, "longitude": 6.1},
            remainingStops=3,
            etaTimestampMin="2026-12-10T10:00:00+01:00",
            etaTimestampMax="2026-12-10 12:00:00",
        )
    )
    assert settled
    # The arrival window is the parcel's planned window, not the tracker's.
    assert position == {"latitude": 50.1, "longitude": 6.1, "stops_away": 3}


def test_live_answer_window_is_the_planned_window():
    answer = _answer(
        type="OUT_FOR_DELIVERY",
        etaTimestampMin="2026-12-10T10:00:00+01:00",
        etaTimestampMax="2026-12-10 12:00:00",
    )
    # A naive time is Berlin time.
    assert live_answer_window(answer) == (
        "2026-12-10T10:00:00+01:00",
        "2026-12-10T12:00:00+01:00",
    )


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {"status": None},
        _answer(type="DELIVERED", etaTimestampMin="2026-12-10T10:00:00+01:00"),
    ],
)
def test_live_answer_window_only_on_the_round(answer):
    assert live_answer_window(answer) == (None, None)


@pytest.mark.parametrize("kind", ["DELIVERED", "NOT_DELIVERED", "BLOCKED"])
def test_a_finished_round_settles_that_there_is_no_driver(kind):
    answer = _answer(type=kind, position={"latitude": 50.1, "longitude": 6.1})
    assert live_answer_position(answer) == (True, None)


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        {"status": None},
        _answer(type="OUT_FOR_DELIVERY", position=None),
        _answer(type="UNKNOWN", position=None),
    ],
)
def test_an_answer_without_a_driver_falls_back(answer):
    assert live_answer_position(answer) == (False, None)


def test_unknown_with_a_position_shows_the_driver():
    # Like the GLS app: any answer but a finished round shows its position.
    answer = _answer(type="UNKNOWN", position={"latitude": 50.1, "longitude": 6.1})
    assert live_answer_position(answer) == (
        True,
        {"latitude": 50.1, "longitude": 6.1, "stops_away": None},
    )


def test_unknown_carries_the_arrival_window_too():
    answer = _answer(
        type="UNKNOWN",
        etaTimestampMin="2026-12-10T10:00:00+01:00",
        etaTimestampMax="2026-12-10T12:00:00+01:00",
    )
    assert live_answer_window(answer) == (
        "2026-12-10T10:00:00+01:00",
        "2026-12-10T12:00:00+01:00",
    )


def test_an_unseen_type_or_shape_warns_once_without_values(caplog):
    unseen = _answer(type="ON_THE_MOON", position={"latitude": 50.1, "longitude": 6.1})
    odd = _answer(type="OUT_FOR_DELIVERY", position={"x": 50.123, "y": 6.123})
    for _ in range(2):
        assert live_answer_position(unseen)[0] is True
        assert live_answer_position(odd) == (False, None)
    assert caplog.text.count("ON_THE_MOON") == 1
    assert caplog.text.count("status.position: {x, y}") == 1
    assert "50.123" not in caplog.text


def test_an_unreadable_window_is_dropped_and_named_once(caplog):
    answer = _answer(
        type="OUT_FOR_DELIVERY",
        position={"latitude": 50.1, "longitude": 6.1},
        etaTimestampMin=1765357200,
        etaTimestampMax="2026-13-45 10:00:00",
    )
    for _ in range(2):
        assert live_answer_window(answer) == (None, None)
    assert caplog.text.count("status.etaTimestampMin: int") == 1
    assert caplog.text.count("status.etaTimestampMax: str") == 1
    assert "1765357200" not in caplog.text


@pytest.fixture(autouse=True)
def _fresh_shape_warnings(monkeypatch):
    """Every test sees the one-shot shape warnings unused."""
    monkeypatch.setattr(live_delivery, "_warned_shapes", set())
