"""Comfort Schedule: weekly heat/cool schedule, set point guard and HVAC health for a thermostat."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ENTITY_MATCH_ALL, ENTITY_MATCH_NONE, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import target as ha_target
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_ROOM_SENSOR,
    ATTR_COOL,
    ATTR_DURATION,
    ATTR_END,
    ATTR_HEAT,
    ATTR_ID,
    ATTR_SCHEDULE,
    ATTR_START,
    DOMAIN,
    FRONTEND_FILE,
    FRONTEND_URL,
    HOLD_CHOICES,
    PLATFORMS,
    SERVICE_APPLY_SUGGESTION,
    SERVICE_CANCEL_VACATION,
    SERVICE_DISMISS_SUGGESTION,
    SERVICE_FILTER_CHANGED,
    SERVICE_PAUSE,
    SERVICE_RESUME,
    SERVICE_RESUME_WINDOW,
    SERVICE_SET_HOLD,
    SERVICE_SET_SCHEDULE,
    SERVICE_SET_VACATION,
    STORAGE_VERSION,
)
from .controller import ComfortController, sync_source_entity

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type ComfortConfigEntry = ConfigEntry[ComfortController]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the Lovelace cards so they load without adding a dashboard resource."""
    frontend_dir = Path(__file__).parent / "frontend"
    js_file = frontend_dir / FRONTEND_FILE
    version = int(await hass.async_add_executor_job(lambda: js_file.stat().st_mtime))
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_URL, str(frontend_dir), cache_headers=False)]
    )
    add_extra_js_url(hass, f"{FRONTEND_URL}/{FRONTEND_FILE}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ComfortConfigEntry) -> bool:
    # A thermostat renamed while we weren't running: move the entry to it before anything reads its id.
    sync_source_entity(hass, entry)
    controller = ComfortController(hass, entry)
    await controller.async_load()
    entry.runtime_data = controller
    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    controller.async_start()
    if entry.options.get(CONF_ROOM_SENSOR):
        from .room_temperature import async_start_forwarding

        async_start_forwarding(hass, entry)
    entry.async_on_unload(controller.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ComfortConfigEntry) -> bool:
    # A reload starts the replacement controller immediately after unloading. Await the save
    # so it cannot read the previous file before the window phase/plan state reaches storage.
    await entry.runtime_data.async_save_now()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Raised again on the next start if they still apply; a disabled entry shouldn't leave them.
        _delete_issues(hass, entry.entry_id)
    return unloaded


def _delete_issues(hass: HomeAssistant, entry_id: str) -> None:
    for issue in ("hvac_problem", "filter_due"):
        ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry_id}")
    for kind in ("heat", "cool"):
        ir.async_delete_issue(hass, DOMAIN, f"hvac_slowdown_{entry_id}_{kind}")


async def async_remove_entry(hass: HomeAssistant, entry: ComfortConfigEntry) -> None:
    """Clean up the saved schedule and any open repair issue."""
    for suffix in ("", ".runtime", ".learning"):
        await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}{suffix}").async_remove()
    _delete_issues(hass, entry.entry_id)


async def _async_options_updated(hass: HomeAssistant, entry: ComfortConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


# ---------------------------------------------------------------------------- services
#
# Targeted at the thermostat entity like any entity service (entity_id, device_id, area_id ...),
# but run here rather than by the entity: HA skips an unavailable entity in an entity service, and
# none of these need the real thermostat to be answering.

type _Handler = Callable[[ComfortController, dict[str, Any]], Awaitable[None]]


async def _set_schedule(controller: ComfortController, data: dict[str, Any]) -> None:
    try:
        await controller.async_set_schedule(data[ATTR_SCHEDULE], data.get("label_colors"))
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def _set_hold(controller: ComfortController, data: dict[str, Any]) -> None:
    heat, cool = data.get(ATTR_HEAT), data.get(ATTR_COOL)
    if not controller.cooling_enabled and cool is not None:
        raise ServiceValidationError("Cooling is disabled for this Comfort Schedule")
    changed = "heat" if heat is not None and cool is None else (
        "cool" if cool is not None and heat is None else None
    )
    try:
        await controller.async_set_hold(heat, cool, changed, data.get(ATTR_DURATION))
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def _resume(controller: ComfortController, data: dict[str, Any]) -> None:
    await controller.async_resume()


async def _resume_window(controller: ComfortController, data: dict[str, Any]) -> None:
    try:
        await controller.async_resume_window_pause()
    except HomeAssistantError as err:
        raise ServiceValidationError(str(err)) from err


async def _pause(controller: ComfortController, data: dict[str, Any]) -> None:
    await controller.async_pause()


async def _set_vacation(controller: ComfortController, data: dict[str, Any]) -> None:
    end: datetime = data[ATTR_END]
    heat: float = data[ATTR_HEAT]
    cool: float | None = data.get(ATTR_COOL)
    try:
        if controller.cooling_enabled and cool is None:
            raise ValueError("A cooling set point is required while cooling is enabled")
        if cool is None:
            cool = controller.setpoints()[1]
        await controller.async_set_vacation(end, heat, cool, data.get(ATTR_START))
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def _cancel_vacation(controller: ComfortController, data: dict[str, Any]) -> None:
    await controller.async_cancel_vacation()


async def _filter_changed(controller: ComfortController, data: dict[str, Any]) -> None:
    await controller.async_filter_changed()


async def _apply_suggestion(controller: ComfortController, data: dict[str, Any]) -> None:
    try:
        await controller.async_apply_suggestion(data[ATTR_ID])
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def _dismiss_suggestion(controller: ComfortController, data: dict[str, Any]) -> None:
    await controller.async_dismiss_suggestion(data[ATTR_ID])


_SERVICES: dict[str, tuple[dict[Any, Any], _Handler]] = {
    SERVICE_SET_SCHEDULE: (
        {
            vol.Required(ATTR_SCHEDULE): vol.All(list, vol.Length(min=7, max=7)),
            vol.Optional("label_colors"): dict,
        },
        _set_schedule,
    ),
    SERVICE_SET_HOLD: (
        {
            vol.Optional(ATTR_HEAT): vol.Coerce(float),
            vol.Optional(ATTR_COOL): vol.Coerce(float),
            vol.Optional(ATTR_DURATION): vol.Any(
                vol.In(HOLD_CHOICES), vol.All(vol.Coerce(int), vol.Range(min=1, max=10080))
            ),
        },
        _set_hold,
    ),
    SERVICE_RESUME: ({}, _resume),
    SERVICE_RESUME_WINDOW: ({}, _resume_window),
    SERVICE_PAUSE: ({}, _pause),
    SERVICE_SET_VACATION: (
        {
            vol.Optional(ATTR_START): cv.datetime,
            vol.Required(ATTR_END): cv.datetime,
            vol.Required(ATTR_HEAT): vol.Coerce(float),
            vol.Optional(ATTR_COOL): vol.Coerce(float),
        },
        _set_vacation,
    ),
    SERVICE_CANCEL_VACATION: ({}, _cancel_vacation),
    SERVICE_FILTER_CHANGED: ({}, _filter_changed),
    SERVICE_APPLY_SUGGESTION: ({vol.Required(ATTR_ID): cv.string}, _apply_suggestion),
    SERVICE_DISMISS_SUGGESTION: ({vol.Required(ATTR_ID): cv.string}, _dismiss_suggestion),
}


async def _target_controllers(call: ServiceCall) -> list[ComfortController]:
    """The controllers of the Comfort Schedule thermostats the call targets, loaded or not answering."""
    hass = call.hass
    entity_ids = call.data.get(ATTR_ENTITY_ID)
    if entity_ids == ENTITY_MATCH_NONE:
        return []
    # Like an entity service: the calling user needs control permission on every thermostat targeted.
    entity_perms = None
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        entity_perms = user.permissions.check_entity
    registry = er.async_get(hass)
    found: dict[str, ComfortController] = {}
    if entity_ids == ENTITY_MATCH_ALL:
        # Every loaded thermostat the user may control.
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is not ConfigEntryState.LOADED:
                continue
            for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
                if reg_entry.domain == Platform.CLIMATE and (
                    entity_perms is None or entity_perms(reg_entry.entity_id, POLICY_CONTROL)
                ):
                    found[entry.entry_id] = entry.runtime_data
        return list(found.values())
    selected = ha_target.async_extract_referenced_entity_ids(hass, ha_target.TargetSelection(call.data))
    # Named entities must be ours; the ones that only came in through a device or area are skipped.
    for entity_id, named in [(e, True) for e in sorted(selected.referenced)] + [
        (e, False) for e in sorted(selected.indirectly_referenced)
    ]:
        reg_entry = registry.async_get(entity_id)
        if reg_entry is None or reg_entry.platform != DOMAIN or reg_entry.domain != Platform.CLIMATE:
            if named:
                raise ServiceValidationError(f"{entity_id} is not a Comfort Schedule thermostat")
            continue
        entry = hass.config_entries.async_get_entry(reg_entry.config_entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            if named:
                raise ServiceValidationError(f"{entity_id} is not loaded")
            continue
        if entity_perms is not None and not entity_perms(entity_id, POLICY_CONTROL):
            raise Unauthorized(context=call.context, entity_id=entity_id, permission=POLICY_CONTROL)
        found[entry.entry_id] = entry.runtime_data
    return list(found.values())


def _async_register_services(hass: HomeAssistant) -> None:
    # Registered once and kept for the life of Home Assistant: unloading an entry (or a reload in
    # progress) must not take them away from the others. A call that targets nothing loaded fails clearly.
    if hass.services.has_service(DOMAIN, SERVICE_SET_HOLD):
        return
    for name, (fields, handler) in _SERVICES.items():

        async def call(service_call: ServiceCall, handler: _Handler = handler) -> None:
            for controller in await _target_controllers(service_call):
                await handler(controller, service_call.data)

        hass.services.async_register(DOMAIN, name, call, schema=cv.make_entity_service_schema(fields))
