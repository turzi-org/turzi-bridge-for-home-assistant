"""«Turzi Access» (turzi-apps#3810): Turzi's doors, read from the building's broker, never sent back up."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.turzi_bridge.access import ACCESS_TOPICS, parse_topic
from custom_components.turzi_bridge.const import DOMAIN
from custom_components.turzi_bridge.mqtt_bridge import TurziMqttBridge
from custom_components.turzi_bridge.scope import candidates

from .helpers import HOUSE, FakeClient, bridge_entry, domain_filter

CTL = "c1000000-0000-4000-8000-000000000001"
LOCK = f"access/{CTL}/state/lock/access__portal"
CONTACT = f"access/{CTL}/state/binary_sensor/access__portal_contacto"
AVAILABILITY = f"access/{CTL}/availability"
ENTITIES = f"access/{CTL}/entities"


class Message:
    def __init__(self, topic: str, payload) -> None:
        self.topic = topic
        self.payload = payload if isinstance(payload, (bytes, str)) else json.dumps(payload).encode()


def state(value: str, **attributes) -> dict:
    return {"state": value, "last_changed": "2026-12-27T10:00:00Z", "attributes": attributes}


LISTING = {"entities": [
    {"entity_id": "lock.access__portal", "name": "Cerradura", "device_class": None, "door_id": "door-1", "door_name": "Portal"},
    {"entity_id": "binary_sensor.access__portal_contacto", "name": "Contacto", "device_class": "door", "door_id": "door-1", "door_name": "Portal"},
]}


async def set_up(hass: HomeAssistant, *subentries):
    entry = bridge_entry(hass, *subentries)
    with patch.object(TurziMqttBridge, "async_start", AsyncMock()), patch("custom_components.turzi_bridge.TurziCloudSync.start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    bridge = hass.data[DOMAIN][entry.entry_id]["bridge"]
    bridge._client = FakeClient()
    return entry, bridge


async def hear(hass: HomeAssistant, bridge: TurziMqttBridge, topic: str, payload) -> None:
    await bridge._handle_message(Message(topic, payload))
    await hass.async_block_till_done()


def ours(hass: HomeAssistant, cloud_entity_id: str) -> str | None:
    domain = cloud_entity_id.split(".", 1)[0]
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"turzi_access_{CTL}_{cloud_entity_id}")


def test_reads_only_its_own_topics() -> None:
    assert parse_topic(LOCK) == ("state", CTL, "lock.access__portal")
    assert parse_topic(AVAILABILITY) == ("availability", CTL, None)
    assert parse_topic(ENTITIES) == ("entities", CTL, None)
    assert parse_topic("access/+/availability") is None
    assert parse_topic(f"access/{CTL}/state/lock") is None
    assert parse_topic(f"house/{HOUSE}/state/lock/x") is None
    assert ACCESS_TOPICS == ("access/+/entities", "access/+/availability", "access/+/state/#")


async def test_a_door_is_named_grouped_by_door_and_follows_its_controller(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, ENTITIES, LISTING)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    await hear(hass, bridge, CONTACT, state("off", device_class="door"))

    lock, contact = ours(hass, "lock.access__portal"), ours(hass, "binary_sensor.access__portal_contacto")
    assert hass.states.get(lock).state == "locked"
    assert hass.states.get(contact).state == "off"
    assert hass.states.get(contact).attributes["device_class"] == "door"
    door = dr.async_get(hass).async_get(er.async_get(hass).async_get(lock).device_id)
    assert door.name == "Portal" and (DOMAIN, "access_door_door-1") in door.identifiers
    assert er.async_get(hass).async_get(contact).device_id == door.id
    assert hass.states.get(lock).attributes["friendly_name"] == "Portal Cerradura"

    # A change arrives at once.
    await hear(hass, bridge, CONTACT, state("on", device_class="door"))
    assert hass.states.get(contact).state == "on"

    # Its controller going offline makes every one of its entities unavailable, whatever was retained.
    await hear(hass, bridge, AVAILABILITY, {"state": "offline"})
    assert hass.states.get(lock).state == "unavailable"
    assert hass.states.get(contact).state == "unavailable"
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    assert hass.states.get(contact).state == "on"

    # A terminal its controller could not read is unavailable, never its last state.
    await hear(hass, bridge, LOCK, state("unavailable"))
    assert hass.states.get(lock).state == "unavailable"


async def test_a_held_lock_says_so(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("unlocked", held=True, held_until=None))
    attributes = hass.states.get(ours(hass, "lock.access__portal")).attributes
    assert attributes["held"] is True and attributes["held_until"] is None


async def test_without_a_listing_an_entity_is_named_by_its_id_under_its_controller(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    lock = ours(hass, "lock.access__portal")
    assert hass.states.get(lock).state == "locked"
    device = dr.async_get(hass).async_get(er.async_get(hass).async_get(lock).device_id)
    assert (DOMAIN, f"access_controller_{CTL}") in device.identifiers


async def test_it_takes_no_commands(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("lock", "unlock", {"entity_id": ours(hass, "lock.access__portal")}, blocking=True)
    assert hass.states.get(ours(hass, "lock.access__portal")).state == "locked"


async def test_its_entities_are_never_published_back_up(hass: HomeAssistant) -> None:
    # A bridge that publishes every lock and binary sensor still skips its own doors.
    _, bridge = await set_up(hass, domain_filter("lock"), domain_filter("binary_sensor"))
    bridge._setup_state_listener()
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    await hear(hass, bridge, LOCK, state("unlocked"))
    lock = ours(hass, "lock.access__portal")

    assert not bridge.should_expose(lock)
    assert not any(t.startswith(f"house/{HOUSE}/state/lock/") for t, _, _ in bridge._client.publishes)
    assert lock not in [c.entity_id for c in candidates(hass)]
    # Anyone else's lock is still published.
    hass.states.async_set("lock.puerta_servicio", "locked")
    await hass.async_block_till_done()
    assert bridge._client.published("lock.puerta_servicio")


async def test_an_entity_its_controller_stops_listing_goes(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, ENTITIES, LISTING)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    await hear(hass, bridge, CONTACT, state("off", device_class="door"))
    contact = ours(hass, "binary_sensor.access__portal_contacto")

    await hear(hass, bridge, ENTITIES, {"entities": LISTING["entities"][:1]})
    assert ours(hass, "binary_sensor.access__portal_contacto") is None
    assert hass.states.get(contact) is None
    assert hass.states.get(ours(hass, "lock.access__portal")).state == "locked"


async def test_a_state_for_an_entity_its_controller_does_not_list_is_dropped(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, ENTITIES, {"entities": LISTING["entities"][:1]})
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, CONTACT, state("on", device_class="door"))
    await hear(hass, bridge, LOCK, state("locked"))
    assert ours(hass, "binary_sensor.access__portal_contacto") is None
    assert hass.states.get(ours(hass, "lock.access__portal")).state == "locked"


async def test_a_bad_payload_is_dropped_and_the_rest_keeps_working(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    await hear(hass, bridge, AVAILABILITY, b"\xff not json")
    await hear(hass, bridge, LOCK, b"{")
    await hear(hass, bridge, ENTITIES, b"[]")
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    assert hass.states.get(ours(hass, "lock.access__portal")).state == "locked"


async def test_it_subscribes_to_the_doors_and_a_refusal_is_quiet(hass: HomeAssistant) -> None:
    _, bridge = await set_up(hass)
    subscribed: list[str] = []

    class Client:
        async def subscribe(self, topic, qos=0):
            subscribed.append(topic)
            return [128] if topic.startswith("access/") else [qos]

    await bridge._subscribe_topics(Client())
    assert [t for t in subscribed if t.startswith("access/")] == list(ACCESS_TOPICS)
    assert not any("access/" in str(e) for e in bridge.get_status().get("events", []))


async def test_unloading_removes_the_platforms(hass: HomeAssistant) -> None:
    entry, bridge = await set_up(hass)
    await hear(hass, bridge, AVAILABILITY, {"state": "online"})
    await hear(hass, bridge, LOCK, state("locked"))
    with patch.object(TurziMqttBridge, "async_stop", AsyncMock()):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ours(hass, "lock.access__portal")).state == "unavailable"
