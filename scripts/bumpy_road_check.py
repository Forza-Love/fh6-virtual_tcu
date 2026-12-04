"""Count how many upshifts a bumpy stretch of road costs (before/after check)."""

from __future__ import annotations

import sys
import tempfile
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


class Out(OutputInterface):
    def __init__(self):
        self.shifts = []
        self.now = 0.0

    @property
    def key_up(self):
        return "e"

    @property
    def key_down(self):
        return "q"

    def is_self_press(self, key):
        return False

    def shift_to(self, frm, to):
        self.shifts.append(("UP" if to > frm else "DOWN", self.now))

    def shutdown(self):
        pass


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def main() -> int:
    clock = Clock()
    tcu_module.time.time = clock
    out = Out()
    tmp = Path(tempfile.mkdtemp())
    tcu = TCULogic(out, ProfileStore(path=str(tmp / "p.json")), ConfigStore(path=str(tmp / "c.json")), TelemetryLogger())
    tcu.set_mode("COMFORT")

    td = Telemetry()
    td.engine_max_rpm = 8000.0
    td.idle_rpm = 800.0
    td.car_ordinal = 9001
    td.car_class = 1
    td.pi = 500
    td.drivetrain = 2
    td.num_cylinders = 4
    td.speed_ms = 100 / 3.6
    td.vel_z = td.speed_ms
    td.accel_raw = int(0.62 * 255)

    td.gear = 4
    td.current_rpm = 0.55 * 8000.0  # below the 0.64 upshift point

    def frame(accel_y: float) -> None:
        td.accel_y = accel_y
        clock.now += 0.016
        out.now = clock.now
        tcu.process(td)

    for _ in range(40):  # settle
        frame(0.0)

    for _ in range(4):  # 64 ms hop over a brow
        frame(-11.0)
    for _ in range(4):  # touchdown, chassis still light
        frame(-5.0)

    armed = tcu._landing_recovery_until - 1000.0
    out.shifts.clear()
    td.current_rpm = 0.70 * 8000.0  # now comfortably above the upshift point
    waited = None
    for i in range(80):  # up to 1.28 s of flat road
        frame(0.0)
        if any(k == "UP" for k, _ in out.shifts):
            waited = (i + 1) * 0.016
            break

    print(f"landing recovery armed by one hop: {'%.2f' % armed + 's' if armed > 0 else 'no'}")

    # Repeated bumps: count how many of them arm landing recovery (= 0.8 s of
    # blocked upshifts each) while the car is driving normally.
    td.current_rpm = 0.70 * 8000.0
    events = 0
    prev = tcu._landing_recovery_until
    for hop_idx in range(6):
        for f in range(37):  # 0.6 s of flat road
            frame(0.0)
        for f in range(4):  # brow
            frame(-11.0)
        for f in range(4):
            frame(-5.0)
        if tcu._landing_recovery_until != prev:
            events += 1
            prev = tcu._landing_recovery_until
    print(f"landing-recovery events over 6 bumps: {events}")
    print(f"airborne after hop: {tcu._airtime.is_airborne}")
    print(f"upshift after hop: {'%.2f s' % waited if waited else 'never (1.28 s)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
