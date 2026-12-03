"""A simulated room with an AC cycling on a thermostat, for the tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import random


@dataclass
class SimRoom:
    """Air, surfaces and walls with a delayed AC heat and a varying loss.

    The loss acts on the air (like the model). Integrated with small Euler
    steps, independently of the model's exact discretization. The AC heats
    with `ac_power` W when the air drops below `low` and stops above `high`;
    with `setback`, the band drops by that much from 22:00 to 06:00, so
    every morning starts with a long run (that's what shows the walls).
    """

    air_capacity: float = 100.0
    mass_capacity: float = 1300.0
    wall_capacity: float = 4000.0
    coupling: float = 900.0
    wall_coupling: float = 650.0
    heat_delay_min: float = 6.0
    ac_power: float = 2400.0
    low: float = 20.0
    high: float = 22.5
    seed: int = 1
    setback: float = 0.0
    # Share of the heat loss acting on the air; the rest acts on the surfaces.
    gain_share_air: float = 1.0
    air: float = 20.5
    mass: float = 20.5
    wall: float = 20.5
    delivered: float = 0.0
    on: bool = False
    t: float = 0.0  # s
    _rng: random.Random = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Seed the sensor noise."""
        self._rng = random.Random(self.seed)

    def gain(self, t: float) -> float:
        """Net heat flow into the room (W): a loss that varies over the day."""
        return -600.0 + 150.0 * math.sin(2 * math.pi * t / 86400)

    @property
    def power(self) -> float:
        """AC heat output right now (W)."""
        return self.ac_power if self.on else 0.0

    def measured(self) -> float:
        """Room sensor: noise and 0.1 °C resolution."""
        return round((self.air + self._rng.gauss(0, 0.02)) * 10) / 10

    def advance(self, seconds: float, substep: float = 5.0) -> None:
        """Run the room for some seconds (thermostat checked every substep)."""
        steps = max(1, round(seconds / substep))
        h = seconds / steps / 3600
        for _ in range(steps):
            hour = (self.t / 3600) % 24
            drop = self.setback if hour >= 22 or hour < 6 else 0.0
            if self.air < self.low - drop:
                self.on = True
            elif self.air > self.high - drop:
                self.on = False
            to_air = self.coupling * (self.mass - self.air)
            to_wall = self.wall_coupling * (self.mass - self.wall)
            loss = self.gain(self.t)
            share = self.gain_share_air
            air = self.air + h * (self.delivered + to_air + share * loss) / (
                self.air_capacity
            )
            mass = (
                self.mass
                + h * (-to_air - to_wall + (1 - share) * loss) / self.mass_capacity
            )
            wall = self.wall + h * to_wall / self.wall_capacity
            self.delivered += (
                h * (self.power - self.delivered) / (self.heat_delay_min / 60)
            )
            self.air, self.mass, self.wall = air, mass, wall
            self.t += seconds / steps
