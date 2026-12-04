"""A spinning launch: 1->2 lands far below the band and must not be undone.

Reported path (and the only one that still hunts): full-throttle standing start
on a loose surface. 1st spins, the traction upshift takes 2nd, the tyre hooks up
and engine speed falls to ~30% of the ceiling. ``TORQUE DOWN`` then judges that
as "too tall" and drops back to 1st — where it spins again. The second upshift
lands at a normal RPM, which is why the loop only happens from a standstill.

The traction hold already covers the "below the band" case, but its floor was
42%: a launch landing at 30% walked straight through it. A gear chosen to stop
the tyre spinning only has to be dropped when the engine is genuinely bogging.
"""

from tests.conftest import CAR_KEY, feed, make_telemetry

MAX_RPM = 8000.0
# Close to the real learned set for the reported car (2nd is long: a launch
# upshift out of 1st lands around a third of the ceiling).
RATIOS = {1: 113.0, 2: 60.0, 3: 41.0, 4: 30.0, 5: 24.0}
LAUNCH_KMH = 55.0


def _frame(gear: int, rpm_pct: float, slip: float, speed: float = LAUNCH_KMH):
    return make_telemetry(
        gear=gear,
        speed_ms=speed / 3.6,
        vel_z=speed / 3.6,
        current_rpm=rpm_pct * MAX_RPM,
        engine_max_rpm=MAX_RPM,
        accel_raw=255,
        brake_raw=0,
        torque_nm=340.0,
        power_w=130000.0,
        slip_fl=slip,
        slip_fr=slip,
        slip_rl=slip,
        slip_rr=slip,
    )


def _seed(tcu, td, ratios=RATIOS):
    tcu._current_car_key = td.car_key
    tcu._calibrator.load(
        td.car_key, {"ratios": dict(ratios), "counts": {g: 200 for g in ratios}}
    )


def test_spinning_launch_upshift_is_not_pulled_back(make_logic, out, clock):
    """1st at 75% with slip 1.4 -> 2nd at 41% must stay in 2nd."""
    # The tach is deep past the shift point only because the tyre is spinning:
    # that same road speed in 2nd is worth ~41% of the ceiling.
    spinning = _frame(1, 0.95, 1.4)
    tcu = make_logic("OFFROAD", seed_ratios=False)
    _seed(tcu, spinning)

    feed(tcu, out, clock, spinning, frames=12)
    ups = [k for k, _ in out.shifts if k == "UP"]
    assert ups, f"no launch upshift requested: state={tcu._tcu_state}"
    out.shifts.clear()

    # The tyre hooks up: same road speed, real 2nd-gear RPM, no slip.
    hooked = _frame(2, RATIOS[2] * LAUNCH_KMH / MAX_RPM, 0.0)
    feed(tcu, out, clock, hooked, frames=120)  # ~1.9 s, past the downshift lock

    downs = [k for k, _ in out.shifts if k.startswith("DOWN")]
    assert downs == [], f"2nd was dropped right after the launch upshift: {out.shifts}"


def test_a_real_bog_still_recovers_after_a_launch_upshift(make_logic, out, clock):
    """20% of redline is genuine bogging, not a traction landing: drop it."""
    spinning = _frame(1, 0.95, 1.4)
    tcu = make_logic("OFFROAD", seed_ratios=False)
    _seed(tcu, spinning)

    feed(tcu, out, clock, spinning, frames=12)
    out.shifts.clear()

    bogging = _frame(2, 0.20, 0.0)
    feed(tcu, out, clock, bogging, frames=120)

    assert [k for k, _ in out.shifts if k.startswith("DOWN")], (
        f"a 20% bog in 2nd must still be recovered: {out.shifts}"
    )
