"""Tests for the GLS group-leaf transport, normalize_parcel_group and map_parcel_status_group.

The ``rstt028`` fixture is built from the real captured CZ body in
the one captured ``rstt028`` body, 2026-08-23 (its ``CUSTREF`` order
reference was redacted at capture and stays redacted here). The
exact ``progressBar.statusText`` string for this consignment was never
transcribed in the mechanics doc (only "identical shape to rstt029's" is
recorded) — the fixture uses the top-level ``status: "Delivered"`` string
already captured as a reasonable stand-in; it is not itself wire-verified.

The bottom section covers AT/IE/FR/SI/HR/IT — none of those rows
has a real capture, so their fixtures are honestly the CZ-shaped body wearing that
country's own host/locale/AWB, **not** a real capture — see each test's
docstring.
"""

from __future__ import annotations

import json as _json
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

from homeassistant.util import dt as dt_util
import pytest

from custom_components.gls.const import COUNTRIES, GlsApiError, ParcelStatus
from custom_components.gls.tracking.countries import group as group_module
from custom_components.gls.tracking.countries.group import (
    GlsGroupMaintenanceError,
    async_get_parcel_group,
    map_event_status_group,
    map_parcel_status_group,
    normalize_parcel_group,
)

AWB = "1234567890"
POSTAL_CODE = "11000"


@pytest.fixture(autouse=True)
def _reset_one_shot_state():
    """Keep countries/group's one-shot WARNING dedup state isolated per test."""

    def _reset():
        group_module._outage_warned = False
        group_module._postcode_mismatch_warned.clear()
        group_module._unmapped_status_logged.clear()
        group_module._unmapped_event_logged.clear()
        group_module._unexpected_keys_logged.clear()
        group_module._history_order_warned = False
        group_module._unparseable_timestamp_warned = False
        group_module._weight_format_logged.clear()
        group_module._unexpected_info_type_logged.clear()
        group_module._e800_warned.clear()
        group_module._rstt028_unconfirmed_warned.clear()
        group_module._type_retry_warned.clear()
        group_module._unexpected_5xx_warned = False

    _reset()
    yield
    _reset()


# ---------------------------------------------------------------------------
# Fixture — the captured rstt028 body
# ---------------------------------------------------------------------------


def _history_event(date: str, time: str, evt_no: str, evt_dscr: str) -> dict:
    return {"date": date, "time": time, "evtNo": evt_no, "evtDscr": evt_dscr}


def captured_history_newest_first() -> list[dict]:
    """The eight real (redacted-free — no PII in this payload) history events."""
    return [
        _history_event(
            "2026-06-25", "13:38:31", "3.0", "The parcel has been delivered."
        ),
        _history_event(
            "2026-06-25",
            "13:19:02",
            "3.896",
            "The parcel has been delivered into the ParcelLocker.",
        ),
        _history_event(
            "2026-06-25",
            "13:18:56",
            "3.896",
            "The parcel has been delivered into the ParcelLocker.",
        ),
        _history_event(
            "2026-06-25",
            "07:20:06",
            "11.0",
            "The parcel is expected to be delivered during the day.",
        ),
        _history_event(
            "2026-06-25", "05:43:22", "2.0", "The parcel has reached the parcel center."
        ),
        _history_event(
            "2026-06-24", "21:23:15", "2.0", "The parcel has reached the parcel center."
        ),
        _history_event(
            "2026-06-24", "12:49:01", "0.0", "The parcel was handed over to GLS."
        ),
        _history_event(
            "2026-06-24",
            "10:39:34",
            "0.100",
            "The parcel data was entered into the GLS IT system; the parcel "
            "was not yet handed over to GLS.",
        ),
    ]


def captured_sample_cz(
    *, status_info: str = "DELIVERED", retour_flag: bool = False
) -> dict:
    """A trimmed, real (CUSTREF-redacted) captured GLS-CZ ``rstt028`` body."""
    return {
        "tuNo": AWB,
        "referenceNo": AWB,
        "date": "2026-06-24",  # consignment date — NOT delivered_at
        "postalCode": POSTAL_CODE,
        "status": "Delivered",
        "natSysOwnerCode": "CZ02",
        "deliveryOwnerCode": "CZ02",
        "owners": [{"code": "CZ02", "type": "DELIVERY"}],
        "emailNotificationCard": False,
        "signature": {"validate": True, "name": "Signature:", "value": "true"},
        "infos": [{"type": "WEIGHT", "name": "Weight:", "value": "0.9 kg"}],
        "references": [
            {"type": "UNITNO", "name": "Parcel number:", "value": AWB},
            {"type": "CUSTREF", "name": "Reference no:", "value": "<REDACTED>"},
        ],
        "progressBar": {
            "level": 100,
            "statusInfo": status_info,
            "statusText": "Delivered",
            "retourFlag": retour_flag,
            "colourIndex": 4,
            "evtNos": ["3.0", "3.896", "11.0", "2.0", "0.0", "0.100"],
            "statusBar": [
                {
                    "status": "PREADVICE",
                    "imageStatus": "COMPLETE",
                    "imageText": "Information",
                    "statusText": "",
                },
                {
                    "status": "INTRANSIT",
                    "imageStatus": "COMPLETE",
                    "imageText": "In transit",
                    "statusText": "",
                },
                {
                    "status": "INWAREHOUSE",
                    "imageStatus": "COMPLETE",
                    "imageText": "Depot",
                    "statusText": "",
                },
                {
                    "status": "INDELIVERY",
                    "imageStatus": "COMPLETE",
                    "imageText": "Out for delivery",
                    "statusText": "",
                },
                {
                    "status": "DELIVERED",
                    "imageStatus": "CURRENT",
                    "imageText": "Delivered",
                    "statusText": "Delivered.",
                },
            ],
        },
        "history": captured_history_newest_first(),
    }


# ---------------------------------------------------------------------------
# map_parcel_status_group — own function, exact-match table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("PREADVICE", ParcelStatus.REGISTERED),
        ("PROCESSING", ParcelStatus.REGISTERED),
        ("INTRANSIT", ParcelStatus.IN_TRANSIT),
        ("INWAREHOUSE", ParcelStatus.IN_TRANSIT),
        ("INPICKUP", ParcelStatus.IN_TRANSIT),
        ("MULTIPACK", ParcelStatus.IN_TRANSIT),
        ("INDELIVERY", ParcelStatus.OUT_FOR_DELIVERY),
        ("DELIVEREDPS", ParcelStatus.AT_PICKUP_POINT),
        ("DELIVERED", ParcelStatus.DELIVERED),
        ("NOTPICKEDUP", ParcelStatus.RETURNING),
        ("RETURNED", ParcelStatus.RETURNING),
        ("NOTDELIVERED", ParcelStatus.PROBLEM),
        ("CANCELLED", ParcelStatus.PROBLEM),
        ("CANCELED", ParcelStatus.PROBLEM),
        ("UNAVAILABLE", ParcelStatus.PROBLEM),
    ],
)
def test_map_parcel_status_known(value, expected):
    assert map_parcel_status_group(value) == expected


def test_deliveredps_is_not_delivered():
    """The band-ordering trap the plan names explicitly: DELIVEREDPS contains
    the substring DELIVERED — an in/startswith check would misreport it."""
    assert map_parcel_status_group("DELIVEREDPS") != ParcelStatus.DELIVERED
    assert map_parcel_status_group("DELIVEREDPS") == ParcelStatus.AT_PICKUP_POINT


def test_none_status_info_is_unknown():
    assert map_parcel_status_group(None) == ParcelStatus.UNKNOWN


def test_unmapped_status_is_unknown_and_warns_once(caplog):
    with caplog.at_level("WARNING"):
        first = map_parcel_status_group("SOMETHING_NEW")
        second = map_parcel_status_group("SOMETHING_NEW")
    assert first == ParcelStatus.UNKNOWN
    assert second == ParcelStatus.UNKNOWN
    warnings = [m for m in caplog.messages if "SOMETHING_NEW" in m]
    assert len(warnings) == 1


def test_retour_flag_overrides_delivered():
    assert (
        map_parcel_status_group("DELIVERED", retour_flag=True) == ParcelStatus.RETURNING
    )


def test_retour_flag_overrides_unmapped_without_warning(caplog):
    with caplog.at_level("WARNING"):
        status = map_parcel_status_group("ANYTHING", retour_flag=True)
    assert status == ParcelStatus.RETURNING
    assert not any("ANYTHING" in m for m in caplog.messages)


# ---------------------------------------------------------------------------
# map_event_status_group — per history[] entry, from evtNo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("evt_no", "expected"),
    [
        ("0.100", ParcelStatus.REGISTERED),
        ("0.0", ParcelStatus.IN_TRANSIT),
        ("2.0", ParcelStatus.IN_TRANSIT),
        ("17.0", ParcelStatus.IN_TRANSIT),
        ("11.0", ParcelStatus.OUT_FOR_DELIVERY),
        ("3.0", ParcelStatus.DELIVERED),
        ("3.896", ParcelStatus.AT_PICKUP_POINT),
    ],
)
def test_map_event_status_known(evt_no, expected):
    assert map_event_status_group(evt_no) == expected


def test_map_event_status_none_input_is_none_without_warning(caplog):
    with caplog.at_level("WARNING"):
        assert map_event_status_group(None) is None
    assert not caplog.messages


def test_map_event_status_unmapped_is_none_and_warns_once(caplog):
    with caplog.at_level("WARNING"):
        first = map_event_status_group("9.999")
        second = map_event_status_group("9.999")
    assert first is None
    assert second is None
    warnings = [m for m in caplog.messages if "9.999" in m]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# normalize_parcel_group
# ---------------------------------------------------------------------------


def test_normalize_captured_delivered_parcel():
    parcel = normalize_parcel_group(captured_sample_cz(), parcel_no=AWB)
    assert parcel["carrier"] == "GLS"
    assert parcel["barcode"] == AWB
    assert parcel["status"] == ParcelStatus.DELIVERED
    # Newest history entry's evtDscr, not progressBar.statusText's heading
    # ("Delivered") — ha-gls#6.
    assert parcel["raw_status"] == "The parcel has been delivered."
    assert parcel["delivered"] is True
    # Newest history entry, NOT the top-level "date" (consignment date trap).
    assert parcel["delivered_at"] == "2026-06-25T13:38:31+02:00"
    assert parcel["planned_from"] is None
    assert parcel["planned_to"] is None
    assert parcel["sender"] is None
    assert parcel["receiver"] is None
    assert parcel["pickup"] is True
    assert parcel["pickup_point"] is None
    assert parcel["weight"] == 0.9
    assert parcel["dimensions"] is None
    assert parcel["history"] is None  # opt-in, default off
    assert parcel["url"] == f"https://gls-group.eu/CZ/en/parcel-tracking?match={AWB}"
    assert parcel["raw"]["tuNo"] == AWB


def test_normalize_barcode_prefers_supplied_parcel_no_over_tu_no():
    """tuNo happened to equal the AWB for this capture, but must never be
    trusted — mutate it away from the AWB and confirm barcode still comes
    from the caller-supplied parcel_no."""
    raw = captured_sample_cz()
    raw["tuNo"] = "SOME-OTHER-ID"
    raw["referenceNo"] = "SOME-OTHER-ID"
    parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["barcode"] == AWB


def test_normalize_barcode_falls_back_without_a_supplied_parcel_no():
    parcel = normalize_parcel_group(captured_sample_cz())
    assert parcel["barcode"] == AWB  # referenceNo/tuNo fallback


def test_normalize_history_opt_in_is_reversed_to_oldest_first():
    parcel = normalize_parcel_group(
        captured_sample_cz(), parcel_no=AWB, include_history=True
    )
    history = parcel["history"]
    assert len(history) == 8
    assert history[0]["timestamp"] == "2026-06-24T10:39:34+02:00"
    assert history[-1]["timestamp"] == "2026-06-25T13:38:31+02:00"
    assert "entered into the GLS IT system" in history[0]["raw_status"]
    assert history[-1]["raw_status"] == "The parcel has been delivered."
    # Per-event status, mapped from evtNo (oldest -> newest, matching the
    # reversed history): registered, handed over, twice at a parcel center,
    # out for delivery, the locker deposit (x2), delivered.
    assert [event["status"] for event in history] == [
        ParcelStatus.REGISTERED,
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.IN_TRANSIT,
        ParcelStatus.OUT_FOR_DELIVERY,
        ParcelStatus.AT_PICKUP_POINT,
        ParcelStatus.AT_PICKUP_POINT,
        ParcelStatus.DELIVERED,
    ]


def test_normalize_history_does_not_deduplicate_repeated_evtno():
    """evtNo 3.896 and 2.0 both repeat in the capture — every entry stays."""
    parcel = normalize_parcel_group(
        captured_sample_cz(), parcel_no=AWB, include_history=True
    )
    assert len(parcel["history"]) == 8


def test_normalize_pickup_at_pickup_point():
    parcel = normalize_parcel_group(
        captured_sample_cz(status_info="DELIVEREDPS"), parcel_no=AWB
    )
    assert parcel["status"] == ParcelStatus.AT_PICKUP_POINT
    assert parcel["pickup"] is True
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None  # only computed when delivered
    assert parcel["pickup_point"] is None  # never structured
    # progressBar.statusText stays "Delivered" (the progress bar's own
    # heading) regardless of status_info override — raw_status must come
    # from the newest history event instead, never that heading (ha-gls#6).
    assert parcel["raw_status"] != "Delivered"


def test_normalize_retour_flag_overrides_status():
    parcel = normalize_parcel_group(
        captured_sample_cz(status_info="DELIVERED", retour_flag=True), parcel_no=AWB
    )
    assert parcel["status"] == ParcelStatus.RETURNING
    # Nothing shows that DELIVERED means "back at the sender", so the parcel
    # stays active and is polled on.
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None


def test_normalize_weight_parses_unit_suffixed_string():
    parcel = normalize_parcel_group(captured_sample_cz(), parcel_no=AWB)
    assert parcel["weight"] == 0.9


def test_normalize_weight_missing_infos_is_none():
    raw = captured_sample_cz()
    raw["infos"] = []
    parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["weight"] is None


def test_normalize_no_history_at_all():
    raw = captured_sample_cz()
    raw["history"] = []
    parcel = normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
    assert parcel["history"] == []
    assert parcel["delivered_at"] is None


def test_normalize_url_uses_barcode_not_tu_no():
    raw = captured_sample_cz()
    raw["tuNo"] = "SOME-OTHER-ID"
    parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["url"] == f"https://gls-group.eu/CZ/en/parcel-tracking?match={AWB}"


def test_normalize_url_none_without_a_barcode():
    raw = captured_sample_cz()
    del raw["tuNo"]
    del raw["referenceNo"]
    parcel = normalize_parcel_group(raw)  # no parcel_no supplied either
    assert parcel["barcode"] is None
    assert parcel["url"] is None


# ---------------------------------------------------------------------------
# WARNING obligations (already-shipped CZ ones)
# ---------------------------------------------------------------------------


def test_unexpected_top_level_key_is_warned_once(caplog):
    raw = captured_sample_cz()
    raw["someNewField"] = 123
    with caplog.at_level("WARNING"):
        normalize_parcel_group(raw, parcel_no=AWB)
        normalize_parcel_group(raw, parcel_no=AWB)
    key_warnings = [m for m in caplog.messages if "someNewField" in m]
    assert len(key_warnings) == 1
    assert "someNewField: int" in key_warnings[0]


def test_known_keys_do_not_warn(caplog):
    with caplog.at_level("WARNING"):
        normalize_parcel_group(
            captured_sample_cz(), parcel_no=AWB, include_history=True
        )
    assert not any("unrecognised top-level" in m.lower() for m in caplog.messages)


def test_fields_a_swedish_parcel_revealed_do_not_warn(caplog):
    """``changeDeliveryPossible``/``parcelNo``/``state`` came back on a real
    Swedish parcel and are deliberately unused, so they are answered questions
    rather than open ones — they must not keep asking the user to report them."""
    raw = captured_sample_cz()
    raw["changeDeliveryPossible"] = True
    raw["parcelNo"] = "12345678901"
    raw["state"] = None
    with caplog.at_level("WARNING"):
        normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
    assert not any("unrecognised top-level" in m.lower() for m in caplog.messages)


def test_product_and_services_infos_do_not_warn(caplog):
    """Both types showed up on the Swedish parcel and carry nothing the
    contract wants; an unknown type still warns, since that is how dimensions
    would first appear."""
    raw = captured_sample_cz()
    raw["infos"] = [
        {"type": "PRODUCT", "value": "Parcel"},
        {"type": "SERVICES", "value": "FlexDeliveryService"},
        {"type": "SOMETHINGNEW", "value": "20x30x40"},
    ]
    with caplog.at_level("WARNING"):
        normalize_parcel_group(raw, parcel_no=AWB)
    info_warnings = [m for m in caplog.messages if "infos[] entry" in m]
    assert len(info_warnings) == 1
    assert "SOMETHINGNEW" in info_warnings[0]


def test_history_order_violation_warns_once(caplog):
    raw = captured_sample_cz()
    # Swap two entries so the list is no longer strictly newest-first.
    raw["history"][0], raw["history"][1] = raw["history"][1], raw["history"][0]
    with caplog.at_level("WARNING"):
        normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
        normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
    warnings = [m for m in caplog.messages if "not newest-first" in m]
    assert len(warnings) == 1


def test_correctly_ordered_history_does_not_warn(caplog):
    with caplog.at_level("WARNING"):
        normalize_parcel_group(
            captured_sample_cz(), parcel_no=AWB, include_history=True
        )
    assert not any("not newest-first" in m for m in caplog.messages)


def test_unparseable_timestamp_warns_once(caplog):
    raw = captured_sample_cz()
    raw["history"][0]["date"] = "not-a-date"
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
    assert parcel["delivered_at"] is None  # the newest entry failed to parse
    assert any("could not be parsed" in m for m in caplog.messages)


def test_yy_mm_dd_date_variant_is_accepted():
    raw = captured_sample_cz()
    raw["history"][0]["date"] = "26-06-25"  # YY-MM-DD, the ambiguous case
    parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["delivered_at"] == "2026-06-25T13:38:31+02:00"


def test_history_event_missing_time_has_no_timestamp():
    raw = captured_sample_cz()
    del raw["history"][0]["time"]
    parcel = normalize_parcel_group(raw, parcel_no=AWB, include_history=True)
    assert parcel["delivered_at"] is None
    assert parcel["history"][-1]["timestamp"] is None


def test_weight_wrong_unit_warns_and_is_none(caplog):
    raw = captured_sample_cz()
    raw["infos"] = [{"type": "WEIGHT", "name": "Weight:", "value": "0.9 lb"}]
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["weight"] is None
    assert any("unexpected format" in m for m in caplog.messages)


def test_weight_unparseable_value_warns_and_is_none(caplog):
    raw = captured_sample_cz()
    raw["infos"] = [{"type": "WEIGHT", "name": "Weight:", "value": "heavy"}]
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["weight"] is None
    assert any("unexpected format" in m for m in caplog.messages)


def test_infos_unexpected_type_warns_once(caplog):
    raw = captured_sample_cz()
    raw["infos"].append({"type": "DIMENSIONS", "name": "Size:", "value": "30x20x10 cm"})
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(raw, parcel_no=AWB)
        normalize_parcel_group(raw, parcel_no=AWB)
    assert parcel["dimensions"] is None  # never auto-mapped, even if seen
    warnings = [m for m in caplog.messages if "'DIMENSIONS'" in m]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# Transport — async_get_parcel_group
# ---------------------------------------------------------------------------


def _get_ctx(status: int, text: str = "") -> MagicMock:
    response = AsyncMock()
    response.status = status
    response.text = AsyncMock(return_value=text)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _get_json_ctx(status: int, payload: object) -> MagicMock:
    """A context for the ``rstt030`` leaf, which reads ``response.json()``
    rather than ``response.text()`` like the group leaves do."""
    response = AsyncMock()
    response.status = status
    response.json = AsyncMock(return_value=payload)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=response)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _session_with(*responses: MagicMock) -> MagicMock:
    session = MagicMock()
    session.get = MagicMock(side_effect=list(responses))
    return session


HOST = COUNTRIES["CZ"]["host"]
GROUP_LOCALE = COUNTRIES["CZ"]["group_locale"]


async def test_transport_returns_body_on_200():
    session = _session_with(_get_ctx(200, _json.dumps(captured_sample_cz())))
    body = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
    assert body["tuNo"] == AWB
    url = session.get.call_args[0][0]
    assert HOST in url
    assert "rstt028" in url
    assert AWB in url
    assert POSTAL_CODE in url


async def test_transport_strips_whitespace_from_postal_code():
    session = _session_with(_get_ctx(200, _json.dumps(captured_sample_cz())))
    await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "110 00")
    url = session.get.call_args[0][0]
    assert "postalCode=11000" in url


async def test_transport_e800_absent_on_both_leaves_returns_none_silently(caplog):
    """E800 plus an empty fallback is genuine absence — ``None``, and no
    WARNING: nothing is wrong and there is nothing for the user to report."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E800","exceptionText":"x"}'),
        _get_ctx(404, '{"lastError":"E000","exceptionText":"x"}'),
    )
    with caplog.at_level("WARNING"):
        result = await async_get_parcel_group(
            session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE
        )
    assert result is None
    assert not any("does not recognise parcel" in m for m in caplog.messages)


async def test_transport_e800_falls_back_to_rstt029_and_warns_once(caplog):
    """An E800 is not absence on its own: a Romanian label code carries a
    check digit the ``rstt028`` index does not, so it 404s there while
    ``rstt029`` resolves it. The parcel must still track, and the WARNING
    fires once per parcel to say history and weight will stay empty."""
    fallback = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E800","exceptionText":"x"}'),
        _get_ctx(200, _json.dumps(fallback)),
        _get_ctx(404, '{"lastError":"E800","exceptionText":"x"}'),
        _get_ctx(200, _json.dumps(fallback)),
    )
    with caplog.at_level("WARNING"):
        first = await async_get_parcel_group(
            session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE
        )
        second = await async_get_parcel_group(
            session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE
        )

    assert first is not None and second is not None
    assert first["tuNo"] == AWB

    warnings = [m for m in caplog.messages if "does not recognise parcel" in m]
    assert len(warnings) == 1
    # The warning carries the pre-filled coverage link, not the status template.
    assert "template=country_coverage.yml" in warnings[0]
    assert "rstt028=E800" in warnings[0]

    # The fallback leaf carries no history/weight — normalize must report that
    # as absent rather than failing.
    parcel = normalize_parcel_group(
        first, country="RO", parcel_no=AWB, include_history=True
    )
    assert parcel["weight"] is None
    assert parcel["history"] == []


async def test_rstt028_answering_for_an_unconfirmed_country_warns_once(caplog):
    """The detail leaf needs the recipient's own postcode, so only a real user
    can confirm it works for their country. That confirmation is the one thing
    the project cannot observe for itself, so it is a WARNING (an INFO would
    be invisible) carrying a pre-filled issue link."""
    body = captured_sample_cz()
    session = _session_with(
        _get_ctx(200, _json.dumps(body)),
        _get_ctx(200, _json.dumps(body)),
    )
    with caplog.at_level("WARNING"):
        await async_get_parcel_group(session, HOST, "AT/en", AWB, "1010", country="AT")
        await async_get_parcel_group(session, HOST, "AT/en", AWB, "1010", country="AT")

    hits = [m for m in caplog.messages if "detailed lookup answered for" in m]
    assert len(hits) == 1
    message = hits[0]
    # The pre-filled link and the copyable line must both carry the finding.
    assert "template=country_coverage.yml" in message
    assert "country=AT" in message
    assert "history=" in message and "weight=" in message
    # Never the tracking number — the issue template asks for that separately.
    assert AWB not in message


async def test_rstt028_does_not_warn_for_an_already_confirmed_country(caplog):
    """CZ is the one group country whose detail leaf is captured, so it must
    stay silent — the list is what switches the warning off."""
    session = _session_with(_get_ctx(200, _json.dumps(captured_sample_cz())))
    with caplog.at_level("WARNING"):
        await async_get_parcel_group(
            session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE, country="CZ"
        )
    assert not any("detailed lookup answered for" in m for m in caplog.messages)


async def test_rstt028_does_not_warn_for_sweden(caplog):
    """A real Swedish parcel confirmed the detail leaf (2026-11-14), so SE is
    the second entry in the confirmed set and must no longer ask its user."""
    session = _session_with(_get_ctx(200, _json.dumps(captured_sample_cz())))
    with caplog.at_level("WARNING"):
        await async_get_parcel_group(session, HOST, "SE/sv", AWB, "11122", country="SE")
    assert not any("detailed lookup answered for" in m for m in caplog.messages)


async def test_rstt028_coverage_warning_is_not_fired_by_the_fallback(caplog):
    """Only a real ``rstt028`` 200 is a confirmation. The fallback leaf is the
    one we already know works everywhere, so it must not claim one."""
    fallback = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, _json.dumps(fallback)),
    )
    with caplog.at_level("WARNING"):
        await async_get_parcel_group(session, HOST, "AT/en", AWB, "1010", country="AT")
    assert not any("detailed lookup answered for" in m for m in caplog.messages)


async def test_italian_history_fills_on_the_fallback_path(caplog):
    """Italy's ``rstt030`` needs no postcode, so a parcel that fell back
    *because* its postcode mismatched is the case that benefits most — and it
    used to be the one case that missed out, because the fill only ran on
    ``rstt028``'s success path."""
    fallback = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    rows = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "history": [
                    {"date": "2026-10-13", "time": "09:00:00", "evtDscr": "Delivered."}
                ],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, _json.dumps(fallback)),
        _get_json_ctx(200, rows),
    )
    body = await async_get_parcel_group(
        session, HOST, "IT/en", AWB, "20121", country="IT"
    )
    urls = [call[0][0] for call in session.get.call_args_list]
    assert "rstt030" in urls[2]
    assert len(body["history"]) == 1


async def test_italian_history_fill_also_runs_on_the_e800_fallback(caplog):
    """The E800 route reaches the same fallback, so it must reach the same
    fill — otherwise widening E800 would have created a second blind spot."""
    fallback = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    rows = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "history": [
                    {"date": "2026-10-13", "time": "09:00:00", "evtDscr": "Delivered."}
                ],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E800"}'),
        _get_ctx(200, _json.dumps(fallback)),
        _get_json_ctx(200, rows),
    )
    body = await async_get_parcel_group(
        session, HOST, "IT/en", AWB, "20121", country="IT"
    )
    assert len(body["history"]) == 1


async def test_fallback_path_skips_the_italian_fill_for_other_countries():
    """The fill is Italy-only — no other country may pay for an extra call."""
    fallback = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, _json.dumps(fallback)),
    )
    await async_get_parcel_group(
        session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE, country="CZ"
    )
    assert len(session.get.call_args_list) == 2


async def test_transport_e206_returns_none_without_e800_warning(caplog):
    session = _session_with(_get_ctx(404, '{"lastError":"E206","exceptionText":"x"}'))
    with caplog.at_level("WARNING"):
        result = await async_get_parcel_group(
            session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE
        )
    assert result is None
    assert not any("does not recognise parcel" in m for m in caplog.messages)


@pytest.mark.parametrize(
    ("status_info", "expected_status"),
    [("INPICKUP", "in_transit"), ("PREADVICE", "registered")],
)
async def test_transport_detail_404_without_error_code_falls_back_to_overview(
    status_info, expected_status
):
    """CZ can return only exceptionText while the overview still tracks it."""
    overview = {
        "tuNo": AWB,
        "postalCode": "",
        "owners": [],
        "progressBar": {
            "statusInfo": status_info,
        },
    }
    session = _session_with(
        _get_ctx(404, '{"exceptionText":"Unfortunately there are no results."}'),
        _get_ctx(200, _json.dumps({"tuStatus": [overview]})),
    )

    body = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)

    assert body == overview
    urls = [call.args[0] for call in session.get.call_args_list]
    assert len(urls) == 2
    assert "rstt028" in urls[0]
    assert "rstt029" in urls[1]
    assert "postalCode" not in urls[1]
    parcel = normalize_parcel_group(
        body, country="CZ", parcel_no=AWB, include_history=True
    )
    assert parcel["barcode"] == AWB
    assert parcel["status"] == expected_status
    assert parcel["weight"] is None
    assert parcel["history"] == []


async def test_transport_detail_404_absent_on_overview_returns_none():
    session = _session_with(
        _get_ctx(404, '{"exceptionText":"Unfortunately there are no results."}'),
        _get_ctx(404, '{"lastError":"E000"}'),
    )
    assert (
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
        is None
    )


async def test_transport_detail_404_overview_outage_still_raises():
    session = _session_with(
        _get_ctx(404, '{"exceptionText":"Unfortunately there are no results."}'),
        _get_ctx(503, "{}"),
        _get_ctx(503, "{}"),
    )
    with pytest.raises(GlsApiError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
    assert session.get.call_count == 3


async def test_transport_e609_falls_back_to_rstt029(caplog):
    fallback_body = {
        "tuStatus": [
            {
                "tuNo": AWB,
                "postalCode": "",
                "owners": [],
                "progressBar": captured_sample_cz()["progressBar"],
            }
        ]
    }
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609","exceptionText":"x"}'),
        _get_ctx(200, _json.dumps(fallback_body)),
    )
    with caplog.at_level("WARNING"):
        body = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    assert body["tuNo"] == AWB
    assert "history" not in body  # the fallback never carries it
    second_url = session.get.call_args_list[1][0][0]
    assert "rstt029" in second_url
    assert AWB in second_url
    assert any("postal code" in m.lower() for m in caplog.messages)


async def test_transport_e609_postcode_warning_fires_once_per_parcel(caplog):
    fallback_body = {"tuStatus": [{"tuNo": AWB, "progressBar": {}}]}
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, _json.dumps(fallback_body)),
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, _json.dumps(fallback_body)),
    )
    with caplog.at_level("WARNING"):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    mismatch_warnings = [m for m in caplog.messages if "does not match" in m]
    assert len(mismatch_warnings) == 1


async def test_transport_e609_fallback_with_no_tu_status_returns_none():
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, '{"tuStatus": []}'),
    )
    result = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    assert result is None


async def test_transport_fallback_semantic_error_returns_none():
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(404, '{"lastError":"E000"}'),
    )
    result = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    assert result is None


async def test_transport_maintenance_page_raises_and_warns_once(caplog):
    session = _session_with(
        _get_ctx(200, "<html>Maintenance</html>"),
        _get_ctx(200, "<html>Maintenance</html>"),
    )
    with caplog.at_level("WARNING"):
        with pytest.raises(GlsGroupMaintenanceError):
            await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
        with pytest.raises(GlsGroupMaintenanceError):
            await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
    assert issubclass(GlsGroupMaintenanceError, GlsApiError)
    outage_warnings = [m for m in caplog.messages if "down" in m.lower()]
    assert len(outage_warnings) == 1


async def test_transport_maintenance_page_on_fallback_also_raises():
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(200, "<html>Maintenance</html>"),
    )
    with pytest.raises(GlsGroupMaintenanceError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")


async def test_transport_raises_gls_api_error_on_unexpected_status():
    session = _session_with(_get_ctx(500, ""))
    with pytest.raises(GlsApiError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)


async def test_transport_raises_on_malformed_postcode_field_exception():
    """A 400 with a valid JSON body but no ``lastError`` (a malformed-postcode
    field exception) is still a hard error, not a semantic miss."""
    body = (
        '{"fieldExceptions":[{"attribute":"zipcode","exceptionText":"x"}],'
        '"exceptionText":"x"}'
    )
    session = _session_with(_get_ctx(400, body))
    with pytest.raises(GlsApiError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)


async def test_transport_empty_body_is_treated_as_outage():
    session = _session_with(_get_ctx(200, ""))
    with pytest.raises(GlsGroupMaintenanceError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)


async def test_transport_primary_5xx_with_json_body_warns_once_and_raises(caplog):
    """A 5xx on the *primary* rstt028 call (JSON body, no lastError) must not
    be read as "not found" — it's the same class of fault as Italy's
    rstt029 500, so it also fires the
    one-shot 5xx WARNING and still raises GlsApiError so the coordinator's
    transient handling applies."""
    session = _session_with(
        _get_ctx(503, "{}"),
        _get_ctx(503, "{}"),
    )
    with caplog.at_level("WARNING"):
        with pytest.raises(GlsApiError):
            await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
        with pytest.raises(GlsApiError):
            await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, POSTAL_CODE)
    warnings = [m for m in caplog.messages if "unexpected server error" in m]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# The type=/type=NAT retry on the rstt029 fallback
# ---------------------------------------------------------------------------


def _fallback_ok_body(tu_no: str = AWB) -> str:
    return _json.dumps(
        {
            "tuStatus": [
                {"tuNo": tu_no, "progressBar": captured_sample_cz()["progressBar"]}
            ]
        }
    )


async def test_type_retry_preferred_first_hit_no_warning(caplog):
    """Italy prefers type=NAT — when that first attempt already succeeds,
    there is no retry and no WARNING."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),  # primary -> fallback
        _get_ctx(200, _fallback_ok_body()),  # type=NAT hits immediately
        _get_json_ctx(200, {"tuStatus": []}),  # rstt030 fill, nothing to add
    )
    with caplog.at_level("WARNING"):
        body = await async_get_parcel_group(
            session, HOST, "IT/en", AWB, "00000", country="IT"
        )
    assert body["tuNo"] == AWB
    first_type_url = session.get.call_args_list[1][0][0]
    assert "type=NAT" in first_type_url
    assert not any("different lookup type" in m for m in caplog.messages)


async def test_type_retry_fallback_hit_after_500_warns_once(caplog):
    """type= 500s, type=NAT resolves it — the exact Italian M-prefixed-AWB
    shape from the code sweep. Fires the one-shot type-retry WARNING."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),  # primary -> fallback
        _get_ctx(500, '{"exceptionText":"Errore di sistema"}'),  # type= fails
        _get_ctx(200, _fallback_ok_body("M4 663093258")),  # type=NAT hits
    )
    with caplog.at_level("WARNING"):
        body = await async_get_parcel_group(
            session, HOST, "IT/en", "M4663093258", "00000", country="IT_PLAIN"
        )
    assert body["tuNo"] == "M4 663093258"
    urls = [call[0][0] for call in session.get.call_args_list]
    assert "type=" in urls[1] and "type=NAT" not in urls[1]
    assert "type=NAT" in urls[2]
    assert any("different lookup type" in m for m in caplog.messages)
    assert any("unexpected server error" in m for m in caplog.messages)


async def test_type_retry_fallback_hit_after_e206_warns_and_no_5xx_warning(caplog):
    """A 404 E206 (not a 5xx) also triggers the retry, but must not fire the
    5xx WARNING — only an actual server fault does."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(404, '{"lastError":"E206"}'),
        _get_ctx(200, _fallback_ok_body()),
    )
    with caplog.at_level("WARNING"):
        body = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    assert body["tuNo"] == AWB
    assert any("different lookup type" in m for m in caplog.messages)
    assert not any("unexpected server error" in m for m in caplog.messages)


async def test_type_retry_both_fail_5xx_raises_gls_api_error(caplog):
    """Both type= and type=NAT fault with a 5xx — a server problem, not a
    "not found", so it must raise (the coordinator keeps cached data and
    retries) rather than silently returning None."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(500, '{"exceptionText":"x"}'),
        _get_ctx(502, '{"exceptionText":"x"}'),
    )
    with caplog.at_level("WARNING"), pytest.raises(GlsApiError):
        await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    warnings = [m for m in caplog.messages if "unexpected server error" in m]
    assert len(warnings) == 1  # one-shot even though both attempts 5xx'd


async def test_type_retry_both_fail_e206_returns_none():
    """Both type= and type=NAT come back structurally rejected (E206) — a
    legitimate "not found", so this stays a silent None, not an error."""
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),
        _get_ctx(404, '{"lastError":"E206"}'),
        _get_ctx(404, '{"lastError":"E206"}'),
    )
    result = await async_get_parcel_group(session, HOST, GROUP_LOCALE, AWB, "00000")
    assert result is None


# ---------------------------------------------------------------------------
# The Group-leaf countries without a real capture. Every fixture below is synthetic: it uses
# the country-specific host/locale and a fake AWB, while the response remains
# the CZ-shaped rstt028 stand-in described below.
# ---------------------------------------------------------------------------


def _group_shaped_fixture(
    country: str, awb: str, *, status_info: str = "DELIVERED"
) -> dict:
    """A CZ-shaped rstt028 body for ``country``/``awb`` — NOT a real capture.

    the code sweep found no shape difference across every country
    that answered rstt029, and every one of them read statusInfo:
    DELIVERED, so this is the most honest stand-in available for a country
    whose rstt028 has never actually returned 200.
    """
    raw = captured_sample_cz(status_info=status_info)
    raw["tuNo"] = awb
    raw["referenceNo"] = awb
    raw["natSysOwnerCode"] = f"{country}01"
    raw["deliveryOwnerCode"] = f"{country}01"
    raw["owners"] = [{"code": f"{country}01", "type": "DELIVERY"}]
    raw["references"][0]["value"] = awb
    return raw


@pytest.mark.parametrize(
    ("country", "awb", "postal_code"),
    [
        ("AT", "ATTEST00001", "1010"),
        ("BE", "BETEST00001", "1000"),
        ("CH", "CHTEST00001", "8001"),
        ("DK", "DKTEST00001", "1000"),
        ("FI", "FITEST00001", "00100"),
        ("HU", "HUTEST00001", "1011"),
        ("SK", "SKTEST00001", "82101"),
        ("IE", "IETEST00001", "D02AF30"),
        ("FR", "FRTEST00001", "39100"),
        ("LI", "LITEST00001", "9490"),
        ("LU", "LUTEST00001", "1009"),
        ("RS", "RSTEST00001", "11000"),
        ("SI", "SITEST00001", "1000"),
        ("HR", "HRTEST00001", "10000"),
        ("RO", "ROTEST00001", "010011"),
        ("SE", "SETEST00001", "11122"),
    ],
)
async def test_group_leaf_country_end_to_end(country, awb, postal_code):
    """Exercise a synthetic parcel through each country's group-leaf wiring.

    The fixture is CZ-shaped because the detail leaf is not captured for every
    country. The AWBs are deliberately non-live test values; this test covers
    country-specific host, locale and tracking-link dispatch only.
    """
    host = COUNTRIES[country]["host"]
    group_locale = COUNTRIES[country]["group_locale"]
    fixture = _group_shaped_fixture(country, awb)

    session = _session_with(_get_ctx(200, _json.dumps(fixture)))
    body = await async_get_parcel_group(
        session, host, group_locale, awb, postal_code, country=country
    )
    assert body["tuNo"] == awb
    url = session.get.call_args[0][0]
    assert group_locale in url
    assert awb in url

    parcel = normalize_parcel_group(body, country=country, parcel_no=awb)
    assert parcel["barcode"] == awb
    assert parcel["status"] == ParcelStatus.DELIVERED
    assert parcel["delivered"] is True
    assert parcel["url"] == COUNTRIES[country]["tracking_url"].format(parcel_no=awb)


async def test_italy_group_leaf_end_to_end_needs_type_nat():
    """Italy's own real AWB only ever resolved with type=NAT (an HTTP 500 on
    the empty value) — COUNTRIES["IT"]["group_type"] must make that the
    *first* attempt, so this only costs one HTTP call on the fallback leaf,
    not two."""
    awb = "M4663093258"
    fixture = _group_shaped_fixture("IT", "M4 663093258")  # GLS inserted a space
    session = _session_with(
        _get_ctx(404, '{"lastError":"E609"}'),  # primary -> fallback
        _get_ctx(200, _json.dumps({"tuStatus": [fixture]})),  # type=NAT, first try
    )
    body = await async_get_parcel_group(
        session,
        COUNTRIES["IT"]["host"],
        COUNTRIES["IT"]["group_locale"],
        awb,
        "20121",
        country="IT",
    )
    assert body["tuNo"] == "M4 663093258"
    urls = [call[0][0] for call in session.get.call_args_list]
    # Two calls: no wasted second type= attempt, and no rstt030 fill either —
    # this fallback body already carries history, and the fill never replaces
    # one. That rule has to hold on the fallback path too, not just rstt028's.
    assert len(urls) == 2
    assert not any("rstt030" in u for u in urls)
    fallback_url = urls[1]
    assert "type=NAT" in fallback_url

    parcel = normalize_parcel_group(body, country="IT", parcel_no=awb)
    # tuNo carries GLS's inserted space; barcode must still be what the user typed.
    assert parcel["barcode"] == awb
    assert parcel["url"] == COUNTRIES["IT"]["tracking_url"].format(parcel_no=awb)


# ---------------------------------------------------------------------------
# Zones, delivered_at and the status fallback
# ---------------------------------------------------------------------------

_EVENTS = [
    {"date": "2099-01-06", "time": "09:00:00", "evtNo": "11.0", "evtDscr": "out"},
    {"date": "2099-01-05", "time": "14:00:00", "evtNo": "3.0", "evtDscr": "done"},
    {"date": "2099-01-05", "time": "08:00:00", "evtNo": "2.0", "evtDscr": "hub"},
]


def _body(status_info="DELIVERED", history=_EVENTS, retour=False):
    return {
        "progressBar": {"statusInfo": status_info, "retourFlag": retour},
        "history": list(history),
    }


def test_delivered_at_is_the_delivery_event_not_the_newest_event():
    parcel = normalize_parcel_group(_body(), parcel_no=AWB, country="AT")
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] == "2099-01-05T14:00:00+01:00"


def test_delivered_at_is_none_without_a_delivery_event():
    parcel = normalize_parcel_group(
        _body(history=_EVENTS[::2]), parcel_no=AWB, country="AT"
    )
    assert parcel["delivered"] is True
    assert parcel["delivered_at"] is None


def test_returning_delivered_is_not_finished():
    parcel = normalize_parcel_group(_body(retour=True), parcel_no=AWB, country="AT")
    assert parcel["status"] == ParcelStatus.RETURNING
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None


def test_history_timestamps_use_the_country_zone():
    parcel = normalize_parcel_group(
        _body(), parcel_no=AWB, country="IE", include_history=True
    )
    # Dublin is on GMT in January, Vienna one hour ahead.
    assert parcel["history"][0]["timestamp"] == "2099-01-05T08:00:00+00:00"
    parcel = normalize_parcel_group(
        _body(), parcel_no=AWB, country="AT", include_history=True
    )
    assert parcel["history"][0]["timestamp"] == "2099-01-05T08:00:00+01:00"


def test_unknown_country_uses_the_home_assistant_zone():
    original = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(ZoneInfo("Asia/Tokyo"))
    try:
        parcel = normalize_parcel_group(_body(), parcel_no=AWB, country="XX")
    finally:
        dt_util.set_default_time_zone(original)
    assert parcel["delivered_at"] == "2099-01-05T14:00:00+09:00"


def test_unmapped_status_falls_back_to_the_newest_mappable_event(caplog):
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(
            _body(status_info="WEIRD"), parcel_no=AWB, country="AT"
        )
    assert parcel["status"] == ParcelStatus.OUT_FOR_DELIVERY
    assert not [m for m in caplog.messages if "WEIRD" in m]


def test_unmapped_status_without_a_mappable_event_is_unknown_and_warns(caplog):
    with caplog.at_level("WARNING"):
        parcel = normalize_parcel_group(
            _body(status_info="WEIRD", history=[]), parcel_no=AWB, country="AT"
        )
    assert parcel["status"] == ParcelStatus.UNKNOWN
    assert any("WEIRD" in m for m in caplog.messages)
