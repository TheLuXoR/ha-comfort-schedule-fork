"""The brain: decides what the thermostat should be set to and keeps it there."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import math
import re
from typing import Any

from homeassistant.components.climate import (
    ATTR_CURRENT_TEMPERATURE,
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ATTR_TARGET_TEMP_STEP,
    DOMAIN as CLIMATE_DOMAIN,
    ClimateEntityFeature,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    EVENT_CORE_CONFIG_UPDATE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event,
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AWAY_COOL,
    CONF_AWAY_DELAY,
    CONF_AWAY_HEAT,
    CONF_CHANGEOVER_MARGIN,
    CONF_CHANGEOVER_MINUTES,
    CONF_CLIMATE,
    CONF_CLIMATE_REGISTRY_ID,
    CONF_COLD_SNAP_BELOW,
    CONF_COLD_SNAP_SETBACK,
    CONF_COOL_COST,
    CONF_COOLING_ENABLED,
    CONF_EARLY_START,
    CONF_FILTER_HOURS,
    CONF_DEGREE_DAY_BASE,
    CONF_FOLLOWER_OFFSETS,
    CONF_FOLLOWERS,
    CONF_SIMILAR_WEATHER,
    CONF_FORCE_EMULATION,
    CONF_COOL_MINUTES,
    CONF_DEADBAND,
    CONF_HEALTH_WARNINGS,
    CONF_HEAT_COST,
    CONF_HEAT_MINUTES,
    CONF_HOLD_DEFAULT,
    CONF_INITIAL_SCHEDULE,
    CONF_SOURCE_CHANGED,
    CONF_MIN_PROGRESS,
    CONF_NOTIFY,
    CONF_OFF_FALLBACK,
    CONF_OUTDOOR,
    CONF_PRESENCE,
    CONF_SUGGESTIONS,
    CONF_TREND_DROP,
    CONF_WRONG_WAY,
    CONF_ROOM_SENSOR,
    CONF_WINDOWS,
    CONF_WINDOW_DELAY,
    CONF_WINDOW_OPEN_DELAY,
    CONF_WINDOW_UNAVAILABLE,
    DEFAULT_AWAY_DELAY,
    DEFAULT_CHANGEOVER_MARGIN,
    DEFAULT_CHANGEOVER_MINUTES,
    DEFAULT_COLD_SNAP_SETBACK,
    DEFAULT_COOL_MINUTES,
    DEFAULT_EARLY_START,
    DEFAULT_FILTER_HOURS,
    DEFAULT_HEAT_MINUTES,
    DEFAULT_HOLD,
    DEFAULT_MIN_PROGRESS,
    DEFAULT_TREND_DROP,
    DEFAULT_WRONG_WAY,
    DEFAULT_WINDOW_DELAY,
    DEFAULT_WINDOW_OPEN_DELAY,
    DEGREE_DAY_BASE,
    SIMILAR_WEATHER,
    DOMAIN,
    HOLD_INDEFINITE,
    HOLD_NEXT_PERIOD,
    MAX_REPEAT_WRITES,
    RESYNC_INTERVAL,
    STORAGE_VERSION,
    WRITE_COOLDOWN,
    WRITE_GRACE,
    WINDOW_CLOSED,
    WINDOW_LAST_KNOWN,
    WINDOW_OPEN,
)
from . import forecast as fc
from .health import HealthMonitor
from .learning import Learning
from .runtime import RuntimeTracker
from .schedule import (
    Period,
    Week,
    active_period,
    default_week,
    guard,
    next_change,
    normalize_week,
    period_end,
    unit_defaults,
    week_from_json,
    week_to_json,
)
from .suggestions import Suggestions

_LOGGER = logging.getLogger(__name__)

UNAVAILABLE = (STATE_UNAVAILABLE, STATE_UNKNOWN)
HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}")
# How long after a restart to wait for the presence entities before giving up on where presence was.
PRESENCE_WAIT = timedelta(minutes=10)


def _check_numbers(heat: Any, cool: Any) -> tuple[float, float]:
    """Heat and cool as floats; raises ValueError for NaN or infinity (TypeError for None)."""
    heat, cool = float(heat), float(cool)
    if not (math.isfinite(heat) and math.isfinite(cool)):
        raise ValueError("Set points must be numbers")
    return heat, cool


def _rounded(reported: Any, sent: float, state: State, unit: str) -> bool:
    """True if `reported` is `sent` as the thermostat stored it.

    Rounded to its step (less than one step off: 68.5 shows as 69), or, in °F, kept in half
    degrees Celsius the way many heat pumps keep it: 71 is stored as 21.5 °C and shows as 70.5.
    """
    step = _as_float(state.attributes.get(ATTR_TARGET_TEMP_STEP)) or 1.0
    value = _as_float(reported)
    if value is None:
        return False
    if abs(value - sent) < step - 0.01:
        return True
    if unit != UnitOfTemperature.FAHRENHEIT:
        return False
    stored = round((sent - 32) / 1.8 * 2) / 2
    return _same(value, round((stored * 1.8 + 32) / step) * step)


def _same(a: Any, b: Any) -> bool:
    try:
        return abs(float(a) - float(b)) < 0.05
    except (TypeError, ValueError):
        return False


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _aware(value: datetime) -> datetime:
    """UTC; a time without a zone is taken as local time."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(value)


def follow_source_entity(hass: HomeAssistant, entry: ConfigEntry, new_id: str, registry_id: str | None = None) -> None:
    """The source thermostat's entity id changed: move the entry (data and unique id) to the new one."""
    data = {**entry.data, CONF_CLIMATE: new_id}
    if registry_id:
        data[CONF_CLIMATE_REGISTRY_ID] = registry_id
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, new_id)
    if other is None or other.entry_id == entry.entry_id:
        hass.config_entries.async_update_entry(entry, data=data, unique_id=new_id)
    else:  # another entry is already on that thermostat: leave the unique id alone
        hass.config_entries.async_update_entry(entry, data=data)


def sync_source_entity(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """At setup: catch up with a rename made while we weren't running, and remember the registry id."""
    registry = er.async_get(hass)
    saved_id = entry.data.get(CONF_CLIMATE_REGISTRY_ID)
    if saved_id and (renamed := registry.async_get(saved_id)) is not None:
        if renamed.entity_id != entry.data[CONF_CLIMATE]:
            follow_source_entity(hass, entry, renamed.entity_id)
    elif (current := registry.async_get(entry.data[CONF_CLIMATE])) is not None:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CLIMATE_REGISTRY_ID: current.id})


@dataclass
class Hold:
    """A manual override of the schedule."""

    heat: float
    cool: float
    until: datetime | None  # None = until resumed
    started: datetime | None = None  # when this hold (or its current length) began

    def as_dict(self) -> dict[str, Any]:
        return {
            "heat": self.heat,
            "cool": self.cool,
            "until": self.until.isoformat() if self.until else None,
            "started": self.started.isoformat() if self.started else None,
        }


class ComfortController:
    """Owns the schedule, holds and writes to the real thermostat."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.room_sensor = entry.options.get(CONF_ROOM_SENSOR)
        self.room_status = "pending"
        self.source: str = entry.data[CONF_CLIMATE]
        self.climate_entity_id: str | None = None  # set by our climate entity
        self.week: Week = []
        self.schedule_enabled = True
        self.hold: Hold | None = None
        self.last_active_mode: str | None = None
        # The mode last seen on the thermostat (Off included), for a window pause that begins while it's unreachable.
        self._last_seen_mode: str | None = None
        # A thermostat without HVAC Off can emulate it by staying in Heat at a low target.
        self.virtual_off = False
        # True while we provide Heat/Cool ourselves by switching the thermostat
        # between Heat and Cool (for thermostats without a native Heat/Cool mode).
        self.emulating = False
        self.health = HealthMonitor(self)
        self.runtime = RuntimeTracker(hass.config.units.temperature_unit)
        self.battery_entity: str | None = None
        # Colors chosen for schedule labels ({"Away": "#8C98A5"}); unset labels use the defaults.
        self.label_colors: dict[str, str] = {}
        self.humidity_entity: str | None = None
        # Vacation: {"start", "end" (datetimes), "heat", "cool"}; it applies between start and end.
        self.vacation: dict[str, Any] | None = None
        # Presence: True once everyone has been away for the away delay.
        self.away = False
        # The Away mode switch: off keeps the schedule whoever is home (guests, on the way back).
        self.away_enabled = True
        self._left_at: datetime | None = None
        self._was_away = False  # from storage: where presence was when we last stopped
        self._saved_left_at: datetime | None = None
        # Filter: runtime counts from this local date (ISO), less what had run that day already.
        self.filter_since: str | None = None
        self.filter_offset = 0.0
        self.filter_notified = False
        self.learning = Learning(hass.config.units.temperature_unit, self.similar_weather)
        self.suggestions = Suggestions()
        # Slowdown warnings currently raised, by kind ("heat"/"cool").
        self.trend: dict[str, dict[str, Any]] = {}
        # Early start: the block being started early, and the change time it's for.
        self._early: Period | None = None
        self._early_for: datetime | None = None
        # The log entry of the manual change that made the current hold, that hold's start, and the block then running.
        self._logged_hold: tuple[dict[str, Any], datetime | None, tuple[int, int, int]] | None = None
        # The weather entity's hourly forecast [(time, temperature)], and whether the cold snap guard is on.
        self._forecast: list[tuple[datetime, float]] = []
        self._forecast_at: datetime | None = None  # when it was last fetched (successfully, non-empty)
        self._cold_snap = False
        # Recent writes, for diagnostics.
        self.write_log: deque[dict[str, Any]] = deque(maxlen=25)
        # Followers: what we last sent each one, and how many times in a row.
        self._follower_sent: dict[str, tuple[dict[str, Any], int, dict[str, Any]]] = {}
        # The Off fallback last sent to a follower without Off, and what it reported then: not sent twice.
        self._follower_off_sent: dict[str, tuple[float, Any]] = {}
        self._away_unsub: CALLBACK_TYPE | None = None
        # Window contacts suppress HVAC without changing the plan that continues underneath.
        self._window_last: dict[str, bool] = {}
        self._window_open: list[str] = []
        self._window_unavailable: list[str] = []
        self._window_phase: str | None = None  # "pending" (waiting to pause), "open" or "delay"
        self._window_delay_started: datetime | None = None  # when the close delay began, or the contact opened while pending
        self._window_resume_at: datetime | None = None
        self._window_pause_at: datetime | None = None
        self._window_restore: dict[str, Any] | None = None
        self._window_resuming = False  # the restore after a pause is going out (not stored)
        self._window_timer_unsub: CALLBACK_TYPE | None = None
        # One delayed save at a time: asking again would keep pushing the write back.
        self._runtime_pending = False
        self._learn_pending = False

        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        # Runtime totals change every minute while the HVAC runs, so they live in their
        # own file with a slow save; a pending save is still flushed when HA stops.
        self._runtime_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.runtime"
        )
        # Run samples and the manual change log grow slowly; they get their own slow-saved file.
        self._learn_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.learning"
        )
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._timer_unsub: CALLBACK_TYPE | None = None
        self._expected: dict[str, float] = {}
        # Recent writes (time, sent, values before): a late report of any of them is ours, not the wall's.
        self._recent_writes: list[tuple[datetime, dict[str, float], dict[str, Any]]] = []
        self._write_requests = 0
        self._before_write: dict[str, Any] = {}
        self._last_write: datetime | None = None
        self._repeats = 0
        self._failed_write: dict[str, float] | None = None  # the last write the thermostat turned away (to warn once)
        self._range_seen = False  # the thermostat has shown a target range (low and high) at some point
        self._manual: tuple[float, float] | None = None
        # Load found no thermostat limits (it wasn't there yet): clamp once they are known.
        self._limits_pending = False
        # Presence entities had no state at startup: carry on where we were once one does.
        self._presence_pending = False
        self._presence_pending_since: datetime | None = None
        self._mode_target: str | None = None
        self._mode_write: datetime | None = None
        # One correction per continuous Cool/Heat-Cool episode in heat-only mode.
        # Some devices ignore mode writes; do not retry on each attribute update.
        self._heat_only_correction_attempted = False
        self._last_changeover: datetime | None = None
        self._mode_seen: datetime | None = None
        self._mode_ours = False
        # Every block start up to this instant has had its mode and fan dealt with (kept in storage, so
        # a block that began while we were down, away or the thermostat unreachable is caught up).
        self._applied_through: datetime | None = None
        # The running block's mode and fan must be applied although no block started (an edit that
        # couldn't be applied yet).
        self._reapply_base = None
        self._reapply: tuple[str | None, str | None] | None = None  # (mode, fan) owed from the running block
        self._legacy_applied: tuple[int, int, int] | None = None  # (weekday, index, start) stored by the version before
        self._presence_timer_unsub: CALLBACK_TYPE | None = None
        # The set points to put back after a vacation that ended with the schedule paused, until written.
        self._vacation_restore: tuple[float, float] | None = None
        self._vacation_ended_before: tuple[float, float] | None = None
        self._writer = Debouncer(
            hass,
            _LOGGER,
            cooldown=WRITE_COOLDOWN,
            immediate=False,
            function=self._async_write,
        )

    # ------------------------------------------------------------------ settings

    def _opt(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, default)

    def _unit(self) -> str:
        return self.hass.config.units.temperature_unit

    @property
    def similar_weather(self) -> float:
        unit = self.hass.config.units.temperature_unit
        return float(self._opt(CONF_SIMILAR_WEATHER, None) or SIMILAR_WEATHER.get(unit, 10.0))

    @property
    def degree_day_base(self) -> float:
        unit = self.hass.config.units.temperature_unit
        value = self._opt(CONF_DEGREE_DAY_BASE, None)
        return float(value) if value is not None else DEGREE_DAY_BASE.get(unit, 65.0)

    def follower_offset(self, entity_id: str) -> float:
        """Degrees added to both set points for another thermostat (e.g. -1 for a warmer upstairs)."""
        offsets = self._opt(CONF_FOLLOWER_OFFSETS, None) or {}
        return float(_as_float(offsets.get(entity_id)) or 0.0) if isinstance(offsets, dict) else 0.0

    @property
    def deadband(self) -> float:
        if not self.cooling_enabled:
            return 0.0
        return float(self._opt(CONF_DEADBAND, unit_defaults(self._unit())[4]))

    @property
    def cooling_enabled(self) -> bool:
        """Cooling was enabled for this config entry (missing means legacy/dual mode)."""
        return bool(self._opt(CONF_COOLING_ENABLED, True))

    @property
    def off_fallback_temperature(self) -> float | None:
        value = self._opt_float(CONF_OFF_FALLBACK)
        if value is None or not math.isfinite(value):
            return None
        low, high = self.limits()
        return max(low, min(high, value))

    def native_off(self, entity_id: str | None = None) -> bool:
        state = self.hass.states.get(entity_id or self.source)
        return bool(state and HVACMode.OFF in (state.attributes.get(ATTR_HVAC_MODES) or []))

    @property
    def off_available(self) -> bool:
        return self.native_off() or self.off_fallback_temperature is not None

    @property
    def hold_default(self) -> str:
        return str(self._opt(CONF_HOLD_DEFAULT, DEFAULT_HOLD))

    @property
    def health_warnings(self) -> bool:
        """Warn about runs that don't work or are getting slower (runs are still tracked when off)."""
        return bool(self._opt(CONF_HEALTH_WARNINGS, True))

    @property
    def heat_minutes(self) -> int:
        return int(self._opt(CONF_HEAT_MINUTES, DEFAULT_HEAT_MINUTES))

    @property
    def cool_minutes(self) -> int:
        return int(self._opt(CONF_COOL_MINUTES, DEFAULT_COOL_MINUTES))

    @property
    def min_progress(self) -> float:
        return float(self._opt(CONF_MIN_PROGRESS, DEFAULT_MIN_PROGRESS.get(self._unit(), 1.0)))

    @property
    def wrong_way(self) -> float:
        return float(self._opt(CONF_WRONG_WAY, DEFAULT_WRONG_WAY.get(self._unit(), 0.8)))

    @property
    def notify_entity(self) -> str | None:
        return self._opt(CONF_NOTIFY, None) or None

    @property
    def changeover_margin(self) -> float:
        return float(self._opt(CONF_CHANGEOVER_MARGIN, DEFAULT_CHANGEOVER_MARGIN.get(self._unit(), 1.0)))

    @property
    def changeover_minutes(self) -> int:
        return int(self._opt(CONF_CHANGEOVER_MINUTES, DEFAULT_CHANGEOVER_MINUTES))

    @property
    def outdoor_entity(self) -> str | None:
        return self._opt(CONF_OUTDOOR, None) or None

    @property
    def presence_entities(self) -> list[str]:
        return list(self._opt(CONF_PRESENCE, None) or [])

    @property
    def window_entities(self) -> list[str]:
        return list(dict.fromkeys(self._opt(CONF_WINDOWS, None) or []))

    @property
    def window_delay(self) -> float:
        value = _as_float(self._opt(CONF_WINDOW_DELAY, DEFAULT_WINDOW_DELAY))
        return max(0.0, min(30.0, value if value is not None else DEFAULT_WINDOW_DELAY))

    @property
    def window_open_delay(self) -> float:
        value = _as_float(self._opt(CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY))
        return max(0.0, min(30.0, value if value is not None else DEFAULT_WINDOW_OPEN_DELAY))

    @property
    def window_unavailable_behavior(self) -> str:
        value = str(self._opt(CONF_WINDOW_UNAVAILABLE, WINDOW_LAST_KNOWN))
        return value if value in (WINDOW_LAST_KNOWN, WINDOW_CLOSED, WINDOW_OPEN) else WINDOW_LAST_KNOWN

    @property
    def window_suppressed(self) -> bool:
        return self._window_phase in ("open", "delay")

    def window_info(self) -> dict[str, Any] | None:
        if not self.window_entities and not self.window_suppressed:
            return None
        return {
            "contacts": self.window_entities,
            "open_contacts": list(self._window_open),
            "unavailable_contacts": list(self._window_unavailable),
            "unavailable_behavior": self.window_unavailable_behavior,
            "delay_minutes": self.window_delay,
            "open_delay_minutes": self.window_open_delay,
            "phase": self._window_phase,
            "delay_started": self._window_delay_started.isoformat() if self._window_delay_started else None,
            "resume_at": self._window_resume_at.isoformat() if self._window_resume_at else None,
            "pause_at": self._window_pause_at.isoformat() if self._window_pause_at else None,
        }

    def _opt_float(self, key: str) -> float | None:
        return _as_float(self._opt(key, None))

    @property
    def away_setpoints(self) -> tuple[float, float] | None:
        """Away set points, or None when presence isn't set up."""
        heat, cool = self._opt_float(CONF_AWAY_HEAT), self._opt_float(CONF_AWAY_COOL)
        if not self.presence_entities or heat is None or (self.cooling_enabled and cool is None):
            return None
        low, high = self.limits()
        return guard(heat, cool if cool is not None else high, None, self.deadband, low, high)

    @property
    def away_delay(self) -> int:
        return int(self._opt(CONF_AWAY_DELAY, DEFAULT_AWAY_DELAY))

    @property
    def filter_hours(self) -> float:
        return float(self._opt(CONF_FILTER_HOURS, DEFAULT_FILTER_HOURS))

    @property
    def costs(self) -> dict[str, Any] | None:
        heat, cool = self._opt_float(CONF_HEAT_COST), self._opt_float(CONF_COOL_COST)
        if not self.cooling_enabled:
            return {"heat": heat, "currency": self.hass.config.currency} if heat else None
        if not heat and not cool:
            return None
        return {"heat": heat or 0.0, "cool": cool or 0.0, "currency": self.hass.config.currency}

    @property
    def followers(self) -> list[str]:
        registry = er.async_get(self.hass)
        # Never a Comfort thermostat (ours or another): its changes would come back as holds.
        return [
            e for e in self._opt(CONF_FOLLOWERS, None) or []
            if e != self.source and not ((reg := registry.async_get(e)) and reg.platform == DOMAIN)
        ]

    @property
    def cold_snap_below(self) -> float | None:
        return self._opt_float(CONF_COLD_SNAP_BELOW)

    @property
    def cold_snap_setback(self) -> float:
        unit = self.hass.config.units.temperature_unit
        return float(self._opt(CONF_COLD_SNAP_SETBACK, DEFAULT_COLD_SNAP_SETBACK.get(unit, 3.0)))

    @property
    def early_start_max(self) -> int:
        return int(self._opt(CONF_EARLY_START, DEFAULT_EARLY_START))

    @property
    def trend_drop(self) -> float:
        return float(self._opt(CONF_TREND_DROP, DEFAULT_TREND_DROP))

    @property
    def suggestions_enabled(self) -> bool:
        return bool(self._opt(CONF_SUGGESTIONS, True))

    def source_state(self) -> State | None:
        return self.hass.states.get(self.source)

    def room_temperature(self) -> float | None:
        if not self.room_sensor:
            return None
        from .room_temperature import reading

        return reading(self.hass, self.room_sensor, self._unit())

    def current_temperature(self, state: State | None) -> float | None:
        if (value := self.room_temperature()) is not None:
            return value
        return _as_float(state.attributes.get(ATTR_CURRENT_TEMPERATURE)) if state else None

    def outdoor_temp(self) -> float | None:
        """Outdoor temperature from a sensor, or a weather entity's temperature."""
        if not self.outdoor_entity or (state := self.hass.states.get(self.outdoor_entity)) is None:
            return None
        if self.outdoor_entity.startswith("weather."):
            value, unit = _as_float(state.attributes.get("temperature")), state.attributes.get("temperature_unit")
        else:
            value, unit = _as_float(state.state), state.attributes.get("unit_of_measurement")
        want = self.hass.config.units.temperature_unit
        # A sensor shown in the other unit (or a weather entity set to it) still has to compare with ours.
        if value is not None and unit != want and {unit, want} == {"°C", "°F"}:
            value = round(value * 9 / 5 + 32, 1) if want == "°F" else round((value - 32) * 5 / 9, 1)
        return value

    def _find_device_sensor(self, device_class: SensorDeviceClass) -> str | None:
        """A sensor of this class on the same device as the thermostat, if there is one."""
        registry = er.async_get(self.hass)
        source = registry.async_get(self.source)
        if source is None or source.device_id is None:
            return None
        for entry in er.async_entries_for_device(registry, source.device_id):
            if (
                entry.domain == "sensor"
                and (entry.device_class or entry.original_device_class) == device_class
                and entry.disabled_by is None
            ):
                return entry.entity_id
        return None

    @callback
    def _battery_changed(self, _event: Event[EventStateChangedData]) -> None:
        self.async_notify_listeners()

    @callback
    def _source_registry_updated(self, event: Event[Any]) -> None:
        """The source thermostat's entity id was changed: follow it (the entry reloads on the update)."""
        old_id = event.data.get("old_entity_id")
        if event.data["action"] != "update" or old_id is None or self.entry.data.get(CONF_CLIMATE) != old_id:
            return
        new_id = event.data["entity_id"]
        renamed = er.async_get(self.hass).async_get(new_id)
        follow_source_entity(self.hass, self.entry, new_id, renamed.id if renamed else None)

    def humidity_level(self) -> float | None:
        """The detected humidity sensor's reading, for a thermostat that doesn't report its own."""
        state = self.hass.states.get(self.humidity_entity) if self.humidity_entity else None
        return _as_float(state.state) if state is not None else None

    def battery_level(self) -> float | None:
        state = self.hass.states.get(self.battery_entity) if self.battery_entity else None
        return _as_float(state.state) if state is not None else None

    def _source_modes(self) -> list[str]:
        state = self.source_state()
        return list(state.attributes.get(ATTR_HVAC_MODES) or []) if state else []

    def uses_native_heat_cool(self) -> bool:
        """The thermostat's own Heat/Cool mode is used (unless the options force ours, or it has one target there)."""
        if self._range_seen and (live := self.source_state()) is not None and live.state not in UNAVAILABLE:
            if (listed := live.attributes.get(ATTR_HVAC_MODES)) and HVACMode.HEAT_COOL not in listed:
                self._range_seen = False  # it no longer offers Heat/Cool: a range it showed before doesn't count
                self._save()
        if not self.cooling_enabled or HVACMode.HEAT_COOL not in self._source_modes() or self._opt(CONF_FORCE_EMULATION, False):
            return False
        # Native Heat/Cool takes a low and a high target; one with a single target there rejects them.
        # Some report the range only while in that mode, so having seen it once counts (and is kept across restarts).
        state = self.source_state()
        if state is not None and self._takes_range(state) and not self._range_seen:
            self._range_seen = True
            self._save()
        return self._range_seen

    @staticmethod
    def _takes_range(state: State) -> bool:
        """This state shows a target range (low and high) or says it supports one."""
        return bool(
            int(_as_float(state.attributes.get("supported_features")) or 0) & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            or state.attributes.get(ATTR_TARGET_TEMP_LOW) is not None
        )

    def can_emulate(self) -> bool:
        if not self.cooling_enabled:
            return False
        modes = self._source_modes()
        return HVACMode.HEAT in modes and HVACMode.COOL in modes

    def proxy_mode(self) -> str | None:
        """The mode to show: Heat/Cool while we're switching between Heat and Cool ourselves."""
        if self.virtual_off or self.window_suppressed:
            return HVACMode.OFF
        state = self.source_state()
        if state is None:
            return None
        if self.emulating and state.state in (HVACMode.HEAT, HVACMode.COOL):
            return HVACMode.HEAT_COOL
        return state.state

    def _main_off(self) -> bool:
        """Off, virtual Off included; while the thermostat doesn't answer, the mode it was last seen in."""
        mode = self.proxy_mode()
        if mode in UNAVAILABLE:
            mode = self._last_seen_mode
        return self.virtual_off or mode == HVACMode.OFF

    def mode_behind_off(self) -> str | None:
        """The mode that comes back when the Off we show ends: the window pause's, else the last one used."""
        saved = (self._window_restore or {}).get("mode") if self.window_suppressed else None
        if isinstance(saved, str) and saved not in UNAVAILABLE and saved != HVACMode.OFF:
            return saved
        return self.last_active_mode

    def _limits_known(self) -> bool:
        state = self.source_state()
        return (
            state is not None
            and _as_float(state.attributes.get(ATTR_MIN_TEMP)) is not None
            and _as_float(state.attributes.get(ATTR_MAX_TEMP)) is not None
        )

    def limits(self) -> tuple[float, float]:
        state = self.source_state()
        low = _as_float(state.attributes.get(ATTR_MIN_TEMP)) if state else None
        high = _as_float(state.attributes.get(ATTR_MAX_TEMP)) if state else None
        fallback_low, fallback_high, *_ = unit_defaults(self.hass.config.units.temperature_unit)
        return (low if low is not None else fallback_low, high if high is not None else fallback_high)

    # ------------------------------------------------------------------ lifecycle

    async def async_load(self) -> None:
        """Load the saved schedule/hold, or seed it from the config entry."""
        self.runtime.load(await self._runtime_store.async_load())
        learned = await self._learn_store.async_load() or {}
        self.learning.load(learned.get("samples"), learned.get("unit"))
        self.suggestions.load(learned.get("suggestions"))
        data = await self._store.async_load() or {}
        if self.entry.data.get(CONF_SOURCE_CHANGED):
            # Reconfigured onto another thermostat: what was learned about the old one doesn't carry over.
            for key in ("last_active_mode", "emulate_heat_cool", "range_seen", "virtual_off", "last_seen_mode"):
                data.pop(key, None)
            self.hass.config_entries.async_update_entry(
                self.entry, data={k: v for k, v in self.entry.data.items() if k != CONF_SOURCE_CHANGED}
            )
            self._save()
        raw_week = data.get("schedule") or self.entry.data.get(CONF_INITIAL_SCHEDULE)
        # After a restart the thermostat may not exist yet, and limits() would fall back to
        # the unit defaults and clamp a saved plan to them for good. Leave it unclamped
        # (the deadband still applies) until the first state with real limits.
        self._limits_pending = not self._limits_known()
        low, high = (-math.inf, math.inf) if self._limits_pending else self.limits()
        week: Week | None = None
        if raw_week:
            try:
                # Parse with a zero deadband, then normalize to the current one so a
                # widened deadband in the options doesn't throw the schedule away.
                week = week_from_json(raw_week, 0)
            except ValueError as err:
                _LOGGER.error("Saved schedule for %s is invalid (%s); starting fresh", self.source, err)
        if week is None:
            _, _, heat, cool, _ = unit_defaults(self.hass.config.units.temperature_unit)
            heat, cool = guard(heat, cool, None, self.deadband, low, high)
            week = default_week(heat, cool)
        self.week, changed = normalize_week(week, self.deadband, low, high)

        self.schedule_enabled = bool(data.get("schedule_enabled", True))
        self.last_active_mode = data.get("last_active_mode")
        seen = data.get("last_seen_mode")
        self._last_seen_mode = seen if isinstance(seen, str) and seen not in UNAVAILABLE else None
        self.emulating = bool(data.get("emulate_heat_cool", False))
        self._range_seen = data.get("range_seen") is True
        self.virtual_off = bool(data.get("virtual_off", False))
        if self.virtual_off and (self.native_off() or self.off_fallback_temperature is None):
            # Native Off does not need emulation; a removed fallback cannot sustain it.
            self.virtual_off = False
        colors = data.get("label_colors") or {}
        self.label_colors = {
            str(k): v for k, v in colors.items() if isinstance(v, str) and HEX_COLOR.fullmatch(v)
        } if isinstance(colors, dict) else {}
        if (hold := data.get("hold")) and isinstance(hold, dict):
            try:
                until = dt_util.parse_datetime(hold["until"]) if hold.get("until") else None
                if until is None or until > dt_util.utcnow():
                    started = dt_util.parse_datetime(hold["started"]) if hold.get("started") else None
                    heat, cool = _check_numbers(hold["heat"], hold["cool"])
                    # Through the guard: the deadband or limits may have changed since.
                    heat, cool = guard(heat, cool, None, self.deadband, low, high)
                    self.hold = Hold(heat, cool, until, started)
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.error("Saved hold for %s is invalid (%s); dropping it", self.source, err)
                changed = True
        if (vac := data.get("vacation")) and isinstance(vac, dict):
            start, end = dt_util.parse_datetime(vac.get("start") or ""), dt_util.parse_datetime(vac.get("end") or "")
            try:
                heat, cool = _check_numbers(vac.get("heat"), vac.get("cool"))
                heat, cool = guard(heat, cool, None, self.deadband, low, high)
            except (TypeError, ValueError) as err:
                _LOGGER.error("Saved vacation for %s is invalid (%s); dropping it", self.source, err)
                start = end = None
                changed = True
            if start and end and end > dt_util.utcnow():
                self.vacation = {"start": start, "end": end, "heat": heat, "cool": cool}
                before = vac.get("before")
                if isinstance(before, list) and len(before) == 2:
                    try:
                        self.vacation["before"] = _check_numbers(*before)
                    except (TypeError, ValueError):
                        pass
                if start <= dt_util.utcnow() and "before" not in self.vacation:
                    self.vacation["before"] = self._plan_without_vacation()
                # Started while Home Assistant was down: a hold from before the trip ends, as it would have.
                if self.hold and start <= dt_util.utcnow() and (self.hold.started is None or self.hold.started < start):
                    self.hold = None
                    changed = True
            elif start and end:
                # Over while Home Assistant was down: async_start puts the thermostat back if the schedule is paused.
                changed = True  # (and storage drops it, or every later start would do that again)
                before = vac.get("before")
                if isinstance(before, list) and len(before) == 2:
                    try:
                        self._vacation_ended_before = _check_numbers(*before)
                    except (TypeError, ValueError):
                        pass
        applied = data.get("applied_block")
        if (
            isinstance(applied, list)
            and len(applied) == 3
            and all(isinstance(n, int) and not isinstance(n, bool) for n in applied)
        ):
            self._legacy_applied = (applied[0], applied[1], applied[2])
        if isinstance(data.get("applied_through"), str) and (through := dt_util.parse_datetime(data["applied_through"])):
            self._applied_through = _aware(through)
        owed = data.get("reapply")
        if owed is True:
            owed = (self.active()[2].mode, self.active()[2].fan)  # stored by an earlier version: the running block's
        if isinstance(owed, (list, tuple)) and len(owed) == 2 and all(v is None or isinstance(v, str) for v in owed):
            self._reapply = (owed[0], owed[1])
            base = data.get("reapply_base")
            ok = isinstance(base, (list, tuple)) and len(base) == 2 and all(v is None or isinstance(v, str) for v in base)
            self._reapply_base = (base[0], base[1]) if ok else None  # (None: an earlier version's, kept whole)
        self.filter_since = data.get("filter_since")
        self.filter_offset = float(data.get("filter_offset") or 0)
        self.filter_notified = bool(data.get("filter_notified", False))
        self._filter_seconds()  # starts the running count for data saved by an older version
        self.trend = {k: v for k, v in (data.get("trend") or {}).items() if isinstance(v, dict)}
        self._was_away = bool(data.get("away", False))
        self.away_enabled = bool(data.get("away_enabled", True))
        self._saved_left_at = dt_util.parse_datetime(data["left_at"]) if data.get("left_at") else None
        saved_window_last = data.get("window_last") or {}
        if isinstance(saved_window_last, dict):
            self._window_last = {
                entity_id: value
                for entity_id, value in saved_window_last.items()
                if entity_id in self.window_entities and isinstance(value, bool)
            }
        phase = data.get("window_phase")
        self._window_phase = phase if phase in ("pending", "open", "delay") else None
        self._window_delay_started = (
            dt_util.parse_datetime(data["window_delay_started"])
            if data.get("window_delay_started") else None
        )
        self._window_resume_at = (
            dt_util.parse_datetime(data["window_resume_at"])
            if data.get("window_resume_at") else None
        )
        self._window_pause_at = (
            dt_util.parse_datetime(data["window_pause_at"])
            if data.get("window_pause_at") else None
        )
        restore = data.get("window_restore")
        self._window_restore = restore if isinstance(restore, dict) else None

        if changed or not data.get("schedule"):
            self._save()
        if CONF_INITIAL_SCHEDULE in self.entry.data:
            # The seed now lives in storage; keep the config entry small.
            new_data = {k: v for k, v in self.entry.data.items() if k != CONF_INITIAL_SCHEDULE}
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)

    @callback
    def _apply_limits(self) -> None:
        """The thermostat's real limits are known: clamp what load left alone, once."""
        self._limits_pending = False
        low, high = self.limits()
        self.week, changed = normalize_week(self.week, self.deadband, low, high)
        if self.hold is not None:
            heat, cool = guard(self.hold.heat, self.hold.cool, None, self.deadband, low, high)
            if (heat, cool) != (self.hold.heat, self.hold.cool):
                self.hold.heat, self.hold.cool = heat, cool
                changed = True
        if self.vacation is not None:
            heat, cool = guard(self.vacation["heat"], self.vacation["cool"], None, self.deadband, low, high)
            if (heat, cool) != (self.vacation["heat"], self.vacation["cool"]):
                self.vacation["heat"], self.vacation["cool"] = heat, cool
                changed = True
        if changed:
            self._save()

    @callback
    def _adopt_source_mode(self, state: State) -> None:
        """Bring emulation in line with the mode the thermostat is in (at start, and when it's reachable again)."""
        if not self.cooling_enabled and self.emulating:
            self.emulating = False
            self._save()
        if self.emulating and state.state not in (HVACMode.HEAT, HVACMode.COOL):
            # Mode was changed (e.g. at the wall) while we weren't running.
            self.emulating = False
            self._save()
        elif self.emulating and self.uses_native_heat_cool():
            # The "switch it myself" option was turned off: hand back to the thermostat.
            self.emulating = False
            self._save()
            self.hass.async_create_task(
                self._async_set_source_mode(HVACMode.HEAT_COOL), f"{DOMAIN} native heat_cool"
            )
        elif (
            not self.emulating
            and state.state == HVACMode.HEAT_COOL
            and not self.uses_native_heat_cool()
            and self.can_emulate()
            and not self.window_suppressed
            and not self.virtual_off
        ):
            # The "switch it myself" option was turned on (or it has no target range): it's in a Heat/Cool we don't use.
            self.emulating = True
            self._last_changeover = dt_util.utcnow()
            self.note_mode(HVACMode.HEAT_COOL)
            self.hass.async_create_task(
                self._async_set_source_mode(self._pick_mode()), f"{DOMAIN} emulated heat_cool"
            )

    @callback
    def async_start(self) -> None:
        self._unsubs.append(
            async_track_state_change_event(self.hass, [self.source], self._source_changed)
        )
        self._unsubs.append(
            async_track_entity_registry_updated_event(self.hass, [self.source], self._source_registry_updated)
        )
        # The thermostat's battery and humidity sensors (same device) are shown on the card; redraw when they change.
        self.battery_entity = self._find_device_sensor(SensorDeviceClass.BATTERY)
        self.humidity_entity = self._find_device_sensor(SensorDeviceClass.HUMIDITY)
        if sensors := [e for e in (self.battery_entity, self.humidity_entity) if e]:
            self._unsubs.append(
                async_track_state_change_event(self.hass, sensors, self._battery_changed)
            )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._resync, RESYNC_INTERVAL)
        )
        # The unit system can change without the entry reloading; the stores hold their unit.
        self._unsubs.append(self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._core_config_updated))
        self._unsubs.append(
            async_track_time_interval(self.hass, self.async_refresh_forecast, fc.REFRESH)
        )
        self.hass.async_create_task(self.async_refresh_forecast(), f"{DOMAIN} forecast")
        if self.outdoor_entity and self.outdoor_entity.startswith("weather."):
            # At boot the weather entity often loads after us: fetch as soon as it's there.
            self._unsubs.append(
                async_track_state_change_event(self.hass, [self.outdoor_entity], self._weather_changed)
            )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._changeover_tick, timedelta(minutes=1))
        )
        # "Today" runtime sensors roll over at midnight even when nothing is running.
        self._unsubs.append(
            async_track_time_change(self.hass, self._midnight, hour=0, minute=0, second=1)
        )
        if self.presence_entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, self.presence_entities, self._presence_changed)
            )
        if self.window_entities:
            self._unsubs.append(
                async_track_state_change_event(self.hass, self.window_entities, self._window_changed)
            )
        if self.followers:
            self._unsubs.append(
                async_track_state_change_event(self.hass, self.followers, self._window_device_changed)
            )
        self._update_presence(starting=True)
        self._check_trend()
        self._check_filter()
        state = self.source_state()
        self.runtime.update(state, self.cooling_enabled)
        if state is not None and state.state not in UNAVAILABLE:
            self._adopt_source_mode(state)
            if state.state != HVACMode.OFF and not self.emulating and not self.virtual_off:
                # (Virtual Off runs the thermostat in Heat: that isn't the mode to come back to.)
                self.last_active_mode = state.state
            if not self.window_suppressed:
                self._last_seen_mode = self.proxy_mode()
        if self._limits_pending and self._limits_known():
            self._apply_limits()
        self.health.async_start(state)
        if self._applied_through is None:
            self._migrate_applied()
            self._save()
        if (before := self._vacation_ended_before) is not None:
            self._vacation_ended_before = None
            self._restore_after_vacation(before)
        self._reschedule()
        self._update_windows(starting=True)
        # A block that began while we were down (or the thermostat was unreachable) isn't applied yet.
        self._sync_block(quiet=True)
        self._request_write()

    @callback
    def _core_config_updated(self, _event: Event) -> None:
        """A changed temperature unit reloads the entry: unload saves in the old unit, load converts once."""
        if self.hass.config.units.temperature_unit != self.learning.unit:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    @callback
    def async_stop(self) -> None:
        # Saving happens in async_save_now (awaited by async_unload_entry): a save scheduled
        # here would land on this Store after a reload or removal has moved on.
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None
        if self._away_unsub:
            self._away_unsub()
            self._away_unsub = None
        self._cancel_presence_timer()
        if self._window_timer_unsub:
            self._window_timer_unsub()
            self._window_timer_unsub = None
        self.health.async_stop()
        self._writer.async_shutdown()

    def _save(self) -> None:
        self._store.async_delay_save(self._data_to_save, 1)

    async def async_save_now(self) -> None:
        """Persist controller state before a reload can construct its replacement."""
        # Keep the minutes of a run that's in progress across a reload.
        self.runtime.accrue()
        await self._store.async_save(self._data_to_save())
        await self._runtime_store.async_save(self._runtime_data())
        await self._learn_store.async_save(self._learn_data())

    def _presence_pending_fresh(self) -> bool:
        """Still waiting for the presence entities after a start, and not for long."""
        return (
            self._presence_pending
            and self._presence_pending_since is not None
            and dt_util.utcnow() - self._presence_pending_since <= PRESENCE_WAIT
        )

    def _away_now(self) -> bool:
        """Away, or waiting on presence after a start that happened during Away (carry on as Away)."""
        return self.away or (
            self._was_away
            and self.away_enabled
            and self.away_setpoints is not None
            and self._presence_pending_fresh()
        )

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        # Still waiting for the presence entities (and not for long): keep what was saved,
        # for another restart. A wait that never ends mustn't keep a stale Away.
        pending_fresh = self._presence_pending_fresh()
        return {
            "schedule": week_to_json(self.week),
            "schedule_enabled": self.schedule_enabled,
            "hold": self.hold.as_dict() if self.hold else None,
            "last_active_mode": self.last_active_mode,
            "emulate_heat_cool": self.emulating,
            "range_seen": self._range_seen,
            "virtual_off": self.virtual_off,
            "label_colors": self.label_colors,
            "vacation": {**vac, "before": self.vacation.get("before")} if (vac := self.vacation_dict()) else None,
            "filter_since": self.filter_since,
            "filter_offset": self.filter_offset,
            "filter_notified": self.filter_notified,
            "trend": self.trend,
            "away": self.away or (pending_fresh and self._was_away),
            "away_enabled": self.away_enabled,
            "left_at": left.isoformat() if (left := self._left_at or (self._saved_left_at if pending_fresh else None)) else None,
            "window_last": {e: value for e, value in self._window_last.items() if e in self.window_entities},
            "window_phase": self._window_phase,
            "window_delay_started": self._window_delay_started.isoformat() if self._window_delay_started else None,
            "window_resume_at": self._window_resume_at.isoformat() if self._window_resume_at else None,
            "window_pause_at": self._window_pause_at.isoformat() if self._window_pause_at else None,
            "window_restore": self._window_restore,
            "applied_through": self._applied_through.isoformat() if self._applied_through else None,
            "reapply": list(self._reapply) if self._reapply is not None else None,
            "reapply_base": list(self._reapply_base) if self._reapply_base is not None else None,
            "last_seen_mode": self._last_seen_mode,
        }

    def vacation_dict(self) -> dict[str, Any] | None:
        if self.vacation is None:
            return None
        return {
            "start": self.vacation["start"].isoformat(),
            "end": self.vacation["end"].isoformat(),
            "heat": self.vacation["heat"],
            "cool": self.vacation["cool"],
        }

    @callback
    def _save_learning(self) -> None:
        if not self._learn_pending:
            self._learn_pending = True
            self._learn_store.async_delay_save(self._learn_data, 60)

    def _learn_data(self) -> dict[str, Any]:
        self._learn_pending = False
        return {"samples": self.learning.dump(), "unit": self.learning.unit, "suggestions": self.suggestions.dump()}

    def _runtime_data(self) -> dict[str, Any]:
        self._runtime_pending = False
        return self.runtime.dump()

    # ------------------------------------------------------------------ listeners

    @callback
    def add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(update)

        @callback
        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def async_notify_listeners(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def async_send_notification(self, title: str, message: str) -> None:
        if not (target := self.notify_entity):
            return
        self.hass.async_create_task(
            self.hass.services.async_call(
                "notify",
                "send_message",
                {ATTR_ENTITY_ID: target, "title": title, "message": message},
                blocking=False,
            ),
            f"{DOMAIN} notify",
        )

    # ------------------------------------------------------------------ what should be set

    def active(self) -> tuple[int, int, Period]:
        return active_period(self.week, dt_util.utcnow())

    def _block_key(self) -> tuple[int, int, int]:
        """The running block as stored: its start keeps an edited schedule from matching by accident."""
        day, index, period = self.active()
        return day, index, period.start

    def next_change(self) -> tuple[datetime, Period] | None:
        return next_change(self.week, dt_util.utcnow())

    def period_info(self) -> dict[str, Any]:
        day, index, period = self.active()
        return {
            "label": period.label,
            "start": period.start,
            "end": period_end(self.week, day, index),
            "heat": period.heat,
            "cool": period.cool,
            "mode": self.effective_period_mode(period.mode),
            "fan": period.fan,
        }

    def effective_period_mode(self, mode: str | None) -> str | None:
        """Translate retained dual-mode schedule values without mutating storage."""
        if self.cooling_enabled:
            return mode
        if mode == HVACMode.HEAT_COOL:
            return HVACMode.HEAT
        if mode == HVACMode.COOL:
            return HVACMode.OFF
        return mode

    def vacation_active(self) -> bool:
        return self.vacation is not None and self.vacation["start"] <= dt_util.utcnow() < self.vacation["end"]

    def desired(self) -> tuple[float, float, str] | None:
        """(heat, cool, source) the thermostat should have, or None to leave it alone.

        A hold wins, then a vacation (even with the schedule paused: it was set for those
        dates), then Away, then an early start, then the schedule.
        """
        if self.hold:
            return self.hold.heat, self.hold.cool, "hold"
        if self.vacation_active():
            assert self.vacation is not None
            return self.vacation["heat"], self.vacation["cool"], "vacation"
        if not self.schedule_enabled:
            return None
        if self._away_now() and (away := self.away_setpoints) is not None:
            return away[0], away[1], "away"
        if self._early is not None:
            return (*self._shallow(self._early.heat, self._early.cool), "early")
        period = self.active()[2]
        return (*self._shallow(period.heat, period.cool), "schedule")

    def _shallow(self, heat: float, cool: float) -> tuple[float, float]:
        """In a cold snap, heat no more than cold_snap_setback under today's and tomorrow's warmest."""
        if not self._cold_snap or not self.week:
            return heat, cool
        today = dt_util.now().weekday()
        warmest = max(p.heat for d in (today, (today + 1) % 7) for p in self.week[d])
        new = fc.shallow_heat(heat, warmest, self.cold_snap_setback)
        if new == heat:
            return heat, cool
        low, high = self.limits()
        return guard(new, cool, "heat", self.deadband, low, high)

    def cold_snap_info(self) -> dict[str, Any] | None:
        """The guard's state for the card: None when it isn't set up."""
        below = self.cold_snap_below
        if below is None:
            return None
        low = fc.low_within(self._forecast, dt_util.utcnow(), fetched=self._forecast_at)
        return {
            "active": self._cold_snap,
            "below": below,
            "setback": self.cold_snap_setback,
            "low": low[0] if low else None,
            "low_at": low[1].isoformat() if low else None,
        }

    def outdoor_until(self, end: datetime) -> float | None:
        """The forecast's mean temperature from now until `end`, else the outdoor temperature now."""
        mean = fc.mean_between(self._forecast, dt_util.utcnow(), end, self._forecast_at)
        return mean if mean is not None else self.outdoor_temp()

    @callback
    def _weather_changed(self, event: Event[EventStateChangedData]) -> None:
        """Fetch the forecast when the weather entity comes up and we have none yet."""
        new = event.data.get("new_state")
        if new is None or new.state in UNAVAILABLE or self._forecast:
            return
        self.hass.async_create_task(self.async_refresh_forecast(), f"{DOMAIN} forecast")

    async def async_refresh_forecast(self, _now: datetime | None = None) -> None:
        """Fetch the hourly forecast (weather entities only) and re-check the cold snap guard."""
        entity = self.outdoor_entity
        if entity and entity.startswith("weather."):
            try:
                resp = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": entity, "type": "hourly"}, blocking=True, return_response=True
                )
                state = self.hass.states.get(entity)
                unit = state.attributes.get("temperature_unit") if state else None
                items = ((resp or {}).get(entity) or {}).get("forecast")
                new = fc.parse(items, unit, self.hass.config.units.temperature_unit)
                if new:  # an empty answer keeps the last forecast, until it's too old to trust
                    self._forecast, self._forecast_at = new, dt_util.utcnow()
            except (HomeAssistantError, ValueError) as err:
                _LOGGER.debug("%s: no hourly forecast from %s: %s", self.entry.title, entity, err)
        else:
            self._forecast, self._forecast_at = [], None
        below = self.cold_snap_below
        low = fc.low_within(self._forecast, dt_util.utcnow(), fetched=self._forecast_at)
        snap = below is not None and low is not None and low[0] <= below
        if snap != self._cold_snap:
            self._cold_snap = snap
            _LOGGER.info("%s: cold snap guard %s (forecast low %s)", self.entry.title, "on" if snap else "off", low[0] if low else None)
            self._apply()
        self.async_notify_listeners()

    def status(self) -> str:
        """What's in charge right now: hold, vacation, paused, away, early or schedule."""
        if self._window_phase == "open":
            return "window_open"
        if self._window_phase == "delay":
            return "window_delay"
        if (desired := self.desired()) is None:
            return "paused"
        return desired[2]

    def setpoints(self) -> tuple[float, float]:
        """Heat and cool to show, even in modes that only use one of them."""
        if (desired := self.desired()) is not None:
            return desired[0], desired[1]
        return self._thermostat_setpoints()

    def _thermostat_setpoints(self) -> tuple[float, float]:
        """What the thermostat has (the schedule's set points for the side it doesn't show)."""
        if self._manual is not None:
            heat, cool = self._manual
        else:
            period = self.active()[2]
            heat, cool = period.heat, period.cool
        state = self.source_state()
        # In virtual Off the thermostat shows the fallback, not what to go back to.
        if state is not None and not self.virtual_off:
            attrs = state.attributes
            low = _as_float(attrs.get(ATTR_TARGET_TEMP_LOW))
            high = _as_float(attrs.get(ATTR_TARGET_TEMP_HIGH))
            target = _as_float(attrs.get(ATTR_TEMPERATURE))
            if state.state == HVACMode.HEAT_COOL and low is not None and high is not None:
                heat, cool = low, high
            elif state.state == HVACMode.HEAT and target is not None:
                heat = target
            elif state.state == HVACMode.COOL and target is not None:
                cool = target
        low_limit, high_limit = self.limits()
        self._manual = guard(heat, cool, None, self.deadband, low_limit, high_limit)
        return self._manual

    def _plan_without_vacation(self) -> tuple[float, float]:
        """The set points that were in charge before a vacation took over."""
        if self.hold:
            return self.hold.heat, self.hold.cool
        if not self.schedule_enabled:
            return self._thermostat_setpoints()
        period = self.active()[2]
        return period.heat, period.cool

    @callback
    def _restore_after_vacation(self, before: tuple[float, float] | None) -> None:
        """A vacation ended with the schedule paused: put the thermostat back where it was, once.

        Paused leaves the thermostat alone, which would otherwise keep it at the vacation's
        set points indefinitely.
        """
        if self.schedule_enabled or self.hold is not None or not before:
            return
        low, high = self.limits()
        heat, cool = guard(before[0], before[1], None, self.deadband, low, high)
        self._manual = (heat, cool)
        _LOGGER.info("%s: vacation over with the schedule paused, back to %s/%s", self.entry.title, heat, cool)
        self._vacation_restore = (heat, cool)
        self._run_vacation_restore()

    @callback
    def _run_vacation_restore(self) -> None:
        """Write the set points waiting after a vacation, once the thermostat can be reached.

        Called again when it comes back; a hold, vacation or resume since then cancels it.
        """
        if self._vacation_restore is None:
            return
        if self.schedule_enabled or self.hold is not None or self.vacation_active():
            self._vacation_restore = None
            return
        if self.window_suppressed and self._window_restore is not None:
            # The thermostat is held off: what the window pause puts back is these, not the vacation's.
            self._window_restore["heat"], self._window_restore["cool"] = self._vacation_restore
            self._vacation_restore = None
            self._save()
            return
        state = self.source_state()
        if state is None or state.state in UNAVAILABLE:
            return
        heat, cool = self._vacation_restore
        self._vacation_restore = None
        self.hass.async_create_task(self._async_write_once(heat, cool), f"{DOMAIN} after vacation")

    # ------------------------------------------------------------------ user actions

    def _hold_until(self, duration: str | int | None) -> datetime | None:
        duration = self.hold_default if duration is None else duration
        if duration == HOLD_INDEFINITE or not self.schedule_enabled:
            return None
        if duration == HOLD_NEXT_PERIOD:
            nxt = self.next_change()
            return nxt[0] if nxt else None
        return dt_util.utcnow() + timedelta(minutes=int(duration))

    async def async_set_hold(
        self,
        heat: float | None = None,
        cool: float | None = None,
        changed: str | None = None,
        duration: str | int | None = None,
    ) -> None:
        """Manual set point change. Keeps an existing hold's end time unless a duration is given."""
        if not self.cooling_enabled and changed == "cool":
            raise ValueError("Cooling is disabled for this Comfort Schedule")
        leaves_off = heat is not None or cool is not None  # a duration alone only re-times the hold
        cur_heat, cur_cool = self.setpoints()
        heat = cur_heat if heat is None else heat
        cool = cur_cool if cool is None else cool
        _check_numbers(heat, cool)
        low, high = self.limits() if self._limits_known() else (-math.inf, math.inf)
        if not self._limits_known():
            self._limits_pending = True  # unreachable: no limits to clamp to yet, _apply_limits does it once seen
        heat, cool = guard(heat, cool, changed, self.deadband, low, high)
        was_virtual_off = self.virtual_off and leaves_off
        if leaves_off:
            self.virtual_off = False
        logged: dict[str, Any] | None = None
        if self.suggestions_enabled:
            status = self.status()
            if status == "early" and self._early is not None and self._early_for is not None:
                # The early block's set points are in force: that's what was changed, and nothing is "upcoming".
                current = (dt_util.as_local(self._early_for).weekday(), self.active()[1], self._early)
                logged = self.suggestions.record(heat, cool, changed, current, None)
                self._save_learning()
            elif status == "schedule":
                # Moving away from the schedule: remember it, in case it keeps happening.
                nxt = self.next_change()
                upcoming = ((nxt[0] - dt_util.utcnow()).total_seconds() / 60, nxt[1]) if nxt else None
                logged = self.suggestions.record(heat, cool, changed, self.active(), upcoming)
                self._save_learning()
            elif (
                duration is None
                and self.hold is not None
                and self._logged_hold is not None
                and self.hold.started is not None
                and self.hold.started == self._logged_hold[1]
                and self._block_key() == self._logged_hold[2]
            ):
                # A later step of the adjustment that made this hold: its final set points are what counts.
                logged = self._logged_hold[0]
                if self.suggestions.update(logged, heat, cool, changed):
                    self._save_learning()
        if self.hold is not None and duration is None:
            # Adjusting an existing hold keeps its end time and its start (for the progress bar).
            until, started = self.hold.until, self.hold.started
        else:
            until, started = self._hold_until(duration), dt_util.utcnow()
        self.hold = Hold(heat, cool, until, started)
        self._logged_hold = (logged, started, self._block_key()) if logged is not None else None
        self._save()
        self._reschedule()
        if was_virtual_off and not self.window_suppressed:
            # The device has been running in Heat at the fallback: it's on again, in the mode these set points belong to.
            mode = self._restorable_mode(self.mode_behind_off())
            if mode and mode != HVACMode.OFF:
                # The source may already be in it (Heat at the fallback); the followers still come back.
                try:
                    await self.async_set_mode(mode)
                except HomeAssistantError as err:
                    _LOGGER.warning("Couldn't set %s to %s: %s", self.source, mode, err)
            elif (state := self.source_state()) is not None and state.state not in UNAVAILABLE and state.state != HVACMode.OFF:
                await self._async_set_follower_modes(state.state)
        self._apply()
        self.async_notify_listeners()

    async def async_resume(self) -> None:
        self.schedule_enabled = True
        self.hold = None
        self._save()
        self._reschedule()
        # Back on the schedule: the current block's mode and fan apply again.
        self._enter_running()
        self.async_notify_listeners()

    async def async_pause(self) -> None:
        self.schedule_enabled = False
        if self.hold is not None:
            self.hold.until = None
        self._save()
        self._reschedule()
        self.async_notify_listeners()

    async def async_set_schedule(self, raw: Any, label_colors: Any = None) -> None:
        """Replace the week (and optionally the per-label colors). Raises ValueError if invalid."""
        if not self.cooling_enabled:
            raw = self._prepare_heat_only_schedule(raw)
        week = week_from_json(raw, self.deadband)
        colors = self.label_colors
        if label_colors is not None:
            if not isinstance(label_colors, dict):
                raise ValueError("label_colors must map labels to #RRGGBB colors")
            for label, color in label_colors.items():
                if not isinstance(color, str) or not HEX_COLOR.fullmatch(color):
                    raise ValueError(f"Color for '{label}' must look like #3A8FB7")
            colors = {str(k)[:40]: v.upper() for k, v in label_colors.items()}
        low, high = self.limits() if self._limits_known() else (-math.inf, math.inf)
        if not self._limits_known():
            self._limits_pending = True  # unreachable: no limits to clamp to yet, _apply_limits does it once seen
        for day in week:
            for p in day:
                if p.heat < low or p.cool > high:
                    raise ValueError(f"Set points must be between {low} and {high}")
                if p.fan and (fans := self.fan_modes()) and p.fan not in fans:
                    raise ValueError(f"Fan mode '{p.fan}' isn't one of {', '.join(fans)}")
        before, wanted = self.active()[2], self.desired()
        was_pending = self._pending() is not None  # against the week as it was
        self.week = week
        # Keep only colors for labels still in use.
        in_use = {p.label for day in week for p in day}
        self.label_colors = {k: v for k, v in colors.items() if k in in_use}
        self._save()
        self._reschedule()
        if not was_pending:
            self._applied_through = dt_util.utcnow()  # a block start the edit moved isn't a new start
        self._check_early()  # an early start follows edits to the block it's starting
        after = self.active()[2]
        if (after.mode, after.fan) != (before.mode, before.fan):
            # The block running now got a different mode or fan: apply it now (or when
            # what holds it back ends) rather than waiting for the next block.
            self._owe_running()
        if self._pending() is not None and self._schedule_in_charge():
            self._sync_block()
        elif self.desired() != wanted:
            self._apply()
        else:
            # Edits elsewhere in the week aren't a set point change: Heat/Cool switching
            # keeps its margin and minimum time.
            self._request_write()
        self.async_notify_listeners()

    def _prepare_heat_only_schedule(self, raw: Any) -> Any:
        """Add retained internal cool values and reject cooling modes for a heat-only service call."""
        if not isinstance(raw, list) or len(raw) != 7:
            return raw
        high = self.limits()[1]
        prepared: list[Any] = []
        for day_index, day in enumerate(raw):
            if not isinstance(day, list):
                prepared.append(day)
                continue
            old_day = self.week[day_index] if day_index < len(self.week) else []
            new_day: list[Any] = []
            for item in day:
                if not isinstance(item, dict):
                    new_day.append(item)
                    continue
                block = dict(item)
                try:
                    start = int(block.get("start", 0))
                except (TypeError, ValueError):
                    start = 0
                mode = block.get("mode")
                # A block keeping the mode it has isn't a new choice: the card and suggestions
                # send back what we showed (Cool shows as Off, Heat/Cool as Heat). Put the stored
                # mode back, so it isn't rejected for a mode that was retained from before.
                stored = next((p for p in old_day if p.start == start), None) or next(
                    (p for p in old_day if p.label == block.get("label") and mode in (p.mode, self.effective_period_mode(p.mode))),
                    None,
                )
                if mode is not None and stored is not None and mode in (stored.mode, self.effective_period_mode(stored.mode)):
                    block["mode"] = stored.mode
                elif mode in (HVACMode.COOL, HVACMode.HEAT_COOL):
                    raise ValueError("Cooling modes are disabled for this Comfort Schedule")
                elif mode == HVACMode.OFF and not self.off_available:
                    raise ValueError("This thermostat has no Off mode; configure an Off fallback temperature first")
                if "cool" not in block:
                    retained = next((p.cool for p in old_day if p.start == start), None)
                    if retained is None and old_day:
                        retained = next((p.cool for p in reversed(old_day) if p.start <= start), old_day[0].cool)
                    cool = retained if retained is not None else high
                    try:
                        # The hidden cool value never blocks a warmer heat set point
                        # (turning cooling back on widens the gap again when the schedule loads).
                        cool = max(cool, float(block.get("heat")))
                    except (TypeError, ValueError):
                        pass  # week_from_json reports the bad heat value
                    block["cool"] = cool
                new_day.append(block)
            prepared.append(new_day)
        return prepared

    async def async_set_vacation(
        self, end: datetime, heat: float, cool: float, start: datetime | None = None
    ) -> None:
        """Hold heat/cool from `start` (default now) to `end`, then go back to the schedule."""
        now = dt_util.utcnow()
        start = _aware(start) if start else now
        end = _aware(end)
        if end <= max(start, now):
            raise ValueError("The vacation has to end after it starts, and in the future")
        _check_numbers(heat, cool)
        low, high = self.limits() if self._limits_known() else (-math.inf, math.inf)
        if not self._limits_known():
            self._limits_pending = True  # unreachable: no limits to clamp to yet, _apply_limits does it once seen
        heat, cool = guard(float(heat), float(cool), None, self.deadband, low, high)
        # What to go back to if the schedule is paused when it ends (an edit keeps the first one).
        was_active = self.vacation_active()
        before = self.vacation.get("before") if was_active else None
        if was_active and start > now:
            await self.async_cancel_vacation()  # the one in progress ends now, as if cancelled
        self.vacation = {"start": start, "end": end, "heat": heat, "cool": cool}
        if start <= now:
            self.vacation["before"] = before or self._plan_without_vacation()
        if start <= now:
            self.hold = None  # the vacation is the new plan
        self._save()
        self._reschedule()
        self._apply()
        self.async_notify_listeners()

    async def async_cancel_vacation(self) -> None:
        if self.vacation is None:
            return
        was_active = self.vacation_active()
        before = self.vacation.get("before")
        self.vacation = None
        self._save()
        self._reschedule()
        if was_active:
            self._restore_after_vacation(before)  # (only with the schedule paused)
        self._sync_block()
        self.async_notify_listeners()

    def current_suggestions(self) -> list[dict[str, Any]]:
        suggestions = self.suggestions.current(self.week) if self.suggestions_enabled else []
        if not self.cooling_enabled:
            suggestions = [s for s in suggestions if s.get("side") != "cool"]
        return suggestions

    async def async_apply_suggestion(self, suggestion_id: str) -> None:
        """Apply one of the open suggestions to the schedule. Raises ValueError if it's gone."""
        match = next((s for s in self.current_suggestions() if s["id"] == suggestion_id), None)
        if match is None:
            raise ValueError("That suggestion isn't open anymore")
        low, high = self.limits()
        week = Suggestions.apply(match, self.week, self.deadband, low, high)
        if week == self.week:
            raise ValueError("That suggestion doesn't change the schedule anymore")
        await self.async_set_schedule(week_to_json(week))
        self.suggestions.dismiss(suggestion_id)
        self._save_learning()
        self.async_notify_listeners()

    async def async_dismiss_suggestion(self, suggestion_id: str) -> None:
        self.suggestions.dismiss(suggestion_id)
        self._save_learning()
        self.async_notify_listeners()

    # ------------------------------------------------------------------ filter

    def _filter_seconds(self) -> float:
        if self.filter_since is None:
            return 0.0
        if self.runtime.filter_seconds is None:
            # Saved by a version that summed the day buckets: carry on from that count.
            self.runtime.filter_seconds = self.runtime.seconds_since(self.filter_since, self.filter_offset)
        return self.runtime.filter_seconds

    def filter_used_hours(self) -> float:
        return round(self._filter_seconds() / 3600, 1)

    def filter_due(self) -> bool:
        return self.filter_hours > 0 and self._filter_seconds() >= self.filter_hours * 3600

    @property
    def _filter_issue(self) -> str:
        return f"filter_due_{self.entry.entry_id}"

    @callback
    def _check_filter(self) -> None:
        if self.filter_since is None:
            # Count from now: what already ran today isn't on the new filter.
            today = dt_util.as_local(dt_util.utcnow()).date().isoformat()
            self.filter_since, self.filter_offset = today, self.runtime.day_seconds(today)
            self.runtime.filter_seconds = 0.0
            self._save()
            self._save_runtime()
        if not self.filter_due():
            if self.filter_notified:
                self.filter_notified = False
                ir.async_delete_issue(self.hass, DOMAIN, self._filter_issue)
                self._save()
            return
        hours = self.filter_used_hours()
        # Repair issues don't survive a restart, so this is raised again on every start.
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._filter_issue,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="filter_due",
            translation_placeholders={"name": self.entry.title, "hours": f"{hours:g}"},
        )
        if not self.filter_notified:
            self.filter_notified = True
            self._save()
            self.async_send_notification(
                f"{self.entry.title}: time to check the filter",
                f"The system has run {hours:g} hours since the filter was last changed. "
                "Press Filter changed once it's done.",
            )
            self.async_notify_listeners()

    async def async_filter_changed(self) -> None:
        self.runtime.accrue()
        today = dt_util.as_local(dt_util.utcnow()).date().isoformat()
        self.filter_since, self.filter_offset = today, self.runtime.day_seconds(today)
        self.runtime.filter_seconds = 0.0
        # The count lives with the runtime data: saved now, not on its delay, or a crash brings the old hours back.
        await self._runtime_store.async_save(self._runtime_data())
        self.filter_notified = False
        ir.async_delete_issue(self.hass, DOMAIN, self._filter_issue)
        self._save()
        self.async_notify_listeners()

    # ------------------------------------------------------------------ windows

    def _window_snapshot(self) -> dict[str, Any]:
        """What to restore when the window override ends without a plan to apply."""
        heat, cool = self.setpoints()
        state = self.source_state()
        mode = self.proxy_mode()
        if mode is None or mode in UNAVAILABLE:  # a thermostat that isn't answering has no mode to come back to
            mode = self._last_seen_mode or (HVACMode.HEAT_COOL if self.emulating else self.last_active_mode)
        return {
            "mode": mode,
            "heat": heat,
            "cool": cool,
            "fan": state.attributes.get(ATTR_FAN_MODE) if state else None,
            "source_mode": state.state if state is not None and state.state not in UNAVAILABLE else None,
            "followers_off": [
                entity_id
                for entity_id in self.followers
                if (follower := self.hass.states.get(entity_id)) is not None
                and follower.state == HVACMode.OFF
            ],
            "follower_modes": {
                entity_id: follower.state
                for entity_id in self.followers
                if (follower := self.hass.states.get(entity_id)) is not None
                and follower.state not in UNAVAILABLE
                and follower.state != HVACMode.OFF
            },
        }

    def _window_states(self, keep_last: bool = False) -> tuple[list[str], list[str], bool]:
        """Effective open contacts, unavailable contacts, and whether saved state changed.

        keep_last: a contact that hasn't reported yet counts as it last was, whatever the
        unavailable setting (a restart during the wait before pausing, before the contacts load).
        """
        opened: list[str] = []
        unavailable: list[str] = []
        changed = False
        behavior = self.window_unavailable_behavior
        for entity_id in self.window_entities:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state in ("on", "off"):
                value = state.state == "on"
                if self._window_last.get(entity_id) != value:
                    self._window_last[entity_id] = value
                    changed = True
            else:
                unavailable.append(entity_id)
                if keep_last and entity_id in self._window_last:
                    value = self._window_last[entity_id]
                elif behavior == WINDOW_OPEN:
                    value = True
                elif behavior == WINDOW_CLOSED:
                    value = False
                else:
                    value = self._window_last.get(entity_id, False)
            if value:
                opened.append(entity_id)
        stale = set(self._window_last) - set(self.window_entities)
        if stale:
            for entity_id in stale:
                self._window_last.pop(entity_id, None)
            changed = True
        return opened, unavailable, changed

    @callback
    def _window_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._update_windows()

    @callback
    def _window_device_changed(self, _event: Event[EventStateChangedData]) -> None:
        if self.window_suppressed:
            self.hass.async_create_task(
                self._async_apply_window_off(), f"{DOMAIN} enforce window pause"
            )

    @callback
    def _update_windows(self, starting: bool = False) -> None:
        opened, unavailable, last_changed = self._window_states(keep_last=starting and self._window_phase == "pending")
        display_changed = opened != self._window_open or unavailable != self._window_unavailable
        self._window_open, self._window_unavailable = opened, unavailable
        if not self.window_entities:
            if self.window_suppressed:
                self.hass.async_create_task(
                    self._async_resume_window(force=True), f"{DOMAIN} remove window pause"
                )
            elif self._window_phase == "pending":
                self._end_window_pending("window contacts removed")
                self.async_notify_listeners()
            elif last_changed:
                self._save()
            return
        if opened:
            now = dt_util.utcnow()
            if self._window_phase == "pending" or (
                self.window_open_delay > 0 and not self.window_suppressed and not self._window_resuming
            ):
                # Nothing is paused yet: wait before pausing. (An open or delay phase is already off, and a
                # contact that opens while the restore is going out pauses at once.)
                delta = timedelta(minutes=self.window_open_delay)
                if self._window_phase != "pending":
                    self._window_phase = "pending"
                    self._window_delay_started = now
                    self._window_resume_at = None
                    self._window_pause_at = now + delta
                    _LOGGER.info(
                        "%s: window open, waiting %s minutes before pausing HVAC",
                        self.entry.title,
                        self.window_open_delay,
                    )
                    display_changed = True
                else:
                    # A shorter wait than the one it began with (the option was lowered) counts from when it opened.
                    due = [t for t in (self._window_pause_at, self._window_delay_started and self._window_delay_started + delta) if t]
                    self._window_pause_at = now if not due or delta <= timedelta(0) else min(due)
                if self._window_pause_at > now:
                    self._save()
                    self._schedule_window_timer()
                    if display_changed:
                        self.async_notify_listeners()
                    return
            if not self.window_suppressed and not self._window_resuming:
                # (Reopened while the restore is going out: the thermostat's Off isn't what to come back to.)
                self._window_restore = self._window_snapshot()
            if self._window_phase == "pending":
                display_changed = True  # (the wait ended in a pause; no write may follow to say so)
            self._window_phase = "open"
            self._window_delay_started = None
            self._window_resume_at = None
            self._window_pause_at = None
            self._cancel_window_timer()
            self._save()
            self.hass.async_create_task(
                self._async_apply_window_off(), f"{DOMAIN} pause for window"
            )
            if not starting:
                _LOGGER.info("%s: window open, pausing HVAC", self.entry.title)
        elif self._window_phase == "pending":
            self._end_window_pending("all windows closed")
            display_changed = True
        elif self._window_phase == "open":
            if self.window_delay <= 0:
                self.hass.async_create_task(
                    self._async_resume_window(), f"{DOMAIN} resume after window"
                )
            else:
                now = dt_util.utcnow()
                self._window_phase = "delay"
                self._window_delay_started = now
                self._window_resume_at = now + timedelta(minutes=self.window_delay)
                self._save()
                self._schedule_window_timer()
                self._request_write()
                _LOGGER.info(
                    "%s: all windows closed, waiting %s minutes",
                    self.entry.title,
                    self.window_delay,
                )
        elif self._window_phase == "delay":
            if self._window_resume_at is None or self._window_resume_at <= dt_util.utcnow():
                self.hass.async_create_task(
                    self._async_resume_window(), f"{DOMAIN} resume after window"
                )
            else:
                self._schedule_window_timer()
        elif last_changed:
            self._save()
        if display_changed:
            self.async_notify_listeners()

    @callback
    def _end_window_pending(self, why: str) -> None:
        """The wait before pausing is over without a pause: nothing was touched."""
        self._window_phase = None
        self._window_delay_started = None
        self._window_pause_at = None
        self._cancel_window_timer()
        self._save()
        _LOGGER.info("%s: %s before the wait ended, not pausing HVAC", self.entry.title, why)

    @callback
    def _cancel_window_timer(self) -> None:
        if self._window_timer_unsub:
            self._window_timer_unsub()
            self._window_timer_unsub = None

    @callback
    def _schedule_window_timer(self) -> None:
        self._cancel_window_timer()
        if self._window_phase == "delay" and self._window_resume_at is not None:
            self._window_timer_unsub = async_track_point_in_time(
                self.hass, self._window_timer, self._window_resume_at
            )
        elif self._window_phase == "pending" and self._window_pause_at is not None:
            self._window_timer_unsub = async_track_point_in_time(
                self.hass, self._window_timer, self._window_pause_at
            )

    @callback
    def _window_timer(self, _now: datetime) -> None:
        self._window_timer_unsub = None
        opened, unavailable, last_changed = self._window_states()
        self._window_open, self._window_unavailable = opened, unavailable
        if last_changed:
            self._save()
        if self._window_phase == "pending" and self._window_pause_at is not None:
            # The timer is the end of the wait (the clock may read a hair before it).
            self._window_pause_at = min(self._window_pause_at, dt_util.utcnow())
        if opened or self._window_phase == "pending":  # (a pending wait ends here too, when everything closed)
            self._update_windows()
            return
        self.hass.async_create_task(
            self._async_resume_window(), f"{DOMAIN} resume after window"
        )

    async def async_resume_window_pause(self) -> None:
        """Skip the post-window delay; an actually open contact can never be bypassed."""
        opened, unavailable, last_changed = self._window_states()
        self._window_open, self._window_unavailable = opened, unavailable
        if last_changed:
            self._save()
        if opened:
            raise HomeAssistantError("Close all window contacts before resuming heating or cooling")
        if self._window_phase == "delay":
            await self._async_resume_window()

    def _restorable_mode(self, mode: Any) -> str | None:
        """A mode that can be sent back to the thermostat, else None (a stored "unavailable" is not one)."""
        if not isinstance(mode, str) or mode in UNAVAILABLE:
            return None
        if mode == HVACMode.OFF:
            return mode
        if not self.cooling_enabled and mode in (HVACMode.COOL, HVACMode.HEAT_COOL):
            return None
        if mode == HVACMode.HEAT_COOL:
            return mode if self.uses_native_heat_cool() or self.can_emulate() else None
        return mode if mode in self._source_modes() else None

    async def _async_resume_window(self, *, force: bool = False) -> None:
        if (self._window_open and not force) or self._window_resuming:
            return
        state = self.source_state()
        if state is None or state.state in UNAVAILABLE:
            # Nothing to restore into: the pause and what to come back to stay until the thermostat
            # is back (_source_changed resumes then), or a Home Assistant restart would lose them.
            if self.window_suppressed:
                now = dt_util.utcnow()
                self._cancel_window_timer()
                self._window_phase = "delay"
                self._window_delay_started = self._window_delay_started or now
                self._window_resume_at = now
                self._save()
                self.async_notify_listeners()
            return
        restore = dict(self._window_restore or {})
        self._follower_off_sent.clear()  # the pause's Offs are over
        self._window_resuming = True
        self._cancel_window_timer()
        self._window_phase = None
        self._window_delay_started = None
        self._window_resume_at = None
        self._save()  # (the restore is kept until it has gone out)
        self.async_notify_listeners()
        try:
            # A block that began during the pause was folded into the restore when it began.
            target_mode = self._restorable_mode(restore.get("mode")) or self._restorable_mode(self.last_active_mode)
            target_fan = restore.get("fan")
            followers_off = set(restore.get("followers_off") or [])
            if target_mode:
                try:
                    await self.async_set_mode(str(target_mode), exclude_followers=followers_off)
                except HomeAssistantError as err:
                    _LOGGER.warning("Could not restore %s after the window pause: %s", self.source, err)
            if self.window_suppressed:
                return  # a window opened again meanwhile: that pause keeps the same restore
            back = self.source_state()
            if target_mode and target_mode != HVACMode.OFF and back is not None and back.state == restore.get("source_mode", back.state):
                # Each follower back in the mode it had (one without Heat/Cool got Heat from the main's mode).
                for entity_id, was in (restore.get("follower_modes") or {}).items():
                    follower = self.hass.states.get(entity_id)
                    if entity_id in self.followers and follower is not None and follower.state not in UNAVAILABLE and follower.state != HVACMode.OFF:
                        await self._async_set_follower_mode(entity_id, follower, str(was))
            if target_fan:
                await self.async_set_fan(str(target_fan))
            if self.window_suppressed:
                return
            if self.desired() is None and target_mode != HVACMode.OFF:
                heat, cool = _as_float(restore.get("heat")), _as_float(restore.get("cool"))
                if heat is not None and cool is not None:
                    await self._async_write_once(heat, cool)
            else:
                self._request_write()
            self._sync_block(quiet=True)  # a block held back by a vacation or Away through the pause
            _LOGGER.info("%s: window pause ended", self.entry.title)
        finally:
            self._window_resuming = False
            if not self.window_suppressed:
                self._window_restore = None
                self._save()
            elif not self._window_open and (
                self._window_phase == "open"
                or (self._window_phase == "delay" and (self._window_resume_at is None or self._window_resume_at <= dt_util.utcnow()))
            ):
                # It reopened and closed again while this was going out (or its delay ran out meanwhile): that resume was turned away.
                self.hass.async_create_task(self._async_resume_window(), f"{DOMAIN} resume after window")

    async def _async_apply_window_off(self) -> None:
        """Keep the main thermostat and every follower off for the window override."""
        if not self.window_suppressed:
            return
        state = self.source_state()
        if state is not None and state.state not in UNAVAILABLE:
            if self.native_off():
                if state.state != HVACMode.OFF:
                    await self._async_set_source_mode(HVACMode.OFF)
            elif (fallback := self.off_fallback_temperature) is not None:
                modes = state.attributes.get(ATTR_HVAC_MODES) or []
                if state.state != HVACMode.HEAT:
                    if HVACMode.HEAT not in modes:
                        _LOGGER.warning("Could not pause %s for an open window: it has no Off or Heat mode", self.source)
                    else:
                        self._mode_target = HVACMode.HEAT
                        self._mode_write = dt_util.utcnow()
                        self._log_write(self.source, {ATTR_HVAC_MODE: HVACMode.HEAT})
                        await self.hass.services.async_call(
                            CLIMATE_DOMAIN,
                            SERVICE_SET_HVAC_MODE,
                            {ATTR_ENTITY_ID: self.source, ATTR_HVAC_MODE: HVACMode.HEAT},
                            blocking=True,
                        )
                if not (_same(state.attributes.get(ATTR_TEMPERATURE), fallback) or _rounded(state.attributes.get(ATTR_TEMPERATURE), fallback, state, self._unit())):
                    await self._async_send(state, {ATTR_TEMPERATURE: fallback})
            else:
                _LOGGER.warning("Could not pause %s for an open window: no Off fallback is configured", self.source)
        await self._async_set_followers_off(self.off_fallback_temperature)

    # ------------------------------------------------------------------ presence

    def _someone_home(self) -> bool:
        """Anyone home? Unknown counts as home, so a flaky tracker never turns the heat down."""
        known = False
        for entity_id in self.presence_entities:
            state = self.hass.states.get(entity_id)
            if state is None:
                continue  # removed or renamed: no say either way
            if state.state in UNAVAILABLE:
                return True
            known = True
            domain = entity_id.split(".", 1)[0]
            if domain == "zone":
                if (_as_float(state.state) or 0) > 0:
                    return True
            elif state.state in ("home", "on"):
                return True
        return not known

    @callback
    def _presence_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._update_presence()

    def _presence_known(self) -> bool:
        """At least one presence entity has reported a state."""
        return any(
            (state := self.hass.states.get(entity_id)) is not None and state.state not in UNAVAILABLE
            for entity_id in self.presence_entities
        )

    @callback
    def _update_presence(self, starting: bool = False, lapsed: bool = False) -> None:
        held_away = self._was_away and self._presence_pending  # carried as Away while waiting for presence
        if self._presence_pending:
            if lapsed or (self._presence_pending_since and dt_util.utcnow() - self._presence_pending_since > PRESENCE_WAIT):
                # Too late to carry on where we were: a tracker coming up hours later is news.
                self._presence_pending = False
                self._cancel_presence_timer()
            elif self._presence_known():
                starting, self._presence_pending = True, False
                self._cancel_presence_timer()
            else:
                if held_away and not self._away_now():
                    # The Away switch went off meanwhile: the plan is back.
                    self._not_away_after_all()
                return  # still waiting for the first one
        elif starting and self.presence_entities and not self._presence_known():
            # They often load after us, and no state counts as "no say", i.e. someone home.
            # Wait for the first one rather than drop where presence was (and its saved time).
            self._presence_pending = True
            self._presence_pending_since = dt_util.utcnow()
            self._cancel_presence_timer()
            self._presence_timer_unsub = async_track_point_in_time(
                self.hass, self._presence_wait_over, self._presence_pending_since + PRESENCE_WAIT
            )
            return
        if not self.away_enabled or self.away_setpoints is None or self._someone_home():
            self._cancel_away_timer()
            if self.away:
                _LOGGER.info("%s: someone is home, back to the schedule", self.entry.title)
                self.away = False
                self._save()
                self._sync_block()  # blocks that began while Away skipped their mode and fan: apply them now
                self.async_notify_listeners()
            elif held_away:
                self._not_away_after_all()
            return
        if self.away or self._away_unsub is not None:
            return
        # After a restart or reload, carry on where presence was: still Away, or the same
        # countdown. If everyone left while Home Assistant was off, the delay starts now.
        if starting and self._was_away:
            self._set_away()
            return
        left = self._saved_left_at if starting and self._saved_left_at else dt_util.utcnow()
        ready = left + timedelta(minutes=self.away_delay)
        if self.away_delay <= 0 or ready <= dt_util.utcnow():
            self._set_away()
            return
        self._left_at = left
        self._save()
        self._away_unsub = async_track_point_in_time(self.hass, self._away_timer, ready)

    @callback
    def _not_away_after_all(self) -> None:
        """Carried as Away while waiting for presence, and that's over: the plan is back, and blocks that began meanwhile apply."""
        self._save()
        self._sync_block(quiet=True)
        self._request_write()
        self.async_notify_listeners()

    @callback
    def _presence_wait_over(self, _now: datetime) -> None:
        self._presence_timer_unsub = None
        if self._presence_pending:
            self._update_presence(lapsed=True)

    @callback
    def _cancel_presence_timer(self) -> None:
        if self._presence_timer_unsub:
            self._presence_timer_unsub()
            self._presence_timer_unsub = None

    async def async_set_away_enabled(self, enabled: bool) -> None:
        """The Away mode switch. Off ends Away now; on lets presence decide again."""
        if enabled == self.away_enabled:
            return
        self.away_enabled = enabled
        self._save()
        self._update_presence()
        if enabled and self._was_away and self._presence_pending:
            self._apply()  # still waiting for presence: carried Away is back in force
        self.async_notify_listeners()

    @callback
    def _away_timer(self, _now: datetime) -> None:
        self._away_unsub = None
        if self.away_enabled and not self._someone_home():
            self._set_away()

    @callback
    def _set_away(self) -> None:
        _LOGGER.info("%s: everyone is away, using the away set points", self.entry.title)
        self.away = True
        self._left_at = None
        self._save()
        self._apply()
        self.async_notify_listeners()

    @callback
    def _cancel_away_timer(self) -> None:
        if self._away_unsub:
            self._away_unsub()
            self._away_unsub = None
        if self._left_at is not None:
            self._left_at = None
            self._save()  # back before the delay ran out: don't count down from then after a reload

    # ------------------------------------------------------------------ learning

    @callback
    def run_finished(self, action: str, minutes: float, gained: float | None) -> None:
        """The health monitor saw a heating or cooling run end."""
        if gained is None:
            return
        kind = "heat" if action == "heating" else "cool"
        if kind == "cool" and not self.cooling_enabled:
            return
        if self.learning.add(kind, minutes, gained, self.outdoor_temp()):
            self._save_learning()
            self._check_trend()

    @callback
    def _check_trend(self) -> None:
        """Raise (or clear) the warning that runs are getting slower than they used to be."""
        changed = False
        kinds = ("heat", "cool") if self.cooling_enabled else ("heat",)
        if not self.cooling_enabled:
            self.trend.pop("cool", None)
            ir.async_delete_issue(self.hass, DOMAIN, f"hvac_slowdown_{self.entry.entry_id}_cool")
        for kind in kinds:
            issue = f"hvac_slowdown_{self.entry.entry_id}_{kind}"
            # With health warnings off, any saved slowdown is dropped like one that went away.
            found = self.learning.trend(kind, self.trend_drop) if self.health_warnings else None
            if found is None:
                if self.trend.pop(kind, None) is not None:
                    ir.async_delete_issue(self.hass, DOMAIN, issue)
                    changed = True
                continue
            name = "heating" if kind == "heat" else "cooling"
            unit = self.hass.config.units.temperature_unit
            placeholders = {
                "name": self.entry.title,
                "kind": name,
                "drop": str(found["drop"]),
                "recent": f"{found['recent_rate']:g}{unit}",
                "baseline": f"{found['baseline_rate']:g}{unit}",
            }
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue,
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="hvac_slowdown",
                translation_placeholders=placeholders,
            )
            if kind not in self.trend:
                self.async_send_notification(
                    f"{self.entry.title}: {name} is getting slower",
                    f"Over the last two weeks {name} moved the room {placeholders['recent']} an hour, "
                    f"against {placeholders['baseline']} before in similar weather ({found['drop']}% slower). "
                    "A dirty filter or a system that needs service are the usual causes.",
                )
                changed = True
            self.trend[kind] = found
        if changed:
            self._save()
            self.async_notify_listeners()

    @callback
    def _check_early(self) -> None:
        """Start the next block early so the room is at its set point when it begins."""
        target, change_at = self._early_target()
        if target is not None and self._early is not None and change_at == self._early_for:
            if target != self._early:
                self._early = target  # the block was edited while starting early
                self._apply()
                self.async_notify_listeners()
            return
        if target is None:
            if self._early is not None:
                self._early = self._early_for = None
                self._apply()
                self.async_notify_listeners()
            return
        self._early, self._early_for = target, change_at
        _LOGGER.info("%s: starting %s early, for %s", self.entry.title, target.label, change_at)
        self._apply()
        self.async_notify_listeners()

    def _early_target(self) -> tuple[Period | None, datetime | None]:
        """The block to start now, and when it's due, or (None, None)."""
        cap = self.early_start_max
        if cap <= 0 or not self.schedule_enabled or self.hold or self.vacation_active() or self._away_now() or self.virtual_off or self.window_suppressed:
            return None, None
        if (nxt := self.next_change()) is None:
            return None, None
        change_at, block = nxt
        if self.effective_period_mode(block.mode) == HVACMode.OFF:
            return None, None
        if self._early is not None and change_at == self._early_for:
            return block, change_at  # once started, stay started until the block begins
        minutes = (change_at - dt_util.utcnow()).total_seconds() / 60
        state = self.source_state()
        temp = self.current_temperature(state) if state else None
        if minutes > cap or temp is None or state is None:
            return None, None
        mode = HVACMode.HEAT_COOL if self.emulating else state.state
        now_block = self.active()[2]
        if block.heat > now_block.heat and temp < block.heat and mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
            kind, degrees = "heat", block.heat - temp
        elif self.cooling_enabled and block.cool < now_block.cool and temp > block.cool and mode in (HVACMode.COOL, HVACMode.HEAT_COOL):
            kind, degrees = "cool", temp - block.cool
        else:
            return None, None
        # The weather the run will happen in: the forecast until the block, when there is one.
        lead = self.learning.lead_minutes(kind, degrees, self.outdoor_until(change_at), cap)
        if lead is None or minutes > lead:
            return None, None
        return block, change_at

    def early_info(self) -> dict[str, Any] | None:
        if self._early is None or self._early_for is None:
            return None
        return {"label": self._early.label, "starts": self._early_for.isoformat()}

    @callback
    def note_mode(self, mode: str) -> None:
        # Virtual Off runs the thermostat in Heat; that isn't the mode to come back to.
        if mode not in UNAVAILABLE and mode != HVACMode.OFF and not self.virtual_off:
            self.last_active_mode = mode
            self._save()

    async def async_set_mode(
        self, mode: str, *, exclude_followers: set[str] | None = None
    ) -> None:
        """Mode chosen on our thermostat entity."""
        if self._window_phase == "open" and mode != HVACMode.OFF:
            raise HomeAssistantError("Close all window contacts before turning heating or cooling on")
        if self.window_suppressed and mode == HVACMode.OFF:
            if self._window_restore is not None:
                self._window_restore["mode"] = HVACMode.OFF
                self._save()
            return
        if self._window_phase == "delay" and mode != HVACMode.OFF:
            await self._async_resume_window()
            if self.window_suppressed:
                raise HomeAssistantError(f"{self.source} is unavailable; it can't be turned on yet")
            if self.proxy_mode() == mode:
                return
        if not self.cooling_enabled and mode in (HVACMode.COOL, HVACMode.HEAT_COOL):
            raise HomeAssistantError("Cooling is disabled for this Comfort Schedule")
        if mode == HVACMode.OFF:
            self.emulating = False
            if self.native_off():
                self._thermostat_setpoints()  # remember what the thermostat has, for followers to go back to
                self.virtual_off = False
                await self._async_set_source_mode(HVACMode.OFF, exclude_followers)
                await self._async_set_followers_off(self.off_fallback_temperature)
            elif self.off_fallback_temperature is not None:
                self._thermostat_setpoints()  # remember what the thermostat has, before the fallback replaces it
                self.virtual_off = True
                await self._async_apply_virtual_off()
            else:
                raise HomeAssistantError(
                    f"{self.source} has no Off mode; configure an Off fallback temperature first"
                )
            self._save()
            self.async_notify_listeners()
            return
        # Taken before virtual Off is cleared: after that a state change would read the
        # fallback back from the device as the set points.
        restore = self._thermostat_setpoints() if self.virtual_off else None
        was_off = (state := self.source_state()) is not None and state.state == HVACMode.OFF
        self.virtual_off = False
        if mode == HVACMode.HEAT_COOL and not self.uses_native_heat_cool():
            if not self.can_emulate():
                raise HomeAssistantError(f"{self.source} has no Heat/Cool mode and can't switch between Heat and Cool")
            self.emulating = True
            self._last_changeover = dt_util.utcnow()
            self.note_mode(HVACMode.HEAT_COOL)
            await self._async_set_source_mode(self._pick_mode(), exclude_followers)
        else:
            self.emulating = False
            self.note_mode(mode)
            await self._async_set_source_mode(mode, exclude_followers)
        await self._async_leave_virtual_off(restore)
        if was_off:
            await self._async_followers_back()
        self._save()
        self._request_write()
        self.async_notify_listeners()

    async def _async_leave_virtual_off(self, restore: tuple[float, float] | None) -> None:
        """Back from virtual Off with nothing planned (paused, no hold): put the set points back, once.

        Nothing else writes then, and the thermostat would stay at the Off fallback. They are
        remembered in memory only, so after a restart this falls back to the current block's.
        """
        if restore is not None and self.desired() is None:
            await self._async_write_once(*restore)

    async def _async_followers_back(self) -> None:
        """Main back from Off with nothing planned (paused, no hold): followers get its set points, once.

        Nothing else writes then, and a follower without Off would stay at the Off fallback.
        """
        if self.followers and self.desired() is None:
            await self._async_write_followers(*self._thermostat_setpoints())

    async def _async_followers_follow_wall(self, mode: str, was_off: bool) -> None:
        """The main thermostat's mode was changed at the wall: followers do what the card would do."""
        if mode == HVACMode.OFF:
            await self._async_set_followers_off(self.off_fallback_temperature)
            return
        await self._async_set_follower_modes(mode)
        if was_off:
            await self._async_followers_back()

    async def _async_followers_rejoin(self, seen, owed=None) -> None:
        if owed is not None:
            await owed
        state = self.source_state()
        if state is None or state.state in UNAVAILABLE or self.window_suppressed:
            return
        if self._main_off():
            await self._async_set_followers_off(self.off_fallback_temperature)
        elif seen is not None and (self.proxy_mode() != seen or self.emulating):
            await self._async_followers_follow_wall(state.state, seen == HVACMode.OFF)
            self._request_write()

    async def _async_apply_virtual_off(self, *, sync_followers: bool = True) -> None:
        """Keep devices without native Off in Heat at the configured frost target."""
        fallback = self.off_fallback_temperature
        if fallback is None:
            restore = self._thermostat_setpoints() if self.virtual_off else None
            self.virtual_off = False
            await self._async_leave_virtual_off(restore)
            self._save()
            self._request_write()
            return
        state = self.source_state()
        if state is not None and state.state not in UNAVAILABLE:
            modes = state.attributes.get(ATTR_HVAC_MODES) or []
            if state.state != HVACMode.HEAT:
                if HVACMode.HEAT not in modes:
                    raise HomeAssistantError(f"{self.source} cannot use Heat for the Off fallback")
                self._mode_target = HVACMode.HEAT
                self._mode_write = dt_util.utcnow()
                self._log_write(self.source, {ATTR_HVAC_MODE: HVACMode.HEAT})
                await self.hass.services.async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_HVAC_MODE,
                    {ATTR_ENTITY_ID: self.source, ATTR_HVAC_MODE: HVACMode.HEAT},
                    blocking=True,
                )
            reported = state.attributes.get(ATTR_TEMPERATURE)
            # A thermostat that rounds (45.5 shows as 46) is at the fallback: don't resend forever.
            if not (_same(reported, fallback) or _rounded(reported, fallback, state, self._unit())):
                await self._async_send(state, {ATTR_TEMPERATURE: fallback})
        if sync_followers:
            await self._async_set_followers_off(fallback)

    async def _async_set_followers_off(self, fallback: float | None) -> None:
        """Use each follower's native Off, or the shared fallback when it has none."""
        for entity_id in self.followers:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            modes = state.attributes.get(ATTR_HVAC_MODES) or []
            if HVACMode.OFF in modes:
                if state.state != HVACMode.OFF:
                    self._log_write(entity_id, {ATTR_HVAC_MODE: HVACMode.OFF})
                    try:
                        await self.hass.services.async_call(
                            CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE,
                            {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.OFF}, blocking=True,
                        )
                    except HomeAssistantError as err:
                        _LOGGER.warning("Could not turn off %s: %s", entity_id, err)
                continue
            if HVACMode.HEAT not in modes:
                _LOGGER.warning("Could not turn off %s: it has neither Off nor Heat", entity_id)
                continue
            if fallback is None:
                _LOGGER.warning("Could not turn off %s: configure an Off fallback temperature", entity_id)
                continue
            low = _as_float(state.attributes.get(ATTR_MIN_TEMP))
            high = _as_float(state.attributes.get(ATTR_MAX_TEMP))
            target = fallback + self.follower_offset(entity_id)
            if low is not None:
                target = max(low, target)
            if high is not None:
                target = min(high, target)
            try:
                if state.state != HVACMode.HEAT:
                    self._log_write(entity_id, {ATTR_HVAC_MODE: HVACMode.HEAT})
                    await self.hass.services.async_call(
                        CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE,
                        {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: HVACMode.HEAT}, blocking=True,
                    )
                reported = state.attributes.get(ATTR_TEMPERATURE)
                if _same(reported, target) or _rounded(reported, target, state, self._unit()):
                    self._follower_off_sent.pop(entity_id, None)  # it took it: a change by hand after this is put back
                else:
                    data = {ATTR_TEMPERATURE: round(target, 1)}
                    if self._follower_off_sent.get(entity_id) == (data[ATTR_TEMPERATURE], reported):
                        continue  # sent, and it reports what it did after that: it won't take it; don't keep waking it
                    self._log_write(entity_id, data)
                    await self.hass.services.async_call(
                        CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE,
                        {ATTR_ENTITY_ID: entity_id, **data}, blocking=True,
                    )
                    after = self.hass.states.get(entity_id)  # (recorded once it went out: a failed write is tried again)
                    self._follower_off_sent[entity_id] = (
                        data[ATTR_TEMPERATURE], after.attributes.get(ATTR_TEMPERATURE) if after else reported
                    )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not apply the Off fallback to %s: %s", entity_id, err)

    async def _async_set_source_mode(
        self, mode: str, exclude_followers: set[str] | None = None
    ) -> None:
        await self._async_set_follower_modes(mode, exclude_followers)
        state = self.source_state()
        if state is not None and state.state == mode:
            return
        self._mode_target = mode
        self._mode_write = dt_util.utcnow()
        self._log_write(self.source, {ATTR_HVAC_MODE: mode})
        await self.hass.services.async_call(
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: self.source, ATTR_HVAC_MODE: mode},
            blocking=True,
        )

    async def _async_set_follower_modes(
        self, mode: str, exclude: set[str] | None = None
    ) -> None:
        """Followers get the main thermostat's actual mode, when they have it."""
        for entity_id in self.followers:
            if exclude and entity_id in exclude:
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            await self._async_set_follower_mode(entity_id, state, mode)

    async def _async_set_follower_mode(self, entity_id: str, state: State, mode: str) -> None:
        """One follower to `mode`, when it has it; Heat/Cool it hasn't becomes Heat (Cool if that's all it has)."""
        modes = state.attributes.get(ATTR_HVAC_MODES) or []
        if mode == HVACMode.HEAT_COOL and mode not in modes:
            mode = next((m for m in (HVACMode.HEAT, HVACMode.COOL) if m in modes), mode)
        if state.state == mode or mode not in modes:
            return
        self._log_write(entity_id, {ATTR_HVAC_MODE: mode})
        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN, SERVICE_SET_HVAC_MODE, {ATTR_ENTITY_ID: entity_id, ATTR_HVAC_MODE: mode}, blocking=True
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Could not set %s to %s: %s", entity_id, mode, err)

    def _pick_mode(self) -> str:
        """Heat or Cool to start Heat/Cool emulation in."""
        state = self.source_state()
        current = state.state if state else None
        temp = self.current_temperature(state) if state else None
        heat, cool = self.setpoints()
        if temp is None:
            return current if current in (HVACMode.HEAT, HVACMode.COOL) else HVACMode.HEAT
        if temp <= heat:
            return HVACMode.HEAT
        if temp >= cool:
            return HVACMode.COOL
        if current in (HVACMode.HEAT, HVACMode.COOL):
            return current
        return HVACMode.HEAT if temp - heat <= cool - temp else HVACMode.COOL

    @callback
    def _changeover_tick(self, _now: datetime) -> None:
        self._evaluate_changeover()
        changed = self.runtime.accrue()
        if (outdoor := self.outdoor_temp()) is not None:
            self.runtime.add_degree_minutes(outdoor, self.degree_day_base)
            self._save_runtime()
        if changed:
            self._save_runtime()
            self._check_filter()
            self.async_notify_listeners()
        self._check_early()

    @callback
    def _midnight(self, _now: datetime) -> None:
        self.runtime.accrue()  # closes yesterday's share of a run that spans midnight
        self._save_runtime()
        self._check_trend()  # the windows move on even with no new runs (say, heating off for summer)
        self.async_notify_listeners()

    @callback
    def _save_runtime(self) -> None:
        if not self._runtime_pending:
            self._runtime_pending = True
            self._runtime_store.async_delay_save(self._runtime_data, 300)

    @callback
    def _evaluate_changeover(self, setpoint_change: bool = False) -> bool:
        """While emulating Heat/Cool, switch the thermostat between Heat and Cool when needed.

        Temperature drift only switches once the room is `changeover_margin` past the other
        set point, and at most every `changeover_minutes`, so the system doesn't flip-flop.
        A set point change (manual, hold, schedule, resume) is deliberate: it switches as
        soon as the room is on the wrong side of the new set point. Returns True if a
        switch was started.
        """
        if not self.emulating or self.window_suppressed:
            return False
        state = self.source_state()
        if state is None or state.state not in (HVACMode.HEAT, HVACMode.COOL):
            return False
        temp = self.current_temperature(state)
        if temp is None:
            return False
        now = dt_util.utcnow()
        current = state.state
        if self._mode_write and now - self._mode_write < timedelta(minutes=1):
            # A mode change is still reaching the thermostat.
            if not setpoint_change:
                return False
            if self._mode_target in (HVACMode.HEAT, HVACMode.COOL):
                current = self._mode_target
        heat, cool = self.setpoints()
        if setpoint_change:
            to_cool, to_heat = temp > cool, temp < heat
        else:
            if self._last_changeover and now - self._last_changeover < timedelta(minutes=self.changeover_minutes):
                return False
            to_cool = temp >= cool + self.changeover_margin
            to_heat = temp <= heat - self.changeover_margin
        if current == HVACMode.HEAT and to_cool:
            target = HVACMode.COOL
        elif current == HVACMode.COOL and to_heat:
            target = HVACMode.HEAT
        else:
            return False
        _LOGGER.info(
            "Heat/Cool: %s is %s (heat %s, cool %s), switching %s to %s",
            self.source, temp, heat, cool, current, target,
        )
        self._last_changeover = now
        self.hass.async_create_task(self._async_set_source_mode(target), f"{DOMAIN} changeover")
        return True

    @callback
    def _apply(self) -> None:
        """Set points changed: switch Heat/Cool side right away if needed, then write.

        When a switch starts, the resulting mode change triggers the write, so the
        battery-powered thermostat isn't sent the soon-to-be-unused set point first.
        """
        if not self._evaluate_changeover(setpoint_change=True):
            self._request_write()

    # ------------------------------------------------------------------ timers

    @callback
    def _reschedule(self) -> None:
        if self._timer_unsub:
            self._timer_unsub()
            self._timer_unsub = None
        candidates: list[datetime] = []
        if self.schedule_enabled and (nxt := self.next_change()):
            candidates.append(nxt[0])
        if self.hold and self.hold.until:
            candidates.append(self.hold.until)
        if self.vacation is not None:
            now = dt_util.utcnow()
            candidates.extend(t for t in (self.vacation["start"], self.vacation["end"]) if t > now)
        if candidates:
            self._timer_unsub = async_track_point_in_time(
                self.hass, self._on_timer, min(candidates)
            )

    @callback
    def _on_timer(self, _now: datetime) -> None:
        self._timer_unsub = None
        if (
            self.hold
            and self.hold.until
            and self.hold.until <= dt_util.utcnow() + timedelta(seconds=1)
        ):
            self.hold = None
            self._save()
        now = dt_util.utcnow() + timedelta(seconds=1)
        if self.vacation is not None and self.vacation["end"] <= now:
            before = self.vacation.get("before")
            self.vacation = None  # over: back to the schedule, like the end of a hold
            self._save()
            self._restore_after_vacation(before)
        elif self.vacation is not None and self.vacation["start"] <= now:
            if "before" not in self.vacation:
                self.vacation["before"] = self._plan_without_vacation()
                self._save()
            if self.hold is not None and (self.hold.started is None or self.hold.started < self.vacation["start"]):
                self.hold = None  # a hold from before the trip doesn't outlast its start
                self._save()
        if (pending := self._pending()) is not None and pending[2]:
            self._early = self._early_for = None  # a block started: its early start is over
        self._reschedule()
        self._sync_block()
        self.async_notify_listeners()

    def _schedule_in_charge(self) -> bool:
        """Nothing holds back the schedule's mode and fan: not paused, held, on vacation or Away."""
        return self.schedule_enabled and self.hold is None and not self.vacation_active() and not self._away_now()

    def _pending(self) -> tuple[str | None, str | None, bool] | None:
        """The (mode, fan, a block started) still to apply, or None.

        Every block start since `_applied_through` counts, a mode and a fan from the last block
        that named one, on top of what `_reapply` owes. A block that only continues the
        one before (past midnight) is no start, and the same settings later in the week are.
        """
        if self._applied_through is None:
            return None
        now = dt_util.utcnow()
        t = max(self._applied_through, now - timedelta(days=7))
        mode, fan = self._reapply or (None, None)
        started = False
        while (nxt := next_change(self.week, t)) is not None and nxt[0] <= now:
            started = True
            mode, fan = nxt[1].mode or mode, nxt[1].fan or fan
            t = nxt[0]
        if not started and self._reapply is None:
            return None
        return mode, fan, started

    @callback
    def _sync_block(self, quiet: bool = False) -> None:
        """Apply the mode and fan of the blocks that began since they were last dealt with.

        Only when the schedule is in charge: a hold, pause, vacation or Away applies them when it
        ends. Nothing to do (or held back) is a set point write, unless `quiet`.
        """
        pending = self._pending()
        if pending is None or not self._schedule_in_charge():
            if not quiet:
                self._apply()
            return
        mode, fan = self.effective_period_mode(pending[0]), pending[1]
        if self.window_suppressed:
            # What to come back to is these, until someone chooses otherwise meanwhile.
            if self._window_restore is not None:
                if mode:
                    self._window_restore["mode"] = mode
                if fan:
                    self._window_restore["fan"] = fan
                self._mark_applied()
                self._save()
            return
        if mode or fan:
            state = self.source_state()
            if state is None or state.state in UNAVAILABLE:
                # Still pending: _source_changed catches up when the thermostat is back.
                if not quiet:
                    self._apply()
                return
        self._mark_applied()
        if not mode and not fan:
            if not quiet:
                self._apply()
            return
        return self.hass.async_create_task(self._async_apply_block(mode, fan), f"{DOMAIN} enter period")

    @callback
    def _mark_applied(self) -> None:
        """Every block start so far has been dealt with: a restart must not redo them."""
        self._applied_through = dt_util.utcnow()
        self._reapply = self._reapply_base = None
        self._save()

    @callback
    def _enter_running(self) -> None:
        """Apply the running block's mode and fan, whatever was applied before."""
        self._owe_running()
        self._sync_block()

    def _owe_running(self) -> None:
        """Owe the running block's mode and fan on top of whatever block starts are still owed."""
        pending = self._pending()
        if pending is None:
            base = (None, None)
        elif pending[2] or self._reapply_base is None:
            base = (pending[0], pending[1])  # a block began since (or nothing was owed for this one): all of it stays owed
        else:
            base = self._reapply_base  # owed for this same block before: its mode and fan are replaced
        period = self.active()[2]
        self._reapply_base = base
        self._reapply = (period.mode or base[0], period.fan or base[1])
        self._applied_through = dt_util.utcnow()

    @callback
    def _migrate_applied(self) -> None:
        """Data stored without `applied_through`: work out what had been applied."""
        now = dt_util.utcnow()
        self._applied_through, self._reapply = now, None
        if (key := self._legacy_applied) is None:
            # Older still: the running block counts as applied, unless its start is being held back.
            if self.hold is not None or self.vacation_active() or self._away_now() or self.window_suppressed:
                self._reapply = (self.active()[2].mode, self.active()[2].fan)
            return
        day, index, start = key
        try:
            applied = self.week[day][index]
        except IndexError:
            applied = None
        if applied is not None and applied.start == start and (
            (day, index) == self.active()[:2] or applied.same_settings(self.active()[2])
        ):
            return  # the block that was applied is the one running
        local = dt_util.as_local(now)
        for back in range(8):
            moment = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=back) + timedelta(minutes=start)
            if moment.weekday() == day and moment <= local:
                self._applied_through = dt_util.as_utc(moment)
                return

    async def _async_apply_block(self, mode: str | None, fan: str | None) -> None:
        mode_changed = False
        if mode and self.proxy_mode() != mode:
            try:
                await self.async_set_mode(mode)  # also writes the set points for the new mode
                mode_changed = True
            except HomeAssistantError as err:
                _LOGGER.warning("Schedule: couldn't set %s to %s: %s", self.source, mode, err)
        if fan:
            await self.async_set_fan(fan)
        if not mode_changed:
            self._apply()

    def fan_modes(self) -> list[str]:
        state = self.source_state()
        return list(state.attributes.get(ATTR_FAN_MODES) or []) if state else []

    async def async_set_fan(self, fan: str) -> None:
        if self.window_suppressed:
            if self._window_restore is not None:
                self._window_restore["fan"] = fan
                self._save()
                self.async_notify_listeners()
            return
        state = self.source_state()
        if state is None or state.attributes.get(ATTR_FAN_MODE) == fan:
            return
        if fan not in self.fan_modes():
            _LOGGER.warning("Schedule: %s has no fan mode '%s'", self.source, fan)
            return
        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_FAN_MODE,
                {ATTR_ENTITY_ID: self.source, ATTR_FAN_MODE: fan},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Couldn't set %s fan to %s: %s", self.source, fan, err)

    @callback
    def _resync(self, _now: datetime) -> None:
        self._request_write()

    # ------------------------------------------------------------------ writing to the thermostat

    @callback
    def _request_write(self) -> None:
        self._write_requests += 1
        self.hass.async_create_task(self._writer.async_call(), f"{DOMAIN} write")

    @staticmethod
    def _needed(state: State, heat: float, cool: float) -> dict[str, float]:
        """The set_temperature data that would bring `state` to heat/cool ({} if it's there)."""
        attrs = state.attributes
        if state.state == HVACMode.HEAT_COOL:
            if not ComfortController._takes_range(state):
                return {}  # one target there: a low and a high would be rejected, nothing right to write
            if not (
                _same(attrs.get(ATTR_TARGET_TEMP_LOW), heat)
                and _same(attrs.get(ATTR_TARGET_TEMP_HIGH), cool)
            ):
                return {ATTR_TARGET_TEMP_LOW: heat, ATTR_TARGET_TEMP_HIGH: cool}
        elif state.state == HVACMode.HEAT:
            if not _same(attrs.get(ATTR_TEMPERATURE), heat):
                return {ATTR_TEMPERATURE: heat}
        elif state.state == HVACMode.COOL:
            if not _same(attrs.get(ATTR_TEMPERATURE), cool):
                return {ATTR_TEMPERATURE: cool}
        return {}

    def _log_write(self, entity_id: str, data: dict[str, Any]) -> None:
        self.write_log.append({"t": dt_util.utcnow().isoformat(), "entity_id": entity_id, **data})

    async def _async_write_followers(self, heat: float, cool: float, main_off: bool = False) -> None:
        """Copy the set points to the other thermostats on this schedule, in their own modes."""
        for entity_id in self.followers:
            state = self.hass.states.get(entity_id)
            if state is None or state.state in UNAVAILABLE:
                continue
            if (
                main_off
                and self.off_fallback_temperature is not None
                and HVACMode.OFF not in (state.attributes.get(ATTR_HVAC_MODES) or [])
            ):
                continue  # held at the Off fallback in Heat: that's its Off
            if not main_off:
                self._follower_off_sent.pop(entity_id, None)  # back on: its next Off is a new one
            low, high = (
                _as_float(state.attributes.get(ATTR_MIN_TEMP)),
                _as_float(state.attributes.get(ATTR_MAX_TEMP)),
            )
            offset = self.follower_offset(entity_id)
            f_heat, f_cool = guard(
                heat + offset, cool + offset, None, self.deadband,
                low if low is not None else heat + offset, high if high is not None else cool + offset,
            )
            data = self._needed(state, f_heat, f_cool)
            if (
                data
                and self._follower_sent.get(entity_id, ({},))[0] == data
                and all(_rounded(state.attributes.get(key), want, state, self._unit()) for key, want in data.items())
            ):
                continue  # this went out already and it's within a step of it: the follower rounds, it's in place
            if not data:
                self._follower_sent.pop(entity_id, None)
                continue
            reported = {key: state.attributes.get(key) for key in data}
            sent, repeats, last_reported = self._follower_sent.get(entity_id, ({}, 0, {}))
            # A different reported value (someone changed it by hand) starts the count again.
            repeats = repeats + 1 if sent == data and last_reported == reported else 1
            self._follower_sent[entity_id] = (data, repeats, reported)
            if repeats > MAX_REPEAT_WRITES + 1:
                continue  # it won't take it; don't keep waking it
            self._log_write(entity_id, data)
            try:
                await self.hass.services.async_call(
                    CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not update %s: %s", entity_id, err)

    async def _async_write(self) -> None:
        requests = self._write_requests
        try:
            await self._async_write_now()
        finally:
            if self._write_requests != requests:
                # Asked again while this ran, and the debouncer drops a request that lands during a run.
                self._request_write()

    async def _async_write_now(self) -> None:
        if self.window_suppressed:
            await self._async_apply_window_off()
            return
        main_off = self._main_off()
        if self.virtual_off:
            # Periodic resync keeps the primary fallback in place, but follower
            # mode changes remain tied to an actual mode transition.
            await self._async_apply_virtual_off(sync_followers=False)
        desired = self.desired()
        if desired is not None and self.followers:
            # Followers still get the schedule while the main thermostat is Off: one turned
            # back on by hand follows it (one that's off has nothing to set).
            await self._async_write_followers(desired[0], desired[1], main_off=main_off)
        if main_off:
            return
        state = self.source_state()
        if desired is None or state is None or state.state in UNAVAILABLE:
            return
        heat, cool, _ = desired
        attrs = state.attributes
        data = self._needed(state, heat, cool)
        if not data:
            self._repeats = 0
            self._failed_write = None
            if not self._mode_ours:
                self._mode_seen = None  # nothing to overwrite after a wall mode change
            return

        if data == self._expected and self._last_write is not None:
            # We already sent exactly this and the thermostat still reports something else
            # (it may round, clamp, or enforce a wider deadband). Don't keep waking a
            # battery-powered device with the same command.
            self._repeats += 1
            if self._repeats > MAX_REPEAT_WRITES:
                if self._repeats == MAX_REPEAT_WRITES + 1:
                    _LOGGER.warning(
                        "%s still reports %s after being set to %s; not retrying until the plan changes",
                        self.source,
                        {key: attrs.get(key) for key in data},
                        data,
                    )
                return
        else:
            self._repeats = 0
        await self._async_send(state, data)

    async def _async_write_once(self, heat: float, cool: float) -> None:
        """Set the thermostat and its followers to heat/cool now, outside the plan (nothing keeps them there)."""
        if self.virtual_off:
            await self._async_apply_virtual_off(sync_followers=False)
        else:
            state = self.source_state()
            if state is not None and state.state not in UNAVAILABLE and (data := self._needed(state, heat, cool)):
                await self._async_send(state, data)
        if self.followers and not self.window_suppressed:
            await self._async_write_followers(heat, cool, main_off=self._main_off())

    async def _async_send(self, state: State, data: dict[str, float]) -> None:
        attrs = state.attributes
        # Record what we expect *before* sending: Z-Wave may report the new value while
        # the call is still in flight, and that echo must not look like a wall change.
        self._expected = dict(data)
        self._before_write = {key: attrs.get(key) for key in data}
        self._last_write = dt_util.utcnow()
        self._recent_writes = [w for w in self._recent_writes if self._last_write - w[0] < WRITE_GRACE]
        recent = (self._last_write, dict(data), dict(self._before_write))
        self._recent_writes.append(recent)
        repeated = self._failed_write == data  # turned away again: it was warned about already
        self._log_write(self.source, data)
        _LOGGER.debug("Writing %s to %s", data, self.source)
        try:
            await self.hass.services.async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                {ATTR_ENTITY_ID: self.source, **data},
                blocking=True,
            )
        except HomeAssistantError as err:
            # No grace window or repeat counting for a write that never went out: it's tried again each time.
            self._last_write = None
            if recent in self._recent_writes:
                self._recent_writes.remove(recent)
            self._failed_write = dict(data)
            (_LOGGER.debug if repeated else _LOGGER.warning)("Could not update %s: %s (will retry)", self.source, err)
        else:
            self._failed_write = None

    # ------------------------------------------------------------------ reacting to the thermostat

    @callback
    def _source_changed(self, event: Event[EventStateChangedData]) -> None:
        old = event.data["old_state"]
        new = event.data["new_state"]
        if new is None:
            # The thermostat entity was removed or renamed: nothing is heating or cooling now.
            self.health.source_removed()
            was_running = self.runtime.running
            self.runtime.update(None, self.cooling_enabled)
            if was_running:
                self._save_runtime()
            return
        if self._limits_pending and self._limits_known():
            self._apply_limits()
        self.health.update(new)
        was_running = self.runtime.running
        self.runtime.update(new, self.cooling_enabled)
        if was_running:
            self._save_runtime()

        if (
            self.window_suppressed
            and self._window_phase == "delay"
            and not self._window_open
            and new.state not in UNAVAILABLE
            and (old is None or old.state in UNAVAILABLE)
            and (self._window_resume_at is None or self._window_resume_at <= dt_util.utcnow())
        ):
            # The window closed while the thermostat couldn't be reached: now it can be put back.
            self.hass.async_create_task(self._async_resume_window(), f"{DOMAIN} resume after window")
            return
        if self.window_suppressed:
            if old is not None and new.state != old.state and self._mode_target == new.state:
                self._mode_target = self._mode_write = None  # the pause's own mode write, echoed
            # The plan keeps running underneath, but the physical thermostat must stay off.
            # In particular, do not turn an Off/fallback report into a hold or stop emulation.
            self.hass.async_create_task(
                self._async_apply_window_off(), f"{DOMAIN} enforce window pause"
            )
            self.async_notify_listeners()
            return

        seen = self._last_seen_mode
        if new.state not in UNAVAILABLE and seen != self.proxy_mode():
            self._last_seen_mode = self.proxy_mode()
            self._save()
        invalid_heat_only_mode = (
            not self.cooling_enabled and new.state in (HVACMode.COOL, HVACMode.HEAT_COOL)
        )
        if invalid_heat_only_mode:
            if not self._heat_only_correction_attempted:
                self._heat_only_correction_attempted = True
                modes = new.attributes.get(ATTR_HVAC_MODES) or []
                # Heat first: someone who picked Heat/Cool still wants the house warm.
                safe_mode = (
                    HVACMode.HEAT if HVACMode.HEAT in modes
                    else HVACMode.OFF if HVACMode.OFF in modes
                    else None
                )
                if safe_mode is None:
                    _LOGGER.warning(
                        "%s entered %s while cooling is disabled, but it advertises neither "
                        "Heat nor Off; leaving it unchanged",
                        self.source,
                        new.state,
                    )
                else:
                    _LOGGER.warning(
                        "%s entered %s while cooling is disabled; switching once to supported mode %s",
                        self.source,
                        new.state,
                        safe_mode,
                    )
                    # From virtual Off, Heat is the fallback's own mode: stay Off, don't turn heating on.
                    self.hass.async_create_task(
                        self._async_apply_virtual_off() if self.virtual_off else self.async_set_mode(safe_mode),
                        f"{DOMAIN} heat-only safety",
                    )
            self.async_notify_listeners()
            return
        self._heat_only_correction_attempted = False

        if old is None or old.state in UNAVAILABLE:
            if new.state not in UNAVAILABLE:
                self._repeats = 0  # reachable again: a write it turned away before gets its tries again
                self._adopt_source_mode(new)  # it may be back in a Heat/Cool we don't use
                self._run_vacation_restore()
                owed = self._sync_block(quiet=True)
                self._request_write()
                if self.followers:
                    self.hass.async_create_task(self._async_followers_rejoin(seen, owed), f"{DOMAIN} follower modes")
        elif new.state != old.state:
            # Mode changed (card, voice or wall): each mode needs different set points.
            ours = (
                self._mode_target == new.state
                and self._mode_write is not None
                and dt_util.utcnow() - self._mode_write < WRITE_GRACE
            )
            if ours:
                self._mode_target = self._mode_write = None  # consumed: a later change by hand isn't ours
            if self.emulating and not ours and new.state not in UNAVAILABLE:
                # Someone picked a mode at the wall or on the raw entity: they're in charge now.
                _LOGGER.info("%s set to %s outside Comfort Schedule; stopping Heat/Cool switching", self.source, new.state)
                self.emulating = False
                self._save()
            if not self.emulating:
                self.note_mode(new.state)
            if not ours and self.followers and new.state not in UNAVAILABLE:
                # Our own mode writes already went to the followers; this one came from the wall.
                self.hass.async_create_task(
                    self._async_followers_follow_wall(new.state, old.state == HVACMode.OFF), f"{DOMAIN} follower modes"
                )
            self._mode_seen = dt_util.utcnow()
            self._mode_ours = ours
            self._request_write()
        elif (external := self._external_change(old, new)) is not None:
            heat, cool, changed = external
            cur_heat, cur_cool = self.setpoints()
            if self.virtual_off or not (_same(heat, cur_heat) and _same(cool, cur_cool)):
                _LOGGER.debug("Set point changed outside Comfort Schedule; holding %s/%s", heat, cool)
                self.hass.async_create_task(self.async_set_hold(heat, cool, changed))
        self._evaluate_changeover()
        self.async_notify_listeners()

    def _write_echoed(self, new: State) -> bool:
        """True once the thermostat reports what we wrote after the latest mode change."""
        if not self._expected or self._last_write is None or self._last_write < self._mode_seen:
            return False
        return all(
            (value := new.attributes.get(key)) is not None
            and (_same(value, want) or _rounded(value, want, new, self._unit()))
            for key, want in self._expected.items()
        )

    def _external_change(self, old: State, new: State) -> tuple[float, float, str | None] | None:
        """Detect a set point change made at the wall unit or on the raw entity."""
        if new.state in UNAVAILABLE or self.desired() is None:
            return None
        if self._mode_seen and dt_util.utcnow() - self._mode_seen < WRITE_GRACE:
            # Right after a mode change the thermostat reports the set point it had stored
            # for that mode; we're about to overwrite it, so it isn't a person at the wall.
            # After a mode change at the wall this lasts only until the echo of our write
            # (or WRITE_GRACE if none comes), so a set point a minute later starts a hold.
            if self._mode_ours or not self._write_echoed(new):
                return None
            self._mode_seen = None
        in_grace = self._last_write is not None and dt_util.utcnow() - self._last_write < WRITE_GRACE
        heat, cool = self.setpoints()
        if new.state == HVACMode.HEAT_COOL:
            keys = (ATTR_TARGET_TEMP_LOW, ATTR_TARGET_TEMP_HIGH)
        elif new.state in (HVACMode.HEAT, HVACMode.COOL):
            keys = (ATTR_TEMPERATURE,)
        else:
            return None

        if in_grace and new.state == HVACMode.HEAT_COOL and self._expected.keys() == set(keys):
            low, high = (_as_float(new.attributes.get(key)) for key in keys)
            want_low, want_high = (self._expected[key] for key in keys)
            if low is not None and high is not None and (
                (_same(low, want_low) and high > want_high and not _same(high, want_high))
                or (_same(high, want_high) and low < want_low and not _same(low, want_low))
            ):
                return None  # one side is what we sent, the other moved out: the thermostat's own gap, not a person

        moved = False
        for key in keys:
            before = old.attributes.get(key)
            after = new.attributes.get(key)
            if after is None or _same(before, after):
                continue
            if in_grace and key in self._expected and _same(after, self._expected[key]):
                continue
            if in_grace and key in self._expected and _rounded(after, self._expected[key], new, self._unit()):
                # Our write, as the thermostat stored it (68.5 shows as 69; 71 as 70.5 in half °C).
                continue
            if in_grace and key in self._before_write and _same(after, self._before_write[key]):
                # A late report of the value from before our write, not a person at the wall.
                continue
            if any(
                dt_util.utcnow() - when < WRITE_GRACE
                and ((key in sent and (_same(after, sent[key]) or _rounded(after, sent[key], new, self._unit())))
                     or (key in before and _same(after, before[key])))
                for when, sent, before in self._recent_writes
            ):
                continue  # a late report of an earlier write (or what it replaced), not a person at the wall
            moved = True
        if not moved:
            return None

        attrs = new.attributes
        if new.state == HVACMode.HEAT_COOL:
            low = _as_float(attrs.get(ATTR_TARGET_TEMP_LOW))
            high = _as_float(attrs.get(ATTR_TARGET_TEMP_HIGH))
            if low is None or high is None:
                return None
            changed = "heat" if not _same(low, heat) and _same(high, cool) else (
                "cool" if _same(low, heat) else None
            )
            return low, high, changed
        target = _as_float(attrs.get(ATTR_TEMPERATURE))
        if target is None:
            return None
        if new.state == HVACMode.HEAT:
            return target, cool, "heat"
        return heat, target, "cool"
