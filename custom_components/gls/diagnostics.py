"""Diagnostics support for the GLS parcel tracker integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from . import GlsConfigEntry
from .account.coordinator import GlsAccountCoordinator

TO_REDACT = {
    # Account credentials and every Danish identity/contact spelling.
    "uid",
    "identityId",
    "userId",
    "refresh_token",
    "session_id",
    "id_token",
    "api_key",
    "refreshToken",
    "idToken",
    "password",
    "pickUpCode",
    "pickupCode",
    "senderName",
    "senderZipCode",
    "receiverContact",
    "receiverAddress",
    "receiverZipCode",
    # GLS Poland's spellings of the same recipient data, and the account's
    # sign-in phone number stored in the entry data.
    "receiverPostalCode",
    "trackingId",
    "phone",
    "receiverCity",
    "courierPhoneNumber",
    "trackingUid",
    "packageUid",
    "packageNo",
    "customName",
    "receiverEmail",
    "shareParcelLink",
    "trustPilotLink",
    "podImageUrl",
    "parcel_no",
    "postal_code",
    "parcelNo",
    "shipmentNo",
    "shipmentUniqueNo",
    "gpNo",
    "uniqueNo",
    "reference",
    "trackingReference",
    "zipcode",
    "zipCode",
    "postalCode",
    "city",
    "street",
    "houseNo",
    "houseNoAdd",
    "name",
    "name2",
    "name3",
    "email",
    "gpsLocation",
    # deliveryPreference nests the recipient's email (under contactValues[].
    # value), address and preference UUIDs — redact the whole block.
    "deliveryPreference",
    "consignee",
    "contactValues",
    "houseNumber",
    "houseNumberAddition",
    # DE's persisted group parcelNumber (tuNo) — same identifier class as
    # parcelNo/uniqueNo/gpNo above.
    "de_parcel_number",
    "parcelNumber",
    # DE's stable cross-app-instance parcel uuid — same
    # identifier class as parcelNumber above.
    "id",
    # The *canonical* (normalize_parcel_*) top-level fields, not just the
    # raw payload's own key spellings above. Without these, a parcel dict's
    # "raw" sub-tree gets redacted but its own "barcode"/"sender"/"receiver"/"contents"/
    # "pickup_point"/"url" siblings don't — and "url" embeds the tracking
    # number and postal code as literal query-string values (NL's
    # gls-info.nl deep-link, DE/generic gls-group.com's), which
    # async_redact_data can't partially scrub, so the whole field is
    # redacted rather than left exposed.
    "barcode",
    "sender",
    "receiver",
    "contents",
    "pickup_point",
    "url",
    # GLS Germany's guest-account identity: a stable per-install
    # identifier, so it is redacted. It lives in
    # entry.data (de_app_instance_id) and, defensively, under any of these
    # key spellings in case a token or the id ever rides along in a raw
    # payload. The session's live bearer token is never persisted to
    # entry.data/entry.options at all, so it can't appear in "entry_data"
    # below; these keys are a defensive net for "raw" all the same.
    "de_app_instance_id",
    "appInstanceId",
    "accessToken",
    "token",
    # Group-leaf identifiers that carry the same parcel number as
    # parcelNo/uniqueNo above (ha-gls#6): referenceNo/tuNo are flat
    # top-level keys, redacted here directly; references[]'s UNITNO entry
    # is typed by a sibling "type" field and handled in
    # _redact_group_sensitive below alongside CUSTREF.
    "referenceNo",
    "tuNo",
    # GLS Canada / Dicom's postcode-enhanced envelope carries recipient data
    # the code-only route never returns: the shipper's account, POD imagery of
    # the drop-off, free-text drop-off notes and exact delivery coordinates.
    # The status vocabulary is deliberately left readable — it is what the
    # unrecognised-status issue template asks users to attach: the canonical
    # raw_status, and activities[].status with its activityDate/terminal.
    # (currentStatus.name is collateral of the recipient-"name" key above; the
    # same value survives as raw_status, so it is not worth a special case.)
    "trackingNumber",
    "statusDetail",
    "activityImages",
    "billingAccount",
    "latitude",
    "longitude",
    "parcelId",
    # The driver's live position (NL deliveryStatus, DE realTimeTracking).
    "driverPosition",
    "position",
    # GLS US's public summary carries the delivery address, who signed for the
    # parcel, the free-text drop-off note and the identifiers its mobile
    # tracker uses to fetch proof-of-delivery imagery (which this integration
    # never calls). As with CA, the status vocabulary is left readable — the
    # unrecognised-status template asks for status/eventDetails/eventDateTime.
    "deliveryAddress",
    "signedBy",
    "deliveredAt",
    "controlNumber",
    "podSignatureId",
    "stopId",
    # GLS Spain / Portugal is the most PII-dense surface in the family: one
    # reply carries both addresses, the sender, the name of whoever signed,
    # the pickup point's collection code and PIN, and — uniquely in this
    # suite — the recipient's identity-document number. Status codes and
    # sentences stay readable, as with CA and US, because that is exactly
    # what the unrecognised-status template asks users to attach.
    #
    # "receiverDocumentId" is an identity-document number and is the most
    # sensitive field this integration ever sees. It must never reach a
    # diagnostics export, a fixture or a log line.
    "receiverDocumentId",
    "receiverName",
    "destination",
    "origin",
    "clientReference",
    "address",
    "phones",
    "collectionCode",
    "pin",
    # The carrier's own misspelling of "reason", carrying an internal reason
    # string on a scan. Redact that exact spelling; do not "fix" it, or the
    # field stops being redacted the moment the carrier keeps the typo.
    "reaseon",
    # ES's internal shipment id, which is also its consumer deep link — same
    # identifier class as DE's "id" above.
    "expeditionUuid",
    "expeditionCode",
    # GLS Germany's account: the verified email addresses, the sign-in name,
    # the recipient and sender blocks, the shop block and the key that opens a
    # parcel in the app. (The account's own ``sub`` is ``uid`` above.)
    "emailAddress",
    "signInName",
    "recipientName",
    "consigneeInformation",
    "senderInformation",
    "shopInformation",
    "unlockKey",
}


def _redact_group_sensitive(data: Any) -> Any:
    """Redact the group-leaf ``references[].value`` (CUSTREF/UNITNO) and ``signature.value``.

    Both live too deep/context-dependently for the flat ``TO_REDACT`` key set
    above: a ``references[]`` entry is typed by a sibling ``type`` field, so
    redacting every ``value`` key outright would also blank the harmless
    WEIGHT one; ``signature.value`` needs a nested, key-specific match. Runs
    as its own recursive pass before ``async_redact_data`` so the generic
    flat-key pass still handles ``postalCode``/``barcode``/``url``/… untouched.
    A no-op for NL/DE data — neither ever carries a ``references[]`` entry
    typed ``CUSTREF``/``UNITNO`` or a ``signature`` dict. ``UNITNO`` carries
    the same parcel number as ``referenceNo``/``tuNo`` (ha-gls#6).
    """
    if isinstance(data, list):
        return [_redact_group_sensitive(item) for item in data]
    if isinstance(data, dict):
        redacted = dict(data)
        if redacted.get("type") in ("CUSTREF", "UNITNO") and "value" in redacted:
            redacted["value"] = REDACTED
        signature = redacted.get("signature")
        if isinstance(signature, dict) and "value" in signature:
            redacted["signature"] = {**signature, "value": REDACTED}
        # GLS Canada envelopes a shipment under ``shipments[]``. Its
        # references are not typed like the group-leaf list above and can
        # contain customer references, so redact the whole field only when
        # this unmistakable Canadian shipment shape is present. A flat
        # TO_REDACT entry would incorrectly blank group WEIGHT references.
        if "trackingNumber" in redacted and "references" in redacted:
            redacted["references"] = REDACTED
        return {key: _redact_group_sensitive(value) for key, value in redacted.items()}
    return data


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: GlsConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a GLS config entry."""
    coordinator = entry.runtime_data.coordinator

    result: dict[str, Any] = {
        "entry_data": async_redact_data(dict(entry.data), TO_REDACT),
        "entry_options": async_redact_data(dict(entry.options), TO_REDACT),
        "polling": {
            "current_tier_minutes": coordinator.current_tier_minutes,
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
        },
        "counts": {
            "incoming_active": len(coordinator.data or []),
            "delivered": len(coordinator.delivered or []),
            "skipped_from_fetch": len(coordinator.delivered_codes),
        },
        "incoming": async_redact_data(
            _redact_group_sensitive(coordinator.data or []), TO_REDACT
        ),
        "delivered": async_redact_data(
            _redact_group_sensitive(coordinator.delivered or []), TO_REDACT
        ),
    }
    if isinstance(coordinator, GlsAccountCoordinator):
        result["account"] = coordinator.account_diagnostics()
    return result
