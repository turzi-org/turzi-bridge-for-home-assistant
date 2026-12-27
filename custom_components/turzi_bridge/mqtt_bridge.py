"""MQTT Bridge for the turzi Bridge integration.

This module implements the MQTT transport binding of the Turzi Protocol.
It manages the connection to an external MQTT broker and handles:
- Publishing HA entity state changes to the app
- Receiving commands from the app and calling HA services
- Heartbeat ping/pong
- Full state reload (app-initiated or input_boolean triggered)
- Cleanup of MQTT retained messages when entities are excluded
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import math
import ssl
from datetime import datetime, timezone
from typing import Any

import aiomqtt
from aiomqtt.exceptions import MqttConnectError

from homeassistant.core import (
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    SupportsResponse,
    callback,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration

from .tls import async_stack_context
from .exposure import PublishScope
from .access import ACCESS_PREFIX, ACCESS_TOPICS, TurziAccess
from .scope import blocked_of, is_own_entity, scope_of

from .event_mapping import turzi_event
from .const import (
    CONF_TLS_SERVER_NAME,
    ALARM_MODE_MAP,
    CLOCK_SKEW_TOLERANCE_SECONDS,
    CONF_BROKER,
    CONF_HOUSE_ID,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USE_TLS,
    CONF_USERNAME,
    DEFAULT_TTL_CEILING_SECONDS,
    DOMAIN,
    DOMAIN_ATTRIBUTES,
    HA_TO_PROTOCOL_KEY,
    PROTOCOL_VERSION,
    SIGNAL_CONFIG_UPDATED,
)

_LOGGER = logging.getLogger(__name__)

# Storage for the retained-topic ledger (see `_published_entities`).
_PUBLISHED_STORE_VERSION = 1
# Publishing hundreds of states on connect must not mean hundreds of disk
# writes, so saves are debounced by this many seconds.
_PUBLISHED_SAVE_DELAY = 10

# Reconnection backoff parameters
_RECONNECT_MIN_DELAY = 5
_RECONNECT_MAX_DELAY = 60
_RECONNECT_BACKOFF_FACTOR = 2
# A refused login or an unreachable broker asks the platform for this bridge's
# connection again no more often than this.
_CONNECTION_REFRESH_INTERVAL = 300


def _login_refused(err: Exception) -> bool:
    """The broker turned this bridge's login away: MQTT 3.1.1's 4 and 5, which paho reports as MQTT 5's 134 and 135."""
    if not isinstance(err, MqttConnectError):
        return False
    rc = getattr(err, "rc", None)
    return getattr(rc, "value", rc) in (4, 5, 134, 135)


def _unreachable(err: Exception) -> bool:
    """Nobody took the connection: refused, timed out, or no route to the broker.

    aiomqtt reports a failed socket as a bare MqttError with the OSError's text,
    while a broker that answered gives a CONNACK code (MqttConnectError) and a
    refused operation a code of its own (MqttCodeError).
    """
    return type(err) is aiomqtt.MqttError


def _suback_refused(codes: Any) -> bool:
    """True when the broker refused a subscription (SUBACK return code 0x80).

    A refusal is otherwise invisible: MQTT 3.1.1 §3.9 has the broker answer a
    denied subscription with a normal SUBACK — no error, no disconnect — so
    discarding the return value turns a wrong ACL into a bridge that reports
    itself online and drops every message on that topic in silence.

    Only 0x80 counts. A broker configured with `max_qos 1` legally answers a
    qos=2 subscribe with granted QoS 1; comparing against the requested QoS
    would brick every deployment behind a QoS-capped broker.
    """
    if not isinstance(codes, (list, tuple)):
        # The manifest pins only `aiomqtt>=2.0.0`, and the return shape was read
        # off 2.5.1. If an older build hands back something else, there is
        # nothing to judge — treat it as granted rather than refusing every
        # subscription and reconnecting forever.
        return False
    for code in codes:
        # aiomqtt types this as `tuple[int, ...] | list[ReasonCode]`, and paho's
        # ReasonCode defines no __int__ — so int() must not be reached for the
        # ReasonCode case.
        is_failure = getattr(code, "is_failure", None)
        if is_failure is None:
            if int(code) >= 0x80:
                return True
        elif is_failure:
            return True
    return False


class TurziMqttBridge:
    """Manages the MQTT connection and message routing between HA and Turzi app."""

    def __init__(
        self,
        hass: HomeAssistant,
        broker: str,
        port: int,
        username: str | None,
        password: str | None,
        house_id: str,
        use_tls: bool,
        entry_id: str,
        scope: PublishScope,
        never_expose: list[str] | None = None,
        tls_server_name: str | None = None,
    ) -> None:
        """Initialize the MQTT bridge."""
        self.hass = hass
        self._broker = broker
        self._port = port
        # A broker behind a Turzi Stack: `broker` is the Stack's address in the
        # building and this is the name its certificate is for (tls.py).
        self._tls_server_name = tls_server_name or None
        self._by_name = False   # the address did not answer: the name, through DNS, is being tried
        self._username = username or None
        self._password = password or None
        self._house_id = house_id
        self._use_tls = use_tls
        self._entry_id = entry_id
        # The filters, compiled (exposure.py).
        self._scope: PublishScope = scope
        # The exclusions: never published, in any mode; they win over everything.
        self._never_expose: set[str] = set(never_expose or [])
        # «Turzi Access» (access.py): what this bridge reads under `access/` on the building's broker.
        self.access: TurziAccess | None = None

        # Internal state
        self._client: aiomqtt.Client | None = None
        self._connection_task: asyncio.Task | None = None
        self._unsub_state_listener: callback | None = None
        self._unsub_reload_listener: callback | None = None
        self._unsub_registry_listener: callback | None = None
        self._unsub_stop_listener: callback | None = None
        # Said in every "online": what replaces a bridge reads it to know the new one connected.
        self._bridge_version: str | None = None
        self._stopping = False
        # Built once, off the event loop, and reused for every reconnect
        # (see `_connection_loop`).
        self._tls_context: ssl.SSLContext | None = None

        # Entity_ids believed to hold a RETAINED payload on the broker right
        # now. Persisted (see `_store`), because it is the only record of what
        # has to be cleaned up and the broker keeps retained messages across
        # our restarts — an in-memory set starts empty every HA run and turns
        # every entity un-exposed while we were down into a permanent ghost.
        self._published_entities: set[str] = set()
        self._store: Store[list[str]] = Store(
            hass, _PUBLISHED_STORE_VERSION, f"{DOMAIN}.{entry_id}.published"
        )

        # Protocol v1.1 — command dedupe: command_id -> monotonic receipt time.
        # Retention must be >= the TTL ceiling (PROTOCOL v1.1 §2) or a late
        # duplicate could pass both dedupe and expiry and actuate twice.
        self._seen_command_ids: dict[str, float] = {}
        # Protocol v1.1 — origin attribution: HA context.id -> command_id for
        # service calls made by this bridge, so resulting state changes are
        # tagged origin.type="turzi" with exact command correlation (§4).
        self._command_contexts: dict[str, str] = {}

        # Remote exposure config (cloud mode): set by __init__ when the entry
        # supports it. Callback receives the parsed config/exposure payload;
        # config_revision is reported in the retained availability payload.
        self.exposure_callback = None
        # Called when the platform unlinks this bridge (config/unlink):
        # instant feedback instead of waiting for the next 401.
        self.unlink_callback = None
        # Called when the building's broker refuses this bridge's login, or
        # nobody answers where it was told to connect (cloud mode): the platform
        # derives the login from the building connector, and a Stack moves its
        # broker to TLS once it has a certificate, so the bridge asks for its
        # connection again instead of retrying a stale one for ever.
        self.connection_refused_callback = None
        self._connection_asked_at: float | None = None
        self.config_revision: int | None = None

        # Status tracking (exposed via turzi/status WebSocket)
        self._connection_status: str = "connecting"
        self._reconnect_count: int = 0
        self._last_connect_time: datetime | None = None
        self._last_disconnect_time: datetime | None = None
        self._event_log: collections.deque = collections.deque(maxlen=50)

    @classmethod
    def from_config_entry(cls, hass: HomeAssistant, entry) -> TurziMqttBridge:
        """Create a TurziMqttBridge from a config entry."""
        return cls(
            hass=hass,
            broker=entry.data[CONF_BROKER],
            port=entry.data[CONF_PORT],
            username=entry.data.get(CONF_USERNAME),
            password=entry.data.get(CONF_PASSWORD),
            house_id=entry.data[CONF_HOUSE_ID],
            use_tls=entry.data.get(CONF_USE_TLS, False),
            entry_id=entry.entry_id,
            scope=scope_of(entry),
            never_expose=sorted(blocked_of(entry)),
            tls_server_name=entry.data.get(CONF_TLS_SERVER_NAME),
        )

    # -------------------------------------------------------------------------
    # Entity exposure
    # -------------------------------------------------------------------------

    def should_expose(self, entity_id: str, state: State | None = None) -> bool:
        """Effective exposure: any filter matches (exposure.PublishScope), and
        the privacy blocklist wins over everything.

        A device class lives in the entity's state, so it is read only when a
        class filter needs it: from `state` when the caller has it, else from
        the state machine. An entity with no state yet is not matched by class;
        its first state_changed publishes it.
        """
        if entity_id in self._never_expose:
            return False
        # Never this integration's own «Turzi Access» entities: they are Turzi's doors, and
        # publishing them would bring each door back into Turzi as a Home Assistant entity.
        if is_own_entity(self.hass, entity_id):
            return False
        device_class = None
        if self._scope.needs_device_class(entity_id):
            current = state if state is not None else self.hass.states.get(entity_id)
            if current is not None:
                device_class = current.attributes.get("device_class")
        return self._scope.includes(entity_id, device_class)

    def get_status(self) -> dict:
        """Return a status snapshot for the panel Status tab."""
        return {
            "status": self._connection_status,
            "broker": self._broker,
            "tls_server_name": self._tls_server_name,
            "port": self._port,
            "house_id": self._house_id,
            "use_tls": self._use_tls,
            "reconnect_count": self._reconnect_count,
            "last_connect_time": self._last_connect_time.isoformat() if self._last_connect_time else None,
            "last_disconnect_time": self._last_disconnect_time.isoformat() if self._last_disconnect_time else None,
            "published_count": len(self._published_entities),
            "event_log": list(self._event_log),
        }

    def _log_event(self, level: str, message: str) -> None:
        """Append an event to the ring-buffer log and notify the panel."""
        self._event_log.append({
            "time": datetime.now(tz=timezone.utc).isoformat(),
            "level": level,
            "message": message,
        })
        from homeassistant.helpers.dispatcher import async_dispatcher_send
        async_dispatcher_send(self.hass, SIGNAL_CONFIG_UPDATED)

    def update_config(
        self,
        scope: PublishScope,
        never_expose: list[str] | None = None,
    ) -> None:
        """Apply updated config and sync MQTT state accordingly.

        Entities leaving the effective exposed set (including newly
        privacy-blocked ones) get their retained state cleaned up.

        When there is no connection the cleanup is not lost, only deferred:
        those entities stay in `_published_entities`, which is persisted, so
        `_reconcile_retained_state` clears them on the next connect — even if
        that is after a restart.
        """
        old_exposed = set(self._published_entities)

        self._scope = scope
        self._never_expose = set(never_expose or [])

        new_exposed: set[str] = {
            s.entity_id
            for s in self.hass.states.async_all()
            if self.should_expose(s.entity_id, s)
        }

        to_add = new_exposed - old_exposed
        to_remove = old_exposed - new_exposed

        if self._client is not None:
            for entity_id in to_add:
                state = self.hass.states.get(entity_id)
                if state:
                    self.hass.async_create_task(
                        self._publish_state(self._client, state),
                        f"turzi_publish_new_{entity_id}",
                    )
            for entity_id in to_remove:
                self.hass.async_create_task(
                    self._remove_entity_from_mqtt(self._client, entity_id),
                    f"turzi_remove_{entity_id}",
                )

    # -------------------------------------------------------------------------
    # Attribute extraction
    # -------------------------------------------------------------------------

    @staticmethod
    def _extract_attributes(domain: str, state: State) -> dict[str, Any] | None:
        """Extract domain-specific attributes from a state object.

        Uses the DOMAIN_ATTRIBUTES mapping from the Turzi Protocol spec.
        HA attribute names are renamed to protocol names via HA_TO_PROTOCOL_KEY.
        Every domain also carries HA's `supported_features` bitmask when the
        entity has one (Turzi Protocol v1.1 §4, capability attributes): it is
        what says which services the entity accepts. A garage cover publishes
        `current_position` and still refuses `set_cover_position`; without the
        bitmask a remote UI offered a slider that could only fail.
        Returns None if no attributes are defined or all values are null.
        """
        attributes: dict[str, Any] = {}
        for ha_key in DOMAIN_ATTRIBUTES.get(domain, []):
            value = state.attributes.get(ha_key)
            if value is not None:
                protocol_key = HA_TO_PROTOCOL_KEY.get(domain, {}).get(ha_key, ha_key)
                attributes[protocol_key] = value

        features = state.attributes.get("supported_features")
        if isinstance(features, int) and not isinstance(features, bool):
            attributes["supported_features"] = features

        return attributes if attributes else None

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    async def async_start(self) -> None:
        """Start the MQTT bridge."""
        self._stopping = False
        # Before anything can publish: recover what we left retained on the
        # broker last run, so the first connect can tell "still exposed" from
        # "left behind" (see `_reconcile_retained_state`).
        await self._async_load_published()
        await self._async_read_version()
        self._setup_stop_listener()
        self._setup_state_listener()
        self._setup_reload_listener()
        self._setup_registry_listener()
        self._connection_task = self.hass.async_create_task(
            self._connection_loop(), "turzi_mqtt_connection_loop"
        )

    async def _async_read_version(self) -> None:
        """Which bridge this is, as its manifest says."""
        integration = await async_get_integration(self.hass, DOMAIN)
        self._bridge_version = str(integration.version) if integration.version else None

    def _setup_stop_listener(self) -> None:
        """Say so on the broker when Home Assistant stops.

        Home Assistant stopping does not unload its integrations: it cancels
        their tasks. This bridge's connection then closes cleanly, so the broker
        does not send the last will either, and "online" stayed there all
        through a restart, and for ever if Home Assistant did not come back
        (measured 2026-10-13: 18 s away in a restart, never shown as away).
        """
        async def _on_stop(_event: Event) -> None:
            self._unsub_stop_listener = None        # it fires once, and removes itself
            await self._async_say_leaving()

        self._unsub_stop_listener = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)

    async def _async_say_leaving(self) -> None:
        """Overwrite the retained availability with a deliberate goodbye (PROTOCOL v1.1 §1).

        Clients then see a shutdown at once instead of a bridge that looks
        connected, or of waiting on the broker's keepalive.
        """
        if self._client is None:
            return
        try:
            await self._client.publish(
                f"house/{self._house_id}/availability",
                payload=json.dumps({"state": "offline", "reason": "shutdown"}),
                qos=1,
                retain=True,
            )
        except aiomqtt.MqttError:
            _LOGGER.debug("Could not publish graceful offline availability")

    async def async_stop(self) -> None:
        """Stop the MQTT bridge and clean up all resources."""
        self._stopping = True

        await self._async_say_leaving()

        # Unsubscribe from HA events
        if self._unsub_stop_listener:
            self._unsub_stop_listener()
            self._unsub_stop_listener = None

        if self._unsub_state_listener:
            self._unsub_state_listener()
            self._unsub_state_listener = None

        if self._unsub_reload_listener:
            self._unsub_reload_listener()
            self._unsub_reload_listener = None

        if self._unsub_registry_listener:
            self._unsub_registry_listener()
            self._unsub_registry_listener = None

        # Cancel the connection task
        if self._connection_task and not self._connection_task.done():
            self._connection_task.cancel()
            try:
                await self._connection_task
            except asyncio.CancelledError:
                pass
            self._connection_task = None

        # Flush the ledger now rather than leaving up to _PUBLISHED_SAVE_DELAY
        # seconds of it unwritten. HA's own final-write event covers a full
        # shutdown, but a reload or a config-entry unload is not one, and the
        # next run's reconcile is only as good as what got written.
        try:
            await self._store.async_save(sorted(self._published_entities))
        except Exception:  # noqa: BLE001 — never block unload on a disk error
            _LOGGER.warning(
                "Could not persist the retained-topic ledger for house '%s'",
                self._house_id,
            )

        _LOGGER.info("Turzi MQTT bridge stopped for house '%s'", self._house_id)

    # -------------------------------------------------------------------------
    # Entity registry listener (live label sync)
    # -------------------------------------------------------------------------

    def _setup_registry_listener(self) -> None:
        """Watch entity registry for auto-add (new entities) and removal cleanup."""

        @callback
        def _on_registry_updated(event: Event) -> None:
            action = event.data.get("action")
            entity_id = event.data.get("entity_id")
            if not entity_id:
                return

            if action == "create":
                # A filter that matches exposes a new entity by itself (unless
                # it is held to the snapshot, which should_expose knows); just
                # publish the initial state immediately.
                if not self.should_expose(entity_id):
                    return
                reg = er.async_get(self.hass)
                reg_entry = reg.async_get(entity_id)
                if reg_entry is None or reg_entry.disabled_by:
                    return
                _LOGGER.debug("Publishing newly created entity %s", entity_id)
                state = self.hass.states.get(entity_id)
                if state and self._client is not None:
                    self.hass.async_create_task(
                        self._publish_state(self._client, state),
                        f"turzi_publish_new_{entity_id}",
                    )

            elif action == "remove":
                if entity_id in self._published_entities and self._client is not None:
                    self.hass.async_create_task(
                        self._remove_entity_from_mqtt(self._client, entity_id),
                        f"turzi_remove_{entity_id}",
                    )

            elif action == "update":
                # A rename and a disable both arrive as "update", and both make
                # the entity vanish from the state machine under its old id —
                # which _on_state_changed returns out of, because new_state is
                # None. Nothing else revisits it while we stay connected, so the
                # old slug keeps a retained payload the app shows as a live,
                # commandable device. PROTOCOL.md (Entity Cleanup) covers this
                # case: the entity did leave the exposed set, under its old
                # identifier. The renamed entity needs no republish here — it
                # enters the state machine under the new id and takes the normal
                # state_changed path.
                old_entity_id = event.data.get("old_entity_id")
                if old_entity_id:
                    # `old_entity_id` rather than probing hass.states: listener
                    # ordering against the entity platform is not guaranteed, so
                    # the old state may still be there when this runs.
                    if (
                        old_entity_id in self._published_entities
                        and self._client is not None
                    ):
                        self.hass.async_create_task(
                            self._remove_entity_from_mqtt(self._client, old_entity_id),
                            f"turzi_remove_{old_entity_id}",
                        )
                elif entity_id in self._published_entities and self._client is not None:
                    # A disable keeps the id, so the registry is the only place
                    # that says so — and it is already written when this fires.
                    reg_entry = er.async_get(self.hass).async_get(entity_id)
                    if reg_entry is not None and reg_entry.disabled_by:
                        self.hass.async_create_task(
                            self._remove_entity_from_mqtt(self._client, entity_id),
                            f"turzi_remove_{entity_id}",
                        )

        self._unsub_registry_listener = self.hass.bus.async_listen(
            er.EVENT_ENTITY_REGISTRY_UPDATED, _on_registry_updated
        )


    # -------------------------------------------------------------------------
    # MQTT connection loop with auto-reconnect
    # -------------------------------------------------------------------------

    async def _connection_loop(self) -> None:
        """Maintain the MQTT connection with exponential backoff reconnect."""
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        reconnect_delay = _RECONNECT_MIN_DELAY
        self._connection_status = "connecting"
        self._log_event("info", f"Connecting to {self._broker}:{self._port}…")

        while not self._stopping:
            try:
                # `tls_context`, NO `tls_params`: en aiomqtt son dos argumentos
                # distintos. `tls_params` espera un `aiomqtt.TLSParameters`
                # (rutas a certificados); un `ssl.SSLContext` va en
                # `tls_context`. Pasarlo por el lugar equivocado hacía que
                # aiomqtt buscara `.ca_certs` sobre el contexto y reventara con
                # AttributeError antes de mandar un solo paquete.
                #
                # No se notó nunca porque esta rama sólo corre con TLS, y hasta
                # ahora el único broker era el de la LAN en 1883 sin TLS: con
                # `_use_tls` en false esto era None y el camino estaba muerto.
                # Contra el primer broker con TLS falla en el acto, y en bucle.
                #
                # Built once, in the executor: create_default_context() with no
                # cafile ends up in load_default_certs(), and OpenSSL reads and
                # parses the whole system CA bundle right there — blocking disk
                # I/O, and this coroutine runs on the HA event loop. Inside the
                # retry loop it also paid for that on every single reconnect
                # attempt. Reusing one context across connections is the normal
                # pattern; the only cost is that a CA-store change on disk is
                # picked up on the next reload rather than the next reconnect.
                # Kept inside the try so a broken CA store still logs and backs
                # off instead of killing the task.
                if self._use_tls and self._tls_context is None:
                    self._tls_context = await self.hass.async_add_executor_job(
                        ssl.create_default_context
                    )
                tls_context = self._tls_context
                # Behind a Turzi Stack: its address, with a certificate that must be
                # valid for its name. No DNS is asked, so this works with the internet
                # down and on networks whose DNS refuses names that point inside.
                # When the address stops answering, the name through DNS is tried,
                # which is how a Stack whose address changed is found again.
                hostname = self._broker
                if self._use_tls and self._tls_server_name:
                    if self._by_name:
                        hostname = self._tls_server_name
                    else:
                        tls_context = await async_stack_context(self.hass, self._tls_server_name)

                async with aiomqtt.Client(
                    hostname=hostname,
                    port=self._port,
                    username=self._username,
                    password=self._password,
                    tls_context=tls_context,
                    keepalive=60,
                    will=aiomqtt.Will(
                        topic=f"house/{self._house_id}/availability",
                        payload=json.dumps(
                            {"state": "offline", "reason": "connection_lost"}
                        ),
                        qos=1,
                        retain=True,
                    ),
                ) as client:
                    self._client = client
                    self._connection_status = "connected"
                    self._last_connect_time = datetime.now(tz=timezone.utc)
                    reconnect_delay = _RECONNECT_MIN_DELAY
                    self._log_event("success", f"Connected to {self._broker}:{self._port}")
                    async_dispatcher_send(self.hass, SIGNAL_CONFIG_UPDATED)
                    _LOGGER.info(
                        "Connected to MQTT broker %s:%s for house '%s'",
                        self._broker, self._port, self._house_id,
                    )

                    try:
                        await self._subscribe_topics(client)
                        await self._publish_availability(client, "online")
                        # Clear first, then publish: the broker never holds both
                        # the stale payload and the fresh one.
                        await self._reconcile_retained_state(client)
                        await self._publish_all_current_states(client)

                        async for message in client.messages:
                            await self._handle_message(message)
                    except (aiomqtt.MqttError, asyncio.CancelledError):
                        # Both of these already announce offline correctly: the
                        # broker publishes the Will when the link dies, and
                        # async_stop publishes the shutdown payload before it
                        # cancels us. Saying it again here would only race them.
                        # (CancelledError is a BaseException and would not reach
                        # the handler below anyway; it is named so the next edit
                        # does not have to rediscover that.)
                        raise
                    except Exception:  # noqa: BLE001 — re-raised below
                        # Any other error unwinds through aiomqtt's __aexit__,
                        # which sends a clean DISCONNECT even while an exception
                        # is in flight — and MQTT 3.1.1 §3.14.4 makes the broker
                        # DISCARD the Will on a clean DISCONNECT. So nobody
                        # announces this: the retained availability stays
                        # "online" for the whole backoff window while the bridge
                        # answers nothing, and clients keep treating stale state
                        # as verified instead of showing the house unreachable.
                        await self._publish_availability(
                            client, "offline", reason="internal_error"
                        )
                        raise

            except aiomqtt.MqttError as err:
                self._client = None
                if self._stopping:
                    break
                refused = _login_refused(err)
                unreachable = self._connection_status != "connected" and _unreachable(err)
                if (refused or unreachable) and self.connection_refused_callback is not None:
                    now = self.hass.loop.time()
                    if self._connection_asked_at is None or now - self._connection_asked_at >= _CONNECTION_REFRESH_INTERVAL:
                        self._connection_asked_at = now
                        self._log_event(
                            "warning",
                            "The broker refused this bridge's login. Asking Turzi for the current one…"
                            if refused
                            else "Nobody answered at the broker. Asking Turzi where it is now…",
                        )
                        self.hass.async_create_task(self.connection_refused_callback(), "turzi_refresh_connection")
                if self._tls_server_name and self._connection_status != "connected":
                    # It never connected this time: the other way next (the address, or the name).
                    self._by_name = not self._by_name
                self._last_disconnect_time = datetime.now(tz=timezone.utc)
                self._reconnect_count += 1
                self._connection_status = "reconnecting"
                self._log_event(
                    "warning",
                    f"Connection lost: {err}. Reconnecting in {reconnect_delay}s (attempt {self._reconnect_count})…",
                )
                async_dispatcher_send(self.hass, SIGNAL_CONFIG_UPDATED)
                _LOGGER.warning(
                    "MQTT connection lost for house '%s': %s. Reconnecting in %ds…",
                    self._house_id, err, reconnect_delay,
                )
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * _RECONNECT_BACKOFF_FACTOR, _RECONNECT_MAX_DELAY)

            except asyncio.CancelledError:
                self._client = None
                break

            except Exception:  # noqa: BLE001
                self._client = None
                if self._stopping:
                    break
                self._last_disconnect_time = datetime.now(tz=timezone.utc)
                self._reconnect_count += 1
                self._connection_status = "reconnecting"
                self._log_event(
                    "error",
                    f"Unexpected error. Reconnecting in {reconnect_delay}s (attempt {self._reconnect_count})…",
                )
                async_dispatcher_send(self.hass, SIGNAL_CONFIG_UPDATED)
                _LOGGER.exception(
                    "Unexpected error in MQTT connection loop for house '%s'. Reconnecting in %ds…",
                    self._house_id, reconnect_delay,
                )
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * _RECONNECT_BACKOFF_FACTOR, _RECONNECT_MAX_DELAY)

        self._connection_status = "disconnected"
        self._log_event("info", "Bridge stopped")

    async def _subscribe_topics(self, client: aiomqtt.Client) -> None:
        """Subscribe to all incoming MQTT topics."""
        # Commands from app: house/{id}/command/#
        command_topic = f"house/{self._house_id}/command/#"
        if _suback_refused(await client.subscribe(command_topic, qos=2)):
            # Fatal on purpose, and raised as MqttError so the connection loop's
            # existing backoff picks it up. It fires one line BEFORE the "online"
            # announcement below, which is what keeps a bridge that cannot hear
            # commands from advertising itself as healthy — do not reorder those.
            # The house going visibly offline costs the resident state
            # visibility, but the alternative is a door that acks and never
            # opens. The topic is named so the ACL can be fixed from the log.
            raise aiomqtt.MqttError(
                f"Broker refused the subscription to '{command_topic}' for house "
                f"'{self._house_id}' — check the ACL on this credential"
            )
        _LOGGER.debug("Subscribed to %s", command_topic)

        # Heartbeat ping: house/{id}/app/command/heartbeat
        heartbeat_topic = f"house/{self._house_id}/app/command/heartbeat"
        await self._subscribe_optional(client, heartbeat_topic, 0)

        # App reload request: house/{id}/app/command/reload
        reload_topic = f"house/{self._house_id}/app/command/reload"
        await self._subscribe_optional(client, reload_topic, 1)

        # «Turzi Access» (access.py): the access controllers' doors on the building's broker.
        # Quiet when refused: a bridge on a broker with no access controller is not granted them.
        if self.access is not None:
            for topic in ACCESS_TOPICS:
                if _suback_refused(await client.subscribe(topic, qos=1)):
                    _LOGGER.debug("Broker refused '%s': no access controller here to read", topic)

        # Remote exposure config (retained; cloud mode only)
        if self.exposure_callback is not None:
            config_topic = f"house/{self._house_id}/config/exposure"
            await self._subscribe_optional(client, config_topic, 1)

        # Unlink notice (not retained; cloud mode only): the platform says
        # goodbye BEFORE revoking credentials, so the UI reacts instantly.
        if self.unlink_callback is not None:
            unlink_topic = f"house/{self._house_id}/config/unlink"
            await self._subscribe_optional(client, unlink_topic, 1)

    async def _subscribe_optional(
        self, client: aiomqtt.Client, topic: str, qos: int
    ) -> None:
        """Subscribe to a topic whose refusal degrades the bridge without killing it.

        Unlike the command topic, losing these leaves a bridge that is still
        worth having: state keeps flowing. They are reported loudly instead —
        the panel Status tab is where an installer would otherwise have no
        indication at all that, say, reload requests are being dropped.
        """
        if _suback_refused(await client.subscribe(topic, qos=qos)):
            _LOGGER.error(
                "Broker refused the subscription to '%s' for house '%s' — "
                "messages on that topic will be dropped",
                topic,
                self._house_id,
            )
            self._log_event("error", f"Broker refused subscription: {topic}")
            return
        _LOGGER.debug("Subscribed to %s", topic)

    # -------------------------------------------------------------------------
    # Retained-topic ledger
    # -------------------------------------------------------------------------

    async def _async_load_published(self) -> None:
        """Restore the set of entities believed retained on the broker."""
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 — a corrupt ledger must not block startup
            _LOGGER.warning(
                "Could not read the retained-topic ledger for house '%s'; "
                "starting empty. Stale retained state may survive until the "
                "affected entities are exposed and un-exposed again.",
                self._house_id,
            )
            return
        if stored:
            self._published_entities = set(stored)

    @callback
    def _save_published(self) -> None:
        """Persist the ledger, debounced."""
        self._store.async_delay_save(
            lambda: sorted(self._published_entities), _PUBLISHED_SAVE_DELAY
        )

    async def _reconcile_retained_state(self, client: aiomqtt.Client) -> None:
        """Clear retained topics for anything no longer exposed.

        This is what makes the privacy floor hold across an outage. Exposure
        can narrow — an exposure revision from the platform, an options edit,
        an entity added to `never_expose`, an entity deleted from HA — at
        moments when there is no connection to act on it, and it can narrow
        while HA is not running at all. In both cases the entity keeps its
        retained payload on `house/{id}/state/...` and the app keeps showing a
        device that is meant to be gone, forever: nothing else ever revisits
        it, because `_publish_all_current_states` only publishes what IS
        exposed and never clears what stopped being.

        Running on every connect covers all of those with one rule, and also
        retries removals that previously failed mid-publish — a failed
        `_remove_entity_from_mqtt` deliberately leaves the entity in the
        ledger, so it simply comes back around here.

        Measured against the state machine, not the ledger's own idea of
        exposure, so an entity that has disappeared from HA entirely (renamed,
        deleted, integration removed) is cleaned up too. Erring toward
        clearing is the safe direction: a live entity wrongly cleared is
        republished by its next state change, while one wrongly left behind is
        a device the resident cannot see, cannot control, and cannot remove.
        """
        live = {
            state.entity_id
            for state in self.hass.states.async_all()
            if self.should_expose(state.entity_id, state)
        }
        stale = self._published_entities - live
        if not stale:
            return

        _LOGGER.info(
            "Clearing %d retained topic(s) for house '%s' left by entities that "
            "are no longer exposed: %s",
            len(stale),
            self._house_id,
            ", ".join(sorted(stale)),
        )
        for entity_id in sorted(stale):
            await self._remove_entity_from_mqtt(client, entity_id)

    async def _publish_all_current_states(self, client: aiomqtt.Client) -> None:
        """Publish the current state of all exposed entities.

        Called on initial connect and on reload requests.
        """
        count = 0
        states = self.hass.states.async_all()
        for state in states:
            if self.should_expose(state.entity_id, state):
                await self._publish_state(client, state)
                count += 1
        _LOGGER.info(
            "Published %d entity states for house '%s'",
            count,
            self._house_id,
        )

    # -------------------------------------------------------------------------
    # State publishing (HA → App)
    # -------------------------------------------------------------------------

    def _setup_state_listener(self) -> None:
        """Set up the HA state change listener."""

        @callback
        def _on_state_changed(event: Event[EventStateChangedData]) -> None:
            """Handle a state change event."""
            new_state = event.data.get("new_state")
            if new_state is None:
                return

            entity_id = event.data["entity_id"]
            if not self.should_expose(entity_id, new_state):
                # Exposure can narrow from inside a state: a binary sensor
                # whose device class changed (an installer's "Show as" edit)
                # leaves the included classes with nothing else revisiting it,
                # and its retained payload would outlive it until the next
                # connect's reconcile.
                if entity_id in self._published_entities and self._client is not None:
                    self.hass.async_create_task(
                        self._remove_entity_from_mqtt(self._client, entity_id),
                        f"turzi_remove_{entity_id}",
                    )
                return

            old_state = event.data.get("old_state")

            if self._client is not None:
                self.hass.async_create_task(
                    self._publish_state(self._client, new_state, old_state=old_state),
                    f"turzi_publish_{entity_id}",
                )

        # Listen to ALL state changes (filtered in the callback)
        self._unsub_state_listener = self.hass.bus.async_listen(
            "state_changed", _on_state_changed
        )

    async def _publish_state(
        self, client: aiomqtt.Client, state: State, old_state: State | None = None
    ) -> None:
        """Publish an entity state update to MQTT."""
        entity_id = state.entity_id
        domain = entity_id.split(".")[0]
        entity_slug = entity_id.split(".", 1)[1]

        topic = f"house/{self._house_id}/state/{domain}/{entity_slug}"

        # Build the Turzi Protocol state payload
        payload: dict[str, Any] = {
            "state": state.state,
            "last_changed": state.last_changed.isoformat(),
            "timestamp": math.floor(datetime.now(tz=timezone.utc).timestamp()),
            "origin": self._build_origin(state),
        }

        # Extract domain-specific attributes
        attributes = self._extract_attributes(domain, state)

        # An event entity only as a Turzi event, and with nothing else: never
        # the vendor's words or who was at the door (event_mapping, D56).
        if domain == "event":
            attributes = turzi_event(dict(state.attributes))
            if attributes is None:
                return

        # Climate fallback: target_temperature can be absent from new_state during
        # HVAC mode transitions (e.g. heat → cool). Mirror the original Node-RED logic:
        # 1. try old_state.temperature (HA attr name)
        # 2. try new_state.prev_target_temp
        # Always written to payload as 'target_temperature' (Turzi Protocol name).
        if domain == "climate" and (attributes or {}).get("target_temperature") is None:
            fallback: Any = None
            if old_state is not None:
                fallback = old_state.attributes.get("temperature")
            if fallback is None:
                fallback = state.attributes.get("prev_target_temp")
            if fallback is not None:
                if attributes is None:
                    attributes = {}
                attributes["target_temperature"] = fallback

        if attributes:
            payload["attributes"] = attributes

        try:
            # `default=str` porque un atributo de HA no siempre es serializable:
            # `automation.last_triggered` llega como `datetime`, y hay dominios
            # que traen Enum o tuplas. Sin esto `json.dumps` tira `TypeError`,
            # que NO es MqttError, así que se escapaba de este try, subía hasta
            # el handler genérico del bucle de conexión y dejaba la casa en
            # reconexión perpetua. Un objeto raro en un atributo no puede tirar
            # abajo el puente entero.
            body = json.dumps(payload, default=str)
        except (TypeError, ValueError) as err:
            # Ni siquiera con `default=str` — referencia circular, por ejemplo.
            # Se saltea ESTA entidad y se sigue: perder un estado es mucho menos
            # grave que perder la conexión.
            _LOGGER.warning(
                "Skipping %s: its state could not be serialized (%s)", entity_id, err
            )
            return

        try:
            await client.publish(topic, payload=body, qos=1, retain=True)
            if entity_id not in self._published_entities:
                self._published_entities.add(entity_id)
                self._save_published()
        except aiomqtt.MqttError:
            _LOGGER.warning("Failed to publish state for %s", entity_id)

    async def _remove_entity_from_mqtt(
        self, client: aiomqtt.Client, entity_id: str
    ) -> None:
        """Remove an entity's retained message from MQTT.

        Publishing an empty payload with retain=True clears the retained message.
        """
        domain = entity_id.split(".")[0]
        entity_slug = entity_id.split(".", 1)[1]
        topic = f"house/{self._house_id}/state/{domain}/{entity_slug}"

        try:
            await client.publish(
                topic,
                payload="",
                qos=1,
                retain=True,
            )
            self._published_entities.discard(entity_id)
            self._save_published()
            _LOGGER.debug("Removed MQTT retained message for %s", entity_id)
        except aiomqtt.MqttError:
            # Deliberately NOT discarded: the retained payload is still on the
            # broker, so the entity has to stay in the ledger for the next
            # connect's reconcile pass to retry it.
            _LOGGER.warning("Failed to remove MQTT message for %s", entity_id)

    # -------------------------------------------------------------------------
    # Command handling (App → HA)
    # -------------------------------------------------------------------------

    async def _handle_message(self, message: aiomqtt.Message) -> None:
        """Route an incoming MQTT message to the appropriate handler."""
        topic = str(message.topic)

        # «Turzi Access»: a door's state, its controller's availability or entity list
        if topic.startswith(ACCESS_PREFIX):
            if self.access is not None:
                self.access.handle(topic, message.payload)
            return

        # Heartbeat ping
        if topic == f"house/{self._house_id}/app/command/heartbeat":
            await self._handle_heartbeat()
            return

        # App-initiated reload request
        if topic == f"house/{self._house_id}/app/command/reload":
            await self._handle_reload_request()
            return

        # Platform unlink notice (PROTOCOL.md, Unlink Notice)
        if topic == f"house/{self._house_id}/config/unlink":
            if self.unlink_callback is not None:
                _LOGGER.warning("Platform unlinked this bridge — stopping")
                await self.unlink_callback()
            return

        # Remote exposure config (PROTOCOL.md, Exposure Configuration)
        if topic == f"house/{self._house_id}/config/exposure":
            if self.exposure_callback is None:
                return
            try:
                exposure = json.loads(message.payload)
            # ValueError, not JSONDecodeError: a payload that is not valid UTF-8
            # raises UnicodeDecodeError, which is a ValueError but NOT a
            # JSONDecodeError, so it used to escape all the way to the
            # connection loop and take the link down over one bad byte.
            except (ValueError, TypeError):
                _LOGGER.error("Invalid JSON on config/exposure")
                return
            await self.exposure_callback(exposure)
            return

        # Command from app: house/{id}/command/{domain}/{entity_slug}
        prefix = f"house/{self._house_id}/command/"
        if topic.startswith(prefix):
            # Spawned, not awaited: the service call is blocking now, and this
            # loop is serial — awaiting here would park the heartbeat, the
            # unlink notice and every other command behind one slow door.
            # Invocation order is still arrival order, because the spawn itself
            # happens in the loop. hass.async_create_task (not asyncio's) so HA
            # tracks it and an in-flight command is awaited at shutdown.
            self.hass.async_create_task(
                self._handle_command(topic, message), f"turzi_command_{topic}"
            )
            return

        _LOGGER.debug("Received message on unhandled topic: %s", topic)

    async def _handle_command(
        self, topic: str, message: aiomqtt.Message
    ) -> None:
        """Process a command from the Turzi app."""
        # Parse topic: house/{id}/command/{domain}/{entity_slug}
        topic_parts = topic.split("/")
        if len(topic_parts) < 5 or topic_parts[2] != "command":
            _LOGGER.error("Invalid command topic format: %s", topic)
            return

        try:
            payload = json.loads(message.payload)
        # See _handle_message: UnicodeDecodeError is a ValueError, not a
        # JSONDecodeError, and a non-UTF-8 payload here used to kill the link.
        except (ValueError, TypeError):
            _LOGGER.error("Invalid JSON payload on topic %s", topic)
            return

        # A command payload is a JSON OBJECT. Valid JSON that is not one —
        # `5`, `null` — makes every lookup below raise TypeError, and since
        # this coroutine is now spawned rather than awaited by the message
        # loop, that would surface as an unhandled task exception: no ack, no
        # log tying it to this topic, and nothing the connection guard sees.
        if not isinstance(payload, dict):
            _LOGGER.error("Command payload on topic %s is not a JSON object", topic)
            return

        if "command" not in payload:
            _LOGGER.error("Missing 'command' field in payload on topic %s", topic)
            return

        domain = topic_parts[3]
        entity_slug = topic_parts[4]
        entity_id = f"{domain}.{entity_slug}"
        command = payload["command"]
        parameters = payload.get("parameters", {})
        metadata = payload.get("metadata", {})
        user_name = metadata.get("user_name", "Unknown")
        user_email = metadata.get("user_email", "")
        command_id = payload.get("command_id")
        if command_id is not None and not isinstance(command_id, str):
            command_id = None

        # v1.1 §2 — dedupe: a repeated command_id is a duplicate delivery,
        # execute at most once (silently: the original delivery already acked).
        if command_id and self._is_duplicate_command(command_id):
            _LOGGER.debug("Ignoring duplicate command %s for %s", command_id, entity_id)
            return

        # v1.1 §2 — expiry: a late command no longer represents the actor's intent.
        if self._is_expired(payload):
            _LOGGER.warning(
                "Discarded expired command for %s (issued_at=%s)",
                entity_id, payload.get("issued_at"),
            )
            self._log_event("warning", f"Discarded expired command for {entity_id}")
            if command_id:
                await self._publish_ack(command_id, "failed", "expired")
            return

        # Guard: reject commands for entities that are not exposed.
        # This prevents the app from controlling entities the user has not
        # explicitly opted in to expose via the panel.
        if not self.should_expose(entity_id):
            _LOGGER.warning(
                "Rejected command for non-exposed entity '%s' (topic: %s)",
                entity_id,
                topic,
            )
            self._log_event(
                "warning",
                f"Rejected command for non-exposed entity: {entity_id}",
            )
            if command_id:
                await self._publish_ack(command_id, "failed", "entity_not_exposed")
            return

        # A ghost — renamed, deleted or disabled while we still hold its
        # retained payload — can sail through should_expose(), which only knows
        # the filters. The service call then matches nothing: HA logs
        # "Unable to find referenced entities" at WARNING and does NOT raise, so
        # without this the app gets `executed` for a door that does not exist.
        # Strictly "no state object": an entity sitting at `unavailable` or
        # `unknown` may still accept the command (flaky Zigbee/Z-Wave radios),
        # and rejecting those would break exactly the devices that need retries.
        if self.hass.states.get(entity_id) is None:
            _LOGGER.warning("Rejected command for unknown entity '%s'", entity_id)
            self._log_event(
                "warning",
                f"Rejected command for unknown entity: {entity_id}",
            )
            if command_id:
                await self._publish_ack(command_id, "failed", "entity_unavailable")
            return

        # Special handling for alarm_control_panel
        if domain == "alarm_control_panel":
            alarm_mode = parameters.get("alarm_mode")
            if alarm_mode and alarm_mode in ALARM_MODE_MAP:
                command = f"alarm_control_panel.{ALARM_MODE_MAP[alarm_mode]}"
                parameters = None  # Alarm commands don't pass parameters

        # Split command into domain.action
        if "." in command:
            service_domain, service_action = command.split(".", 1)
        else:
            _LOGGER.error("Invalid command format (expected domain.action): %s", command)
            if command_id:
                await self._publish_ack(command_id, "failed", "unsupported_command")
            return

        # Build service data
        service_data: dict[str, Any] = {
            "entity_id": [entity_id],
        }
        if parameters:
            service_data.update(parameters)

        # A service that returns data (PROTOCOL.md, Service responses), as
        # Home Assistant declares it: weather.get_forecasts. Called with its
        # response requested, and the targeted entity's result goes back in
        # the ack. A service this HA does not have raises ServiceNotFound at
        # the call below, which acks `unsupported_command`; asked first, HA's
        # supports_response raises KeyError for a domain it has never loaded.
        if self.hass.services.has_service(service_domain, service_action):
            supports = self.hass.services.supports_response(service_domain, service_action)
        else:
            supports = SupportsResponse.NONE
        returns_data = supports in (SupportsResponse.ONLY, SupportsResponse.OPTIONAL)
        # Only reads: nothing happened in the home, and a dashboard asks often.
        is_read = supports is SupportsResponse.ONLY

        # Log to HA logbook, except a read: a forecast asked for is no action
        # anyone took.
        if not is_read:
            try:
                await self.hass.services.async_call(
                    "logbook",
                    "log",
                    {
                        "name": entity_slug,
                        "entity_id": entity_id,
                        "message": f"turzi App - {user_name} ({service_action})",
                    },
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Failed to log to logbook for %s", entity_id)

        # v1.1 §4 — call with a tracked HA context so the resulting state change
        # is attributed origin.type="turzi" with this command_id.
        service_context = Context()
        if command_id:
            self._remember_command_context(service_context, command_id)

        # Call the HA service
        try:
            # blocking=True is what makes the ack mean anything. With
            # blocking=False the coroutine is handed to HA, which logs whatever
            # the lock or cover platform raises and returns immediately — the
            # failure never reaches the handlers below, so `platform_error` was
            # unreachable and every invocation, working or not, acked
            # `executed`. PROTOCOL.md then tells the client to resolve an
            # `executed` with no state update as success: a failed unlock shown
            # as a green tick. The ack is now late by however long the platform
            # takes (clients time out around 5 s) instead of wrong; a slow door
            # is a visible timeout, which is the honest outcome.
            result = await self.hass.services.async_call(
                service_domain,
                service_action,
                service_data,
                blocking=True,
                context=service_context,
                return_response=returns_data,
            )
            if not is_read:
                self._log_event(
                    "info",
                    f"Command {service_domain}.{service_action} → {entity_id} (by {user_name})",
                )
            _LOGGER.info(
                "Executed command %s.%s for %s (by %s <%s>)",
                service_domain, service_action, entity_id, user_name, user_email,
            )
            if command_id:
                response = None
                if returns_data:
                    # HA keys an entity service's response by entity: the one
                    # this command targeted.
                    entry = result.get(entity_id) if isinstance(result, dict) else None
                    response = entry if isinstance(entry, dict) else None
                if is_read and response is None:
                    # A read that read nothing did nothing: not `executed`.
                    await self._publish_ack(command_id, "failed", "unsupported_command")
                    return
                await self._publish_ack(command_id, "executed", response=response)
        except ServiceNotFound as err:
            # No such service in this HA (an integration not loaded, or a
            # command from a newer client): a command the core cannot carry
            # out, not a platform failure.
            _LOGGER.warning(
                "Command %s.%s for %s: %s", service_domain, service_action, entity_id, err
            )
            if command_id:
                await self._publish_ack(command_id, "failed", "unsupported_command")
        except HomeAssistantError as err:
            # The platform reporting a normal failure (device unreachable, bad
            # parameters, no such service) — not a bug in the bridge, so no
            # traceback. Caught before the broad handler, so exactly one
            # terminal ack still goes out per command_id.
            _LOGGER.warning(
                "Command %s.%s for %s failed: %s",
                service_domain,
                service_action,
                entity_id,
                err,
            )
            if command_id:
                await self._publish_ack(command_id, "failed", "platform_error")
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Failed to execute command %s.%s for %s",
                service_domain,
                service_action,
                entity_id,
            )
            if command_id:
                await self._publish_ack(command_id, "failed", "platform_error")

    # -------------------------------------------------------------------------
    # Availability & command acks (Protocol v1.1)
    # -------------------------------------------------------------------------

    async def _publish_availability(
        self, client: aiomqtt.Client, state: str, reason: str | None = None
    ) -> None:
        """Publish the retained availability payload (v1.1 §1).

        config_revision doubles as the exposure-config acknowledgment (§5).
        `reason` only ever accompanies an offline state — the online payload
        has no such field in the spec, and the platform may key on its absence.
        """
        payload: dict[str, Any] = {
            "state": state,
            "timestamp": math.floor(datetime.now(tz=timezone.utc).timestamp()),
            "protocol_version": PROTOCOL_VERSION,
        }
        if reason is not None:
            payload["reason"] = reason
        if state == "online" and self._bridge_version:
            # Which bridge connected. The retained "online" alone cannot tell a bridge that was
            # replaced from the one before it.
            payload["bridge_version"] = self._bridge_version
        if self.config_revision is not None:
            payload["config_revision"] = self.config_revision
        try:
            await client.publish(
                f"house/{self._house_id}/availability",
                payload=json.dumps(payload),
                qos=1,
                retain=True,
            )
        except aiomqtt.MqttError:
            _LOGGER.warning("Failed to publish availability for house '%s'", self._house_id)

    async def async_set_config_revision(self, revision: int | None) -> None:
        """Update the applied exposure revision and re-announce availability."""
        if revision == self.config_revision:
            return
        self.config_revision = revision
        if self._client is not None:
            await self._publish_availability(self._client, "online")

    async def _publish_ack(
        self,
        command_id: str,
        status: str,
        reason: str | None = None,
        response: dict[str, Any] | None = None,
    ) -> None:
        """Publish a command acknowledgment (v1.1 §3). No-op without a client.

        `response` is a service's return value for the targeted entity, on an
        `executed` ack only (PROTOCOL.md, Service responses).
        """
        if self._client is None:
            return
        payload: dict[str, Any] = {
            "command_id": command_id,
            "status": status,
            "reason": reason,
            "timestamp": math.floor(datetime.now(tz=timezone.utc).timestamp()),
        }
        if response is not None and status == "executed":
            payload["response"] = response
        try:
            await self._client.publish(
                f"house/{self._house_id}/ack/{command_id}",
                payload=json.dumps(payload),
                qos=1,
                retain=False,
            )
        except aiomqtt.MqttError:
            _LOGGER.warning("Failed to publish ack for command %s", command_id)

    def _is_duplicate_command(self, command_id: str) -> bool:
        """Dedupe check with retention >= the TTL ceiling (v1.1 §2)."""
        now = asyncio.get_running_loop().time()
        cutoff = now - DEFAULT_TTL_CEILING_SECONDS
        self._seen_command_ids = {
            cid: t for cid, t in self._seen_command_ids.items() if t > cutoff
        }
        if command_id in self._seen_command_ids:
            return True
        self._seen_command_ids[command_id] = now
        return False

    @staticmethod
    def _is_expired(payload: dict) -> bool:
        """Command expiry check (v1.1 §2): issued_at + clamped TTL, with skew tolerance."""
        issued_at = payload.get("issued_at")
        if not isinstance(issued_at, (int, float)):
            return False  # v1.0 command — no expiry check
        ttl = payload.get("ttl_seconds")
        if not isinstance(ttl, (int, float)) or ttl <= 0:
            ttl = DEFAULT_TTL_CEILING_SECONDS
        effective_ttl = min(ttl, DEFAULT_TTL_CEILING_SECONDS)
        now = datetime.now(tz=timezone.utc).timestamp()
        return now > issued_at + effective_ttl + CLOCK_SKEW_TOLERANCE_SECONDS

    def _remember_command_context(self, ctx: Context, command_id: str) -> None:
        """Map an HA context to a command_id for origin attribution (v1.1 §4)."""
        if len(self._command_contexts) > 256:
            # Drop the oldest half (dicts preserve insertion order)
            for key in list(self._command_contexts)[:128]:
                del self._command_contexts[key]
        self._command_contexts[ctx.id] = command_id

    def _build_origin(self, state: State) -> dict[str, Any]:
        """Classify what caused a state change from its HA context (v1.1 §4)."""
        ctx = state.context
        if ctx is None:
            return {"type": "unknown"}
        command_id = self._command_contexts.get(ctx.id) or (
            self._command_contexts.get(ctx.parent_id) if ctx.parent_id else None
        )
        if command_id is not None:
            return {"type": "turzi", "command_id": command_id}
        if ctx.parent_id is not None:
            return {"type": "automation"}
        if ctx.user_id is not None:
            return {"type": "core_user"}
        return {"type": "physical"}

    # -------------------------------------------------------------------------
    # Heartbeat (ping/pong)
    # -------------------------------------------------------------------------

    async def _handle_heartbeat(self) -> None:
        """Respond to a heartbeat ping with a pong."""
        if self._client is None:
            return

        topic = f"house/{self._house_id}/app/state/heartbeat"
        payload = {
            "state": "pong",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }

        try:
            await self._client.publish(
                topic,
                payload=json.dumps(payload),
                qos=0,
                retain=False,
            )
            _LOGGER.debug("Heartbeat pong sent for house '%s'", self._house_id)
        except aiomqtt.MqttError:
            _LOGGER.warning("Failed to send heartbeat pong")

    # -------------------------------------------------------------------------
    # Reload (full state re-publish)
    # -------------------------------------------------------------------------

    async def _handle_reload_request(self) -> None:
        """Handle an app-initiated reload request.

        The app publishes to house/{id}/app/command/reload to request
        a full re-send of all exposed entity states.
        """
        if self._client is None:
            return

        _LOGGER.info(
            "Reload requested by app for house '%s' — re-publishing all states",
            self._house_id,
        )
        await self._publish_all_current_states(self._client)

    def _setup_reload_listener(self) -> None:
        """Listen for input_boolean.app_reload_house_structure turning on.

        When triggered, re-publishes all exposed entity states to MQTT.
        """
        reload_entity = "input_boolean.app_reload_house_structure"

        @callback
        def _on_reload_changed(event: Event[EventStateChangedData]) -> None:
            """Handle the reload input_boolean turning on."""
            new_state = event.data.get("new_state")
            if new_state is None or new_state.state != "on":
                return

            if self._client is not None:
                _LOGGER.info(
                    "Reload triggered via input_boolean for house '%s'",
                    self._house_id,
                )
                self.hass.async_create_task(
                    self._publish_all_current_states(self._client),
                    "turzi_reload_all_states",
                )

        self._unsub_reload_listener = async_track_state_change_event(
            self.hass, [reload_entity], _on_reload_changed
        )
