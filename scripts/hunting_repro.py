"""Reproduce / verify the COMFORT gear-hunting bug without the game.

Closed-loop plant: synthetic Forza-style telemetry is fed into the real
``TCULogic`` and the shift commands it emits are applied to a simple
longitudinal vehicle model, so an up/down oscillation shows up as an actual
gear change instead of a constant frame.

Learned state (gear ratios, power-curve fit, rev limiter) can be loaded from an
installed ``tcu_profiles.json`` so the thresholds are the ones the car really
drives with.

Commands (run from the repo root, no game and no wheel needed):

    python scripts/hunting_repro.py bands            # predict + confirm bands
    python scripts/hunting_repro.py sweep            # brute-force speeds/modes
    python scripts/hunting_repro.py trace 55.4       # frame-by-frame trace

Why the bug happens
-------------------
In COMFORT two rules disagree by construction:

* ``CRUISE EFF`` upshifts whenever RPM is above 30% of the nominal redline and
  the speed is stable (fuel saving) - without checking the gear it lands in;
* ``GEAR MISMATCH`` downshifts whenever road speed is under the "minimum
  sensible speed" of the current gear, i.e. 25% of the nominal redline.

Any gear step above 1.20 creates a speed band where the gear COMFORT just
picked is declared too tall ~0.4 s later, so the box trades the same two gears
for as long as the driver holds that speed (every ~2 s, the 2500 ms cruise-eff
lock). Low-tier cars cruise exactly inside those bands (gear 5->6 at 55 km/h on
the reported 6-speed close-ratio box), which is why it only shows up there.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import MagicMock

sys.modules.setdefault("keyboard", MagicMock())
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import virtual_tcu.logic.tcu as tcu_module  # noqa: E402
from virtual_tcu.config.store import ConfigStore  # noqa: E402
from virtual_tcu.input.interface import OutputInterface  # noqa: E402
from virtual_tcu.logic.tcu import TCULogic  # noqa: E402
from virtual_tcu.storage.profiles import ProfileStore  # noqa: E402
from virtual_tcu.telemetry.logger import TelemetryLogger  # noqa: E402
from virtual_tcu.telemetry.model import Telemetry  # noqa: E402

DEFAULT_PROFILES = (
    r"C:/Users/QQQ/AppData/Local/Programs/VirtualTCU/resources/backend/tcu_profiles.json"
)

# Cruise-efficiency upshift gate and the mismatch floor, as implemented.
CRUISE_EFF_GATE = 0.30
MISMATCH_FLOOR = 0.25


# ── plant ────────────────────────────────────────────────────────────────────


@dataclass
class CarSpec:
    name: str
    max_rpm: float
    ratios: dict[int, float]  # rpm per km/h, as the calibrator learns them
    peak_torque_nm: float = 400.0
    torque_peak_pct: float = 0.75
    mass_kg: float = 1400.0
    cd_a: float = 0.75
    drivetrain: int = 2
    car_class: int = 3
    pi: int = 700

    @property
    def idle_rpm(self) -> float:
        return 800.0


@dataclass
class DriveCycle:
    name: str = "run"
    throttle: float | None = 0.35
    duration: float = 40.0
    targets: list[tuple[float, float]] = field(default_factory=list)
    grade_pct: float = 0.0
    speed_cap: float | None = None
    hold_speed: float | None = None  # steady-state cruise: speed never changes


class PlantOutput(OutputInterface):
    """Records commands; the plant applies each one after a shift delay."""

    def __init__(self, spec: CarSpec):
        self.spec = spec
        self.pending: list[tuple[float, int]] = []
        self.log: list[tuple[str, float, int, int]] = []  # dir, t, from, to
        self.now = 0.0
        self.gear = 1

    @property
    def key_up(self) -> str:
        return "e"

    @property
    def key_down(self) -> str:
        return "q"

    def is_self_press(self, key: str) -> bool:
        return False

    def shift_to(self, from_gear: int, target_gear: int):
        direction = "UP" if target_gear > from_gear else "DOWN"
        self.log.append((direction, self.now, from_gear, target_gear))
        self.pending.append((self.now + 0.12, target_gear))

    def shutdown(self):
        pass


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class SimResult:
    shifts: list[tuple[str, float, int]]
    reversals: int
    trace: list[tuple[float, float, int, float, float, str]]


class Sim:
    def __init__(self, spec: CarSpec, mode: str, cycle: DriveCycle):
        self.spec = spec
        self.cycle = cycle
        self.clock = Clock()
        self.out = PlantOutput(spec)
        tcu_module.time.time = self.clock

        tmp = Path(tempfile.mkdtemp())
        self.cfg = ConfigStore(path=str(tmp / "cfg.json"))
        self.tcu = TCULogic(
            self.out, ProfileStore(path=str(tmp / "prof.json")), self.cfg, TelemetryLogger()
        )
        self.tcu.set_mode(mode)

        self.speed_kmh = 0.0
        self.gear = 1
        self.rpm = spec.idle_rpm
        self.shifting_until = 0.0

        self.td = Telemetry()
        self.td.engine_max_rpm = spec.max_rpm
        self.td.idle_rpm = spec.idle_rpm
        self.td.car_ordinal = 4242
        self.td.car_class = spec.car_class
        self.td.pi = spec.pi
        self.td.drivetrain = spec.drivetrain
        self.td.num_cylinders = 4
        self.td.gear = 1
        self.td.accel_y = 0.0

        # Seed the gearing the calibrator would have learned, under the key the
        # telemetry really reports (the TCU rewrites profile_tune_id itself).
        ck = self.td.car_key
        self.tcu._current_car_key = ck
        self.tcu._calibrator.load(
            ck, {"ratios": dict(spec.ratios), "counts": {g: 400 for g in spec.ratios}}
        )

    def load_learned(self, data: dict):
        ck = self.td.car_key
        if "power_curve" in data:
            self.tcu._power_curve.load(ck, data["power_curve"])
        if "rev_limiter" in data:
            self.tcu._rev_limiter.load(ck, data["rev_limiter"])

    # -- physics ------------------------------------------------------------
    def torque_nm(self) -> float:
        p = self.rpm / self.spec.max_rpm
        span = (p - self.spec.torque_peak_pct) / 0.85
        return max(0.0, self.spec.peak_torque_nm * (1 - 0.85 * span * span))

    def throttle_for(self, t: float) -> float:
        c = self.cycle
        thr = c.throttle if c.throttle is not None and not c.targets else 0.35
        if c.targets:
            target = c.targets[0][1]
            for t0, v in c.targets:
                if t >= t0:
                    target = v
            thr = 0.35 + (target - self.speed_kmh) / 25.0
        if c.speed_cap is not None and self.speed_kmh >= c.speed_cap:
            thr = 0.0
        return max(0.0, min(1.0, thr))

    def step(self, dt: float = 0.016) -> tuple[float, float]:
        self.clock.now += dt
        t = self.clock.now - 1000.0
        self.out.now = self.clock.now

        still: list[tuple[float, int]] = []
        for when, target in self.out.pending:
            if self.clock.now >= when:
                if 1 <= target <= len(self.spec.ratios) and target != self.gear:
                    self.gear = target
                    self.shifting_until = self.clock.now + 0.10
            else:
                still.append((when, target))
        self.out.pending = still

        thr = self.throttle_for(t)
        ratio = self.spec.ratios.get(self.gear, self.spec.ratios[max(self.spec.ratios)])
        self.rpm = max(ratio * self.speed_kmh, self.spec.idle_rpm)
        rev_cut = self.rpm >= self.spec.max_rpm
        if rev_cut:
            self.rpm = self.spec.max_rpm

        trq = 0.0 if rev_cut else self.torque_nm() * thr
        # ratio is rpm/km/h, so the total reduction is ratio*2pi/60*3.6.
        force = trq * ratio * 0.377 * 0.9
        drag = 0.5 * 1.2 * self.spec.cd_a * (self.speed_kmh / 3.6) ** 2
        rolling = 0.015 * self.spec.mass_kg * 9.81
        grade = self.spec.mass_kg * 9.81 * (self.cycle.grade_pct / 100.0)
        accel = (force - drag - (rolling if self.speed_kmh > 1 else 0) - grade) / self.spec.mass_kg

        if self.cycle.hold_speed is not None:
            self.speed_kmh = self.cycle.hold_speed
        else:
            self.speed_kmh = max(0.0, self.speed_kmh + accel * 3.6 * dt)

        td = self.td
        td.gear = self.gear
        td.speed_ms = self.speed_kmh / 3.6
        td.vel_z = td.speed_ms
        td.current_rpm = self.rpm
        td.accel_raw = int(thr * 255)
        td.brake_raw = 0
        td.is_shifting = self.clock.now < self.shifting_until
        td.torque_nm = trq
        td.power_w = trq * self.rpm * 2 * 3.14159265 / 60
        td.accel_z = accel
        self.tcu.process(td)
        return t, thr

    def run(self) -> SimResult:
        trace = []
        for _ in range(int(self.cycle.duration / 0.016)):
            t, thr = self.step()
            trace.append(
                (t, self.speed_kmh, self.gear, self.rpm / self.spec.max_rpm, thr,
                 f"{self.tcu._tcu_state} / {self.tcu._tcu_state_sub}")
            )
        shifts = [(d, when - 1000.0, g) for d, when, _, g in self.out.log]
        reversals = sum(1 for a, b in zip(shifts, shifts[1:]) if a[0] != b[0])
        return SimResult(shifts, reversals, trace)


# ── profiles ─────────────────────────────────────────────────────────────────


def load_profile(path: str, key: str) -> tuple[CarSpec, dict]:
    data = json.load(open(path, encoding="utf-8"))["profiles"][key]
    sig = data["tune_signature"]
    spec = CarSpec(
        name=key,
        max_rpm=float(sig >> 16),
        ratios={int(g): float(r) for g, r in data["gear_ratios"].items()},
        drivetrain=(sig >> 3) & 3,
        car_class=int(key.split("_")[1]),
        pi=int(key.split("_")[2]),
    )
    return spec, data


def run_profile(spec: CarSpec, data: dict, mode: str, cycle: DriveCycle) -> SimResult:
    sim = Sim(spec, mode, cycle)
    sim.load_learned(data)
    return sim.run()


def hold(spec: CarSpec, data: dict, mode: str, speed: float, thr: float, dur: float) -> int:
    return run_profile(
        spec, data, mode, DriveCycle(throttle=thr, hold_speed=speed, duration=dur)
    ).reversals


# ── analysis ─────────────────────────────────────────────────────────────────


def predicted_bands(spec: CarSpec) -> list[tuple[int, int, float, float]]:
    """(from_gear, to_gear, v_lo, v_hi) where cruise-eff and mismatch collide."""
    bands = []
    for n in sorted(spec.ratios):
        if n < 4:
            continue
        lower = spec.ratios.get(n - 1)
        if not lower:
            continue
        v_lo = CRUISE_EFF_GATE * spec.max_rpm / lower
        upper = spec.ratios.get(n)
        if upper:
            v_hi = MISMATCH_FLOOR * spec.max_rpm / upper
        else:  # unlearned gear: the old build guessed (n-2)*20+15 km/h
            v_hi = (n - 2) * 20 + 15
        if v_lo < v_hi:
            bands.append((n - 1, n, v_lo, v_hi))
    return bands


def cmd_bands(args) -> int:
    keys = [args.key] if args.key else [
        k for k in json.load(open(args.profiles, encoding="utf-8"))["profiles"]
        if k.startswith(args.prefix)
    ]
    for key in sorted(keys):
        spec, data = load_profile(args.profiles, key)
        print(f"[{key}] gears={len(spec.ratios)} max_rpm={spec.max_rpm:.0f}")
        bands = predicted_bands(spec)
        if not bands:
            print("   no predicted band")
        for lo, hi, v_lo, v_hi in bands:
            mid = round((v_lo + v_hi) / 2, 1)
            rev = hold(spec, data, args.mode, mid, args.thr, args.dur)
            state = "HUNTING" if rev >= 2 else "stable"
            print(
                f"   {lo}->{hi}: band {v_lo:6.1f}..{v_hi:6.1f} km/h "
                f"(width {v_hi - v_lo:4.2f})  sim@{mid:5.1f} -> {state} ({rev} reversals)"
            )
    return 0


def cmd_sweep(args) -> int:
    spec, data = load_profile(args.profiles, args.key)
    print(f"car {spec.name}: {spec.max_rpm:.0f} rpm, gears {sorted(spec.ratios)}")
    total = 0
    for mode in args.modes.split(","):
        for thr in (0.30, 0.45, 0.60):
            hits = []
            v = args.vmin
            while v <= args.vmax:
                rev = hold(spec, data, mode, v, thr, args.dur)
                if rev >= 2:
                    hits.append(f"{v:.1f} km/h ({rev})")
                v += args.step
            total += len(hits)
            print(f"  {mode:8s} thr={thr:.2f}: {', '.join(hits) if hits else 'clean'}")
    print(f"\n{total} oscillating conditions")
    return 0


def cmd_trace(args) -> int:
    spec, data = load_profile(args.profiles, args.key)
    cycle = DriveCycle(
        throttle=args.thr, hold_speed=args.speed, duration=args.duration
    )
    sim = Sim(spec, args.mode, cycle)
    sim.load_learned(data)
    sim.speed_kmh = args.speed
    last = None
    for _ in range(int(cycle.duration / 0.016)):
        t, thr = sim.step()
        state = f"{sim.tcu._tcu_state} / {sim.tcu._tcu_state_sub}"
        if state != last or abs(t % 1.0) < 0.016:
            print(
                f"{t:6.2f}s {sim.speed_kmh:6.1f} km/h g{sim.gear} "
                f"{sim.rpm / spec.max_rpm * 100:5.1f}% thr{thr:.2f}  {state}"
            )
        last = state
    print("\nshifts:", [(d, round(tt, 2), g) for d, tt, g in
                        [(d, w - 1000.0, g) for d, w, _, g in sim.out.log]])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profiles", default=DEFAULT_PROFILES)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("bands", help="predict the unstable bands and confirm them")
    b.add_argument("--key")
    b.add_argument("--prefix", default="3852")
    b.add_argument("--mode", default="COMFORT")
    b.add_argument("--thr", type=float, default=0.35)
    b.add_argument("--dur", type=float, default=20.0)
    b.set_defaults(func=cmd_bands)

    s = sub.add_parser("sweep", help="brute-force a speed/mode matrix")
    s.add_argument("--key", default="3852_3_700_655345620")
    s.add_argument("--modes", default="COMFORT,RACE")
    s.add_argument("--vmin", type=float, default=25.0)
    s.add_argument("--vmax", type=float, default=130.0)
    s.add_argument("--step", type=float, default=1.5)
    s.add_argument("--dur", type=float, default=18.0)
    s.set_defaults(func=cmd_sweep)

    t = sub.add_parser("trace", help="frame-by-frame trace at one speed")
    t.add_argument("speed", type=float)
    t.add_argument("--key", default="3852_3_700_655345620")
    t.add_argument("--mode", default="COMFORT")
    t.add_argument("--thr", type=float, default=0.45)
    t.add_argument("--duration", type=float, default=12.0)
    t.set_defaults(func=cmd_trace)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
