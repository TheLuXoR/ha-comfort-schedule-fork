"""Watch heating/cooling runs and flag ones that aren't moving the temperature."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.core import CALLBACK_TYPE, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    EVENT_PROBLEM,
    PROBLEM_NO_PROGRESS,
    PROBLEM_WRONG_WAY,
    RUN_GAP,
    WRONG_WAY_MIN_MINUTES,
)

if TYPE_CHECKING:
    from .controller import ComfortController

_LOGGER = logging.getLogger(__name__)

RUNNING = (HVACAction.HEATING, HVACAction.COOLING)


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class HealthMonitor:
    """Track the current run and raise/clear a problem."""

    def __init__(self, controller: ComfortController) -> None:
        self._c = controller
        self.action: str | None = None
        self.run_start: datetime | None = None
        self.start_temp: float | None = None
        # What the warnings measure from: the run start, moved forward when the set point moves
        # away from the room (run_start/start_temp stay the run's, for runtime and learning).
        self.warn_start: datetime | None = None
        self.warn_temp: float | None = None
        self.last_temp: float | None = None
        # What learning measures from: the run start, moved forward when the set point moves away
        # from a room that was holding it (the hold before isn't part of the recovery).
        self.learn_start: datetime | None = None
        self.learn_temp: float | None = None
        # When (and at what temperature) the room first got to the set point band in this run, so
        # learning measures the recovery and not the hours spent holding the set point afterwards.
        self.reach_at: datetime | None = None
        self.reach_temp: float | None = None
        self.started_at_target = False
        self.heat_target: float | None = None
        self.cool_target: float | None = None
        # When the thermostat last stopped reporting the run (it ends after RUN_GAP).
        self.paused_at: datetime | None = None
        # When the temperature first went the wrong way in this run, if it still is.
        self.wrong_since: datetime | None = None
        self.problem: str | None = None
        self.problem_since: datetime | None = None
        self.problem_action: str | None = None
        self.problem_detail: dict[str, Any] = {}
        # The numbers in the open problem's message, kept for once the run (and its warning clock) has ended.
        self.problem_minutes: int | None = None
        self.problem_change: float | None = None
        self._unsub_tick: CALLBACK_TYPE | None = None

    @property
    def issue_id(self) -> str:
        return f"hvac_problem_{self._c.entry.entry_id}"

    @callback
    def async_start(self, state: State | None) -> None:
        if state is not None:
            self.update(state)
        self._unsub_tick = async_track_time_interval(
            self._c.hass, self._tick, timedelta(minutes=1)
        )

    @callback
    def async_stop(self) -> None:
        if self._unsub_tick:
            self._unsub_tick()
            self._unsub_tick = None

    def run_minutes(self) -> int:
        if self.run_start is None:
            return 0
        return int((dt_util.utcnow() - self.run_start).total_seconds() // 60)

    def _warn_minutes(self) -> int:
        if self.warn_start is None:
            return 0
        return int((dt_util.utcnow() - self.warn_start).total_seconds() // 60)

    def _warn_progress(self) -> float | None:
        """Like progress(), but since the warning clock started (the last set point move away from the room)."""
        if self.warn_temp is None or self.last_temp is None or self.action is None:
            return None
        delta = self.last_temp - self.warn_temp
        return delta if self.action == HVACAction.HEATING else -delta

    def progress(self) -> float | None:
        """Temperature movement toward the set point since the run started (negative = wrong way)."""
        if self.start_temp is None or self.last_temp is None or self.action is None:
            return None
        delta = self.last_temp - self.start_temp
        return delta if self.action == HVACAction.HEATING else -delta

    def as_dict(self) -> dict[str, Any]:
        progress = self.progress()
        return {
            "problem": self.problem,
            "problem_since": self.problem_since.isoformat() if self.problem_since else None,
            "action": self.action,
            "run_minutes": self.run_minutes(),
            "progress": round(progress, 1) if progress is not None else None,
            # What the problem message measures (since the warning clock started); only while one is open.
            # Once the run has ended (warning still open) the numbers the message gave.
            "warn_minutes": (
                (self._warn_minutes() if self.warn_start is not None else self.problem_minutes) if self.problem else None
            ),
            "warn_change": (
                (round(warn, 1) if (warn := self._warn_progress()) is not None else self.problem_change)
                if self.problem
                else None
            ),
        }

    @callback
    def update(self, state: State) -> None:
        """Called on every thermostat state change."""
        action = state.attributes.get(ATTR_HVAC_ACTION)
        if action == HVACAction.COOLING and not self._c.cooling_enabled:
            action = None
        temp = self._c.current_temperature(state)
        if temp is not None:
            self.last_temp = temp
        attrs = state.attributes
        # Range-capable thermostats report low/high as None outside heat_cool.
        low, high = _as_float(attrs.get(ATTR_TARGET_TEMP_LOW)), _as_float(attrs.get(ATTR_TARGET_TEMP_HIGH))
        single = _as_float(attrs.get(ATTR_TEMPERATURE))
        old_heat, old_cool = self.heat_target, self.cool_target
        was_holding = self.action is not None and self._at_target()  # against the old target
        self.heat_target = low if low is not None else single
        self.cool_target = high if high is not None else single
        # A run that was holding the room at its set point starts over, as far as warnings go,
        # when the target moves away from the room (heat up, cool down): it wasn't failing to
        # reach a goal that didn't exist yet. A run that never got there keeps its clock, or
        # nudging the set point up would hide a system that isn't working.
        receded = was_holding and (
            (
                self.action == HVACAction.HEATING
                and old_heat is not None
                and self.heat_target is not None
                and self.heat_target > old_heat
            )
            or (
                self.action == HVACAction.COOLING
                and old_cool is not None
                and self.cool_target is not None
                and self.cool_target < old_cool
            )
        )
        moved = receded and self.problem is None

        if state.state == HVACMode.OFF:
            if self.action is not None:
                self._run_ended()
            self._clear("The system was turned off, so the warning was cleared.")
            return

        if action in RUNNING:
            if action != self.action:
                if self.action is not None:
                    self._run_ended()
                self.action = action
                self.run_start = dt_util.utcnow()
                self.start_temp = temp
                self.warn_start = self.run_start
                self.warn_temp = temp
                self.learn_start = self.run_start
                self.learn_temp = temp
                self.wrong_since = None
                self.reach_at = self.reach_temp = None
                self.started_at_target = self._at_target()
            elif self.start_temp is None:
                self.start_temp = temp
                self.warn_temp = temp
                self.learn_start = self.learn_start or dt_util.utcnow()
                self.learn_temp = temp
                self.started_at_target = self._at_target()
            self.paused_at = None
        elif self.action is not None and self.paused_at is None:
            # A short idle blip between updates keeps the run going.
            self.paused_at = dt_util.utcnow()

        if moved and self.action is not None:
            self.warn_start = dt_util.utcnow()
            self.warn_temp = self.last_temp
            self.wrong_since = None

        if receded and self.action is not None and self.last_temp is not None and not self._at_target():
            # Learning starts over from here, whether or not a warning is open: the recovery to
            # the new set point is what it measures, not the hold before it.
            origin = self.learn_start or self.run_start
            if (
                self.reach_at is not None
                and self.reach_temp is not None
                and not self.started_at_target
                and origin is not None
                and self.learn_temp is not None
            ):
                # The leg that reached the old set point is a recovery too: report it before starting over.
                delta = self.reach_temp - self.learn_temp
                gained = delta if self.action == HVACAction.HEATING else -delta
                if round(gained, 2) < self._c.min_progress:
                    gained = None  # (the floor of _run_ended)
                self._c.run_finished(self.action, (self.reach_at - origin).total_seconds() / 60, gained)
            self.learn_start = dt_util.utcnow()
            self.learn_temp = self.last_temp
            self.reach_at = self.reach_temp = None
            self.started_at_target = False

        if (
            self.action is not None
            and self.paused_at is None
            and self.reach_at is None
            and not self.started_at_target
            and self.start_temp is not None
            and self._at_target()
        ):
            self.reach_at, self.reach_temp = dt_util.utcnow(), self.last_temp

        self._evaluate()
        if self.action is None and self.problem and self._at_target(
            self.problem_action, self._c.min_progress / 2
        ):
            self._clear()

    @callback
    def _tick(self, _now: datetime) -> None:
        if self.action is not None:
            self._evaluate()
            self._c.async_notify_listeners()

    def _at_target(self, action: str | None = None, near: float | None = None) -> bool:
        """The room is at (or close to) the set point for this run, so the run is doing its job.

        Within "progress that counts" of the set point counts: a variable-speed heat pump
        can run for hours holding the room just short of it, which isn't a problem. A system
        that has stopped working lets the room drift further away, and still gets flagged.

        Raising uses the full band; clearing passes a narrower one, so a room sitting on the
        edge of the band doesn't raise and clear a warning every other minute.
        """
        action = action or self.action
        temp = self.last_temp
        if temp is None:
            return False
        if near is None:
            near = self._c.min_progress
        if action == HVACAction.HEATING:
            return self.heat_target is not None and temp >= self.heat_target - near
        if action == HVACAction.COOLING:
            return self.cool_target is not None and temp <= self.cool_target + near
        return False

    def _worked(self) -> bool:
        progress = self._warn_progress()
        return self._at_target(near=self._c.min_progress / 2) or (
            progress is not None and progress >= self._c.min_progress
        )

    @callback
    def _run_ended(self) -> None:
        if self.problem and self._worked():
            self._clear()
        if self.action is not None and self.run_start is not None:
            # Up to when it stopped, not the end of the idle gap that confirmed it.
            end = self.paused_at or dt_util.utcnow()
            origin, origin_temp = self.learn_start or self.run_start, self.learn_temp
            minutes = (end - origin).total_seconds() / 60
            gained = None
            if origin_temp is not None and self.last_temp is not None:
                delta = self.last_temp - origin_temp
                gained = delta if self.action == HVACAction.HEATING else -delta
            if self.reach_at is not None and self.reach_temp is not None and origin_temp is not None:
                # Learn from the recovery: up to when the room got to the set point, not the hold after.
                minutes = (min(self.reach_at, end) - origin).total_seconds() / 60
                delta = self.reach_temp - origin_temp
                gained = delta if self.action == HVACAction.HEATING else -delta
                if round(gained, 2) < self._c.min_progress:
                    gained = None  # a degree or less to the edge of the band is sensor noise, not a rate
            elif self.started_at_target:
                gained = None  # it was already there: nothing to learn about how fast it gets there
            self._c.run_finished(self.action, minutes, gained)
        self.action = None
        self.run_start = None
        self.start_temp = None
        self.warn_start = None
        self.warn_temp = None
        self.learn_start = None
        self.learn_temp = None
        self.paused_at = None
        self.wrong_since = None
        self.reach_at = None
        self.reach_temp = None
        self.started_at_target = False

    @callback
    def source_removed(self) -> None:
        """The thermostat entity is gone: end the run and drop its warning."""
        if self.action is not None:
            self._run_ended()
        self._clear("The thermostat is no longer available, so the warning was cleared.")

    @callback
    def _evaluate(self) -> None:
        if self.action is None:
            return
        if self.paused_at is not None:
            if dt_util.utcnow() - self.paused_at > RUN_GAP:
                self._run_ended()
            return
        progress = self._warn_progress()
        if progress is None:
            return
        minutes = self._warn_minutes()

        if self.problem:
            if self._worked():
                self._clear()
            return
        if not self._c.health_warnings:
            return  # runs are still tracked (runtime, learning), just never warned about

        now = dt_util.utcnow()
        if minutes >= WRONG_WAY_MIN_MINUTES and progress <= -self._c.wrong_way:
            # One sensor tick the wrong way is normal; it has to last.
            if self.wrong_since is None:
                self.wrong_since = now
            elif now - self.wrong_since > timedelta(minutes=WRONG_WAY_MIN_MINUTES) and not self._at_target():
                # Inside the band the room is as good as there; the timer keeps running so a
                # room that drifts out of it after a long wrong-way spell is flagged at once.
                self._raise(PROBLEM_WRONG_WAY, minutes, progress)
                return
        else:
            self.wrong_since = None

        limit = (
            self._c.heat_minutes
            if self.action == HVACAction.HEATING
            else self._c.cool_minutes
        )
        if minutes >= limit and progress < self._c.min_progress and not self._at_target():
            self._raise(PROBLEM_NO_PROGRESS, minutes, progress)

    def _describe(self, reason: str, minutes: int, progress: float) -> tuple[str, str, str]:
        """Title, the full message, and the advice part alone (the card already shows the numbers)."""
        unit = self._c.hass.config.units.temperature_unit
        verb = "Heating" if self.action == HVACAction.HEATING else "Cooling"
        name = self._c.entry.title
        if reason == PROBLEM_WRONG_WAY:
            title = f"{name}: temperature going the wrong way"
            advice = (
                "The blower may be pushing unheated air, for example if the igniter "
                "or flame sensor failed and the burner never lit."
                if self.action == HVACAction.HEATING
                else "The AC may not be cooling, for example low refrigerant or a "
                "stopped outdoor unit."
            )
            message = (
                f"{verb} for {minutes} min, but the temperature moved "
                f"{abs(progress):.1f}{unit} the wrong way. {advice}"
            )
        else:
            title = f"{name}: {verb.lower()} without progress"
            advice = (
                "Check the filter, the vents, and whether the "
                f"{'furnace' if self.action == HVACAction.HEATING else 'AC'} is actually running."
            )
            message = f"{verb} for {minutes} min with only {progress:+.1f}{unit} of change. {advice}"
        return title, message, advice

    @callback
    def _raise(self, reason: str, minutes: int, progress: float) -> None:
        self.problem = reason
        self.problem_action = self.action
        self.problem_since = dt_util.utcnow()
        title, message, advice = self._describe(reason, minutes, progress)
        self.problem_detail = {"title": title, "message": message, "advice": advice}
        self.problem_minutes, self.problem_change = minutes, round(progress, 1)
        _LOGGER.warning("%s: %s", title, message)

        hass = self._c.hass
        ir.async_create_issue(
            hass,
            DOMAIN,
            self.issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="hvac_problem",
            translation_placeholders={"title": title, "message": message},
        )
        hass.bus.async_fire(
            EVENT_PROBLEM,
            {
                "entity_id": self._c.climate_entity_id,
                "reason": reason,
                "run_minutes": minutes,
                "progress": round(progress, 1),
            },
        )
        self._c.async_send_notification(title, message)
        self._c.async_notify_listeners()

    @callback
    def _clear(self, message: str = "The temperature is moving toward the set point again.") -> None:
        if not self.problem:
            return
        title = f"{self._c.entry.title}: HVAC back to normal"
        self.problem = None
        self.problem_since = None
        self.problem_detail = {}
        self.problem_minutes = self.problem_change = None
        ir.async_delete_issue(self._c.hass, DOMAIN, self.issue_id)
        self._c.async_send_notification(title, message)
        self._c.async_notify_listeners()
