"""Thin per-country dispatcher for the GLS transport layer.

``GlsApiClient`` is constructed once per config entry (in ``__init__.py``)
and used by the coordinator without it needing to know which country it is
talking to. All the actual HTTP mechanics live in ``tracking/countries/<code>.py``;
this class only picks the right one and forwards ``async_get_parcel`` to it.

``GlsApiError`` is defined in ``const.py`` (not here) so a country module can
raise it without an import cycle back through this file — re-exported here so
existing imports (``from .api import GlsApiClient, GlsApiError``) and test
patch targets (``custom_components.gls.tracking.api.GlsApiClient.async_get_parcel``)
keep working unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import aiohttp

from ..const import DEFAULT_COUNTRY, ES_COUNTRIES, GROUP_LEAF_COUNTRIES, GlsApiError
from .countries.ca import async_get_parcel_ca
from .countries.de import async_get_parcel_de, async_get_rtt_de
from .countries.es import async_get_parcel_es
from .countries.fr import async_resolve_reference_fr, needs_resolving
from .countries.group import async_get_parcel_group
from .countries.nl import async_get_parcel_nl
from .countries.pl import async_get_parcel_pl
from .countries.us import async_get_parcel_us

if TYPE_CHECKING:
    from .countries.de.session import GlsDeSession

__all__ = ["GlsApiClient", "GlsApiError"]


class GlsApiClient:
    """Dispatches ``async_get_parcel`` to the hub's country transport.

    NL needs only the session, host and culture (a bare keyless ``GET``).
    DE additionally needs a :class:`~.countries.de.session.GlsDeSession` for
    its bearer token — pass it as ``de_session`` when ``country="DE"``.
    Constructing a DE client without one is a configuration bug, not a
    runtime API failure, so it raises ``RuntimeError`` rather than
    ``GlsApiError``. Every ``GROUP_LEAF_COUNTRIES`` member needs
    ``group_locale`` (the group leaf's ``{ISO2}/{lang}`` path segment)
    instead of ``culture`` — see ``const.py``'s ``COUNTRIES`` docstring for
    why the two aren't the same key.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        culture: str,
        *,
        country: str = DEFAULT_COUNTRY,
        de_session: GlsDeSession | None = None,
        group_locale: str | None = None,
    ) -> None:
        """Initialise the client for one hub's country."""
        self._session = session
        self._host = host
        self._culture = culture
        self._country = country
        self._de_session = de_session
        self._group_locale = group_locale

    async def async_get_live(self, raw: dict) -> dict | None:
        """The live lookup for one parcel out for delivery, where the country has one.

        Only Germany does: its real-time tracking service, keyed on the
        ``parcelNumber`` of the details. ``None`` everywhere else, for a
        payload without that number (the pending placeholder), and for an
        international parcel, which the GLS app never looks up live either.
        """
        if self._country != "DE" or self._de_session is None:
            return None
        if raw.get("isInternational") is True:
            return None
        number = raw.get("parcelNumber")
        if not isinstance(number, str) or not number.strip():
            return None
        return await async_get_rtt_de(self._session, self._de_session, number.strip())

    async def async_get_parcel(self, parcel_no: str, postal_code: str) -> dict | None:
        """Fetch one parcel's tracking details via the hub's country transport."""
        if self._country == "DE":
            if self._de_session is None:
                raise RuntimeError(
                    "GlsApiClient built with country='DE' but no de_session"
                )
            return await async_get_parcel_de(
                self._session, self._de_session, parcel_no, postal_code
            )
        if self._country == "CA":
            return await async_get_parcel_ca(self._session, parcel_no, postal_code)
        if self._country == "US":
            return await async_get_parcel_us(self._session, parcel_no, postal_code)
        if self._country == "PL":
            return await async_get_parcel_pl(self._session, parcel_no, postal_code)
        if self._country in ES_COUNTRIES:
            return await async_get_parcel_es(self._session, parcel_no, postal_code)
        if self._country in GROUP_LEAF_COUNTRIES:
            if self._group_locale is None:
                raise RuntimeError(
                    f"GlsApiClient built with country={self._country!r} "
                    "but no group_locale"
                )
            awb = parcel_no
            if self._country == "FR" and needs_resolving(parcel_no):
                # France only: translate the alphanumeric reference a GLS
                # France notification carries into the numeric AWB the group
                # index actually holds. A plain numeric code never gets here,
                # and a failed translation falls through with the original
                # code, so this can only add successes. See ``tracking/countries/fr/``.
                awb = (
                    await async_resolve_reference_fr(self._session, parcel_no)
                    or parcel_no
                )
            return await async_get_parcel_group(
                self._session,
                self._host,
                self._group_locale,
                awb,
                postal_code,
                country=self._country,
            )
        return await async_get_parcel_nl(
            self._session, self._host, self._culture, parcel_no, postal_code
        )
