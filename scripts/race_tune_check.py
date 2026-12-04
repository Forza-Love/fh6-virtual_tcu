"""Measure where each mode actually shifts, so the race tune is data-driven.

Runs a wide-open-throttle acceleration and a half-throttle acceleration on the
real learned profiles, then reports for every upshift:

    gear before -> gear after, RPM% at the command, RPM% just after it lands

Usage (repo root, no game needed):

    python scripts/race_tune_check.py
    python scripts/race_tune_check.py --key 3063_3_700_589809616 --thr 1.0 0.5
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hunting_repro import DEFAULT_PROFILES, DriveCycle, Sim, load_profile  # noqa: E402

CAR_KEYS = (
    "3852_3_700_655345620",
    "3063_3_700_589809616",
    "3852_2_600_655345620",
)


def run(key: str, mode: str, throttle: float, gears: int) -> tuple[list[str], float]:
    spec, data = load_profile(DEFAULT_PROFILES, key)
    sim = Sim(spec, mode, DriveCycle(throttle=throttle, duration=45.0))
    sim.load_learned(data)
    spec.ratios = dict(sim.tcu._calibrator.get_ratios(sim.td.car_key)) or spec.ratios

    rows: list[str] = []
    last_gear = sim.gear
    pending_rpm = None
    for _ in range(int(45.0 / 0.016)):
        t, _thr = sim.step()
        if sim.out.log:
            direction, _when, frm, to = sim.out.log[-1]
            sim.out.log.clear()
            if direction == "UP" and frm == last_gear:
                pending_rpm = (frm, to, sim.rpm / spec.max_rpm * 100.0, sim.speed_kmh)
        if sim.gear != last_gear and pending_rpm and sim.gear == pending_rpm[1]:
            frm, to, pct, spd = pending_rpm
            rows.append(
                f"{frm}->{to}  at {spd:5.1f} km/h  shift {pct:5.1f}%  "
                f"lands {sim.rpm / spec.max_rpm * 100:5.1f}%"
            )
            pending_rpm = None
        last_gear = sim.gear
        if sim.gear >= gears and sim.speed_kmh > 0:
            # keep going, but stop once settled in top gear at low rpm
            pass
    return rows, sim.speed_kmh


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default=None)
    ap.add_argument("--thr", nargs="+", type=float, default=[1.0, 0.6])
    ap.add_argument("--modes", nargs="+", default=["RACE", "COMFORT"])
    args = ap.parse_args()

    keys = (args.key,) if args.key else CAR_KEYS
    for key in keys:
        for mode in args.modes:
            for thr in args.thr:
                rows, top = run(key, mode, thr, 10)
                print(f"\n=== {key} | {mode} | throttle {thr:.0%} | top {top:.0f} km/h")
                if not rows:
                    print("    (no upshift in 45 s)")
                for r in rows:
                    print("   ", r)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
