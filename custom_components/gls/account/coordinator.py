"""Automatic parcel discovery for a GLS account, whatever its country."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..const import DOMAIN, MID_INTERVAL_MINUTES
from ..coordinator import GlsBaseCoordinator
from .countries import AccountSession, account_country
from .errors import GlsAccountApiError, GlsAccountAuthError, GlsAccountFeedError


def address_issue_id(entry: ConfigEntry) -> str:
    """The Repairs issue id for an entry whose account has no verified address."""
    return f"no_verified_address_{entry.entry_id}"


class GlsAccountCoordinator(GlsBaseCoordinator):
    """Poll a complete account feed while reusing the shared entity lifecycle."""

    def __init__(
        self, hass: HomeAssistant, session: AccountSession, entry: ConfigEntry
    ) -> None:
        """Initialize account discovery."""
        super().__init__(hass, entry)
        self._account_session = session
        self._country = account_country(entry)

    def account_diagnostics(self) -> dict[str, Any]:
        """The account country's own diagnostics, where it has any."""
        if self._country.diagnostics is None:
            return {}
        return self._country.diagnostics(self._account_session)

    async def _async_poll(self) -> list[dict]:
        """Validate the full feed before changing entities or firing events."""
        try:
            feed = await self._account_session.async_get_parcels()
        except GlsAccountAuthError as err:
            raise ConfigEntryAuthFailed("GLS account requires sign-in") from err
        except GlsAccountApiError as err:
            # ``GlsAccountApiError``'s contract: fixed text and a status code,
            # never a remote value — so both are safe to surface, and without
            # them HA's one-line "Error fetching" log hides which step failed.
            status = f" (HTTP {err.status_code})" if err.status_code else ""
            raise UpdateFailed(
                f"GLS account could not be refreshed: {err}{status}",
                retry_after=(err.retry_after or 3600)
                if err.status_code == 429
                else None,
            ) from err
        try:
            items = self._country.parse_feed(feed, self._account_session.uid)
        except GlsAccountFeedError as err:
            raise UpdateFailed(str(err)) from err
        await self._async_sync_address_issue()
        entries = [
            (
                number,
                self._country.normalize(raw, include_history=self._include_history),
            )
            for number, raw in items
        ]
        raws = dict(items)
        return self._finish_update(
            entries,
            successful=True,
            discovery_minutes=MID_INTERVAL_MINUTES,
            raws=raws,
            live_answers=await self._async_live_answers(entries, raws),
        )

    async def _async_fetch_live(self, code: str, raw: dict) -> dict | None:
        """The account country's live lookup, where it has one."""
        if self._country.live is None:
            return None
        return await self._country.live(self._account_session, raw)

    async def _async_sync_address_issue(self) -> None:
        """Raise or clear the "nothing to find yet" Repairs issue.

        Only for a country whose account finds parcels once something is set
        up in the GLS app. An unknown answer leaves the issue as it is.
        """
        check = self._country.verified_address
        if check is None:
            return
        verified = await check(self._account_session)
        issue_id = address_issue_id(self.config_entry)
        if verified is False:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="no_verified_address",
                translation_placeholders={
                    "identifier": self.config_entry.data[self._country.login_field]
                },
            )
        elif verified:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
