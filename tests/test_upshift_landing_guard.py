"""Regressions for the "upshift lands in a gear the TCU calls too tall" family.

Two independent faults produce the same symptom (two gears trading forever):

1. a learned profile whose gearing is physically impossible — a wheelspin or
   mid-shift sample accepted in the first frames poisons every projection
   built on it (a real case: 2nd gear 16% *taller* than 1st and 3.3x away
   from 3rd, which made Comfort trade 2nd and 3rd every second at 46 km/h);
2. a voluntary upshift with no check on where it lands, while the mismatch
   rule treats anything under 25% of the nominal redline as "too tall".

The fixes: sanitize impossible gearing on load, and make every voluntary
upshift prove its landing RPM stays above the usable floor — projected from
engine RPM and the gear step, so wheelspin does not distort the answer.
"""

from __future__ import annotations

from tests.conftest import make_telemetry
from virtual_tcu.learning.gear_ratio import GearRatioCalibrator

# The profile that reproduced the 2nd/3rd hunt (car 3063, PI 700).
_BAD_RATIOS = {1: 113.41, 2: 132.07, 3: 39.75, 4: 29.62, 5: 24.13, 6: 23.95}
_BAD_COUNTS = {1: 1, 2: 5, 3: 1152, 4: 4303, 5: 2120, 6: 1}
_GOOD_RATIOS = {1: 120.0, 2: 80.0, 3: 58.0, 4: 44.0, 5: 35.0, 6: 29.0}
_MAX_RPM = 9000.0


def _seed(tcu, td, ratios, counts=None):
    tcu._current_car_key = td.car_key
    tcu._calibrator.load(
        td.car_key,
        {"ratios": dict(ratios), "counts": counts or {g: 500 for g in ratios}},
    )
    return tcu


def _ups(out):
    return [k for k, _ in out.shifts if k == "UP"]


def test_sanitize_drops_impossible_gearing():
    clean = GearRatioCalibrator.sanitize(_BAD_RATIOS, _BAD_COUNTS)
    assert sorted(clean) == [3, 4, 5]
    # A normal close-ratio six-speed is never touched.
    assert GearRatioCalibrator.sanitize(_GOOD_RATIOS, {g: 500 for g in _GOOD_RATIOS}) == {
        g: float(r) for g, r in _GOOD_RATIOS.items()
    }


def test_wheelspin_sample_cannot_establish_an_impossible_gear(make_logic, out, clock):
    """A fresh 2nd gear 16% taller than a settled 1st must be refused."""
    tcu = make_logic("COMFORT", seed_ratios=False)
    td = make_telemetry(
        gear=2,
        current_rpm=6000.0,
        engine_max_rpm=_MAX_RPM,
        speed_ms=45.0 / 3.6,
        vel_z=45.0 / 3.6,
        accel_raw=int(0.9 * 255),
        torque_nm=300.0,
    )
    tcu._current_car_key = td.car_key
    # 1st gear settled from a long, clean stretch of driving.
    tcu._calibrator.load(
        td.car_key, {"ratios": {1: 113.4}, "counts": {1: 400}}
    )

    tcu._calibrator.observe(td)  # 6000 / 45 = 133 rpm per km/h
    assert 2 not in tcu._calibrator.get_ratios(td.car_key)


def test_upshift_into_a_gear_the_mismatch_would_reject_is_refused(make_logic, out, clock):
    """2nd at 46 km/h on the corrupt profile: 3rd lands at 20% -> hold 2nd."""
    tcu = make_logic("COMFORT", seed_ratios=False)
    td = make_telemetry(
        gear=2,
        current_rpm=132.07 * 46.0,
        engine_max_rpm=_MAX_RPM,
        speed_ms=46.0 / 3.6,
        vel_z=46.0 / 3.6,
        accel_raw=int(0.45 * 255),
    )
    _seed(tcu, td, _BAD_RATIOS, _BAD_COUNTS)

    assert tcu._upshift_keeps_gear_usable(td) is False

    for _ in range(150):  # ~2.4 s
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)

    assert _ups(out) == [], f"upshifted into a dead band: {out.shifts}"
    assert tcu._tcu_state == "GEAR HOLD"


def test_wheelspin_launch_still_upshifts(make_logic, out, clock):
    """High RPM at low road speed is wheelspin, not a too-tall target gear."""
    tcu = make_logic("COMFORT", seed_ratios=False)
    td = make_telemetry(
        gear=1,
        current_rpm=7500.0,
        engine_max_rpm=8000.0,
        speed_ms=25.0 / 3.6,
        vel_z=7.0,
        accel_raw=255,
        slip_fl=1.6,
        slip_fr=1.6,
    )
    _seed(tcu, td, _GOOD_RATIOS)

    assert tcu._upshift_keeps_gear_usable(td) is True

    for _ in range(40):
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)

    assert _ups(out), f"wheelspin launch was blocked: {out.shifts}"


def test_mismatch_ignores_road_speed_while_the_tyres_slip(make_logic, out, clock):
    """2nd at 18 km/h reads 'too tall' by road speed, but the wheels are spinning."""
    tcu = make_logic("COMFORT", seed_ratios=False)
    td = make_telemetry(
        gear=2,
        current_rpm=0.55 * _MAX_RPM,
        engine_max_rpm=_MAX_RPM,
        speed_ms=18.0 / 3.6,
        vel_z=5.0,
        accel_raw=255,
        slip_fl=1.8,
        slip_fr=1.8,
    )
    _seed(tcu, td, _GOOD_RATIOS)

    assert tcu._gear_too_tall(td, 2) is True  # road speed alone says so
    assert tcu._mismatch_evidence_valid(td) is False

    for _ in range(80):
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)

    assert [k for k, _ in out.shifts if k.startswith("DOWN")] == []
