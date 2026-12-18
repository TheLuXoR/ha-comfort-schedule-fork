"""The integration set up in a real Home Assistant: entities, services, diagnostics."""

from __future__ import annotations

from datetime import datetime, timedelta
import importlib
import logging

import pytest

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.comfort_schedule import climate
from custom_components.comfort_schedule.const import DOMAIN
from custom_components.comfort_schedule.diagnostics import async_get_config_entry_diagnostics
from custom_components.comfort_schedule.schedule import Period, next_change

from .conftest import SOURCE

WEEK = [[{"start": 0, "heat": 68, "cool": 74, "label": "Home"}] for _ in range(7)]


@pytest.fixture
async def entry(hass: HomeAssistant, thermostat: str) -> MockConfigEntry:
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Hallway Comfort",
        unique_id=SOURCE,
        data={"climate_entity": SOURCE, "initial_schedule": WEEK},
        options={"deadband": 3, "presence_entities": ["person.sam"], "away_heat": 62, "away_cool": 80},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _entity(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        {"climate": "climate", "filter_changed": "button", "filter_due": "binary_sensor",
         "hvac_problem": "binary_sensor", "schedule": "switch", "away": "switch"}.get(key, "sensor"),
        DOMAIN,
        f"{entry.entry_id}_{key}",
    )
    assert entity_id, key
    return entity_id


async def test_setup_creates_entities(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    for key in ("climate", "period", "run_time", "heat_runtime_today", "cool_runtime_today", "filter_runtime",
                "filter_changed", "filter_due", "hvac_problem", "schedule"):
        assert hass.states.get(_entity(hass, entry, key)) is not None, key
    climate = hass.states.get(_entity(hass, entry, "climate"))
    assert climate.attributes["status"] == "schedule"
    assert climate.attributes["presence"] is True
    assert "heat_cool" in climate.attributes["hvac_modes"]  # switched by us: the thermostat has Heat and Cool only
    for service in ("set_vacation", "cancel_vacation", "filter_changed", "apply_suggestion", "dismiss_suggestion", "resume_window_pause"):
        assert hass.services.has_service(DOMAIN, service), service


async def test_climate_temperatures_use_the_current_api(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Home Assistant 2026.11 warns, when the class is defined, about the old temperature members."""
    with caplog.at_level(logging.WARNING):
        importlib.reload(climate)
    assert "provides the deprecated" not in caplog.text
    state = hass.states.get(_entity(hass, entry, "climate"))
    assert state.attributes["current_temperature"] == 69
    assert state.attributes["temperature"] == 68  # the Home block's heat set point, in Heat


async def test_multiple_thermostats_keep_schedule_and_health_data_isolated(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Every wrapper exposes only its own source, schedule and health state."""
    entries = [entry]
    for suffix, label, temperature in (("bedroom", "Sleep", 65), ("office", "Work", 71)):
        source = f"climate.{suffix}"
        hass.states.async_set(
            source,
            "heat",
            {
                "friendly_name": f"{suffix.title()} TRV",
                "hvac_modes": ["off", "heat"],
                "hvac_action": "idle",
                "current_temperature": temperature,
                "temperature": temperature,
                "min_temp": 45,
                "max_temp": 95,
            },
        )
        week = [[{"start": 0, "heat": temperature, "cool": 95, "label": label}] for _ in range(7)]
        extra = MockConfigEntry(
            domain=DOMAIN,
            title=f"{suffix.title()} Comfort",
            unique_id=source,
            data={"climate_entity": source, "initial_schedule": week},
            options={"cooling_enabled": False},
        )
        extra.add_to_hass(hass)
        assert await hass.config_entries.async_setup(extra.entry_id)
        entries.append(extra)
    await hass.async_block_till_done()

    wrappers = [hass.states.get(_entity(hass, item, "climate")) for item in entries]
    assert [state.attributes["source_entity"] for state in wrappers] == [
        SOURCE,
        "climate.bedroom",
        "climate.office",
    ]
    assert [state.attributes["schedule"][0][0]["label"] for state in wrappers] == [
        "Home",
        "Sleep",
        "Work",
    ]

    # Feed different live activity into each source. The health payload on one wrapper must
    # never be sourced from the first configured thermostat.
    hallway_attrs = dict(hass.states.get(SOURCE).attributes)
    bedroom_attrs = dict(hass.states.get("climate.bedroom").attributes)
    office_attrs = dict(hass.states.get("climate.office").attributes)
    hass.states.async_set(SOURCE, "cool", {**hallway_attrs, "hvac_action": "cooling"})
    hass.states.async_set("climate.bedroom", "heat", {**bedroom_attrs, "hvac_action": "heating"})
    hass.states.async_set("climate.office", "heat", {**office_attrs, "hvac_action": "idle"})
    await hass.async_block_till_done()
    wrappers = [hass.states.get(_entity(hass, item, "climate")) for item in entries]
    assert [state.attributes["health"]["action"] for state in wrappers] == [
        "cooling",
        "heating",
        None,
    ]


async def test_window_contact_pause_and_manual_resume(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.kitchen_window"
    follower = "climate.kitchen_radiator"
    hass.states.async_set(contact, "off", {"friendly_name": "Kitchen window"})
    hass.states.async_set(
        follower,
        "heat",
        {
            "hvac_modes": ["off", "heat"],
            "hvac_action": "idle",
            "current_temperature": 69,
            "temperature": 68,
            "min_temp": 45,
            "max_temp": 95,
        },
    )
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 2,
            "window_unavailable_behavior": "last_known",
            "follower_entities": [follower],
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")

    hass.states.async_set(contact, "on", {"friendly_name": "Kitchen window"})
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.state == "off"
    assert state.attributes["status"] == "window_open"
    assert state.attributes["window"]["open_contacts"] == [contact]
    assert hass.states.get(_entity(hass, entry, "period")).state == "Window open"
    assert any(write.get("hvac_mode") == "off" for write in entry.runtime_data.write_log)
    assert any(
        write.get("entity_id") == follower and write.get("hvac_mode") == "off"
        for write in entry.runtime_data.write_log
    )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "resume_window_pause", {"entity_id": climate}, blocking=True
        )

    hass.states.async_set(contact, "off", {"friendly_name": "Kitchen window"})
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "window_delay"
    assert state.attributes["window"]["resume_at"] is not None
    assert hass.states.get(_entity(hass, entry, "period")).state == "Window pause"

    await hass.services.async_call(
        DOMAIN, "resume_window_pause", {"entity_id": climate}, blocking=True
    )
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "schedule"
    assert state.attributes["window"]["phase"] is None


async def test_window_unavailable_behaviors(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.missing_window"
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 0,
            "window_unavailable_behavior": "open",
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")
    assert hass.states.get(climate).attributes["status"] == "window_open"

    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, "window_unavailable_behavior": "closed"},
    )
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "schedule"

    hass.config_entries.async_update_entry(
        entry,
        options={**entry.options, "window_unavailable_behavior": "last_known"},
    )
    await hass.async_block_till_done()
    # No last known value is deliberately treated as closed.
    assert hass.states.get(climate).attributes["status"] == "schedule"
    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "window_open"
    hass.states.async_set(contact, "unknown")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "window_open"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "window_open"
    assert state.attributes["window"]["unavailable_contacts"] == [contact]

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "schedule"


async def test_window_delay_restarts_and_expires(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.bedroom_window"
    second_contact = "binary_sensor.bedroom_balcony_door"
    hass.states.async_set(contact, "off")
    hass.states.async_set(second_contact, "off")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact, second_contact],
            "window_delay": 2,
            "window_unavailable_behavior": "last_known",
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")

    hass.states.async_set(contact, "on")
    hass.states.async_set(second_contact, "on")
    await hass.async_block_till_done()
    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "window_open"
    assert hass.states.get(climate).attributes["window"]["open_contacts"] == [
        second_contact
    ]
    hass.states.async_set(second_contact, "off")
    await hass.async_block_till_done()
    first_resume = entry.runtime_data._window_resume_at
    assert first_resume is not None
    assert hass.states.get(climate).attributes["status"] == "window_delay"

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    assert entry.runtime_data._window_resume_at is None
    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    second_resume = entry.runtime_data._window_resume_at
    assert second_resume is not None and second_resume >= first_resume

    async_fire_time_changed(hass, second_resume + timedelta(seconds=1))
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "schedule"


async def test_window_open_delay_waits_before_pausing(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.den_window"
    hass.states.async_set(contact, "off")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 0,
            "window_open_delay": 2,
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")

    def off_writes() -> list:
        return [w for w in entry.runtime_data.write_log if w.get("hvac_mode") == "off"]

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "schedule"
    assert state.attributes["window"]["phase"] == "pending"
    assert state.attributes["window"]["pause_at"] is not None
    assert not off_writes()

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["window"]["phase"] is None
    assert not off_writes()

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    pause_at = entry.runtime_data._window_pause_at
    assert pause_at is not None and not off_writes()
    async_fire_time_changed(hass, pause_at + timedelta(seconds=1))
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "window_open"
    assert state.attributes["window"]["pause_at"] is None
    assert off_writes()


async def test_window_pause_keeps_hold_and_defers_fan_change(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.office_window"
    fan_calls = async_mock_service(hass, "climate", "set_fan_mode")
    source = hass.states.get(SOURCE)
    hass.states.async_set(
        SOURCE,
        source.state,
        {**source.attributes, "fan_mode": "auto", "fan_modes": ["auto", "boost"]},
    )
    hass.states.async_set(contact, "off")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 0,
            "window_unavailable_behavior": "last_known",
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN,
        "set_hold",
        {"entity_id": climate, "heat": 72, "cool": 78, "duration": "indefinite"},
        blocking=True,
    )
    await entry.runtime_data.async_set_fan("boost")
    assert fan_calls == []
    assert entry.runtime_data._window_restore["fan"] == "boost"
    assert hass.states.get(climate).attributes["status"] == "window_open"

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "hold"
    assert state.attributes["heat_setpoint"] == 72
    assert len(fan_calls) == 1 and fan_calls[0].data["fan_mode"] == "boost"


async def test_window_pause_survives_reload_and_removal_restores_paused_state(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.lounge_window"
    hass.states.async_set(contact, "off")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 2,
            "window_unavailable_behavior": "last_known",
        },
    )
    await hass.async_block_till_done()
    climate = _entity(hass, entry, "climate")
    await hass.services.async_call(
        DOMAIN, "pause_schedule", {"entity_id": climate}, blocking=True
    )

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "window_open"

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    resume_at = hass.states.get(climate).attributes["window"]["resume_at"]
    assert resume_at
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "window_delay"
    assert state.attributes["window"]["resume_at"] == resume_at

    options = dict(entry.options)
    for key in ("window_entities", "window_delay", "window_unavailable_behavior"):
        options.pop(key, None)
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "paused"
    assert state.attributes["window"] is None


async def test_window_resume_applies_new_off_block_with_virtual_off(
    hass: HomeAssistant,
) -> None:
    contact = "binary_sensor.nursery_window"
    hass.states.async_set(
        SOURCE,
        "heat",
        {
            "friendly_name": "Nursery TRV",
            "hvac_modes": ["heat"],
            "hvac_action": "idle",
            "current_temperature": 69,
            "temperature": 68,
            "min_temp": 45,
            "max_temp": 95,
        },
    )
    hass.states.async_set(contact, "off")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    heat_week = [
        [{"start": 0, "heat": 68, "cool": 95, "label": "Home", "mode": "heat"}]
        for _ in range(7)
    ]
    window_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Nursery Comfort",
        unique_id=SOURCE,
        data={"climate_entity": SOURCE, "initial_schedule": heat_week},
        options={
            "cooling_enabled": False,
            "off_fallback_temperature": 45,
            "window_entities": [contact],
            "window_delay": 0,
            "window_unavailable_behavior": "last_known",
        },
    )
    window_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(window_entry.entry_id)
    await hass.async_block_till_done()
    climate = _entity(hass, window_entry, "climate")

    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    off_week = [
        [{"start": 0, "heat": 68, "label": "Night", "mode": "off"}]
        for _ in range(7)
    ]
    await hass.services.async_call(
        DOMAIN,
        "set_schedule",
        {"entity_id": climate, "schedule": off_week},
        blocking=True,
    )
    assert not window_entry.runtime_data.virtual_off

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.state == "off"
    assert state.attributes["status"] == "schedule"
    assert window_entry.runtime_data.virtual_off


async def _window_options(hass: HomeAssistant, entry: MockConfigEntry, contact: str) -> dict:
    """Give the entry a window contact (no resume delay); returns the thermostat's attributes."""
    hass.states.async_set(contact, "off")
    hass.config_entries.async_update_entry(
        entry,
        options={
            **entry.options,
            "window_entities": [contact],
            "window_delay": 0,
            "window_unavailable_behavior": "last_known",
        },
    )
    await hass.async_block_till_done()
    return dict(hass.states.get(SOURCE).attributes)


async def test_window_resume_applies_a_block_that_began_during_the_pause_from_off(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.den_window"
    attrs = await _window_options(hass, entry, contact)
    climate = _entity(hass, entry, "climate")
    hass.states.async_set(SOURCE, "off", attrs)  # it was off when the window opened
    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    heat_week = [
        [{"start": 0, "heat": 68, "cool": 74, "label": "Day", "mode": "heat"}] for _ in range(7)
    ]
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": climate, "schedule": heat_week}, blocking=True
    )
    mode_calls = async_mock_service(hass, "climate", "set_hvac_mode")

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert [call.data["hvac_mode"] for call in mode_calls] == ["heat"]


async def test_window_resume_keeps_the_mode_chosen_before_when_no_block_began(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.study_window"
    attrs = await _window_options(hass, entry, contact)
    climate = _entity(hass, entry, "climate")
    heat_week = [
        [{"start": 0, "heat": 68, "cool": 74, "label": "Day", "mode": "heat"}] for _ in range(7)
    ]
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": climate, "schedule": heat_week}, blocking=True
    )
    hass.states.async_set(SOURCE, "cool", attrs)  # picked at the wall after the block began
    await hass.async_block_till_done()
    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "off", attrs)  # held off by the pause
    mode_calls = async_mock_service(hass, "climate", "set_hvac_mode")

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert [call.data["hvac_mode"] for call in mode_calls] == ["cool"]


async def test_window_snapshot_taken_while_unavailable_returns_to_the_last_active_mode(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.attic_window"
    attrs = await _window_options(hass, entry, contact)
    hass.states.async_set(SOURCE, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    assert entry.runtime_data._window_restore["mode"] == "heat"
    hass.states.async_set(SOURCE, "off", attrs)
    await hass.async_block_till_done()
    mode_calls = async_mock_service(hass, "climate", "set_hvac_mode")

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    assert [call.data["hvac_mode"] for call in mode_calls] == ["heat"]


async def test_window_resume_waits_for_an_unavailable_thermostat(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    contact = "binary_sensor.cellar_window"
    attrs = await _window_options(hass, entry, contact)
    hass.states.async_set(contact, "on")
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "off", attrs)  # held off by the pause
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "unavailable")
    await hass.async_block_till_done()
    mode_calls = async_mock_service(hass, "climate", "set_hvac_mode")

    hass.states.async_set(contact, "off")
    await hass.async_block_till_done()
    controller = entry.runtime_data
    assert controller.window_suppressed and controller._window_restore["mode"] == "heat"
    assert mode_calls == []

    hass.states.async_set(SOURCE, "off", attrs)
    await hass.async_block_till_done()
    assert not controller.window_suppressed
    assert [call.data["hvac_mode"] for call in mode_calls] == ["heat"]


async def test_heat_only_virtual_off(hass: HomeAssistant) -> None:
    hass.states.async_set(
        SOURCE,
        "heat",
        {
            "friendly_name": "Shelly Thermostat",
            "hvac_modes": ["heat"],
            "hvac_action": "idle",
            "current_temperature": 69,
            "temperature": 66,
            "min_temp": 45,
            "max_temp": 95,
        },
    )
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")
    heat_week = [[{"start": 0, "heat": 66, "cool": 95, "label": "Home"}] for _ in range(7)]
    heat_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Shelly Comfort",
        unique_id=SOURCE,
        data={"climate_entity": SOURCE, "initial_schedule": heat_week},
        options={"cooling_enabled": False, "off_fallback_temperature": 45},
    )
    heat_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(heat_entry.entry_id)
    await hass.async_block_till_done()
    climate = _entity(hass, heat_entry, "climate")
    state = hass.states.get(climate)
    assert state.attributes["hvac_modes"] == ["off", "heat"]
    assert state.attributes["cooling_enabled"] is False
    assert "cool_setpoint" not in state.attributes and "cool" not in state.attributes["period"]
    assert er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{heat_entry.entry_id}_cool_runtime_today"
    ) is None

    await hass.services.async_call("climate", "turn_off", {"entity_id": climate}, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.state == "off" and state.attributes["virtual_off"] is True
    assert any(write.get("temperature") == 45 for write in heat_entry.runtime_data.write_log)

    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": climate, "temperature": 66}, blocking=True
    )
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.state == "heat" and state.attributes["virtual_off"] is False
    assert state.attributes["hold"]["heat"] == 66
    await hass.services.async_call("climate", "turn_off", {"entity_id": climate}, blocking=True)
    await hass.async_block_till_done()

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "set_hold", {"entity_id": climate, "cool": 70}, blocking=True
        )

    schedule = [[{"start": 0, "heat": 64, "label": "Home"}] for _ in range(7)]
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": climate, "schedule": schedule}, blocking=True
    )
    await hass.async_block_till_done()
    assert "cool" not in hass.states.get(climate).attributes["schedule"][0][0]

    await hass.services.async_call("climate", "turn_on", {"entity_id": climate}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(climate).state == "heat"


async def test_turning_cooling_off_removes_the_cooling_sensor(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_cool_runtime_today"
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    hass.config_entries.async_update_entry(entry, options={**entry.options, "cooling_enabled": False})
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    hass.config_entries.async_update_entry(entry, options={**entry.options, "cooling_enabled": True})
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id)


async def test_vacation_service(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    climate = _entity(hass, entry, "climate")
    end = dt_util.now() + timedelta(days=2)
    await hass.services.async_call(
        DOMAIN, "set_vacation", {"entity_id": climate, "end": end.isoformat(), "heat": 60, "cool": 82}, blocking=True
    )
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state.attributes["status"] == "vacation"
    assert state.attributes["heat_setpoint"] == 60
    assert hass.states.get(_entity(hass, entry, "period")).state == "Vacation"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "set_vacation",
            {"entity_id": climate, "end": (dt_util.now() - timedelta(hours=1)).isoformat(), "heat": 60, "cool": 82},
            blocking=True,
        )
    await hass.services.async_call(DOMAIN, "cancel_vacation", {"entity_id": climate}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "schedule"


async def test_actions_run_while_the_thermostat_is_unavailable(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    climate = _entity(hass, entry, "climate")
    hass.states.async_set(SOURCE, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(climate).state == "unavailable"
    end = dt_util.now() + timedelta(days=2)
    await hass.services.async_call(
        DOMAIN, "set_vacation", {"entity_id": climate, "end": end.isoformat(), "heat": 60, "cool": 82}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.runtime_data.vacation is not None
    await hass.services.async_call(DOMAIN, "cancel_vacation", {"entity_id": climate}, blocking=True)
    assert entry.runtime_data.vacation is None
    # Only Comfort Schedule thermostats are targets.
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "set_hold", {"entity_id": SOURCE, "heat": 60}, blocking=True)


async def test_lone_temperature_while_shown_off_follows_the_mode_that_comes_back(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    climate = _entity(hass, entry, "climate")
    attributes = dict(hass.states.get(SOURCE).attributes)
    hass.states.async_set(SOURCE, "cool", attributes)
    await hass.async_block_till_done()
    hass.states.async_set(SOURCE, "off", attributes)
    await hass.async_block_till_done()
    assert hass.states.get(climate).state == "off"
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": climate, "temperature": 76}, blocking=True
    )
    await hass.async_block_till_done()
    hold = entry.runtime_data.hold
    assert hold is not None and hold.cool == 76 and hold.heat == 68


async def test_set_points_must_be_numbers(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    climate = _entity(hass, entry, "climate")
    calls = (
        (DOMAIN, "set_hold", {"heat": "nan"}),
        ("climate", "set_temperature", {"temperature": "nan"}),
        (DOMAIN, "set_vacation", {"end": (dt_util.now() + timedelta(days=1)).isoformat(), "heat": "inf", "cool": 82}),
    )
    for domain, service, data in calls:
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(domain, service, {"entity_id": climate, **data}, blocking=True)
    assert entry.runtime_data.hold is None
    assert entry.runtime_data.vacation is None


async def test_presence(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    climate = _entity(hass, entry, "climate")
    hass.states.async_set("person.sam", "home")
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "schedule"
    hass.states.async_set("person.sam", "not_home")
    await hass.async_block_till_done()
    controller = entry.runtime_data
    assert not controller.away  # waits for the away delay
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "away"
    assert hass.states.get(_entity(hass, entry, "period")).state == "Away"
    # The Away mode switch: off goes back to the schedule even with nobody home.
    away_switch = _entity(hass, entry, "away")
    assert hass.states.get(away_switch).state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": away_switch}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(away_switch).state == "off"
    assert hass.states.get(climate).attributes["status"] == "schedule"
    assert hass.states.get(climate).attributes["away_enabled"] is False
    await hass.services.async_call("switch", "turn_on", {"entity_id": away_switch}, blocking=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=11))
    await hass.async_block_till_done()
    assert hass.states.get(climate).attributes["status"] == "away"


async def test_filter_button(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    controller = entry.runtime_data
    controller.runtime.filter_seconds = 301 * 3600  # pretend 301 hours have run
    controller._check_filter()
    await hass.async_block_till_done()
    assert hass.states.get(_entity(hass, entry, "filter_due")).state == "on"
    await hass.services.async_call(
        "button", "press", {"entity_id": _entity(hass, entry, "filter_changed")}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(_entity(hass, entry, "filter_due")).state == "off"
    assert float(hass.states.get(_entity(hass, entry, "filter_runtime")).state) == 0


async def test_unknown_suggestion(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "apply_suggestion", {"entity_id": _entity(hass, entry, "climate"), "id": "nope"}, blocking=True
        )


async def test_diagnostics(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["options"]["presence_entities"] == "**REDACTED**"
    assert diag["source"]["entity_id"] == SOURCE
    assert diag["source"]["native_heat_cool"] is False
    assert diag["schedule"][0][0]["label"] == "Home"
    assert diag["options"]["away_heat"] == "**REDACTED**"
    assert isinstance(diag["recent_writes"], list)
    # With presence set up, status is hidden at home too, so the redaction doesn't mark Away.
    home = diag
    assert home["status"] == "**REDACTED**" and home["desired"] == "**REDACTED**"
    entry.runtime_data.away = True  # whether the house is empty is who is home, too
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["status"] == "**REDACTED**" and diag["desired"] == "**REDACTED**"
    assert "away" not in diag


async def test_unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    for issue in (f"filter_due_{entry.entry_id}", f"hvac_slowdown_{entry.entry_id}_heat"):
        ir.async_create_issue(hass, DOMAIN, issue, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="filter_due")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"filter_due_{entry.entry_id}") is None
    assert registry.async_get_issue(DOMAIN, f"hvac_slowdown_{entry.entry_id}_heat") is None


async def test_actions_keep_working_after_another_entry_unloads(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.states.async_set(
        "climate.bedroom",
        "heat",
        {"hvac_modes": ["off", "heat"], "hvac_action": "idle", "current_temperature": 65, "temperature": 65,
         "min_temp": 45, "max_temp": 95},
    )
    extra = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom Comfort",
        unique_id="climate.bedroom",
        data={"climate_entity": "climate.bedroom", "initial_schedule": WEEK},
        options={"cooling_enabled": False},
    )
    extra.add_to_hass(hass)
    assert await hass.config_entries.async_setup(extra.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(extra.entry_id)
    await hass.async_block_till_done()
    end = dt_util.now() + timedelta(days=2)
    await hass.services.async_call(
        DOMAIN, "set_vacation",
        {"entity_id": _entity(hass, entry, "climate"), "end": end.isoformat(), "heat": 60, "cool": 82},
        blocking=True,
    )
    assert entry.runtime_data.vacation is not None
    # The unloaded one is named clearly, and the services are still there with nothing left to run them.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.services.has_service(DOMAIN, "set_vacation")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "cancel_vacation", {"entity_id": _entity(hass, entry, "climate")}, blocking=True
        )


async def test_actions_need_control_permission(
    hass: HomeAssistant, entry: MockConfigEntry, hass_read_only_user
) -> None:
    climate = _entity(hass, entry, "climate")
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "cancel_vacation", {"entity_id": climate}, blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    with pytest.raises(UnknownUser):
        await hass.services.async_call(
            DOMAIN, "cancel_vacation", {"entity_id": climate}, blocking=True,
            context=Context(user_id="no-such-user"),
        )
    # "all" quietly leaves out what the user can't control.
    await hass.services.async_call(
        DOMAIN, "cancel_vacation", {"entity_id": "all"}, blocking=True,
        context=Context(user_id=hass_read_only_user.id),
    )


async def test_reload_keeps_the_runtime_saved_just_before_it(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    today = dt_util.now().date().isoformat()
    entry.runtime_data.runtime.days[today] = {"heat": 123.0, "cool": 0.0}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.runtime.days[today]["heat"] >= 123.0


async def test_next_change_when_the_clocks_go_back(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("America/Chicago")
    tz = dt_util.get_default_time_zone()
    day = [Period(0, 62, 80, "Night"), Period(60, 66, 78, "Early"), Period(90, 68, 76, "Late"), Period(360, 68, 74, "Day")]
    week = [day] * 7
    # Sunday 1 November 2026: 2:00 CDT becomes 1:00 CST, so 1:00 to 2:00 happens twice.
    first_late = datetime(2026, 11, 1, 1, 30, tzinfo=tz)  # 1:30 CDT
    second_early = datetime(2026, 11, 1, 1, 0, fold=1, tzinfo=tz)  # 1:00 CST
    when, period = next_change(week, first_late + timedelta(minutes=1))
    assert (period.label, dt_util.as_utc(when)) == ("Early", dt_util.as_utc(second_early))
    when, period = next_change(week, dt_util.as_utc(second_early) + timedelta(minutes=1))  # (adding to a local time drops fold)
    assert period.label == "Late"
    assert dt_util.as_utc(when) == dt_util.as_utc(datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=tz))
    when, period = next_change(week, datetime(2026, 11, 1, 1, 31, fold=1, tzinfo=tz))
    assert period.label == "Day" and dt_util.as_local(when).hour == 6
    # Spring forward (8 March 2026): 2:00 to 3:00 doesn't happen; nothing fires early.
    spring = [[Period(0, 62, 80, "Night"), Period(150, 68, 76, "Morning")]] * 7
    when, period = next_change(spring, datetime(2026, 3, 8, 1, 0, tzinfo=tz))
    assert period.label == "Morning" and dt_util.as_utc(when) > dt_util.as_utc(datetime(2026, 3, 8, 1, 59, tzinfo=tz))


async def test_renamed_source_thermostat_is_followed(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    source = registry.async_get_or_create("climate", "test", "hallway_uid", suggested_object_id="hallway")
    hass.states.async_set(source.entity_id, "heat", dict(hass.states.get(SOURCE).attributes))
    await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "climate_entity": source.entity_id}, unique_id=source.entity_id
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.data["climate_registry_id"] == source.id  # remembered at setup

    # Renamed while loaded: data and unique id follow, the entry reloads, the schedule is still there.
    new_id = "climate.hall"
    registry.async_update_entity(source.entity_id, new_entity_id=new_id)
    hass.states.async_set(new_id, "heat", dict(hass.states.get(SOURCE).attributes))
    await hass.async_block_till_done()
    assert entry.data["climate_entity"] == new_id and entry.unique_id == new_id
    climate = hass.states.get(_entity(hass, entry, "climate"))
    assert climate.state != "unavailable" and climate.attributes["schedule"][0][0]["label"] == "Home"

    # Renamed while not loaded: setup catches up first.
    await hass.config_entries.async_unload(entry.entry_id)
    registry.async_update_entity(new_id, new_entity_id="climate.hallway_main")
    hass.states.async_set("climate.hallway_main", "heat", dict(hass.states.get(SOURCE).attributes))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.data["climate_entity"] == "climate.hallway_main" and entry.unique_id == "climate.hallway_main"


async def test_external_temperature(hass: HomeAssistant, entry: MockConfigEntry, freezer) -> None:
    calls = async_mock_service(hass, "number", "set_value")
    sensor, target = "sensor.room", "number.external"
    attrs = {"unit_of_measurement": "°F", "device_class": "temperature"}
    hass.states.async_set(sensor, "68", attrs)
    hass.states.async_set(target, "unknown", {
        "unit_of_measurement": "°C", "min": -20, "max": 50, "step": 0.1, "device_class": "temperature"
    })
    hass.config_entries.async_update_entry(entry, options={
        "room_temperature_sensor": sensor, "external_temperature_input": target
    })
    await hass.async_block_till_done()
    assert [dict(c.data) for c in calls] == [{"entity_id": target, "value": 20}]
    controller = entry.runtime_data
    def attrs_now():
        return hass.states.get(controller.climate_entity_id).attributes

    assert attrs_now()["temperature_source"] == sensor
    assert attrs_now()["room_temperature_delivery"] == "sent"
    assert attrs_now()["current_temperature"] == (20 if controller._unit() == "°C" else 68)
    for state in ("unknown", "unavailable", "nan", "300", "70"):
        hass.states.async_set(sensor, state, attrs)
        await hass.async_block_till_done()
    assert [c.data["value"] for c in calls] == [20, 21.1]
    expected = 21.1 if controller._unit() == "°C" else 70
    assert attrs_now()["current_temperature"] == pytest.approx(expected, abs=0.1)
    assert controller.health.last_temp == pytest.approx(expected, abs=0.1)
    for minutes in (5, 31):
        freezer.tick(timedelta(minutes=minutes))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert len(calls) == 3
    assert attrs_now()["temperature_source"] == SOURCE
    assert attrs_now()["room_temperature_delivery"] == "sensor_unavailable"
    assert attrs_now()["current_temperature"] == 69
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_set(sensor, "72", attrs)
    await hass.async_block_till_done()
    assert len(calls) == 3


async def test_room_reading_during_gateway_failure(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    from homeassistant.exceptions import HomeAssistantError

    async def timeout(call):
        raise HomeAssistantError("Gateway timeout")

    hass.services.async_register("number", "set_value", timeout)
    sensor, target = "sensor.room", "number.external"
    attrs = {"unit_of_measurement": hass.config.units.temperature_unit, "device_class": "temperature"}
    hass.states.async_set(sensor, "76", attrs)
    hass.states.async_set(target, "unknown", {**attrs, "min": -50, "max": 100, "step": 0.1})
    hass.config_entries.async_update_entry(entry, options={
        "room_temperature_sensor": sensor, "external_temperature_input": target
    })
    await hass.async_block_till_done()
    controller = entry.runtime_data
    assert controller.room_status == "send_failed"
    assert hass.states.get(controller.climate_entity_id).attributes["current_temperature"] == 76
    assert controller._pick_mode() == "cool"
    hass.services.async_remove("number", "set_value")
    calls = async_mock_service(hass, "number", "set_value")
    hass.states.async_set(sensor, "65", attrs)
    await hass.async_block_till_done()
    assert controller.room_status == "sent"
    assert calls[-1].data["value"] == 65
    assert controller._pick_mode() == "heat"
