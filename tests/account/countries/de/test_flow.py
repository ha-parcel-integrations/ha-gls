"""The German account's setup and reauth steps."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gls.account.countries.de.session import (
    GlsDeAccountApiError,
    GlsDeAccountAuthError,
)
from custom_components.gls.config_flow import GlsConfigFlow
from custom_components.gls.const import CONF_COUNTRY, DOMAIN

_LOGIN = (
    "custom_components.gls.account.countries.de.session.GlsDeAccountSession.async_login"
)
_ADDRESS = (
    "custom_components.gls.account.countries.de.session."
    "GlsDeAccountSession.async_has_verified_address"
)
_STATE = {
    "uid": "de-user-synthetic",
    "email": "parcel@example.test",
    "refresh_token": "private-refresh",
}
_FORM = {"email": "parcel@example.test", "password": "private-password"}


async def _open(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "account"}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_COUNTRY: "de"}
    )


async def test_the_sign_in_form_asks_for_email_and_password(hass):
    result = await _open(hass)
    assert result["step_id"] == "de"
    assert list(result["data_schema"].schema) == ["email", "password"]


async def test_a_verified_address_creates_the_entry_at_once(hass):
    result = await _open(hass)
    with (
        patch(_LOGIN, new=AsyncMock(return_value=_STATE)),
        patch(_ADDRESS, new=AsyncMock(return_value=True)),
        patch("custom_components.gls.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _FORM
        )
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert result["title"] == "GLS Germany account"
    assert result["data"] == {"source": "account", **_STATE}
    assert result["result"].unique_id == "account:de-user-synthetic"
    assert result["options"][CONF_COUNTRY] == "DE"
    assert "password" not in result["data"]


async def test_no_verified_address_explains_then_finishes_without_blocking(hass):
    result = await _open(hass)
    with (
        patch(_LOGIN, new=AsyncMock(return_value=_STATE)),
        patch(_ADDRESS, new=AsyncMock(return_value=False)),
        patch("custom_components.gls.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _FORM
        )
        assert result["type"] == "form"
        assert result["step_id"] == "no_verified_address"
        assert list(result["data_schema"].schema) == []
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert result["data"] == {"source": "account", **_STATE}
    assert result["result"].unique_id == "account:de-user-synthetic"


async def test_the_hint_step_without_a_pending_sign_in_aborts(hass):
    flow = GlsConfigFlow()
    flow.hass = hass
    result = await flow.async_step_no_verified_address({})
    assert result["type"] == "abort"
    assert result["reason"] == "no_pending_account"


async def test_an_unknown_address_state_does_not_show_the_hint(hass):
    result = await _open(hass)
    with (
        patch(_LOGIN, new=AsyncMock(return_value=_STATE)),
        patch(_ADDRESS, new=AsyncMock(return_value=None)),
        patch("custom_components.gls.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _FORM
        )
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"


async def test_a_duplicate_account_is_rejected_before_the_hint(hass):
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:de-user-synthetic",
        data={"source": "account", **_STATE},
        options={CONF_COUNTRY: "DE"},
    ).add_to_hass(hass)
    result = await _open(hass)
    with (
        patch(_LOGIN, new=AsyncMock(return_value=_STATE)),
        patch(_ADDRESS, new=AsyncMock(return_value=False)),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _FORM
        )
    assert result["type"] == "abort"
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (GlsDeAccountAuthError("private"), "invalid_auth"),
        (GlsDeAccountApiError("private"), "cannot_connect"),
    ],
)
async def test_sign_in_errors_are_sanitized(hass, exc, error):
    result = await _open(hass)
    with patch(_LOGIN, new=AsyncMock(side_effect=exc)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _FORM
        )
    assert result["errors"] == {"base": error}


async def test_a_typed_email_that_cannot_be_one_is_rejected_without_a_request(hass):
    result = await _open(hass)
    with patch(_LOGIN, new=AsyncMock()) as login:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"email": "not-an-email", "password": "x"}
        )
    login.assert_not_awaited()
    assert result["errors"] == {"email": "invalid_email"}


async def test_the_typed_email_is_trimmed_before_sign_in(hass):
    result = await _open(hass)
    with (
        patch(_LOGIN, new=AsyncMock(return_value=_STATE)) as login,
        patch(_ADDRESS, new=AsyncMock(return_value=True)),
        patch("custom_components.gls.async_setup_entry", return_value=True),
    ):
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"email": "  parcel@example.test ", "password": "private-password"},
        )
        await hass.async_block_till_done()
    login.assert_awaited_once_with("parcel@example.test", "private-password")


async def test_reauth_asks_only_for_the_password_and_shows_no_address_hint(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:de-user-synthetic",
        data={"source": "account", **_STATE},
        options={CONF_COUNTRY: "DE"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["identifier"] == "parcel@example.test"
    address = AsyncMock(return_value=False)
    with (
        patch(
            _LOGIN,
            new=AsyncMock(return_value={**_STATE, "refresh_token": "rotated"}),
        ) as login,
        patch(_ADDRESS, new=address),
        patch("custom_components.gls.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "private-password"}
        )
        await hass.async_block_till_done()
    login.assert_awaited_once_with("parcel@example.test", "private-password")
    address.assert_not_awaited()
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_successful"
    assert entry.data["refresh_token"] == "rotated"


async def test_reauth_cannot_switch_to_another_account(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account:de-user-synthetic",
        data={"source": "account", **_STATE},
        options={CONF_COUNTRY: "DE"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    with patch(_LOGIN, new=AsyncMock(return_value={**_STATE, "uid": "someone-else"})):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "private-password"}
        )
    assert result["type"] == "abort"
    assert result["reason"] == "reauth_account_mismatch"
