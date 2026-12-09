"""Device trackers for GLS: where the driver bringing a parcel is, from GLS live tracking.

One tracker per parcel that GLS tracks live (``coordinator.live``). Only with
the opt-in live-tracking option on does ``coordinator.live`` hold anything,
and only the Netherlands and Germany send a position.
"""

from __future__ import annotations

from homeassistant.components.device_tracker import TrackerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import GlsConfigEntry
from .coordinator import GlsBaseCoordinator
from .device import ATTRIBUTION, build_device_info

PARALLEL_UPDATES = 0


def driver_unique_id(entry_id: str, barcode: str) -> str:
    """Return the unique id of the tracker for the driver bringing a parcel."""
    return f"{entry_id}_driver_{barcode}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GlsConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add a tracker per parcel GLS tracks live, and keep the set in sync."""
    coordinator = entry.runtime_data.coordinator
    registry = er.async_get(hass)
    known: set[str] = set()

    @callback
    def _sync() -> None:
        current = set(coordinator.live)
        if new := current - known:
            known.update(new)
            async_add_entities(
                GlsDriver(coordinator, entry, barcode) for barcode in sorted(new)
            )
        if not coordinator.live_complete:
            # A parcel missing from an incomplete poll may still be on the van.
            return
        keep = {driver_unique_id(entry.entry_id, barcode) for barcode in current}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain == "device_tracker" and entity.unique_id not in keep:
                # Removed via the registry, not self-removal, to avoid ghost entities.
                registry.async_remove(entity.entity_id)
        known.intersection_update(current)

    _sync()
    entry.async_on_unload(coordinator.async_add_listener(_sync))


class GlsDriver(CoordinatorEntity[GlsBaseCoordinator], TrackerEntity):
    """Where the GLS driver bringing one parcel is."""

    _attr_has_entity_name = True
    _attr_translation_key = "driver"
    _attr_attribution = ATTRIBUTION

    def __init__(
        self, coordinator: GlsBaseCoordinator, entry: GlsConfigEntry, barcode: str
    ) -> None:
        """Initialise the tracker."""
        super().__init__(coordinator)
        self._barcode = barcode
        self._attr_unique_id = driver_unique_id(entry.entry_id, barcode)
        self._attr_translation_placeholders = {"barcode": barcode}
        self._attr_device_info = build_device_info(entry)  # type: ignore[assignment]  # TrackerEntity types it None, but a device is allowed
        self._read()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._read()
        super()._handle_coordinator_update()

    def _read(self) -> None:
        position = self.coordinator.live.get(self._barcode)
        self._attr_available = position is not None
        self._attr_latitude = position["latitude"] if position else None
        self._attr_longitude = position["longitude"] if position else None
        self._attr_location_accuracy = 0
        stops = position["stops_away"] if position else None
        self._attr_extra_state_attributes = {
            "barcode": self._barcode,
            "stops_remaining": stops,
            "next_stop": stops == 1,
            # The arrival window GLS shows with the driver (Germany only).
            "eta_from": position.get("eta_from") if position else None,
            "eta_to": position.get("eta_to") if position else None,
        }

    @property
    def available(self) -> bool:
        """Available while the poll works and GLS shows the driver."""
        return super().available and self._attr_available
