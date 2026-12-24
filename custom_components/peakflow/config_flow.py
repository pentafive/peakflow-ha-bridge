"""Config flow: add a meter (discovered over Bluetooth, or picked from those in range) or
a person whose readings are tracked."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .const import (
    CONF_ASSIGN_EXISTING,
    CONF_EXPECTED_PEF,
    CONF_GREEN_PCT,
    CONF_KIND,
    CONF_MARK_SYNCED,
    CONF_MODEL,
    CONF_NAME,
    CONF_PB_DAYS,
    CONF_PERSON,
    CONF_SEND_EXPECTED,
    CONF_SET_CLOCK,
    CONF_STAY_CONNECTED,
    CONF_YELLOW_PCT,
    DEFAULT_EXPECTED_PEF,
    DEFAULT_GREEN_PCT,
    DEFAULT_MARK_SYNCED,
    DEFAULT_PB_DAYS,
    DEFAULT_SEND_EXPECTED,
    DEFAULT_SET_CLOCK,
    DEFAULT_STAY_CONNECTED,
    DEFAULT_YELLOW_PCT,
    DOMAIN,
    KIND_METER,
    KIND_PERSON,
    PERSON_NONE,
    RESERVED_NAMES,
)
from .meters import MODELS, ModelInfo, detect


def _number(lo: int, hi: int, unit: str) -> Any:
    return vol.All(
        selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=lo, max=hi, step=1, unit_of_measurement=unit,
                mode=selector.NumberSelectorMode.BOX,
            )
        ),
        vol.Coerce(int),
    )


def _reference_fields(o: dict[str, Any]) -> dict[Any, Any]:
    """Expected PEF, zone thresholds and personal-best period: a person's settings, and a
    meter's own for readings nobody owns."""
    return {
        vol.Required(CONF_EXPECTED_PEF, default=o.get(CONF_EXPECTED_PEF, DEFAULT_EXPECTED_PEF)): _number(0, 1000, "L/min"),
        vol.Required(CONF_GREEN_PCT, default=o.get(CONF_GREEN_PCT, DEFAULT_GREEN_PCT)): _number(1, 100, "%"),
        vol.Required(CONF_YELLOW_PCT, default=o.get(CONF_YELLOW_PCT, DEFAULT_YELLOW_PCT)): _number(1, 100, "%"),
        vol.Required(CONF_PB_DAYS, default=o.get(CONF_PB_DAYS, DEFAULT_PB_DAYS)): _number(0, 3650, "d"),
    }


# Shown before adding a meter that other devices can be mistaken for.
LOOKALIKE_NOTE = (
    "\n\nOther devices can look like this meter over Bluetooth. Only add it if the name above matches yours."
)


def _people(hass: HomeAssistant) -> dict[str, str]:
    """Entry id -> name of every person set up, loaded or not."""
    return {
        e.entry_id: e.title
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.data.get(CONF_KIND) == KIND_PERSON
    }


def _name_error(hass: HomeAssistant, name: str, own_entry_id: str | None = None) -> str | None:
    if not name:
        return "name_required"
    if name.casefold() in RESERVED_NAMES:
        return "name_reserved"
    for entry_id, other in _people(hass).items():
        if entry_id != own_entry_id and other.casefold() == name.casefold():
            return "name_taken"
    return None


class PeakFlowConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._address = ""
        self._name = ""
        self._model: ModelInfo | None = None
        self._found: dict[str, tuple[str, ModelInfo]] = {}

    def _meter_entry(self, address: str, model: ModelInfo) -> ConfigFlowResult:
        return self.async_create_entry(
            title=model.title,
            data={CONF_KIND: KIND_METER, CONF_ADDRESS: address, CONF_MODEL: model.key},
        )

    # ------------------------------------------------------------- meters
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        model = detect(discovery_info.name, discovery_info.service_uuids, need_service=True)
        if model is None:
            return self.async_abort(reason="not_supported")
        self._address, self._name, self._model = discovery_info.address, discovery_info.name, model
        self.context["title_placeholders"] = {"name": f"{model.model} {discovery_info.name}"}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._model is not None
        if user_input is not None:
            return self._meter_entry(self._address, self._model)
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={
                "name": self._name,
                "model": f"{self._model.manufacturer} {self._model.model}",
                "note": LOOKALIKE_NOTE if self._model.has_lookalikes else "",
            },
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["meter", "person"])

    async def async_step_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            name, model = self._found[address]
            if model.has_lookalikes:
                self._address, self._name, self._model = address, name, model
                return await self.async_step_bluetooth_confirm()
            return self._meter_entry(address, model)

        current = self._async_current_ids(include_ignore=False)
        self._found = {}
        for info in async_discovered_service_info(self.hass, connectable=True):
            model = detect(info.name, info.service_uuids)
            if model is not None and info.address not in current:
                self._found[info.address] = (info.name, model)
        if not self._found:
            return self.async_abort(reason="no_devices_found")
        return self.async_show_form(
            step_id="meter",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): vol.In(
                        {a: f"{m.manufacturer} {m.model}: {n} ({a})" for a, (n, m) in self._found.items()}
                    )
                }
            ),
        )

    # ------------------------------------------------------------- people
    async def async_step_person(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if error := _name_error(self.hass, name):
                errors[CONF_NAME] = error
            elif user_input[CONF_YELLOW_PCT] >= user_input[CONF_GREEN_PCT]:
                errors["base"] = "zone_order"
            else:
                options = {k: v for k, v in user_input.items() if k != CONF_NAME}
                return self.async_create_entry(title=name, data={CONF_KIND: KIND_PERSON}, options=options)
        schema = vol.Schema({vol.Required(CONF_NAME): str, **_reference_fields({})})
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(step_id="person", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if config_entry.data.get(CONF_KIND) == KIND_PERSON:
            return PersonOptionsFlow()
        return MeterOptionsFlow()


class PersonOptionsFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self.async_step_person()

    async def async_step_person(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_YELLOW_PCT] >= user_input[CONF_GREEN_PCT]:
                errors["base"] = "zone_order"
            else:
                return self.async_create_entry(data=user_input)
        schema = vol.Schema(_reference_fields(dict(self.config_entry.options)))
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="person",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": self.config_entry.title},
        )


class MeterOptionsFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_YELLOW_PCT] >= user_input[CONF_GREEN_PCT]:
                errors["base"] = "zone_order"
            else:
                data = dict(user_input)
                assign_existing = data.pop(CONF_ASSIGN_EXISTING, False)
                person = data.get(CONF_PERSON, PERSON_NONE)
                coordinator = getattr(self.config_entry, "runtime_data", None)
                if assign_existing and person != PERSON_NONE and coordinator is not None:
                    await coordinator.async_reassign(None, person)
                return self.async_create_entry(data=data)

        o = dict(self.config_entry.options)
        people = _people(self.hass)
        current = o.get(CONF_PERSON, PERSON_NONE)
        if current not in people:
            current = PERSON_NONE
        model = MODELS.get(self.config_entry.data.get(CONF_MODEL, ""))
        fields: dict[Any, Any] = {
            vol.Required(CONF_MARK_SYNCED, default=o.get(CONF_MARK_SYNCED, DEFAULT_MARK_SYNCED)): bool,
            vol.Required(CONF_STAY_CONNECTED, default=o.get(CONF_STAY_CONNECTED, DEFAULT_STAY_CONNECTED)): bool,
            vol.Required(CONF_SET_CLOCK, default=o.get(CONF_SET_CLOCK, DEFAULT_SET_CLOCK)): bool,
            vol.Required(CONF_SEND_EXPECTED, default=o.get(CONF_SEND_EXPECTED, DEFAULT_SEND_EXPECTED)): bool,
        }
        if model and model.live_only:
            del fields[CONF_STAY_CONNECTED]  # always stays connected
            del fields[CONF_SET_CLOCK]  # answering its hello always sets the clock
        if people:
            fields[vol.Required(CONF_PERSON, default=current)] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=PERSON_NONE, label="Nobody"),
                        *(
                            selector.SelectOptionDict(value=pid, label=name)
                            for pid, name in sorted(people.items(), key=lambda kv: kv[1].casefold())
                        ),
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                    translation_key="person",
                )
            )
            fields[vol.Required(CONF_ASSIGN_EXISTING, default=False)] = bool
        fields.update(_reference_fields(o))
        schema = vol.Schema(fields)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "model": f"{model.manufacturer} {model.model}" if model else self.config_entry.title
            },
        )
