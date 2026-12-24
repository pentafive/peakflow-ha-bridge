"""Real config entries in a real Home Assistant core: setup, reload, removal, the settings
screens and the action. Bluetooth itself is not started. Run like tests/scenarios.py."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import traceback
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import EVENT_STATE_CHANGED, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util


def _component() -> str:
    """A copy of the integration that needs no Bluetooth. One for all tests: Python keeps
    using the first one it imported."""
    folder = tempfile.mkdtemp()
    shutil.copytree("custom_components", os.path.join(folder, "custom_components"))
    path = os.path.join(folder, "custom_components", "peakflow", "manifest.json")
    with open(path) as f:
        manifest = json.load(f)
    manifest["dependencies"] = []
    with open(path, "w") as f:
        json.dump(manifest, f)
    return folder


sys.path.insert(0, _component())

from custom_components.peakflow.meters import MeterReading

SONMOL, SPIRO = "A0:B1:C2:D3:E4:F5", "A0:B1:C2:D3:E4:F6"
SERVICE = "0000ffe0-0000-1000-8000-00805f9b34fb"


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def row(when, pef, person: str | None = "alex", source="sync"):
    w = when.isoformat()
    return {"received_at": w, "pef": pef, "fev1": 3.0, "source": source, "measured_at": w,
            "meter_raw": w, "paired": False, "person": person}


def entry(eid, title, data, options=None, disabled=None):
    now = dt_util.utcnow().isoformat()
    return {"created_at": now, "modified_at": now, "data": data, "disabled_by": disabled, "discovery_keys": {},
            "domain": "peakflow", "entry_id": eid, "minor_version": 1, "options": options or {},
            "pref_disable_new_entities": False, "pref_disable_polling": False, "source": "user",
            "subentries": [], "title": title, "unique_id": data.get("address"), "version": 1}


class Core:
    """A person with a year of readings on the Sonmol (best 600) and three on the SpiroLink:
    the newest, 430, is 71 % and yellow."""

    def __init__(self, slow: str = "", disabled: str = "", broken: str = ""):
        self.slow, self.disabled, self.broken = slow, disabled, broken
        self.seen: list[tuple[str, str]] = []

    async def __aenter__(self):
        cfg = self.cfg = tempfile.mkdtemp()
        os.makedirs(os.path.join(cfg, ".storage"))
        now = dt_util.utcnow()
        entries = [
            entry("alex", "Alex", {"kind": "person"}, disabled="user" if self.disabled == "alex" else None),
            entry("sam", "Sam", {"kind": "person"}),
            entry("sonmol", "Sonmol", {"address": SONMOL}, disabled="user" if self.disabled == "sonmol" else None),
            entry("spiro", "SpiroLink", {"kind": "meter", "address": SPIRO, "model": "cmi_spirolink"}, {"person": "alex"}),
        ]
        self.store("core.config_entries", {"entries": entries}, minor=5)
        self.store("peakflow.a0b1c2d3e4f5", {"readings": [
            *(row(now - timedelta(days=60 + i), 561 + i) for i in range(40)), row(now - timedelta(days=21), 290)]})
        self.store("peakflow.a0b1c2d3e4f6", {"readings": [
            row(now - timedelta(days=2), 420), row(now - timedelta(days=1), 425), row(now - timedelta(hours=1), 430)]})

        hass = self.hass = HomeAssistant(cfg)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        loader.async_setup(hass)
        await bootstrap.async_load_base_functionality(hass)
        await hass.async_start()
        hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_state)

        from homeassistant.components import bluetooth

        from custom_components.peakflow import config_flow, readings

        real = readings.Store.async_load

        async def load(store):
            if self.slow and self.slow in store.key:
                await asyncio.sleep(0.2)
            if self.broken and self.broken in store.key:
                raise OSError("read error")
            return await real(store)

        self.found: list = []
        self.patches = [
            patch.object(bluetooth, "async_register_advertisement_callback", lambda *a, **k: lambda: None),
            patch.object(bluetooth, "async_address_present", lambda *a, **k: False),
            patch.object(config_flow, "async_discovered_service_info", lambda *a, **k: self.found),
            patch.object(readings.Store, "async_load", load),
        ]
        for p in self.patches:
            p.start()
        check(await async_setup_component(hass, "peakflow", {}), "setup failed")
        await hass.async_block_till_done()
        return self

    async def __aexit__(self, *exc):
        await self.hass.async_stop()
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.cfg, ignore_errors=True)

    def store(self, key, data, minor=1):
        with open(os.path.join(self.cfg, ".storage", key), "w") as f:
            json.dump({"version": 1, "minor_version": minor, "key": key, "data": data}, f)

    def disk(self, key):
        with open(os.path.join(self.cfg, ".storage", key)) as f:
            return json.load(f)["data"]["readings"]

    def _on_state(self, event):
        new = event.data["new_state"]
        if new and event.data["entity_id"].startswith("sensor.alex_"):
            self.seen.append((event.data["entity_id"], new.state))

    def state(self, key):
        s = self.hass.states.get(key)
        return s.state if s else None

    def coordinator(self, eid):
        return self.hass.config_entries.async_get_entry(eid).runtime_data

    async def flow(self, manager, start, *answers):
        """Walk a settings screen; returns the last result."""
        result = await start
        for answer in answers:
            result = await manager.async_configure(result["flow_id"], answer)
        await self.hass.async_block_till_done()
        return result


def zones(core) -> set[str]:
    return {v for k, v in core.seen if k == "sensor.alex_zone" and v not in ("unknown", "unavailable")}


async def t_no_false_zone_whatever_loads_first():
    for slow in ("", "e4f5", "e4f6"):
        async with Core(slow=slow) as core:
            check(zones(core) == {"yellow"}, (slow, core.seen))
            check(core.state("sensor.alex_peak_flow_of_reference") == "71", core.state("sensor.alex_peak_flow_of_reference"))
            check(core.state("sensor.spirolink_zone") == "yellow", core.state("sensor.spirolink_zone"))


async def t_reload_disable_and_remove_a_meter():
    async with Core() as core:
        ce = core.hass.config_entries
        await ce.async_reload("sonmol")
        await core.hass.async_block_till_done()
        check(zones(core) == {"yellow"}, core.seen)
        await ce.async_set_disabled_by("sonmol", config_entries.ConfigEntryDisabler.USER)
        await core.hass.async_block_till_done()
        check(zones(core) == {"yellow"} and core.state("sensor.alex_readings") == "44", core.seen)
        recent = core.hass.states.get("sensor.alex_readings").attributes["recent"]
        check({r["meter"] for r in recent} == {"Sonmol", "SpiroLink"}, recent[-1])
        await ce.async_remove("sonmol")
        await core.hass.async_block_till_done()
        check(core.state("sensor.alex_readings") == "3", "readings of a removed meter still counted")
        check(core.state("sensor.alex_zone") == "unknown", "a zone out of three readings")
        check(not os.path.exists(os.path.join(core.cfg, ".storage", "peakflow.a0b1c2d3e4f5")), "file left behind")


async def t_no_zone_while_a_meters_readings_cannot_be_read():
    async with Core(broken="e4f5") as core:
        c = core.coordinator("spiro")
        for pef in (420, 425, 430):
            await c.store_pushed(MeterReading(pef=pef, fev1=3.0), "live", dt_util.utcnow())
        await core.hass.async_block_till_done()
        check(core.state("sensor.alex_readings") == "6" and not zones(core), core.seen)
        core.broken = ""
        await core.hass.config_entries.async_reload("sonmol")
        await core.hass.async_block_till_done()
        check(zones(core) == {"yellow"}, core.seen)
        complaints.heard.clear()  # it did say that the file could not be read


async def t_disabled_from_the_start():
    async with Core(disabled="sonmol") as core:
        check(core.state("sensor.alex_zone") == "yellow" and core.state("sensor.alex_readings") == "44", core.seen)
    async with Core(disabled="alex") as core:
        check(core.state("sensor.spirolink_zone") == "yellow", core.state("sensor.spirolink_zone"))
        check(await core.coordinator("spiro").async_reassign(None, "sam") == 0, "took a disabled person's readings")


async def t_removing_a_person():
    async with Core() as core:
        core.coordinator("sonmol").set_next_person("alex")
        await core.hass.config_entries.async_remove("alex")
        await core.hass.async_block_till_done()
        check({r["person"] for r in core.disk("peakflow.a0b1c2d3e4f5")} == {None}, "readings kept a removed owner")
        check(core.hass.config_entries.async_get_entry("spiro").options["person"] == "none", "meter kept a removed person")
        c = core.coordinator("sonmol")
        check(c.next_person is None and c._pick is None and not c._picks, "the pick was left behind")
        check(core.state("select.sonmol_next_reading_is_for") == "automatic", "selector")


async def t_action():
    async with Core() as core:
        async def give(**data):
            await core.hass.services.async_call("peakflow", "assign_reading", data, blocking=True)

        c = core.coordinator("spiro")
        await give(person="sam")  # the newest on any meter
        check(c.data.latest.pef == 430 and c.data.latest.person == "sam", c.data.latest)
        old = min(c.data.readings, key=lambda r: r.when)
        await give(person="Sam", reading_id=old.received_at)
        check([r.person for r in c.data.readings] == ["sam", "alex", "sam"], c.data.readings)
        registry = er.async_get(core.hass)
        device = registry.async_get("sensor.sonmol_zone").device_id
        await give(person="", device_id=device)
        check(core.coordinator("sonmol").data.latest.person is None, "not given back")
        for bad in ({"person": "Nobody we know"}, {"person": "sam", "reading_id": "x"}, {"person": "sam", "device_id": "x"}):
            try:
                await give(**bad)
            except ServiceValidationError as err:
                check(str(err).startswith(("No person called Nobody we know is", "No such reading", "That device is not")), str(err))
                continue
            check(False, f"accepted {bad}")


async def t_adding_a_meter():
    async with Core() as core:
        def seen(name, address, uuids):
            return SimpleNamespace(name=name, address=address, service_uuids=uuids)

        core.found = [seen("A123456789", "11:22:33:44:55:66", [SERVICE]), seen("Lamp", "11:22:33:44:55:67", [SERVICE])]
        flows = core.hass.config_entries.flow

        def start():
            return flows.async_init("peakflow", context={"source": config_entries.SOURCE_USER})

        result = await core.flow(flows, start(), {"next_step_id": "meter"})
        choices = result["data_schema"].schema["address"].container
        check(list(choices) == ["11:22:33:44:55:66"], choices)
        result = await flows.async_configure(result["flow_id"], {"address": "11:22:33:44:55:66"})
        check(result["step_id"] == "bluetooth_confirm" and "look like" in result["description_placeholders"]["note"], result)
        result = await flows.async_configure(result["flow_id"], {})
        check(result["type"] == "create_entry" and result["data"]["model"] == "cmi_spirolink", result)
        await core.hass.async_block_till_done()
        names = [("sam", "name_taken"), ("Automatic", "name_reserved"), ("  ", "name_required")]
        numbers = {"expected_pef": 0, "green_percent": 80, "yellow_percent": 50, "personal_best_days": 365}
        for name, error in names:
            result = await core.flow(flows, start(), {"next_step_id": "person"}, {"name": name, **numbers})
            check(result["errors"] == {"name": error}, result["errors"])
        result = await flows.async_configure(result["flow_id"], {"name": "Kim", **numbers, "yellow_percent": 90})
        check(result["errors"] == {"base": "zone_order"}, result["errors"])
        result = await flows.async_configure(result["flow_id"], {"name": "Kim", **numbers})
        check(result["type"] == "create_entry", result)
        await core.hass.async_block_till_done()
        check("Kim" in core.hass.states.get("select.spirolink_last_reading_belongs_to").attributes["options"], "selector")


async def t_settings():
    async with Core() as core:
        flows = core.hass.config_entries.options
        result = await flows.async_init("spiro")
        keys = {str(k) for k in result["data_schema"].schema}
        check(not keys & {"stay_connected", "set_clock"} and "person" in keys, keys)
        numbers = {"expected_pef": 0, "green_percent": 80, "yellow_percent": 50, "personal_best_days": 365}
        given = {"mark_synced": True, "send_expected_to_meter": False, "person": "sam", "assign_existing": True, **numbers}
        await core.coordinator("spiro").async_reassign("alex", None)
        result = await flows.async_configure(result["flow_id"], given)
        await core.hass.async_block_till_done()
        check(result["type"] == "create_entry" and "assign_existing" not in result["data"], result)
        check({r["person"] for r in core.disk("peakflow.a0b1c2d3e4f6")} == {"sam"}, "not given")
        result = await flows.async_init("alex")
        check(result["step_id"] == "person", result["step_id"])
        result = await flows.async_configure(result["flow_id"], {**numbers, "expected_pef": 290})
        await core.hass.async_block_till_done()
        check(core.state("sensor.alex_zone") == "green", core.state("sensor.alex_zone"))  # 290, three weeks ago
        check({str(k) for k in (await flows.async_init("sonmol"))["data_schema"].schema} >= {"stay_connected", "set_clock"}, "")


async def t_notification_from_the_wiki():
    with open("docs/wiki/Dashboard-Examples.md") as f:  # noqa: ASYNC230
        page = f.read()
    automation = yaml.safe_load(page.split("## Notification")[1].split("```yaml")[1].split("```")[0])
    async with Core() as core:
        sent = []
        core.hass.services.async_register("notify", "notify", lambda call: sent.append(dict(call.data)))
        check(await async_setup_component(core.hass, "automation", {"automation": automation}), "invalid automation")
        await core.hass.async_block_till_done()
        c = core.coordinator("spiro")

        async def blow(pef):
            await c.store_pushed(MeterReading(pef=pef, fev1=3.0), "live", dt_util.utcnow())
            await core.hass.async_block_till_done()

        await blow(590)
        check(not sent, sent)
        await blow(430)
        check(len(sent) == 1 and sent[0]["title"] == "Peak flow: yellow zone", sent)
        check(sent[0]["message"].strip() == "Alex: 430 L/min, 71 % of the reference.", sent)
        await c.async_assign(None)
        await core.hass.async_block_till_done()
        check(len(sent) == 1, sent)  # nobody's
        await c.async_assign("alex")
        await core.hass.async_block_till_done()
        check(len(sent) == 2, sent)


async def t_notification_from_the_readme():
    with open("README.md") as f:  # noqa: ASYNC230
        automation = yaml.safe_load(f.read().split("## Automations")[1].split("```yaml")[1].split("```")[0])
    async with Core() as core:
        sent = []
        core.hass.services.async_register("notify", "notify", lambda call: sent.append(call.data["message"].strip()))
        check(await async_setup_component(core.hass, "automation", {"automation": automation}), "invalid automation")
        await core.hass.async_block_till_done()
        c = core.coordinator("spiro")
        for pef in (590, 430):
            await c.store_pushed(MeterReading(pef=pef, fev1=3.0), "live", dt_util.utcnow())
            await core.hass.async_block_till_done()
        await c.async_assign(None)
        await core.hass.async_block_till_done()
        check(sent == ["Alex: 430 L/min, yellow zone"], sent)


async def t_texts_are_complete():
    folder = "custom_components/peakflow/"
    with open(folder + "translations/en.json") as f, open(folder + "icons.json") as g:  # noqa: ASYNC230
        texts, icons = json.load(f), json.load(g)
    for flow in ("config", "options"):
        for name, step in texts[flow]["step"].items():
            check(set(step.get("data", {})) == set(step.get("data_description", {})), f"{flow} {name}: a setting without an explanation")
    for platform in icons["entity"]:
        check(set(icons["entity"][platform]) == set(texts["entity"][platform]), f"{platform}: icons and names differ")


TESTS = [v for k, v in sorted(globals().items()) if k.startswith("t_")]


class Complaints(logging.Handler):
    """What Home Assistant says about the integration's own code (deprecated calls, blocking
    the event loop), and errors it logs."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.heard: list[str] = []

    def emit(self, record):
        text = record.getMessage()
        if "Detected" in text or (record.levelno >= logging.ERROR and "peakflow" in record.name):
            self.heard.append(text)


complaints = Complaints()


async def main(chosen) -> int:
    logging.getLogger().addHandler(complaints)
    failed = 0
    for test in chosen:
        try:
            complaints.heard.clear()
            await asyncio.wait_for(test(), 60)
            check(not complaints.heard, complaints.heard)
            print(f"PASS {test.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {test.__name__}")
            traceback.print_exc()
    print(f"{len(chosen) - failed}/{len(chosen)} entry tests passed")
    return 1 if failed else 0


if __name__ == "__main__":
    wanted = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(asyncio.run(main([t for t in TESTS if wanted in t.__name__])))
