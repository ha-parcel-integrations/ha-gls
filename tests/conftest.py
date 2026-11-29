"""pytest configuration for the GLS test suite."""

import sys

import pytest
from pytest_homeassistant_custom_component.plugins import hass  # noqa: F401

from custom_components.gls.account.countries.de import (
    _row_shapes_logged,
    _unseen_directions_logged,
    session as de_account_session,
)
from custom_components.gls.tracking.countries import (
    ca,
    de,
    es,
    fr,
    group,
    it,
    nl,
    pl,
    us,
)
from custom_components.gls.tracking.countries.de import session


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Make ``custom_components.gls`` loadable from config-flow / setup tests."""
    return


@pytest.fixture(autouse=True)
def reset_one_shot_warnings():
    """Clear the "already warned this session" flags between tests.

    They are module-level by design -- a user must not be told about the
    same unmapped status or unconfirmed field on every poll -- but that also
    makes them leak across tests, so whether a warning fires would otherwise
    depend on test order.
    """
    de._recaptcha_warned = False
    de._unmapped_enum_logged.clear()
    de._unmapped_delivered_to_logged.clear()
    de._status_text_pairs_logged.clear()
    de._unexpected_keys_logged.clear()
    de._time_frame_type_logged = False
    session._token_lifetime_warned_hours.clear()
    session._recaptcha_warned = False
    group._outage_warned = False
    group._postcode_mismatch_warned.clear()
    group._unmapped_status_logged.clear()
    group._unmapped_event_logged.clear()
    group._unexpected_keys_logged.clear()
    group._history_order_warned = False
    group._unparseable_timestamp_warned = False
    group._weight_format_logged.clear()
    group._unexpected_info_type_logged.clear()
    group._type_retry_warned.clear()
    nl._unmapped_states_logged.clear()
    ca._unmapped_statuses_logged.clear()
    ca._unexpected_shapes_logged.clear()
    ca._unparseable_timestamps_logged.clear()
    us._unmapped_statuses_logged.clear()
    us._unexpected_shapes_logged.clear()
    us._unparseable_timestamps_logged.clear()
    pl._unmapped_statuses_logged.clear()
    pl._unmapped_events_logged.clear()
    pl._unexpected_keys_logged.clear()
    pl._unparseable_timestamps_logged.clear()
    pl._history_order_warned = False
    pl._shop_delivery_warned = False
    es._unmapped_statuses_logged.clear()
    es._unmapped_incidences_logged.clear()
    es._unexpected_keys_logged.clear()
    es._stored_seen = False
    es._delivery_date_in_flight_warned = False
    es._orphan_parcel_shop_warned = False
    _row_shapes_logged.clear()
    _unseen_directions_logged.clear()
    de_account_session._unseen_address_statuses_logged.clear()
    de_account_session._address_shape_logged = False
    de_account_session._page_cap_logged = False
    fr._resolved.clear()
    fr._failures_logged.clear()
    it._failures_logged.clear()


if sys.platform == "win32":
    # pytest-homeassistant-custom-component blocks socket *creation*
    # (``disable_socket(allow_unix_socket=True)``) in its per-test setup hook.
    # That is fine on Linux, where asyncio's self-pipe is an AF_UNIX
    # socketpair — but Windows event loops build theirs from AF_INET sockets,
    # so every async test dies with ``SocketBlockedError`` while the event
    # loop fixture is being created. Neutralise the creation block on Windows
    # and keep the network guard as the plugin's connect-time allowlist
    # (``socket_allow_hosts(["127.0.0.1"])``, applied right before the
    # ``disable_socket`` call we swallow here).
    import pytest_socket

    pytest_socket.disable_socket = lambda allow_unix_socket=False: None

    # HA's aiohttp helper hardcodes aiohttp's AsyncResolver, whose aiodns
    # backend refuses the Proactor loop the suite runs on under Windows.
    # Swap in the threaded resolver for the tests — no test resolves DNS.
    from aiohttp.resolver import ThreadedResolver
    import homeassistant.helpers.aiohttp_client as _ha_aiohttp_client

    _ha_aiohttp_client.AsyncResolver = ThreadedResolver
