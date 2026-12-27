"""The entities of «Turzi Access» (access.py): read only, named and grouped by door."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .access import AccessEntity, TurziAccess, signal_new, signal_remove, signal_update
from .const import DOMAIN

UNIQUE_PREFIX = "turzi_access_"


def access_of(hass: HomeAssistant, entry: ConfigEntry) -> TurziAccess | None:
    return (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("access")


def read_only() -> HomeAssistantError:
    """What a command on one of these entities answers: doors are opened through Turzi, never from here."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="access_read_only",
    )


class TurziAccessEntity(Entity):
    """One door terminal, as its controller publishes it on the building's broker."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, access: TurziAccess, data: AccessEntity) -> None:
        self._access = access
        self._data = data
        self._attr_unique_id = f"{UNIQUE_PREFIX}{data.controller}_{data.entity_id}"
        if data.door_id:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"access_door_{data.door_id}")},
                name=data.door_name or data.door_id,
                manufacturer="Turzi",
                model="Turzi Access",
            )
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, f"access_controller_{data.controller}")},
                name="Turzi Access",
                manufacturer="Turzi",
                model="Turzi Access",
            )

    @property
    def name(self) -> str | None:
        return self._data.name or self._data.entity_id.split(".", 1)[1]

    @property
    def available(self) -> bool:
        return self._access.available(self._data.key)

    @property
    def device_class(self) -> Any:
        return self._data.device_class

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {"turzi_entity_id": self._data.entity_id}
        if self._data.attributes.get("held"):
            attributes["held"] = True
            attributes["held_until"] = self._data.attributes.get("held_until")
        return attributes

    async def async_added_to_hass(self) -> None:
        entry_id, key = self._access.entry_id, self._data.key
        self.async_on_remove(async_dispatcher_connect(self.hass, signal_update(entry_id, key), self.async_write_ha_state))
        self.async_on_remove(async_dispatcher_connect(self.hass, signal_remove(entry_id, key), self._async_gone))

    @callback
    def _async_gone(self) -> None:
        """Its controller no longer lists it: out of the registry too, so it does not linger as «restored»."""
        registry = er.async_get(self.hass)
        if self.registry_entry is not None:
            registry.async_remove(self.entity_id)
        else:
            self.hass.async_create_task(self.async_remove())


def setup_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    add: AddEntitiesCallback,
    domain: str,
    make: Callable[[TurziAccess, AccessEntity], TurziAccessEntity],
) -> None:
    """Add this domain's entities as they are first heard, and those heard before the platform loaded."""
    access = access_of(hass, entry)
    if access is None:
        return

    @callback
    def _new(data: AccessEntity) -> None:
        add([make(access, data)])

    entry.async_on_unload(async_dispatcher_connect(hass, signal_new(entry.entry_id, domain), _new))
    known = [make(access, data) for data in access.entities.values() if data.domain == domain and data.key in access.announced]
    if known:
        add(known)
