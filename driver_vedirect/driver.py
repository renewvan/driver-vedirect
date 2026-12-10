"""Publish loop: VE.Direct bytes -> frames -> renewvan/entity/<entity>/<id>/<property>.

Read-only: nothing is ever written to the device. Tests drive this module through `Driver.poll`
with a fake port, publisher and clock.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable

from driver_vedirect import mapping, pids
from driver_vedirect.config import AppConfig
from driver_vedirect.driver_info import build_info_payload
from driver_vedirect.frames import FrameParser
from driver_vedirect.publisher import Publisher
from driver_vedirect.starter import StarterAlarm

logger = logging.getLogger(__name__)

# This Driver's key: its repo name minus `driver-`, equal to manifest.json's `driver` and to the
# `renewvan/driver/<key>/info` segment. Entity instances name it on
# `renewvan/entity/<entity>/<id>/driver`.
DRIVER_KEY = "vedirect"
BAD_FRAME_LOG_INTERVAL_S = 60.0
# Silence is an invalid reading (hub ADR 0008): see docs/adr/0001-clear-live-values-on-silence.md.
STALE_AFTER_S = 10.0


# `...-if02-port0` -> `if02`: the adapter port a serial-less device (the SmartShunt) is known by.
_INTERFACE_TAIL = re.compile(r"-(if\d+)-port\d+$")


# Where a device reads the starter battery, by entity: the voltage and alarm properties on its own
# instance (deprecated, hub ADR 0037, kept while clients still read them) and the suffix of the
# starter battery's own instance id. An alternator charger's input; a battery monitor's aux input.
_STARTER_INPUTS = {
    "charger": ("input_voltage_v", "input_voltage_alarm", "input"),
    "battery": ("starter_voltage_v", "starter_voltage_alarm", "aux"),
}


def _starter_input(entity: str, device: dict) -> tuple[str, str, str] | None:
    if entity == "charger" and device.get("source") != "alternator":
        return None
    return _STARTER_INPUTS.get(entity)


def _topic(entity: str, device_id: str, prop: str) -> str:
    return f"renewvan/entity/{entity}/{device_id}/{prop}"


class Driver:
    """Bytes from a serial port in, retained entity topics out. `clock` is injected for tests."""

    def __init__(
        self, publisher: Publisher, config: AppConfig, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._publisher = publisher
        self._config = config
        self._clock = clock
        self._parsers: dict[str | int, FrameParser] = {}
        # (entity, id) -> identity properties already published. Touched by the main loop and, on
        # a reconnect, by paho's network thread, so every access holds `_identity_lock`.
        self._identity: dict[tuple[str, str], dict[str, str]] = {}
        self._identity_lock = threading.Lock()
        # (entity, id) -> [last valid frame time, live properties currently published]
        self._seen: dict[tuple[str, str], tuple[float, set[str]]] = {}
        # Devices whose readings were cleared for silence, logged again when they report.
        self._silent: set[tuple[str, str]] = set()
        self._warned_ports: set[str | int] = set()
        self._noted_unverified: set[str] = set()
        self._last_err: dict[str, str] = {}
        # (entity, published id) -> lookup (serial / interface tail) that owns it: first seen wins
        self._owners: dict[tuple[str, str], str] = {}
        self._refused: set[tuple[str, str, str]] = set()
        self._merged: dict[str | int, dict[str, str]] = {}  # per port: PID-less (history) blocks
        # (entity, id) -> starter-battery alarm, for each device that reports a starter voltage
        self._starter: dict[tuple[str, str], StarterAlarm] = {}
        self._reported_bad = 0
        self._closed_bad = 0
        self._last_bad_report = float("-inf")

    def poll(self, port, key: str | int = "") -> bool:  # noqa: ANN001 - any object with read(size)
        """Read one chunk from the port and publish whatever complete blocks it finishes.

        `key` names the port (its by-id path) so each keeps its own half-read frame. Returns
        True when the port delivered any bytes. A failing read raises OSError to the caller.
        """
        key = key or getattr(port, "name", "") or id(port)  # never share a parser between ports
        parser = self._parsers.setdefault(key, FrameParser())
        data = port.read(4096)
        for fields in parser.feed(data):
            self._handle(fields, key)
        self._report_bad_frames()
        return bool(data)

    def on_mqtt_connect(self) -> None:
        """Called on every (re)connect, from paho's thread: identity is retained state a restarted
        broker may have lost, so it is published again for every known instance right away."""
        with self._identity_lock:
            for (entity, device_id), props in self._identity.items():
                for prop, value in props.items():
                    self._publish(entity, device_id, prop, value)

    def tick(self) -> None:
        """Time-driven work that must run even when no port is open (staleness clearing)."""
        self._clear_stale()

    def forget_port(self, key: str | int) -> None:
        """Drop a port's partial frame (it was closed); counters stay in the totals."""
        parser = self._parsers.pop(key, None)
        if parser is not None:
            self._closed_bad += parser.bad_frames
        self._merged.pop(key, None)
        self._warned_ports.discard(key)

    def _clear_stale(self) -> None:
        """Entity-generic: empty retained payloads for the live props of a silent device."""
        now = self._clock()
        for (entity, device_id), (last, live) in self._seen.items():
            if live and now - last >= STALE_AFTER_S:
                for prop in sorted(live):
                    self._publisher.publish(_topic(entity, device_id, prop), "")
                live.clear()
                # The hold measures an unbroken low reading: after a silence it starts again.
                self._starter.pop((entity, device_id), None)
                # A starter battery instance is read by the device logged here: logged once, as it.
                if self._identity_of(entity, device_id).get("kind") == "starter":
                    continue
                self._silent.add((entity, device_id))
                logger.warning(
                    "%s %s (%s) sent nothing for %.0f s; cleared its readings",
                    entity,
                    device_id,
                    self._name_of(entity, device_id),
                    now - last,
                )

    def _identity_of(self, entity: str, device_id: str) -> dict[str, str]:
        with self._identity_lock:
            return dict(self._identity.get((entity, device_id), {}))

    def _name_of(self, entity: str, device_id: str) -> str:
        return self._identity_of(entity, device_id).get("name", "?")

    def _report_bad_frames(self) -> None:
        """Rate-limited (once per minute) warning for blocks dropped on a bad checksum."""
        now = self._clock()
        total = self._closed_bad + sum(p.bad_frames for p in self._parsers.values())
        dropped = total - self._reported_bad
        if dropped and now - self._last_bad_report >= BAD_FRAME_LOG_INTERVAL_S:
            logger.warning("Dropped %d VE.Direct block(s) with a bad checksum", dropped)
            self._reported_bad += dropped
            self._last_bad_report = now

    def _handle(self, fields: dict[str, str], port_key: str | int) -> None:
        # The shunt alternates a live block (PID) and an H1..H18 history block (no PID); the
        # history is folded in by key so neither block overwrites the other.
        if "PID" not in fields:
            self._merged.setdefault(port_key, {}).update(fields)
            return
        pid = fields.get("PID", "")
        device = pids.lookup(pid)
        if device is None:
            device = pids.classify(fields)
        if device is None:
            if port_key not in self._warned_ports:
                self._warned_ports.add(port_key)
                logger.warning(
                    "Unrecognized VE.Direct device (PID %s) with fields %s; publishing nothing",
                    pid,
                    sorted(fields),
                )
            return
        if device.get("verified") is False and pid not in self._noted_unverified:
            self._noted_unverified.add(pid)
            logger.info("First sight of unverified VE.Direct PID %s (%s)", pid, device["model"])
        entity = device["entity"]
        if entity == "battery":
            fields = {**self._merged.get(port_key, {}), **fields}
        serial = fields.get("SER#", "").lower()
        if not serial and entity == "battery":  # the SmartShunt: its adapter port names it
            match = _INTERFACE_TAIL.search(port_key if isinstance(port_key, str) else "")
            serial = match.group(1) if match else self._config.device.id
        if not serial or entity not in ("solar", "charger", "battery"):
            return  # serial-less devices other than the shunt are not published
        lookup = serial
        serial = self._config.device_ids.get(lookup, lookup)  # the `id` alias, if any
        if self._owners.setdefault((entity, serial), lookup) != lookup:
            if (entity, serial, lookup) not in self._refused:
                self._refused.add((entity, serial, lookup))
                logger.error(
                    "%s id %r is already used by device %r; refusing to publish device %r "
                    "under it (fix the [device.*] id aliases)",
                    entity,
                    serial,
                    self._owners[(entity, serial)],
                    lookup,
                )
            return
        if entity == "charger":
            self._log_err_change(serial, fields)
        with self._identity_lock:
            if (entity, serial) not in self._identity:
                props = {
                    "driver": DRIVER_KEY,
                    "name": self._config.device_names.get(lookup, device["model"]),
                }
                if "source" in device:
                    props["source"] = device["source"]
                self._identity[(entity, serial)] = props
                for prop, value in props.items():
                    self._publish(entity, serial, prop, value)
        mapper = {
            "charger": mapping.map_charger,
            "battery": mapping.map_battery,
        }.get(entity, mapping.map_solar)
        values = mapper(fields)
        if not values:  # nothing readable: the block does not prove the device is alive
            return
        self._add_starter_alarm(entity, serial, device, values)
        last, live = self._seen.setdefault((entity, serial), (0.0, set()))
        if (entity, serial) in self._silent:
            self._silent.discard((entity, serial))
            logger.info(
                "%s %s (%s) is reporting again after %.0f s of silence",
                entity,
                serial,
                self._name_of(entity, serial),
                self._clock() - last,
            )
        self._seen[(entity, serial)] = (self._clock(), live)
        for prop, value in values.items():
            if value is None:  # no estimate / no probe (TTG -1, T ---): clear an earlier value
                if prop in live:
                    self._publisher.publish(_topic(entity, serial, prop), "")
                    live.discard(prop)
                continue
            self._publish(entity, serial, prop, value)
            live.add(prop)
        # A field the device no longer sends (a SmartShunt's aux input switched away from the
        # starter battery drops `VS`): the device is alive, so silence will not clear it.
        for prop in sorted(live - values.keys()):
            self._publisher.publish(_topic(entity, serial, prop), "")
            live.discard(prop)
        self._publish_starter(entity, serial, device, values)

    def _publish_starter(
        self, entity: str, device_id: str, device: dict, values: dict[str, object]
    ) -> None:
        """The starter battery this device reads, as its own `battery` instance with `kind`
        `starter` (hub ADR 0037): `<id>-input` or `<id>-aux`. It goes silent with the device."""
        starter = _starter_input(entity, device)
        if starter is None:
            return
        voltage_prop, alarm_prop, suffix = starter
        starter_id = f"{device_id}-{suffix}"
        voltage = values.get(voltage_prop)
        if not isinstance(voltage, (int, float)):
            self._retire("battery", starter_id)  # it no longer reads it: an aux input switched away
            return
        with self._identity_lock:
            if ("battery", starter_id) not in self._identity:
                name = self._identity[(entity, device_id)]["name"]
                props = {"driver": DRIVER_KEY, "name": f"{name} {suffix}", "kind": "starter"}
                self._identity[("battery", starter_id)] = props
                for prop, value in props.items():
                    self._publish("battery", starter_id, prop, value)
        readings = {"voltage_v": voltage}
        if alarm_prop in values:
            readings["voltage_alarm"] = values[alarm_prop]
        live = self._seen.setdefault(("battery", starter_id), (0.0, set()))[1]
        self._seen[("battery", starter_id)] = (self._clock(), live)
        for prop, value in readings.items():
            self._publish("battery", starter_id, prop, value)
            live.add(prop)

    def _retire(self, entity: str, device_id: str) -> None:
        """Clears every retained topic of an instance this Driver no longer publishes."""
        with self._identity_lock:
            props = self._identity.pop((entity, device_id), None)
        if props is None:
            return
        live = self._seen.pop((entity, device_id), (0.0, set()))[1]
        for prop in sorted(set(props) | live):
            self._publisher.publish(_topic(entity, device_id, prop), "")

    def _add_starter_alarm(
        self, entity: str, device_id: str, device: dict, values: dict[str, object]
    ) -> None:
        """The starter-battery alarm next to the voltage it watches: an alternator charger's input
        side (`input_voltage_alarm`), or a SmartShunt's aux input on the starter battery
        (`starter_voltage_alarm`). Each device keeps its own hold timer."""
        starter = _starter_input(entity, device)
        if not self._config.starter.enabled or starter is None:
            return
        voltage_prop, alarm_prop, _ = starter
        voltage = values.get(voltage_prop)
        if not isinstance(voltage, (int, float)):
            self._starter.pop((entity, device_id), None)  # a later reading starts its own hold
            return
        alarm = self._starter.setdefault((entity, device_id), StarterAlarm(self._config.starter))
        values[alarm_prop] = alarm.update(voltage, self._clock())

    def _log_err_change(self, serial: str, fields: dict[str, str]) -> None:
        err = fields.get("ERR")
        if err is None:
            return
        previous = self._last_err.get(serial, "0")  # a healthy first reading is not news
        self._last_err[serial] = err
        if err != previous:
            logger.warning("Charger %s ERR changed %s -> %s", serial, previous, err)

    def _publish(self, entity: str, device_id: str, prop: str, value: object) -> None:
        self._publisher.publish(_topic(entity, device_id, prop), json.dumps(value))


def run(config: AppConfig) -> None:
    import serial  # imported here so tests need no serial stack

    from driver_vedirect.discovery import Supervisor, run_loop

    # Board serial is read once, here: Publisher republishes this same payload on every reconnect.
    info_payload = build_info_payload(env=os.environ, cpuinfo_path=Path("/proc/cpuinfo"))
    publisher = Publisher(config.mqtt, info_payload)
    driver = Driver(publisher, config)
    publisher.on_connect_hook = driver.on_mqtt_connect
    publisher.connect()

    def open_port(path: str, baud: int):  # read-only use; timeout=0 keeps reads non-blocking
        return serial.Serial(path, baud, timeout=0)

    supervisor = Supervisor(driver, config, time.monotonic, open_port)
    try:
        run_loop(supervisor)
    finally:
        publisher.disconnect()
