"""«Turzi Access» relays that open a door, read from the building's broker (access.py). Read only."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .access_entity import TurziAccessEntity, read_only, setup_platform


class TurziAccessLock(TurziAccessEntity, LockEntity):
    @property
    def is_locked(self) -> bool | None:
        return {"locked": True, "unlocked": False}.get(self._data.state or "")

    async def async_lock(self, **kwargs: Any) -> None:
        raise read_only()

    async def async_unlock(self, **kwargs: Any) -> None:
        raise read_only()

    async def async_open(self, **kwargs: Any) -> None:
        raise read_only()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    setup_platform(hass, entry, add, "lock", TurziAccessLock)
