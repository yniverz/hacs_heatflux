"""Constants for the Heat Flux integration."""

from __future__ import annotations

from typing import Any

DOMAIN = "heatflux"
DEFAULT_NAME = "Room"
STORAGE_VERSION = 1

# Sources (config flow and first options step).
CONF_TEMPERATURE = "temperature_sensor"
CONF_POWER = "power_sensor"
CONF_POWER_TYPE = "power_type"
CONF_CLIMATE = "climate_entity"
CONF_COMPRESSOR = "compressor_sensor"
CONF_COIL = "coil_temperature_sensor"
CONF_OUTDOOR_SOURCE = "outdoor_source"
CONF_OUTDOOR = "outdoor_entity"
CONF_PAUSE = "pause_entities"

POWER_ELECTRICAL = "electrical"
POWER_THERMAL = "thermal"

OUTDOOR_OPEN_METEO = "open_meteo"
OUTDOOR_ENTITY = "entity"
OUTDOOR_NONE = "none"

# Efficiency.
CONF_COP_MODE = "cop_mode"
CONF_HEAT_COP = "heat_cop"
CONF_HEAT_REF = "heat_ref_outdoor"
CONF_COOL_EER = "cool_eer"
CONF_COOL_REF = "cool_ref_outdoor"
COP_MODEL = "model"
COP_FIXED = "fixed"

# Room model.
CONF_HISTORY_DAYS = "history_days"
CONF_REFIT_HOURS = "refit_hours"
CONF_LIVE_WINDOW = "live_minutes"

SOURCE_KEYS = (
    CONF_TEMPERATURE,
    CONF_POWER,
    CONF_POWER_TYPE,
    CONF_CLIMATE,
    CONF_COMPRESSOR,
    CONF_COIL,
    CONF_OUTDOOR_SOURCE,
    CONF_OUTDOOR,
    CONF_PAUSE,
)

DEFAULTS: dict[str, Any] = {
    CONF_POWER_TYPE: POWER_ELECTRICAL,
    CONF_OUTDOOR_SOURCE: OUTDOOR_OPEN_METEO,
    CONF_PAUSE: [],
    CONF_COP_MODE: COP_MODEL,
    CONF_HEAT_COP: 4.0,
    CONF_HEAT_REF: 7.0,
    CONF_COOL_EER: 6.1,
    CONF_COOL_REF: 25.0,
    CONF_LIVE_WINDOW: 20,
    CONF_HISTORY_DAYS: 4,
    CONF_REFIT_HOURS: 6,
}

SAMPLE_INTERVAL_SECONDS = 30
# Bumped when the model or the fit changes: stored fits of older versions are
# replaced by a fresh fit right after the update.
MODEL_VERSION = 4
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_INTERVAL_MINUTES = 15
OUTDOOR_MAX_AGE_HOURS = 2
# The model needs this much history, with the AC switching on and off a few
# times, before the first fit.
MIN_HISTORY_HOURS = 12
MIN_AC_CHANGES = 6
# Fits run on a grid of this many minutes (half the work of 1 min, same result).
FIT_STEP_MINUTES = 2
FIT_EVALUATIONS = 900
REFIT_EVALUATIONS = 400
# Check every this many minutes whether a fit is due.
FIT_CHECK_MINUTES = 30
# A new fit replaces the old one unless it predicts this much worse.
FIT_ACCEPT_RATIO = 1.02
# The live filter starts over after a gap this long (h).
FILTER_RESET_HOURS = 0.25
# The indoor coil is this much colder than the room while "heating": defrost.
DEFROST_MARGIN = 2.0
# While heating, the AC only delivers heat once the coil is this much warmer
# than the room (and while cooling, colder): the indoor fan waits for it, and
# after a defrost the coil first has to warm up again.
COIL_DELIVERY_MARGIN = 5.0
# Coil vs room in auto mode without hvac_action: which way the AC works.
COIL_DIRECTION_MARGIN = 3.0
PAUSE_STATES = frozenset({"on", "open", "above_horizon", "true"})


def merged_config(data: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
    """Settings of an entry. Once the options flow ran, its sources replace
    those of the config flow (so cleared optional entities stay cleared)."""
    if CONF_TEMPERATURE in options:
        data = {k: v for k, v in data.items() if k not in SOURCE_KEYS}
    return {**DEFAULTS, **data, **options}
