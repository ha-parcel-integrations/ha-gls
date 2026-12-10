"""Account discovery uses complete snapshots and the shared parcel lifecycle."""

import dataclasses
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gls.account.coordinator import GlsAccountCoordinator
from custom_components.gls.account.countries.dk.session import (
    GlsDkApiError,
    GlsDkAuthError,
)
from custom_components.gls.account.countries.pl.session import GlsPlApiError
from custom_components.gls.const import (
    CONF_COUNTRY,
    CONF_DELIVERED_FILTER_AMOUNT,
    CONF_DELIVERED_FILTER_TYPE,
    DOMAIN,
    ParcelStatus,
)


def raw_parcel(number="EXAMPLE123456", *, delivered=False):
    return {
        "parcelNumber": number,
        "userId": "example-firebase-user",
        "senderName": "Example shop",
        "receiverName": "Example recipient",
        "pickUpCode": "secret-pickup-code",
        "isDelivered": delivered,
        "parcelStatusDtoList": [
            {
                "parcelState": 50 if delivered else 35,
                "eventReasonCombination": 46 if delivered else 5,
                "eventDateTime": "2026-11-10T12:00:00Z",
                "parcelStateText": "Delivered" if delivered else "In transit",
            }
        ],
    }


def account(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:example-firebase-user",
        data={"source": "account", "uid": "example-firebase-user"},
        options={
            CONF_COUNTRY: "DK",
            CONF_DELIVERED_FILTER_TYPE: "parcels",
            CONF_DELIVERED_FILTER_AMOUNT: 100,
        },
    )
    entry.add_to_hass(hass)
    session = SimpleNamespace(
        uid="example-firebase-user", async_get_parcels=AsyncMock()
    )
    return GlsAccountCoordinator(hass, session, entry), session


async def test_empty_account_keeps_polling_and_discovers_new_parcel(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.return_value = {"totalCount": 0, "items": []}
    with patch(
        "custom_components.gls.coordinator.dt_util.now",
        return_value=datetime(2026, 11, 10, 12, tzinfo=UTC),
    ):
        assert await coordinator._async_update_data() == []
        assert coordinator.update_interval.total_seconds() >= 45 * 60
        session.async_get_parcels.return_value = {
            "totalCount": 1,
            "items": [raw_parcel()],
        }
        data = await coordinator._async_update_data()
    assert data[0]["status"] == ParcelStatus.IN_TRANSIT
    assert data[0]["barcode"] == "EXAMPLE123456"
    assert "pickUpCode" not in data[0]["raw"]
    assert coordinator.last_success_time is not None


async def test_delivered_account_keeps_discovery_and_removed_parcel_disappears(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.return_value = {
        "totalCount": 1,
        "items": [raw_parcel(delivered=True)],
    }
    assert await coordinator._async_update_data() == []
    assert len(coordinator.delivered) == 1
    assert coordinator.current_tier_minutes == 45
    assert coordinator.update_interval is not None
    session.async_get_parcels.return_value = {"totalCount": 0, "items": []}
    assert await coordinator._async_update_data() == []
    assert coordinator.delivered == []


async def test_account_counting_a_parcel_it_does_not_send_still_loads(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.return_value = {"totalCount": 1, "items": []}
    assert await coordinator._async_update_data() == []
    assert coordinator.last_success_time is not None


@pytest.mark.parametrize(
    "feed",
    [
        None,
        [],
        {},
        {"totalCount": -1, "items": []},
        {"totalCount": True, "items": []},
        {"totalCount": 0, "items": [raw_parcel()]},
        {"totalCount": 0, "items": None},
        {"totalCount": 1, "items": [None]},
        {
            "totalCount": 1,
            "items": [{"parcelNumber": "", "userId": "example-firebase-user"}],
        },
        {
            "totalCount": 1,
            "items": [{"parcelNumber": 123, "userId": "example-firebase-user"}],
        },
        {
            "totalCount": 1,
            "items": [{"parcelNumber": "OTHER", "userId": "other-account"}],
        },
        {"totalCount": 2, "items": [raw_parcel(), raw_parcel()]},
        {"totalCount": 2, "items": [raw_parcel(), raw_parcel(" EXAMPLE123456 ")]},
    ],
)
async def test_invalid_or_incomplete_feed_never_replaces_snapshot(hass, feed):
    coordinator, session = account(hass)
    coordinator.delivered = [{"barcode": "retained"}]
    coordinator._known_state = {"retained": ParcelStatus.DELIVERED}
    session.async_get_parcels.return_value = feed
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.delivered == [{"barcode": "retained"}]
    assert coordinator._known_state == {"retained": ParcelStatus.DELIVERED}
    assert coordinator.last_success_time is None
    assert coordinator.update_interval is not None


async def test_transport_error_preserves_last_success_and_data(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.return_value = {"totalCount": 1, "items": [raw_parcel()]}
    await coordinator.async_refresh()
    original = coordinator.data
    last_success = coordinator.last_success_time
    session.async_get_parcels.side_effect = GlsDkApiError("request failed")
    await coordinator.async_refresh()
    assert coordinator.data == original
    assert coordinator.last_success_time == last_success
    assert coordinator.last_update_success is False


async def test_auth_failure_becomes_ha_reauth(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.side_effect = GlsDkAuthError("sign-in required")
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("status", [401, 403])
async def test_backend_rejection_is_retried_not_reauthenticated(hass, status):
    coordinator, session = account(hass)
    session.async_get_parcels.side_effect = GlsDkApiError(
        "rejected", status_code=status
    )
    with pytest.raises(UpdateFailed) as failure:
        await coordinator._async_update_data()
    assert failure.value.retry_after is None


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            GlsDkApiError("GLS Denmark request was rejected", status_code=503),
            "GLS account could not be refreshed: "
            "GLS Denmark request was rejected (HTTP 503)",
        ),
        (
            GlsPlApiError("GLS Poland token response was not readable"),
            "GLS account could not be refreshed: "
            "GLS Poland token response was not readable",
        ),
    ],
)
async def test_failure_names_the_step_and_status(hass, error, message):
    """HA logs one line per failure; it has to say which step failed."""
    coordinator, session = account(hass)
    session.async_get_parcels.side_effect = error
    with pytest.raises(UpdateFailed) as failure:
        await coordinator._async_update_data()
    assert str(failure.value) == message


async def test_account_feed_is_read_whole_so_nothing_is_skipped_from_the_fetch(hass):
    coordinator, session = account(hass)
    session.async_get_parcels.return_value = {
        "totalCount": 1,
        "items": [raw_parcel(delivered=True)],
    }
    await coordinator._async_update_data()
    assert len(coordinator.delivered) == 1
    assert coordinator.delivered_codes == set()


@pytest.mark.parametrize(("retry_after", "expected"), [(120, 120), (None, 3600)])
async def test_rate_limit_uses_homeassistant_retry_after(hass, retry_after, expected):
    coordinator, session = account(hass)
    session.async_get_parcels.side_effect = GlsDkApiError(
        "rate limited", status_code=429, retry_after=retry_after
    )
    with pytest.raises(UpdateFailed) as failure:
        await coordinator._async_update_data()
    assert failure.value.retry_after == expected


async def test_account_hands_its_rows_to_live_tracking(hass):
    """The driver's position is read from the account row, never from ``raw``."""
    coordinator, session = account(hass)
    row = raw_parcel()
    session.async_get_parcels.return_value = {"totalCount": 1, "items": [row]}
    with patch.object(
        GlsAccountCoordinator,
        "_live_positions",
        autospec=True,
        return_value={},
    ) as live_positions:
        await coordinator._async_update_data()
    _, entries, raws, live_answers = live_positions.call_args.args
    assert [code for code, _ in entries] == ["EXAMPLE123456"]
    assert raws == {"EXAMPLE123456": row}
    # Live tracking is off by default: no live lookup is made.
    assert live_answers == {}


async def test_account_live_lookup_goes_through_the_country_row(hass):
    coordinator, session = account(hass)
    row = raw_parcel()
    # Denmark has no live lookup.
    assert await coordinator._async_fetch_live("EXAMPLE123456", row) is None
    lookup = AsyncMock(return_value={"status": {}})
    coordinator._country = dataclasses.replace(coordinator._country, live=lookup)
    assert await coordinator._async_fetch_live("EXAMPLE123456", row) == {"status": {}}
    lookup.assert_awaited_once_with(session, row)
