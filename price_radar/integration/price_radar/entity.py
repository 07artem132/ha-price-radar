"""Спільний пристрій сенсорів Цінового радара."""

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME
from .coordinator import RadarCoordinator


class RadarEntity(CoordinatorEntity[RadarCoordinator]):
    _attr_has_entity_name = True
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, DOMAIN)}, name=NAME)

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None
