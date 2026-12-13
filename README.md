# GLS Parcel Tracker

<!-- ha-marketplace:exclude-start -->
[![Release](https://img.shields.io/github/v/release/ha-parcel-integrations/ha-gls.svg)](https://github.com/ha-parcel-integrations/ha-gls/releases)
[![Downloads](https://img.shields.io/github/downloads/ha-parcel-integrations/ha-gls/total.svg)](https://github.com/ha-parcel-integrations/ha-gls/releases)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg)](https://hacs.xyz)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
<!-- ha-marketplace:exclude-end -->

> 📦 Part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/), a family of package-tracking integrations for Home Assistant that all publish the same parcel format, statuses and events, so they plug into cross-carrier automations and the optional [Parcel Aggregator](https://github.com/ha-parcel-integrations/ha-parcel-aggregator). Browse the other carriers on the website.
>
> 💬 Questions or feedback? Join the discussion on the [Home Assistant community](https://community.home-assistant.io/t/packages-postnl-dhl-nl-dpd-and-gls-parcel-integration/112433/).

A custom Home Assistant integration that tracks your GLS parcels in Austria, Belgium, Canada, Croatia, the Czech Republic, Denmark, Finland, France, Germany, Hungary, Ireland, Italy, Liechtenstein, Luxembourg, the Netherlands, Poland, Portugal, Romania, Serbia, Slovakia, Slovenia, Spain, Sweden, Switzerland and the United States. Manual tracking needs no GLS account: enter a tracking number and delivery postal code. Danish, Polish and German GLS accounts can also discover incoming packages automatically.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Options](#options)
- [Removal](#removal)
- [Sensors](#sensors)
- [Parcel status reference](#parcel-status-reference)
- [Events](#events)
- [Examples](#examples)
- [Debugging](#debugging)
- [Troubleshooting](#troubleshooting)
- [Related integrations](#related-integrations)
- [Disclaimer](#disclaimer)
- [Contributing](#contributing)
- [License](#license)

## Features

- Discover incoming parcels automatically from a Danish, Polish or German GLS account
- Track multiple GLS parcels by tracking number — no account
- Add parcels from the options, a service, or a dashboard button
- Per-parcel sensor per tracked shipment, with full status details as attributes
- Incoming, next-delivery, en-route and awaiting-pickup summary sensors
- Delivered-parcels sensor and an optional per-parcel status history timeline
- Optional: follow the driver bringing a parcel on the map while GLS tracks the round live (Netherlands, Germany)
- Weight and dimensions where GLS provides them
- Automatic lifecycle management — per-parcel sensors appear and disappear
  as parcels move through delivery

## Requirements

- A GLS parcel delivered to a supported country. **Austria**, **Belgium**,
  **Canada**, **Croatia**, **the Czech Republic**, **Denmark**, **Finland**,
  **France**, **Germany**, **Hungary**, **Ireland**, **Italy**,
  **Liechtenstein**, **Luxembourg**, **the Netherlands**, **Poland**,
  **Portugal**, **Romania**, **Serbia**, **Slovakia**, **Slovenia**,
  **Spain**, **Sweden**, **Switzerland** and **the United States** are
  available today;
  the setup form links to the
  [organisation discussion](https://github.com/ha-parcel-integrations/.github/discussions/new/choose)
  for requesting another country

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

1. Open the Marketplace and search for **GLS**
2. Install it
3. Restart Home Assistant if it asks you to

Or click the button below to open it directly in the Marketplace:

[![Open your Home Assistant instance and open a repository inside the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ha-parcel-integrations&repository=ha-gls&category=integration)

### Manual

1. Copy the `gls` folder into your `config/custom_components/` directory
2. Restart Home Assistant
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=gls)

Or set it up by hand:

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **GLS**
3. Choose **Tracking codes**, then pick your **country** and enter your
   **delivery postal code** (the one parcels usually go to)
4. Click **Submit**

For manual tracking, setup asks for the country and postal code. The postcode
becomes the default for parcels you add later, so adding a parcel usually
only needs its number.

For **Canada**, the postal code is used for GLS Canada's enhanced tracking
response. The carrier's complete native response is available in the parcel
sensor's unrecorded `raw` attribute.

For the **United States** and **Poland**, GLS tracks on the number alone, so
the postal code is only the hub's label there — setup still asks for it so
every GLS hub works the same way. Both report status, delivery time and scan
history, and neither publishes weight or dimensions. Polish parcels are tracked
through GLS Poland's own national system, which also reports a parcel's arrival
at a GLS Point separately from you collecting it.

You can add **multiple hubs** — one per delivery postal code (e.g. home and
work). Each hub is its own **GLS (postcode)** device with its own parcels.

### Account mode: automatic package discovery (Denmark, Poland and Germany)

In the GLS setup menu, choose **Account** and pick your country:

- **Denmark** — sign in with the email address and password from the Danish GLS
  app.
- **Poland** — sign in with the phone number (9 digits) and password from the
  **myGLS** app.
- **Germany** — sign in with the email address and password of your account in
  the GLS app. A Google, Apple or Facebook sign-in in the app is a separate GLS
  account, even with the same email address, and can't be used here.

No postcode or tracking numbers are required for this mode.

The integration discovers the incoming parcels already linked to that account.
Your account must already have automatic parcel addition enabled in GLS; this
integration does not change that preference. (GLS Poland lists parcels tied to
your phone number or verified email from the last 7 days, and a new parcel can
take up to 24 hours to appear.) The same sensors, calendar and refresh button
are created as for manual tracking, on one **GLS Denmark**, **GLS Poland** or **GLS Germany**
device. Polling continues when the list is empty, so a new package can appear
without another setup step. During the overnight quiet window, discovery
follows the normal catch-up schedule.

Home Assistant stores refresh credentials, not your password. If GLS revokes
them, Home Assistant asks for your GLS password again. Pickup codes and locker
PINs are deliberately excluded from sensor attributes and events; use GLS to
collect a parcel.
The account's active feed is followed: moving a parcel to the archive in GLS
can remove it from this integration. Its disappearance is not reported as a
new delivery. Account parcels carry no delivery window, so **Next
delivery** and the **Deliveries** calendar stay empty for these parcels.

**Germany** finds parcels only for email addresses you have verified under
*Automatic parcel tracking* in the GLS app. Adding and verifying an address is
done in the app; this integration only reads. If the account has no verified
address, setup tells you and finishes anyway, and Home Assistant shows a repair
notice that clears itself once an address is verified. If that notice stays
although the app shows your address, first check that you sign in to the app
with the same email address and password, not with Google, Apple or Facebook.
Otherwise the integration's diagnostics show the
status GLS sends for each address (never the address itself). The German account
source is new and has not yet been seen with a parcel GLS found on its own: an
unrecognised status or response shape is logged once as a warning, so please
[open an issue](https://github.com/ha-parcel-integrations/ha-gls/issues) with
that line if you see one.

Manual tracking hubs and account hubs can coexist. The manual add/remove
services apply only to manual hubs; they never edit the GLS account's list.

### Adding parcels

A **GLS** hub holds your tracked parcels. Add them any of three ways — new
per-parcel sensors appear immediately, no restart or manual refresh needed:

- **Options** — integration card → **Configure** → **Parcels** → edit the
  list of tracking codes (add or remove any number, then save).
- **Service** — call `gls.track_parcel` with a `tracking_code` (and optional
  `postal_code`, which picks the hub when you run several). `gls.untrack_parcel`
  removes one.
- **Dashboard** — a text field + button that calls the service. See
  [`examples/dashboards/add_parcel_card.yaml`](examples/dashboards/add_parcel_card.yaml).

You can use either identifier GLS gives out: the long parcel number
(e.g. `13290054100304`) or the short tracking ID (e.g. `00L1B3BX`). Find
them in the GLS track & trace mail/SMS or on gls-info.nl.

**France** — the 8-character reference in a GLS France notification or a
`moncolis` link (e.g. `AB12CD34`) now works as well as the numeric parcel
number, so you can paste whichever one you were given.

**Spain and Portugal** — the delivery postal code is part of the lookup here,
not just a hub setting: GLS Spain matches the number and the postal code
together, so a parcel delivered to a different postal code than the hub's
needs its own (`gls.track_parcel` takes a `postal_code`).

## Options

Click **Configure** on the integration card — a menu with two pages:

| Page | Description |
|---|---|
| Parcels | Your tracked codes as one editable list — add or remove any number, then save. |
| Settings | Delivered-parcel retention, status history and live driver tracking, described below. |

| Setting (on the Settings page) | Description |
|---|---|
| Delivered parcels: filter by / amount | Keep delivered parcels in the delivered sensor for the last N **days**, or keep only the N most recent (**parcels**). Default: 7 days. Parcels stay tracked — this only controls the sensor. |
| Include status history | Add a per-parcel status history attribute. **Off by default.** |
| Follow the driver on the map | A `device_tracker` per parcel out for delivery that shows the GLS driver on the map while GLS tracks the round live, checked every 2 minutes while a driver is shown. In Germany this asks GLS's live tracking service once per poll for each parcel out for delivery, as the GLS app does. **Off by default:** the position comes near your address. Offered only for hubs in the Netherlands and Germany and the German account; elsewhere GLS sends no driver. |

## Dynamic polling

Polling isn't a setting here — the integration adjusts its own cadence to
what your tracked parcels are actually doing:

- **Quiet hours** — no polling between 00:00–06:00 local time, aside from one
  catch-up check at each end of that window (around midnight and around 6
  AM), so an overnight update is never missed.
- **Hot (every 15 minutes)** — while any tracked parcel is out for delivery
  today, starting an hour before its delivery window opens (or immediately if
  no window is known yet).
- **Live (every 2 minutes)** — only with **Follow the driver on the map** on,
  while a driver is shown.
- **Normal (every 45 minutes)** — for anything else still on its way.
- **Fully paused** — once every tracked parcel has been delivered, or nothing
  is tracked at all, polling stops until you add a parcel back (adding one
  always triggers an immediate check, regardless of the pause).
- A small, fixed per-hub offset is added on top, so not every GLS hub out
  there polls at exactly the same second.

## Removal

Standard HA removal applies: **Settings → Devices & Services → GLS → ⋮ →
Delete**. Nothing is stored on GLS' side.

## Sensors

Each hub is a **GLS (postcode)** device. The entities below show the
friendly-name pattern (with multiple hubs each carries its own postcode):

| Friendly name | Description |
|---|---|
| `GLS (postcode) Incoming parcels` | Number of active (not-yet-delivered) tracked parcels |
| `GLS (postcode) Parcel <number>` | Canonical status of a single tracked parcel |
| `GLS (postcode) Next delivery` | Earliest expected delivery datetime |
| `GLS (postcode) En route to ParcelShop` | Active parcels still in transit to a GLS ParcelShop |
| `GLS (postcode) Awaiting pickup` | Parcels that have arrived at a ParcelShop and are ready to collect |
| `GLS (postcode) Delivered parcels` | Recently delivered tracked parcels (retention configurable) |
| `GLS (postcode) Deliveries` | Read-only calendar of expected deliveries, no extra API calls |
| `GLS (postcode) Last successful update` | Diagnostic timestamp of the last successful poll |
| `GLS (postcode) Driver <number>` | Only with **Follow the driver on the map** on: the driver bringing a parcel, while GLS tracks the round live; attributes `stops_remaining` and `next_stop`. In Germany the arrival window GLS shows with the driver becomes the parcel's planned delivery window (next delivery, calendar) |

A **`GLS (postcode) Deliveries`** calendar entity is also created, showing
expected delivery dates for active parcels — read-only, no extra API calls.

A **`GLS (postcode) Refresh`** button entity forces an immediate poll, without
waiting for the next scheduled interval.

Not every field is populated by every country — `weight`/`dimensions`/
`sender`/`receiver`/`pickup_point` and the delivery window vary by which
data GLS' own backend for that country exposes. Every parcel exposed on a
sensor attribute uses the same carrier-agnostic shape regardless:

| Key | Type | Meaning |
|---|---|---|
| `carrier` | string | `"GLS"` |
| `barcode` | string | Parcel tracking number |
| `sender` | string \| null | Sender name |
| `receiver` | string \| null | Recipient name |
| `contents` | string \| null | What is in the parcel, in your own words; set it with `gls.update_contents`. GLS never fills it; it titles the calendar event and shows on the next-delivery sensor |
| `status` | `ParcelStatus` | Canonical status — see the [status reference](#parcel-status-reference) |
| `raw_status` | string \| null | Original GLS status description |
| `delivered` | bool | Whether the parcel has been delivered |
| `delivered_at` | ISO 8601 \| null | Delivery moment, if known |
| `planned_from` | ISO 8601 \| null | Expected delivery window start |
| `planned_to` | ISO 8601 \| null | Expected delivery window end; a single delivery time runs to the end of that day. Both planned values are empty once the parcel is at a ParcelShop, returning or delivered |
| `pickup` | bool | Destined for a ParcelShop rather than a home address; stays true after collection |
| `pickup_point` | string \| null | ParcelShop name when `pickup` is true (Denmark: the shop number) |
| `url` | string \| null | Deep link to the parcel's tracking page |
| `weight` | float \| null | Parcel weight in kilograms |
| `dimensions` | dict \| null | `{length, width, height, text}` in centimeters |
| `history` | list \| null | Ordered status timeline (oldest → newest), each `{timestamp, status, raw_status}`. `null` unless the **status history** option is enabled — see [Options](#options). |
| `raw` | dict | The original GLS API payload |

While a parcel is out for delivery, `raw.stops_away` is the number of stops the driver has left before yours (Netherlands and Germany), for example to be notified when the driver is close. It is `null` at any other time. The driver's position is never in `raw`; with **Follow the driver on the map** on it goes only to the driver's `device_tracker`. No populated position has been seen yet: if GLS sends one in a form the integration does not read, it logs one warning with the field names (never the values) and a link to report them.

## Parcel status reference

`status` on every parcel is one of the canonical `ParcelStatus` values
below — use these in automations rather than GLS' raw Dutch strings.

| `status` | Meaning | GLS state |
|---|---|---|
| `registered` | GLS was notified of the parcel | 0 (Aangekondigd bij GLS) |
| `in_transit` | In GLS' network | 1, 2 (ontvangen / op depot) |
| `out_for_delivery` | On the delivery vehicle today | 3 (Onderweg - geladen voor aflevering) |
| `at_pickup_point` | Arrived at a ParcelShop, ready to collect | (mapped once observed) |
| `delivered` | Handed over | 4 (Afgeleverd) |
| `returning` | On the way back to the sender | (mapped once observed) |
| `problem` | Carrier reports an exception | 5 (Terug op depot) |
| `unknown` | A state we have not mapped yet | anything else — logged once at warning level with a ready-to-paste issue link |

## Events

The coordinator fires events on the HA event bus when something interesting
happens to a parcel, so automations can react without polling per-parcel
sensors.

| Event | When | Payload |
|---|---|---|
| `gls_parcel_registered` | A new parcel appears in the active list | The full parcel dict (see the table above) |
| `gls_parcel_status_changed` | A parcel's canonical `status` value changes, except the final hop to delivered | Same payload plus `old_status` and `new_status` |
| `gls_parcel_delivered` | An incoming parcel is delivered | The full parcel dict |
| `gls_parcel_delivery_time_changed` | A parcel's expected delivery time changes to a new value | Same payload plus `old_planned_from`, `new_planned_from`, `old_planned_to`, `new_planned_to` |

Every payload also carries a `device_id`. Events do not fire for parcels
that were already tracked when HA first started.

If you build automations in the UI, these same events are also available as
no-code **device triggers** (**Settings → Automations → Create → Add trigger
→ Device**).

See [`examples/automations/`](examples/automations/) for ready-to-paste
event-driven automations.

## Services

| Service | Description |
|---|---|
| `gls.track_parcel` | Start tracking a parcel — `tracking_code` (required) and `postal_code` (optional, defaults to the hub postal code), plus an optional `contents`. |
| `gls.untrack_parcel` | Stop tracking a parcel — `tracking_code`. |
| `gls.update_contents` | Set what is in a parcel, in your own words — `tracking_code`, `contents` (empty clears it) and optional `config_entry_id` to pick the hub or account. |

## Examples

Ready-to-paste automations and dashboard snippets live in
[`examples/`](examples/), including a [card that adds a parcel from a
dashboard](examples/dashboards/add_parcel_card.yaml).

### Community Lovelace cards

Third-party cards that work with this integration's sensors:

- [jonisnet/ha-parcel-card](https://github.com/jonisnet/ha-parcel-card)
- [klaptafel/ha-package-tracker-card](https://github.com/klaptafel/ha-package-tracker-card)

## Debugging

To capture the raw GLS API response, enable debug logging:

```yaml
logger:
  default: warning
  logs:
    custom_components.gls: debug
```

Restart Home Assistant, wait for the next poll (or press the **Refresh**
button), and check **Settings → System → Logs**.

## Troubleshooting

| Symptom | Likely cause |
|---------|--------------|
| `cannot_connect` during setup | GLS is unreachable; check your network |
| A parcel shows `unknown` | GLS has not scanned it yet, or its state is not mapped — check the logs for a ready-to-paste issue link |
| Sensors not updating | Check **Settings → System → Logs** for `gls` entries |

If GLS's postcode-protected details are unavailable but basic tracking still
works, the integration keeps showing the basic parcel status. Weight and
history remain empty until GLS provides the details.

## Related integrations

This integration is part of [**ha-parcel-integrations**](https://ha-parcel-integrations.github.io/) — a family of
parcel-carrier integrations that all publish the same canonical parcel format,
statuses and events.

- [**Parcel Aggregator**](https://github.com/ha-parcel-integrations/ha-parcel-aggregator) rolls every installed carrier
  up into one set of sensors.
- Browse [the organisation](https://ha-parcel-integrations.github.io/) for the current list of supported carriers.

## Disclaimer

This is an independent, community-built project. It is not affiliated with, endorsed by, sponsored by, or supported by GLS, Home Assistant, or any other third party referenced in this project. Please don't contact GLS for support with this integration.

All third-party trademarks, trade names, product names, logos, and other brand assets are the property of their respective owners. References to them are solely to identify the relevant carrier or service and do not imply affiliation, sponsorship, or endorsement. Nothing in this project grants or implies any licence or right to use third-party brand assets.

This integration may rely on public, unofficial, or undocumented carrier interfaces, accessed with your own account or API key where required. These may change or be withdrawn without notice and may be subject to GLS's terms. Data is sent only to GLS's own services or those of its group; this project operates no servers of its own. You are responsible for ensuring that your use complies with applicable law and those terms. Use is at your own risk; see the [licence](LICENSE) for warranty limitations.

## Contributing

Pull requests and issues are welcome. Please open an issue before
submitting a large change.

## License

MIT
