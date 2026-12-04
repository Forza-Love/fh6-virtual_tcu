"""Locks that can outlive their cause, and what happens when they do.

Two of them can freeze the box at the top of a gear:

* a pending upshift whose acknowledgement never arrives keeps extending its
  deadline (the shift indicator sticks), and every new attempt is refused while
  it is pending;
* a capped gear (an unacknowledged shift is treated as "no such gear") retries
  with exponential backoff, up to 8 s.

Both are correct as one-shot protections and both are wrong on the fuel cut,
where the car simply cannot accelerate any more. These tests pin the recovery.
"""

from tests.conftest import feed, make_telemetry

MAX_RPM = 8000.0
RATIOS = {1: 120.0, 2: 80.0, 3: 58.0, 4: 44.0, 5: 35.0, 6: 29.0}
SPEED_KMH = (0.95 * MAX_RPM) / RATIOS[4]  # pinned in 4th, foot down


def _frame(is_shifting: bool = False):
    return make_telemetry(
        gear=4,
        speed_ms=SPEED_KMH / 3.6,
        vel_z=SPEED_KMH / 3.6,
        current_rpm=0.95 * MAX_RPM,
        engine_max_rpm=MAX_RPM,
        accel_raw=255,
        brake_raw=0,
        torque_nm=320.0,
        power_w=120000.0,
        is_shifting=is_shifting,
    )


def _attempt_times(out) -> list[float]:
    return [when for kind, when in out.shifts if kind == "UP"]


def test_upshift_attempts_are_renewed_on_the_limiter(make_logic, out, clock):
    """The game ignores every upshift: the TCU must keep probing, not go quiet."""
    tcu = make_logic("OFFROAD")
    td = _frame()

    feed(tcu, out, clock, td, frames=int(10.0 / 0.016))

    attempts = _attempt_times(out)
    assert len(attempts) >= 8, f"only {len(attempts)} probes in 10 s: {attempts}"
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    # Exponential backoff reaches 8 s, which reads as "it stopped upshifting".
    assert max(gaps) <= 1.5, f"went quiet for {max(gaps):.2f}s while on the limiter"
