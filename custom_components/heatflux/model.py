"""Room model: air, surfaces and walls, a Kalman filter and a parameter fit.

The room is three heat stores in a chain:

    air:      C_air  × dT_air/dt  = P_ac,delivered + H × (T_surf − T_air) + Q
    surfaces: C_surf × dT_surf/dt = H × (T_air − T_surf) + H_w × (T_wall − T_surf)
    walls:    C_wall × dT_wall/dt = H_w × (T_surf − T_wall)

- The AC heats the air. P_ac,delivered follows its heat output with a
  first-order delay (the indoor fan waits for a warm coil).
- The surfaces (furniture, the surface layer of walls, floor and ceiling)
  exchange heat with the air quickly. Their temperature is what a thermometer
  on a surface shows: the room's "real" temperature.
- The walls (deeper layers of walls, floor and ceiling) follow the surfaces
  slowly and soak up heat over hours of heating.
- Q is the net heat flow into the room from everything but the AC (air
  leakage, windows, the rest of the building, sun, people), as a slow random
  walk. It acts on the air: in long runs the surfaces get close to the air
  temperature, and with the AC off the air ends up a bit below the surfaces.

This structure was chosen on real data: it forecasts best, and only with the
loss on the air did the estimated surface temperature match surfaces measured
with a thermometer after hours of heating.

A Kalman filter estimates the three temperatures, Q and the delivered AC heat
from the measured (air) temperature. The parameters are fitted for the best
15-60 min forecasts over a few days of samples.

Plain Python on purpose (5×5 matrices): no numpy needed. Times in hours,
temperatures in °C, powers in W, heat capacities in Wh/K, couplings in W/K.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields, replace
import math

Matrix = list[list[float]]
Vector = list[float]

# States: air, surface and wall temperature, gain Q, delivered AC heat.
N = 5
AIR, SURFACE, WALL, GAIN, DELIVERED = range(N)
MASS = SURFACE  # the "room temperature"

# Random walk of the temperatures (K/√h): small model errors.
TEMPERATURE_NOISE = 0.08

# Readings this far (K) from the expected air temperature are ignored: a
# sensor restarting after a power outage can read 15 K low for an hour.
# Normal readings are within a few tenths. If a deviation lasts longer than
# RESYNC_HOURS, the air temperature is taken over as it is (only the air;
# surfaces and walls keep their slow estimate).
GATE = 3.0
RESYNC_HOURS = 1.0
# After this long without readings (a power outage, the sensor offline), the
# sensor's next readings are not used for SENSOR_SETTLE_HOURS: sensors that
# cold-start often read too low at first and creep back for a while.
GAP_HOURS = 10 / 60
SENSOR_SETTLE_HOURS = 1.5


@dataclass(frozen=True)
class RoomParams:
    """Parameters of the room model."""

    air_capacity: float = 100.0  # Wh/K
    mass_capacity: float = 1300.0  # Wh/K, surfaces
    wall_capacity: float = 4000.0  # Wh/K
    coupling: float = 900.0  # W/K, air ↔ surfaces
    wall_coupling: float = 650.0  # W/K, surfaces ↔ walls
    heat_delay: float = 6.0  # min, time constant of the delivered AC heat
    gain_noise: float = 30.0  # W/√h, how fast Q may change
    # Share of Q that acts on the air; the rest acts on the surfaces. It
    # doesn't change the air temperature forecasts (the data can't tell), only
    # the surface temperature: it is calibrated with thermometer readings of
    # the surfaces (see `surface_estimates`), not fitted.
    gain_share_air: float = 1.0
    # Only the ratio to gain_noise and TEMPERATURE_NOISE matters for the
    # filter, so this one stays fixed and gain_noise is fitted.
    sensor_noise: float = 0.3  # K

    @property
    def air_time_constant(self) -> float:
        """Minutes for the air to relax towards the surface temperature."""
        return self.air_capacity / self.coupling * 60

    @property
    def mass_time_constant(self) -> float:
        """Hours for the surfaces to follow the air."""
        return self.mass_capacity / self.coupling

    @property
    def wall_time_constant(self) -> float:
        """Hours for the walls to follow the surfaces."""
        return self.wall_capacity / self.wall_coupling

    @property
    def total_capacity(self) -> float:
        """All three together (Wh/K)."""
        return self.air_capacity + self.mass_capacity + self.wall_capacity

    @property
    def room_capacity(self) -> float:
        """Air and surfaces: what heats up within an hour or two (Wh/K).

        The walls are left out: their values are only loosely determined by
        the air temperature, and they matter over many hours.
        """
        return self.air_capacity + self.mass_capacity

    def as_dict(self) -> dict[str, float]:
        """For storage."""
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: dict) -> RoomParams:
        """From storage; raises for parameters of an older model."""
        defaults = {"gain_share_air": 1.0}  # added in 0.9
        return cls(
            **{
                f.name: float(data[f.name] if f.name in data else defaults[f.name])
                for f in fields(cls)
            }
        )


# Fitted as logarithms.
_FITTED = (
    "air_capacity",
    "mass_capacity",
    "wall_capacity",
    "coupling",
    "wall_coupling",
    "heat_delay",
    "gain_noise",
)
_BOUNDS = {
    "air_capacity": (2.0, 5000.0),
    "mass_capacity": (10.0, 50000.0),
    "wall_capacity": (10.0, 200000.0),
    "coupling": (2.0, 10000.0),
    "wall_coupling": (1.0, 10000.0),
    "heat_delay": (0.2, 30.0),
    "gain_noise": (1.0, 5000.0),
}


def _to_vector(p: RoomParams) -> Vector:
    return [math.log(getattr(p, key)) for key in _FITTED]


def _from_vector(v: Sequence[float]) -> RoomParams:
    def bounded(key: str, x: float) -> float:
        low, high = _BOUNDS[key]
        return min(max(math.exp(min(max(x, -50), 50)), low), high)

    return RoomParams(
        **{key: bounded(key, x) for key, x in zip(_FITTED, v, strict=True)}
    )


# ------------------------------------------------------------- linear algebra


def _matmul(a: Matrix, b: Matrix) -> Matrix:
    n, m, p = len(a), len(b), len(b[0])
    return [
        [sum(a[i][k] * b[k][j] for k in range(m)) for j in range(p)] for i in range(n)
    ]


def _expm(a: Matrix) -> Matrix:
    """Matrix exponential: scaling and squaring with a Taylor series."""
    n = len(a)
    norm = max(sum(abs(x) for x in row) for row in a)
    squarings = max(0, math.ceil(math.log2(norm)) + 1) if norm > 0.5 else 0
    scale = 2.0**squarings
    scaled = [[x / scale for x in row] for row in a]
    result = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    term = [row[:] for row in result]
    for k in range(1, 16):
        term = [[x / k for x in row] for row in _matmul(term, scaled)]
        result = [
            [r + t for r, t in zip(rr, tr, strict=True)]
            for rr, tr in zip(result, term, strict=True)
        ]
    for _ in range(squarings):
        result = _matmul(result, result)
    return result


@dataclass(frozen=True)
class Discrete:
    """The model for one time step, with the steady-state Kalman gain."""

    dt: float  # h
    f: Matrix  # state transition
    g: Vector  # input (AC power) → state
    gain: Vector  # Kalman gain for the air temperature measurement
    variance: float  # innovation variance (K²)
    covariance: Matrix  # predicted state covariance (steady state)


def discretize(p: RoomParams, dt: float) -> Discrete:
    """Exact discretization of the model for a time step of dt hours."""
    ca, cs, cw = p.air_capacity, p.mass_capacity, p.wall_capacity
    h, hw = p.coupling, p.wall_coupling
    sa = p.gain_share_air
    tau = p.heat_delay / 60
    # Augmented [[A, B], [0, 0]] gives F and G in one exponential.
    a = [
        [-h / ca, h / ca, 0.0, sa / ca, 1 / ca, 0.0],
        [h / cs, -(h + hw) / cs, hw / cs, (1 - sa) / cs, 0.0, 0.0],
        [0.0, hw / cw, -hw / cw, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.0, 0.0, -1 / tau, 1 / tau],
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    ]
    e = _expm([[x * dt for x in row] for row in a])
    f = [row[:N] for row in e[:N]]
    g = [e[i][N] for i in range(N)]

    t2 = TEMPERATURE_NOISE**2 * dt
    noise = [t2, t2, t2, p.gain_noise**2 * dt, 1e-6]
    r = p.sensor_noise**2
    cov = steady_covariance(f, noise, r)
    variance = cov[0][0] + r
    gain = [cov[i][0] / variance for i in range(N)]
    return Discrete(dt, f, g, gain, variance, cov)


def _inverse(m: Matrix) -> Matrix:
    """Inverse of a small matrix (Gauss-Jordan with partial pivoting)."""
    n = len(m)
    rows = [
        [*row, *(1.0 if i == j else 0.0 for j in range(n))] for i, row in enumerate(m)
    ]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(rows[r][col]))
        rows[col], rows[pivot] = rows[pivot], rows[col]
        scale = rows[col][col]
        rows[col] = [x / scale for x in rows[col]]
        for r in range(n):
            if r != col and rows[r][col]:
                factor = rows[r][col]
                rows[r] = [
                    a - factor * b for a, b in zip(rows[r], rows[col], strict=True)
                ]
    return [row[n:] for row in rows]


def steady_covariance(f: Matrix, noise: Sequence[float], r: float) -> Matrix:
    """Steady-state predicted covariance of the filter (discrete Riccati).

    Solved with the structure-preserving doubling algorithm: every iteration
    doubles the time span covered, so even the slow wall mode (hours, at
    minute steps) converges in a few dozen iterations.
    """
    n = len(f)
    identity = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    a = [[f[j][i] for j in range(n)] for i in range(n)]  # Fᵀ
    g = [[0.0] * n for _ in range(n)]
    g[0][0] = 1.0 / r  # Hᵀ R⁻¹ H, measurement of the air temperature
    h = [[noise[i] if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _ in range(64):
        w = _inverse(
            [
                [
                    identity[i][j] + sum(g[i][k] * h[k][j] for k in range(n))
                    for j in range(n)
                ]
                for i in range(n)
            ]
        )
        aw = _matmul(a, w)
        a_t = [[a[j][i] for j in range(n)] for i in range(n)]
        new_g = _matmul(_matmul(aw, g), a_t)
        new_h = _matmul(_matmul(a_t, h), _matmul(w, a))
        new_a = _matmul(aw, a)
        g = [[g[i][j] + new_g[i][j] for j in range(n)] for i in range(n)]
        change = max(abs(x) for row in new_h for x in row)
        h = [[h[i][j] + new_h[i][j] for j in range(n)] for i in range(n)]
        a = new_a
        if change < 1e-13 * max(1.0, max(abs(x) for row in h for x in row)):
            break
    # Symmetrize against rounding.
    return [[(h[i][j] + h[j][i]) / 2 for j in range(n)] for i in range(n)]


def _predict(d: Discrete, x: Vector, power: float) -> Vector:
    f, g = d.f, d.g
    x0, x1, x2, x3, x4 = x
    return [
        row[0] * x0 + row[1] * x1 + row[2] * x2 + row[3] * x3 + row[4] * x4 + gi * power
        for row, gi in zip(f, g, strict=True)
    ]


# --------------------------------------------------------------------- filter


class RoomFilter:
    """Live estimate of the temperatures, the net heat gain and the AC heat."""

    def __init__(self, params: RoomParams) -> None:
        """Initialize; call reset() with the first temperature."""
        self.params = params
        self._discrete: dict[float, Discrete] = {}
        self.x: Vector | None = None
        self.innovation: float | None = None
        self.rejected_hours = 0.0  # how long readings have been implausible
        self._rejecting = False
        self._without_reading = 0.0  # hours since the last reading
        self._settle = 0.0  # hours of readings still to ignore after a gap

    def _model(self, dt: float) -> Discrete:
        key = round(dt * 3600)
        if key not in self._discrete:
            if len(self._discrete) > 8:
                self._discrete.clear()
            self._discrete[key] = discretize(self.params, key / 3600)
        return self._discrete[key]

    def reset(
        self, temperature: float, gain: float = 0.0, delivered: float = 0.0
    ) -> None:
        """Start from a measured temperature (surfaces and walls the same)."""
        self.x = [temperature, temperature, temperature, gain, delivered]

    def step(self, dt: float, power: float, measured: float | None) -> None:
        """Advance by dt hours with the AC power, then correct with a measurement.

        The reading is not used during SENSOR_SETTLE_HOURS after a gap of at
        least GAP_HOURS, nor when it is implausible (GATE), unless that has
        lasted RESYNC_HOURS: then only the air temperature is set to it.
        """
        if self.x is None:
            if measured is None:
                return
            self.reset(measured)
        assert self.x is not None
        d = self._model(dt)
        x = _predict(d, self.x, power)
        if measured is None:
            self._without_reading += dt
            self.x = x
            return
        gap = self._without_reading + dt >= GAP_HOURS
        self._without_reading = 0.0
        e = measured - x[AIR]
        self.innovation = e
        if gap:
            self._settle = SENSOR_SETTLE_HOURS
        elif self._settle > 0:
            self._settle -= dt
        elif abs(e) <= GATE:
            self._rejecting = False
            self.rejected_hours = 0.0
            x = [x[i] + d.gain[i] * e for i in range(N)]
        else:
            self.rejected_hours = self.rejected_hours + dt if self._rejecting else 0.0
            self._rejecting = True
            if self.rejected_hours >= RESYNC_HOURS:
                self._rejecting = False
                self.rejected_hours = 0.0
                x[AIR] = measured
        self.x = x

    @property
    def rejecting(self) -> bool:
        """Whether the last reading was ignored (implausible or settling)."""
        return self._rejecting or self._settle > 0

    def forecast(
        self, hours: float, power: float = 0.0, step: float = 1 / 60
    ) -> Vector:
        """State after `hours` with constant AC power and the current gain."""
        assert self.x is not None
        d = self._model(step)
        x = self.x
        for _ in range(max(1, round(hours / step))):
            x = _predict(d, x, power)
        return x

    @property
    def ready(self) -> bool:
        """Whether there is an estimate."""
        return self.x is not None

    @property
    def air_temperature(self) -> float | None:
        """Filtered air temperature (°C)."""
        return self.x[AIR] if self.x else None

    @property
    def mass_temperature(self) -> float | None:
        """Estimated temperature of the room's surfaces (°C)."""
        return self.x[SURFACE] if self.x else None

    @property
    def wall_temperature(self) -> float | None:
        """Estimated temperature of the walls' deeper layers (°C)."""
        return self.x[WALL] if self.x else None

    @property
    def net_gain(self) -> float | None:
        """Net heat flow into the room without the AC (W)."""
        return self.x[GAIN] if self.x else None

    @property
    def delivered(self) -> float | None:
        """AC heat that reaches the room right now (W)."""
        return self.x[DELIVERED] if self.x else None

    def mass_rate(self) -> float | None:
        """Rate of change of the surface temperature (K/h)."""
        if not self.x:
            return None
        p = self.params
        x = self.x
        return (
            p.coupling * (x[AIR] - x[SURFACE])
            + p.wall_coupling * (x[WALL] - x[SURFACE])
            + (1 - p.gain_share_air) * x[GAIN]
        ) / p.mass_capacity


def initial_state(series: Series) -> Vector | None:
    """Starting state for a run over a series.

    The air starts at the first reading; surfaces and walls at the median of
    the first 12 hours. Walls take days to forget a wrong start, and the
    first reading can be a sensor fault (a window starting right after a
    power outage).
    """
    first = next((t for t in series.temperature if t is not None), None)
    if first is None:
        return None
    head = sorted(
        t for t in series.temperature[: round(12 / series.dt)] if t is not None
    )
    slow = head[len(head) // 2]
    return [first, slow, slow, 0.0, series.power[0]]


SHARES = tuple(i / 20 for i in range(21))  # candidate shares of Q on the air


def surface_estimates(
    params: RoomParams, series: Series, index: int, shares: Sequence[float] = SHARES
) -> list[float | None]:
    """Surface temperature at sample `index` of the series, per share of Q.

    For calibrating the share with a thermometer reading: the air forecasts
    are the same for every share, the surface temperature isn't.
    """
    result: list[float | None] = []
    for share in shares:
        f = RoomFilter(replace(params, gain_share_air=share))
        f.x = initial_state(series)
        for i in range(index + 1):
            f.step(series.dt, series.power[i], series.temperature[i])
        result.append(f.mass_temperature)
    return result


def best_share(
    points: Sequence[tuple[float, Sequence[float | None]]],
    shares: Sequence[float] = SHARES,
) -> tuple[float, float] | None:
    """Share of Q on the air that fits measured surface temperatures best.

    `points` are (measured temperature, estimates per share). Between two
    grid shares every estimate is taken as linear in the share, so the sum of
    squared errors is a parabola per segment: its minimum is exact. Returns
    the share and the rms error there.
    """
    usable = [(t, est) for t, est in points if all(e is not None for e in est)]
    if not usable:
        return None
    best: tuple[float, float] | None = None  # (sse, share)
    for k in range(len(shares) - 1):
        s0, s1 = shares[k], shares[k + 1]
        # error_i(u) = a_i + b_i u for u in [0, 1] along the segment
        a = [est[k] - t for t, est in usable]
        b = [est[k + 1] - est[k] for _, est in usable]
        bb = sum(x * x for x in b)
        u = -sum(x * y for x, y in zip(a, b, strict=True)) / bb if bb > 0 else 0.0
        u = min(max(u, 0.0), 1.0)
        sse = sum((x + y * u) ** 2 for x, y in zip(a, b, strict=True))
        if best is None or sse < best[0] - 1e-12:
            best = (sse, s0 + (s1 - s0) * u)
    assert best is not None
    return best[1], math.sqrt(best[0] / len(usable))


def warm_state(params: RoomParams, series: Series) -> Vector | None:
    """Filter state after running over the series (warm start after a fit)."""
    f = RoomFilter(params)
    f.x = initial_state(series)
    for measured, power in zip(series.temperature, series.power, strict=True):
        f.step(series.dt, power, measured)
    return f.x


# ------------------------------------------------------------------------ fit


@dataclass(frozen=True)
class Series:
    """Samples on a regular grid for fitting."""

    dt: float  # h
    temperature: list[float | None]  # measured air temperature
    power: list[float]  # thermal AC power (W)
    weight: list[bool]  # whether the sample counts for the fit

    def __len__(self) -> int:
        """Number of samples."""
        return len(self.power)


@dataclass(frozen=True)
class FitResult:
    """Fitted parameters and how well they predict."""

    params: RoomParams
    cost: float  # mean rms forecast error over the horizons (K)
    forecast_errors: list[float]  # rms error per horizon in HORIZONS (K)
    samples: int
    evaluations: int


BURN_IN_HOURS = 3.0


HORIZONS = (0.25, 0.5, 1.0)  # h: forecasts the fit optimizes for
FORECAST_EVERY = 0.25  # h between forecast starts


def prediction_errors(
    p: RoomParams,
    series: Series,
    horizons: Sequence[float] = HORIZONS,
    every: float = FORECAST_EVERY,
) -> list[list[float]]:
    """Air temperature forecast errors per horizon.

    The filter runs over the series; every `every` hours a forecast starts
    from the filtered state and runs with the real AC power (and the gain
    held constant). Its error against the measured temperature at each
    horizon is collected. Readings the filter finds implausible (GATE) are
    left out like in the live filter: they are sensor faults, not weather.
    """
    d = discretize(p, series.dt)
    steps = [max(1, round(h / series.dt)) for h in horizons]
    longest = max(steps)
    stride = max(1, round(every / series.dt))
    burn = int(BURN_IN_HOURS / series.dt)
    temps, powers, weight = series.temperature, series.power, series.weight
    first = next((t for t in temps if t is not None), None)
    errors: list[list[float]] = [[] for _ in horizons]
    if first is None:
        return errors
    f0, f1, f2, f3, f4 = d.f
    g0, g1, g2, g3, g4 = d.g
    k0, k1, k2, k3, k4 = d.gain
    a00, a01, a02, a03, a04 = f0
    a10, a11, a12, a13, a14 = f1
    a20, a21, a22, a23, a24 = f2
    a30, a31, a32, a33, a34 = f3
    a40, a41, a42, a43, a44 = f4
    x0, x1, x2, x3, x4 = initial_state(series) or (first, first, first, 0.0, 0.0)
    n = len(powers)
    dt = series.dt
    rejected = 0.0
    rejecting = False
    without = 0.0
    settle = 0.0
    # Pass 1: the filter. Implausible readings (sensor faults) are neither
    # used by it nor, in pass 2, as forecast targets.
    gated = [False] * n
    states: list[tuple[float, float, float, float, float]] = []
    for i in range(n):
        u = powers[i]
        x0, x1, x2, x3, x4 = (
            a00 * x0 + a01 * x1 + a02 * x2 + a03 * x3 + a04 * x4 + g0 * u,
            a10 * x0 + a11 * x1 + a12 * x2 + a13 * x3 + a14 * x4 + g1 * u,
            a20 * x0 + a21 * x1 + a22 * x2 + a23 * x3 + a24 * x4 + g2 * u,
            a30 * x0 + a31 * x1 + a32 * x2 + a33 * x3 + a34 * x4 + g3 * u,
            a40 * x0 + a41 * x1 + a42 * x2 + a43 * x3 + a44 * x4 + g4 * u,
        )
        measured = temps[i]
        if measured is None:
            without += dt
        else:
            gap = without + dt >= GAP_HOURS
            without = 0.0
            e = measured - x0
            if gap:
                settle = SENSOR_SETTLE_HOURS
                gated[i] = True
            elif settle > 0:
                settle -= dt
                gated[i] = True
            elif -GATE <= e <= GATE:
                rejecting = False
                x0, x1, x2, x3, x4 = (
                    x0 + k0 * e,
                    x1 + k1 * e,
                    x2 + k2 * e,
                    x3 + k3 * e,
                    x4 + k4 * e,
                )
            else:
                gated[i] = True
                rejected = rejected + dt if rejecting else 0.0
                rejecting = True
                if rejected >= RESYNC_HOURS:
                    rejecting = False
                    x0 = measured
        states.append((x0, x1, x2, x3, x4))
    # Pass 2: forecasts from the filtered states with the real AC power.
    for i in range(burn, n - longest, stride):
        y0, y1, y2, y3, y4 = states[i]
        h = 0
        for j in range(1, longest + 1):
            u = powers[i + j]
            y0, y1, y2, y3, y4 = (
                a00 * y0 + a01 * y1 + a02 * y2 + a03 * y3 + a04 * y4 + g0 * u,
                a10 * y0 + a11 * y1 + a12 * y2 + a13 * y3 + a14 * y4 + g1 * u,
                a20 * y0 + a21 * y1 + a22 * y2 + a23 * y3 + a24 * y4 + g2 * u,
                a30 * y0 + a31 * y1 + a32 * y2 + a33 * y3 + a34 * y4 + g3 * u,
                a40 * y0 + a41 * y1 + a42 * y2 + a43 * y3 + a44 * y4 + g4 * u,
            )
            if j == steps[h]:
                target = temps[i + j]
                if target is not None and weight[i + j] and not gated[i + j]:
                    errors[h].append(y0 - target)
                h += 1
                if h == len(steps):
                    break
    return errors


def prediction_cost(p: RoomParams, series: Series) -> tuple[float, list[float]]:
    """Mean of the rms forecast errors over the horizons, and each of them."""
    errors = prediction_errors(p, series)
    rms = [
        math.sqrt(sum(e * e for e in es) / len(es)) if es else math.inf for es in errors
    ]
    return sum(rms) / len(rms), rms


def nelder_mead(
    func: Callable[[Vector], float],
    start: Vector,
    step: float = 0.5,
    max_evaluations: int = 800,
    tolerance: float = 1e-6,
) -> tuple[Vector, float, int]:
    """Minimize func (adaptive Nelder-Mead, Gao & Han 2012)."""
    n = len(start)
    alpha, beta = 1.0, 1.0 + 2.0 / n
    gamma, delta = 0.75 - 1.0 / (2 * n), 1.0 - 1.0 / n
    simplex = [start[:]]
    for i in range(n):
        point = start[:]
        point[i] += step
        simplex.append(point)
    values = [func(p) for p in simplex]
    evaluations = n + 1
    while evaluations < max_evaluations:
        order = sorted(range(n + 1), key=lambda i: values[i])
        simplex = [simplex[i] for i in order]
        values = [values[i] for i in order]
        if abs(values[-1] - values[0]) <= tolerance * (abs(values[0]) + 1e-12):
            break
        centroid = [sum(p[j] for p in simplex[:-1]) / n for j in range(n)]
        worst = simplex[-1]

        def toward(t: float, w: Vector = worst, c: Vector = centroid) -> Vector:
            return [c[j] + t * (w[j] - c[j]) for j in range(n)]

        reflected = toward(-alpha)
        fr = func(reflected)
        evaluations += 1
        if fr < values[0]:
            expanded = toward(-alpha * beta)
            fe = func(expanded)
            evaluations += 1
            simplex[-1], values[-1] = (expanded, fe) if fe < fr else (reflected, fr)
            continue
        if fr < values[-2]:
            simplex[-1], values[-1] = reflected, fr
            continue
        outside = fr < values[-1]
        contracted = toward(-gamma if outside else gamma)
        fc = func(contracted)
        evaluations += 1
        if fc < (fr if outside else values[-1]):
            simplex[-1], values[-1] = contracted, fc
            continue
        best = simplex[0]
        for i in range(1, n + 1):
            simplex[i] = [best[j] + delta * (simplex[i][j] - best[j]) for j in range(n)]
            values[i] = func(simplex[i])
            evaluations += 1
    i = min(range(n + 1), key=lambda i: values[i])
    return simplex[i], values[i], evaluations


def initial_guesses(series: Series) -> list[RoomParams]:
    """Starting points scaled to the typical AC heat of this room.

    The ratios come from fits on a real room (about 1.6 kW typical heat).
    """
    running = sorted(abs(p) for p in series.power if abs(p) > 1)
    typical = running[len(running) // 2] if running else 1000.0
    base = RoomParams(
        air_capacity=typical / 17,
        mass_capacity=typical * 0.8,
        wall_capacity=typical * 2.5,
        coupling=typical / 1.8,
        wall_coupling=typical / 2.5,
        heat_delay=6.0,
        gain_noise=typical / 50,
    )
    return [
        base,
        replace(base, air_capacity=base.air_capacity * 2, coupling=base.coupling / 2),
        replace(base, wall_capacity=base.wall_capacity * 3, heat_delay=3.0),
    ]


def fit(
    series: Series,
    start: RoomParams | None = None,
    max_evaluations: int = 900,
    restarts: bool = True,
    share: float | None = None,
) -> FitResult | None:
    """Fit the parameters for the best 15-60 min forecasts (Nelder-Mead).

    One-step prediction errors would reward a filter that chases every
    wiggle with the gain; forecasts over the horizons that matter keep the
    physical parameters honest.
    """
    if len(series) < (BURN_IN_HOURS + 6) / series.dt:
        return None

    if share is None:
        share = start.gain_share_air if start else 1.0

    def params_of(v: Vector) -> RoomParams:
        return replace(_from_vector(v), gain_share_air=share)

    def cost(v: Vector) -> float:
        value, _ = prediction_cost(params_of(v), series)
        return value if math.isfinite(value) else 1e9

    starts = ([start] if start else []) + (
        initial_guesses(series) if restarts or start is None else []
    )
    best: tuple[Vector, float] | None = None
    evaluations = 0
    budget = max_evaluations // (len(starts) + 1)
    for guess in starts:
        v, value, used = nelder_mead(cost, _to_vector(guess), max_evaluations=budget)
        evaluations += used
        if best is None or value < best[1]:
            best = (v, value)
    assert best is not None
    v, value, used = nelder_mead(cost, best[0], step=0.1, max_evaluations=budget)
    evaluations += used
    params = params_of(v)
    value, rms = prediction_cost(params, series)
    return FitResult(
        params=params,
        cost=value,
        forecast_errors=rms,
        samples=len(series),
        evaluations=evaluations,
    )
