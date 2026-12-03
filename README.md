# Heat Flux

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories)
[![Validate](https://github.com/yniverz/hacs_heatflux/actions/workflows/validate.yml/badge.svg)](https://github.com/yniverz/hacs_heatflux/actions/workflows/validate.yml)
[![Tests](https://github.com/yniverz/hacs_heatflux/actions/workflows/tests.yml/badge.svg)](https://github.com/yniverz/hacs_heatflux/actions/workflows/tests.yml)

The **net heat flow into or out of a room** from its surroundings and the
room's **real temperature**, live, from only the power of the air conditioner
and the room temperature. No insulation values, building model or outdoor
sensor needed for these.

The integration learns a small model of the room (air, surfaces, walls) from the data
and keeps updating it. With it, it also forecasts the room temperature and
tells how much heat the room's air and its furniture/walls hold.

## How it works

### The room: air, surfaces and walls

A room isn't one heat store but three, in a chain:

- **Air** (plus light things like curtains): small heat capacity, heated
  directly by the AC, reacts within minutes.
- **Surfaces** (furniture, the surface layer of walls, floor and ceiling):
  heated through contact with the air within about an hour. Their temperature
  is what a thermometer on a surface shows: the room's **real temperature**.
- **Walls** (the deeper layers of walls, floor and ceiling): follow the
  surfaces over many hours and soak up heat during long heating runs.

That's why the measured temperature spikes while the AC heats and drops fast
afterwards: the hot air gives its heat to the colder surfaces. The room loses
its heat through the air (air leakage, cold air off the windows, the rest of
the building), so:

- **while the AC heats**, the air is warmer than the surfaces; after hours of
  heating the surfaces get close to the air temperature;
- **with the AC off**, the air ends up a little *below* the surfaces.

```
air:      C_air  × dT_air/dt  = P_ac,delivered + H × (T_surf − T_air) + Q_gain
surfaces: C_surf × dT_surf/dt = H × (T_air − T_surf) + H_w × (T_wall − T_surf)
walls:    C_wall × dT_wall/dt = H_w × (T_surf − T_wall)
```

| Symbol | Meaning |
|---|---|
| `P_ac,delivered` | AC heat reaching the room (W, negative while cooling). It follows the AC heat with a delay: the indoor fan waits for a warm coil. |
| `H`, `H_w` | how well air and surfaces, surfaces and walls exchange heat (W/K) |
| `C_air`, `C_surf`, `C_wall` | heat capacities (Wh/K) |
| `Q_gain` | **net heat gain**: heat flowing into the room from everything except the AC (air leakage, windows, the rest of the building, sun, people, devices). Positive: the room gains heat. Negative: it loses heat. |

This structure was chosen on real data. Simpler models (only air and one
"mass", or the loss on the mass instead of the air) forecast worse, and they
underestimated the surface temperature by about 2 K after hours of heating,
compared with surfaces measured with a thermometer.

### Live estimates

Every 30 seconds a Kalman filter compares the measured temperature with what
the model expects and estimates:

- the **room temperature** (the surfaces),
- the **wall temperature**,
- the **net heat gain**,
- the AC heat that actually reaches the room right now.

It doesn't need the temperature to settle: when the AC restarts while the air
is still falling fast, or runs for hours, the estimate still follows the
surfaces.

### Calibrating with a thermometer

One thing the air temperature can't tell is **how the room's heat loss splits
between the air and the surfaces** (air leakage vs. cold walls and windows):
every split forecasts the air equally well, but it shifts the estimated room
temperature, most of all right after a heating run and while the AC is off.
By default the whole loss counts on the air.

Measure the surfaces with a thermometer (walls and furniture at about 1.5 m,
away from the AC; an IR thermometer works) and tell the integration:

```yaml
action: heatflux.calibrate
target:
  entity_id: sensor.living_room_room_temperature_estimated
data:
  temperature: 20.3
  time: "2026-12-03 21:15:00"   # optional, default now; within the history
```

It stores every reading and sets the split so the estimated room temperature
matches all of them as well as possible; the forecasts don't change. The
estimated room temperature's attributes show the split (`loss_share_air`),
the number of readings and the remaining error. **Take readings in different
situations** (at the end of a heating run, after the AC has been off for a
while, during a long run): a single reading fits that moment exactly but can
be off at others. `heatflux.clear_calibration` forgets them.

### Sensor faults and power outages

- **Readings more than 3 K away from what the model expects are ignored.**
  Normal readings are within a few tenths. If such a deviation lasts longer
  than an hour, the air temperature is taken over as it is (surfaces and
  walls keep their slow estimate).
- **After a gap of 10 minutes or more** (a power outage, Home Assistant or the
  sensor offline), the model carries the room across the gap with the AC
  off, and the sensor's readings are not used for the first 90 minutes.
  Sensors that correct for their own heating (like a BME688) read far too low
  after a cold start until their board has warmed up.
- **Fits use the same rules**, and start surfaces and walls at the median of
  the first 12 hours, so a fault at the start of the 4-day window can't bend
  the parameters.
- The model status shows `readings_ignored` while readings are not used.

### Learning the model

The integration keeps a per-minute history (default: 4 days, kept across
restarts). **On first setup it fills that history from Home Assistant's
recorder**: the recorded states of the input entities are replayed every 30 s
through the same code as the live readings (for past outdoor temperatures it
asks Open-Meteo), so with a few recorded days the model is ready within
seconds. Without recorded data it waits until there are 12 hours with the AC
switching on and off a few times. It fits the model's parameters (the three
heat capacities and two couplings, the heat delay, how fast the net heat gain
may change) for the **best 15, 30 and 60 minute forecasts** of the room
temperature. The wall values are the least certain: the air temperature only
shows them in long runs and big temperature changes. It fits again every 6 hours; a
new fit replaces the old one only if it forecasts at least as well. Fitting
runs in the background and takes seconds (a little longer on a Raspberry Pi).

Tested on two weeks of a real room (12000 BTU split AC, heating in short
cycles and runs of many hours, 0.1 °C sensor): forecasts are within about
0.15-0.2 K at 15 to 60 minutes (assuming the temperature stays where it is
would be off by over 1 K), and after hours of heating the estimated surface
temperature matched the surfaces measured with a thermometer (22 °C).

## Electrical power and COP

Most ACs report the **electrical** power, which has no sign. So:

- **Direction** comes from the AC's climate entity: `hvac_action`
  (heating / cooling / drying / idle / defrosting), otherwise the hvac mode.
  In `auto` mode without `hvac_action` the indoor coil temperature decides.
- **Heat output** = electrical power × COP. When the compressor sensor is
  *off*, the heat output is 0: standby and fan power are not heat.
- **With an indoor coil sensor**, heat only counts once the coil is at least
  5 K warmer than the room (cooling: colder). After the compressor starts,
  the indoor fan waits for a warm coil, and during and after a defrost the
  coil is cold: the compressor draws power, but no heat reaches the room.
- **With an indoor coil sensor, the heat comes from the coil**: heat output
  = (coil − room) × a factor in W/K. The heat a coil gives off is
  proportional to how much warmer than the room it is; the compressor power
  isn't: inverter compressors are much less efficient at high speed, so
  power × COP overestimates the heat in long high-power runs (in a real room
  by ~50 %, which made the estimates drift). The factor is learned from the
  history so that the energy matches compressor power × COP on average:
  the coil tells *when* the heat arrives, compressor and COP *how much*.
  Heating and cooling have their own factor; until there is an hour of data
  for one, power × COP is used. The *AC heat output* sensor shows the result,
  with the compressor-based value as an attribute.

### The COP model

A heat pump reaches a fairly constant share η of the Carnot limit. That limit
depends on the refrigerant temperatures:

| Mode    | Carnot COP                   | condensing          | evaporating         |
|---------|------------------------------|---------------------|---------------------|
| heating | `T_cond / (T_cond − T_evap)` | coil or room + 15 K | outdoor − 6 K       |
| cooling | `T_evap / (T_cond − T_evap)` | outdoor + 12 K      | coil or room − 12 K |

(temperatures in kelvin)

- **η** is fixed once from the rated values you enter at their reference
  temperatures.
- **The COP** then follows the room, the outdoor and, if configured, the
  **indoor coil** temperature. The coil is the real condensing temperature
  while heating and the real evaporating temperature while cooling, so the
  model also follows part load. Results are clamped to 1–10.
- **Outdoor temperature** comes from [Open-Meteo](https://open-meteo.com) for
  the Home Assistant location by default: no account, updated every 15
  minutes. You can pick a sensor or a weather entity instead. Avoid AC
  outdoor-unit sensors that sit in the sun.
- **Without an outdoor temperature** (or with COP *Fixed*), the rated values
  are used as they are.

**Where to get the values:** every AC sold in the EU has an energy label with
**SCOP** (heating) and **SEER** (cooling). You can also look it up in
[EPREL](https://eprel.ec.europa.eu). The seasonal values roughly correspond
to about **7 °C** (SCOP) and **25 °C** (SEER) outdoors, which are the
defaults. If you have EN 14511 rated COP / EER instead, use 7 °C and 35 °C.

**How much the COP error matters:** a constant COP error (or a power sensor
that is off by a constant factor) scales the heat capacities, the coupling
and the net heat gain by the same factor. The **estimated room temperature,
the time constants and all forecasts are not affected at all**, and the net
heat gain keeps its shape, sign and zero crossings. What would distort the
result is a COP that changes with the weather, and that is what the COP model
covers. The model can't tell a wrong COP apart on its own: from power and
temperature alone only `C / COP` can be measured.

### Midea-based units (Kältebringer, …)

Many ACs are Midea units inside; their Home Assistant integrations
(`midea_ac_lan`, the built-in `midea`) expose both a **real-time power** and a
**compressor power**. On some models the real-time power is decoded in the
wrong number format (BCD instead of binary) and shows only about a third of
the real value, see
[midea-lan/midea-local#1035](https://github.com/midea-lan/midea-local/issues/1035).
Check: while the compressor runs, the real-time power should be a little
*above* the compressor power (fans, electronics), and a few watts on standby.
If it's lower, use the **compressor power**, or fix the decoding
(`midea_ac_lan`: customize `{"power_analysis_method": …}`; built-in `midea`:
the model needs an entry in the library's exception list).



## Installation

### HACS (custom repository)

1. In Home Assistant open **HACS**.
2. Open the menu (⋮, top right) → **Custom repositories**.
3. Add `https://github.com/yniverz/hacs_heatflux` with type **Integration**.
4. Search for **Heat Flux**, open it and click **Download**.
5. Restart Home Assistant.

### Manual

Copy `custom_components/heatflux` into `<config>/custom_components/` and
restart Home Assistant.

## Setup

**Settings → Devices & services → Add integration → Heat Flux**, one entry
per room.

| Field                   | Notes |
|-------------------------|-------|
| Room temperature        | A sensor you trust. The AC's own sensor sits in its air stream. |
| AC power                | W or kW, electrical input of the unit or the compressor. Midea-based units: see above. |
| The AC power is         | *Electrical input* (× COP) or *Thermal output*. Thermal output must be signed (+ heating, − cooling) unless a climate entity is given. |
| AC climate entity       | Needed for electrical power (heating or cooling?). |
| Compressor running      | Optional. Off means no heat output. |
| Indoor coil temperature | Optional but recommended: heat only counts once the coil is warm, defrost detection, better COP, direction in auto mode. |

Under **Configure**:

- **Outdoor temperature source** for the COP model.
- **Exclude from learning while on:** binary sensors, switches, input booleans
  or `sun.sun` (while above the horizon), e.g. a window contact. That time
  doesn't count for fitting; the live estimates keep running.
- **Efficiency:** COP model or fixed, and the rated values.
- **Room model:** history length, how often to fit again, and the window of
  the measured temperature rate.

If the recorder has the last days of the input entities (it keeps 10 days by
default), the model is ready a few seconds after setup. Otherwise the first
values appear after about 12 hours of normal AC operation; until then the
model status is *Learning*.

### Example: Kältebringer KBR290 (12000 BTU, R290)

```
Room temperature        sensor.<room sensor>            (not the AC's)
AC power                sensor.kaltebringer_12k_compressor_power
The AC power is         Electrical input
AC climate entity       climate.kaltebringer_12k
Compressor running      binary_sensor.kaltebringer_12k_ac_compressor_running
Indoor coil temperature sensor.kaltebringer_12k_indoor_coil_temperature
Outdoor temperature     Open-Meteo   (the unit's outdoor sensor sits in the sun)
Heating COP             4.1 at 7 °C   (SCOP, EPREL 2396170)
Cooling EER             7.0 at 25 °C  (SEER)
```

(`real_time_power` of this unit is affected by the Midea decoding bug above.)

## Entities

For a room named *Living room*:

| Entity | Unit | Notes |
|--------|------|-------|
| `sensor.living_room_net_heat_gain` | W | Net heat flow into the room from its surroundings, without the AC. Positive: gaining heat. Negative: losing heat. Attributes: AC heat delivered right now, total heat capacity. |
| `sensor.living_room_room_temperature_estimated` | °C | The room's real temperature (surfaces). Attributes: filtered air and wall temperature, rate (K/h), the air temperature in 1 h if the AC stays off, calibration (split, readings, error). Target of `heatflux.calibrate`. |
| `sensor.living_room_wall_temperature_estimated` | °C | Diagnostic: the deeper layers of walls, floor and ceiling (a rough estimate). |
| `sensor.living_room_temperature_rate` | K/h | Slope of the measured temperature over the last 20 minutes. Positive: warming. |
| `sensor.living_room_heat_capacity` | Wh/K | Air and surfaces together: what heats up within an hour or two. Attributes: all heat capacities and couplings, time constants, heat delay, forecast errors at 15/30/60 min. |
| `sensor.living_room_air_heat_capacity` | Wh/K | Diagnostic. |
| `sensor.living_room_surface_heat_capacity` | Wh/K | Diagnostic. |
| `sensor.living_room_wall_heat_capacity` | Wh/K | Diagnostic, the least certain value. |
| `sensor.living_room_air_time_constant` | min | Diagnostic: how fast the air relaxes to the surface temperature (the spike decay). |
| `sensor.living_room_ac_heat_delay` | min | Diagnostic: delay between AC power and heat in the room. |
| `sensor.living_room_forecast_error_1_h` | K | Diagnostic: RMS error of the model's 1 h forecasts on the history. |
| `sensor.living_room_ac_heat_output` | W | Thermal power of the AC (signed). Attributes: mode, defrost, coil ready, input power, COP. |
| `sensor.living_room_cop` | – | Diagnostic, electrical power only. Attributes: refrigerant temperatures, η. |
| `sensor.living_room_outdoor_temperature` | °C | Diagnostic, the value the COP model uses. |
| `sensor.living_room_model_status` | – | Learning / Importing history / Fitting / Ready. Attributes: history hours, AC switches, last fit, last import and their results. |
| `binary_sensor.living_room_room_model_ready` | – | On once the model has been fitted. |
| `button.living_room_fit_room_model_now` | – | Fit right away. |
| `button.living_room_rebuild_history_from_recorder` | – | Replace the history with the recorder's and fit again. Use it after changing the COP or the input sensors: the stored history holds heat output computed with the old settings. |
| `button.living_room_reset_room_model` | – | Forget the model and the history. |

## Caveats

- **The model needs the AC to switch on and off now and then.** Constant
  operation for days gives it nothing to learn from; the last fit is kept.
- **Cooling includes dehumidification.** Part of the cooling power condenses
  water instead of cooling air, which the model sees as a bit less cooling.
- **Changing the COP settings** changes the heat output and so the fitted
  heat capacities; press *Rebuild history from recorder* afterwards.
- **Controlling the AC on the estimated room temperature** (e.g. with a
  thermostat profile) is possible, but a wrong estimate then feeds back into
  the AC. Watch the *forecast error* and the net heat gain for a while
  first.
- **Entities excluded from the recorder** can't be imported; the model then
  learns from live data only.
- **Portable single-hose ACs** pull outside air into the room while running.
  Part of the heat loss is then caused by the AC itself.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
```

The room model (`model.py`: discretization, Kalman filter, fit) and the
history (`history.py`) are plain Python without Home Assistant and are tested
against a simulated room with known parameters (sensor resolution, noise,
heat delay, a varying heat loss).
