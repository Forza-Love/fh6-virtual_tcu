from virtual_tcu.telemetry.model import Telemetry


class GearRatioCalibrator:
    """Learns rpm/kmh ratio per car/gear. The ratio is a fixed property of
    the transmission — valid whenever the wheels grip and no shift is in
    progress, under positive drive torque. Uses a running mean with outlier
    rejection: an estimate exists from the first valid sample and converges
    within a second of driving in each gear."""

    MIN_SPEED_KMH = 25.0
    OUTLIER_TOLERANCE = 0.18
    LEARN_RATE = 0.08
    OUTLIER_GRACE = 5  # samples before outlier rejection kicks in
    # Reject samples that would collapse spacing between adjacent gears.
    ORDER_TOLERANCE = 0.03
    # A gearbox step is a physical ratio: adjacent gears differ by at least a
    # few percent and never by more than ~3x. Anything outside this is a
    # wheelspin / mid-shift sample, and one of those poisons every projection
    # built on it (mismatch floor, anti-hunt guard, over-rev check) for as long
    # as the profile lives. Learned the hard way: a car ended up with 2nd gear
    # 16% *taller* than 1st and 3.3x away from 3rd, which made Comfort trade
    # 2nd and 3rd every second at 46-56 km/h.
    STEP_MIN = 1.03
    STEP_MAX = 3.0
    TRUSTED_COUNT = 20  # a neighbour with this much evidence is authoritative

    def __init__(self):
        self._ratios: dict[tuple, dict[int, float]] = {}
        self._counts: dict[tuple, dict[int, int]] = {}

    @staticmethod
    def _is_driven_sample(td: Telemetry) -> bool:
        """Ratio is only meaningful when the engine drives the wheels."""
        if td.torque_nm <= 0:
            return False
        # Overrun / snow-downhill drag: full throttle but wheels turning the crank.
        if td.throttle > 0.45 and td.power_w < 0:
            return False
        return True

    def _order_ok(self, car_ratios: dict[int, float], gear: int, ratio: float, n: int) -> bool:
        """Higher gears must have a lower rpm/kmh ratio than lower gears."""
        if n < self.OUTLIER_GRACE:
            return True
        tol = self.ORDER_TOLERANCE
        lower = car_ratios.get(gear - 1)
        if lower is not None and ratio >= lower * (1.0 - tol):
            return False
        higher = car_ratios.get(gear + 1)
        if higher is not None and ratio <= higher * (1.0 + tol):
            return False
        return True

    def _step_ok(
        self,
        car_ratios: dict[int, float],
        car_counts: dict[int, int],
        gear: int,
        ratio: float,
    ) -> bool:
        """Reject a sample whose gear step against a settled neighbour is absurd."""
        for neighbour, inverted in ((gear - 1, True), (gear + 1, False)):
            other = car_ratios.get(neighbour)
            if other is None or other <= 0:
                continue
            if car_counts.get(neighbour, 0) < self.TRUSTED_COUNT:
                # Early on both gears are still guesses; only the loose bound
                # (order) applies so a fresh pair can still establish itself.
                continue
            step = other / ratio if inverted else ratio / other
            if not (self.STEP_MIN <= step <= self.STEP_MAX):
                return False
        return True

    @classmethod
    def sanitize(
        cls, ratios: dict[int, float], counts: dict[int, int] | None = None
    ) -> dict[int, float]:
        """Drop the gears whose spacing cannot belong to a real gearbox.

        Repeatedly removes the least-evidenced offender until every adjacent
        pair sits inside :data:`STEP_MIN`..:data:`STEP_MAX` scaled by how many
        gears apart they are.
        """
        counts = counts or {}
        keep = {
            int(g): float(r)
            for g, r in ratios.items()
            if int(g) >= 1 and 15.0 <= float(r) <= 500.0
        }
        while True:
            offender = None
            gears = sorted(keep)
            for lower, higher in zip(gears, gears[1:]):
                span = higher - lower
                step = keep[lower] / keep[higher]
                if not (cls.STEP_MIN**span <= step <= cls.STEP_MAX**span):
                    cl = counts.get(lower, 0)
                    ch = counts.get(higher, 0)
                    offender = lower if cl <= ch else higher
                    break
            if offender is None:
                return keep
            keep.pop(offender, None)

    def observe(self, td: Telemetry):
        ck = td.car_key
        if ck[0] <= 0 or td.gear < 1 or td.gear > 10:
            return
        if td.is_shifting:
            return
        if td.speed_kmh < self.MIN_SPEED_KMH or td.current_rpm <= 0:
            return
        if not self._is_driven_sample(td):
            return
        # Wheelspin breaks the wheel-ground relationship → invalid ratio
        if td.rear_slip > 0.8 or td.front_slip > 0.8:
            return
        ratio = td.current_rpm / td.speed_kmh
        if ratio < 15 or ratio > 500:
            return

        car_ratios = self._ratios.setdefault(ck, {})
        car_counts = self._counts.setdefault(ck, {})
        gear = td.gear

        if gear not in car_ratios:
            # Even the very first sample has to fit the gears we already trust:
            # this is where a wheelspin launch used to write an impossible
            # second gear that nothing later could correct.
            if not self._step_ok(car_ratios, car_counts, gear, ratio):
                return
            car_ratios[gear] = ratio
            car_counts[gear] = 1
            return

        current = car_ratios[gear]
        n = car_counts[gear]
        # Reject outliers once a base is established (a mid-shift glitch or
        # slip spike that slipped past the filters)
        if n >= self.OUTLIER_GRACE:
            if abs(ratio - current) / current > self.OUTLIER_TOLERANCE:
                return
        if not self._order_ok(car_ratios, gear, ratio, n):
            return
        if not self._step_ok(car_ratios, car_counts, gear, ratio):
            return
        # Running mean: true average early, stable low-pass once mature
        rate = max(self.LEARN_RATE, 1.0 / (n + 1))
        car_ratios[gear] = current + rate * (ratio - current)
        car_counts[gear] = n + 1

    def project_rpm_after_shift(self, td: Telemetry, target_gear: int) -> float | None:
        car_ratios = self._ratios.get(td.car_key)
        if not car_ratios:
            return None
        target_ratio = car_ratios.get(target_gear)
        if not target_ratio:
            return None
        return target_ratio * td.speed_kmh

    def get_ratios(self, car_key: tuple) -> dict[int, float]:
        """Public accessor — learned rpm/kmh ratios for a car, or empty."""
        return self._ratios.get(car_key, {})

    def has_data(self, car_key: tuple) -> bool:
        return car_key in self._ratios and len(self._ratios[car_key]) >= 2

    def dump(self, car_key: tuple) -> dict | None:
        """Serialise learned ratios for *car_key*, or None if no data."""
        if not self.has_data(car_key):
            return None
        return {
            "ratios": dict(self._ratios.get(car_key, {})),
            "counts": dict(self._counts.get(car_key, {})),
        }

    def load(self, car_key: tuple, data: dict):
        """Restore ratios from a previously-saved dump."""
        if not isinstance(data, dict):
            return
        ratios = data.get("ratios")
        counts = data.get("counts")
        if isinstance(ratios, dict):
            raw = {int(k): float(v) for k, v in ratios.items()}
            raw_counts = {int(k): int(v) for k, v in (counts or {}).items()}
            clean = self.sanitize(raw, raw_counts)
            if len(clean) != len(raw):
                dropped = sorted(set(raw) - set(clean))
                print(f"[Profiles] dropping implausible gear ratios {dropped} for {car_key}")
            self._ratios[car_key] = clean
        if isinstance(counts, dict):
            self._counts[car_key] = {
                int(k): int(v) for k, v in counts.items() if int(k) in self._ratios.get(car_key, {})
            }
