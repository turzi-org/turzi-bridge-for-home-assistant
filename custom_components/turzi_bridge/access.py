"""«Turzi Access»: the access controllers' doors, read from the building's broker (turzi-apps#3810).

Santiago decided on 27/12 that Home Assistant gets door and relay state from
Turzi, instantly, instead of polling the panels. The access controller already
publishes its doors on the building's broker for the Stack's automations
(PROTOCOL_V1.1.md §8), and this bridge is already connected there, so it reads
them:

- `access/{controller}/availability`: `{"state": "online" | "offline"}`, with a
  last will. While a controller is offline, every one of its entities is
  unavailable, whatever its retained state says.
- `access/{controller}/state/{domain}/{object_id}`: Home Assistant's state shape,
  `{"state", "last_changed", "attributes"}`, for `lock`, `binary_sensor` and
  `switch` (`event` topics are left alone). `unavailable` means the controller
  could not read that terminal.
- `access/{controller}/entities`: names and doors, so entities are named and
  grouped by door. Without it an entity is named by its id and grouped under
  its controller.

Read only, on purpose: the bridge's login may only subscribe under `access/`,
and these entities take no commands (opening a door stays app → API →
integration). They are never published back up to Turzi either: `scope` and
`should_expose` skip every entity of this integration, or a door would loop
back into Turzi as a Home Assistant entity.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

_LOGGER = logging.getLogger(__name__)

ACCESS_PREFIX = "access/"
# Entities first, so a door's name and grouping are usually known before its
# first state arrives; the broker sends each subscription's retained messages
# in order.
ACCESS_TOPICS = ("access/+/entities", "access/+/availability", "access/+/state/#")
DOMAINS = ("binary_sensor", "lock", "switch")


def signal_new(entry_id: str, domain: str) -> str:
    """A new entity of `domain` to add, for its platform."""
    return f"turzi_access_new_{entry_id}_{domain}"


def signal_update(entry_id: str, key: str) -> str:
    """An entity's state, availability or name changed."""
    return f"turzi_access_update_{entry_id}_{key}"


def signal_remove(entry_id: str, key: str) -> str:
    """An entity its controller no longer lists."""
    return f"turzi_access_remove_{entry_id}_{key}"


def parse_topic(topic: str) -> tuple[str, str, str | None] | None:
    """(`availability` | `entities` | `state`, controller, cloud entity id or None); None for any other topic."""
    parts = topic.split("/")
    if len(parts) < 3 or parts[0] != "access" or not parts[1] or parts[1] in ("+", "#"):
        return None
    controller = parts[1]
    if len(parts) == 3 and parts[2] in ("availability", "entities"):
        return parts[2], controller, None
    if len(parts) == 5 and parts[2] == "state" and parts[3] and parts[4]:
        return "state", controller, f"{parts[3]}.{parts[4]}"
    return None


def entity_key(controller: str, entity_id: str) -> str:
    return f"{controller}:{entity_id}"


@dataclass
class AccessEntity:
    """One door terminal as its controller says it."""

    controller: str
    entity_id: str
    state: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    name: str | None = None
    device_class: str | None = None
    door_id: str | None = None
    door_name: str | None = None

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]

    @property
    def key(self) -> str:
        return entity_key(self.controller, self.entity_id)


def _payload(raw: bytes | bytearray | str) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


class TurziAccess:
    """What the bridge heard under `access/`, and the platforms' signals."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.entities: dict[str, AccessEntity] = {}
        self.online: dict[str, bool] = {}
        # What each controller's `entities` topic listed: cloud entity id → info.
        self.listed: dict[str, dict[str, dict[str, Any]]] = {}
        self.announced: set[str] = set()

    def available(self, key: str) -> bool:
        entity = self.entities.get(key)
        if entity is None or entity.state in (None, "unavailable"):
            return False
        return self.online.get(entity.controller, False)

    @callback
    def handle(self, topic: str, raw: bytes | bytearray | str) -> None:
        """One message under `access/`. A malformed one is dropped, never raised: it must not take the link down."""
        parsed = parse_topic(topic)
        if parsed is None:
            return
        kind, controller, entity_id = parsed
        payload = _payload(raw) if raw else None
        if kind == "availability":
            self._availability(controller, payload)
        elif kind == "entities":
            self._listed(controller, payload)
        elif entity_id is not None and entity_id.split(".", 1)[0] in DOMAINS:
            self._state(controller, entity_id, payload)

    def _availability(self, controller: str, payload: Any) -> None:
        online = isinstance(payload, dict) and payload.get("state") == "online"
        if self.online.get(controller) == online:
            return
        self.online[controller] = online
        for entity in self.entities.values():
            if entity.controller == controller:
                async_dispatcher_send(self.hass, signal_update(self.entry_id, entity.key))

    def _listed(self, controller: str, payload: Any) -> None:
        items = payload.get("entities") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return
        listed: dict[str, dict[str, Any]] = {}
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("entity_id"), str) and "." in item["entity_id"]:
                listed[item["entity_id"]] = item
        before = self.listed.get(controller)
        self.listed[controller] = listed
        for entity in list(self.entities.values()):
            if entity.controller != controller:
                continue
            if entity.entity_id not in listed:
                # Only once the controller has listed its entities: a controller with no list keeps them all.
                self.entities.pop(entity.key, None)
                self.announced.discard(entity.key)
                async_dispatcher_send(self.hass, signal_remove(self.entry_id, entity.key))
                continue
            if before is None or before.get(entity.entity_id) != listed[entity.entity_id]:
                self._apply_listing(entity)
                async_dispatcher_send(self.hass, signal_update(self.entry_id, entity.key))

    def _apply_listing(self, entity: AccessEntity) -> None:
        info = self.listed.get(entity.controller, {}).get(entity.entity_id) or {}
        entity.name = info.get("name") if isinstance(info.get("name"), str) else None
        entity.door_id = str(info["door_id"]) if info.get("door_id") else None
        entity.door_name = info.get("door_name") if isinstance(info.get("door_name"), str) else None
        if isinstance(info.get("device_class"), str):
            entity.device_class = info["device_class"]

    def _state(self, controller: str, entity_id: str, payload: Any) -> None:
        key = entity_key(controller, entity_id)
        listed = self.listed.get(controller)
        if listed is not None and entity_id not in listed:
            return
        if payload is None:
            # A cleared retained state: the entity is gone from the broker.
            if key in self.entities:
                self.entities.pop(key)
                self.announced.discard(key)
                async_dispatcher_send(self.hass, signal_remove(self.entry_id, key))
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("state"), str):
            return
        entity = self.entities.get(key)
        if entity is None:
            entity = AccessEntity(controller, entity_id)
            self.entities[key] = entity
        entity.state = payload["state"]
        attributes = payload.get("attributes")
        entity.attributes = attributes if isinstance(attributes, dict) else {}
        if isinstance(entity.attributes.get("device_class"), str):
            entity.device_class = entity.attributes["device_class"]
        self._apply_listing(entity)
        if key not in self.announced:
            self.announced.add(key)
            async_dispatcher_send(self.hass, signal_new(self.entry_id, entity.domain), entity)
        else:
            async_dispatcher_send(self.hass, signal_update(self.entry_id, key))
