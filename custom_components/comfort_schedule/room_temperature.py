"""Feed a TRV's external measurement input independently of scheduled targets."""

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


def async_start_forwarding(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Refresh even unchanged readings, but never replay a stale measurement."""
    sensor = entry.options.get(CONF_ROOM_SENSOR)
    target = entry.options.get(CONF_TRV_INPUT)
    if not sensor or not target:
        return

    active = True
    failed = False

    def stop() -> None:
        nonlocal active
        active = False

    async def send(event=None) -> None:
        nonlocal failed
        src = hass.states.get(sensor)
        dst = hass.states.get(target)
        # Some write-only inputs always report unknown, even after a successful write.
        if (not active or not src or not dst or dst.state == "unavailable"
                or src.attributes.get("restored") or dst.attributes.get("restored")
                or dt_util.utcnow() - src.last_reported > MAX_AGE):
            return
        if not valid_input(hass, entry.data[CONF_CLIMATE], target):
            return
        try:
            unit = dst.attributes["unit_of_measurement"]
            value = TemperatureConverter.convert(
                float(src.state), src.attributes["unit_of_measurement"], unit
            )
            low, high = float(dst.attributes["min"]), float(dst.attributes["max"])
            step = float(dst.attributes["step"])
            if not isfinite(value) or not low <= value <= high or not isfinite(step) or step <= 0:
                return
            value = round(low + round((value - low) / step) * step, 6)
            if not low <= value <= high:
                return
        except (KeyError, TypeError, ValueError, OverflowError, HomeAssistantError):
            return
        try:
            await hass.services.async_call(
                "number", "set_value", {"entity_id": target, "value": value}, blocking=True
            )
            failed = False
        except HomeAssistantError as err:
            if not failed:
                _LOGGER.warning("Cannot send room temperature to %s, will retry: %s", target, err)
            failed = True

    entry.async_on_unload(stop)
    entry.async_on_unload(async_track_state_change_event(hass, [sensor], send))
    entry.async_on_unload(async_track_time_interval(hass, send, REFRESH))
    hass.async_create_task(send())
