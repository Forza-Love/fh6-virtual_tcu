"""Race-mode tuning: a racing TCU never asks for a gear it does not use.

Race is the only mode the driver cares about here, so these pin the two
properties that make it a *race* tune rather than a comfort tune with a louder
name:

* no fuel-saving upshift exists in it at all (``CRUISE EFF`` is Comfort-only);
* the shift point stays inside the power band at part throttle too, so a
  corner exit at 60% pedal is still pulling rather than short-shifting;
* a tall gear under that same 60% pedal is recovered instead of being lugged,
  which used to require 68% throttle.
"""

from tests.conftest import CAR_KEY, feed, make_telemetry

# Seeded by the make_logic fixture (ratio = rpm per km/h).
RATIOS = {1: 120.0, 2: 80.0, 3: 58.0, 4: 44.0, 5: 35.0, 6: 29.0}


def _states(tcu, out, clock, td, frames=600):
    seen = []
    for _ in range(frames):
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)
        seen.append(tcu._tcu_state)
    return seen


def test_race_has_no_fuel_saving_upshift(make_logic, out, clock):
    """45% pedal at a steady 70 km/h in 4th: nothing to fix, nothing to do."""
    tcu = make_logic("RACE")
    td = make_telemetry(
        gear=4,
        speed_ms=70 / 3.6,
        current_rpm=RATIOS[4] * 70,
        engine_max_rpm=8000.0,
        accel_raw=int(0.45 * 255),
    )
    states = _states(tcu, out, clock, td, frames=900)

    assert "CRUISE EFF" not in states
    assert [k for k, _ in out.shifts if k == "UP"] == [], (
        f"race upshifted at 45% pedal: {out.shifts}"
    )


def test_race_upshift_point_stays_in_the_power_band(make_logic):
    tcu = make_logic("RACE")
    td = make_telemetry(gear=4, speed_ms=110 / 3.6, current_rpm=RATIOS[4] * 110)

    assert tcu._effective_upshift_pct(td, 0.03) >= 0.80
    assert tcu._effective_upshift_pct(td, 0.0) >= 0.80


def test_race_recovers_a_tall_gear_at_corner_exit_throttle(make_logic, out, clock):
    """5th at 130 km/h / 57% of redline on 60% pedal is not a racing gear."""
    tcu = make_logic("RACE")
    td = make_telemetry(
        gear=5,
        speed_ms=130 / 3.6,
        current_rpm=RATIOS[5] * 130,
        engine_max_rpm=8000.0,
        accel_raw=int(0.60 * 255),
    )
    _states(tcu, out, clock, td, frames=20)

    assert [k for k, _ in out.shifts if k.startswith("DOWN")], (
        f"60% pedal left the car in 5th at 57% redline: {out.shifts}"
    )


def test_race_holds_a_tall_gear_below_the_request_gate(make_logic, out, clock):
    """Feathering at 40% is a lift, not a power request: stay put."""
    tcu = make_logic("RACE")
    td = make_telemetry(
        gear=5,
        speed_ms=130 / 3.6,
        current_rpm=RATIOS[5] * 130,
        engine_max_rpm=8000.0,
        accel_raw=int(0.40 * 255),
    )
    _states(tcu, out, clock, td, frames=20)

    assert out.shifts == [], f"a 40% pedal requested a gear change: {out.shifts}"


def test_race_coast_downshift_keeps_revs_up(make_logic, out, clock):
    """Off the pedals at 33% redline in 5th: drop a gear before getting back on."""
    tcu = make_logic("RACE")
    td = make_telemetry(
        gear=5,
        speed_ms=78 / 3.6,
        current_rpm=RATIOS[5] * 78,  # 35 * 78 = 2730 -> 34% of 8000
        engine_max_rpm=8000.0,
        accel_raw=0,
    )
    _states(tcu, out, clock, td, frames=30)

    assert [k for k, _ in out.shifts if k.startswith("DOWN")], out.shifts
