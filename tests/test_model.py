"""Room model: discretization, filter and fit on a simulated room."""

from __future__ import annotations

import math

import pytest

from custom_components.heatflux.model import (
    AIR,
    DELIVERED,
    GAIN,
    SURFACE,
    WALL,
    RoomFilter,
    RoomParams,
    Series,
    _expm,
    _matmul,
    best_share,
    discretize,
    fit,
    nelder_mead,
    prediction_cost,
    steady_covariance,
    surface_estimates,
)

from .room_sim import SimRoom

TRUE = RoomParams(
    air_capacity=100.0,
    mass_capacity=1300.0,
    wall_capacity=4000.0,
    coupling=900.0,
    wall_coupling=650.0,
    heat_delay=6.0,
)


def simulate(hours: float, step_minutes: int = 2, **kwargs):
    """Series of the simulated room and its true surface temperature."""
    room = SimRoom(**kwargs)
    temperature: list[float | None] = []
    power: list[float] = []
    surface: list[float] = []
    for _ in range(round(hours * 60 / step_minutes)):
        # Mean AC power over the interval, temperature at its end.
        on_seconds = 0.0
        for _ in range(step_minutes * 6):
            on_seconds += 10.0 if room.on else 0.0
            room.advance(10.0)
        power.append(room.ac_power * on_seconds / (step_minutes * 60))
        temperature.append(room.measured())
        surface.append(room.mass)
    series = Series(
        dt=step_minutes / 60,
        temperature=temperature,
        power=power,
        weight=[True] * len(power),
    )
    return series, surface, room


@pytest.fixture(scope="module")
def three_days():
    return simulate(72, setback=3.0)


@pytest.fixture(scope="module")
def fitted(three_days) -> RoomParams:
    result = fit(three_days[0])
    assert result is not None
    return result.params


def test_expm_matches_closed_form() -> None:
    # Rotation generator: exp([[0, -a], [a, 0]]) = [[cos a, -sin a], [sin a, cos a]].
    a = 2.5
    e = _expm([[0.0, -a], [a, 0.0]])
    assert e[0][0] == pytest.approx(math.cos(a), abs=1e-10)
    assert e[1][0] == pytest.approx(math.sin(a), abs=1e-10)
    e = _expm([[-30.0, 0.0], [0.0, 0.5]])
    assert e[0][0] == pytest.approx(math.exp(-30), abs=1e-12)
    assert e[1][1] == pytest.approx(math.exp(0.5), rel=1e-12)


def test_steady_covariance_solves_the_riccati_equation() -> None:
    d = discretize(TRUE, 1 / 60)
    f = d.f
    t2 = 0.08**2 / 60
    noise = [t2, t2, t2, TRUE.gain_noise**2 / 60, 1e-6]
    r = TRUE.sensor_noise**2
    p = steady_covariance(f, noise, r)
    # P = F (P - P Hᵀ (H P Hᵀ + R)⁻¹ H P) Fᵀ + Q with H = [1, 0, 0, 0, 0].
    s = p[0][0] + r
    updated = [[p[i][j] - p[i][0] * p[0][j] / s for j in range(5)] for i in range(5)]
    fp = _matmul(_matmul(f, updated), [list(col) for col in zip(*f, strict=True)])
    for i in range(5):
        for j in range(5):
            expected = fp[i][j] + (noise[i] if i == j else 0.0)
            assert p[i][j] == pytest.approx(expected, rel=1e-6, abs=1e-12)


def test_discretize_steady_rise() -> None:
    # Constant AC heat P and gain Q: in the end all three temperatures rise
    # at (P + Q) / (C_air + C_surf + C_wall).
    d = discretize(TRUE, 1 / 60)
    x = [20.0, 20.0, 20.0, -500.0, 0.0]
    for _ in range(60 * 60):
        x = [
            sum(d.f[i][j] * x[j] for j in range(5)) + d.g[i] * 2000.0 for i in range(5)
        ]
    before = x[:]
    x = [sum(d.f[i][j] * x[j] for j in range(5)) + d.g[i] * 2000.0 for i in range(5)]
    for node in (AIR, SURFACE, WALL):
        rate = (x[node] - before[node]) * 60
        assert rate == pytest.approx(1500 / TRUE.total_capacity, rel=1e-3)
    assert x[DELIVERED] == pytest.approx(2000.0)
    assert x[GAIN] == pytest.approx(-500.0)


def test_nelder_mead_rosenbrock() -> None:
    def rosen(v):
        return (1 - v[0]) ** 2 + 100 * (v[1] - v[0] ** 2) ** 2

    best, value, _ = nelder_mead(
        rosen, [-1.2, 1.0], max_evaluations=2000, tolerance=1e-12
    )
    assert value < 1e-8
    assert best == pytest.approx([1.0, 1.0], abs=1e-3)


def test_params_round_trip() -> None:
    assert RoomParams.from_dict(TRUE.as_dict()) == TRUE
    assert TRUE.air_time_constant == pytest.approx(100 / 900 * 60)
    assert TRUE.total_capacity == 5400
    # Parameters of the older two-node model don't load.
    with pytest.raises(KeyError):
        RoomParams.from_dict({"air_capacity": 1, "mass_capacity": 2, "coupling": 3})


def test_fit_recovers_the_room(fitted: RoomParams) -> None:
    assert fitted.air_capacity == pytest.approx(TRUE.air_capacity, rel=0.25)
    assert fitted.mass_capacity == pytest.approx(TRUE.mass_capacity, rel=0.2)
    assert fitted.coupling == pytest.approx(TRUE.coupling, rel=0.15)
    assert fitted.heat_delay == pytest.approx(TRUE.heat_delay, abs=1.5)
    # The walls are only weakly determined by the air temperature: a larger
    # wall store with a more variable gain forecasts as well. They must just
    # be the big, slow store; the surface estimate is checked below.
    assert fitted.wall_capacity > fitted.mass_capacity
    assert fitted.wall_coupling == pytest.approx(TRUE.wall_coupling, rel=0.5)


def test_fit_forecasts_well(three_days, fitted: RoomParams) -> None:
    series, _, _ = three_days
    _, rms = prediction_cost(fitted, series)
    # Sensor resolution alone is ~0.03 K; persistence would be off by ~1 K.
    assert max(rms) < 0.08


def test_filter_estimates_surfaces_and_gain(three_days, fitted: RoomParams) -> None:
    series, surface, room = three_days
    f = RoomFilter(fitted)
    errors = []
    for i, (measured, power) in enumerate(
        zip(series.temperature, series.power, strict=True)
    ):
        f.step(series.dt, power, measured)
        if i * series.dt > 12:  # after the filter settled
            errors.append(abs(f.mass_temperature - surface[i]))
    assert sum(errors) / len(errors) < 0.1
    assert max(errors) < 0.3
    assert f.net_gain == pytest.approx(room.gain(room.t), abs=250)
    assert f.wall_temperature == pytest.approx(room.wall, abs=1.0)


def test_long_run_surfaces_catch_up() -> None:
    """Hours of heating: the surfaces get close to the air (the case where
    the two-node model drifted)."""
    f = RoomFilter(TRUE)
    f.x = [20.0, 20.0, 20.0, -600.0, 0.0]
    x = f.forecast(6.0, power=1500.0)
    gap = x[AIR] - x[SURFACE]
    # Air above surfaces by (P + Q) / H, not by P / H.
    assert gap == pytest.approx((1500 - 600) / TRUE.coupling, abs=0.15)
    assert x[SURFACE] > x[WALL] > 20.0


def test_without_ac_the_air_ends_below_the_surfaces() -> None:
    f = RoomFilter(TRUE)
    f.x = [21.0, 21.0, 21.0, -600.0, 0.0]
    x = f.forecast(3.0)
    assert x[AIR] < x[SURFACE] < x[WALL]
    assert x[SURFACE] - x[AIR] == pytest.approx(600 / TRUE.coupling, abs=0.15)


def test_filter_reset_and_gaps() -> None:
    f = RoomFilter(TRUE)
    assert not f.ready
    f.step(1 / 60, 0.0, None)
    assert not f.ready
    f.step(1 / 60, 0.0, 21.0)
    assert f.air_temperature == pytest.approx(21.0)
    assert f.mass_temperature == pytest.approx(21.0)
    assert f.wall_temperature == pytest.approx(21.0)
    f.step(1 / 60, 0.0, None)  # missing reading: prediction only
    assert f.ready


def test_fit_needs_enough_data() -> None:
    series, _, _ = simulate(4)
    assert fit(series) is None


def _outage(series: Series, surface: list[float], at_hours: float):
    """A 1.75 h power outage, then a sensor that restarts reading far too low
    and creeps back over an hour (like a BME688 after a cold start)."""
    temps = list(series.temperature)
    power = list(series.power)
    start = round(at_hours / series.dt)
    gap = round(1.75 / series.dt)
    for i in range(start, start + gap):
        temps[i] = None
        power[i] = 0.0
    for k, i in enumerate(range(start + gap, start + gap + round(1.0 / series.dt))):
        true = temps[i] if temps[i] is not None else surface[i]
        temps[i] = true - 14.0 * math.exp(-k * series.dt / 0.25)
    return Series(series.dt, temps, power, list(series.weight)), start + gap


def _worst_surface_error(params, series, surface, after):
    f = RoomFilter(params)
    worst = 0.0
    ignored = 0
    for i, (measured, power) in enumerate(
        zip(series.temperature, series.power, strict=True)
    ):
        f.step(series.dt, power, measured)
        ignored += f.rejecting
        if i >= after:
            worst = max(worst, abs(f.mass_temperature - surface[i]))
    return worst, ignored


def test_sensor_restart_after_outage_is_ignored(three_days, fitted) -> None:
    series, surface, _ = three_days
    broken, after = _outage(series, surface, 40.0)
    # The same outage with a sensor that comes back right.
    clean_temps = [
        None if b is None else t
        for b, t in zip(broken.temperature, series.temperature, strict=True)
    ]
    clean = Series(series.dt, clean_temps, broken.power, list(series.weight))
    worst, ignored = _worst_surface_error(fitted, broken, surface, after)
    baseline, _ = _worst_surface_error(fitted, clean, surface, after)
    assert ignored >= round(0.75 / series.dt)
    # The bogus readings (a 14 K dip) add almost nothing to bridging the gap.
    assert worst < baseline + 0.15


def test_fit_is_not_bent_by_a_sensor_restart(three_days, fitted) -> None:
    series, surface, _ = three_days
    broken, _ = _outage(series, surface, 40.0)
    result = fit(broken, start=fitted, max_evaluations=400, restarts=False)
    assert result is not None
    p = result.params
    assert p.gain_noise > 5  # didn't collapse to the bound
    assert p.mass_capacity == pytest.approx(fitted.mass_capacity, rel=0.3)
    assert p.coupling == pytest.approx(fitted.coupling, rel=0.3)
    assert max(result.forecast_errors) < 0.12


def test_lasting_change_is_taken_over_after_an_hour() -> None:
    f = RoomFilter(TRUE)
    f.x = [21.0, 21.0, 21.0, -600.0, 0.0]
    # The sensor now reads 5 K lower for good (e.g. moved next to a window).
    steps = 0
    while f.x[AIR] > 17.0 and steps < 200:
        f.step(1 / 60, 0.0, 16.0)
        steps += 1
    assert 55 <= steps <= 65  # ignored for an hour, then the air is taken over
    assert f.mass_temperature > 19.5  # the surfaces didn't jump


def test_gap_is_bridged_without_resetting_the_surfaces() -> None:
    f = RoomFilter(TRUE)
    f.x = [22.0, 21.5, 21.0, -800.0, 0.0]
    f.step(1.75, 0.0, 6.0)  # 1.75 h outage, then a bogus first reading
    assert f.rejecting
    assert 19.0 < f.mass_temperature < 21.5
    assert f.wall_temperature > 20.0


def test_share_moves_the_surfaces_not_the_forecasts(three_days, fitted) -> None:
    from dataclasses import replace

    series, _, _ = three_days
    costs = [
        prediction_cost(replace(fitted, gain_share_air=s), series)[0]
        for s in (0.0, 0.5, 1.0)
    ]
    assert max(costs) - min(costs) < 0.01
    estimates = surface_estimates(fitted, series, len(series) - 1, (0.0, 1.0))
    # With the AC off the air ends below the surfaces by share × |Q| / H.
    assert estimates[1] - estimates[0] > 0.2


def test_calibration_recovers_the_share() -> None:
    """A room whose heat loss splits 50/50: one thermometer reading of the
    surfaces is enough to find the split."""
    series, surface, _ = simulate(72, setback=3.0, gain_share_air=0.5)
    result = fit(series)  # fitted as if all loss were on the air
    assert result is not None
    index = len(series) - 5
    points = [(surface[index], surface_estimates(result.params, series, index))]
    found = best_share(points)
    assert found is not None
    share, error = found
    assert share == pytest.approx(0.5, abs=0.2)
    assert error < 0.1
    # Two readings at different moments agree on it.
    other = len(series) - 300
    points.append((surface[other], surface_estimates(result.params, series, other)))
    share2, _ = best_share(points)
    assert share2 == pytest.approx(0.5, abs=0.2)


def test_best_share_edge_cases() -> None:
    shares = (0.0, 0.5, 1.0)
    assert best_share([], shares) is None
    assert best_share([(20.0, [None, None, None])], shares) is None
    # Exact match at the end of the range.
    share, error = best_share([(21.0, [20.0, 20.5, 21.0])], shares)
    assert share == 1.0
    assert error == pytest.approx(0.0, abs=1e-9)
    # Between grid points.
    share, _ = best_share([(20.25, [20.0, 20.5, 21.0])], shares)
    assert share == pytest.approx(0.25, abs=0.05)
