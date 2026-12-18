<p align="center">
  <img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/custom_components/comfort_schedule/brand/icon@2x.png" width="96" alt="">
</p>

<h1 align="center">Comfort Schedule</h1>

<p align="center">
  A Nest-style weekly heat/cool schedule for any Home Assistant thermostat,<br>
  with dashboard cards to run it, edit it and keep an eye on your HVAC.
</p>

<p align="center">
  <a href="https://github.com/InspireNXE/ha-comfort-schedule/releases/latest"><img src="https://img.shields.io/github/v/release/InspireNXE/ha-comfort-schedule" alt="Latest release"></a>
  <a href="https://hacs.xyz"><img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg" alt="HACS Default"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2026.9%2B-03A9F4.svg" alt="Home Assistant 2026.9+">
  <a href="https://github.com/InspireNXE/ha-comfort-schedule/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT license"></a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat.png" width="330" alt="Thermostat card with the week at a glance and today's runtime">
  &nbsp;
  <img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat-light.png" width="330" alt="Thermostat card, dial style, light theme">
</p>

## Why

Thermostat schedules in Home Assistant usually mean one automation per time change, and they break when you switch between Heat, Cool and Heat/Cool. Comfort Schedule is one schedule with both set points for every part of the day, a wrapper thermostat that keeps them sane, and cards that feel like a smart thermostat app.

- **One schedule, both set points**, so changing the mode never needs a schedule edit.
- **Heat always stays below cool** by a gap you choose, wherever the change comes from.
- **Heat/Cool on thermostats that only have Heat and Cool**, switching for you without flip-flopping.
- **Holds** for manual changes, **vacations** with dates, and **Away** set points when nobody is home.
- **Learns your home**: starts early so the room is ready, and suggests schedule changes you keep making by hand.
- **Health warnings** when runs don't move the temperature, move it the wrong way, or get slower over the weeks. Plus a filter reminder.
- **Runtime tracking** by day, week, month and year, with a cost estimate and weather-adjusted comparison.
- **More than one thermostat** can follow the same schedule.
- **Window contacts** stop heating and cooling while airing, with a short configurable pause before it resumes.
- **Battery-friendly**: writes only when something changes.
- **Four cards** with visual editors. No resources to add.

Works with any `climate` entity that has Heat and Cool. If you rename the thermostat's entity id, Comfort Schedule follows it. In daily use on a battery-powered Z-Wave Honeywell T6 Pro with a gas furnace and central AC.

## A tour of the cards

### Thermostat

Set points, mode and fan, and what the schedule is doing now and next. Drag the handles on the range bar or dial, or use − / +. Push heat into cool and cool moves up to keep the gap.

<table>
  <tr>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat-dial.png" width="260" alt="Dial style"><br><sub><b>Dial style</b><br><code>style: dial</code></sub></td>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat-compact.png" width="260" alt="Compact layout"><br><sub><b>Compact, week on top, 7-day runtime</b><br><code>layout: compact</code></sub></td>
  </tr>
  <tr>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat-hold.png" width="260" alt="Hold"><br><sub><b>A hold, with when it ends</b></sub></td>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/thermostat-vacation.png" width="260" alt="Vacation"><br><sub><b>A vacation</b></sub></td>
  </tr>
</table>

- **Week at a glance** behind the calendar button, with **Pause schedule** / **Resume schedule**. Tap a block for details.
- **Holds** show when they end and what comes next. Tap the end time for another length, or **Resume**.
- **Vacation**: tap the time in the schedule status and pick **Vacation…**. **End** stops it early.
- **Away** and **Starting early** show in the same place when they're in charge.
- **Humidity and battery** under the temperature; tap either for its sensor. The thermostat's humidity sensor on the same device is used when the thermostat doesn't report humidity itself.
- **Runtime row** (optional): today vs the week before, or a bar per day.

### Weekly schedule

Press **Edit** to drag block edges, split and delete blocks, set heat and cool (and optionally mode and fan), and copy a block or day to weekdays, the weekend or every day. To change every block with the same label (every "Morning", say), set one and copy it to **All “Morning”**: the others get its temperatures, mode and fan but keep their own times. Nothing changes until you save.

<p align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/schedule.png" width="680" alt="Weekly schedule card"></p>

<p align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/schedule-edit.png" width="680" alt="Weekly schedule card in Edit mode, with a block open"></p>

**Suggestions.** Make the same manual change on 3 days within three weeks and the card offers to schedule it, e.g. "Start Wake at 5:45 AM on weekdays". **Apply** or **Dismiss**.

### HVAC health

Indoor temperature against the set points, with runs shaded and the schedule underneath. A legend over the chart names the lines on the left-hand scale; the outdoor line's own scale, on the right, carries a sample of its dotted line. Point at the chart with a mouse, or tap it, for the details at any moment; a click keeps them there. When a run isn't getting anywhere, the card says so and a warning goes to your notify target and **Settings › Repairs**.

<table>
  <tr>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/health.png" width="330" alt="HVAC health card"><br><sub><b>All good</b></sub></td>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/health-problem.png" width="330" alt="HVAC health card showing a warning"><br><sub><b>Heating isn't moving the temperature</b></sub></td>
  </tr>
</table>

With an outdoor sensor, the chart adds a dotted outdoor line. Below it: a **getting slower** warning when needed, and the **filter** count with a **Changed it** button.

### HVAC runtime

Heating and cooling time today, yesterday, this week, month and year, with a comparison against the period before. Switch between days, weeks and months; tap a bar for details. Shows a cost estimate if you set one, and with an outdoor sensor a **weather-adjusted** change (hours per degree-day), so a cold week doesn't look like a problem.

<table>
  <tr>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/runtime.png" width="330" alt="Runtime card, day view"><br><sub><b>Day view</b></sub></td>
    <td align="center"><img src="https://raw.githubusercontent.com/InspireNXE/ha-comfort-schedule/main/docs/images/runtime-week.png" width="330" alt="Runtime card, week view, stacked"><br><sub><b>Week view, stacked</b><br><code>chart_style: stacked</code></sub></td>
  </tr>
</table>

## Install

Needs Home Assistant 2026.9 or later.

**HACS:** search for **Comfort Schedule**, download it, and restart Home Assistant. Or open it in HACS directly:

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=InspireNXE&repository=ha-comfort-schedule&category=integration)

**Manually:** copy `custom_components/comfort_schedule` into your config's `custom_components` folder and restart.

## Set up

1. Turn off the thermostat's own schedule (often "non-programmable" or "hold" mode), so the two don't fight.
2. **Settings › Devices & services › Add integration › Comfort Schedule.** Pick the thermostat and say whether the system provides cooling. For heating-only devices that have Heat but no Off mode (including some Shelly thermostats), an optional low fallback temperature provides a virtual Off state. Cooling systems then choose their minimum heat/cool gap (3°F / 1.5°C is a good start).
3. The schedule starts as one period a day at the current set points. Press **Edit** on the schedule card to build your week.

Add the integration once per thermostat, or put several thermostats on one schedule with **More Thermostats and Sensors** in the options.

To move a schedule to a replacement thermostat, open the integration's menu and choose **Reconfigure**: the schedule and options stay, and what was learned about the old thermostat's modes is dropped.

### Options

**Settings › Devices & services › Comfort Schedule › Configure.**

| Section | Option | Default | Notes |
|---|---|---|---|
| | Send HVAC warnings to | none | Warnings also go to Repairs. |
| | This system provides cooling | on | Turn off for a heating-only schedule and UI. |
| | Off fallback temperature | none | Emulates Off on devices that only provide Heat. Shown when the main thermostat, or any other thermostat on the schedule, has no native Off mode. |
| | Minimum gap between heat and cool | 3°F / 1.5°C | |
| | Manual changes hold | until the next period | |
| HVAC health | Warn about HVAC problems | on | Off turns off all three warnings below. Runs are still tracked. |
| | Warn if heating / cooling this long without progress | 45 / 60 min | |
| | Progress that counts | 1°F / 0.5°C | Being within this of the set point counts too. |
| | Warn if the temperature moves the wrong way by | 0.8°F / 0.4°C | |
| | Warn when runs get this much slower | 25% | 0 turns it off. |
| Heat/Cool | Switch once the room is this far past the other set point | 1°F / 0.5°C | Only when Comfort Schedule does the switching. |
| | Minimum time between switching | 30 min | |
| | Switch Heat and Cool myself | off | Even if the thermostat has its own Heat/Cool. |
| Presence | People or trackers | none | Anyone home, in a zone, or unavailable counts as home. |
| | Away heat / Away cool | none | Heat-only systems need only Away heat; cooling systems need both. |
| | Wait this long after the last person leaves | 10 min | |
| Windows | Window contacts | none | Any binary sensor; `on` means open. One open contact stops every thermostat on this schedule. |
| | Wait after a contact opens | 0 min | 0–30 minutes in half-minute steps. 0 pauses at once. |
| | Wait after the last window closes | 2 min | 0–30 minutes in half-minute steps. |
| | When a contact is unavailable | last known | Or assume closed / assume open. A never-seen contact defaults to closed with “last known”. |
| Weather, cost and filter | Outdoor sensor or weather service | none | A sensor or weather entity. |
| | Similar weather is within | 10°F / 5.5°C | For early start and the slowdown check. |
| | Degree-day base temperature | 65°F / 18°C | For weather-adjusted runtime. Lower it for a well-insulated home. |
| | Filter reminder after | 300 h | Heating plus cooling hours. 0 turns it off. |
| | Cost per hour of heating / cooling | none | Roughly gas use × gas rate, or AC kW × electricity rate. |
| Learning | Early start | 0 (off) | Up to this many minutes early. |
| | Cold snap: when the forecast low reaches | none (off) | Needs a weather entity as the outdoor temperature. |
| | Cold snap: keep heat within this of the warmest heat | 3°F / 1.5°C | |
| | Suggest schedule changes | on | |
| More Thermostats and Sensors | Room sensor for temperature control | none | A temperature sensor in the room. |
| | Where to send the room temperature | automatic when detected | The main TRV's writable external measurement (for example Shelly BLU TRV External temperature). Never select a target or calibration offset. |
| | Other thermostats on this schedule | none | They get the same set points and mode. |
| | Offset for each one | 0° | A second page after saving, e.g. -1° for an upstairs that runs warm. |

## What it adds

A device (e.g. "Living Room Comfort") with:

| Entity | |
|---|---|
| `climate.living_room_comfort` | The wrapper thermostat. Use this one on dashboards and with voice. |
| `switch.living_room_comfort_schedule` | Schedule on or off. Turning it on ends any hold. |
| `switch.living_room_comfort_away_mode` | Away mode on or off (only with presence set up). Off keeps the schedule whoever is home, and ends Away right away. |
| `sensor.living_room_comfort_period` | Current period, or Hold, Vacation, Away, Paused, or e.g. "Wake (early start)". |
| `sensor.living_room_comfort_run_time` | Minutes the current run has lasted. |
| `sensor.living_room_comfort_heating_runtime_today` / `…_cooling_runtime_today` | Hours today, with long-term statistics for daily, weekly or monthly graphs. The cooling entity is omitted in heat-only mode. |
| `binary_sensor.living_room_comfort_hvac_problem` | On when a run isn't working. |
| `sensor.living_room_comfort_filter_runtime` | Hours since the filter was changed. |
| `binary_sensor.living_room_comfort_filter_change_due` | On when the filter is due. |
| `button.living_room_comfort_filter_changed` | Press after changing the filter. |

The climate entity exposes `cooling_enabled`, `virtual_off`, `off_fallback_temperature`, and a `window` object for dashboards and diagnostics. The window object includes the configured, open and unavailable contacts, the current phase (`pending`, `open` or `delay`) and its pause and resume times. In heating-only mode its public schedule, period, hold, vacation, runtime, learning, health-rule, and cost attributes omit cooling data; the retained internal values return if cooling is enabled again.
Retained schedule blocks set to Cool are treated as Off while cooling is disabled, and Heat/Cool blocks are treated as Heat. The stored modes are unchanged, so they return if cooling is enabled again.

### Actions

All target the Comfort Schedule thermostat, and work while the real thermostat is unavailable (for example just after a restart). A lone `temperature` sent to the thermostat while it shows Off (a window pause or virtual Off) sets the side of the mode that comes back, so it's the cool set point after Cool.

| Action | |
|---|---|
| `comfort_schedule.set_hold` | Hold `heat` and/or `cool`. `duration`: `next_period`, minutes (up to a week), or `indefinite`. |
| `comfort_schedule.resume_schedule` | End any hold and turn the schedule on. |
| `comfort_schedule.resume_window_pause` | Skip the delay after every window is closed. An open contact cannot be bypassed. |
| `comfort_schedule.pause_schedule` | Stop following the schedule; set points stay. |
| `comfort_schedule.set_schedule` | Replace the week: 7 days, Monday first, each a list of blocks with `start` (minutes after midnight, 5-minute steps, first at 0), `heat`, and—when cooling is enabled—`cool`, plus optional `label`, `mode`, `fan`. Optional `label_colors`. |
| `comfort_schedule.set_vacation` | Hold `heat` and, when enabled, `cool` from `start` (default now) to `end`, then resume. |
| `comfort_schedule.cancel_vacation` | Remove the vacation. |
| `comfort_schedule.filter_changed` | Same as the button. |
| `comfort_schedule.apply_suggestion` / `dismiss_suggestion` | By `id` from the thermostat's `suggestions` attribute. |

```yaml
action: comfort_schedule.set_vacation
target:
  entity_id: climate.living_room_comfort
data:
  start: "2026-12-18 17:00:00"
  end: "2026-12-21 15:00:00"
  heat: 60
  cool: 82
```

## How it behaves

- **What wins:** a hold, then a vacation, then Away, then early start, then the schedule. Resuming a hold during a vacation goes back to the vacation. A vacation also applies with the schedule paused (afterwards the thermostat goes back to its set points from before), and ends any hold from before it.
- **Heat/Cool.** A thermostat with its own Heat/Cool mode keeps it, as long as that mode takes a low and a high target. Otherwise Comfort Schedule switches between Heat and Cool: right away when you change a set point the room is already past, and on drift only once the room is 1° past the other set point, at most every 30 min. Changing the mode at the wall hands control back to you.
- **Heating only and virtual Off.** Disabling cooling removes its targets, modes, runtime entity and card content while retaining the data in case it is re-enabled. If a thermostat lacks Off, configuring an Off fallback keeps the physical device in Heat at that low target while the Comfort entity reports Off; turning it on restores the active plan.
- **Mode and fan per block** (optional) apply when a block starts, not during a hold, vacation or Away. Blocks that started while Home Assistant was down, the thermostat was unavailable, or a hold, vacation or Away was in force are caught up once both are back: the latest mode and fan the schedule set meanwhile are applied. Resume schedule adds the running block's own mode and fan on top of that, and never erases a start that is still owed.
- **Holds** start from any manual change, including at the wall. They survive restarts.
- **Presence.** Away starts once everyone has been gone for the delay, and ends the moment anyone is back. It carries over restarts. Turn the **Away mode** switch off to keep the schedule regardless, say with guests in the house, or from an automation as you head home.
- **Windows.** Any selected contact reporting `on` immediately turns the main thermostat and its followers off, unless "Wait after a contact opens" is set: then heating and cooling carry on for that long, and the pause starts only if a contact is still open when it ends (the card shows "pausing in" with the time left; if every contact closes first, nothing was touched, and a second contact opening doesn't restart the wait). With the wait at 0, or while a pause is already in force or in its close delay, a contact that opens pauses at once. The schedule, holds, vacations and Away continue underneath, so the state that is current after the last window closes and the configured delay ends is restored (a mode or fan picked during the pause, or set by a block that began during it, is kept; if the thermostat is unavailable then, the restore waits until it is back). The thermostat card can skip only that delay, never an actually open window. Contact state and an active wait or delay carry over restarts.
- **Early start** applies the next block's set points early, based on how fast the room has heated or cooled lately (at least 3 runs in 30 days, in similar weather if you have an outdoor sensor). With a weather entity as the outdoor temperature, "similar weather" is the hourly forecast's average until the block, so an evening about to turn cold starts sooner.
- **Cold snap guard.** With a weather entity as the outdoor temperature and a cold snap temperature set, the hourly forecast is checked every 30 minutes. While the low in the next 24 hours is at or below it, each block's heat set point is kept within the cold snap setback (3°F by default) of the warmest heat set point of today and tomorrow: a 62°F night under a 70°F day becomes 67°F, so the house doesn't fall so far that the furnace can't catch up by morning. Holds, vacations and Away are left alone. The thermostat's `cold_snap` attribute shows the forecast low and whether it's on.
- **External room temperature.** Under Configure → More Thermostats and Sensors select the room sensor. A unique external temperature input on the main device is selected automatically. If prompted, select the matching input manually. Clear the sensor and any visible input to stop. Use only one feed per TRV. Comfort Schedule sends the measured temperature at startup, on changes and every five minutes, converting units and rounding to the input step. It skips unavailable, out-of-range or invalid readings and readings not reported for over 30 minutes. The TRV controls when it falls back to its own sensor after updates stop. Check the device timeout before use. The card, health checks, early start and heat/cool switching use the room reading, falling back to the thermostat if the reading is stale or unavailable. Check `temperature_source` and `room_temperature_delivery` on the Comfort climate entity. A successful send means Home Assistant accepted the command. The physical valve still controls heating. Followers do not receive the measurement.
- **More thermostats** get the same set points (plus their offset) and mode. Changes made on them directly are put back within 10 minutes. Health and runtime follow only the main thermostat.
- **Health warnings** (all thresholds are in the options):
  - *No progress:* heating 45 min or cooling 60 min with less than 1° of progress, while the room is more than 1° from the set point. Variable-speed heat pumps and mini-splits can run for hours holding the room just short of it; that isn't flagged. If the set point is raised (or, for cooling, lowered) during a run that was holding the room at its set point, the time and progress are counted from that change.
  - *Wrong way:* 0.8° the wrong way for over 10 min.
  - *Getting slower:* runs over the last two weeks 25% slower than the 60 days before, in similar weather.
  - Each clears on its own when it's no longer true. On very hot days the AC can hold the room flat for an hour; raise the cooling time if that warns often.
  - Turn **Warn about HVAC problems** off to stop all three, for example on a system that works fine but doesn't fit them. The filter reminder is separate.
- **Filter:** one notification and a Repairs entry when it's due, until you press **Filter changed**.

## Add the cards

They load on their own. **Add card** and search for "Comfort", or:

```yaml
type: vertical-stack
cards:
  - type: custom:comfort-thermostat-card
    entity: climate.living_room_comfort
  - type: custom:comfort-schedule-card
    entity: climate.living_room_comfort
  - type: custom:comfort-health-card
    entity: climate.living_room_comfort
  - type: custom:comfort-runtime-card
    entity: climate.living_room_comfort
```

### Card options

All of these are in each card's visual editor too.

| Card | Option | Default | |
|---|---|---|---|
| All | `entity` | required | The Comfort Schedule thermostat. |
| | `hide_title`, `hide_subtitle` | `false` | |
| Thermostat | `name` | thermostat's name | |
| | `style` | `classic` | `dial` puts the temperature in a ring you drag. |
| | `layout` | `full` | `compact`: smaller, with mode and fan as menus. |
| | `hide_targets`, `hide_target_buttons` | `false` | Hide the set points, or just their − / +. |
| | `mode_layout`, `fan_layout` | `buttons` | `compact`: one row of icons. |
| | `week_expanded` | `false` | Show the week when the card loads. |
| | `week_position` | `bottom` | Or `top`. |
| | `show_runtime` | `false` | Add the runtime row. |
| | `runtime_style` | `today` | Or `week`: a bar per day. |
| | `runtime_show` | `both` | Or `heat` / `cool`. |
| | `hide_mode`, `hide_fan`, `hide_humidity`, `hide_battery` | `false` | |
| | `battery_entity`, `humidity_entity` | detected | |
| Schedule | `title` | "Weekly schedule" | |
| | `read_only` | `false` | No Edit button or suggestions, e.g. for a wall tablet. |
| | `hide_suggestions` | `false` | |
| Health | `title` | "HVAC health" | |
| | `hours` | `3` | Hours shown at first (1 to 24). |
| | `hide_outdoor` | `false` | |
| | `hide_legend` | `false` | |
| | `hide_normal_status` | `false` | Hide the status strip only while health is Normal; problems, warnings and notices stay visible. |
| | `hide_filter_status` | `false` | Hide the filter usage and reminder row. |
| | `hide_explanation` | `false` | Hide the monitoring and notification explanation at the bottom. |
| Runtime | `title` | "HVAC runtime" | |
| | `show` | `both` | Or `heat` / `cool`, e.g. for heat-only systems. |
| | `totals` | `full` | Or `compact` / `hidden`. |
| | `view` | `day` | Or `week` / `month`. |
| | `chart_style` | `grouped` | Or `stacked`. |
| | `days`, `weeks`, `months` | `14`, `12`, `12` | Length of each view. |
| | `hide_view_switch`, `hide_compare`, `hide_chart`, `hide_legend`, `hide_cost` | `false` | |

**Block colors** follow the label (sleep, wake, away, home and so on get matching defaults). Pick your own from a block in Edit mode.

## Troubleshooting

- **Cards didn't update?** Refresh the browser. In the companion app: **Settings › Companion app › Debugging › Reset frontend cache**.
- **Set points keep changing back, or holds start on their own?** The thermostat's own schedule is still on.
- **Heat/Cool switches too often or too late?** Adjust the changeover settings in the options.
- **Health warnings you don't believe?** Raise the time or progress needed in the options, or turn **Warn about HVAC problems** off.
- **Reporting a problem?** **Settings › Devices & services › Comfort Schedule › ⋮ › Download diagnostics**. The presence trackers and whether the house is in Away are left out. The thermostat's recent set points are included, and they can show a setback.

For a log of every write, add `custom_components.comfort_schedule: debug` under `logger: logs:` in `configuration.yaml`.

## Testing changes

`python tools/run_emu.py` runs the scenario tests. `tools/` also has browser test pages that need nothing installed on Windows (see [`tools/README.md`](https://github.com/InspireNXE/ha-comfort-schedule/blob/main/tools/README.md)). `tests/` runs against a real Home Assistant on Linux or macOS:

```bash
pip install pytest-homeassistant-custom-component
pytest
```

Both run on every push. `tools\screenshots.ps1` regenerates the screenshots.

## Translations

Only English for now, and translations are welcome. The setup, options, Repairs and actions text is in [`translations/en.json`](https://github.com/InspireNXE/ha-comfort-schedule/blob/main/custom_components/comfort_schedule/translations/en.json): copy it to your language's code (e.g. `de.json`), translate the values, and open a pull request. The cards' text is English only for now.

## License

MIT. See [LICENSE](https://github.com/InspireNXE/ha-comfort-schedule/blob/main/LICENSE).

**How it was made.** Built with AI assistance (Claude), directed and reviewed by me, and tested in daily use on my own system plus the automated tests above.
