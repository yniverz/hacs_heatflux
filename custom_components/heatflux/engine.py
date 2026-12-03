"""Reads the input entities, keeps the history and runs the room model."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import time
from typing import Any

import aiohttp
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_ON,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter, TemperatureConverter

from .backfill import async_rebuild_history
from .const import (
    COIL_DELIVERY_MARGIN,
    COIL_DIRECTION_MARGIN,
    CONF_CLIMATE,
    CONF_COIL,
    CONF_COMPRESSOR,
    CONF_COOL_EER,
    CONF_COOL_REF,
    CONF_COP_MODE,
    CONF_HEAT_COP,
    CONF_HEAT_REF,
    CONF_HISTORY_DAYS,
    CONF_LIVE_WINDOW,
    CONF_OUTDOOR,
    CONF_OUTDOOR_SOURCE,
    CONF_PAUSE,
    CONF_POWER,
    CONF_POWER_TYPE,
    CONF_REFIT_HOURS,
    CONF_TEMPERATURE,
    COP_FIXED,
    DEFAULTS,
    DEFROST_MARGIN,
    DOMAIN,
    FILTER_RESET_HOURS,
    FIT_ACCEPT_RATIO,
    FIT_CHECK_MINUTES,
    FIT_EVALUATIONS,
    FIT_STEP_MINUTES,
    MIN_AC_CHANGES,
    MIN_HISTORY_HOURS,
    MODEL_VERSION,
    OPEN_METEO_INTERVAL_MINUTES,
    OPEN_METEO_URL,
    OUTDOOR_ENTITY,
    OUTDOOR_MAX_AGE_HOURS,
    OUTDOOR_OPEN_METEO,
    PAUSE_STATES,
    POWER_ELECTRICAL,
    REFIT_EVALUATIONS,
    SAMPLE_INTERVAL_SECONDS,
    STORAGE_VERSION,
)
from .history import CoilFactors, MinuteHistory
from .model import (
    AIR,
    FitResult,
    RoomFilter,
    RoomParams,
    Series,
    best_share,
    fit,
    prediction_cost,
    surface_estimates,
    warm_state,
)
from .physics import (
    MODE_COOL,
    MODE_DRY,
    MODE_HEAT,
    MODE_OFF,
    CopModel,
    CopResult,
    CopSettings,
    Sample,
    window_stats,
)

_LOGGER = logging.getLogger(__name__)

StateGetter = Callable[[str], State | None]

SAVE_DELAY_SECONDS = 600

_ACTIONS = {
    "heating": MODE_HEAT,
    "cooling": MODE_COOL,
    "drying": MODE_DRY,
    "idle": MODE_OFF,
    "off": MODE_OFF,
    "fan": MODE_OFF,
    "preheating": MODE_OFF,
}
_HVAC_MODES = {
    "heat": MODE_HEAT,
    "cool": MODE_COOL,
    "dry": MODE_DRY,
    "off": MODE_OFF,
    "fan_only": MODE_OFF,
}


@dataclass(frozen=True)
class Direction:
    """Which way the AC moves heat right now."""

    mode: str | None  # None: unknown
    defrost: bool = False


def ac_direction(
    action: str | None,
    hvac_mode: str | None,
    compressor: bool | None,
    coil: float | None,
    room: float | None,
) -> Direction:
    """Direction from the climate entity, the compressor and the indoor coil.

    hvac_action wins over the hvac mode. In auto mode without hvac_action the
    indoor coil tells: much warmer than the room is heating, colder is cooling.
    A running compressor in heating with a coil colder than the room defrosts.
    """
    if action == "defrosting":
        return Direction(MODE_HEAT, defrost=True)
    mode = _ACTIONS.get(action or "")
    if mode is None:
        mode = _HVAC_MODES.get(hvac_mode or "")
    if mode is None and coil is not None and room is not None:
        if coil > room + COIL_DIRECTION_MARGIN:
            mode = MODE_HEAT
        elif coil < room - COIL_DIRECTION_MARGIN:
            mode = MODE_COOL
    if compressor is False:
        return Direction(MODE_OFF)
    if mode is None:
        return Direction(None)
    defrost = (
        mode == MODE_HEAT
        and coil is not None
        and room is not None
        and coil < room - DEFROST_MARGIN
    )
    return Direction(mode, defrost=defrost)


def _float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # NaN


def _celsius(value: Any, unit: str | None) -> float | None:
    number = _float(value)
    if number is None:
        return None
    if unit and unit != UnitOfTemperature.CELSIUS:
        try:
            return TemperatureConverter.convert(number, unit, UnitOfTemperature.CELSIUS)
        except Exception:  # noqa: BLE001 - unknown unit: take the number
            return number
    return number


def coil_delivers(mode: str | None, coil: float | None, room: float | None) -> bool:
    """Whether the indoor coil is hot (heating) or cold (cooling) enough.

    The indoor fan waits for a warm coil after the compressor starts, and
    after a defrost the coil first has to warm up again: until then the
    compressor runs but no heat reaches the room. Without a coil sensor this
    can't be told and the AC always counts as delivering.
    """
    if coil is None or room is None:
        return True
    if mode == MODE_HEAT:
        return coil >= room + COIL_DELIVERY_MARGIN
    if mode in (MODE_COOL, MODE_DRY):
        return coil <= room - COIL_DELIVERY_MARGIN
    return True


@dataclass(frozen=True)
class Reading:
    """Current values of the inputs."""

    temperature: float | None
    raw_power: float | None
    direction: Direction
    thermal_power: float | None
    cop: CopResult | None
    paused: bool
    delivering: bool = True
    # Coil minus room while the AC delivers heat (0 while it doesn't), None
    # without a coil reading.
    coil_delta: float | None = None

    @property
    def fittable(self) -> bool:
        """Whether this reading may count for the model fit."""
        return not self.paused and not self.direction.defrost


class ModelStatus:
    """What the room model is doing."""

    LEARNING = "learning"
    IMPORTING = "importing"
    FITTING = "fitting"
    READY = "ready"
    ALL = (LEARNING, IMPORTING, FITTING, READY)


class HeatFluxEngine:
    """One room: samples every 30 s, publishes the results to the entities."""

    def __init__(self, hass: HomeAssistant, entry_id: str, config: dict[str, Any]):
        """Initialize from the merged entry data and options."""
        self.hass = hass
        self.config = {**DEFAULTS, **config}
        c = self.config
        self._entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.model"
        )
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []

        self.electrical = c[CONF_POWER_TYPE] == POWER_ELECTRICAL
        self.cop_model = CopModel(
            CopSettings(
                heat_rated=float(c[CONF_HEAT_COP]),
                heat_ref_outdoor=float(c[CONF_HEAT_REF]),
                cool_rated=float(c[CONF_COOL_EER]),
                cool_ref_outdoor=float(c[CONF_COOL_REF]),
            )
        )
        self._live_seconds = float(c[CONF_LIVE_WINDOW]) * 60
        self._live: deque[Sample] = deque()
        self.history = MinuteHistory(int(float(c[CONF_HISTORY_DAYS]) * 24 * 60))
        self._refit_seconds = float(c[CONF_REFIT_HOURS]) * 3600

        self.params: RoomParams | None = None
        self.last_fit: FitResult | None = None
        self.last_fit_time: float | None = None
        self.last_fit_seconds: float | None = None
        self.last_fit_outcome: str | None = None
        self.fitting = False
        self.importing = False
        self._import_buffer: list[tuple[float, float | None, float | None, bool]] = []
        self.last_import_time: float | None = None
        self.last_import_outcome: str | None = None
        self._stored_errors: list[float] | None = None
        # Surface temperatures measured with a thermometer, to calibrate the
        # share of the heat loss on the air: {t, temperature, estimates}.
        self.calibration: list[dict[str, Any]] = []
        self.calibration_error: float | None = None
        self._save_requested: float | None = None
        self.coil_factors: CoilFactors | None = None
        self.filter: RoomFilter | None = None
        self._filter_time: float | None = None
        self._last_power = 0.0

        self._outdoor_fetched: float | None = None
        self._outdoor_fetched_value: float | None = None
        self._outdoor_failed_logged = False

        # Published values.
        self.reading: Reading | None = None
        self.temperature_rate: float | None = None
        self.outdoor_temperature: float | None = None
        self.settled_temperature: float | None = None

    # ----------------------------------------------------------------- setup

    async def async_start(self) -> None:
        """Load the stored model and history and start listening."""
        stored = await self._store.async_load() or {}
        self.history = MinuteHistory.from_dict(
            stored.get("history") or {}, self.history.max_minutes
        )
        if params := stored.get("params"):
            try:
                self.params = RoomParams.from_dict(params)
            except (KeyError, TypeError, ValueError):
                self.params = None
        for point in stored.get("calibration") or []:
            try:
                self.calibration.append(
                    {
                        "t": float(point["t"]),
                        "temperature": float(point["temperature"]),
                        "estimates": [
                            None if e is None else float(e) for e in point["estimates"]
                        ],
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
        self.calibration_error = stored.get("calibration_error")
        if factors := stored.get("coil_factors"):
            self.coil_factors = CoilFactors(
                heat=factors.get("heat"), cool=factors.get("cool")
            )
        fit_info = stored.get("fit") or {}
        # A fit of an older model version is due again right away.
        if fit_info.get("model_version") == MODEL_VERSION:
            self.last_fit_time = fit_info.get("time")
        self.last_fit_outcome = fit_info.get("outcome")
        self._stored_errors = fit_info.get("forecast_errors")
        if self.params is not None:
            # Run the filter over the stored history: it starts settled.
            state = await self.hass.async_add_executor_job(
                warm_state, self.params, self.history.series(1, self.coil_factors)
            )
            self._apply(self.params, state)
        # Estimates of the old step calibration (before 0.4) are not used.
        await Store(self.hass, 1, f"{DOMAIN}.{self._entry_id}").async_remove()

        entities = self.input_entities
        self._unsubs.append(
            async_track_state_change_event(self.hass, entities, self._on_state_change)
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._on_tick, timedelta(seconds=SAMPLE_INTERVAL_SECONDS)
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._on_fit_timer,
                timedelta(minutes=FIT_CHECK_MINUTES),
            )
        )
        if self.uses_open_meteo:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass,
                    self._on_outdoor_timer,
                    timedelta(minutes=OPEN_METEO_INTERVAL_MINUTES),
                )
            )
            self.hass.async_create_background_task(
                self.async_refresh_outdoor(), f"{DOMAIN} outdoor temperature"
            )
        self._refresh(sample=True)
        self.hass.async_create_background_task(
            self._async_startup(), f"{DOMAIN} history import and fit"
        )

    async def _async_startup(self) -> None:
        """Fill a short history from the recorder, then fit if due."""
        if (
            self.config.get(CONF_COIL)
            and len(self.history)
            and not any(c is not None for c in self.history.coil)
        ):
            # Stored before the coil-based heat (0.6): rebuild with coil data.
            await self.async_import_history(rebuild=True)
        elif self.history.hours < self.history.max_minutes / 60 * 0.9:
            await self.async_import_history()
        await self.async_maybe_fit()

    async def async_stop(self) -> None:
        """Stop listening and save the history."""
        while self._unsubs:
            self._unsubs.pop()()
        await self._store.async_save(self._data())

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Call update whenever the results change."""
        self._listeners.append(update)
        return lambda: self._listeners.remove(update)

    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    # --------------------------------------------------------------- outdoor

    @property
    def uses_open_meteo(self) -> bool:
        """Whether the outdoor temperature comes from Open-Meteo."""
        return (
            self.electrical
            and self.config[CONF_COP_MODE] != COP_FIXED
            and self.config.get(CONF_OUTDOOR_SOURCE) == OUTDOOR_OPEN_METEO
        )

    @property
    def outdoor_entity(self) -> str | None:
        """Entity with the outdoor temperature, if that is the source."""
        if self.config.get(CONF_OUTDOOR_SOURCE) == OUTDOOR_ENTITY:
            return self.config.get(CONF_OUTDOOR)
        return None

    async def _on_outdoor_timer(self, _now: datetime) -> None:
        await self.async_refresh_outdoor()

    async def async_refresh_outdoor(self) -> None:
        """Fetch the current temperature at the Home Assistant location."""
        params = {
            "latitude": f"{self.hass.config.latitude:.4f}",
            "longitude": f"{self.hass.config.longitude:.4f}",
            "current": "temperature_2m",
            "timeformat": "unixtime",
            "timezone": "UTC",
        }
        try:
            session = async_get_clientsession(self.hass)
            async with (
                asyncio.timeout(20),
                session.get(OPEN_METEO_URL, params=params) as response,
            ):
                response.raise_for_status()
                payload = await response.json()
            value = float(payload["current"]["temperature_2m"])
        except (
            aiohttp.ClientError,
            TimeoutError,
            KeyError,
            TypeError,
            ValueError,
        ) as err:
            if not self._outdoor_failed_logged:
                _LOGGER.warning(
                    "Outdoor temperature from Open-Meteo unavailable: %s", err
                )
                self._outdoor_failed_logged = True
            return
        self._outdoor_failed_logged = False
        self._outdoor_fetched_value = value
        self._outdoor_fetched = dt_util.utcnow().timestamp()
        self._refresh(sample=False)

    def _outdoor(self, now: float) -> float | None:
        if self.uses_open_meteo:
            if (
                self._outdoor_fetched is None
                or now - self._outdoor_fetched > OUTDOOR_MAX_AGE_HOURS * 3600
            ):
                return None
            return self._outdoor_fetched_value
        return self.outdoor_from_entity(self.hass.states.get)

    def outdoor_from_entity(self, get: StateGetter) -> float | None:
        """Outdoor temperature from the configured sensor or weather entity."""
        entity = self.outdoor_entity
        if not entity or (state := get(entity)) is None:
            return None
        if state.domain == "weather":
            return _celsius(
                state.attributes.get("temperature"),
                state.attributes.get("temperature_unit"),
            )
        return _celsius(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))

    # ---------------------------------------------------------------- inputs

    @property
    def input_entities(self) -> list[str]:
        """All entities the readings depend on."""
        return [
            e
            for e in (
                self.config.get(CONF_TEMPERATURE),
                self.config.get(CONF_POWER),
                self.config.get(CONF_CLIMATE),
                self.config.get(CONF_COMPRESSOR),
                self.config.get(CONF_COIL),
                self.outdoor_entity,
                *(self.config.get(CONF_PAUSE) or []),
            )
            if e
        ]

    def _temperature(self, key: str, get: StateGetter) -> float | None:
        entity = self.config.get(key)
        if not entity or (state := get(entity)) is None:
            return None
        return _celsius(state.state, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))

    def _power(self, get: StateGetter) -> float | None:
        state = get(self.config[CONF_POWER])
        if state is None:
            return None
        number = _float(state.state)
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if number is None or not unit or unit == UnitOfPower.WATT:
            return number
        try:
            return PowerConverter.convert(number, unit, UnitOfPower.WATT)
        except Exception:  # noqa: BLE001 - unknown unit: take the number
            return number

    def _direction(
        self, room: float | None, coil: float | None, get: StateGetter
    ) -> Direction:
        climate_id = self.config.get(CONF_CLIMATE)
        compressor: bool | None = None
        if entity := self.config.get(CONF_COMPRESSOR):
            state = get(entity)
            if state is not None and state.state in ("on", "off"):
                compressor = state.state == STATE_ON
        if not climate_id:
            return Direction(None)
        state = get(climate_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return Direction(None)
        return ac_direction(
            state.attributes.get("hvac_action"), state.state, compressor, coil, room
        )

    def _paused(self, get: StateGetter) -> bool:
        for entity in self.config.get(CONF_PAUSE) or []:
            state = get(entity)
            if state is not None and state.state in PAUSE_STATES:
                return True
        return False

    def read(self, now: float) -> Reading:
        """Current inputs and the thermal power of the AC."""
        self.outdoor_temperature = self._outdoor(now)
        return self.evaluate(self.hass.states.get, self.outdoor_temperature)

    def evaluate(self, get: StateGetter, outdoor: float | None) -> Reading:
        """Inputs and thermal power of the AC from the given states.

        Pure: used for the live readings and to replay the recorder history.
        """
        room = self._temperature(CONF_TEMPERATURE, get)
        coil = self._temperature(CONF_COIL, get)
        raw = self._power(get)
        paused = self._paused(get)
        if self.config.get(CONF_CLIMATE):
            direction = self._direction(room, coil, get)
        elif raw is None:
            direction = Direction(None)
        else:
            direction = Direction(
                MODE_HEAT if raw > 0 else MODE_COOL if raw < 0 else MODE_OFF
            )

        mode = direction.mode
        cop: CopResult | None = None
        thermal: float | None = None
        delivering = coil_delivers(mode, coil, room)
        if raw is not None and mode is not None:
            if mode == MODE_OFF or direction.defrost or not delivering:
                thermal = 0.0
            else:
                magnitude = abs(raw)
                if self.electrical:
                    cop = self._cop(mode, room, coil, outdoor)
                    magnitude *= cop.value
                thermal = magnitude if mode == MODE_HEAT else -magnitude
        coil_delta: float | None = None
        if coil is not None and room is not None and thermal is not None:
            coil_delta = 0.0 if thermal == 0 else coil - room
        return Reading(
            room, raw, direction, thermal, cop, paused, delivering, coil_delta
        )

    def _cop(
        self,
        mode: str,
        room: float | None,
        coil: float | None,
        outdoor: float | None,
    ) -> CopResult:
        if self.config[CONF_COP_MODE] == COP_FIXED:
            return CopResult(self.cop_model.rated(mode), "rated")
        return self.cop_model.cop(mode, room, outdoor, coil)

    # ------------------------------------------------------------ processing

    @callback
    def _on_state_change(self, _event: Event[EventStateChangedData]) -> None:
        self._refresh(sample=False)

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self._refresh(sample=True)

    @callback
    def _refresh(self, sample: bool) -> None:
        now = dt_util.utcnow().timestamp()
        reading = self.read(now)
        self.reading = reading
        if sample:
            self._sample(now, reading)
        self._notify()

    def heat_output(self, reading: Reading | None) -> float | None:
        """AC heat reaching the room: from the coil once its factor is known."""
        if reading is None or reading.thermal_power is None:
            return None
        if self.coil_factors is None:
            return reading.thermal_power
        return self.coil_factors.power(reading.coil_delta, reading.thermal_power)

    def _sample(self, now: float, reading: Reading) -> None:
        power = reading.thermal_power
        item = (now, reading.temperature, power, reading.fittable, reading.coil_delta)
        if self.importing:
            # Appended to the imported history once it's ready.
            self._import_buffer.append(item)
        else:
            self.history.add(*item)
        if (heat := self.heat_output(reading)) is not None:
            self._last_power = heat
        if reading.temperature is not None and power is not None:
            self._live.append(Sample(now, power, reading.temperature))
        while self._live and self._live[0].t < now - self._live_seconds:
            self._live.popleft()
        stats = window_stats(self._live)
        if stats is None or stats.span < self._live_seconds * 0.5:
            self.temperature_rate = None
        else:
            self.temperature_rate = stats.slope
        self._step_filter(now, reading.temperature)
        self._save()

    def _step_filter(self, now: float, measured: float | None) -> None:
        """Advance the live filter; the AC heat of the last interval counts."""
        if self.filter is None:
            return
        previous = self._filter_time
        self._filter_time = now
        if previous is None or not self.filter.ready:
            if measured is not None:
                self.filter.reset(measured)
            self._update_settled()
            return
        dt = (now - previous) / 3600
        if dt <= 0:
            return
        if dt > FILTER_RESET_HOURS:
            # A gap (power outage, Home Assistant down): carry the slow
            # surfaces and walls across it with the AC off, instead of
            # resetting them to the first reading after it (a restarting
            # sensor can read far too low for an hour).
            self.filter.step(dt, 0.0, measured)
            self._update_settled()
            return
        self.filter.step(dt, self._last_power, measured)
        self._update_settled()

    def _update_settled(self) -> None:
        if self.filter is None or not self.filter.ready:
            self.settled_temperature = None
            return
        self.settled_temperature = self.filter.forecast(1.0, 0.0)[AIR]

    # ----------------------------------------------------------------- model

    @property
    def status(self) -> str:
        """Learning (not enough data yet), importing, fitting or ready."""
        if self.importing:
            return ModelStatus.IMPORTING
        if self.fitting:
            return ModelStatus.FITTING
        return ModelStatus.READY if self.params is not None else ModelStatus.LEARNING

    @property
    def ready(self) -> bool:
        """Whether the model has parameters."""
        return self.params is not None

    @property
    def capacity(self) -> float | None:
        """Heat capacity of air and surfaces (Wh/K)."""
        return self.params.room_capacity if self.params else None

    @property
    def estimated_temperature(self) -> float | None:
        """The room's surface temperature (°C)."""
        return self.filter.mass_temperature if self.filter else None

    @property
    def wall_temperature(self) -> float | None:
        """The walls' deeper layers (°C)."""
        return self.filter.wall_temperature if self.filter else None

    @property
    def air_temperature(self) -> float | None:
        """The filtered air temperature (°C)."""
        return self.filter.air_temperature if self.filter else None

    @property
    def net_heat_gain(self) -> float | None:
        """Net heat flow into the room without the AC (W)."""
        return self.filter.net_gain if self.filter else None

    @property
    def delivered_heat(self) -> float | None:
        """AC heat that reaches the room right now (W)."""
        return self.filter.delivered if self.filter else None

    @property
    def estimated_rate(self) -> float | None:
        """Rate of change of the mass temperature (K/h)."""
        return self.filter.mass_rate() if self.filter else None

    @property
    def forecast_errors(self) -> list[float] | None:
        """RMS forecast errors at 15, 30, 60 min of the last fit (K)."""
        if self.last_fit is not None:
            return self.last_fit.forecast_errors
        return self._stored_errors

    def _fit_due(self, now: float) -> bool:
        if self.fitting:
            return False
        if self.history.hours < MIN_HISTORY_HOURS:
            return False
        if self.history.active_changes() < MIN_AC_CHANGES:
            return False
        if self.params is None or self.last_fit_time is None:
            return True
        return now - self.last_fit_time >= self._refit_seconds

    async def _on_fit_timer(self, _now: datetime) -> None:
        await self.async_maybe_fit()

    async def async_maybe_fit(self, force: bool = False) -> None:
        """Fit the room model if it is due (or forced and there is data)."""
        now = dt_util.utcnow().timestamp()
        if not (self._fit_due(now) or (force and not self.fitting)):
            return
        factors = self.history.coil_factors()
        series = self.history.series(FIT_STEP_MINUTES, factors)
        fine = self.history.series(1, factors)
        current = self.params
        points = self._points_in(fine)
        self.fitting = True
        self._notify()
        started = time.monotonic()
        try:
            (
                result,
                current_cost,
                state,
                estimates,
            ) = await self.hass.async_add_executor_job(
                _run_fit, series, fine, current, self.share, points
            )
        finally:
            self.fitting = False
        self.last_fit_seconds = time.monotonic() - started
        self.last_fit_time = now
        if result is not None:
            self.coil_factors = factors if (factors.heat or factors.cool) else None
        if result is None:
            self.last_fit_outcome = "not_enough_data"
        elif current_cost is not None and result.cost > current_cost * FIT_ACCEPT_RATIO:
            self.last_fit_outcome = "kept_previous"
        else:
            self.last_fit_outcome = "updated"
            self.last_fit = result
            for k, values in estimates.items():
                self.calibration[k]["estimates"] = values
            params = result.params
            share = self._update_share()
            if share is not None and abs(share - params.gain_share_air) > 1e-6:
                params = replace(params, gain_share_air=share)
                state = await self.hass.async_add_executor_job(warm_state, params, fine)
                result = replace(result, params=params)
                self.last_fit = result
            self._apply(params, state)
            _LOGGER.info(
                "Room model: air %.0f Wh/K, mass %.0f Wh/K, coupling %.0f W/K, "
                "heat delay %.1f min; forecast error %.2f K at 1 h (%.0f s)",
                result.params.air_capacity,
                result.params.mass_capacity,
                result.params.coupling,
                result.params.heat_delay,
                result.forecast_errors[-1],
                self.last_fit_seconds,
            )
        self._save(immediately=True)
        self._notify()

    async def async_import_history(self, rebuild: bool = False) -> None:
        """Replay the recorder's history of the inputs into the history.

        Without `rebuild` the imported history only replaces the stored one
        if it is longer (first setup, or after the recorder had more). With
        it (after changing the COP or the sensors), it always replaces it
        and the model is fitted again.
        """
        if self.importing:
            return
        self.importing = True
        self._import_buffer = []
        self._notify()
        try:
            imported = await async_rebuild_history(
                self, self.history.max_minutes / 1440
            )
        except Exception:
            _LOGGER.exception("Importing the recorder history failed")
            imported = None
        buffer, self._import_buffer = self._import_buffer, []
        replaced = imported is not None and (
            rebuild or imported.hours > self.history.hours
        )
        if replaced:
            assert imported is not None
            self.history = imported
            self.last_import_outcome = "imported"
            _LOGGER.info("Imported %.1f h of history from the recorder", imported.hours)
        else:
            self.last_import_outcome = "no_data" if imported is None else "kept"
        for item in buffer:
            self.history.add(*item)
        self.importing = False
        self.last_import_time = dt_util.utcnow().timestamp()
        if replaced and self.params is not None:
            state = await self.hass.async_add_executor_job(
                warm_state, self.params, self.history.series(1, self.coil_factors)
            )
            self._apply(self.params, state)
        self._save(immediately=True)
        self._notify()
        if replaced and rebuild:
            await self.async_maybe_fit(force=True)

    # ----------------------------------------------------------- calibration

    @property
    def share(self) -> float:
        """Share of the heat loss acting on the air (calibrated, else 1)."""
        found = best_share(
            [(p["temperature"], p["estimates"]) for p in self.calibration]
        )
        return found[0] if found else 1.0

    def _update_share(self) -> float | None:
        found = best_share(
            [(p["temperature"], p["estimates"]) for p in self.calibration]
        )
        self.calibration_error = found[1] if found else None
        return found[0] if found else None

    def _points_in(self, fine: Series) -> dict[int, int]:
        """Calibration points inside the history: {point number: sample}."""
        if self.history.start is None:
            return {}
        result = {}
        for k, point in enumerate(self.calibration):
            index = int(point["t"] // 60) - self.history.start
            if 0 <= index < len(fine):
                result[k] = index
        return result

    async def async_calibrate(
        self, temperature: float, when: datetime | None = None
    ) -> None:
        """Add a surface temperature measured with a thermometer.

        The share of the heat loss on the air is set so that the estimated
        room temperature matches all measurements as well as possible.
        """
        if self.params is None:
            raise HomeAssistantError("The room model isn't ready yet")
        fine = self.history.series(1, self.coil_factors)
        if when is not None and when.tzinfo is None:
            # A time without a zone is meant in Home Assistant's time zone.
            when = when.replace(tzinfo=dt_util.get_default_time_zone())
        t = (when or dt_util.utcnow()).timestamp()
        if self.history.start is None or not len(fine):
            raise HomeAssistantError("There is no history yet")
        index = min(int(t // 60) - self.history.start, len(fine) - 1)
        if index < 0:
            raise HomeAssistantError(
                "That time is older than the history the model keeps"
            )
        estimates = await self.hass.async_add_executor_job(
            surface_estimates, self.params, fine, index
        )
        self.calibration.append(
            {"t": t, "temperature": float(temperature), "estimates": estimates}
        )
        share = self._update_share()
        if share is not None:
            params = replace(self.params, gain_share_air=share)
            state = await self.hass.async_add_executor_job(warm_state, params, fine)
            self._apply(params, state)
        _LOGGER.info(
            "Calibrated with %.1f °C: share of the heat loss on the air %.2f, "
            "error %.2f K over %d measurements",
            temperature,
            self.share,
            self.calibration_error or 0.0,
            len(self.calibration),
        )
        self._save(immediately=True)
        self._notify()

    async def async_clear_calibration(self) -> None:
        """Forget the thermometer readings (share back to 1)."""
        self.calibration = []
        self.calibration_error = None
        if self.params is not None:
            params = replace(self.params, gain_share_air=1.0)
            state = await self.hass.async_add_executor_job(
                warm_state, params, self.history.series(1, self.coil_factors)
            )
            self._apply(params, state)
        self._save(immediately=True)
        self._notify()

    def _apply(self, params: RoomParams, state: list[float] | None) -> None:
        """Use new parameters, starting from the state replayed on the history.

        The history ends with the last complete minute, so the live filter
        continues from there.
        """
        self.params = params
        self.filter = RoomFilter(params)
        if state is not None:
            self.filter.x = list(state)
            self._filter_time = self.history.end
        self._update_settled()

    # --------------------------------------------------------------- storage

    def _data(self) -> dict[str, Any]:
        errors = self.forecast_errors
        factors = self.coil_factors
        return {
            "params": self.params.as_dict() if self.params else None,
            "coil_factors": (
                {"heat": factors.heat, "cool": factors.cool} if factors else None
            ),
            "fit": {
                "model_version": MODEL_VERSION,
                "time": self.last_fit_time,
                "outcome": self.last_fit_outcome,
                "forecast_errors": list(errors) if errors else None,
            },
            "calibration": self.calibration,
            "calibration_error": self.calibration_error,
            "history": self.history.as_dict(),
        }

    def _save(self, immediately: bool = False) -> None:
        # The history changes every minute; write it every 10 minutes (and
        # on shutdown), the model right away. A new delayed save request
        # restarts the delay, so only ask when none is pending.
        now = time.monotonic()
        if (
            not immediately
            and self._save_requested is not None
            and now - self._save_requested < SAVE_DELAY_SECONDS
        ):
            return
        self._save_requested = now
        self._store.async_delay_save(
            self._data, 1 if immediately else SAVE_DELAY_SECONDS
        )

    async def async_reset(self) -> None:
        """Forget the model and the history and start learning again."""
        self.params = None
        self.coil_factors = None
        self.filter = None
        self.last_fit = None
        self.last_fit_time = None
        self.last_fit_outcome = None
        self._stored_errors = None
        self.settled_temperature = None
        self.history.clear()
        await self._store.async_save(self._data())
        self._notify()


def _run_fit(
    series: Series,
    fine: Series,
    current: RoomParams | None,
    share: float,
    points: dict[int, int],
) -> tuple[
    FitResult | None, float | None, list[float] | None, dict[int, list[float | None]]
]:
    """Fit in the executor.

    Also returns the cost of the current parameters (to compare), the filter
    state of the new ones after the history at 1 min resolution, and fresh
    surface estimates (per share) for the calibration points in the history.
    """
    current_cost = prediction_cost(current, series)[0] if current else None
    if current is None:
        result = fit(series, max_evaluations=FIT_EVALUATIONS, share=share)
    else:
        result = fit(
            series,
            start=current,
            max_evaluations=REFIT_EVALUATIONS,
            restarts=False,
            share=share,
        )
    if result is None:
        return None, current_cost, None, {}
    state = warm_state(result.params, fine)
    estimates = {
        k: surface_estimates(result.params, fine, index) for k, index in points.items()
    }
    return result, current_cost, state, estimates
