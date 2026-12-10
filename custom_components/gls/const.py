"""Constants for the GLS parcel tracker integration."""

from enum import StrEnum

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform

DOMAIN = "gls"

CONF_SOURCE = "source"
SOURCE_ACCOUNT = "account"
SOURCE_TRACKING = "tracking"
# The session state every account country keeps in entry data, beside its own
# sign-in field (``AccountCountry.login_field``). Nothing else is persisted.
CONF_ACCOUNT_UID = "uid"
CONF_ACCOUNT_REFRESH_TOKEN = "refresh_token"


def is_account_entry(entry: ConfigEntry) -> bool:
    """Whether ``entry`` is an account entry; a missing source means tracking."""
    return entry.data.get(CONF_SOURCE, SOURCE_TRACKING) == SOURCE_ACCOUNT


class ParcelStatus(StrEnum):
    """Carrier-agnostic parcel status.

    Mirrors the enum the other suite integrations (DHL, DPD, PostNL)
    publish on the ``status`` field of each normalised parcel, so
    cross-carrier automations and the aggregator can target
    ``status: out_for_delivery`` regardless of carrier. Listed in roughly
    the order a parcel moves through.
    """

    REGISTERED = "registered"  # Sender announced the parcel; not handed over yet
    IN_TRANSIT = "in_transit"  # In the carrier's network
    OUT_FOR_DELIVERY = "out_for_delivery"  # On a delivery vehicle today
    AT_PICKUP_POINT = "at_pickup_point"  # Arrived at a GLS ParcelShop, ready to collect
    DELIVERED = "delivered"  # Handed over
    RETURNING = "returning"  # Failed delivery, going back to sender
    PROBLEM = "problem"  # Carrier reports an exception/issue
    UNKNOWN = "unknown"  # Raw status we have not mapped yet


PLATFORMS = [
    Platform.BUTTON,
    Platform.CALENDAR,
    Platform.DEVICE_TRACKER,
    Platform.SENSOR,
]

# Every optional key the parcel contract defines. CAPABILITIES below must be a
# subset of this — it exists so a typo in CAPABILITIES fails a test instead of
# silently dropping this carrier off a table on the docs site.
KNOWN_CAPABILITIES = frozenset(
    {
        "weight",
        "dimensions",
        "delivery_window",
        "pickup_point",
        "url",
        "history",
        "contents",
    }
)

# Which optional contract fields each of this carrier's backends actually
# populates — feeds the comparison table on the docs site, one row per
# country. Keyed by the same label the country selector shows the user;
# order here is display order. Keep each value in lockstep with its
# normalize_parcel_<cc>() in tracking/countries/<cc>/__init__.py:
#   Netherlands  — full support: weight, dimensions and the ETA delivery
#                  window (deliveryStatus.etaTimestampMin/Max) all populate.
#   Germany      — weight/dimensions are not in the DTO (confirmed absent by
#                  capture) and there is no delivery-window field either;
#                  pickup_point, url and history still populate.
#   Other        — the pan-EU group-leaf backend (BE, CH, CZ, DK, FI, HU, SK,
#                  AT, IE, FR, LU, RS, SI, HR, IT, RO and SE all route through
#                  it — tracking/countries/group/). Populates
#                  weight (infos[] WEIGHT) and url/history, but not
#                  dimensions, delivery_window or pickup_point — the leaf
#                  response has no dimensions/ETA field, and a locker/shop
#                  name is only unstructured text inside history[]'s
#                  address, not a structured pickup_point. Weight itself
#                  comes from rstt028, which is confirmed on the wire for
#                  CZ and SE only (SE on a real parcel, 2026-11-14) — see each
#                  row's release notes for which countries' rstt028 is
#                  still unverified. Romania is the one row where it is
#                  confirmed *unreachable* with the code off the label: that
#                  form answers E800 there, so an RO parcel added that way
#                  shows status without weight or history.
#   United States — the public summary response has no weight, dimensions or
#                  pickup-point field; url (the generic fallback link) and
#                  history (transitDetails[]) populate. A delivery window is
#                  filled when the payload carries estimatedDeliveryDate, but
#                  no in-flight parcel has shown one yet, so it is pending.
#   Poland       — the keyless national route carries status and a full
#                  eventReasons[] history, but no weight, dimensions or ETA;
#                  a ParcelShop's identity is not in the payload either, only
#                  the fact of a drop-off, so pickup_point stays out.
# This used to be a single CAPABILITIES = the intersection across countries,
# which meant NL's full support was invisible on the docs site the moment a
# second, weaker country landed. Per-variant rows fixed that (2026-08-23) —
# see https://github.com/ha-parcel-integrations/ha-parcel-integrations.github.io.
CAPABILITIES_BY_VARIANT = {
    "Netherlands": frozenset(
        {"weight", "dimensions", "delivery_window", "pickup_point", "url", "history"}
    ),
    "Germany": frozenset({"pickup_point", "url", "history"}),
    # Automatic Danish account source; manual DK tracking stays on "Other".
    "Denmark (account)": frozenset({"url", "history"}),
    # Automatic Polish account source; manual PL tracking stays on "Poland".
    # Weight and history come from the per-parcel details call.
    "Poland (account)": frozenset({"weight", "url", "history"}),
    # Automatic German account source; manual DE tracking stays on "Germany".
    "Germany (account)": frozenset({"url", "history"}),
    "Other": frozenset({"weight", "url", "history"}),
    "Canada": frozenset({"weight", "dimensions", "url", "history"}),
    "United States": frozenset({"url", "history"}),
    "Poland": frozenset({"url", "history"}),
    "Spain and Portugal": frozenset({"weight", "pickup_point", "url", "history"}),
}

# Fields not confirmed yet — the docs site shows them as "awaiting data".
# Move a field into the declaration above once a real parcel shows it.
PENDING_CAPABILITIES_BY_VARIANT = {
    "Germany": frozenset({"delivery_window"}),
    "Canada": frozenset({"delivery_window"}),
    "United States": frozenset({"delivery_window"}),
    # ``pickup_point`` graduated on a real parcel (2026-10-12) that was
    # diverted to a GLS Point and collected there, with a second parcel
    # delivered to the door confirming the negative. ``delivery_window`` is
    # not pending: no code path reads ``state.deliveryDate`` (it has only been
    # seen agreeing with the actual delivery date), so it is not claimed.
    "Denmark (account)": frozenset({"weight", "pickup_point"}),
    # ``pickup_point`` is not parsed: the details payload's ``parcelShop`` has
    # not been seen populated on a real account parcel, so its shape is
    # unknown.
    "Poland (account)": frozenset({"pickup_point"}),
    # ``delivery_window`` is deliberately not mapped for account parcels, so it
    # is not claimed; ``pickup_point`` waits for a real ParcelShop parcel.
    "Germany (account)": frozenset({"pickup_point"}),
}


# Countries whose hubs can show the driver: only these carry a position
# (NL ``deliveryStatus.driverPosition``, DE the real-time tracking service).
# The live-tracking option is offered, and the tracker platform loaded, only
# for a hub in one of them or a German account.
LIVE_TRACKING_COUNTRIES = frozenset({"NL", "DE"})


class GlsLiveRefusedError(Exception):
    """The live lookup refused the request (HTTP 401/403); never fails the poll.

    ``for_round`` (a 403) means this parcel is not asked again while it stays
    out for delivery. A 401 is answered like the GLS app does, with one token
    refresh and one retry; if that is refused too, the transport remembers the
    token and does not ask again until the token has changed (``for_round``
    False), so a stray 401 does not hide the driver for the rest of the day.
    """

    def __init__(self, *, for_round: bool) -> None:
        """Remember whether the refusal holds for the rest of the round."""
        super().__init__("GLS live tracking refused the request")
        self.for_round = for_round


class GlsApiError(Exception):
    """Raised when a GLS parcel-backend call returns an unexpected status.

    Shared across every country's transport (``tracking/countries/nl/``,
    ``tracking/countries/de/``) so ``tracking/coordinator.py``'s single
    ``except (GlsApiError, aiohttp.ClientError)`` branch keeps working
    regardless of which country produced the failure. Lives here rather than
    in ``tracking/api.py`` so a country module can raise it without importing
    ``tracking/api.py`` (which itself imports the country modules — see
    ``tracking/countries/__init__.py``).
    """

    def __init__(self, status_code: int) -> None:
        """Store the status code that triggered the error."""
        super().__init__(f"GLS API request failed with status {status_code}")
        self.status_code = status_code


# Public GLS tracking endpoint (no auth). Keyed on the parcel number + the
# delivery postal code, so it only covers parcels delivered to an address in
# the selected country. Returns 200 + JSON for a known parcel, or HTTP 204
# (no content) for an unknown / not-yet-scanned one. The ``{host}`` and
# ``{culture}`` come from the hub's country (see ``COUNTRIES``).
PARCEL_DETAILS_URL = (
    "https://{host}/api/tracktrace/v1/"
    "{parcel_no}/postalcode/{postal_code}/details/{culture}"
)

# GLS Canada / Dicom exposes an anonymous consumer endpoint of its own. The
# postcode-bearing route is the primary route: it returns the fuller shipment
# response used by the carrier's web tracker. The code-only route is a
# postcode-mismatch fallback implemented in ``tracking/countries/ca/``.
GLS_CA_TRACKING_URL = "https://web.gls-canada.com/api/tracking/{parcel_no}"
GLS_CA_TRACKING_DETAILS_URL = (
    "https://web.gls-canada.com/api/tracking/{postal_code}/{parcel_no}"
)

# GLS US has its own keyless public tracking API — a ``POST`` whose JSON body
# carries the tracking number, not a templated path. It is the only GLS
# backend that is **not** keyed on the delivery postcode at all: the hub still
# asks for one (every GLS hub does, and it stays the default for parcels added
# later), but ``tracking/countries/us/`` never sends it. ``isFreight`` pins the consumer
# parcel surface; the freight half of the same route is out of scope.
GLS_US_TRACKING_URL = (
    "https://connect.gls-us.com/api/public/tracking/"
    "TrackShipmentSummariesByTrackingNumbers"
)

# GLS Poland runs its own national myGLS backend. The ``public/`` prefix is
# keyless (its protected sibling 401s, which is what proves the distinction),
# and the route takes the parcel number **alone** — no postcode, like the US.
# An unknown number answers ``400`` with ``code: mygls-tracking-400(111)``,
# the carrier's semantic not-found; see ``tracking/countries/pl/``.
GLS_PL_TRACKING_URL = (
    "https://mygls.gls-poland.com.pl/api/v1/mygls-tracking/public/tracking/"
    "shipment/track/{parcel_no}"
)

# GLS Spain runs its own national consignee backend, which also answers
# Portuguese consignments. It is the only GLS surface in this integration that
# signs each request, and the only one where the postcode is half the lookup
# key rather than hub validation: the service matches number *and* postcode
# together, so there is no recognition surface at all. One POST returns the
# current state and the full history, so there is no detail fan-out.
GLS_ES_HOST = "api.consignee.gls-spain.es"
GLS_ES_BASE_URL = f"https://{GLS_ES_HOST}/api/v5"
# The path as sent, and also the path that gets signed -- the version prefix
# above is deliberately *not* part of the signed string. See
# ``tracking/countries/es/signing.py``.
GLS_ES_FIND_PATH = "/expeditions/find"
# Fixed value the consumer tracking page carries for every visitor; it is not
# issued or revoked per user, and nothing about a hub changes it. Used only to
# compute ``X-Signature`` -- see ``tracking/countries/es/signing.py`` for the scheme and
# for why it must be recomputed on every attempt.
GLS_ES_SIGNING_KEY = "gls"
# The page identifies itself with this on every call.
GLS_ES_AGENT = "pwa"
# Pinned, never the user's HA locale: the status *sentences* are localized and
# the ``incidence`` mapping reads one of them, so following the user's language
# would silently stop the map matching. See ``tracking/countries/es/``.
GLS_ES_ACCEPT_LANGUAGE = "en_US"

# GLS Italy's *national* search, a third leaf on the same tracking host as the
# pan-EU pair -- and published for IT alone: eleven other country paths answer
# 403 "Access denied!", so this is a better route for Italy and not a
# country-expansion lever.
#
# Used for one thing: history. Italy ships on the group leaves, where the
# overview carries no history at all and history needs ``rstt028`` *plus* the
# recipient postcode (unverified for every group country but CZ). This leaf
# returns the whole history with no postcode, and its ``history[]`` rows are
# the same ``date``/``time``/``evtDscr`` shape the group leaf's are, so they
# drop straight into the existing mapping.
#
# ``type=NAT`` is mandatory and omitting it answers ``400`` with an **HTML**
# body -- which is exactly the shape the suite's standing rule says must never
# be read as a missing parcel, here produced by our own malformed request. So
# it is pinned unconditionally, as GLS Italy's own page does.
GLS_IT_RSTT030_URL = (
    "https://{host}/app/service/open/rest/IT/en/rstt030"
    "?match={awb}&type=NAT&caller=witt002"
)

# GLS France's national consignee service. This integration does NOT track
# French parcels here — France stays on the pan-EU group leaf. It is used for
# one narrow job the group leaves cannot do: resolving the 8-character
# alphanumeric reference a GLS France notification carries, which both leaves
# reject outright (404 E206/E800), into the numeric AWB they do index. The
# reply carries both forms side by side, which is what makes the translation
# possible. Keyless: no cookie, no token, and not even the portal's own
# Origin/Referer headers.
#
# A 404 names the code that was requested ("No command found for code: X"),
# which is the strongest form of semantic not-found this suite recognises —
# it proves the service parsed the input rather than failing before it.
GLS_FR_RESOLVE_URL = (
    "https://public.infra-prod.prod.cloud.fr.gls-group.com"
    "/consignee-ws/api/v1/command/public/codes/{reference}"
)

# GLS Germany has no keyless endpoint: every route on the national parcel
# backend needs the anonymous bearer token ``tracking/countries/de/session.py`` mints
# (``guest-account``, not ``auth: none``). Two hosts: the parcel backend, and a
# group-wide identity service with no country in its path.
GLS_DE_TRACKINGS_HOST = "gls-pakete-de-backend-app.ooh.glsnxt.com"
# Adds a parcel to the app instance *and* returns its full details in the
# same response (200) — the route a code-based integration drives. A repeat
# call for an already-tracked parcel answers 409 with no body.
GLS_DE_TRACKINGS_ADD_URL = f"https://{GLS_DE_TRACKINGS_HOST}/api/v1/trackings"
# Keyed on ``parcelNumber`` (the group ``tuNo``) or the ``id`` UUID — NOT the
# ``trackingReference`` the user typed, which 404s here.
GLS_DE_TRACKING_DETAIL_URL = (
    f"https://{GLS_DE_TRACKINGS_HOST}/api/v1/trackings/{{parcel_number}}"
)
GLS_DE_IDENTITY_HOST = "api-backend.glsnxt.com"
# The one hardcoded exception in the app's auth interceptor: neither of these
# two routes ever carries an ``Authorization`` header.
GLS_DE_REGISTER_URL = (
    f"https://{GLS_DE_IDENTITY_HOST}/ecosystem/user-service/v1/users/register"
)
GLS_DE_VALIDATE_URL = (
    f"https://{GLS_DE_IDENTITY_HOST}/ecosystem/user-service/v1/users/validate"
)
# The real-time tracking service the GLS app asks once a German parcel is
# delivered today: the driver's position, the stops left and an arrival
# window. Keyed on ``parcelNumber``, with the same bearer as the parcel
# backend; ``204`` means no live data. The account inbox has no live block at
# all, and the app lets this answer replace the details' own
# ``realTimeTrackingInformation`` (GLS app 6.3.4).
GLS_DE_RTT_URL = (
    f"https://{GLS_DE_IDENTITY_HOST}/ecosystem/protected/real-time-tracking-service"
    "/v1/rtt/data/countries/de/parcels/{parcel_number}"
)
# The app sends this fixed text, never a real session.
GLS_DE_RTT_SESSION_ID = "KMP-APP-Session"

# The pan-EU GLS group leaves behind the web tracker — keyless,
# host-agnostic, and partitioned by the *consignment record*, not by the
# ``{ISO2}/{lang}`` path segment (a locale switch only). CZ was the first
# ``COUNTRIES`` row routed here (the transport is ``tracking/countries/group/``,
# named for the surface rather than for CZ once AT/IE/FR/SI/HR/IT joined
# it), but nothing below names any one
# country: a later group-leaf country is meant to be one more ``COUNTRIES``
# row pointing at the same transport, not a copy of it. ``rstt028``
# (primary) additionally carries ``history``/weight/references and needs
# the delivery ``postalCode``; ``rstt029`` (fallback, used only on an
# ``E609`` postcode mismatch) resolves by AWB alone. ``caller=witt002`` is
# the web tracker's fixed client id, not a credential — nothing issues or
# revokes it per user. ``millis`` is a cache-buster
# (``int(time.time() * 1000)``); no value has ever been rejected.
GLS_GROUP_RSTT028_URL = (
    "https://{host}/app/service/open/rest/{group_locale}/rstt028/{awb}"
    "?caller=witt002&millis={millis}&tuOwnerCode=&postalCode={postal_code}"
)
# ``type=`` is empty for every plain-numeric AWB seen, but not universal: a
# non-plain-numeric code can need ``type=NAT`` instead, sometimes after an
# outright ``HTTP 500`` on the empty value. The
# ``{type}`` placeholder lets ``tracking/countries/group/``'s fallback retry once with
# the other value on a ``5xx``/``404 E206`` — see its
# ``_async_get_parcel_group_fallback`` and ``COUNTRIES[cc]["group_type"]``.
GLS_GROUP_RSTT029_URL = (
    "https://{host}/app/service/open/rest/{group_locale}/rstt029"
    "?match={awb}&type={type}&caller=witt002&millis={millis}"
)

# The delivery country of a hub, chosen at setup time. Only the Netherlands
# exposes a public, postcode-keyed JSON endpoint today; other GLS countries
# either do not expose one or gate it behind Cloudflare / API registration.
# A country is added here once a working endpoint is confirmed — users
# request theirs via the GitHub issue link shown in the setup form.
CONF_COUNTRY = "country"
DEFAULT_COUNTRY = "NL"

# code -> {host, culture, postcode_regex, postcode_example, tracking_url}.
# ``postcode_regex`` matches a normalised (space-stripped, upper-cased)
# postcode for that country. ``postcode_example`` is shown in the setup form's
# help text and invalid-postcode error, so it must match the country actually
# selected (ha-parcel-integrations/ha-gls#4: it used to be hard-coded to NL's
# format regardless of country). ``tracking_url`` is the consumer deep-link for
# the parcel's ``url`` field: the generic ``gls-group.com`` link intermittently
# returns "package not found" for NL parcels, so NL points at the country site
# ``gls-info.nl``, which needs the postcode as well as the parcel number.
# Countries without a specific entry fall back to ``TRACKING_URL`` below.
#
# DE's ``host``/``culture`` are carried here for schema consistency with NL,
# but its transport (``tracking/countries/de.py``) does not build a URL from them the
# way NL's ``{host}``/``{culture}`` PARCEL_DETAILS_URL does — DE is a bearer
# POST against GLS_DE_TRACKINGS_ADD_URL, and ``culture`` only pins the
# ``Accept-Language`` header — the event text is localized by it, and logic
# must never key off that text. DE has no ``tracking_url`` entry: its ``url``
# reuses the generic ``TRACKING_URL`` fallback below directly, keyed on
# ``parcelNumber``.
#
# CZ has no ``culture`` key at all — deliberately. For NL/DE, ``culture`` is a
# ``nl-NL``-style locale in a *national* URL template; on the group leaves
# the ``{ISO2}/{lang}`` path segment is a locale switch over
# the *same* pan-EU index, not a data partition, and status mapping keys off
# the locale-independent ``progressBar.statusInfo``. Overloading ``culture``
# for that would blur two different concepts, so group-leaf countries get
# their own ``group_locale`` key instead — consumed by ``tracking/countries/group/``'s
# transport, which every group-leaf country below shares by adding one more
# row here rather than copying the package. Every row uses ``/en`` (not its
# native language) for ``group_locale``: the segment is a display switch
# only (proved 2026-08-10: one AWB, identical bodies under three paths), so
# uniform ``/en`` keeps ``raw_status`` consistent across every group-leaf
# country. ``tracking_url`` is a separate, per-country *display* choice and
# is free to use the native language — see AT/FR/IT below.
#
# ``group_type`` is optional (default ``""``) and names the ``type=`` value
# ``tracking/countries/group/``'s ``rstt029`` fallback should try *first*, before the
# other one — the code sweep found two non-plain-numeric codes that
# only resolved with ``type=NAT`` (one after an outright ``HTTP 500`` on the
# empty value). Only Italy sets it; every other row is unaffected by its
# absence, since the fallback always tries both values regardless.
#
# The original group-country batch shipped on 2026-08-24 without a real
# parcel for every country. The later additions use the same confirmed keyless overview
# route; their detail leaf remains a real-parcel follow-up. ``rstt028`` — the
# call that actually carries history/weight/references — is unverified for all
# group countries except CZ. See the release notes for the per-country detail.
COUNTRIES: dict[str, dict[str, str]] = {
    "NL": {
        "host": "apm.gls.nl",
        "culture": "nl-NL",
        "postcode_regex": r"^\d{4}[A-Z]{2}$",
        "postcode_example": "1234AB",
        "tracking_url": (
            "https://www.gls-info.nl/tracking?trackid={parcel_no}&zipcode={postal_code}"
        ),
    },
    "DE": {
        "host": GLS_DE_TRACKINGS_HOST,
        "culture": "de-DE",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "12345",
    },
    "CA": {
        "host": "web.gls-canada.com",
        "culture": "en-CA",
        # Canada Post's standard forward-sortation layout. Normalisation
        # removes the optional space before matching and sending it on wire.
        "postcode_regex": r"^[ABCEGHJKLMNPRSTVXY]\d[A-Z]\d[A-Z]\d$",
        "postcode_example": "K1A 0B1",
        "tracking_url": (
            "https://gls-group.com/CA/en/send-and-receive/track-a-shipment/"
            "?match={parcel_no}"
        ),
    },
    "US": {
        "host": "connect.gls-us.com",
        "culture": "en-US",
        # ZIP or ZIP+4. The US lookup itself never uses the postcode (see
        # GLS_US_TRACKING_URL) — this only validates the hub field, so a
        # typo is still caught at setup like every other country's.
        "postcode_regex": r"^\d{5}(-?\d{4})?$",
        "postcode_example": "90210",
        # No US-specific tracking_url: the only consumer entry point seen is
        # the mobile tracker's own message-link journey, which needs an id
        # the integration never holds. Falls back to TRACKING_URL, as DE does.
    },
    "ES": {
        "host": GLS_ES_HOST,
        "culture": "es-ES",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "28001",
        # Unlike every other tracking_url here, this one is load-bearing: the
        # consumer page keys on the number *and* the postcode, exactly as NL's
        # does. The generic GROUP fallback must NOT be used for ES -- Spanish
        # consignments are not in the pan-EU index (they answer 404 E800
        # there), so the fallback link would show the user a not-found page.
        "tracking_url": "https://mygls.gls-spain.es/e/{parcel_no}/{postal_code}/es",
    },
    "PT": {
        "host": GLS_ES_HOST,
        "culture": "pt-PT",
        # NNNN-NNN; normalisation only strips spaces, so the hyphen is
        # optional here the way PL's is.
        "postcode_regex": r"^\d{4}-?\d{3}$",
        "postcode_example": "1000-001",
        # Portugal has its own consumer host -- the Spanish one does not
        # resolve a Portuguese consignment, and because the page is a Flutter
        # SPA it answers 200 either way, so a wrong host here fails silently
        # rather than visibly. Same /e/{number}/{postcode}/{lang} path shape;
        # the app ships es/en/pt locales, so pt is the native choice, as ES
        # uses es.
        "tracking_url": "https://mygls.gls-portugal.pt/e/{parcel_no}/{postal_code}/pt",
    },
    "PL": {
        "host": "mygls.gls-poland.com.pl",
        "culture": "pl-PL",
        # Polish postcodes are written NN-NNN; the hyphen is optional here
        # because normalisation only strips spaces. The PL lookup does not
        # use the postcode at all (see GLS_PL_TRACKING_URL) — this validates
        # the hub field like every other country's.
        "postcode_regex": r"^\d{2}-?\d{3}$",
        "postcode_example": "00-001",
        # The group tracker resolves Polish numbering too (proven on the
        # wire), and it is the page GLS's own Polish tracking link points at.
        "tracking_url": (
            "https://gls-group.com/PL/en/parcel-tracking/?match={parcel_no}"
        ),
    },
    "CH": {
        "host": "gls-group.eu",
        # Switzerland uses the shared GROUP recipient service. Unlike the
        # country-named group leaves, its official tracker addresses that
        # service directly as GROUP/en.
        "group_locale": "GROUP/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "8001",
        "tracking_url": (
            "https://gls-group.eu/EU/en/parcel-tracking?match={parcel_no}"
        ),
    },
    "LI": {
        "host": "gls-group.com",
        "group_locale": "LI/en",
        # Liechtenstein's postcodes are a reserved block inside the Swiss
        # 4-digit scheme (9485 Nendeln .. 9498 Planken), and the block is the
        # whole country — so the rule is tighter than CH's on purpose rather
        # than a copy of it. GLS Switzerland carries these parcels; the row
        # exists so a Liechtenstein hub is labelled as one, which is all it
        # buys (the pan-EU index is country-independent, so CH already
        # returned the same answer).
        "postcode_regex": r"^94(8[5-9]|9[0-8])$",
        "postcode_example": "9490",
        # No LI consumer site: gls-group.com/LI/{en,de}/parcel-tracking/ 302s
        # into the group 404 handler (checked 2026-10-12), exactly as CH's
        # does, so it reuses the EU entry point CH already points at.
        "tracking_url": (
            "https://gls-group.eu/EU/en/parcel-tracking?match={parcel_no}"
        ),
    },
    "CZ": {
        "host": "gls-group.com",  # .eu and .com are interchangeable
        "group_locale": "CZ/en",
        "postcode_regex": r"^\d{3}\s?\d{2}$",
        "postcode_example": "110 00",
        "tracking_url": (
            "https://gls-group.eu/CZ/en/parcel-tracking?match={parcel_no}"
        ),
    },
    "SK": {
        "host": "gls-group.com",
        "group_locale": "SK/sk",
        "postcode_regex": r"^\d{3}\s?\d{2}$",
        "postcode_example": "821 01",
        "tracking_url": (
            "https://gls-group.eu/SK/sk/sledovanie-zasielok?match={parcel_no}"
        ),
    },
    "AT": {
        "host": "gls-group.com",
        "group_locale": "AT/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1010",
        "tracking_url": (
            "https://gls-group.com/AT/de/paket-verfolgen/?match={parcel_no}"
        ),
    },
    "IE": {
        "host": "gls-group.com",
        "group_locale": "IE/en",
        # Loose on purpose — written from the Eircode format, not from a
        # probe. Space-stripped/upper-cased
        # before matching, so "D02 AF30" -> "D02AF30".
        "postcode_regex": r"^[A-Z0-9]{3}[A-Z0-9]{4}$",
        "postcode_example": "D02AF30",
        "tracking_url": (
            "https://gls-group.com/IE/en/parcel-tracking/?match={parcel_no}"
        ),
    },
    "FR": {
        "host": "gls-group.com",
        "group_locale": "FR/en",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "39100",
        # The group tracker, not moncolis.gls-france.com: the integration
        # only ever holds numeric AWBs for France, moncolis' alphanumeric
        # reference format never becomes a tracked parcel here (rejected
        # outright by both group leaves), and moncolis'
        # {numeric AWB}-shaped URL has never been probed.
        "tracking_url": (
            "https://gls-group.com/FR/fr/suivi-de-colis/?match={parcel_no}"
        ),
    },
    "SI": {
        "host": "gls-group.com",
        "group_locale": "SI/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1000",
        "tracking_url": (
            "https://gls-group.com/SI/sl/sledenje-posiljki/?match={parcel_no}"
        ),
    },
    "HR": {
        "host": "gls-group.com",
        "group_locale": "HR/en",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "10000",
        "tracking_url": (
            "https://gls-group.com/HR/hr/pracenje-paketa/?match={parcel_no}"
        ),
    },
    "IT": {
        "host": "gls-group.com",
        "group_locale": "IT/en",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "20121",
        "tracking_url": (
            "https://gls-group.com/IT/it/servizi-online/ricerca-spedizioni/"
            "?match={parcel_no}&type=NAT"
        ),
        # Italy's own consumer deep-link carries type=NAT unconditionally
        # (evidence for the "per-country convention" hypothesis), and the
        # one real Italian AWB probed
        # only resolved on rstt029 with type=NAT (an HTTP 500 on type=).
        "group_type": "NAT",
    },
    "BE": {
        "host": "gls-group.com",
        "group_locale": "BE/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1000",
        "tracking_url": (
            "https://gls-group.com/BE/vl/pakket-volgen/?match={parcel_no}"
        ),
    },
    "DK": {
        "host": "gls-group.com",
        "group_locale": "DK/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1000",
        "tracking_url": (
            "https://gls-group.com/DK/en/parcel-tracking/?match={parcel_no}"
        ),
    },
    "FI": {
        "host": "gls-group.com",
        "group_locale": "FI/en",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "00100",
        "tracking_url": (
            "https://gls-group.com/FI/fi/laehetysseuranta/?match={parcel_no}"
        ),
    },
    "HU": {
        "host": "gls-group.com",
        "group_locale": "HU/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1011",
        "tracking_url": (
            "https://gls-group.com/HU/hu/csomagkovetes/?match={parcel_no}"
        ),
    },
    "LU": {
        "host": "gls-group.com",
        "group_locale": "LU/en",
        "postcode_regex": r"^\d{4}$",
        "postcode_example": "1009",
        "tracking_url": ("https://gls-group.com/LU/en/track-trace/?match={parcel_no}"),
    },
    "RS": {
        "host": "gls-group.eu",
        "group_locale": "RS/en",
        "postcode_regex": r"^\d{5}$",
        "postcode_example": "11000",
        "tracking_url": (
            "https://gls-group.eu/RS/sr/pracenje-paketa/?match={parcel_no}"
        ),
    },
    "RO": {
        "host": "gls-group.com",
        "group_locale": "RO/en",
        # Six digits, and the one group row whose regex is also enforced
        # server-side: ``rstt028`` answers 400 ``{"attribute": "zipcode"}``
        # on an empty or malformed value instead of a ``lastError``.
        "postcode_regex": r"^\d{6}$",
        "postcode_example": "010011",
        "tracking_url": (
            "https://gls-group.com/RO/ro/urmarire-colet/?match={parcel_no}"
        ),
    },
    "SE": {
        "host": "gls-group.com",
        "group_locale": "SE/sv",
        # Five digits written "NNN NN"; normalisation strips the space before
        # matching, so both forms are accepted. Same rule as CZ and SK.
        "postcode_regex": r"^\d{3}\s?\d{2}$",
        "postcode_example": "111 22",
        # GLS has no Swedish operation of its own -- it reaches Sweden through
        # a logistics partner (DB Schenker/DSV), and a Swedish parcel is
        # nonetheless GLS-numbered and fully in the pan-EU index: confirmed on
        # a real parcel 2026-11-14, detail leaf included. There is no SE
        # consumer site, though: every
        # gls-group.{com,eu}/SE/{en,sv}/ tracking path 302s into the group 404
        # handler (checked 2026-11-14). Reuses the EU entry point CH and LI
        # already point at, which is also the page the requester tracks on.
        "tracking_url": (
            "https://gls-group.eu/EU/en/parcel-tracking?match={parcel_no}"
        ),
    },
}

# Every ``COUNTRIES`` row served by the signed Spanish consignee transport
# (``tracking/countries/es/``). Portugal answers the same host with the same request
# shape *and* the same response contract — confirmed on a real Portuguese
# parcel (2026-10-12), which is what a shared host alone never proves. Its
# consumer *link* host is its own, though; see the PT row above.
ES_COUNTRIES = frozenset({"ES", "PT"})

# Every ``COUNTRIES`` row served by the pan-EU group-leaf transport
# (``tracking/countries/group/``) rather than a national backend — the dispatchers in
# ``tracking/parcels.py`` and ``tracking/api.py`` route on membership here instead of a bare
# ``country == "CZ"`` special case, so a later group-leaf country only needs
# a ``COUNTRIES`` row plus one more entry here.
GROUP_LEAF_COUNTRIES = frozenset(
    {
        "BE",
        "CH",
        "CZ",
        "DK",
        "FI",
        "HU",
        "SK",
        "AT",
        "IE",
        "FR",
        "LI",
        "LU",
        "RS",
        "SI",
        "HR",
        "IT",
        "RO",
        "SE",
    }
)

# Group-leaf countries whose ``rstt028`` — the *detail* leaf, the only one
# carrying history/weight/references — has actually been seen answering 200.
# Everything else in GROUP_LEAF_COUNTRIES ships on the confirmed overview leaf
# with its detail half unproven: the call needs the recipient's own postcode,
# which only a real user has.
#
# So ``tracking/countries/group/`` warns once per country when a detail leaf answers for
# a country that is *not* in here, asking the user to report it. Add the
# country here when that report lands (and move its fields out of
# PENDING_CAPABILITIES_BY_VARIANT if they graduated) — that is what switches
# the warning off. Romania is the counter-example worth remembering: its
# ``rstt028`` is confirmed *unreachable* with the code off the label, so it
# will never arrive here by that route.
GROUP_RSTT028_CONFIRMED = frozenset({"CZ", "SE"})

# Linked from the setup form so users can ask for a country we don't cover
# yet. Country/carrier requests go through the organisation discussion (the
# suite's standard "how a carrier arrives" channel), never a direct issue —
# same URL as this repo's own .github/ISSUE_TEMPLATE/config.yml contact link.
REQUEST_COUNTRY_URL = (
    "https://github.com/ha-parcel-integrations/.github/discussions/new/choose"
)

# Generic fallback tracking deep-link, used for countries without a specific
# ``tracking_url`` in ``COUNTRIES`` (or when the postcode is unknown). Note this
# link is unreliable for NL parcels — see the per-country ``tracking_url``.
TRACKING_URL = "https://gls-group.com/GROUP/en/parcel-tracking?match={parcel_no}"

# Tracked parcels live in the config entry options as a list of
# ``{parcel_no, postal_code}`` dicts — GLS has no account/feed, the user
# enters the codes themselves. DE entries additionally carry an optional
# ``de_parcel_number`` once learned (see below) — NL entries never have it.
CONF_PARCELS = "parcels"
CONF_PARCEL_NO = "parcel_no"
CONF_POSTAL_CODE = "postal_code"

# DE only. The group ``parcelNumber`` (``tuNo``) a tracked parcel resolved to
# on its first successful ``POST`` add — persisted here (not just in
# ``tracking/countries/de/__init__.py``'s in-process cache) so a later HA restart can
# poll it by ``GET`` straight away instead of re-hitting the "already
# tracked, no way to recover its id" 409 gap once more. Set by
# ``tracking/coordinator.py``, read by ``tracking/coordinator.py`` to seed the transport's own
# cache before polling.
CONF_DE_PARCEL_NUMBER = "de_parcel_number"

# DE only. The self-minted anonymous ``appInstanceId``
# lives in ``entry.data``, not ``entry.options`` — it is not a user
# preference, options are rewritten on every parcel add/remove, and
# ``entry.data`` is what ``async_migrate_entry`` already knows how to move.
CONF_DE_APP_INSTANCE_ID = "de_app_instance_id"
# Standard service field name shared by every parcel-suite carrier.
CONF_TRACKING_CODE = "tracking_code"
# The user-set parcel contents, and the optional account an update is limited to.
CONF_CONTENTS = "contents"
CONF_CONFIG_ENTRY_ID = "config_entry_id"

# Delivered-parcels retention: keep delivered parcels visible for the last N
# days, or keep only the N most recent — mirrors the other suite carriers.
CONF_DELIVERED_FILTER_TYPE = "delivered_filter_type"
CONF_DELIVERED_FILTER_AMOUNT = "delivered_filter_amount"
DEFAULT_DELIVERED_FILTER_TYPE = "days"
DEFAULT_DELIVERED_FILTER_AMOUNT = 7

# Dynamic, status-driven polling — unconditional, no user-facing interval
# option.
#
# Quiet window: no polling between these local hours except the two anchors
# below, for overnight / end-of-day catch-up.
QUIET_WINDOW_START_HOUR = 0
QUIET_WINDOW_END_HOUR = 6

# Cadence while polling is active (minutes). Hot = at least one tracked,
# not-yet-delivered parcel is out_for_delivery within HOT_LOOKAHEAD_HOURS of
# its planned_from (or has no planned_from at all); mid = anything else still
# in flight. This is a barcode-based coordinator (Section 2.1): when every
# tracked parcel is delivered, or nothing is tracked, polling stops entirely
# instead of falling to the mid tier — see coordinator.py's
# ``_hottest_tier_minutes``.
HOT_INTERVAL_MINUTES = 15
MID_INTERVAL_MINUTES = 45
HOT_LOOKAHEAD_HOURS = 1

# Small, stable per-install offset added to every computed interval so
# different installs don't all hit an anchor or tier boundary at the same
# second. Deterministic (hash of the config entry id), not random.
STAGGER_MINUTES = 7

# Per-parcel status history is opt-in and off by default, kept identical to
# the other suite carriers. GLS returns the timeline in the same call, so no
# extra request is involved either way.
CONF_INCLUDE_HISTORY = "include_history"
DEFAULT_INCLUDE_HISTORY = False

# Cap each parcel's history to the most recent N events so the attribute
# stays well under HA's ~16 KB state-attribute limit.
HISTORY_MAX_EVENTS = 20

# Opt-in: follow the driver bringing a parcel on the map while GLS tracks the
# delivery round live (a device tracker per parcel). Off by default: the
# position comes near the recipient's address.
CONF_LIVE_TRACKING = "live_tracking"
DEFAULT_LIVE_TRACKING = False
# While a driver is shown, poll this often instead of the hot tier, plus a
# per-install offset of under a minute (the minute-scale stagger would stretch
# two minutes by up to seven).
LIVE_INTERVAL_MINUTES = 2
LIVE_STAGGER_SECONDS = 60


def supports_live_tracking(entry: ConfigEntry) -> bool:
    """Whether ``entry`` can show a driver: a hub or account in NL or DE.

    Account entries store their country in the options too, so one check
    covers both sources (only the German account has a live lookup).
    """
    country = entry.options.get(CONF_COUNTRY, DEFAULT_COUNTRY)
    return str(country).upper() in LIVE_TRACKING_COUNTRIES


def entry_platforms(entry: ConfigEntry) -> list[Platform]:
    """The platforms to load: the driver tracker only where it can work."""
    if supports_live_tracking(entry):
        return list(PLATFORMS)
    return [p for p in PLATFORMS if p is not Platform.DEVICE_TRACKER]
