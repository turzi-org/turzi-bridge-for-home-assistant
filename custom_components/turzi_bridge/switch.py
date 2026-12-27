"""«Turzi Access» relays that are not a door's lock, read from the building's broker (access.py). Read only."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .access_entity import TurziAccessEntity, read_only, setup_platform


class TurziAccessSwitch(TurziAccessEntity, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        return {"on": True, "off": False}.get(self._data.state or "")

    async def async_turn_on(self, **kwargs: Any) -> None:
        raise read_only()

    async def async_turn_off(self, **kwargs: Any) -> None:
        raise read_only()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, "switch", TurziAccessSwitch)
