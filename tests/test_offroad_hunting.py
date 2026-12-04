"""Rally (OFFROAD) hunting: traction upshift vs torque downshift.

On a loose surface the two rules chase each other:

* wheelspin in 2nd (slip > 1.2, 75% of redline) triggers the traction upshift
  ``WHEELSPIN / lose grip``;
* one gear up the tyres hook up, engine speed falls to ~52% of redline, and
  ``TORQUE DOWN / climbing`` pulls the gear straight back;
* the lower gear spins the tyre again ...

Each half takes about 1.3 s (the upshift arms a 1.2 s downshift lock), which is
exactly the "offroad keeps shifting back and forth" report.

The rule that stops it: a gear decision must not be made from RPM while the
tyre is spinning, because RPM no longer describes road speed. Race already has
that guard on its power-down path; Offroad had it on none of its three.
"""

import pytest

from tests.conftest import feed, make_telemetry

MAX_RPM = 8000.0
RATIOS = {1: 120.0, 2: 80.0, 3: 58.0, 4: 44.0, 5: 35.0, 6: 29.0}
SPEED_KMH = 72.0  # 3rd = 52% of redline, 2nd lands at 72%


def _frame(tcu, gear, rpm_pct, slip, throttle=0.80):
    """One telemetry frame with the given gear, engine speed and tyre slip."""
    return make_telemetry(
        gear=gear,
        speed_ms=SPEED_KMH / 3.6,
        current_rpm=rpm_pct * MAX_RPM,
        engine_max_rpm=MAX_RPM,
        accel_raw=int(throttle * 255),
        torque_nm=300.0,
        power_w=90000.0,
        slip_fl=slip,
        slip_fr=slip,
        slip_rl=slip,
        slip_rr=slip,
    )


def _rally_run(tcu, out, clock, seconds=6.0):
    """Mini plant: the car pulls away from 72 km/h on a loose surface.

    2nd spins the tyre (slip 1.4, 75% of redline). The traction upshift takes
    3rd, where the tyre hooks up and engine speed falls into the fifties. Road
    speed keeps rising, as it does on a real corner exit; the old rules traded
    2nd and 3rd for as long as this went on.
    """
    dt = 0.016
    gear = 2
    slip = 1.4
    speed = SPEED_KMH
    states = []
    for _ in range(int(seconds / dt)):
        if gear == 2:
            slip = min(1.6, slip + 0.05)
            accel = 0.60  # traction-limited: most of the torque becomes slip
        else:
            slip = max(0.0, slip - 0.10)
            accel = 0.35

        rpm_pct = RATIOS[gear] * speed * (1.0 + slip) / MAX_RPM
        # short gear, spinning: the engine is near the limiter however slowly
        # the car is actually moving
        before = len(out.shifts)
        clock.now += dt
        out.now = clock.now
        tcu.process(_frame(tcu, gear, rpm_pct, slip))
        states.append(tcu._tcu_state)

        for kind, _when in out.shifts[before:]:
            gear = max(1, min(6, gear + (1 if kind == "UP" else -1)))
        speed += accel * 3.6 * dt

    return _hunts(out.shifts), states


def _hunts(shifts, window_s=2.5):
    """Direction changes closer together than a driver would call deliberate."""
    return sum(
        1
        for a, b in zip(shifts, shifts[1:])
        if a[0] != b[0] and (b[1] - a[1]) < window_s
    )


def test_offroad_does_not_chase_itself_on_a_spinning_tyre(make_logic, out, clock):
    tcu = make_logic("OFFROAD")
    hunts, states = _rally_run(tcu, out, clock)

    # One upshift to break the spin is fine; a second direction inside a couple
    # of seconds is the loop the driver reports.
    assert hunts == 0, f"OFFROAD hunted {hunts}x in 6 s: {out.shifts}"
    assert [k for k, _ in out.shifts if k == "UP"] == ["UP"], out.shifts


def test_offroad_holds_gear_while_the_tyre_spins(make_logic, out, clock):
    """52% of redline on a spinning tyre is not evidence of a tall gear."""
    tcu = make_logic("OFFROAD")
    td = _frame(tcu, 3, 0.52, 1.4)
    feed(tcu, out, clock, td, frames=80)  # 1.3 s, past any shift lock

    assert [k for k, _ in out.shifts if k.startswith("DOWN")] == [], out.shifts


def test_offroad_still_recovers_a_genuinely_tall_gear(make_logic, out, clock):
    """With grip restored the same RPM must still request a downshift."""
    tcu = make_logic("OFFROAD")
    td = _frame(tcu, 3, 0.52, 0.10)
    feed(tcu, out, clock, td, frames=80)

    assert [k for k, _ in out.shifts if k.startswith("DOWN")], (
        f"a real tall gear on grippy ground must be recovered: {out.shifts}"
    )


@pytest.mark.parametrize("mode", ["OFFROAD", "RACE"])
def test_traction_upshift_is_not_immediately_undone(make_logic, out, clock, mode):
    """After the traction upshift the new gear must get a chance to pull."""
    tcu = make_logic(mode)
    spinning = _frame(tcu, 2, 0.78, 1.4)
    feed(tcu, out, clock, spinning, frames=10)
    ups = [k for k, _ in out.shifts if k == "UP"]
    if not ups:
        pytest.skip(f"{mode} did not request a traction upshift in this frame set")

    out.shifts.clear()
    hooked = _frame(tcu, 3, 0.52, 0.10)
    feed(tcu, out, clock, hooked, frames=60)  # ~1 s

    assert out.shifts == [], f"{mode} undid its own traction upshift: {out.shifts}"
