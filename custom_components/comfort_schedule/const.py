"""Constants for Comfort Schedule."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "comfort_schedule"

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
]

STORAGE_VERSION = 1

# Config entry data
CONF_CLIMATE = "climate_entity"
# The thermostat's entity registry id (survives a rename of its entity id); added to older entries at setup.
CONF_CLIMATE_REGISTRY_ID = "climate_registry_id"
CONF_INITIAL_SCHEDULE = "initial_schedule"
# Set when the entry was pointed at another thermostat: the next load forgets the old one's stored state.
CONF_SOURCE_CHANGED = "source_changed"

# Options
CONF_DEADBAND = "deadband"
CONF_COOLING_ENABLED = "cooling_enabled"
CONF_OFF_FALLBACK = "off_fallback_temperature"
CONF_NOTIFY = "notify_entity"
CONF_HOLD_DEFAULT = "hold_default"
CONF_HEALTH_WARNINGS = "health_warnings"
CONF_HEAT_MINUTES = "heat_minutes"
CONF_COOL_MINUTES = "cool_minutes"
CONF_MIN_PROGRESS = "min_progress"
CONF_WRONG_WAY = "wrong_way"
CONF_CHANGEOVER_MARGIN = "changeover_margin"
CONF_CHANGEOVER_MINUTES = "changeover_minutes"
CONF_FORCE_EMULATION = "force_heat_cool_emulation"
CONF_OUTDOOR = "outdoor_entity"
CONF_PRESENCE = "presence_entities"
CONF_AWAY_HEAT = "away_heat"
CONF_AWAY_COOL = "away_cool"
CONF_AWAY_DELAY = "away_delay"
CONF_FILTER_HOURS = "filter_hours"
CONF_HEAT_COST = "heat_cost"
CONF_COOL_COST = "cool_cost"
CONF_FOLLOWERS = "follower_entities"
CONF_FOLLOWER_OFFSETS = "follower_offsets"  # {entity_id: degrees added to both set points}
CONF_SIMILAR_WEATHER = "similar_weather"
CONF_DEGREE_DAY_BASE = "degree_day_base"
CONF_EARLY_START = "early_start_max"
CONF_TREND_DROP = "trend_drop"
CONF_SUGGESTIONS = "suggestions"
CONF_COLD_SNAP_BELOW = "cold_snap_below"
CONF_COLD_SNAP_SETBACK = "cold_snap_setback"
CONF_ROOM_SENSOR = "room_temperature_sensor"
CONF_TRV_INPUT = "external_temperature_input"
CONF_WINDOWS = "window_entities"
CONF_WINDOW_DELAY = "window_delay"
CONF_WINDOW_OPEN_DELAY = "window_open_delay"
CONF_WINDOW_UNAVAILABLE = "window_unavailable_behavior"

DEFAULT_HOLD = "next_period"
DEFAULT_HEAT_MINUTES = 45
DEFAULT_COOL_MINUTES = 60
# Degree defaults by unit: a °C is almost two °F.
DEFAULT_MIN_PROGRESS = {"°F": 1.0, "°C": 0.5}
DEFAULT_WRONG_WAY = {"°F": 0.8, "°C": 0.4}
# Heat/Cool for thermostats that only have Heat and Cool: switch modes once the room is
# this far past the other set point, and no more often than every N minutes.
DEFAULT_CHANGEOVER_MARGIN = {"°F": 1.0, "°C": 0.5}
DEFAULT_CHANGEOVER_MINUTES = 30
# Presence: wait this long after the last person leaves before switching to the away set points.
DEFAULT_AWAY_DELAY = 10
# Filter reminder after this many hours of heating plus cooling (0 turns it off).
DEFAULT_FILTER_HOURS = 300
# Early start: start at most this many minutes before a block (0 turns it off).
DEFAULT_EARLY_START = 0
# Cold snap guard: when the forecast low reaches CONF_COLD_SNAP_BELOW (unset = off), heat set
# points stay within this many degrees of the warmest heat set point of today and tomorrow.
DEFAULT_COLD_SNAP_SETBACK = {"°F": 3.0, "°C": 1.5}
# Warn when runs get this much slower (percent) than they used to be (0 turns it off).
DEFAULT_TREND_DROP = 25
DEFAULT_WINDOW_DELAY = 2.0
DEFAULT_WINDOW_OPEN_DELAY = 0.0

WINDOW_LAST_KNOWN = "last_known"
WINDOW_CLOSED = "closed"
WINDOW_OPEN = "open"
WINDOW_UNAVAILABLE_CHOICES = [WINDOW_LAST_KNOWN, WINDOW_CLOSED, WINDOW_OPEN]

HOLD_NEXT_PERIOD = "next_period"
HOLD_INDEFINITE = "indefinite"
HOLD_CHOICES = [HOLD_NEXT_PERIOD, "120", "240", HOLD_INDEFINITE]

# Schedule granularity, minutes
STEP_MINUTES = 5
MINUTES_PER_DAY = 1440

# Many thermostats run on batteries: coalesce rapid changes into one write.
WRITE_COOLDOWN = 2.0
# After we write, ignore unexpected set point reports for this long so the
# device catching up is not mistaken for someone changing it at the wall.
WRITE_GRACE = timedelta(seconds=120)
# Re-check that the thermostat matches the plan this often (writes only on mismatch).
RESYNC_INTERVAL = timedelta(minutes=10)
# Resend an identical command at most this many times if the thermostat won't take it.
MAX_REPEAT_WRITES = 2

# Health monitor
# Wrong way is checked from this many minutes into a run, and must then last longer than this.
WRONG_WAY_MIN_MINUTES = 10
# An idle gap this short between two heating (or cooling) updates counts as the same run.
RUN_GAP = timedelta(minutes=2)
PROBLEM_NO_PROGRESS = "no_progress"
PROBLEM_WRONG_WAY = "wrong_way"
EVENT_PROBLEM = f"{DOMAIN}_problem"

SERVICE_SET_SCHEDULE = "set_schedule"
SERVICE_SET_HOLD = "set_hold"
SERVICE_RESUME = "resume_schedule"
SERVICE_PAUSE = "pause_schedule"
SERVICE_SET_VACATION = "set_vacation"
SERVICE_CANCEL_VACATION = "cancel_vacation"
SERVICE_FILTER_CHANGED = "filter_changed"
SERVICE_APPLY_SUGGESTION = "apply_suggestion"
SERVICE_DISMISS_SUGGESTION = "dismiss_suggestion"
SERVICE_RESUME_WINDOW = "resume_window_pause"

# Degree-days are counted against this outdoor base temperature (°F, °C).
DEGREE_DAY_BASE = {"°F": 65.0, "°C": 18.0}
# Outdoor temperatures this close count as "similar weather" for early start and the slowdown check.
SIMILAR_WEATHER = {"°F": 10.0, "°C": 5.5}

ATTR_SCHEDULE = "schedule"
ATTR_DURATION = "duration"
ATTR_HEAT = "heat"
ATTR_COOL = "cool"
ATTR_START = "start"
ATTR_END = "end"
ATTR_ID = "id"

FRONTEND_URL = "/comfort_schedule_static"
FRONTEND_FILE = "comfort-schedule-cards.js"
