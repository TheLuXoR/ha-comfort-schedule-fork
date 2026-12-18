"""Diagnostics download: settings, schedule and recent state, without who is home."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.core import HomeAssistant

from . import ComfortConfigEntry
from .const import CONF_AWAY_COOL, CONF_AWAY_HEAT, CONF_NOTIFY, CONF_PRESENCE, CONF_ROOM_SENSOR, CONF_TRV_INPUT, CONF_WINDOWS
from .schedule import week_to_json

TO_REDACT = {CONF_ROOM_SENSOR, CONF_TRV_INPUT, CONF_PRESENCE, CONF_NOTIFY, CONF_WINDOWS, CONF_AWAY_HEAT, CONF_AWAY_COOL}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ComfortConfigEntry) -> dict[str, Any]:
    c = entry.runtime_data
    state = c.source_state()
    window = c.window_info()
    # Whether the house is empty is who is home, too. With presence set up, showing the
    # marker only during Away would give it away, so hide these whenever it is set up.
    status = c.status()
    desired = c.desired()
    if entry.options.get(CONF_PRESENCE):
        status = REDACTED
        if desired is not None:
            desired = REDACTED
    return {
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "source": {
            "entity_id": c.source,
            "state": state.state if state else None,
            "attributes": dict(state.attributes) if state else None,
            "native_heat_cool": c.uses_native_heat_cool(),
            "can_switch_heat_cool": c.can_emulate(),
        },
        "cooling_enabled": c.cooling_enabled,
        "virtual_off": c.virtual_off,
        "off_fallback_temperature": c.off_fallback_temperature,
        "followers": {
            e: (s.state if (s := hass.states.get(e)) else None) for e in c.followers
        },
        "status": status,
        "desired": desired,
        "emulating": c.emulating,
        "schedule_enabled": c.schedule_enabled,
        "schedule": week_to_json(c.week),
        "hold": c.hold.as_dict() if c.hold else None,
        "vacation": c.vacation_dict(),
        "early_start": c.early_info(),
        "cold_snap": c.cold_snap_info(),
        "window": async_redact_data(window, {"contacts", "open_contacts", "unavailable_contacts"}) if window else None,
        "outdoor_temperature": c.outdoor_temp(),
        "health": {**c.health.as_dict(), **c.health.problem_detail},
        "slowdown": c.trend,
        "learning": c.learning.summary(c.outdoor_temp()),
        "filter": {"hours": c.filter_used_hours(), "since": c.filter_since, "notified": c.filter_notified},
        "runtime": {"heat": c.runtime.summary("heat"), "cool": c.runtime.summary("cool"), "compare": c.runtime.compare()},
        "last_run": c.runtime.last_run,
        "recent_writes": list(c.write_log),
        "suggestions": c.current_suggestions(),
        "manual_changes_logged": len(c.suggestions.log),
    }
