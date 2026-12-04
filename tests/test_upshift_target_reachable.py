"""An upshift target the engine can never reach must not trap the car.

Forza's reported ``engine_max_rpm`` is a nominal ceiling; the real fuel cut sits
well below it (this user's car: ~92% nominal). If the configured WOT upshift
point is above that — Offroad was raised to 93% — the car sits on the limiter in
the top usable gear forever, because the rule that resolves it (a gear that can
no longer reach its target) was gated on the power curve having been learned.
Right after "relearn", the curve is empty, so nothing rescued it.
"""

from tests.conftest import CAR_KEY, feed, make_telemetry

MAX_RPM = 8000.0
RATIOS = {1: 120.0, 2: 80.0, 3: 58.0, 4: 44.0, 5: 35.0, 6: 29.0}
# The fuel cut this car actually has, as a fraction of the nominal ceiling.
REAL_LIMITER_PCT = 0.92


def _pinned_at_the_limiter(gear: int = 4):
    rpm = REAL_LIMITER_PCT * MAX_RPM
    speed = rpm / RATIOS[gear]
    return make_telemetry(
        gear=gear,
        speed_ms=speed / 3.6,
        vel_z=speed / 3.6,
        current_rpm=rpm,
        engine_max_rpm=MAX_RPM,
        accel_raw=255,
        brake_raw=0,
        torque_nm=320.0,
        power_w=120000.0,
    )


def test_offroad_upshifts_off_the_limiter_without_a_power_curve(make_logic, out, clock):
    """No power curve, no learned limiter: the plateau alone must free the gear."""
    tcu = make_logic("OFFROAD")
    td = _pinned_at_the_limiter()

    feed(tcu, out, clock, td, frames=400)  # ~6.4 s pinned at the limiter

    assert [k for k, _ in out.shifts if k == "UP"], (
        f"the car sat on the limiter in 4th: state={tcu._tcu_state}, shifts={out.shifts}"
    )


def test_race_upshifts_off_the_limiter_without_a_power_curve(make_logic, out, clock):
    tcu = make_logic("RACE")
    td = _pinned_at_the_limiter()

    feed(tcu, out, clock, td, frames=400)

    assert [k for k, _ in out.shifts if k == "UP"], (
        f"the car sat on the limiter in 4th: state={tcu._tcu_state}, shifts={out.shifts}"
    )


def _bouncing_on_the_limiter(gear: int = 4):
    """Real fuel cut: a sawtooth around 90.5-92.5% with the car creeping."""
    return gear


def test_offroad_escapes_a_limiter_sawtooth(make_logic, out, clock):
    """The cut is a sawtooth, not a flat line: both plateau detectors reject it.

    This is the reported case: 4th, foot down, tach on the limiter, no upshift.
    """
    tcu = make_logic("OFFROAD")
    dt = 0.016
    speed = (0.92 * MAX_RPM) / RATIOS[4]
    for i in range(int(7.0 / dt)):
        # 8 Hz fuel-cut bounce, +/-1% of nominal, car still creeping forward.
        phase = (i % 8) / 8.0
        rpm_pct = 0.905 + 0.020 * phase
        rpm = rpm_pct * MAX_RPM
        speed = rpm / RATIOS[4] + 0.4 * dt * 3.6 * (i * dt)  # slow creep
        td = make_telemetry(
            gear=4,
            speed_ms=(rpm / RATIOS[4]) / 3.6,
            vel_z=(rpm / RATIOS[4]) / 3.6,
            current_rpm=rpm,
            engine_max_rpm=MAX_RPM,
            accel_raw=255,
            brake_raw=0,
            torque_nm=320.0,
            power_w=120000.0,
        )
        clock.now += dt
        out.now = clock.now
        tcu.process(td)

    assert [k for k, _ in out.shifts if k == "UP"], (
        f"stuck on the limiter in 4th: state={tcu._tcu_state}/{tcu._tcu_state_sub}, "
        f"target={tcu._wot_upshift_fallback(td):.3f}"
    )
