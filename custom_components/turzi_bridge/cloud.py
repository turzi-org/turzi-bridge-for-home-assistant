"""Turzi Cloud sync: catalog registration and remote exposure config.

Implements the management plane for cloud-enrolled bridges:
- Catalog up via HTTPS (BRIDGE_CLOUD_API.md §3): the bridge's publish scope,
  POSTed with the bridge token. Never transits MQTT: it carries entities the
  privacy blocklist holds back (`locally_blocked`), and house clients must not
  read those.
- Exposure config down (PROTOCOL.md, Exposure Configuration): applied from
  the catalog response here, and from the retained config/exposure MQTT
  topic via TurziMqttBridge.

Manual/self-hosted entries never use this module.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from types import MappingProxyType
from typing import Any

import aiohttp

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)

from .enrollment import entry_title
from .tls import async_post
from .scope import (
    blocked_of,
    candidates,
    domain_filter_title,
    entity_names,
    join_names,
    scope_of,
    take_snapshot,
)

from .const import (
    CONF_API_ADDRESS,
    CONF_API_BASE_URL,
    CONF_AUTO_ADD_NEW,
    CONF_BRIDGE_TOKEN,
    CONF_CONFIG_REVISION,
    CONF_FILTER_SNAPSHOT,
    DOMAIN,
    FILTER_DEVICE_CLASSES,
    FILTER_DOMAIN,
    FILTER_ENTITIES,
    PROTOCOL_VERSION,
    SELECTABLE_DOMAINS,
    SUBENTRY_DOMAIN_FILTER,
    SUBENTRY_ENTITY_FILTER,
)

_LOGGER = logging.getLogger(__name__)

CATALOG_DEBOUNCE_SECONDS = 10
CATALOG_TIMEOUT = aiohttp.ClientTimeout(total=30)
CAPABILITIES = ["remote_config"]


def _area_of(devices: dr.DeviceRegistry, reg_entry: Any) -> str | None:
    """The entity's area as Home Assistant shows it: its own, else its device's.

    An entity in HA usually has no area of its own and follows its device's; HA
    sets `area_id` on the entity only when someone moves that one entity
    elsewhere (turzi-apps#3186: at Cedro Azul 553 of 557 catalog entities read
    no area although nearly all sat in a room through their device). The
    platform places a house's things in rooms by this area, so sending only the
    entity's own left them nowhere.
    """
    if reg_entry.area_id:
        return reg_entry.area_id
    if not reg_entry.device_id:
        return None
    device = devices.async_get(reg_entry.device_id)
    return device.area_id if device is not None and device.area_id else None


def _area_name(areas: ar.AreaRegistry, area_id: str | None) -> str | None:
    """The area's name as Home Assistant shows it, for people (turzi-apps#3275).

    `area` stays the area's id, which the platform keys a unit's rooms and an
    area's place on, so it is sent beside it and never instead of it. None for
    no area, or one gone from the registry.
    """
    if not area_id:
        return None
    area = areas.async_get_area(area_id)
    return area.name if area is not None and area.name else None


def _device_of(devices: dr.DeviceRegistry, device_id: str | None) -> dict[str, Any] | None:
    """The Home Assistant device an entity belongs to, as the catalog reports it.

    BRIDGE_CLOUD_API.md §3, `device`. The platform groups entities into devices
    by this id (INTEGRATIONS.md §3.9) for its Dispositivos tab — health,
    diagnostics, suggestions — and never lets a device fill a fixture role, so
    this is grouping and nothing more. Before it, the platform saw every HA
    entity flat and could not tell that four of them were one Shelly.

    str() on the name for the reason given on the entity names below: the
    platform's catalog must not depend on a registry holding a string there.
    """
    if not device_id:
        return None
    device = devices.async_get(device_id)
    if device is None:
        return None
    return {
        "id": device.id,
        "name": str(device.name_by_user or device.name or device.id),
        "manufacturer": device.manufacturer,
        "model": device.model,
        "sw_version": device.sw_version,
        # BRIDGE_CLOUD_API.md §3 `device.connections`: how the platform joins
        # this device with a box it provisions (by MAC), brief 22 Q1. As HA
        # holds them; sorted, so the catalog's hash does not move with a set's order.
        "connections": [
            {"type": str(kind), "value": str(value)}
            for kind, value in sorted(device.connections or ())
        ],
    }


def _registry_word(reg_entry: er.RegistryEntry | None, field: str) -> str | None:
    """A registry enum as the word Home Assistant stores (`diagnostic`, `config`), or None."""
    value = getattr(reg_entry, field, None) if reg_entry is not None else None
    if value is None:
        return None
    return str(getattr(value, "value", value))


def build_catalog(hass: HomeAssistant, entry: ConfigEntry) -> list[dict[str, Any]]:
    """Build the entity catalog: the bridge's actual publish scope.

    Only the entities some filter matches are reported (`exposure.PublishScope`,
    the same rule publishing applies): the platform never sees unwanted
    entities, and everything in the catalog is published unless an exclusion
    names it. An excluded one is still listed, `exposed: false` and
    `locally_blocked: true`, so the platform can show why it is missing.
    """
    scope = scope_of(entry)
    blocked = blocked_of(entry)
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    entities: list[dict[str, Any]] = []
    for candidate in candidates(hass):
        if not scope.includes(candidate.entity_id, candidate.device_class):
            continue
        reg_entry, state = candidate.registry_entry, candidate.state
        if reg_entry is not None:
            # str() because `state.name` hands back the friendly_name attribute
            # verbatim, whatever type it holds — a `homeassistant: customize:`
            # block or a template `name: 2024` puts an int there — and the
            # platform rejects the WHOLE catalog over a single non-string name.
            name = str(
                reg_entry.name
                or reg_entry.original_name
                or (state.name if state else None)
                or reg_entry.entity_id
            )
            created_at = getattr(reg_entry, "created_at", None)
            area = _area_of(devices, reg_entry)
            added_on = created_at.isoformat() if created_at else None
            device = _device_of(devices, reg_entry.device_id)
        else:
            # No registry entry: nowhere in HA for an area, a creation date or
            # a device to live. str() for the reason given above.
            name = str(state.name or state.entity_id)
            area = added_on = device = None
        entity_id = candidate.entity_id
        entities.append(
            {
                "id": entity_id,
                # Home Assistant's own id for the entity, which survives a rename
                # of its entity_id: with it the platform tells a rename from one
                # entity leaving and another arriving, and what hangs on the
                # entity (a door's lock, an automation, its history) follows
                # (turzi-apps BRIDGE_CLOUD_API.md §3.3). Left out for an entity
                # with no registry entry, which cannot be renamed.
                **({"registry_id": reg_entry.id} if reg_entry else {}),
                "domain": entity_id.split(".", 1)[0],
                "slug": entity_id.split(".", 1)[1],
                "name": name,
                "area": area,
                "area_name": _area_name(areas, area),
                "device_class": candidate.device_class,
                "exposed": entity_id not in blocked,
                "locally_blocked": entity_id in blocked,
                "last_seen": state.last_updated.isoformat() if state else None,
                "added_on": added_on,
                "device": device,
                # What Home Assistant itself keeps off a dashboard (turzi-apps
                # BRIDGE_CLOUD_API.md §3, #3038): a diagnostic or configuration
                # entity (an RSSI, a firmware switch) and one a person or its
                # integration hid. The category in HA's own words, null when it
                # has none; `hidden` true when HA holds a `hidden_by`. An entity
                # with no registry entry has neither. The platform leaves them
                # out of its suggestions and role pickers; they are still
                # published and still listed, so nothing that used one breaks.
                "entity_category": _registry_word(reg_entry, "entity_category"),
                "hidden": reg_entry is not None and reg_entry.hidden_by is not None,
            }
        )

    entities.sort(key=lambda e: e["id"])
    return entities


class TurziCloudSync:
    """Catalog registration + exposure application for a cloud entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._debounce_task: asyncio.Task | None = None
        self._last_hash: str | None = None
        self._unsub_registry: callback | None = None
        self._unsub_devices: callback | None = None
        self._unsub_areas: callback | None = None

    # ── Lifecycle ────────────────────────────────────────────────────────

    def start(self) -> None:
        """Register the catalog now and on future registry changes."""
        self.hass.async_create_task(
            self.async_register_catalog(), "turzi_cloud_catalog_initial"
        )

        @callback
        def _on_registry_updated(_event) -> None:
            self.schedule_register()

        self._unsub_registry = self.hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _on_registry_updated
        )
        # The catalog now carries each entity's DEVICE, and renaming a device —
        # or HA learning its firmware — changes the device registry, not the
        # entity registry. Without this the platform would show the old name
        # until some unrelated entity changed.
        self._unsub_devices = self.hass.bus.async_listen(
            dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_registry_updated
        )
        # The catalog carries each area's name too (turzi-apps#3275): renaming
        # an area changes the area registry alone.
        self._unsub_areas = self.hass.bus.async_listen(
            ar.EVENT_AREA_REGISTRY_UPDATED, _on_registry_updated
        )

    def stop(self) -> None:
        if self._unsub_registry:
            self._unsub_registry()
            self._unsub_registry = None
        if self._unsub_devices:
            self._unsub_devices()
            self._unsub_devices = None
        if self._unsub_areas:
            self._unsub_areas()
            self._unsub_areas = None
        if self._debounce_task and not self._debounce_task.done():
            self._debounce_task.cancel()

    def schedule_register(self) -> None:
        """Debounced catalog re-registration."""
        if self._debounce_task and not self._debounce_task.done():
            self._debounce_task.cancel()

        async def _debounced() -> None:
            await asyncio.sleep(CATALOG_DEBOUNCE_SECONDS)
            await self.async_register_catalog()

        self._debounce_task = self.hass.async_create_task(
            _debounced(), "turzi_cloud_catalog_debounced"
        )

    # ── Catalog registration ─────────────────────────────────────────────

    async def async_register_catalog(self) -> None:
        """POST the catalog; apply the exposure config from the response."""
        token = self.entry.data.get(CONF_BRIDGE_TOKEN)
        base_url = self.entry.data.get(CONF_API_BASE_URL)
        if not token or not base_url:
            return

        entities = build_catalog(self.hass, self.entry)
        integration = await async_get_integration(self.hass, DOMAIN)
        payload = {
            "catalog_hash": "sha256:"
            + hashlib.sha256(
                json.dumps(entities, sort_keys=True).encode()
            ).hexdigest(),
            "protocol_version": PROTOCOL_VERSION,
            "bridge_version": integration.version and str(integration.version),
            "core_version": HA_VERSION,
            "capabilities": CAPABILITIES,
            "applied_config_revision": self.entry.options.get(CONF_CONFIG_REVISION),
            "entities": entities,
        }
        if payload["catalog_hash"] == self._last_hash:
            return

        try:
            async with async_post(
                self.hass,
                base_url,
                self.entry.data.get(CONF_API_ADDRESS),
                "/bridge/catalog",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CATALOG_TIMEOUT,
            ) as resp:
                if resp.status == 401:
                    _LOGGER.error("Bridge token revoked — re-enrollment required")
                    async_create_issue(
                        self.hass,
                        DOMAIN,
                        f"token_revoked_{self.entry.entry_id}",
                        is_fixable=False,
                        severity=IssueSeverity.ERROR,
                        translation_key="token_revoked",
                    )
                    self.entry.async_start_reauth(self.hass)
                    return
                if resp.status != 200:
                    _LOGGER.warning("Catalog registration failed: HTTP %s", resp.status)
                    return
                body = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Catalog registration failed: %s", err)
            return

        self._last_hash = payload["catalog_hash"]
        async_delete_issue(self.hass, DOMAIN, f"token_revoked_{self.entry.entry_id}")
        _LOGGER.debug("Catalog registered (%d entities)", len(entities))

        # The community's and organization's names, sent with every catalog
        # answer, so a renamed community reaches the title when the bridge starts.
        title = entry_title(body.get("names"))
        if title and title != self.entry.title:
            self.hass.config_entries.async_update_entry(self.entry, title=title)

        exposure = body.get("exposure")
        if exposure:
            await self.async_apply_exposure(exposure)

    # ── Exposure application ─────────────────────────────────────────────

    async def async_apply_exposure(self, exposure: dict[str, Any]) -> None:
        """Apply a platform exposure revision (from catalog response or MQTT).

        Revision replay protection, local blocklist supremacy, and retained-
        state cleanup all follow PROTOCOL.md (Exposure Configuration). The
        options update propagates to the running bridge via the existing
        update listener, which also handles state publish/cleanup diffs.
        """
        revision = exposure.get("revision")
        entities = exposure.get("entities")
        if not isinstance(revision, int) or not isinstance(entities, list):
            _LOGGER.warning("Ignoring malformed exposure config")
            return

        current = self.entry.options.get(CONF_CONFIG_REVISION) or 0
        if revision <= current:
            _LOGGER.debug(
                "Ignoring exposure revision %s (applied: %s)", revision, current
            )
            return

        blocked = blocked_of(self.entry)
        effective = [e for e in entities if isinstance(e, str) and e not in blocked]
        auto_add = [
            d
            for d in exposure.get("auto_add_domains", [])
            if isinstance(d, str) and d in SELECTABLE_DOMAINS
        ]

        # A revision speaks the protocol's terms, and here they become filters:
        # a domain filter per auto-add domain and one entity filter for the
        # named entities. They replace the local filters, as a revision always
        # replaced the local exposure; exclusions stay, and still win.
        manager = self.hass.config_entries
        for subentry_id, subentry in list(self.entry.subentries.items()):
            if subentry.subentry_type in (SUBENTRY_DOMAIN_FILTER, SUBENTRY_ENTITY_FILTER):
                manager.async_remove_subentry(self.entry, subentry_id)
        filters: list[dict[str, Any]] = []
        for domain in auto_add:
            data = {FILTER_DOMAIN: domain, FILTER_DEVICE_CLASSES: []}
            filters.append(data)
            manager.async_add_subentry(
                self.entry,
                ConfigSubentry(
                    data=MappingProxyType(data),
                    subentry_type=SUBENTRY_DOMAIN_FILTER,
                    title=await domain_filter_title(self.hass, domain, []),
                    unique_id=domain,
                ),
            )
        if effective:
            data = {FILTER_ENTITIES: effective}
            filters.append(data)
            manager.async_add_subentry(
                self.entry,
                ConfigSubentry(
                    data=MappingProxyType(data),
                    subentry_type=SUBENTRY_ENTITY_FILTER,
                    title=join_names(entity_names(self.hass, effective)),
                    unique_id=None,
                ),
            )
        new_options = {
            **self.entry.options,
            CONF_AUTO_ADD_NEW: bool(auto_add),
            CONF_FILTER_SNAPSHOT: take_snapshot(self.hass, filters),
            CONF_CONFIG_REVISION: revision,
        }
        self.hass.config_entries.async_update_entry(self.entry, options=new_options)
        _LOGGER.info(
            "Applied exposure revision %s (%d entities, %d blocked locally)",
            revision,
            len(effective),
            len(entities) - len(effective),
        )
        # Report effective exposure (and the applied revision) back upstream.
        self.schedule_register()
