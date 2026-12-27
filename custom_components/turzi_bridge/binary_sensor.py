"""«Turzi Access» inputs: a door's contact, read from the building's broker (access.py)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .access_entity import TurziAccessEntity, setup_platform


class TurziAccessBinarySensor(TurziAccessEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool | None:
        return {"on": True, "off": False}.get(self._data.state or "")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, "binary_sensor", TurziAccessBinarySensor)
