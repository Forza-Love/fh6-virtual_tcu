"""AirtimeDetector unit tests.

These lock in the accel_y-based detection: free-fall reads sustained
NEGATIVE accel_y (~-12.5), grounded ~0, landing spikes strongly positive.
A regression to the old "all four wheels slip > 1.2" gate — which never
engaged on real logs — must fail here. See memory fh6-accel-y-airborne-signal.
"""

from tests.conftest import make_telemetry
from virtual_tcu.detectors.airtime import AirState, AirtimeDetector


def _run(det: AirtimeDetector, td, frames, now_start=0.0, dt=0.016):
    states = []
    now = now_start
    for _ in range(frames):
        now += dt
        states.append(det.update(td, now))
    return states, now


def test_freefall_engages_airborne():
    det = AirtimeDetector()
    air = make_telemetry(speed_ms=140 / 3.6, accel_y=-12.5, vel_y=-5.0)
    states, _ = _run(det, air, 5)
    assert det.is_airborne
    # exactly one rising edge
    assert sum(s.airborne_started for s in states) == 1


def test_grounded_stays_grounded():
    det = AirtimeDetector()
    ground = make_telemetry(speed_ms=140 / 3.6, accel_y=0.0)
    _run(det, ground, 10)
    assert not det.is_airborne


def test_slip_is_ignored():
    """High wheel slip with grounded accel_y must NOT read as airborne —
    this is the exact false assumption that broke the old detector."""
    det = AirtimeDetector()
    spinning = make_telemetry(
        speed_ms=80 / 3.6, accel_y=0.5, slip_fl=3, slip_fr=3, slip_rl=3, slip_rr=3
    )
    _run(det, spinning, 10)
    assert not det.is_airborne


def test_landing_edge_and_window():
    det = AirtimeDetector()
    air = make_telemetry(speed_ms=140 / 3.6, accel_y=-12.5)
    _, now = _run(det, air, 20)  # ~0.3 s of flight: a real jump, not a hop
    assert det.is_airborne

    # landing impact: strongly positive accel_y
    impact = make_telemetry(speed_ms=140 / 3.6, accel_y=120.0)
    states, now = _run(det, impact, 3, now_start=now)
    assert not det.is_airborne
    assert sum(s.just_landed for s in states) == 1
    assert det.landing_until > now  # recovery window still open


def test_settled_ground_after_landing():
    det = AirtimeDetector()
    air = make_telemetry(speed_ms=140 / 3.6, accel_y=-12.5)
    _, now = _run(det, air, 20)
    ground = make_telemetry(speed_ms=140 / 3.6, accel_y=0.0)
    states, _ = _run(det, ground, 3, now_start=now)
    assert not det.is_airborne
    assert sum(s.just_landed for s in states) == 1


def test_single_freefall_frame_does_not_engage():
    """One stray free-fall frame (sensor blip / crest) must not trip it."""
    det = AirtimeDetector()
    ground = make_telemetry(speed_ms=140 / 3.6, accel_y=0.0)
    blip = make_telemetry(speed_ms=140 / 3.6, accel_y=-12.0)
    det.update(ground, 0.016)
    det.update(blip, 0.032)  # single airborne-looking frame
    det.update(ground, 0.048)
    assert not det.is_airborne


def test_short_crest_exposes_unweighted_hold_without_airborne_state():
    det = AirtimeDetector()
    crest = make_telemetry(speed_ms=180 / 3.6, accel_y=-3.5)
    det.update(crest, 0.016)

    assert det.is_unweighted
    assert not det.is_airborne

    settled = make_telemetry(speed_ms=180 / 3.6, accel_y=0.0)
    det.update(settled, 0.20)
    assert det.is_unweighted
    det.update(settled, 0.30)
    assert not det.is_unweighted


def test_sustained_unweighted_grade_releases_after_bound():
    """A downhill grade that keeps accel_y below UNWEIGHTED_G for seconds is
    not a crest — the hold must release so descent recovery can act."""
    det = AirtimeDetector()
    grade = make_telemetry(speed_ms=180 / 3.6, accel_y=-3.5)
    now = 0.0
    for _ in range(30):  # 0.48 s — within the continuous bound
        now += 0.016
        det.update(grade, now)
    assert det.is_unweighted
    for _ in range(60):  # past UNWEIGHTED_MAX_CONTINUOUS_S total
        now += 0.016
        det.update(grade, now)
    assert not det.is_unweighted
    assert not det.is_airborne

    # After the raw signal clears, a fresh crest re-arms the hold.
    settled = make_telemetry(speed_ms=180 / 3.6, accel_y=0.0)
    now += 0.3
    det.update(settled, now)
    now += 0.016
    det.update(grade, now)
    assert det.is_unweighted


def test_hysteresis_band_does_not_flap():
    """accel_y sitting inside the FREEFALL_G..GROUND_G band (neither falling
    nor grounded) must not toggle the state once airborne."""
    det = AirtimeDetector()
    air = make_telemetry(speed_ms=140 / 3.6, accel_y=-12.5)
    _, now = _run(det, air, 5)
    assert det.is_airborne
    band = make_telemetry(speed_ms=140 / 3.6, accel_y=-7.0)  # inside the band
    _run(det, band, 4, now_start=now)  # shorter than NOT_FALLING_RELEASE_S
    assert det.is_airborne


def test_low_speed_never_airborne():
    det = AirtimeDetector()
    slow = make_telemetry(speed_ms=5 / 3.6, accel_y=-12.5)
    _run(det, slow, 6)
    assert not det.is_airborne


def test_airstate_is_frozen_dataclass():
    st = AirState(airborne=True, airborne_started=False, just_landed=False)
    assert st.airborne and not st.just_landed


def test_shallow_unload_is_not_airborne():
    """A brow that unloads the suspension (wheels half off) is not flight.

    The vertical signal sits at -6..-8 there: the body is still transferring
    load through the springs. Treating it as free fall used to freeze shifts
    and arm the landing hooks on every bump.
    """
    det = AirtimeDetector()
    bump = make_telemetry(speed_ms=180 / 3.6, accel_y=-6.5)
    states, _ = _run(det, bump, 15)

    assert not det.is_airborne
    assert not any(s.airborne_started for s in states)
    assert det.is_unweighted  # a short hold still protects the decision


def test_crest_hop_does_not_arm_landing_hooks():
    """An 80 ms hop is airborne but is not a jump: no landing recovery."""
    det = AirtimeDetector()
    hop = make_telemetry(speed_ms=200 / 3.6, accel_y=-12.0)
    states, now = _run(det, hop, 4)
    assert det.is_airborne
    assert sum(s.airborne_started for s in states) == 1

    settled = make_telemetry(speed_ms=200 / 3.6, accel_y=2.0)
    states, now = _run(det, settled, 4, now_start=now)
    assert not det.is_airborne
    assert not any(s.just_landed for s in states)
    assert det.landing_until == 0.0


def test_partial_load_after_crest_cannot_latch_airborne():
    """-6..-8 after takeoff used to be neither falling nor grounded: the state
    latched and the TCU never shifted again."""
    det = AirtimeDetector()
    air = make_telemetry(speed_ms=180 / 3.6, accel_y=-12.5)
    _run(det, air, 4)
    assert det.is_airborne

    unloaded = make_telemetry(speed_ms=180 / 3.6, accel_y=-6.5)  # inside the band
    _run(det, unloaded, 20)
    assert not det.is_airborne, "airborne state latched on a partially loaded chassis"


def test_bumpy_road_does_not_suppress_upshifts(make_logic, out, clock):
    """End-to-end: a crest hop must not cost 0.8 s of blocked upshifts."""
    tcu = make_logic("COMFORT", seed_ratios=False)

    low = make_telemetry(
        gear=3,
        current_rpm=0.55 * 8000.0,
        engine_max_rpm=8000.0,
        speed_ms=90 / 3.6,
        vel_z=90 / 3.6,
        accel_raw=int(0.60 * 255),
    )
    hop = make_telemetry(
        gear=3,
        current_rpm=0.55 * 8000.0,
        engine_max_rpm=8000.0,
        speed_ms=90 / 3.6,
        vel_z=90 / 3.6,
        accel_raw=int(0.60 * 255),
        accel_y=-12.0,
    )
    high = make_telemetry(
        gear=3,
        current_rpm=0.70 * 8000.0,
        engine_max_rpm=8000.0,
        speed_ms=90 / 3.6,
        vel_z=90 / 3.6,
        accel_raw=int(0.60 * 255),
    )

    for _ in range(20):  # settle on the ground
        clock.now += 0.016
        out.now = clock.now
        tcu.process(low)
    for _ in range(4):  # 64 ms hop over a brow
        clock.now += 0.016
        out.now = clock.now
        tcu.process(hop)
    for _ in range(4):  # touchdown
        clock.now += 0.016
        out.now = clock.now
        tcu.process(low)

    assert tcu._landing_recovery_until == 0.0, "a hop armed landing recovery"

    out.shifts.clear()
    for _ in range(25):  # 0.4 s at an upshift-worthy RPM
        clock.now += 0.016
        out.now = clock.now
        tcu.process(high)

    assert [k for k, _ in out.shifts if k == "UP"], (
        f"hop suppressed the upshift: shifts={out.shifts}"
    )
