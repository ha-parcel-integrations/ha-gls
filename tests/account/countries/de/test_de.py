"""German account feed, normalizer, setup hint and Repairs issue — synthetic data only."""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.diagnostics import REDACTED
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gls import async_remove_entry
from custom_components.gls.account.coordinator import (
    GlsAccountCoordinator,
    address_issue_id,
)
from custom_components.gls.account.countries import ACCOUNT_SOURCES
from custom_components.gls.account.countries.de import (
    diagnostics_de,
    live_de,
    normalize_email_de,
    normalize_parcel_de_account,
    parse_feed_de,
    verified_address_de,
)
from custom_components.gls.account.countries.de.session import (
    GlsDeAccountApiError,
    GlsDeAccountAuthError,
    GlsDeAccountSession,
)
from custom_components.gls.account.errors import GlsAccountFeedError
from custom_components.gls.const import CONF_COUNTRY, DOMAIN, ParcelStatus
from custom_components.gls.diagnostics import async_get_config_entry_diagnostics
from custom_components.gls.tracking.countries.de import normalize_parcel_de

UID = "de-user-synthetic"
CODE = "999900000001"
NUMBER = "ZZZZ9999"


def inbox_row(enum="DELIVERY_TODAY", **overrides):
    """A scrubbed inbox row in the shape the account capture showed."""
    row = {
        "id": "00000000-0000-0000-0000-00000000de01",
        "trackingReference": CODE,
        "parcelNumber": NUMBER,
        "name": "My synthetic label",
        "parcelIcon": "PLAIN",
        "deliveryDirection": "INCOMING",
        "deliveredAt": None,
        "latestStatusText": "Das Paket wird voraussichtlich im Laufe des Tages zugestellt.",
        "unlocked": True,
        "archived": False,
        "hasDeliveryAttemptFailed": False,
        "updatedAt": "2026-11-10 08:00:00",
        "addedAt": None,
        "unlockKey": "synthetic-unlock-key",
        "changeDeliveryUrl": "https://example.test/change?k=synthetic",
        "estimate": {
            "deliveryStatus": enum,
            "updatedDeliveryStatus": enum,
            "updatedAt": "2026-11-10 08:05:00",
            "description": "",
            "deliveryHours": None,
        },
        "deliveryEvents": [
            {
                "description": "Das Paket wird voraussichtlich im Laufe des Tages zugestellt.",
                "locationDetails": "Deutschland",
                "coordinates": None,
                "occurrenceDateTime": "2026-11-10 08:00:00",
            },
            {
                "description": "Das Paket wurde durch GLS übernommen.",
                "locationDetails": "Deutschland",
                "coordinates": None,
                "occurrenceDateTime": "2026-11-09 18:00:00",
            },
        ],
    }
    row.update(overrides)
    return row


def feed(*rows, total=None):
    return {"items": list(rows), "totalElements": len(rows) if total is None else total}


# --- login normalisation ---------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("  parcel@example.test ", "parcel@example.test"),
        ("Parcel@Example.test", "Parcel@Example.test"),
        ("", None),
        ("no-at-sign", None),
        ("@example.test", None),
        ("a@nodot", None),
        ("a b@example.test", None),
    ],
)
def test_the_sign_in_email_is_trimmed_and_checked_for_shape(typed, expected):
    assert normalize_email_de(typed) == expected


# --- feed ------------------------------------------------------------------


def test_an_empty_inbox_is_a_complete_empty_feed():
    assert parse_feed_de(feed(), UID) == []


def test_rows_are_keyed_on_the_tracking_reference_else_the_parcel_number():
    row_without_reference = inbox_row(trackingReference=None, parcelNumber="ONLYNUM1")
    entries = parse_feed_de(feed(inbox_row(), row_without_reference), UID)
    assert [code for code, _ in entries] == [CODE, "ONLYNUM1"]


def test_archived_rows_are_skipped_but_still_count_towards_completeness():
    entries = parse_feed_de(
        feed(inbox_row(), inbox_row(trackingReference="X", archived=True)), UID
    )
    assert [code for code, _ in entries] == [CODE]


@pytest.mark.parametrize(
    "bad",
    [
        feed(inbox_row(), total=2),
        feed(inbox_row(), total=0),
        {"items": [inbox_row()], "totalElements": "1"},
        {"items": [inbox_row()]},
        {"items": "x", "totalElements": 1},
        ["x"],
        feed("not-an-object"),
    ],
)
def test_an_incomplete_or_malformed_feed_is_refused(bad):
    with pytest.raises(GlsAccountFeedError):
        parse_feed_de(bad, UID)


def test_a_row_without_any_code_fails_the_whole_feed():
    with pytest.raises(GlsAccountFeedError):
        parse_feed_de(feed(inbox_row(trackingReference="", parcelNumber=None)), UID)


def test_a_repeated_code_keeps_the_first_row():
    first, second = inbox_row(name="first"), inbox_row(name="second")
    entries = parse_feed_de(feed(first, second), UID)
    assert [row["name"] for _, row in entries] == ["first"]


# --- normaliser ------------------------------------------------------------


def test_an_inbox_row_becomes_the_canonical_parcel():
    parcel = normalize_parcel_de_account(inbox_row(), include_history=True)
    assert parcel["carrier"] == "GLS"
    assert parcel["barcode"] == CODE
    assert parcel["status"] is ParcelStatus.OUT_FOR_DELIVERY
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    assert parcel["weight"] is None
    assert parcel["contents"] is None
    assert parcel["raw_status"].startswith("Das Paket wird")
    assert [event["raw_status"] for event in parcel["history"]] == [
        "Das Paket wurde durch GLS übernommen.",
        "Das Paket wird voraussichtlich im Laufe des Tages zugestellt.",
    ]
    assert parcel["history"][0]["timestamp"].startswith("2026-11-09T18:00:00+01:00")
    assert NUMBER in parcel["url"]


def test_history_is_left_out_unless_asked_for():
    assert normalize_parcel_de_account(inbox_row())["history"] is None


@pytest.mark.parametrize(
    ("enum", "status"),
    [
        ("PREADVICE", ParcelStatus.REGISTERED),
        ("ESTIMATE_AVAILABLE_SOON", ParcelStatus.IN_TRANSIT),
        ("DELIVERY_IN_TWO_OR_MORE_DAYS__ESTIMATE_PENDING", ParcelStatus.IN_TRANSIT),
        ("DELIVERY_IN_TWO_OR_MORE_DAYS__ESTIMATE_CONFIRMED", ParcelStatus.IN_TRANSIT),
        ("DELIVERY_IN_ONE_DAY", ParcelStatus.IN_TRANSIT),
        ("DELIVERY_TODAY", ParcelStatus.OUT_FOR_DELIVERY),
        ("DELIVERY_UNSUCCESSFUL", ParcelStatus.PROBLEM),
        ("DELIVERY_DECLINED_BY_CONSIGNEE", ParcelStatus.PROBLEM),
        ("DELIVERY_CANCELLED", ParcelStatus.PROBLEM),
        (
            "COULD_NOT_BE_DELIVERED_TO_OCCUPIED_PARCEL_LOCKER",
            ParcelStatus.PROBLEM,
        ),
        ("DELIVERY_SENT_BACK_TO_WAREHOUSE", ParcelStatus.RETURNING),
        ("RETURNED_TO_DEPOT_FOR_PICKUP", ParcelStatus.AT_PICKUP_POINT),
        ("RETURNED_TO_PARCEL_SHOP_FOR_PICKUP", ParcelStatus.AT_PICKUP_POINT),
    ],
)
def test_the_estimate_enum_decides_the_status(enum, status):
    row = inbox_row(enum, latestStatusText="")
    assert normalize_parcel_de_account(row)["status"] is status


@pytest.mark.parametrize(
    "enum",
    [
        "DELIVERED_TO_RECIPIENT",
        "DELIVERED_TO_NEIGHBOR",
        "DELIVERED_TO_LETTERBOX",
        "DELIVERED_TO_DROPOFF",
        "PICKED_UP_FROM_SHOP",
        "PICKED_UP_FROM_LOCKER",
        "DELIVERY_FINALIZED",
    ],
)
def test_a_delivery_to_a_person_or_a_collection_is_delivered(enum):
    row = inbox_row(enum, deliveredAt="2026-11-10 13:11:58")
    parcel = normalize_parcel_de_account(row)
    assert parcel["status"] is ParcelStatus.DELIVERED
    assert parcel["delivered_at"] == "2026-11-10T13:11:58+01:00"


@pytest.mark.parametrize(
    "enum", ["DELIVERED_TO_PARCEL_SHOP", "DELIVERED_TO_PARCEL_LOCKER"]
)
def test_a_shop_or_locker_handover_is_not_delivered_even_when_delivered_at_is_set(enum):
    """The band-ordering trap: ``deliveredAt`` must not turn a collection point
    into a delivery, and it must not leak into ``delivered_at`` either."""
    row = inbox_row(enum, deliveredAt="2026-11-10 13:11:58")
    parcel = normalize_parcel_de_account(row)
    assert parcel["status"] is ParcelStatus.AT_PICKUP_POINT
    assert parcel["delivered"] is False
    assert parcel["delivered_at"] is None
    assert parcel["pickup"] is True


def test_a_return_with_a_delivery_moment_stays_returning():
    row = inbox_row(
        "DELIVERY_SENT_BACK_TO_WAREHOUSE", deliveredAt="2026-11-10 13:11:58"
    )
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.RETURNING


def test_the_updated_status_wins_over_the_original_one():
    row = inbox_row()
    row["estimate"]["deliveryStatus"] = "DELIVERY_IN_ONE_DAY"
    row["estimate"]["updatedDeliveryStatus"] = "DELIVERY_TODAY"
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.OUT_FOR_DELIVERY
    row["estimate"]["updatedDeliveryStatus"] = None
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.IN_TRANSIT


def test_an_estimate_without_a_status_leaves_the_derivation_alone():
    row = inbox_row(estimate={"description": ""}, latestStatusText="")
    row["deliveryEvents"] = []
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.UNKNOWN


def test_a_failed_attempt_flag_is_a_problem_without_an_enum():
    row = inbox_row(estimate=None, hasDeliveryAttemptFailed=True, latestStatusText="")
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.PROBLEM


def test_an_unseen_estimate_status_warns_once_and_reads_unknown(caplog):
    row = inbox_row("A_BRAND_NEW_STATE", latestStatusText="", deliveryEvents=[])
    with caplog.at_level(logging.WARNING):
        assert normalize_parcel_de_account(row)["status"] is ParcelStatus.UNKNOWN
        assert normalize_parcel_de_account(row)["status"] is ParcelStatus.UNKNOWN
    warnings = [r for r in caplog.records if "A_BRAND_NEW_STATE" in r.getMessage()]
    assert len(warnings) == 1
    assert "Unrecognised GLS Germany status value" in warnings[0].getMessage()


def test_an_unseen_estimate_status_still_yields_to_a_confirmed_status_text():
    row = inbox_row("A_BRAND_NEW_STATE")
    assert normalize_parcel_de_account(row)["status"] is ParcelStatus.OUT_FOR_DELIVERY


def test_an_unseen_delivery_direction_warns_once(caplog):
    row = inbox_row(deliveryDirection="SIDEWAYS")
    with caplog.at_level(logging.WARNING):
        normalize_parcel_de_account(row)
        normalize_parcel_de_account(row)
    assert len([r for r in caplog.records if "deliveryDirection" in r.message]) == 1


@pytest.mark.parametrize("direction", ["UNKNOWN", "INCOMING", "OUTGOING", None])
def test_a_known_delivery_direction_does_not_warn(direction, caplog):
    with caplog.at_level(logging.WARNING):
        normalize_parcel_de_account(inbox_row(deliveryDirection=direction))
    assert not [r for r in caplog.records if "deliveryDirection" in r.message]


def test_an_unknown_top_level_field_warns_once_by_name_and_type(caplog):
    row = inbox_row(somethingNew={"a": 1})
    with caplog.at_level(logging.WARNING):
        normalize_parcel_de_account(row)
        normalize_parcel_de_account(row)
    lines = [r.getMessage() for r in caplog.records if "somethingNew" in r.getMessage()]
    assert len(lines) == 1
    assert "somethingNew: dict" in lines[0]


def test_the_account_only_estimate_block_is_a_known_field(caplog):
    with caplog.at_level(logging.WARNING):
        normalize_parcel_de_account(inbox_row())
    assert "estimate" not in caplog.text


def test_a_manual_response_with_an_estimate_block_warns_but_an_account_row_does_not(
    caplog,
):
    row = inbox_row()
    with caplog.at_level(logging.WARNING):
        normalize_parcel_de_account(row)
        assert "estimate" not in caplog.text
        normalize_parcel_de(row)
    lines = [r.getMessage() for r in caplog.records if "estimate:" in r.getMessage()]
    assert len(lines) == 1
    assert "estimate: dict" in lines[0]


def test_a_drifted_value_survives_in_raw_while_the_mapper_gets_a_safe_copy(caplog):
    row = inbox_row(latestStatusText=7)
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel_de_account(row)
    assert parcel["raw"]["latestStatusText"] == 7
    assert parcel["raw_status"] != 7
    assert "unlockKey" not in parcel["raw"]


def test_raw_is_the_full_row_without_the_unlock_key_and_links():
    parcel = normalize_parcel_de_account(inbox_row())
    raw = parcel["raw"]
    assert "unlockKey" not in raw
    assert "changeDeliveryUrl" not in raw
    assert raw["trackingReference"] == CODE
    assert raw["estimate"]["deliveryStatus"] == "DELIVERY_TODAY"
    assert len(raw["deliveryEvents"]) == 2
    assert "synthetic-unlock-key" not in json.dumps(parcel)


def test_the_input_row_is_not_mutated():
    row = inbox_row()
    normalize_parcel_de_account(row)
    assert row["unlockKey"] == "synthetic-unlock-key"
    assert "estimate" in row


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("deliveryEvents", "not-a-list"),
        ("deliveryEvents", ["not-an-object"]),
        ("estimate", "not-an-object"),
        ("latestStatusText", 7),
        ("deliveredAt", 12345),
    ],
)
def test_schema_drift_warns_once_and_still_publishes_the_parcel(field, value, caplog):
    row = inbox_row(**{field: value})
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel_de_account(row, include_history=True)
        normalize_parcel_de_account(row, include_history=True)
    assert parcel["barcode"] == CODE
    assert isinstance(parcel["status"], ParcelStatus)
    lines = [r for r in caplog.records if "unexpected shape" in r.getMessage()]
    assert len(lines) == 1
    assert f"{field}:" in lines[0].getMessage()


@pytest.mark.parametrize(
    ("field", "value", "target"),
    [
        ("senderInformation", {"name": 5}, "sender"),
        ("recipientName", 5, "receiver"),
        ("shopInformation", {"name": ["x"]}, "pickup_point"),
        ("consigneeInformation", {"name": 5}, "receiver"),
        ("realTimeTrackingInformation", {"senderName": 5}, "sender"),
    ],
)
def test_a_non_string_name_publishes_none_and_warns_once(field, value, target, caplog):
    # No parcel label either, or it would stand in as the sender.
    row = inbox_row(**{field: value, "name": None})
    with caplog.at_level(logging.WARNING):
        parcel = normalize_parcel_de_account(row)
        normalize_parcel_de_account(row)
    assert parcel[target] is None
    assert parcel["raw"][field] == value
    lines = [
        r.getMessage() for r in caplog.records if "unexpected shape" in r.getMessage()
    ]
    assert len(lines) == 1
    assert f"{field}" in lines[0]


def test_drifted_event_fields_do_not_break_history():
    row = inbox_row(
        deliveryEvents=[{"description": 5, "occurrenceDateTime": 6}],
    )
    assert normalize_parcel_de_account(row, include_history=True)["history"] == []


def test_a_row_with_only_a_parcel_number_still_normalizes():
    row = {"parcelNumber": NUMBER}
    parcel = normalize_parcel_de_account(row)
    assert parcel["barcode"] == NUMBER
    assert parcel["status"] is ParcelStatus.UNKNOWN


# --- setup hint, Repairs issue ---------------------------------------------


def _de_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"account:{UID}",
        data={"source": "account", "uid": UID, "email": "parcel@example.test"},
        options={CONF_COUNTRY: "DE"},
    )
    entry.add_to_hass(hass)
    return entry


def _coordinator(hass, entry, *, verified, rows=()):
    session = GlsDeAccountSession(None, uid=UID)
    session.async_get_parcels = AsyncMock(return_value=feed(*rows))
    session.async_has_verified_address = AsyncMock(return_value=verified)
    return GlsAccountCoordinator(hass, session, entry), session


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, address_issue_id(entry))


async def test_no_verified_address_raises_a_warning_that_clears_itself(hass):
    entry = _de_entry(hass)
    coordinator, session = _coordinator(hass, entry, verified=False)
    await coordinator._async_update_data()
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "no_verified_address"
    assert issue.is_fixable is False
    assert issue.translation_placeholders == {"identifier": "parcel@example.test"}
    assert "parcel@example.test" not in address_issue_id(entry)
    assert entry.entry_id in address_issue_id(entry)

    session.async_has_verified_address.return_value = True
    await coordinator._async_update_data()
    assert _issue(hass, entry) is None


async def test_an_unknown_answer_leaves_the_issue_as_it_is(hass):
    entry = _de_entry(hass)
    coordinator, session = _coordinator(hass, entry, verified=False)
    await coordinator._async_update_data()
    session.async_has_verified_address.return_value = None
    await coordinator._async_update_data()
    assert _issue(hass, entry) is not None

    session.async_has_verified_address.return_value = True
    await coordinator._async_update_data()
    session.async_has_verified_address.return_value = None
    await coordinator._async_update_data()
    assert _issue(hass, entry) is None


async def test_the_issue_is_raised_only_after_the_inbox_was_read(hass):
    entry = _de_entry(hass)
    coordinator, session = _coordinator(hass, entry, verified=False)
    session.async_get_parcels.side_effect = GlsDeAccountApiError("down")
    with pytest.raises(Exception):  # noqa: B017 - UpdateFailed
        await coordinator._async_update_data()
    session.async_has_verified_address.assert_not_awaited()
    assert _issue(hass, entry) is None


async def test_a_refused_sign_in_asks_for_reauth_and_checks_nothing(hass):
    entry = _de_entry(hass)
    coordinator, session = _coordinator(hass, entry, verified=False)
    session.async_get_parcels.side_effect = GlsDeAccountAuthError("no")
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
    session.async_has_verified_address.assert_not_awaited()


async def test_the_issue_is_one_per_entry_and_removed_with_it(hass):
    entry = _de_entry(hass)
    coordinator, _ = _coordinator(hass, entry, verified=False)
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert len(ir.async_get(hass).issues) == 1
    await async_remove_entry(hass, entry)
    assert _issue(hass, entry) is None


async def test_removing_an_entry_without_an_issue_is_fine(hass):
    await async_remove_entry(hass, _de_entry(hass))


async def test_a_country_without_the_requirement_never_raises_the_issue(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:pl-user",
        data={"source": "account", "uid": "pl-user"},
        options={CONF_COUNTRY: "PL"},
    )
    entry.add_to_hass(hass)
    session = MagicMock(uid="pl-user")
    session.async_get_parcels = AsyncMock(
        return_value={"items": [], "totalElements": 0}
    )
    coordinator = GlsAccountCoordinator(hass, session, entry)
    await coordinator._async_update_data()
    assert _issue(hass, entry) is None


async def test_discovered_parcels_are_published_with_their_codes(hass):
    entry = _de_entry(hass)
    coordinator, _ = _coordinator(hass, entry, verified=True, rows=[inbox_row()])
    data = await coordinator._async_update_data()
    assert [parcel["barcode"] for parcel in data] == [CODE]
    assert CODE in {code.upper() for code in coordinator.known_codes}


async def test_an_empty_inbox_keeps_polling(hass):
    entry = _de_entry(hass)
    coordinator, _ = _coordinator(hass, entry, verified=True)
    assert await coordinator._async_update_data() == []
    assert coordinator.update_interval is not None


async def test_an_incomplete_inbox_never_replaces_the_snapshot(hass):
    entry = _de_entry(hass)
    coordinator, session = _coordinator(hass, entry, verified=True, rows=[inbox_row()])
    first = await coordinator._async_update_data()
    session.async_get_parcels.return_value = feed(inbox_row(), total=2)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert [p["barcode"] for p in first] == [CODE]


async def test_the_address_check_ignores_a_session_of_another_kind():
    assert await verified_address_de(MagicMock()) is None


# --- setup end to end ------------------------------------------------------


async def test_setup_loads_the_entry_and_persists_a_rotated_token(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"account:{UID}",
        title="GLS Germany account",
        data={
            "source": "account",
            "uid": UID,
            "email": "parcel@example.test",
            "refresh_token": "stored",
        },
        options={CONF_COUNTRY: "DE"},
    )
    entry.add_to_hass(hass)
    with (
        patch.object(
            GlsDeAccountSession,
            "async_get_parcels",
            new=AsyncMock(return_value=feed(inbox_row())),
        ),
        patch.object(
            GlsDeAccountSession,
            "async_has_verified_address",
            new=AsyncMock(return_value=False),
        ),
        patch.object(
            GlsDeAccountSession,
            "async_get_token",
            new=AsyncMock(return_value="token"),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        session = entry.runtime_data.client
        assert isinstance(session, GlsDeAccountSession)
        assert session.refresh_token == "stored"
        assert _issue(hass, entry) is not None
        assert [p["barcode"] for p in entry.runtime_data.coordinator.data] == [CODE]

        # A rotation is saved without wiping the stored email, and without
        # counting as an options edit.
        refresh = AsyncMock()
        entry.runtime_data.coordinator.async_request_refresh = refresh
        session._token_updated(
            {"uid": UID, "email": "", "refresh_token": "rotated", "access_token": "x"}
        )
        await hass.async_block_till_done()
        assert entry.data["refresh_token"] == "rotated"
        assert entry.data["email"] == "parcel@example.test"
        assert "access_token" not in entry.data
        refresh.assert_not_awaited()

        (device,) = dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        assert (DOMAIN, entry.entry_id) in device.identifiers
        assert device.name == "GLS Germany"
        assert await hass.config_entries.async_unload(entry.entry_id)


# --- diagnostics -----------------------------------------------------------


async def test_diagnostics_redact_the_email_names_identity_tokens_and_numbers(hass):
    row = inbox_row(
        recipientName="Example Recipient",
        senderInformation={"name": "Example Sender"},
        consigneeInformation={"name": "Example Recipient"},
        shopInformation={"name": "Example Shop", "street": "Example Street 1"},
    )
    entry = MagicMock()
    entry.data = {
        "source": "account",
        "uid": UID,
        "email": "parcel@example.test",
        "refresh_token": "secret-refresh",
    }
    entry.options = {"country": "DE"}
    coordinator = entry.runtime_data.coordinator
    coordinator.data = [normalize_parcel_de_account(row, include_history=True)]
    coordinator.delivered = []
    coordinator.delivered_codes = set()
    coordinator.current_tier_minutes = 45
    coordinator.update_interval = None

    result = await async_get_config_entry_diagnostics(hass, entry)

    for key in ("uid", "email", "refresh_token"):
        assert result["entry_data"][key] == REDACTED
    dumped = json.dumps(result, ensure_ascii=False)
    for value in (
        UID,
        "parcel@example.test",
        "secret-refresh",
        CODE,
        NUMBER,
        "00000000-0000-0000-0000-00000000de01",
        "Example Recipient",
        "Example Sender",
        "Example Shop",
        "Example Street 1",
        "My synthetic label",
        "synthetic-unlock-key",
    ):
        assert value not in dumped, value
    raw = result["incoming"][0]["raw"]
    # The status vocabulary stays readable: it is what a report needs.
    assert raw["estimate"]["deliveryStatus"] == "DELIVERY_TODAY"


async def test_diagnostics_show_the_address_statuses_never_the_addresses(hass):
    entry = MagicMock()
    entry.data = {"source": "account", "uid": UID, "email": "parcel@example.test"}
    entry.options = {"country": "DE"}
    session = GlsDeAccountSession(MagicMock(), uid=UID)
    session.address_statuses = ["UNVERIFIED"]
    coordinator = MagicMock(spec=GlsAccountCoordinator)
    coordinator.account_diagnostics = lambda: ACCOUNT_SOURCES["DE"].diagnostics(session)
    coordinator.data = []
    coordinator.delivered = []
    coordinator.delivered_codes = set()
    coordinator.current_tier_minutes = 45
    coordinator.update_interval = None
    entry.runtime_data.coordinator = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["account"] == {"email_address_statuses": ["UNVERIFIED"]}
    assert "parcel@example.test" not in json.dumps(result)


@pytest.mark.parametrize(
    ("code", "expected"), [("DE", {"email_address_statuses": None}), ("DK", {})]
)
def test_the_coordinator_asks_its_country_for_diagnostics(code, expected):
    coordinator = MagicMock(spec=GlsAccountCoordinator)
    coordinator._country = ACCOUNT_SOURCES[code]
    coordinator._account_session = GlsDeAccountSession(MagicMock(), uid=UID)
    assert GlsAccountCoordinator.account_diagnostics(coordinator) == expected


def test_the_address_diagnostics_ignore_a_session_of_another_kind():
    assert diagnostics_de(MagicMock()) == {}


def test_the_row_in_the_registry_matches_the_session_and_the_settings_key():
    country = ACCOUNT_SOURCES["DE"]
    assert country.login_field == "email"
    assert country.device_name == "GLS Germany"
    assert country.title == "GLS Germany account"
    assert country.session_class is GlsDeAccountSession


async def test_live_de_asks_the_session_by_parcel_number():
    session = MagicMock(spec=GlsDeAccountSession)
    session.async_get_live = AsyncMock(return_value={"status": {}})
    assert await live_de(session, {"parcelNumber": " P1 "}) == {"status": {}}
    session.async_get_live.assert_awaited_once_with("P1")
    assert await live_de(session, {"parcelNumber": "  "}) is None
    assert await live_de(session, {"trackingReference": "R"}) is None
    assert await live_de(MagicMock(), {"parcelNumber": "P1"}) is None
