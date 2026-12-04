from dataclasses import dataclass

from virtual_tcu.telemetry.model import Telemetry


@dataclass(frozen=True)
class AirState:
    """Per-frame airtime result. ``airborne`` is the steady state; the two
    edge flags fire exactly once so the caller can run takeoff / landing
    hooks without tracking previous state itself."""

    airborne: bool
    airborne_started: bool
    just_landed: bool


class AirtimeDetector:
    """Detects the car leaving the ground and the moment it lands again,
    from vertical proper-acceleration (``accel_y``).

    Empirically verified against FH6 replay telemetry: grounded driving sits
    at ``accel_y ≈ 0``, sustained free-fall reads ``≈ -12.5`` for the whole
    jump arc (gravity, sign-negative), and a landing impact spikes sharply
    positive (seen up to +195) before settling back to zero.

    Wheel slip is **not** used: in real logs it frequently reads 0 even mid-
    air, so the previous "all four wheels spinning" gate never engaged and
    the car kept shifting in flight. ``vel_y`` is a poor primary signal too —
    it flips sign across the arc (up then down) while ``accel_y`` stays
    negative throughout — so the vertical acceleration is the clean
    discriminator and the only one we key on."""

    # Free fall means the wheels carry no load at all, so the vertical signal
    # must read close to gravity. -6.0 was too generous: a crest that merely
    # unloads the suspension (wheels half off, body still loaded) sits at
    # -6..-9 and was classified as flight, freezing every shift decision and
    # arming the landing hooks on a bump. Real arcs read ~-12.5 on FH6, so -8
    # still leaves a third of the signal as margin.
    FREEFALL_G = -8.0
    # Exit band: above this the car is carrying load again. Was -4.0, which
    # left a (-6, -4] latch zone — a value hovering there counted as neither
    # free-fall nor ground, so the airborne state could never be left.
    GROUND_G = -6.0
    # A crest can unload the suspension without producing three full
    # free-fall frames. Wheel-speed/RPM based shift decisions are already
    # unreliable there, so expose a short pre-air hold as well.
    UNWEIGHTED_G = -3.0
    MIN_SPEED_FOR_AIRBORNE = 15.0
    FRAMES_TO_ENGAGE = 3
    FRAMES_TO_DISENGAGE = 2
    LANDING_WINDOW_S = 0.75
    UNWEIGHTED_HOLD_S = 0.25
    # Short hops over a brow are airtime in the physics sense but not a jump.
    # The landing hooks cost the driver a forced downshift plus 0.8 s of
    # suppressed upshifts, so a sub-0.2 s hop must not produce them — on a
    # bumpy road that was silently eating every upshift.
    MIN_AIR_S_FOR_LANDING = 0.20
    # And a flight cannot last forever on a partial signal: if free fall stops
    # for this long the car is back on the ground even when accel_y never
    # climbs past GROUND_G (soft landing into a still-unloaded chassis).
    NOT_FALLING_RELEASE_S = 0.15
    # A crest hold is meant for a brief suspension unload. A sustained
    # downhill grade can keep accel_y below UNWEIGHTED_G for many seconds —
    # renewing the hold there would freeze every automatic shift exactly when
    # descent recovery is needed, so bound the continuous hold.
    UNWEIGHTED_MAX_CONTINUOUS_S = 1.0

    def __init__(self):
        self._air_streak = 0
        self._ground_streak = 0
        self._is_airborne = False
        self._fall_start = 0.0
        self._air_since = 0.0
        self._not_falling_since = 0.0
        self._landing_until = 0.0
        self._unweighted_until = 0.0
        self._unweighted_since = 0.0
        self._is_unweighted = False

    def update(self, td: Telemetry, now: float) -> AirState:
        falling = td.accel_y < self.FREEFALL_G and td.speed_kmh > self.MIN_SPEED_FOR_AIRBORNE
        unweighted = td.accel_y < self.UNWEIGHTED_G and td.speed_kmh > self.MIN_SPEED_FOR_AIRBORNE
        if unweighted:
            self._unweighted_until = now + self.UNWEIGHTED_HOLD_S
        held = unweighted or now < self._unweighted_until
        if held:
            if self._unweighted_since == 0.0:
                self._unweighted_since = now
            elif (now - self._unweighted_since) > self.UNWEIGHTED_MAX_CONTINUOUS_S:
                # Edge-bounded: a hold that keeps renewing is a grade, not a
                # crest. Stay released until the raw signal actually clears.
                held = False
        else:
            self._unweighted_since = 0.0
        self._is_unweighted = held
        # Hysteresis band (FREEFALL_G .. GROUND_G): neither vote advances, so a
        # value hovering near the threshold can't flap the state.
        grounded = td.accel_y > self.GROUND_G
        if falling or grounded:
            self._not_falling_since = 0.0
        elif self._not_falling_since == 0.0:
            self._not_falling_since = now

        airborne_started = False
        just_landed = False

        if not self._is_airborne:
            if falling:
                if self._air_streak == 0:
                    self._fall_start = now
                self._air_streak += 1
            else:
                self._air_streak = 0
            if self._air_streak >= self.FRAMES_TO_ENGAGE:
                self._is_airborne = True
                # Flight time is measured from the first free-fall frame, so
                # the landing hook decision does not depend on the packet rate.
                self._air_since = self._fall_start
                self._ground_streak = 0
                self._not_falling_since = 0.0
                airborne_started = True
        else:
            # The positive landing-impact spike is well above GROUND_G, so it
            # counts as a ground vote and triggers the landing edge promptly.
            self._ground_streak = self._ground_streak + 1 if grounded else 0
            # A partial signal that never re-crosses GROUND_G must still end
            # the flight, otherwise a crest followed by a light-loaded descent
            # latches "airborne" and the TCU stops shifting for good.
            stalled = (
                self._not_falling_since > 0.0
                and (now - self._not_falling_since) >= self.NOT_FALLING_RELEASE_S
            )
            if self._ground_streak >= self.FRAMES_TO_DISENGAGE or stalled:
                air_time = now - self._air_since
                self._is_airborne = False
                self._air_streak = 0
                self._ground_streak = 0
                self._not_falling_since = 0.0
                if air_time >= self.MIN_AIR_S_FOR_LANDING:
                    self._landing_until = now + self.LANDING_WINDOW_S
                    just_landed = True

        return AirState(
            airborne=self._is_airborne,
            airborne_started=airborne_started,
            just_landed=just_landed,
        )

    @property
    def is_airborne(self) -> bool:
        return self._is_airborne

    @property
    def is_unweighted(self) -> bool:
        """Whether suspension load is too low for a reliable shift decision."""
        return self._is_unweighted

    @property
    def landing_until(self) -> float:
        return self._landing_until
