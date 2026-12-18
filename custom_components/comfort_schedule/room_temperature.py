"""Feed a TRV's external measurement input independently of scheduled targets."""

from asyncio import Lock
from datetime import timedelta
import logging
from math import isfinite

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .config_flow import valid_input
from .const import CONF_CLIMATE, CONF_ROOM_SENSOR, CONF_TRV_INPUT

_LOGGER = logging.getLogger(__name__)
REFRESH = timedelta(minutes=5)
MAX_AGE = timedelta(minutes=30)


def reading(hass: HomeAssistant, sensor: str, unit: str) -> float | None:
    """Read the same fresh measurement for display, control and forwarding."""
    src = hass.states.get(sensor)
    if (not src or src.attributes.get("restored")
            or dt_util.utcnow() - src.last_reported > MAX_AGE):
        return None
    try:
        value = TemperatureConverter.convert(float(src.state), src.attributes["unit_of_measurement"], unit)
    except (KeyError, TypeError, ValueError, OverflowError, HomeAssistantError):
        return None
    return value if isfinite(value) else None


def async_start_forwarding(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Refresh even unchanged readings, but never replay a stale measurement."""
    sensor = entry.options.get(CONF_ROOM_SENSOR)
    target = entry.options.get(CONF_TRV_INPUT)
    if not sensor or not target:
        return

    active = True
    controller = entry.runtime_data
    lock = Lock()
    pending = False

    def stop() -> None:
        nonlocal active
        active = False

    async def send() -> None:
        dst = hass.states.get(target)
        if not dst or dst.state == "unavailable" or dst.attributes.get("restored"):
            controller.room_status = "input_unavailable"
            return
        if not valid_input(hass, entry.data[CONF_CLIMATE], target):
            controller.room_status = "invalid_input"
            return
        controller.room_status = "invalid_input"
        try:
            value = reading(hass, sensor, dst.attributes["unit_of_measurement"])
            if value is None:
                controller.room_status = "sensor_unavailable"
                return
            low, high = float(dst.attributes["min"]), float(dst.attributes["max"])
            step = float(dst.attributes["step"])
            if not low <= value <= high or not isfinite(step) or step <= 0:
                return
            value = round(low + round((value - low) / step) * step, 6)
            if not low <= value <= high:
                return
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        try:
            await hass.services.async_call(
                "number", "set_value", {"entity_id": target, "value": value}, blocking=True
            )
            controller.room_status = "sent"
        except HomeAssistantError as err:
            controller.room_status = "send_failed"
            _LOGGER.warning("Cannot send room temperature to %s, will retry: %s", target, err)

    async def refresh(event=None) -> None:
        nonlocal pending
        if not active:
            return
        if (state := controller.source_state()) is not None:
            controller.health.update(state)
        controller.async_notify_listeners()
        # A slow gateway may still be processing the previous measurement.
        # Coalesce intervening changes and read the newest value before sending.
        pending = True
        if lock.locked():
            return
        async with lock:
            while active and pending:
                pending = False
                await send()
                if active:
                    controller.async_notify_listeners()

    entry.async_on_unload(stop)
    entry.async_on_unload(async_track_state_change_event(hass, [sensor], refresh))
    entry.async_on_unload(async_track_time_interval(hass, refresh, REFRESH))
    hass.async_create_task(refresh())
