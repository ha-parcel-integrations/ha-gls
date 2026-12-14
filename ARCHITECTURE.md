# Architecture

How `ha-gls` is built and why it is built that way. `CLAUDE.md` is the short
list of things not to get wrong; this file is the reasoning behind it.

Two things drive everything else. Manual tracking has **no consumer account or
parcel feed**, so the user enters tracking codes and a hub is keyed by postcode
rather than by login. And GLS is not one backend but six: a keyless national GET
for the Netherlands, a postcode-enhanced keyless GET for Canada, a keyless JSON
POST for the United States, a keyless national GET for Poland, a stateful
bearer-token POST for Germany, and a keyless pan-EU group index serving
fourteen more countries.

On top of that, the optional account mode (Denmark, Poland, Germany) shares the same GLS entities
and canonical parcel contract but discovers incoming packages from the user's
account instead; it has its own authenticated session and account coordinator,
without changing manual Danish tracking.

This is the suite's first multi-country carrier, so the country-package pattern
originated here. DPD followed it later with a different dispatch point — check
each repo rather than assuming they match.

## Project layout

```
custom_components/gls/
├── __init__.py          setup, entry migration, transport construction, first refresh
├── const.py             COUNTRIES, GROUP_LEAF_COUNTRIES, ParcelStatus, CAPABILITIES_BY_VARIANT, GlsApiError
├── coordinator.py       GlsBaseCoordinator: dynamic polling, events, active/delivered split
├── parcels.py           shared pure helpers (filters, sort) — no I/O, no HA objects
├── timeutils.py         timestamp parsing shared across countries
├── config_flow.py       account/tracking setup menu, reauth and source-specific options
├── sensor.py            summary, per-parcel, pickup and diagnostic sensors
├── button.py            refresh button
├── calendar.py          read-only deliveries calendar
├── services.py          gls.track_parcel / gls.untrack_parcel (shared across hubs)
├── device.py            device registry helpers
├── device_trigger.py    device automation triggers
├── diagnostics.py       redacted diagnostics
├── account/             Account source
│   ├── coordinator.py   account discovery and continuous scheduling (country-agnostic)
│   ├── errors.py        shared account errors every country session raises
│   └── countries/       __init__.py: ACCOUNT_SOURCES registry, one row per account country
│       ├── de/          Azure B2C login (email): __init__.py (feed + normalizer) + session.py (headless OAuth, inbox, email addresses)
│       ├── dk/          Firebase login: __init__.py (normalizer) + session.py (sign-in lifecycle)
│       └── pl/          Azure B2C login: __init__.py (normalizer) + session.py (headless OAuth + session)
└── tracking/            tracking-number source
    ├── api.py           GlsApiClient — the per-country dispatcher (thin)
    ├── coordinator.py   GlsCoordinator: poll loop over the tracked parcels, DE state
    ├── parcels.py       normalize_parcel — dispatch to the country normalizers
    └── countries/
        ├── nl/          keyless national GET + normalize + status map
        ├── ca/          postcode-enhanced keyless GET + normalize + status map
        ├── us/          keyless POST + newest-of-several-shipments selection
        ├── pl/          keyless national GET + Polish-text event map
        ├── es/          signed POST: __init__.py (transport) + signing.py (pure HMAC)
        ├── de/          bearer POST: __init__.py (transport) + session.py (lifecycle)
        ├── fr/          reference -> AWB resolver only; France tracks on group/
        ├── it/          national history leaf only; Italy tracks on group/
        └── group/       pan-EU rstt028/rstt029 leaves + normalize + status map
```

`GlsApiError` is defined in `const.py`, not `tracking/api.py`, so a country
package can raise it without an import cycle back through the dispatcher. It is
re-exported from `tracking/api.py` so `from .api import GlsApiClient,
GlsApiError` and existing test patch targets keep working.

## Transports and dispatch

**The dispatch point is `GlsApiClient.async_get_parcel` in `tracking/api.py`**, not the
coordinator. The coordinator polls a flat list of `(parcel_no, postal_code)`
pairs and never learns which country it is talking to. (DPD puts its dispatch
in the coordinator instead; do not "align" the two — GLS's per-parcel fetch has
no account-level list call to branch on. The separate account coordinator
handles Danish account discovery.)

| Country | Transport | Auth | Entry point |
|---|---|---|---|
| **NL** | national GET | keyless | `async_get_parcel_nl` |
| **CA** | postcode-enhanced national GET | keyless | `async_get_parcel_ca` |
| **US** | national JSON POST, no postcode | keyless | `async_get_parcel_us` |
| **PL** | national GET, no postcode | keyless | `async_get_parcel_pl` |
| **DE** | bearer POST | anonymous app instance + token | `async_get_parcel_de` |
| **ES / PT** | national signed JSON POST, postcode in the key | signed request | `async_get_parcel_es` |
| **18 group leaves** | pan-EU `rstt028`/`rstt029` | keyless | `async_get_parcel_group` |

Two countries additionally consult a **second** endpoint, and neither of them
is tracked there — both still take their status and mapping from the leaf
they already shipped on:

| Country | Second call | For | Entry point |
|---|---|---|---|
| **FR** | national `consignee-ws` | translating the alphanumeric reference into the numeric AWB, before the group call | `async_resolve_reference_fr` |
| **IT** | national `rstt030` | history, when the group body carries none | `async_get_history_it` |

Each hub stores its choice in `entry.options[CONF_COUNTRY]`, and `COUNTRIES`
in `const.py` holds 25 rows: `NL`, `CA`, `US`, `PL`, `DE`, `ES`, `PT`, and the group
leaves `BE`, `CH`, `CZ`, `DK`, `FI`, `HU`, `SK`, `AT`, `IE`, `FR`, `LI`, `LU`, `RS`,
`SI`, `HR`, `IT`, `RO`, `SE`.
Each row carries a host, a postcode regex, and either a `culture` or a
`group_locale` (below). Constructing a `country="DE"` client without a
`GlsDeSession` raises `RuntimeError`, not `GlsApiError` — that is a wiring bug,
not a runtime API failure.

## Key design decisions

### Optional account mode

Setup opens on a menu (`async_step_user`) that chooses the source before any
country: `account` asks for the account's country (Denmark, Poland or Germany) and then
signs in (`async_step_dk` / `async_step_pl` / `async_step_de`), `tracking` asks for the hub's
country and postcode.
Account code lives in `account/`, with one `account/countries/<code>/` package
per account country; tracking-number code lives in `tracking/`; modules both
share stay at the top level.

What differs between account countries lives in one registry,
`ACCOUNT_SOURCES` in `account/countries/__init__.py`: the session class (the
row restores it from `uid` and refresh token; the sign-in identifier is learned
at sign-in only), the sign-in field — the session module's `LOGIN_FIELD` — and
how it is normalized (`normalize_login`), the feed validator
(`parse_feed`), the normalizer and the fixed device name. The registry's order
is also the account-country selector's, so there is no second list to keep in
step. Every `parse_feed` opens with the shared completeness gate in
`account/feed.py`, and every normalizer publishes `raw` only through
`account/normalize.py`: the allowlist `pick` (DK) or `scrub` (PL, DE). Setup, the account coordinator and `device.py` read that row and
hold no per-country logic. The one per-country seam is the config flow's named
sign-in step (`async_step_dk`, `async_step_pl`, `async_step_de`): Home Assistant looks up each
step's form text by its step id, so every account country needs a one-line
delegate step (a registry-parity test guards it). Sessions raise the shared
`account/errors.py` classes (a country's own errors subclass them), and an
entry's data is its session's persisted state — but only `uid`,
`refresh_token` and the row's `login_field`, because every write (entry
creation, reauth, token rotation) goes through `AccountCountry.persisted_state`
— so Danish entries keep the keys they were released with.

The account countries authenticate differently. **Denmark** is a Firebase
email/password login. **Poland** is Azure AD B2C: `account/countries/pl/session.py`
runs the app's OAuth authorization-code + PKCE sign-in headlessly, on a
throwaway cookie-isolated client session, then registers a server-side device
session once before the bearer is accepted. The API needs no app key and no
request signature.

**Germany** signs in through the same B2C tenant under its own policy, with the
email as `signInName`; `account/countries/de/session.py` keeps Poland's cookieless
token client, literal-`=` URLs and reauth rules. There is no device session to
register: the B2C access token is the bearer the German parcel backend takes, and
the session only ever issues `GET`s — the inbox
(`GET /api/v1/trackings`, paged, completeness gated on the page object's
`totalElements` before archived rows are dropped) and the account's email-address
list. Inbox rows are the anonymous route's payload plus an `estimate` block, so the
normalizer hands them to `tracking/countries/de/`'s `normalize_parcel_de` with
`estimate.updatedDeliveryStatus`, else `deliveryStatus`, as `status_enum`; the
manual route's single status map holds the finer enum too, and an enum that says
parcel shop, locker or return wins over `deliveredAt`, which can be set before
the recipient has the parcel.
The account only finds parcels for a `VERIFIED` address, so the registry row
carries `verified_address`: setup reads it once after sign-in and, with none,
shows a follow-up step before creating the entry (never a block), and each poll
raises or clears a Repairs issue (`no_verified_address_<entry_id>`). A failed
address request is "unknown" and changes nothing; an item status other than
`UNVERIFIED`/`VERIFIED` (the app's whole enum) counts as not verified and logs
one WARNING, and a list that does not parse is unknown and changes nothing. The
row's `diagnostics` hook puts the statuses of the last list read, never the
addresses, under `account` in the diagnostics: the list is otherwise
invisible, and an empty one logs nothing. The row shape was
reconstructed from an earlier account capture, so a shape that drifts logs one
WARNING and the parcel still publishes.

Every token-endpoint call, refresh and code exchange alike, also runs on a
cookieless client (on the shared connection pool), because the app sends no
cookies there and the B2C SSO cookie Home Assistant's shared jar picked up broke
every refresh until Home Assistant restarted. Reloading the entry keeps that
jar, which is why it never helped (2026-11-21). A `200` that is not JSON is
reported as unreadable, never as a refusal.

The paged feed gives status and numbers. A per-parcel details call adds weight
and the Polish history, mapped with the two vocabularies from
`tracking/countries/pl/`, including the manual route's fallback to the newest
mapped event. A transient details failure reuses that parcel's last good
details (cached per `trackingUid` in the session, pruned when it leaves the
feed). A failed refresh during it goes to reauth, and a 401/403 that survives
the one forced refresh fails the poll instead of refreshing again per parcel.
During sign-in, only B2C's own credential refusal means wrong credentials;
anything else is retryable. `delivered_at` is set only when the parcel is
delivered. `pickup_point` is not parsed, and the locker `pin` and the courier's
phone never reach `raw`, attributes or events.

A Polish feed row carries no owner field, because the endpoint is scoped to the
bearer token, so there is no per-row ownership check. A repeated `shipmentNo`
keeps the first row; Denmark, which can verify ownership, still rejects a
repeat. The phone is stored as the 9-digit national number; the config flow
strips `+48`, `0048` and separators and rejects anything else.

`entry.data["source"] == "account"` selects automatic incoming-package
discovery; `"tracking"` (or a missing source) is tracking by number. Account
unique IDs are prefixed with `account:` and keyed on the authenticated identity,
so existing country/postcode unique IDs and their migrations are unchanged. The
country option remains `DK`, while source selection keeps the account client
separate from the manual Danish group transport.

The async account session keeps its access token in memory and persists only
refresh credentials and the account identity through data-only entry updates.
Those writes leave the options unchanged, so the update listener the account
entry shares with manual hubs does not poll on them, while a saved settings
change refreshes in place (see *Options apply live, never by reload*). Reauth
asks only for the password, reuses the stored email, and aborts through
`_abort_if_unique_id_mismatch` unless the same account identity signs in; it
then replaces the credentials and reloads that entry. First refresh still
completes before platforms load.

Only Firebase refusing the credentials asks the user to sign in again. A
backend 401 or 403 does not prove that: the session refreshes the token once
and retries, and a rejection that survives it is an ordinary failed update that
is retried on the next poll.

The account coordinator validates a complete, owned list before publishing it.
A failed or incomplete response leaves the previous coordinator snapshot intact;
it cannot become an empty account. Denmark's `totalCount` is a ceiling, not an
exact count: the backend has counted a parcel it never sends (`totalCount` 1,
no items), so fewer items than the count are accepted and more are refused.
Poland's `totalElements` must match exactly. Both modes share sorting, delivered retention
and canonical events. Account discovery retains the normal mid-tier schedule
when no active parcels remain, rather than stopping as manual tracking does.
A parcel disappearing from a successful complete list is removed without
inventing a delivery event.

Account options exclude manual parcel editing. The shared manual services are
registered by tracking hubs only and never target an account entry, so they keep
working for manual hubs that coexist with one. Credentials and pickup codes are
stripped before raw attributes or events can expose them; diagnostics
additionally redacts exact account and recipient field names. The account's
device is named `GLS Denmark`, never after the email address, because
entity IDs derive from the device name.

The Danish and Polish account feeds carry no delivery estimate. German account
rows carry an `estimate` block, but it is not mapped to a delivery window. In
all three, `planned_from`/`planned_to` stay empty and the next-delivery sensor
and the calendar have nothing to show.

### Account-less, postcode-keyed hubs

The tracking route of setup (`async_step_tracking`) asks only for a postal code
and a country and does **not** hit the API — the endpoint needs a parcel number, so there is nothing to
validate against. The postcode is stored as the hub default in
`entry.options[CONF_POSTAL_CODE]`; `CONF_PARCELS` starts empty.

**Multiple hubs, one per postcode.** `unique_id` is the bare postcode plus
`_abort_if_unique_id_configured`, so home and work can both be added. Device
name is `"GLS (<postcode>)"`. `single_config_entry` is deliberately **absent** —
multiple hubs were the point. The shared `gls.*` services are unloaded only when
no other tracking hub is still loaded. Legacy entries whose `unique_id` was
`DOMAIN` are migrated to the postcode in `async_setup_entry`.

`unique_id` stays the bare postcode even though hubs now carry a country. That
is fine while a postcode is unique per hub regardless of country; revisit only
if two countries' postcode formats ever collide.

**Tracked parcels live in `entry.options[CONF_PARCELS]`** as
`{parcel_no, postal_code}` dicts, added three ways — the options flow, the
`gls.track_parcel` / `gls.untrack_parcel` services, and a Lovelace button — all
validated identically. Adding takes only the number; the postcode is **always**
the hub's. The service keeps an optional `postal_code` for the rare
different-address case.

The service field is `tracking_code` (the suite-wide standard); the deprecated
`parcel_no` alias was removed from the services (ha-gls#3). The *stored* dict
key stays `parcel_no` (`CONF_PARCEL_NO`) — an internal options key, never the
service field, and never part of the alias. Do not conflate the two.

### Options apply live, never by reload

Manual hubs and Danish account entries both work this way; an account entry's
options flow opens straight on `settings`.

The options flow is a two-page menu (`parcels` / `settings`), not one sectioned
form. `parcels` edits the whole tracked-code list as a single multi-value text
field; `settings` holds delivered-parcel retention and history. Polling cadence
is not configurable — see **Dynamic polling** below.

An **update listener** (`_async_options_updated`) calls
`async_request_refresh()`, which recomputes the interval too. The
coordinator re-reads options on every update, so a refresh — not a reload —
makes an add or remove reflect immediately, and avoids the config-entry-listener
deprecation. **Do not switch this to `async_schedule_reload`.**

It first **compares `entry.options` with the snapshot on `runtime_data`** and
returns early when they match. HA notifies the listener on every
`async_update_entry`, including a DE write that only rotated `appInstanceId`
and a rotated account token, and `async_request_refresh` bypasses HA's "Enable
polling for updates" system option — that option only gates the coordinator's
*scheduled* refresh.

A manual hub has no auth, no reauth, and no sent-shipments coordinator. The
HA-managed session is used directly, with no per-entry cookie jar because there
are no cookies. Entities are entry-scoped.

### Dynamic polling

There is no user-facing polling interval — a deliberate suite-wide choice, not a
gap. `coordinator.py` recomputes `update_interval` at the end of every refresh
(barcode-based model):

- **Quiet window:** no polling 00:00–06:00 local time, except two daily anchors
  (~00:00 and ~06:00) for overnight / end-of-day catch-up.
- **Tiers while polling:** *hot* (15 min) when a tracked, not-yet-delivered
  parcel is `out_for_delivery` within an hour of its `planned_from` (or has no
  `planned_from` at all); *mid* (45 min) for anything else still in flight.
- **Full stop:** `update_interval = None` when nothing is tracked or every
  tracked parcel is delivered. Resumes the moment a parcel is added back, via
  the options-flow update listener above.
- **Stagger:** a small, stable per-install offset (hash of the config entry id)
  is added to every computed interval so hubs don't all hit an anchor or tier
  boundary at the same second.

The DE hub is no exception: its stateful session runs inside the same
`_async_update_data`, so it is retimed by the same recompute point.

### `culture` vs `group_locale`

NL's and DE's `culture` is an `nl-NL`-style locale plugged into a *national* URL
template. The group leaves are pan-EU and partitioned by consignment record
rather than by country path — their `{ISO2}/{lang}` segment is a locale switch
only. Overloading `culture` for both would conflate "which national backend" with
"which language", so the group leaves carry their own `group_locale` key
instead. A country row without `culture` (CZ, SK) falls back to `""` in
`__init__.py` rather than raising `KeyError`.

### Per-country packages

Per-country code lives in `custom_components/gls/tracking/countries/<code>/` — each
country is its own package holding its transport, `normalize_parcel_<code>` and
`map_parcel_status_<code>`, with an *extra* submodule only where a country needs
its own lifecycle handling (`tracking/countries/de/session.py`). Concern-level files —
`tracking/coordinator.py`, `config_flow.py`, `diagnostics.py`, `sensor.py` —
sit outside the country packages and dispatch into them; they carry no
per-country branching themselves.

**The trigger for a country getting an extra submodule is structural divergence
from NL** — auth model, transport, payload shape, status vocabulary — **not
country count.** That was decided when DE (bearer POST, session lifecycle,
string status enum, non-ISO timestamps) turned out to share almost nothing with
NL's keyless GET beyond the canonical output shape.

`tracking/countries/group/` is a package rather than a flat `tracking/countries/group.py` purely
for structural symmetry with `tracking/countries/de/`; being keyless and sessionless, it
needs no lifecycle submodule, same as NL.

### Germany is stateful — the only transport that is

DE is an anonymous *guest account*, not a login, and `GlsDeSession` owns one
config entry's `appInstanceId` and bearer token.

- **`appInstanceId`** is minted once in the config flow via `async_register` and
  persisted in `entry.data[CONF_DE_APP_INSTANCE_ID]`. A fresh session instance
  always starts with no cached token, so its first `async_get_token` refreshes
  via `validate` even though the id itself is not new.
- **The token refreshes inside `TOKEN_REFRESH_MARGIN`** of its expiry rather
  than on failure.
- **GLS keeps the tracked-parcel list server-side.** A parcel must be POSTed
  before it can be read, and re-adding one that is already tracked answers a
  bare `409` carrying no `parcelNumber`. So the transport keeps a per-process
  `_known_parcel_numbers` cache mapping tracking reference → `parcelNumber`.
- **That cache does not survive a restart**, which is why the coordinator's
  `_prepare_de_poll` seeds it from the `parcelNumber` persisted per tracked
  parcel (`CONF_DE_PARCEL_NUMBER`) before every poll. It only ever `setdefault`s,
  never clobbering a value already learned this session; the cache stays owned
  by `tracking/countries/de/__init__.py`. Every write of the parcel list —
  the options flow included — keeps a kept code's stored item, or that value
  is lost.
- **A `409` without a known `parcelNumber` is recovered, not surfaced.** The
  transport reads the instance's tracked list (`GET /api/v1/trackings`), finds
  the parcel by `trackingReference` or, when the user added the short number,
  by `parcelNumber`, and fetches it by its `parcelNumber`. That
  list leaves out archived parcels, so only those still end in a fetch error
  (the cached payload keeps the sensor).
- **`_persist_de_state` runs after the poll** and writes back any newly-learned
  `parcelNumber`. It goes through `async_update_entry`, which — once the update
  listener is registered, i.e. after the first refresh — triggers one extra
  refresh like any other option edit. An `appInstanceId`-only write changes no
  option and so stays silent.
- **A recovery re-register resets the carrier side.** `pop_reregistered()` is
  called once per poll; `True` means the server-side list was wiped under a new
  `appInstanceId`, so every learned `parcelNumber` is stale. Both the in-process
  cache and the persisted values are dropped and every tracked parcel is
  re-POSTed on the next poll, with a `WARNING` explaining why.
- **A `GlsDeSessionError` fails the whole poll**, not one parcel. A
  token-refresh or identity failure means nothing can authenticate, so the
  coordinator raises `UpdateFailed` rather than caching a per-parcel error.

Its status mapping is **derivation-first**: `deliveredAt` decides `delivered`
and `hasDeliveryAttemptFailed` decides `problem`, because no body has ever
carried a status field. Only when both are silent does a small exact table of
`raw_status` texts get a say, and it holds only wording a user has matched
against the GLS app. That is safe because the transport pins
`Accept-Language: de-DE`; any other text stays `unknown` and logs its
raw_status/status pairing once, which is how the table grows.

### The group leaves: two endpoints, one fallback

`rstt028` is the only call per poll in the common case — it carries everything
`rstt029` does plus history, weight and references. `rstt029` is an AWB-only
fallback on the following errors, returning the same `progressBar` shape so status
mapping is unaffected:

- **`E609`** — AWB right, postcode wrong. The parcel still shows its status,
  and the mismatch warns once per parcel.
- **`E800`** — the code is not in `rstt028`'s index. On its own that is *not*
  absence: `rstt028` is keyed on the group `tuNo`, and a Romanian label code
  carries one more check digit than that, so it 404s there while `rstt029`
  resolves it by AWB alone. So absence is proved on the fallback leaf before
  it is reported, and the one-shot warning fires only when the two leaves
  disagree — a genuinely absent parcel answers both and stays silent. That is
  the group equivalent of NL's `204`.

  Because the overview leaf carries no `history`, `infos` or `references`, a
  parcel that reaches this path tracks its status but never gains weight or
  history; the warning says so rather than asking the user whether the parcel
  exists.

- **JSON `404` with `exceptionText` but no `lastError`** — observed on CZ
  when the detail lookup has no results but the overview still has a status.
  Try the overview before declaring the parcel unavailable. Do not match the
  localized message text; other HTTP failures retain their existing handling.

All fallbacks run through `_async_fallback_with_italian_history`, not
`_async_get_parcel_group_fallback` directly, so Italy's `rstt030` fill reaches
them. That matters most on `E609`: `rstt030` needs no postcode, so a parcel
that fell back *because* its postcode mismatched is exactly the one the fill
can still help — and it used to be the one that missed out, because the fill
only ran on `rstt028`'s success path. Every other country is unaffected; the
fill returns immediately unless `country == "IT"`.

**A detail leaf answering for an unconfirmed country is itself a finding.**
`rstt028` is captured for `CZ` alone (`GROUP_RSTT028_CONFIRMED`), because the
call needs the recipient's own postcode, which only a real user has. So a `200` from a country outside that set warns once per
country, with a summary of what the body carried (`history=n events`,
`weight=yes|no`, `references=yes|no`) and a **pre-filled**
`country_coverage.yml` issue link. It is a WARNING despite being good news:
an INFO line is invisible in a default HA log, and this is the one observation
the project cannot make for itself. Add the country to
`GROUP_RSTT028_CONFIRMED` when the report lands — that is what switches the
warning off.
- **The maintenance page is an HTML `200`**, indistinguishable from a real
  response by status code alone, so a non-JSON body raises
  `GlsGroupMaintenanceError` (a `GlsApiError` subclass) and warns once.

Nothing in the package is hardcoded to a country: host, `group_locale`, the
tracking-URL template and the preferred `type=` value all come from
`COUNTRIES[country]`. **A new group-leaf country is one more `COUNTRIES` row
pointing at this same package, never a copy of it.**

The package carries an unusually dense set of one-shot warnings — unmapped
status and event codes, postcode mismatch, unexpected top-level keys, history
out of order, unparseable timestamps, odd weight formats, unexpected info types,
unexpected 5xx. That is the unconfirmed-data discipline from `CONVENTIONS.md` applied to
a payload family observed on far fewer real parcels than NL's.

### The US returns several shipments per tracking number

GLS US answers one tracking number with a `shipments[]` array that can hold
**more than one record** — a return-to-sender and the replacement sent
afterwards, for instance — listed oldest first. So `tracking/countries/us/` never trusts
array position: it keeps only the records whose `trackingNumber` matches the
tracked code and picks the one with the most recent timestamp (latest transit
event, else delivery date, else ship date). The backend's `0001-01-01` /
`1900-01-01` placeholders parse cleanly, so they are rejected by value —
otherwise a placeholder could win that comparison and become a delivery time.

Its status mapping is **derivation-first**, like DE's: the exact table holds
the delivered literal the carrier's own tracker keys off plus the scan texts
users have reported since, and every other text falls back to what the record's
dates prove (delivery date → delivered, any scan → in transit, ship date alone →
registered). Each unrecognised text still logs once with the
unrecognised-status issue link, which is how the exact table gets filled in
later.

A US scan text can carry the date it schedules — `ARRIVAL SCAN - DELIVERY SCHED
FOR 03/03/2026` — so lookup falls back to the scan type before the ` - `; an
exact table could never match a text with a date in it, and it would log a
fresh unrecognised warning for every new date.

The US is also the one country whose lookup does not use the postcode at all.
The hub still asks for one — every GLS hub does, it is the default for parcels
added later, and dropping the field for one country would fork the setup flow —
but `async_get_parcel_us` never sends it.

### Poland is national, though the group leaf would resolve it

Polish numbering *is* in the pan-EU group index — a real Polish AWB answers
`rstt029` — so PL could have been one more `COUNTRIES` row on
`tracking/countries/group/`. It deliberately is not. Measured against the same two real
parcels, the national myGLS route fills more of the canonical shape **without**
a postcode than the group leaf does with one:

| | national myGLS | group `rstt029` |
|---|---|---|
| history | full `eventReasons[]` | none (needs `rstt028` + postcode) |
| `delivered_at` | a real offset-bearing timestamp | localized prose only |
| ParcelShop | drop-off and collection are separate events | reports the drop-off as `DELIVERED` |
| weight | absent | absent (`rstt028` only) |

That last row is the deciding one: the group leaf marked a shop parcel
delivered at the moment GLS dropped it off, six hours before the recipient
collected it, while the national route distinguishes the two. Poland therefore
gets its own transport, and the pan-EU leaf stays its fallback of last resort.

Its status vocabulary comes in two levels that must not be merged. The
**shipment** level (`progressBarIdent`) is the group's machine-code vocabulary,
matched exactly — `DELIVEREDPS` contains the substring `DELIVERED`, so a
`startswith`/`in` test would mark a ParcelShop arrival as delivered. The
**event** level has no code at all, only localized Polish text, so its map
holds exactly the values seen on the wire and unseen wording stays neutral
rather than being guessed from a translation. When the shipment code itself is
unrecognised, the newest event's mapped status stands in — derivation-first,
like DE and US.

One question the capture could not settle: what `progressBarIdent` reports
*while* a parcel waits at a GLS Point (the only shop parcel captured had
already been collected). So a body claiming `DELIVERED` whose newest event is
the drop-off fires a one-shot WARNING rather than being silently corrected —
that log is the answer arriving.

### Spain signs its requests, and the postcode is half the key

ES is the only transport here that signs, and `tracking/countries/es/signing.py` is a
pure function of `(method, path, timestamp)` for one reason: a signature bug
and a rejected key look alike on the wire, so the signature itself has to be
provable without a network. The signed path excludes the URL's version prefix,
which is the least obvious way to get this wrong and has its own test.

**Re-stamp and re-sign on every attempt, including retries.** The service
rejects a timestamp minutes from its own clock, so building the signature
above a retry loop fails. The three error branches are distinguishable and
reported as such — `404` + the body's own `notFound` is a true absence, `401`
`InvalidCredentialsError` is clock skew or a reused signature, `403`
`ForbiddenError` is a rejected key. Anything else, and any HTML on a `200`,
is a transport failure and **never** a missing parcel.

The postcode is **load-bearing** here rather than hub validation: the service
matches the number *together with* it and has no recognition surface at all,
so a request without one is not sent. That is also why ES/PT are the only rows
besides NL whose `tracking_url` takes the postcode — and why the generic GROUP
fallback link must not be used for them, since Spanish consignments are not in
the pan-EU index and the link would show a not-found page.

**`incidence` is mapped on its sentence, not its code.** The code covers an
ordinary missed delivery as readily as a refusal or a diversion to a GLS
Point, so mapping on it alone would report every missed delivery as an
exception. That is why the request pins `Accept-Language` and never follows the
user's HA locale, and why the redirect sentence is matched with an anchored
prefix rather than a substring test.

**`agency` is the destination depot and is on every shipment.** `pickup_point`
is gated on a GLS Point *scan* naming the shop, not on the field being
present — reading either field unconditionally would give every Spanish parcel
a phantom pickup point, the defect fixed in Correos 1.0.0.

Three real parcels confirmed the surface on 2026-10-12 — one diverted to a GLS
Point and collected there, one delivered to the door after a failed attempt,
and one Portuguese parcel that failed twice before being collected at a point.
All three map end to end without a warning, and `pickup_point` and `weight`
graduated out of `PENDING_CAPABILITIES_BY_VARIANT` on them. Portugal is
therefore a confirmed contract rather than a shared host. What the three did
not settle stays one-shot-logged: `state.deliveryDate`'s meaning before
delivery (all are delivered, and it agreed with the actual on each) and eleven
of the eighteen state codes.

Two consequences of one transport serving two countries. Its log lines say
"GLS Spain/Portugal", because a Portuguese parcel runs through this code and a
Spain-only warning reads as a wrong-country bug. And the consumer *link* host
is per country — `mygls.gls-portugal.pt` for PT — because the Spanish host
does not resolve a Portuguese consignment, and since that page is an SPA
answering `200` for anything, the wrong host there fails silently.

`barcode` keeps the code the user tracked rather than the response's own, which
is a deliberate divergence from PL and NL: those answer with the identifier the
user holds, while Spain answers a 14-digit parcel barcode with a 10-digit
`expeditionCode` — the shipment number, which the recipient never sees. Both
resolve, and the per-parcel `unique_id` is built from this field.

### France and Italy each take a second endpoint, and are tracked on neither

Both countries keep their status, mapping and history semantics from the
group leaves they already shipped on. The national surfaces are used for one
narrow job each, and both are **strictly additive** — a failure degrades to
exactly the behaviour that shipped before, so neither can regress a parcel
that works today.

**FR: the alphanumeric reference.** French parcels present two identifier
forms. The numeric AWB resolves on the group leaves; the 8-character
alphanumeric reference a GLS France notification carries is rejected by both
with `404 E206`/`E800`, because the group index has never held that form — so
a user holding only that reference could not track at all. The national
service indexes it *and returns the numeric AWB beside it*, so it is used as a
translator: reference in, AWB out, and the AWB goes to the leaf. A plain
numeric code never reaches the resolver, so it costs no extra request for
anyone who works today. Three identifier forms come back in one reply and only
`numeroGp` is the leaf's — picking another would look exactly like an outage.
This does not overlap the shipped `E609` → `rstt029` fallback, which covers a
*postcode* mismatch rather than an identifier form.

A full French transport was considered and rejected: its own status
vocabulary is one value wide (only `LIV` has been observed), so moving France
onto it would risk the field that matters most for a payload that is otherwise
no better.

**IT: history.** `rstt030` is the better Italian route on paper — the whole
history, no postcode, where the group overview carries none and `rstt028`'s
history needs a matching postcode (unverified for every group country but CZ).
But its `history[]` has **no event code of any kind**, only a localized
sentence, where the group leaf gives Italy a complete machine vocabulary. So
status stays on the group leaf and history comes from `rstt030`, and the rows
need no translation because `date`/`time`/`evtDscr` is the shape the group's
own history builder already reads. Rows have no `evtNo`, so each event's
`status` is `None` — a supported, neutral state, and the honest one.

It **only ever fills a gap, never replaces**: an `rstt028` history carries
per-event codes the national rows do not, so the group's own answer is kept
whenever it exists. `type=NAT` is pinned unconditionally, because omitting it
answers `400` with an HTML body — the shape the suite's rule says must never
be read as a missing parcel, here produced by our own request. `rstt030` is
published for `IT` alone; eleven other country paths answer `403`, so it is a
better route for Italy and not a country-expansion lever.

### Capabilities are per country, not intersected

`CAPABILITIES_BY_VARIANT` holds one frozenset per variant — `"Netherlands"`,
`"Germany"`, `"Canada"`, `"United States"`, `"Poland"`, `"Other"` (CZ and every
future group leaf) — and the docs site renders one row per entry.

This replaced an intersected single `CAPABILITIES` on 2026-08-23. Under that
model NL's full field support went invisible on the site the moment a weaker
country landed: CZ arriving shrank the global set even though NL's and DE's own
support had not changed. Keep each entry in lockstep with its matching
`normalize_parcel_<cc>()`. `KNOWN_CAPABILITIES` is unchanged, and every entry
must still be a subset of it.

### Two identifiers both resolve

A parcel can be tracked by the long numeric `parcelNo` or the short `uniqueNo`,
so `valid_parcel_no` accepts `^[A-Z0-9]{6,20}$` rather than digits only. The
per-parcel sensor's `barcode` always comes from the **response** `parcelNo`, so
tracking by `uniqueNo` still shows the real number.

### Multi-collo tracks at shipment level

One shipment can list several colli. There is one sensor per tracked code, at
shipment level. **Do not split colli into separate sensors.**

### `_raw_cache` keeps a blip from dropping a sensor

`_raw_cache` maps `parcel_no` → last raw payload. A transient error or a `204`
reuses the last good payload so a sensor is not dropped mid-delivery; a
first-ever `204` yields a pending placeholder (`unknown`) so the parcel is still
visible. The cache is trimmed each poll to the still-tracked set, so it stays
bounded. `UpdateFailed` is raised only when **every** tracked parcel errored and
nothing is cached.

Because of that cache, **`last_success_time` is stamped only when at least one
fetch actually succeeded** (or nothing is tracked). A poll served entirely from
`_raw_cache` is not a success — the diagnostic `last_update` sensor exists
precisely to reveal that.

### Fields and PII

`weight` and `dimensions` are populated (GLS provides them, unlike DHL); `text`
is formatted only when all three sides are known. History is opt-in and default
off, built from the `scans[]` already in the response — no extra request. The
delivered-retention filter is display-only. Events fire exactly as DHL's.

The recipient's email, address and preference UUIDs are redacted in
`diagnostics.py`. They still ride in the per-parcel `raw` attribute — the user's
own data, unrecorded — and must not be surfaced anywhere else.

**Live delivery: the stop count, never the position.** NL `deliveryStatus` and
DE `realTimeTrackingInformation` carry the driver's position and
`remainingStops`. `live_delivery.with_stops_away` drops the position from the
published `raw` and adds `raw.stops_away` (only while `out_for_delivery`; NL
sends `remainingStops: 0` outside a round). Neither block has been seen
populated: NL only with a `null` position, DE not at all. The opt-in
`live_tracking` option (off by default) adds a driver `device_tracker` per
parcel: the coordinators hand `_finish_update` each entry's unpublished
payload, `driver_position` reads the position for a parcel out for delivery
into `coordinator.live`, and the hub polls every 2 minutes while a driver is
shown. Because no real position has been captured, `driver_position` reads the
likely shapes and warns once, with field names only, about any other — the
first real delivery confirms or corrects it.

**Germany: the real-time tracking service, not the details.** The GLS app
(6.3.4) does not rely on the details' `realTimeTrackingInformation`: once a
domestic parcel is delivered today it asks a separate service,
`GET api-backend.glsnxt.com/ecosystem/protected/real-time-tracking-service/v1/rtt/data/countries/de/parcels/{parcelNumber}`
(`GLS_DE_RTT_URL`), with the same bearer as the parcel backend and the fixed
header `x-session-id: KMP-APP-Session`, and lets that answer replace the
details' block. The account inbox rows carry no live block at all, so without
this lookup an account parcel could never show a driver. The answer is
`{"status": {"position": {latitude, longitude} | null, "remainingStops",
"etaTimestampMin", "etaTimestampMax", "type"}}`, `type` one of `UNKNOWN`,
`BLOCKED`, `OUT_FOR_DELIVERY`, `NOT_DELIVERED`, `DELIVERED`; `204` is "no live
data". With the option on, `GlsBaseCoordinator._async_live_answers` asks the
source's `_async_fetch_live` for every parcel `out_for_delivery` (the manual
hub through `GlsApiClient.async_get_live` → `async_get_rtt_de`, the account
through the `ACCOUNT_SOURCES` row's `live` → `GlsDeAccountSession.async_get_live`)
and hands the answers to `_finish_update`. `live_answer_position` lets an
answer win: a position is shown whatever the `type` (as in the GLS app,
`UNKNOWN` included), a finished round (`DELIVERED`, `NOT_DELIVERED`,
`BLOCKED`) shows no driver even if the details still carry one, and no
position or no answer falls back to `driver_position`. The arrival window,
too, is read from any answer but a finished round. Like the app, the manual
hub never asks for a parcel whose details say `isInternational`. A lookup never fails the poll: every failure is `None`
with one debug line naming only the kind of failure. A refusal is
`GlsLiveRefusedError`, "no live data": a 403 holds for the round (the
coordinator does not ask again for that parcel while it stays out for
delivery, `_live_refused`); a 401 is answered as the GLS app does, with one
token refresh and one retry, and if that is refused too, the session
remembers the token (`rtt_refused_token`) and offers none to the service
until the token has changed. So a stray 401 never hides the driver for the
day, and a token the service never accepts costs no request at all. The arrival bounds become the parcel's own
`planned_from`/`planned_to` while it is out for delivery
(`live_answer_window`, through the shared `planned_window` in Berlin time; a
naive time is Berlin time), so the next-delivery sensor, the calendar and the
events get them, as NL's `deliveryStatus.etaTimestampMin/Max` already do.
Their format is unconfirmed, so an unreadable one is dropped and named once.
The option is offered, and the `device_tracker` platform loaded, only for a
hub or account in a country that can send a driver
(`LIVE_TRACKING_COUNTRIES`: NL, DE; `supports_live_tracking`,
`entry_platforms`).
Neither the answer nor anything from it reaches `raw`, events, the log or
diagnostics. Still to confirm on a real delivery: whether the anonymous and
the account token are both accepted on this `protected/` path, the format of
the arrival bounds, and how often the position moves.

## Entities

Same set as DHL, entry-scoped: `sensor` (incoming summary, per-parcel,
`next_delivery`, `en_route_to_pickup_point`, `awaiting_pickup`,
`delivered_parcels`, diagnostic `last_update`), `button` (refresh), `calendar`
(deliveries, read-only, enabled by default), `device_tracker` (the driver per
parcel, only with `live_tracking` on), and device triggers.

## Adding a country

1. Confirm a working **account-less** endpoint exists for it. The setup form
   links `NEW_COUNTRY_ISSUE_URL` for requests that have not cleared this.
2. If its numbering lives in the pan-EU group index, add one `COUNTRIES` row
   with `host` + `group_locale` + postcode regex, pointing at
   `tracking/countries/group/`. Nothing else is needed.
3. If it diverges structurally from NL (auth model, transport, payload shape,
   status vocabulary), give it its own `tracking/countries/<cc>/` package with a
   `normalize_parcel_<cc>` and `map_parcel_status_<cc>`, plus a `session.py`
   only if it needs lifecycle handling. Add a branch in
   `GlsApiClient.async_get_parcel`.
4. Add a `CAPABILITIES_BY_VARIANT` entry describing exactly which canonical
   fields the new normalizer populates — or reuse `"Other"` if it matches the
   group-leaf set. A field that is in the payload but gated on something no
   real parcel has shown yet goes in `PENDING_CAPABILITIES_BY_VARIANT`
   instead, not in the declaration.
5. Add its label to `strings.json` and every file in `translations/`.
6. **Add `translations/<lang>.json` if the country speaks a language the repo
   does not already carry.** The suite convention is one translation per
   option in the country picker, so a new country with a new language is two
   pieces of work, not one — and `tests/test_config_flow.py` asserts the label
   set, not the language set, so a missing language fails silently as an
   English dropdown entry. Reuse the wording sibling repos already use for
   shared keys (`tools/translation_report.py` reports the drift) rather than
   translating afresh.
7. Add it to the parametrized country lists in `tests/test_config_flow.py`
   and, for a group leaf, `tests/tracking/countries/group/test_group.py`.
