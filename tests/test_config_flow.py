"""Config and options flows."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.comfort_schedule.const import DOMAIN

from .conftest import SOURCE

SETUP = "custom_components.comfort_schedule.async_setup_entry"


async def test_user_flow_creates_entry(hass: HomeAssistant, thermostat: str) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": SOURCE, "cooling_enabled": True}
        )
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "cooling"
        assert "off_fallback_temperature" not in {str(key) for key in result["data_schema"].schema}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"deadband": 3})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hallway Comfort"
    assert result["data"]["climate_entity"] == SOURCE
    week = result["data"]["initial_schedule"]
    assert len(week) == 7 and week[0][0]["cool"] - week[0][0]["heat"] >= 3
    assert result["options"] == {"cooling_enabled": True, "deadband": 3.0}


async def test_user_flow_seeds_cool_from_a_thermostat_in_cool(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.states.async_set(
        SOURCE,
        "cool",
        {**hass.states.get(SOURCE).attributes, "temperature": 74},
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": SOURCE, "cooling_enabled": True}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"deadband": 3})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    period = result["data"]["initial_schedule"][0][0]
    assert period["cool"] == 74 and period["heat"] <= 71


async def test_user_flow_creates_heat_only_entry(hass: HomeAssistant, thermostat: str) -> None:
    state = hass.states.get(SOURCE)
    hass.states.async_set(SOURCE, state.state, {**state.attributes, "hvac_modes": ["heat"]})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"climate_entity": SOURCE, "cooling_enabled": False},
        )
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "heat_only"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"off_fallback_temperature": 45}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {"cooling_enabled": False, "off_fallback_temperature": 45.0}
    assert result["data"]["initial_schedule"][0][0]["heat"] == 66


async def test_user_flow_native_off_needs_no_fallback_step(
    hass: HomeAssistant, thermostat: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"climate_entity": SOURCE, "cooling_enabled": False}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {"cooling_enabled": False}


async def test_user_flow_errors(hass: HomeAssistant, thermostat: str) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"climate_entity": "climate.missing", "cooling_enabled": False}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"climate_entity": "not_found"}


async def test_same_thermostat_twice_aborts(hass: HomeAssistant, thermostat: str) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"climate_entity": SOURCE, "cooling_enabled": False}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def _sections(**overrides: dict) -> dict:
    form = {
        "cooling_enabled": True,
        "deadband": 3,
        "hold_default": "next_period",
        "health": {"heat_minutes": 45, "cool_minutes": 60, "min_progress": 1, "wrong_way": 0.8, "trend_drop": 25},
        "heat_cool": {"changeover_margin": 1, "changeover_minutes": 30, "force_heat_cool_emulation": False},
        "presence": {"away_delay": 10},
        "windows": {"window_delay": 2, "window_unavailable_behavior": "last_known"},
        "energy": {"filter_hours": 300},
        "learning": {"early_start_max": 0, "suggestions": True},
        "thermostats": {},
    }
    for key, value in overrides.items():
        form[key] = {**form[key], **value}
    return form


async def test_options_saved_flat(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}, options={"deadband": 3})
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            _sections(
                presence={"presence_entities": ["person.sam"], "away_heat": 62, "away_cool": 80},
                energy={"outdoor_entity": "sensor.outside", "heat_cost": 0.9},
                thermostats={"follower_entities": ["climate.upstairs"]},
            ),
        )
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "offsets"
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"climate.upstairs": -1.5})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    options = entry.options
    assert options["follower_offsets"] == {"climate.upstairs": -1.5}
    assert options["similar_weather"] == 10 and options["degree_day_base"] == 65
    assert "presence" not in options and "health" not in options
    assert options["presence_entities"] == ["person.sam"]
    assert options["away_heat"] == 62 and options["heat_cost"] == 0.9
    assert options["follower_entities"] == ["climate.upstairs"]
    assert options["heat_minutes"] == 45 and options["filter_hours"] == 300


async def test_options_need_both_away_setpoints(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}, options={"deadband": 3})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], _sections(presence={"presence_entities": ["person.sam"], "away_heat": 62})
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "away_setpoints"}


async def test_options_form_shows_saved_values(hass: HomeAssistant, thermostat: str) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"deadband": 3, "presence_entities": ["person.sam"], "away_heat": 62, "away_cool": 80},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    fields = {str(k): v for k, v in result["data_schema"].schema.items()}
    assert "off_fallback_temperature" not in fields
    for name in ("health", "heat_cool", "presence", "windows", "energy", "learning", "thermostats"):
        assert name in fields
    presence = {str(k): k for k in fields["presence"].schema.schema}
    assert presence["away_heat"].description == {"suggested_value": 62}
    assert presence["presence_entities"].description == {"suggested_value": ["person.sam"]}


async def test_window_options_and_fallback_validation(
    hass: HomeAssistant, thermostat: str
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    state = hass.states.get(SOURCE)
    hass.states.async_set(SOURCE, state.state, {**state.attributes, "hvac_modes": ["heat"]})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"cooling_enabled": False},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    form = _sections(
        windows={
            "window_entities": ["binary_sensor.kitchen_window"],
            "window_open_delay": 1.5,
            "window_delay": 2.5,
            "window_unavailable_behavior": "open",
        },
    )
    form["cooling_enabled"] = False
    form.pop("deadband")
    form.pop("heat_cool")
    form["health"].pop("cool_minutes")
    form["presence"].pop("away_cool", None)
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"off_fallback_temperature": "window_off_required"}
    form["off_fallback_temperature"] = 45
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["window_entities"] == ["binary_sensor.kitchen_window"]
    assert entry.options["window_open_delay"] == 1.5
    assert entry.options["window_delay"] == 2.5
    assert entry.options["window_unavailable_behavior"] == "open"


async def test_options_show_fallback_only_without_native_off(
    hass: HomeAssistant, thermostat: str
) -> None:
    state = hass.states.get(SOURCE)
    hass.states.async_set(SOURCE, state.state, {**state.attributes, "hvac_modes": ["heat"]})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"cooling_enabled": False},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    fields = {str(k): v for k, v in result["data_schema"].schema.items()}
    assert "off_fallback_temperature" in fields


async def test_options_show_fallback_when_a_follower_has_no_off(
    hass: HomeAssistant, thermostat: str
) -> None:
    hass.states.async_set("climate.upstairs", "heat", {"hvac_modes": ["heat"]})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"follower_entities": ["climate.upstairs"]},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    fields = {str(k): v for k, v in result["data_schema"].schema.items()}
    assert "off_fallback_temperature" in fields


async def test_options_preserve_hidden_fallback_with_native_off(
    hass: HomeAssistant, thermostat: str
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"off_fallback_temperature": 45},
    )
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(result["flow_id"], _sections())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["off_fallback_temperature"] == 45


async def test_heat_only_options_hide_and_preserve_cooling(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"cooling_enabled": False, "deadband": 3, "cool_minutes": 60, "away_cool": 80},
    )
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        fields = {str(k): v for k, v in result["data_schema"].schema.items()}
        assert "deadband" not in fields and "heat_cool" not in fields
        assert "cool_minutes" not in {str(k) for k in fields["health"].schema.schema}
        assert "away_cool" not in {str(k) for k in fields["presence"].schema.schema}
        form = {
            "cooling_enabled": False,
            "hold_default": "next_period",
            "health": {"heat_minutes": 45, "min_progress": 1, "wrong_way": 0.8, "trend_drop": 25},
            "presence": {"away_delay": 10},
            "windows": {"window_delay": 2, "window_unavailable_behavior": "last_known"},
            "energy": {"filter_hours": 300, "similar_weather": 10, "degree_day_base": 65},
            "learning": {"early_start_max": 0, "suggestions": True},
            "thermostats": {},
        }
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["deadband"] == 3 and entry.options["cool_minutes"] == 60
    assert entry.options["away_cool"] == 80


async def test_away_setpoints_in_celsius(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = METRIC_SYSTEM
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}, options={"deadband": 1.5})
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            _sections(presence={"presence_entities": ["person.sam"], "away_heat": 16, "away_cool": 28}),
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["away_heat"] == 16 and entry.options["away_cool"] == 28


async def test_options_without_followers_drop_offsets(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"deadband": 3, "follower_entities": ["climate.upstairs"], "follower_offsets": {"climate.upstairs": -1}},
    )
    entry.add_to_hass(hass)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        form = _sections(energy={"similar_weather": 8, "degree_day_base": 60})
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "follower_offsets" not in entry.options and not entry.options.get("follower_entities")
    assert entry.options["similar_weather"] == 8 and entry.options["degree_day_base"] == 60


async def test_followers_cannot_be_comfort_thermostats(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}, options={"deadband": 3})
    entry.add_to_hass(hass)
    comfort = er.async_get(hass).async_get_or_create("climate", DOMAIN, "other_climate", suggested_object_id="upstairs_comfort")
    hass.states.async_set(comfort.entity_id, "heat_cool", {"hvac_modes": ["off", "heat_cool"]})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    fields = {str(k): v for k, v in result["data_schema"].schema.items()}
    selector = fields["thermostats"].schema.schema
    followers = next(v for k, v in selector.items() if str(k) == "follower_entities")
    assert comfort.entity_id in followers.config["exclude_entities"]
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], _sections(thermostats={"follower_entities": [comfort.entity_id]})
        )


async def test_options_error_redraw_keeps_hidden_cooling_values(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"cooling_enabled": False, "deadband": 2, "cool_minutes": 90, "changeover_margin": 2.5},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # Cooling is switched on in the same submit that fails (presence without any away set point).
    form = _sections(presence={"presence_entities": ["person.sam"]})
    for key in ("deadband", "heat_cool"):
        form.pop(key)
    form["health"].pop("cool_minutes")
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["errors"] == {"base": "away_setpoints"}
    # The redrawn form offers the saved values, not the defaults.
    fields = {str(k): k for k in result["data_schema"].schema}
    assert fields["deadband"].default() == 2
    sec = {str(k): v for k, v in result["data_schema"].schema.items()}["heat_cool"]
    margin = {str(k): k for k in sec.schema.schema}["changeover_margin"]
    assert margin.default() == 2.5
    form = _sections(presence={"presence_entities": ["person.sam"], "away_heat": 62, "away_cool": 80})
    form["deadband"] = 2
    form["heat_cool"] = {**form["heat_cool"], "changeover_margin": 2.5}
    form["health"]["cool_minutes"] = 90
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["deadband"] == 2 and entry.options["cool_minutes"] == 90
    assert entry.options["changeover_margin"] == 2.5


async def test_options_added_follower_keeps_hidden_fallback(hass: HomeAssistant, thermostat: str) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    hass.states.async_set("climate.upstairs", "heat", {"hvac_modes": ["heat"]})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SOURCE,
        data={"climate_entity": SOURCE},
        options={"deadband": 3, "off_fallback_temperature": 50},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    fields = {str(k) for k in result["data_schema"].schema}
    assert "off_fallback_temperature" not in fields
    # A follower with no Off is added, windows are set, and the form fails on something else.
    form = _sections(
        thermostats={"follower_entities": ["climate.upstairs"]},
        windows={"window_entities": ["binary_sensor.kitchen_window"]},
        presence={"presence_entities": ["person.sam"]},
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    # The saved fallback counts: no window_off_required, and the redrawn form is prefilled with it.
    assert result["errors"] == {"base": "away_setpoints"}
    fallback = {str(k): k for k in result["data_schema"].schema}["off_fallback_temperature"]
    assert fallback.description == {"suggested_value": 50}


async def test_reconfigure_points_the_entry_at_another_thermostat(hass: HomeAssistant, thermostat: str) -> None:
    hass.states.async_set("climate.attic", "heat", {"hvac_modes": ["off", "heat", "cool"], "min_temp": 45, "max_temp": 95})
    week = [[{"start": 0, "heat": 68, "cool": 74, "label": "Home"}] for _ in range(7)]
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Hallway Comfort",
        unique_id=SOURCE,
        data={"climate_entity": SOURCE, "climate_registry_id": "dead-id", "initial_schedule": week},
        options={"deadband": 3, "follower_entities": ["climate.attic", "climate.den"], "follower_offsets": {"climate.attic": -1, "climate.den": 2}},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": "climate.attic"})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.unique_id == "climate.attic" and entry.title == "Hallway Comfort"
    assert entry.data["climate_entity"] == "climate.attic" and entry.data["initial_schedule"] == week
    assert "climate_registry_id" not in entry.data  # climate.attic is not in the entity registry
    assert entry.options["deadband"] == 3
    assert entry.options["follower_entities"] == ["climate.den"] and entry.options["follower_offsets"] == {"climate.den": 2}


async def test_reconfigure_aborts_when_another_entry_has_the_thermostat(hass: HomeAssistant, thermostat: str) -> None:
    hass.states.async_set("climate.attic", "heat", {"hvac_modes": ["off", "heat"]})
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE}, options={"deadband": 3})
    entry.add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id="climate.attic", data={"climate_entity": "climate.attic"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"climate_entity": "climate.attic"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.unique_id == SOURCE and entry.data["climate_entity"] == SOURCE


async def test_external_temperature_options(hass: HomeAssistant, thermostat: str) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=SOURCE, data={"climate_entity": SOURCE})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    pair = {"room_temperature_sensor": "sensor.room"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], _sections(thermostats=pair))
    assert result["errors"]["base"] == "temperature_pair"
    pair["external_temperature_input"] = "number.external"
    result = await hass.config_entries.options.async_configure(result["flow_id"], _sections(thermostats=pair))
    assert result["data"].items() >= pair.items()


async def test_external_temperature_device(hass: HomeAssistant) -> None:
    from custom_components.comfort_schedule.config_flow import valid_input

    registry = er.async_get(hass)
    from homeassistant.helpers import device_registry as dr

    entry = MockConfigEntry(domain="shelly")
    entry.add_to_hass(hass)
    devices = {
        room: dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("shelly", room)}
        ).id
        for room in ("living", "bath")
    }
    climate = registry.async_get_or_create("climate", "shelly", "trv", device_id=devices["living"])
    for device, key, expected in (
        ("living", "external_temperature", True),
        ("bath", "external_temperature", False),
        ("living", "offset", False),
    ):
        number = registry.async_get_or_create(
            "number", "shelly", device + key, device_id=devices[device], translation_key=key
        )
        assert valid_input(hass, climate.entity_id, number.entity_id) is expected
        if expected:
            expected_input = number.entity_id

    entry = MockConfigEntry(domain=DOMAIN, unique_id=climate.entity_id, data={"climate_entity": climate.entity_id})
    entry.add_to_hass(hass)
    for enabled in (True, False):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        section = result["data_schema"].schema["thermostats"]
        assert "external_temperature_input" not in section.schema.schema
        fields = {"room_temperature_sensor": "sensor.room"} if enabled else {}
        result = await hass.config_entries.options.async_configure(result["flow_id"], _sections(thermostats=fields))
        assert result["type"] is FlowResultType.CREATE_ENTRY
        if enabled:
            assert result["data"]["external_temperature_input"] == expected_input
        else:
            assert "external_temperature_input" not in result["data"]
