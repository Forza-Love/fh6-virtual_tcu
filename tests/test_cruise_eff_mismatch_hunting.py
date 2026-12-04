"""Regression: Comfort must not trade the same two gears at a steady speed.

Reported symptom: on some cars (only the low-tier builds) the gearbox flips
between two gears every couple of seconds while cruising. Cause is two rules
that disagree by construction:

* ``CRUISE EFF`` upshifts whenever RPM is above 30% of the nominal redline and
  the speed is stable (fuel saving), without looking at the gear it lands in;
* ``GEAR MISMATCH`` downshifts whenever road speed is under the "minimum
  sensible speed" of the current gear, i.e. 25% of the nominal redline.

Any gear step above 1.20 therefore creates a band where the gear Comfort just
picked is declared too tall a fraction of a second later — 5th -> 6th at
55 km/h on a 6-speed close-ratio box (ratios 147.8 / 108.0 / 86.1 / 69.0 /
54.5 / 44.8, 9999 rpm nominal), which is exactly where a low-tier car cruises.

The fix keeps one floor for both rules: a voluntary upshift has to leave
``CRUISE_EFF_MIN_RPM_PCT`` of headroom above the mismatch floor, and gears with
no learned ratio fall back to the measured RPM instead of a made-up km/h table.
"""

from __future__ import annotations

from tests.conftest import make_telemetry

_MAX_RPM = 9999.0
# Learned ratios of the car that reproduces the oscillation (rpm per km/h).
_RATIOS = {1: 147.8, 2: 108.0, 3: 86.1, 4: 69.0, 5: 54.5, 6: 44.8}


def _seed(tcu, td, ratios):
    """Load learned gearing under the key the telemetry actually reports.

    ``_sync_profile_tune_id`` rewrites ``profile_tune_id`` from the engine
    signature on the first frame, so seeding under the fixture's default key
    would be discarded as a car change.
    """
    tcu._current_car_key = td.car_key
    tcu._calibrator.load(
        td.car_key, {"ratios": dict(ratios), "counts": {g: 200 for g in ratios}}
    )
    return tcu


def _steady(gear: int, speed_kmh: float, throttle: float) -> object:
    ratio = _RATIOS[gear]
    return make_telemetry(
        gear=gear,
        current_rpm=ratio * speed_kmh,
        engine_max_rpm=_MAX_RPM,
        speed_ms=speed_kmh / 3.6,
        vel_z=speed_kmh / 3.6,
        accel_raw=int(throttle * 255),
        brake_raw=0,
        torque_nm=200.0,
        power_w=60_000.0,
    )


def _run(tcu, out, clock, td, frames=900):
    """Feed *td* and collect the TCU state of every frame."""
    states = []
    for _ in range(frames):
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)
        states.append(tcu._tcu_state)
    return states


def _ups(out):
    return [k for k, _ in out.shifts if k == "UP"]


def _downs(out):
    return [k for k, _ in out.shifts if k.startswith("DOWN")]


def test_cruise_eff_does_not_upshift_into_the_mismatch_band(make_logic, out, clock):
    """55 km/h in 5th: 6th would sit at 24.6% -> below the usable floor."""
    td = _steady(gear=5, speed_kmh=55.4, throttle=0.45)
    tcu = _seed(make_logic("COMFORT", seed_ratios=False), td, _RATIOS)

    assert tcu._upshift_keeps_gear_usable(td) is False
    assert tcu._gear_too_tall(td, 6) is True

    states = _run(tcu, out, clock, td)  # ~14 s, longer than the 2.5 s cruise lock

    assert _ups(out) == [], f"cruise-efficiency upshifted into a dead band: {out.shifts}"
    assert _downs(out) == []
    assert "CRUISE EFF" not in states
    # The veto now lives in _shift_up, so the HUD reports the hold instead of
    # silently continuing to cruise.
    assert states[-1] in ("CRUISING", "GEAR HOLD")


def test_cruise_eff_still_upshifts_when_the_gear_is_usable(make_logic, out, clock):
    """70 km/h in 5th: 6th lands at 31% -> the fuel-saving upshift stays."""
    td = _steady(gear=5, speed_kmh=70.0, throttle=0.45)
    tcu = _seed(make_logic("COMFORT", seed_ratios=False), td, _RATIOS)

    assert tcu._upshift_keeps_gear_usable(td) is True

    states = _run(tcu, out, clock, td, frames=200)

    assert _ups(out), "expected a cruise-efficiency upshift"
    assert "CRUISE EFF" in states


def test_mismatch_uses_measured_rpm_when_the_ratio_is_not_learned(make_logic, out, clock):
    """An unlearned 6th used to be declared too tall below 95 km/h."""
    partial = {1: 147.8, 2: 108.0, 3: 86.1}

    # 6th at 80 km/h with 3300 rpm measured: 33% of redline, perfectly usable.
    td_ok = make_telemetry(
        gear=6,
        current_rpm=0.33 * _MAX_RPM,
        engine_max_rpm=_MAX_RPM,
        speed_ms=80.0 / 3.6,
        vel_z=80.0 / 3.6,
        accel_raw=int(0.30 * 255),
    )
    tcu = _seed(make_logic("COMFORT", seed_ratios=False), td_ok, partial)
    assert tcu._min_sensible_speed_for(td_ok, 6) is None
    assert tcu._gear_too_tall(td_ok, 6) is False

    _run(tcu, out, clock, td_ok, frames=200)
    assert _downs(out) == [], "unknown gearing must not guess a speed threshold"

    # Same gear, 1900 rpm measured (19%): the engine really is bogging.
    td_bog = make_telemetry(
        gear=6,
        current_rpm=0.19 * _MAX_RPM,
        engine_max_rpm=_MAX_RPM,
        speed_ms=42.0 / 3.6,
        vel_z=42.0 / 3.6,
        accel_raw=int(0.30 * 255),
    )
    assert tcu._gear_too_tall(td_bog, 6) is True
    out.shifts.clear()
    _run(tcu, out, clock, td_bog, frames=400)
    assert _downs(out), "a genuinely too-tall gear must still be recovered"


def test_no_two_gear_oscillation_across_the_whole_cruise_band(make_logic, out, clock):
    """Sweep the cruise speeds of the reported car; no up/down reversal allowed."""
    bad = []
    for speed in (33.0, 35.5, 44.7, 50.0, 55.4, 55.7, 60.0, 70.0):
        for gear, ratio in _RATIOS.items():
            if gear < 3:
                continue
            rpm = ratio * speed
            if not 0.20 * _MAX_RPM <= rpm <= 0.95 * _MAX_RPM:
                continue
            out.shifts.clear()
            td = _steady(gear=gear, speed_kmh=speed, throttle=0.45)
            tcu = _seed(make_logic("COMFORT", seed_ratios=False), td, _RATIOS)
            _run(tcu, out, clock, td)
            directions = [k for k, _ in out.shifts]
            reversals = sum(1 for a, b in zip(directions, directions[1:]) if a != b)
            if reversals:
                bad.append((speed, gear, out.shifts))
    assert not bad, f"steady-speed hunting: {bad}"
