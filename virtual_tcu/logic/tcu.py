import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC

import keyboard

from virtual_tcu.config.constants import Cfg
from virtual_tcu.config.store import ConfigStore
from virtual_tcu.core.mode import MODE_ORDER, Mode
from virtual_tcu.deps import WINSOUND_OK, winsound
from virtual_tcu.detectors.airtime import AirtimeDetector
from virtual_tcu.detectors.reverse_hold import ReverseHoldDetector
from virtual_tcu.detectors.yaw_transient import YawTransientDetector
from virtual_tcu.input.interface import OutputInterface
from virtual_tcu.integrations.discord import DiscordRPC
from virtual_tcu.learning.drive_style import DriveStyleTracker
from virtual_tcu.learning.gear_ratio import GearRatioCalibrator
from virtual_tcu.learning.power_curve import PowerCurveDetector
from virtual_tcu.learning.rev_limiter import RevLimiterDetector
from virtual_tcu.state.graph_buffer import GraphBuffer
from virtual_tcu.state.session_stats import SessionStats
from virtual_tcu.state.shift_history import ShiftHistory
from virtual_tcu.state.watchdog import Watchdog
from virtual_tcu.storage.profiles import ProfileStore
from virtual_tcu.telemetry.car_key import (
    MIN_GEAR1_SAMPLES_FOR_DRIFT,
    RATIO_DRIFT_THRESHOLD,
    car_key_base,
    storage_key,
)
from virtual_tcu.telemetry.fusion_logger import FusionSnapshotLogger
from virtual_tcu.telemetry.logger import TelemetryLogger
from virtual_tcu.telemetry.model import Telemetry


class TCULogic:
    # Engine fields can be transient during car/load transitions. A changed
    # signature must remain stable before it replaces the active profile key.
    TUNE_SIGNATURE_STABLE_FRAMES = 20

    def __init__(
        self,
        kb: OutputInterface,
        profiles: ProfileStore,
        config: ConfigStore,
        logger: TelemetryLogger,
    ):
        self._kb = kb
        self._profiles = profiles
        self._config = config
        self._logger = logger
        self._mode_lock = threading.Lock()
        self._data_lock = threading.RLock()

        # IO offloading için dedicated executor'lar
        self._audio_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TCU_Audio")
        self._discord_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TCU_Discord")

        try:
            # A stored mode that does not match the enum (older builds wrote
            # "offroad") used to be dropped silently, so the app always came up
            # in Comfort while the setting looked applied.
            self._mode = Mode(str(config.get("current_mode", "COMFORT")).upper())
        except (ValueError, KeyError):
            self._mode = Mode.COMFORT

        self._last_auto_mode = self._mode if self._mode != Mode.MANUAL else Mode.COMFORT
        self._last_processed_mode = self._mode

        self._lock_until = 0.0
        self._no_upshift_until = 0.0
        self._shift_count = 0
        self._peak_rpm = 0.0
        self._peak_g = 0.0
        self._turbo_bar = 0.0

        self._brake_history = deque(maxlen=10)
        self._throttle_history = deque(maxlen=6)
        self._speed_history = deque(maxlen=20)
        self._rpm_pct_history = deque(maxlen=14)
        self._load_plateau_key: tuple[tuple, int, str] | None = None
        self._load_plateau_since = 0.0
        self._load_plateau_reached = False
        self._load_plateau_peak = 0.0
        self._load_plateau_pinned_since = 0.0
        self._plateau_samples: deque[tuple[float, float, float]] = deque()
        self._gear_stall_key: tuple[tuple, int, str] | None = None
        self._gear_stall_samples: deque[tuple[float, float]] = deque()
        self._gear_stall_pct = 0.0
        self._descent_samples: deque[tuple[float, float]] = deque()
        self._brake_raw_history = deque(maxlen=10)
        self._throttle_raw_history = deque(maxlen=10)
        self._no_downshift_until = 0.0
        # A gear picked to stop a tyre spinning is not an rpm decision, so the
        # rpm rules must not immediately undo it (see _traction_hold_floor).
        self._traction_hold_gear = 0
        self._traction_hold_until = 0.0
        self._pending_upshift_started = 0.0
        self._debug_last_write = 0.0
        self._debug_file = None
        self._debug_epoch = time.time()
        self._no_predictive_until = 0.0
        self._landing_recovery_until = 0.0
        self._airtime_state = "GROUND"
        self._last_brake_time = 0.0
        self._last_hard_brake_time = 0.0
        self._last_downshift_time = 0.0
        self._last_upshift_time = 0.0
        self._last_packet_time = 0.0
        self._prev_gear = -1
        self._we_shifted = False
        self._pending_upshift_from: int | None = None
        self._pending_upshift_until = 0.0
        self._upshift_cap_by_key: dict[tuple, int] = {}
        self._upshift_cap_set_at: dict[tuple, float] = {}
        self._upshift_fail_count: dict[tuple, int] = {}

        self._reverse_lock_until = 0.0
        self._current_car_key: tuple | None = None
        self._tune_id_by_base: dict[tuple[int, int, int], int] = {}
        self._tune_signature_candidate_by_base: dict[tuple[int, int, int], tuple[int, int]] = {}
        self._profile_baseline_gear1: dict[tuple, float] = {}
        self._profile_save_milestones: dict[tuple, tuple[int, bool, bool]] = {}
        self._was_race_on = False

        self._reverse_hold = ReverseHoldDetector(kb)
        self._calibrator = GearRatioCalibrator()
        self._power_curve = PowerCurveDetector()
        self._airtime = AirtimeDetector()
        self._yaw_transient = YawTransientDetector()
        self._drive_style = DriveStyleTracker()
        self._rev_limiter = RevLimiterDetector()
        self._shift_history = ShiftHistory()
        self._session_stats = SessionStats()
        self._graph_buffer = GraphBuffer()
        self._watchdog = Watchdog()
        self._discord_rpc = DiscordRPC() if config.get("feat_discord_rpc") else None
        self._fusion_logger = FusionSnapshotLogger()
        self._last_decision = {"rule": "", "reason": "", "blocked_by": None}
        self._redline_time = 0.0

        self._tcu_state = "STANDBY"
        self._tcu_state_sub = ""
        self._attitude = "NEUTRAL"
        self._attitude_sub = ""
        self._shift_hint = ""
        self._shift_advice = ""
        self._grip_usage = 0.0
        self._g_lat = 0.0
        self._g_lon = 0.0

        self._launch_armed = False
        self._cornering_locked = False
        self._slip_streak = 0
        self._down_held = False
        self._up_held = False
        self._paddle_keys: tuple[str, str] = ("", "")

        if Cfg.REVERSE_HOLD_MS > 0:
            self._setup_paddle_listeners()

    def save_profiles(self) -> bool:
        """Persist all learning data to ProfileStore for the current car."""
        ck = self._current_car_key
        if ck is None or ck[0] <= 0:
            return False
        gr = self._calibrator.dump(ck)
        # A stored profile key is the durable "learned" marker used by the UI.
        # Do not create partial entries before at least two gear ratios exist.
        if gr is None:
            return False
        profile: dict = {
            "gear_ratios": gr["ratios"],
            "gear_counts": gr["counts"],
        }
        pc = self._power_curve.dump(ck)
        if pc is not None:
            profile["power_curve"] = pc
        rl = self._rev_limiter.dump(ck)
        if rl is not None:
            profile["rev_limiter"] = rl
        from datetime import datetime

        profile["updated_at"] = datetime.now(UTC).isoformat()
        # Profile IDs are stable engine signatures. Storing the key itself
        # prevents delayed saves from writing a newer live signature into an
        # older slot (the mismatch seen in the supplied 13.2.6 profile).
        profile["tune_signature"] = ck[3]
        if not self._profiles.set(ck, profile):
            return False
        self._profile_save_milestones[ck] = self._learning_milestone(ck)
        return True

    def _learning_milestone(self, ck: tuple) -> tuple[int, bool, bool]:
        return (
            len(self._calibrator.get_ratios(ck)),
            self._power_curve.has_data(ck),
            self._rev_limiter.is_verified(ck),
        )

    def _maybe_persist_learning(self, ck: tuple) -> None:
        """Save immediately when a new gear/component becomes learned."""
        if ck != self._current_car_key or not self._calibrator.has_data(ck):
            return
        milestone = self._learning_milestone(ck)
        if milestone != self._profile_save_milestones.get(ck):
            self.save_profiles()

    def _sync_profile_tune_id(self, td: Telemetry) -> None:
        """Bind telemetry to a stable engine-signature profile slot."""
        base = car_key_base(td)
        if base[0] <= 0:
            return
        signature = td.tune_signature
        if base not in self._tune_id_by_base:
            self._tune_id_by_base[base] = signature
        elif self._tune_id_by_base[base] != signature:
            candidate, frames = self._tune_signature_candidate_by_base.get(base, (signature, 0))
            if candidate != signature:
                candidate, frames = signature, 0
            frames += 1
            self._tune_signature_candidate_by_base[base] = (candidate, frames)
            if frames >= self.TUNE_SIGNATURE_STABLE_FRAMES:
                self._tune_id_by_base[base] = signature
                self._tune_signature_candidate_by_base.pop(base, None)
        else:
            self._tune_signature_candidate_by_base.pop(base, None)
        td.profile_tune_id = self._tune_id_by_base[base]

    def _clear_learning_for_key(self, ck: tuple) -> None:
        self._calibrator._ratios.pop(ck, None)
        self._calibrator._counts.pop(ck, None)
        self._power_curve._fits.pop(ck, None)
        self._power_curve._max_r.pop(ck, None)
        self._power_curve._ceiling_hits.pop(ck, None)
        self._rev_limiter._redline.pop(ck, None)
        self._rev_limiter._rpm_window.pop(ck, None)
        self._rev_limiter._peak_hold.pop(ck, None)
        self._rev_limiter._active_gear.pop(ck, None)
        self._rev_limiter._candidate.pop(ck, None)
        self._rev_limiter._episode_peak.pop(ck, None)
        self._rev_limiter._observations.pop(ck, None)
        self._rev_limiter._max_wot_rpm.pop(ck, None)
        self._rev_limiter._verified.discard(ck)
        self._profile_baseline_gear1.pop(ck, None)
        self._upshift_cap_by_key.pop(ck, None)
        self._upshift_cap_set_at.pop(ck, None)
        self._upshift_fail_count.pop(ck, None)
        self._profile_save_milestones.pop(ck, None)

    def _resolve_pending_upshift(self, td: Telemetry, now: float) -> None:
        """Clear or cap upshift targets once the game confirms or rejects a shift.

        Forza encodes an in-progress shift as ``gear > 10`` (see parser). That
        must *not* count as confirmation — otherwise pending clears while the
        car is still in the old gear and a second UP can fire (gear skip / hunt,
        issue #67). While mid-shift, extend the deadline instead of timing out.
        """
        if self._pending_upshift_from is None:
            return
        if td.is_shifting or td.gear > 10:
            if now >= self._pending_upshift_until:
                # A shift indicator that never clears must not lock the box for
                # the rest of the lap: extend a bounded number of times, then
                # fall through to the timeout so the cap can take over.
                if now - self._pending_upshift_started < self.PENDING_MAX_EXTENSION_S:
                    self._pending_upshift_until = now + 0.35
                    self._no_upshift_until = max(
                        self._no_upshift_until, self._pending_upshift_until
                    )
                    return
            else:
                return
        if 1 <= td.gear <= 10 and td.gear > self._pending_upshift_from:
            self._pending_upshift_from = None
            self._pending_upshift_until = 0.0
            if td.car_key[0] > 0:
                ck = td.car_key
                self._upshift_cap_by_key[ck] = 10
                self._upshift_cap_set_at.pop(ck, None)
                self._upshift_fail_count.pop(ck, None)
            return
        if now >= self._pending_upshift_until:
            # One missed acknowledgement is never proof of a top gear — a lost
            # keypress, a slow ack, or a telemetry gap looks identical. Cap
            # softly and retry with exponential backoff; a true top gear
            # converges to one probe per max-backoff instead of a permanent
            # lockout (which broke valid 7-10 speed transmissions).
            ck = td.car_key
            if ck[0] > 0 and 1 <= td.gear <= 10:
                self._upshift_cap_by_key[ck] = min(self._upshift_cap_by_key.get(ck, 10), td.gear)
                self._upshift_cap_set_at[ck] = now
                self._upshift_fail_count[ck] = self._upshift_fail_count.get(ck, 0) + 1
            self._pending_upshift_from = None
            self._pending_upshift_until = 0.0
            self._we_shifted = False

    def _upshift_retry_backoff_s(self, ck: tuple) -> float:
        fails = self._upshift_fail_count.get(ck, 1)
        backoff = Cfg.UPSHIFT_CAP_RETRY_S * (2 ** max(fails - 1, 0))
        return min(backoff, Cfg.UPSHIFT_CAP_MAX_BACKOFF_S)

    def _maybe_retry_upshift_cap(self, td: Telemetry, now: float) -> None:
        """Clear a soft upshift cap when the car is still demanding power.

        Every cap is soft: retries back off exponentially with the number of
        consecutive failures, so a genuinely absent next gear costs at most one
        keypress per :data:`Cfg.UPSHIFT_CAP_MAX_BACKOFF_S` while a transient
        output failure recovers on the next attempt."""
        ck = td.car_key
        if ck[0] <= 0:
            return
        cap = self._upshift_cap_by_key.get(ck, 10)
        if cap >= 10 or td.gear < cap:
            return
        set_at = self._upshift_cap_set_at.get(ck)
        backoff = self._upshift_retry_backoff_s(ck)
        # Sitting on the limiter in a gear whose successor is known to exist is
        # never an acceptable steady state: a refusal there means the command
        # was lost, not that the gearbox has no such gear. The cost of another
        # probe is one keypress; the cost of not probing is a car that cannot
        # accelerate at all. A genuine top gear (successor unknown) keeps the
        # exponential backoff so it is not spammed.
        next_known = (td.gear + 1) in self._calibrator.get_ratios(ck)
        if next_known and td.rpm_pct >= self.LIMITER_RETRY_PCT and td.throttle >= 0.50:
            backoff = self.LIMITER_RETRY_S
        if set_at is None or (now - set_at) < backoff:
            return
        if td.rpm_pct < 0.78 or td.throttle < 0.35 or td.brake > 0.08:
            return
        self._upshift_cap_by_key[ck] = 10
        self._upshift_cap_set_at.pop(ck, None)

    def _reverse_exit_allows_shifts(self, td: Telemetry) -> bool:
        """Forward launch from 1st after R — don't hold the full exit lock."""
        if td.gear < 1:
            return False
        if td.speed_kmh < Cfg.MIN_SPEED_KMH:
            return False
        if td.vel_z < -0.5:
            return False
        return td.rpm_pct >= 0.70 or td.throttle >= 0.50

    def _load_profiles(self, ck: tuple, td: Telemetry) -> None:
        """Restore learning data from ProfileStore for *ck*."""
        data = self._profiles.get(ck)
        if data is None:
            return
        stored_sig = data.get("tune_signature")
        if stored_sig is not None and stored_sig != ck[3]:
            print(
                f"[Profiles] engine/drivetrain changed for {storage_key(ck)} "
                f"(sig {stored_sig} -> {ck[3]}), not loading stale data"
            )
            return
        if "gear_ratios" in data:
            self._calibrator.load(
                ck,
                {"ratios": data["gear_ratios"], "counts": data.get("gear_counts", {})},
            )
            ratios = data["gear_ratios"]
            r1 = ratios.get(1) or ratios.get("1")
            if r1 is not None:
                self._profile_baseline_gear1[ck] = float(r1)
        if "power_curve" in data:
            self._power_curve.load(ck, data["power_curve"])
        if "rev_limiter" in data:
            self._rev_limiter.load(ck, data["rev_limiter"])
            observed = self._power_curve._max_r.get(ck, 0.0) * td.engine_max_rpm
            self._rev_limiter.reconcile_with_observed(ck, observed)
        self._profiles.mark_active(ck)
        self._profile_save_milestones[ck] = self._learning_milestone(ck)

    def _split_tune_profile(self, td: Telemetry, reason: str) -> None:
        """Invalidate the current signature slot when its gearing no longer matches."""
        ck = self._current_car_key
        if ck is None:
            return
        if self._profiles.has_profile(ck) and not self._profiles.delete(ck):
            print(f"[Profiles] could not invalidate {storage_key(ck)} ({reason})")
            return
        self._clear_learning_for_key(ck)
        self._profile_baseline_gear1.pop(ck, None)
        print(f"[Profiles] relearning {storage_key(ck)} ({reason})")

    def _check_tune_ratio_drift(self, td: Telemetry) -> None:
        if not self._config.get("feat_per_car_profiles", True):
            return
        ck = self._current_car_key
        if ck is None or td.gear != 1:
            return
        baseline = self._profile_baseline_gear1.get(ck)
        if baseline is None or baseline <= 0:
            return
        if td.speed_kmh < GearRatioCalibrator.MIN_SPEED_KMH:
            return
        counts = self._calibrator._counts.get(ck, {})
        if counts.get(1, 0) < MIN_GEAR1_SAMPLES_FOR_DRIFT:
            return
        live = self._calibrator.get_ratios(ck).get(1)
        if live is None or live <= 0:
            return
        if abs(live - baseline) / baseline > RATIO_DRIFT_THRESHOLD:
            self._split_tune_profile(td, "gear ratio drift")

    def relearn_current_profile(self) -> tuple[bool, str | None]:
        """Delete persisted and in-memory learning for the active/last car."""
        with self._data_lock:
            ck = self._current_car_key or self._profiles.active_car_key
            if ck is None or ck[0] <= 0:
                return False, None
            if self._profiles.has_profile(ck) and not self._profiles.delete(ck):
                return False, storage_key(ck)
            self._clear_learning_for_key(ck)
            self._profile_baseline_gear1.pop(ck, None)
            return True, storage_key(ck)

    def shutdown(self):
        self.save_profiles()
        self._audio_executor.shutdown(wait=False)
        self._discord_executor.shutdown(wait=False)
        if self._discord_rpc:
            self._discord_rpc.close()
        self._teardown_paddle_listeners()

    def _setup_paddle_listeners(self):
        kb = self._kb
        down_key = kb.key_up
        up_key = kb.key_down

        if not down_key or not up_key:
            return

        if (down_key, up_key) == self._paddle_keys:
            return

        self._teardown_paddle_listeners()
        self._down_held = False
        self._up_held = False

        def on_down_press(_e):
            if hasattr(kb, "is_self_press") and not kb.is_self_press(down_key):
                self._down_held = True

        def on_down_release(_e):
            if hasattr(kb, "is_self_press") and not kb.is_self_press(down_key):
                self._down_held = False

        def on_up_press(_e):
            if hasattr(kb, "is_self_press") and not kb.is_self_press(up_key):
                self._up_held = True

        def on_up_release(_e):
            if hasattr(kb, "is_self_press") and not kb.is_self_press(up_key):
                self._up_held = False

        try:
            keyboard.on_press_key(down_key, on_down_press)
            keyboard.on_release_key(down_key, on_down_release)
            keyboard.on_press_key(up_key, on_up_press)
            keyboard.on_release_key(up_key, on_up_release)
            self._paddle_keys = (down_key, up_key)
        except Exception as e:
            print(f"[Paddle hooks] failed: {e}")

    def _teardown_paddle_listeners(self):
        down_key, up_key = self._paddle_keys
        for key in (down_key, up_key):
            if not key:
                continue
            try:
                keyboard.unhook_key(key)
            except Exception:
                pass
        self._paddle_keys = ("", "")

    def refresh_shift_keys(self):
        if Cfg.REVERSE_HOLD_MS > 0:
            self._setup_paddle_listeners()

    @property
    def mode(self) -> Mode:
        with self._mode_lock:
            return self._mode

    def set_mode(self, mode_name: str):
        try:
            new_mode = Mode(str(mode_name).upper())
            with self._mode_lock:
                if new_mode == Mode.MANUAL and self._mode != Mode.MANUAL:
                    self._last_auto_mode = self._mode
                self._mode = new_mode
            self._config.set("current_mode", new_mode.value)
        except ValueError:
            pass

    def cycle_mode(self):
        with self._mode_lock:
            idx = MODE_ORDER.index(self._mode)
            new_mode = MODE_ORDER[(idx + 1) % len(MODE_ORDER)]
            if new_mode == Mode.MANUAL and self._mode != Mode.MANUAL:
                self._last_auto_mode = self._mode
            self._mode = new_mode
            new_value = self._mode.value
        self._config.set("current_mode", new_value)

    @property
    def shift_count(self) -> int:
        with self._data_lock:
            return self._shift_count

    def _profile_key_for_snapshot(self, td: Telemetry | None) -> tuple | None:
        if td is not None:
            base = car_key_base(td)
            if base[0] > 0:
                tune_id = self._tune_id_by_base.get(base, td.tune_signature)
                return (*base, tune_id)
        return self._current_car_key or self._profiles.active_car_key

    def _persisted_power_curve_learned(self, ck: tuple | None) -> bool:
        if ck is None:
            return False
        profile = self._profiles.get(ck)
        return isinstance(profile, dict) and isinstance(profile.get("power_curve"), dict)

    def snapshot(self, td: Telemetry | None) -> dict:
        with self._data_lock:
            profile_key = self._profile_key_for_snapshot(td)
            profile_learned = self._profiles.is_learned(profile_key)
            power_curve_learned = self._persisted_power_curve_learned(profile_key)
            if td is None:
                return {
                    "gear": -1,
                    "speed_kmh": 0,
                    "rpm": 0,
                    "rpm_max": 0,
                    "rpm_pct": 0,
                    "throttle": 0,
                    "brake": 0,
                    "tcu_state": "OFFLINE",
                    "tcu_state_sub": "no telemetry",
                    "power_kw": 0,
                    "torque_nm": 0,
                    "turbo_bar": 0,
                    "drivetrain": "—",
                    "attitude": "NEUTRAL",
                    "attitude_sub": "",
                    "g_lat": 0,
                    "g_lon": 0,
                    "grip_usage": 0,
                    "shift_hint": "",
                    "shift_advice": "",
                    "peak_rpm": self._peak_rpm,
                    "peak_g": self._peak_g,
                    "calibrated": profile_learned,
                    "log_status": self._logger.status,
                    "power_curve_learned": power_curve_learned,
                    "shift_history": [],
                    "session_stats": self._session_stats.snapshot(),
                    "watchdog_stuck": self._watchdog.check(),
                    "drive_style_index": 0.0,
                    "drive_style_regime": "CRUISE",
                    "airborne": False,
                    "landing_recovery": False,
                    "airtime_state": "GROUND",
                    "yaw_transient": False,
                    "peak_power_rpm_pct": None,
                    "peak_torque_rpm_pct": None,
                    "is_race_on": False,
                    "driving_log": False,
                }
            return {
                "gear": td.gear,
                "is_race_on": bool(td.is_race_on),
                "speed_kmh": td.speed_kmh,
                "rpm": td.current_rpm,
                "rpm_max": td.engine_max_rpm,
                "rpm_pct": td.rpm_pct,
                "throttle": td.throttle,
                "brake": td.brake,
                "tcu_state": self._tcu_state,
                "tcu_state_sub": self._tcu_state_sub,
                "power_kw": td.power_w / 1000.0,
                "torque_nm": td.torque_nm,
                "turbo_bar": self._turbo_bar,
                "drivetrain": td.drivetrain_name,
                "attitude": self._attitude,
                "attitude_sub": self._attitude_sub,
                "g_lat": self._g_lat,
                "g_lon": self._g_lon,
                "grip_usage": self._grip_usage,
                "shift_hint": self._shift_hint,
                "shift_advice": self._shift_advice,
                "peak_rpm": self._peak_rpm,
                "peak_g": self._peak_g,
                # Persisted status is authoritative so pause/background frames
                # do not turn a previously learned car back into "LEARNING".
                "calibrated": profile_learned,
                "power_curve_learned": power_curve_learned,
                "log_status": self._logger.status,
                "shift_history": self._shift_history.snapshot(),
                "session_stats": self._session_stats.snapshot(),
                "watchdog_stuck": self._watchdog.check(),
                "car_ordinal": td.car_ordinal,
                "car_class": td.car_class,
                "pi": td.pi,
                "drive_style_index": round(self._drive_style.index, 2),
                "drive_style_regime": self._drive_style.regime,
                "airborne": self._airtime.is_airborne,
                "landing_recovery": self._landing_recovery_until > time.time(),
                "airtime_state": self._airtime_state,
                "yaw_transient": self._yaw_transient.is_blocking,
                "peak_power_rpm_pct": self._power_curve.peak_power_rpm(td.car_key),
                "peak_torque_rpm_pct": self._power_curve.peak_torque_rpm(td.car_key),
                "driving_log": False,
            }

    def snapshot_graph(self) -> list:
        with self._data_lock:
            return self._graph_buffer.snapshot()

    def process(self, td: Telemetry, raw_packet: bytes | None = None):
        with self._data_lock:
            self._process_internal(td, raw_packet)
            self._debug_tick(td)
            if self._config.get("feat_fusion_logger") or self._logger.is_recording:
                self._fusion_logger.push(td, self.snapshot(td))

    def _debug_tick(self, td: Telemetry) -> None:
        """Opt-in 10 Hz trace of every input the shift rules actually see.

        Diagnosing "it will not upshift" from the outside is guesswork; this
        records the gear, RPM, throttle, state, target, and every lock that can
        veto a shift, so one drive answers the question without a video.
        Enabled by ``feat_debug_log``; written next to the executable.
        """
        if not self._config.get("feat_debug_log"):
            return
        now = time.time()
        if now - self._debug_last_write < 0.2:
            return
        self._debug_last_write = now
        try:
            if self._debug_file is None:
                from virtual_tcu.paths import user_data_dir

                path = user_data_dir() / "tcu_debug.log"
                if path.exists() and path.stat().st_size > 4_000_000:
                    path.unlink()
                self._debug_file = open(path, "a", encoding="utf-8", buffering=1)
                stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                self._debug_file.write(f"# start {stamp} mode={self.mode.value}\n")
            ck = td.car_key
            cap = self._upshift_cap_by_key.get(ck, 10)
            try:
                target = self._effective_upshift_pct(td, 0.03)
            except Exception:
                target = float("nan")
            self._debug_file.write(
                f"{now - self._debug_epoch:8.2f} g{td.gear:2d} "
                f"rpm{td.rpm_pct:5.3f} thr{td.throttle:4.2f} "
                f"{self._tcu_state}/{self._tcu_state_sub} "
                f"tgt{target:5.3f} cap{cap:2d} "
                f"pend{(-1 if self._pending_upshift_from is None else self._pending_upshift_from):2d} "
                f"pu{max(0.0, self._pending_upshift_until - now):5.2f} "
                f"nu{max(0.0, self._no_upshift_until - now):5.2f} "
                f"nd{max(0.0, self._no_downshift_until - now):5.2f} "
                f"th{self._traction_hold_gear:2d} "
                f"slip{self._driven_wheel_slip(td):4.2f}\n"
            )
        except Exception:
            self._debug_file = None

    def _process_internal(self, td: Telemetry, raw_packet: bytes | None):
        now = time.time()

        is_race_now = bool(td.is_race_on)
        self._was_race_on = is_race_now

        dt = now - self._last_packet_time if self._last_packet_time > 0.0 else 0.016
        dt = max(0.001, min(dt, 0.100))

        if self._last_packet_time > 0.0 and (now - self._last_packet_time) > 0.8:
            self._prev_gear = td.gear
            self._no_downshift_until = 0.0
            self._no_upshift_until = 0.0
            self._lock_until = 0.0
            self._no_predictive_until = 0.0
            self._landing_recovery_until = 0.0
            self._airtime_state = "GROUND"
            self._reverse_lock_until = 0.0
            self._launch_armed = False
            self._slip_streak = 0
            self._pending_upshift_from = None
            self._pending_upshift_until = 0.0
            self._upshift_fail_count.clear()
            self._last_hard_brake_time = 0.0
            self._brake_history.clear()
            self._throttle_history.clear()
            self._speed_history.clear()
            self._rpm_pct_history.clear()
            self._reset_load_plateau()
            self._reset_gear_stall()
            self._brake_raw_history.clear()
            self._throttle_raw_history.clear()
            self._tcu_state = "RESUMING"
            self._tcu_state_sub = "from menu/pause"

        self._last_packet_time = now

        current_mode = self.mode
        if current_mode != self._last_processed_mode:
            self._last_processed_mode = current_mode
            self._launch_armed = False
            self._no_upshift_until = 0.0
            self._reset_load_plateau()

        self._resolve_pending_upshift(td, now)

        if td.is_shifting:
            self._reset_load_plateau()
            self._tcu_state = "SHIFTING"
            self._tcu_state_sub = "Forza mid-shift"
            return

        if td.gear != self._prev_gear and 1 <= td.gear <= 10 and 1 <= self._prev_gear <= 10:
            self._rpm_pct_history.clear()
            if td.gear > self._prev_gear:
                self._upshift_cap_by_key[td.car_key] = 10
                self._upshift_fail_count.pop(td.car_key, None)
                self._pending_upshift_from = None
                self._pending_upshift_until = 0.0
            else:
                # A downshift (manual or automatic) invalidates the evidence
                # behind a suspected cap — restart the retry backoff so the
                # next valid upshift is not blocked by stale failure state.
                self._upshift_fail_count.pop(td.car_key, None)
                if td.car_key in self._upshift_cap_set_at:
                    self._upshift_cap_set_at[td.car_key] = now
            if not self._we_shifted:
                airborne = self._config.get("feat_airtime_lock") and self._airtime.is_airborne
                if td.brake < 0.30 and not airborne:
                    self._no_downshift_until = max(self._no_downshift_until, now + 0.8)
                if not airborne:
                    self._no_upshift_until = max(self._no_upshift_until, now + 0.5)
                # Record manual intervention in fusion log
                if self._config.get("feat_fusion_logger"):
                    self._fusion_logger.trigger_snapshot("manual_shift")
            # Consume after the gear-change frame — `_shift_up/down` set this True
            # on the keypress frame, which is always *before* telemetry shows the
            # new gear. Clearing it every frame made every auto shift look manual.
            self._we_shifted = False
        if 1 <= td.gear <= 10:
            self._prev_gear = td.gear

        self._brake_history.append(td.brake)
        self._throttle_history.append(td.throttle)
        self._speed_history.append(td.speed_kmh)
        if 1 <= td.gear <= 10 and td.throttle >= 0.75 and td.brake <= 0.05:
            self._rpm_pct_history.append(td.rpm_pct)
        else:
            self._rpm_pct_history.clear()
        self._brake_raw_history.append(td.brake)
        self._throttle_raw_history.append(td.throttle)

        td.accel_raw = int(
            (sum(self._throttle_history) / max(1, len(self._throttle_history))) * 255
        )
        td.brake_raw = int((sum(self._brake_history) / max(1, len(self._brake_history))) * 255)

        if td.brake > 0.15:
            self._last_brake_time = now
        if td.brake > 0.50:
            self._last_hard_brake_time = now

        if td.current_rpm > self._peak_rpm:
            self._peak_rpm = td.current_rpm

        if td.rpm_pct > 0.98 and td.gear > 0:
            if self._redline_time == 0.0:
                self._redline_time = now
            elif now - self._redline_time > 1.5:
                if self._config.get("feat_fusion_logger"):
                    self._fusion_logger.trigger_snapshot("anomaly_redline")
                self._redline_time = now
        else:
            self._redline_time = 0.0

        self._g_lat = td.accel_x / 9.81
        self._g_lon = td.accel_z / 9.81
        g_total = (self._g_lat**2 + self._g_lon**2) ** 0.5
        if g_total > self._peak_g:
            self._peak_g = g_total

        self._update_turbo(td, dt)
        self._update_attitude(td)
        self._sync_profile_tune_id(td)
        self._calibrator.observe(td)

        self._rev_limiter.observe(
            td, self._last_downshift_time, now, last_upshift_time=self._last_upshift_time
        )

        if self._config.get("feat_power_curve"):
            self._power_curve.observe(td)
        if self._config.get("feat_airtime_lock"):
            air = self._airtime.update(td, now)
            if air.airborne_started:
                self._airtime_state = "AIRBORNE"
            if air.just_landed and self._config.get("feat_landing_recovery"):
                self._airtime_state = "LANDING"
                self._landing_recovery_until = now + 0.90
                # Clear downshift holds so we can pull a recovery gear at once,
                # but briefly suppress upshifts: the landing RPM/wheel-speed
                # spike must not read as "time to go up". Over-rev stays guarded
                # inside _shift_down.
                self._no_downshift_until = 0.0
                self._no_predictive_until = 0.0
                self._no_upshift_until = max(self._no_upshift_until, now + 0.80)
            elif not air.airborne and self._landing_recovery_until <= now:
                self._airtime_state = "GROUND"
        if self._config.get("feat_transient_lock"):
            self._yaw_transient.update(td, now)
        if self._config.get("feat_drive_style"):
            self._drive_style.update(td, self._g_lat, now)

        self._session_stats.update_peaks(td, self._g_lat, self._g_lon, td.power_w / 1000.0)
        self._graph_buffer.push(td)
        self._watchdog.heartbeat()

        # O(1) Thread Offload - Prevents telemetry processing stall if Discord RPC is slow
        if self._discord_rpc is not None and self._config.get("feat_discord_rpc"):
            self._discord_executor.submit(
                self._discord_rpc.update, self.mode.value, self._shift_count, td.speed_kmh
            )

        if self._config.get("feat_reverse_hold"):
            result = self._reverse_hold.update(td, self._down_held, self._up_held, now)
            if result == "ENGAGED_REVERSE":
                self._tcu_state = "REVERSE (held)"
                self._tcu_state_sub = "user engaged R"

        is_reverse_now = (td.gear == 0) or (td.vel_z < -1.5 and td.gear <= 1)
        if is_reverse_now:
            self._reset_load_plateau()
            self._tcu_state = "REVERSE"
            self._tcu_state_sub = "TCU passive"
            self._reverse_lock_until = now + Cfg.REVERSE_EXIT_LOCK_S
            return

        if now < self._reverse_lock_until and not self._reverse_exit_allows_shifts(td):
            self._reset_load_plateau()
            self._tcu_state = "REVERSE"
            self._tcu_state_sub = "exiting R..."
            return

        ck = td.car_key
        if ck[0] > 0 and ck != self._current_car_key:
            # Save previous car's learned state before switching.
            if self._current_car_key is not None:
                self.save_profiles()
            self._current_car_key = ck
            self._peak_rpm = 0.0
            self._peak_g = 0.0
            self._pending_upshift_from = None
            self._pending_upshift_until = 0.0
            self._clear_learning_for_key(ck)
            self._load_profiles(ck, td)

        self._check_tune_ratio_drift(td)
        self._maybe_persist_learning(ck)
        self._observe_high_gear_load_plateau(td, current_mode, now)
        self._observe_gear_stall(td, current_mode, now)

        if current_mode == Mode.MANUAL:
            self._tcu_state = "MANUAL"
            self._tcu_state_sub = "TCU off"
            if self._config.get("feat_shift_advisor"):
                self._compute_shift_advisor(td)
            return

        self._shift_hint = ""
        self._shift_advice = ""

        if self._config.get("feat_launch_control") and self._launch_control(td, now):
            return

        if now < self._lock_until:
            if self._just_impacted():
                # A crash collapses speed in a single frame, leaving the car
                # stranded in a now-meaningless gear. Drop the post-shift lock
                # so the GEAR MISMATCH recovery (and coast recovery) below can
                # act this frame — the driver rarely brakes through an impact,
                # so the brake escape would never fire.
                self._lock_until = now
                self._no_downshift_until = 0.0
            elif td.brake > 0.45 and (self._lock_until - now) > 0.20:
                self._lock_until = now + 0.20
            else:
                self._tcu_state = "POST-SHIFT"
                self._tcu_state_sub = "stabilizing"
                return

        # Global low-load hold: while airborne or cresting a hill with the
        # suspension unloaded, wheel-derived speed/RPM are unreliable. Freeze
        # every automatic shift, including the pre-dispatch mismatch paths.
        if self._config.get("feat_airtime_lock") and (
            self._airtime.is_airborne or self._airtime.is_unweighted
        ):
            self._tcu_state = "AIRBORNE" if self._airtime.is_airborne else "UNWEIGHTED"
            self._tcu_state_sub = "holding decisions"
            return

        if (
            td.gear >= 2
            and td.rpm_pct < self._traction_hold_floor(td, 0.40)
            and self._mismatch_evidence_valid(td)
            and self._gear_too_tall(td, td.gear)
        ):
            self._tcu_state = "GEAR MISMATCH"
            self._tcu_state_sub = f"too high for {td.speed_kmh:.0f} km/h"
            # Cap any long cooldown (e.g. from an upshift) so recovery is prompt,
            # but do NOT clear to 0 — that would defeat the cascade cooldown from
            # _shift_down itself and spam one command per frame under braking.
            self._no_downshift_until = min(self._no_downshift_until, now + 0.20)
            self._shift_down(td, 350, "MISMATCH", f"{td.gear}→{td.gear - 1}")
            return

        if td.speed_kmh < Cfg.MIN_SPEED_KMH:
            self._tcu_state = "STANDSTILL"
            self._tcu_state_sub = ""
            if td.gear >= 2 and td.speed_kmh < 10.0:
                self._shift_down(td, 600, "STANDSTILL", f"{td.gear}→{td.gear - 1}")
            return

        self._cornering_locked = False
        cornering_thr = self._config.get("cornering_yaw", 22) / 100.0
        if self._config.get("feat_cornering_lock") and abs(td.ang_vel_z) > cornering_thr:
            self._cornering_locked = True
            self._tcu_state = "CORNERING"
            self._tcu_state_sub = "upshift locked"

        self._maybe_retry_upshift_cap(td, now)

        m = current_mode
        if m == Mode.COMFORT:
            self._mode_comfort(td, now)
        elif m == Mode.RACE:
            self._mode_race(td, now)
        elif m == Mode.DRIFT:
            self._mode_drift(td, now)
        elif m == Mode.OFFROAD:
            self._mode_offroad(td, now)

    def _rev_ceiling(self, td: Telemetry) -> float:
        """RPM ceiling for over-rev guards.

        Shift timing and power-curve learning always use the game's nominal
        ``engine_max_rpm``. A learned fuel-cut RPM is applied here only when
        it is plausibly at the real limiter (not a TCU upshift plateau).

        The power curve's observed ceiling is deliberately *not* accepted here:
        it is a lower bound on the reachable RPM, not a measurement of the cut,
        and treating a lower bound as the ceiling blocks legitimate brake
        downshifts (跳一档 replay: landings at 92-98% rejected against a 91.3%
        observed ceiling that later grew to 98.4%)."""
        nominal = td.engine_max_rpm
        if nominal <= 0:
            return nominal
        learned_pct = self._trusted_rev_limiter_pct(td)
        if learned_pct is not None:
            return nominal * learned_pct
        return nominal

    def _shift_up(
        self,
        td: Telemetry,
        lock_ms: int,
        state: str,
        sub: str = "",
        *,
        downshift_lock_s: float = 1.0,
        require_usable_gear: bool = True,
    ) -> bool:
        if td.gear >= 10:
            return False
        if self._cornering_locked:
            return False
        # Every voluntary upshift owes the same promise: the gear it selects
        # must not be one the mismatch rule will call "too tall" a moment
        # later. Without this, any car whose learned gearing makes the two
        # floors disagree trades the same two gears forever (2->3 at 46 km/h
        # on a profile whose 2nd/3rd ratios do not fit together).
        # Traction upshifts opt out: they exist to stop a spinning wheel, and
        # road speed says nothing about the landing RPM while it spins.
        if require_usable_gear and not self._upshift_keeps_gear_usable(td):
            self._tcu_state = "GEAR HOLD"
            self._tcu_state_sub = f"next gear below {self.CRUISE_EFF_MIN_RPM_PCT:.0%}"
            return False
        now = time.time()
        if self._pending_upshift_from == td.gear and now < self._pending_upshift_until:
            return False
        ck = td.car_key
        if ck[0] > 0 and td.gear >= self._upshift_cap_by_key.get(ck, 10):
            return False
        if td.gear <= 2:
            lock_ms = max(lock_ms, Cfg.LOW_GEAR_LOCK_MS)
        if self._driven_wheel_slip(td) > 1.2:
            # A ratio-less traction upshift may be the only way out of spin.
            # Give the tyres time to reconnect before a power-demand path can
            # immediately undo it.
            downshift_lock_s = max(downshift_lock_s, 1.2)

        if state == "WHEELSPIN" or self._traction_blind(td):
            # A spinning tyre also inflates RPM past the in-band shift point, so
            # the "normal" upshift there is a traction upshift in disguise and
            # needs the same protection from the rpm rules below.
            self._traction_hold_gear = td.gear + 1
            self._traction_hold_until = now + self.TRACTION_HOLD_S

        self._tcu_state = state
        self._tcu_state_sub = sub
        self._lock_until = now + (lock_ms / 1000.0)
        self._pending_upshift_from = td.gear
        self._pending_upshift_started = now
        self._pending_upshift_until = now + Cfg.UPSHIFT_PENDING_TIMEOUT_S
        self._no_upshift_until = max(
            self._no_upshift_until, self._lock_until, self._pending_upshift_until
        )
        if downshift_lock_s > 0:
            self._no_downshift_until = max(self._no_downshift_until, now + downshift_lock_s)
        self._we_shifted = True
        self._shift_count += 1
        self._last_upshift_time = now
        self._kb.shift_to(td.gear, td.gear + 1)
        self._logger.mark_event()
        self._shift_history.record("UP", td, reason=state, rule=self.mode.value, sent_at=now)
        self._session_stats.record_shift("UP", state)
        if self._config.get("feat_fusion_logger"):
            self._fusion_logger.trigger_snapshot("auto_up")
        if WINSOUND_OK and self._config.get("feat_sound_beep"):
            self._audio_executor.submit(winsound.Beep, 3000, 40)
        return True

    def _shift_down(
        self,
        td: Telemetry,
        lock_ms: int,
        state: str,
        sub: str = "",
        *,
        cascade_lock_s: float | None = None,
    ) -> bool:
        if td.gear <= 1:
            return False
        now = time.time()
        if now < self._no_downshift_until:
            return False

        projected = self._calibrator.project_rpm_after_shift(td, td.gear - 1)
        if projected is None:
            projected = td.current_rpm * (td.gear / max(td.gear - 1, 1))

        if projected > self._rev_ceiling(td) * Cfg.OVER_REV_LIMIT:
            self._tcu_state = "OVER-REV BLOCKED"
            return False

        self._tcu_state = state
        self._tcu_state_sub = sub
        self._lock_until = now + (lock_ms / 1000.0)

        if cascade_lock_s is not None:
            cascade_lock = cascade_lock_s
        elif state in ("BRAKE DOWN", "MISMATCH", "ENGINE BRAKE") or td.brake > 0.45:
            cascade_lock = 0.30
        elif state in ("KICKDOWN", "PREDICTIVE", "TORQUE DOWN", "BAND DOWN"):
            cascade_lock = 0.70
        elif state in ("ANTI-STALL", "STANDSTILL", "COAST DOWN", "DRIFT HOLD"):
            cascade_lock = 0.60
        else:
            cascade_lock = 0.90

        self._no_downshift_until = now + cascade_lock
        self._we_shifted = True
        self._shift_count += 1
        self._last_downshift_time = now
        self._kb.shift_to(td.gear, td.gear - 1)
        self._logger.mark_event()
        self._shift_history.record("DOWN", td, reason=state, rule=self.mode.value, sent_at=now)
        self._session_stats.record_shift("DOWN", state)
        if self._config.get("feat_fusion_logger"):
            self._fusion_logger.trigger_snapshot("auto_down")
        if WINSOUND_OK and self._config.get("feat_sound_beep"):
            self._audio_executor.submit(winsound.Beep, 1500, 50)
        return True

    def _shift_down_double(self, td: Telemetry, lock_ms: int, target: int) -> bool:
        if td.gear <= 2 or target < 1 or target >= td.gear - 1:
            return False
        now = time.time()
        if now < self._no_downshift_until:
            return False

        projected = self._calibrator.project_rpm_after_shift(td, target)
        if projected is None:
            return False

        if projected > self._rev_ceiling(td) * Cfg.OVER_REV_LIMIT:
            self._tcu_state = "OVER-REV BLOCKED"
            return False

        self._tcu_state = "BRAKE DOWN"
        self._tcu_state_sub = f"skip →{target}"
        self._lock_until = now + (lock_ms / 1000.0)
        self._no_downshift_until = now + 0.30
        self._we_shifted = True
        gears_crossed = td.gear - target
        self._shift_count += gears_crossed
        self._last_downshift_time = now
        self._kb.shift_to(td.gear, target)
        self._logger.mark_event()
        self._shift_history.record(
            "DOWN",
            td,
            reason="SKIP DOWN",
            rule=self.mode.value,
            sent_at=now,
        )
        for _ in range(gears_crossed):
            self._session_stats.record_shift("DOWN", "BRAKE DOWN")
        if self._config.get("feat_fusion_logger"):
            self._fusion_logger.trigger_snapshot("auto_double_down")
        if WINSOUND_OK and self._config.get("feat_sound_beep"):
            self._audio_executor.submit(winsound.Beep, 1500, 50)
        return True

    @staticmethod
    def _curve(throttle: float, low: float, mid: float, high: float) -> float:
        throttle = max(0.0, min(1.0, throttle))
        if throttle <= 0.50:
            t = throttle / 0.50
            return low + (mid - low) * t
        t = (throttle - 0.50) / 0.50
        return mid + (high - mid) * t

    def _speed_stable(self, delta_kmh: float = 3.0) -> bool:
        if len(self._speed_history) < 15:
            return False
        return (max(self._speed_history) - min(self._speed_history)) < delta_kmh

    def _kickdown_pedal_threshold(self, td: Telemetry, base: float) -> float:
        if not self._config.get("feat_drivetrain_aware"):
            return base
        if td.drivetrain == 0:
            return min(0.95, base + 0.08)
        elif td.drivetrain == 2:
            return max(0.40, base - 0.05)
        return base

    def _brake_is_spike(self) -> bool:
        if len(self._brake_raw_history) < 8:
            return False
        recent = list(self._brake_raw_history)
        old = sum(recent[:4]) / 4
        new = sum(recent[-4:]) / 4
        return (new - old) > Cfg.BRAKE_SPIKE_DELTA

    def _throttle_ramp_up(self) -> float:
        if len(self._throttle_raw_history) < 9:
            return 0.0
        recent = list(self._throttle_raw_history)
        old = sum(recent[:3]) / 3
        new = sum(recent[-3:]) / 3
        return max(0.0, new - old)

    def _should_brake_downshift(self, td: Telemetry, base_thr: float) -> bool:
        if td.brake < base_thr:
            return False
        if not self._config.get("feat_brake_curve"):
            return True
        if self._brake_is_spike():
            return True
        if len(self._brake_raw_history) >= 6 and td.brake > 0.55:
            recent = list(self._brake_raw_history)[-6:]
            if min(recent) > 0.45:
                return True
        return False

    def _speed_decreasing(self, delta: float = 0.8) -> bool:
        if len(self._speed_history) < 10:
            return False
        recent = list(self._speed_history)[-10:]
        old = sum(recent[:3]) / 3
        new = sum(recent[-3:]) / 3
        return (old - new) > delta

    def _just_impacted(self) -> bool:
        """A single-frame speed collapse — the signature of a crash or hard
        wall hit. The speed channel craters tens of km/h between packets, far
        beyond what tyres can scrub. Used to break out of the post-shift lock
        so the over-geared recovery can take over immediately, since the
        driver rarely brakes through an impact."""
        if len(self._speed_history) < 2:
            return False
        recent = list(self._speed_history)
        return (recent[-2] - recent[-1]) > Cfg.IMPACT_DECEL_KMH

    def _should_track_brake_downshift(self, td: Telemetry, base_thr: float) -> bool:
        """Brake-downshift gate for sporty modes (Race / Offroad). Unlike the
        Comfort-oriented :meth:`_should_brake_downshift`, a steady moderate
        brake while clearly slowing is enough — these drivers want the gear
        ready on corner entry, not only under a panic stop."""
        if td.brake < base_thr:
            return False
        if not self._config.get("feat_brake_curve"):
            return True
        if self._brake_is_spike():
            return True
        if td.brake > 0.30 and self._speed_decreasing(delta=0.8):
            return True
        if td.brake > 0.45:
            return True
        return False

    def _wheelspin_upshift_now(self, td: Telemetry) -> bool:
        if not self._config.get("feat_drivetrain_aware"):
            return False
        if td.drivetrain == 1 and self._rwd_wheelspin_upshift_premature(td):
            self._slip_streak = 0
            return False
        if td.gear < 2 or td.gear > 3:
            self._slip_streak = 0
            return False
        if td.throttle < 0.40:
            self._slip_streak = 0
            return False
        if td.rpm_pct < 0.72:
            self._slip_streak = 0
            return False

        slip = self._driven_wheel_slip(td)

        if slip > 1.2:
            self._slip_streak += 1
            return self._slip_streak >= 3
        else:
            self._slip_streak = 0
            return False

    def _rwd_wheelspin_upshift_premature(self, td: Telemetry) -> bool:
        """Whether a RWD traction-save upshift still lacks the evidence to judge it.

        On RWD a wheelspin upshift is a traction aid, not a shift-point signal,
        so it must not fire until the landing RPM can actually be checked
        against the power floor — an uncalibrated target gear makes
        :meth:`_race_wheelspin_landing_allowed` pass vacuously. FWD/AWD may
        still need a ratio-less launch upshift when in-band RPM cannot reach
        WOT.
        """
        if self._calibrator.project_rpm_after_shift(td, td.gear + 1) is None:
            return True
        if not self._config.get("feat_power_curve"):
            return False
        return self._power_curve.confidence(td.car_key) < 0.25

    def _race_wheelspin_landing_allowed(
        self,
        td: Telemetry,
        power_floor: float,
    ) -> bool:
        projected = self._calibrator.project_rpm_after_shift(td, td.gear + 1)
        if projected is None or td.engine_max_rpm <= 0:
            return True
        return projected / td.engine_max_rpm >= power_floor

    def _track_brake_down(
        self, td: Telemetry, now: float, brake_thr: float, lock_ms: int = 250
    ) -> bool:
        if not self._should_track_brake_downshift(td, brake_thr):
            return False
        if td.gear <= 1 or td.speed_kmh <= 25.0:
            return False

        brake_margin = 0.20 * min(1.0, td.brake / 0.80)
        projected_speed = td.speed_kmh * (1.0 - brake_margin)
        target = self._target_gear_for_braking(td, speed_override=projected_speed)

        if target is not None and target < td.gear:
            target = self._safe_brake_target_at_current_speed(td, target)
            if target >= td.gear:
                self._tcu_state = "BRAKE HOLD"
                self._tcu_state_sub = "target over-rev"
                return False

        if target is not None and target >= td.gear:
            if not (td.rpm_pct < 0.50 and td.brake > 0.70):
                return False

        if target is not None and target <= td.gear - 3 and td.brake > 0.80 and td.gear >= 4:
            if self._shift_down_double(td, lock_ms, target):
                self._no_upshift_until = now + 0.5
                return True

        if target is not None and target < td.gear - 1:
            sub = f"→{target}"
        elif target is None:
            sub = "no ratio data"
        else:
            sub = "panic brake"

        if not self._shift_down(td, lock_ms, "BRAKE DOWN", sub):
            return False

        self._no_upshift_until = now + 0.5
        return True

    def _safe_brake_target_at_current_speed(self, td: Telemetry, target: int) -> int:
        """Clamp a future-speed brake target to a safe gear right now.

        Brake target selection anticipates speed scrub, but the shift command is
        sent immediately. Walk upward from the desired gear until its learned
        ratio lands below the brake-down ceiling at the current road speed.
        """
        ceiling = self._rev_ceiling(td) * 0.98
        for candidate in range(max(1, target), td.gear):
            projected = self._calibrator.project_rpm_after_shift(td, candidate)
            if projected is None:
                continue
            if projected <= ceiling:
                return candidate
        return td.gear

    def _track_out_of_band_kickdown(
        self, td: Telemetry, now: float, climb_only: bool = False
    ) -> bool:
        climbing = self._on_climb(td)
        if climb_only and not climbing:
            return False
        had_hard_brake = (now - self._last_hard_brake_time) < 2.0
        throttle_threshold = 0.50 if had_hard_brake else 0.60
        if td.throttle < throttle_threshold:
            return False
        if td.gear <= 2:
            return False
        if self._traction_blind(td):
            # RPM below the band while the tyre spins is not a tall gear.
            return False

        peak_torque = self._power_curve.peak_torque_rpm(td.car_key)
        threshold = peak_torque - 0.10 if peak_torque is not None else 0.55
        if climbing:
            threshold += 0.08
        threshold = self._traction_hold_floor(td, threshold)

        if td.rpm_pct >= threshold:
            return False

        # Anti-hunting: don't downshift if the target gear would already be near
        # the upshift threshold — that would produce an immediate re-upshift.
        if self._downshift_would_hunt(td, td.gear - 1):
            return False

        if not self._shift_down(td, 400, "BAND DOWN", "climb" if climbing else "out of band"):
            return False
        self._no_upshift_until = now + 0.8
        return True

    @staticmethod
    def _driven_wheel_slip(td: Telemetry) -> float:
        if td.drivetrain == 0:
            return max(abs(td.slip_fl), abs(td.slip_fr))
        if td.drivetrain == 1:
            return max(abs(td.slip_rl), abs(td.slip_rr))
        return max(abs(td.slip_fl), abs(td.slip_fr), abs(td.slip_rl), abs(td.slip_rr))

    # A plateau claim needs a real, time-normalized window — the old
    # 10/15-packet windows spanned ~0.18 s at 85 pps and classified normal
    # 240-320 km/h acceleration (< ~4.5 km/h/s) as an unreachable ceiling.
    PLATEAU_WINDOW_S = 1.4
    PLATEAU_MIN_SPAN_S = 1.0
    # Evidence is tiered by how close the plateau sits to the nominal ceiling:
    # near the limiter (>= STRONG_PEAK) one confirmed window is enough, but a
    # low plateau (e.g. an aero-limited 83% top of a gear, Ford GT replay)
    # must stay pinned for an extra EXTENDED_HOLD_S before it may lower the
    # WOT target — a brief speed pause at 81-84% is ordinary high-gear
    # acceleration (13.2.6 logs) and must never shift.
    PLATEAU_STRONG_PEAK_PCT = 0.86
    PLATEAU_EXTENDED_HOLD_S = 1.5
    PLATEAU_MAX_SPEED_GROWTH_KMH_S = 1.0
    PLATEAU_MAX_RPM_GROWTH_PCT_S = 0.005
    # A truly unreachable target pins RPM in place; a window with a dip and
    # recovery is a transient (traction, grade), not a ceiling.
    PLATEAU_MAX_RPM_SPAN = 0.025
    # How far below the configured/reachable fallback the learned power curve
    # may move the WOT upshift point.
    MAX_CURVE_REDUCTION = 0.06
    # A pending upshift that is never acknowledged may extend its deadline while
    # the game reports a shift, but only this long in total.
    PENDING_MAX_EXTENSION_S = 1.6
    # At this fraction of the nominal ceiling the car is on its fuel cut, where
    # upshift retries are cheap and must not wait out the exponential backoff.
    LIMITER_RETRY_PCT = 0.90
    LIMITER_RETRY_S = 0.5
    # A gear can be aero-limited without ever pinning RPM the way the plateau
    # detector requires: the Ford GT crawls up 4th at 0.6%/s while still
    # gaining 2.2 km/h/s, so it needs ~10 s to reach a target it never reaches
    # before the next corner. That is not a plateau, it is a gear that is done.
    # Distinguishing it from an ordinary long high-gear pull (STO logs, which
    # do reach their target) takes a much longer window plus proof that the
    # engine is already past peak power.
    GEAR_STALL_WINDOW_S = 3.0
    GEAR_STALL_MIN_SPAN_S = 2.5
    GEAR_STALL_MAX_RPM_SPAN = 0.02
    GEAR_STALL_MIN_ETA_S = 6.0

    def _reset_gear_stall(self) -> None:
        self._gear_stall_key = None
        self._gear_stall_samples.clear()
        self._gear_stall_pct = 0.0

    def _reset_load_plateau(self) -> None:
        self._load_plateau_key = None
        self._load_plateau_since = 0.0
        self._load_plateau_reached = False
        self._load_plateau_peak = 0.0
        self._load_plateau_pinned_since = 0.0
        self._plateau_samples.clear()

    def _observe_high_gear_load_plateau(
        self,
        td: Telemetry,
        mode: Mode,
        now: float,
    ) -> None:
        if mode == Mode.OFFROAD:
            mid = self._config.get("offroad_up_mid", 72) / 100
        elif mode == Mode.RACE:
            mid = self._config.get("race_up_mid", 80) / 100
        else:
            self._reset_load_plateau()
            return

        key = (td.car_key, td.gear, mode.value)
        valid_load = (
            not td.is_shifting
            and td.gear >= 3
            and td.throttle >= 0.85
            and td.brake <= 0.05
            and td.rpm_pct >= mid
            and self._driven_wheel_slip(td) <= 0.8
        )
        if not valid_load or self._load_plateau_key != key:
            self._reset_load_plateau()
            if not valid_load:
                return
            self._load_plateau_key = key
            self._load_plateau_since = now

        self._plateau_samples.append((now, td.rpm_pct, td.speed_kmh))
        while self._plateau_samples and now - self._plateau_samples[0][0] > self.PLATEAU_WINDOW_S:
            self._plateau_samples.popleft()

        span = now - self._plateau_samples[0][0]
        if span < self.PLATEAU_MIN_SPAN_S:
            self._load_plateau_reached = False
            return

        _, first_rpm, first_speed = self._plateau_samples[0]
        peak = max(sample[1] for sample in self._plateau_samples)
        trough = min(sample[1] for sample in self._plateau_samples)
        max_speed = max(sample[2] for sample in self._plateau_samples)
        rpm_rate = (td.rpm_pct - first_rpm) / span
        # Growth to the window *maximum*: a rise-then-settle inside the window
        # still proves the car was accelerating and must veto the plateau.
        speed_rate = (max_speed - first_speed) / span
        pinned = (
            peak - trough <= self.PLATEAU_MAX_RPM_SPAN
            and rpm_rate <= self.PLATEAU_MAX_RPM_GROWTH_PCT_S
            and speed_rate <= self.PLATEAU_MAX_SPEED_GROWTH_KMH_S
        )
        if not pinned:
            self._load_plateau_pinned_since = 0.0
            self._load_plateau_reached = False
            return
        if self._load_plateau_pinned_since == 0.0:
            self._load_plateau_pinned_since = now
        self._load_plateau_peak = peak
        if peak >= self.PLATEAU_STRONG_PEAK_PCT:
            self._load_plateau_reached = True
        else:
            self._load_plateau_reached = (
                now - self._load_plateau_pinned_since >= self.PLATEAU_EXTENDED_HOLD_S
            )

    def _observe_gear_stall(self, td: Telemetry, mode: Mode, now: float) -> None:
        """Detect a gear that can no longer reach its WOT upshift target.

        Unlike the load plateau this tolerates slow but real acceleration — the
        question is not "has the car stopped" but "will this gear ever get
        there". It only arms past peak power, so a gear that is still pulling
        through its power band is never cut short.
        """
        bounds = self._upshift_band_bounds(mode)
        if bounds is None or td.gear < 3:
            self._reset_gear_stall()
            return
        peak_power = self._power_curve.peak_power_rpm(td.car_key)
        valid = (
            not td.is_shifting
            and td.throttle >= 0.85
            and td.brake <= 0.05
            and self._driven_wheel_slip(td) <= 0.8
            and peak_power is not None
            and td.rpm_pct >= peak_power
        )
        key = (td.car_key, td.gear, mode.value)
        if not valid or self._gear_stall_key != key:
            self._reset_gear_stall()
            if not valid:
                return
            self._gear_stall_key = key

        self._gear_stall_samples.append((now, td.rpm_pct))
        while (
            self._gear_stall_samples
            and now - self._gear_stall_samples[0][0] > self.GEAR_STALL_WINDOW_S
        ):
            self._gear_stall_samples.popleft()

        span = now - self._gear_stall_samples[0][0]
        if span < self.GEAR_STALL_MIN_SPAN_S:
            self._gear_stall_pct = 0.0
            return

        rpms = [sample[1] for sample in self._gear_stall_samples]
        if max(rpms) - min(rpms) > self.GEAR_STALL_MAX_RPM_SPAN:
            self._gear_stall_pct = 0.0
            return

        target = self._wot_upshift_fallback_base(td, mode)
        gap = target - td.rpm_pct
        if gap <= 0:
            self._gear_stall_pct = 0.0
            return
        rate = (td.rpm_pct - self._gear_stall_samples[0][1]) / span
        eta = gap / rate if rate > 1e-5 else float("inf")
        if eta < self.GEAR_STALL_MIN_ETA_S:
            self._gear_stall_pct = 0.0
            return
        self._gear_stall_pct = max(rpms)

    def _trusted_rev_limiter_pct(self, td: Telemetry) -> float | None:
        nominal = td.engine_max_rpm
        learned = self._rev_limiter.effective_redline(td)
        if nominal <= 0 or learned is None:
            return None
        verified = self._rev_limiter.is_verified(td.car_key)
        min_fraction = (
            self._rev_limiter.MIN_COMMIT_NOMINAL_FRAC
            if verified
            else self._rev_limiter.LEGACY_MIN_COMMIT_NOMINAL_FRAC
        )
        pct = learned / nominal
        if min_fraction <= pct <= 1.0:
            return pct
        return None

    def _upshift_ceiling_pct(self, td: Telemetry, wot_pct: float) -> float | None:
        """Return a confirmed reachable WOT ceiling below the configured point."""
        learned_pct = self._trusted_rev_limiter_pct(td)
        if learned_pct is not None and learned_pct < wot_pct - 0.005:
            return learned_pct

        candidate = self._rev_limiter.candidate_redline(td)
        if candidate is not None and td.engine_max_rpm > 0:
            candidate_pct = candidate / td.engine_max_rpm
            if self._rev_limiter.MIN_COMMIT_NOMINAL_FRAC <= candidate_pct < wot_pct - 0.005:
                return candidate_pct

        # The short-window fallback is intentionally limited to 1st/2nd.
        # In higher gears, ordinary acceleration slows enough to look flat for
        # ten frames (STO logs), long before the engine reaches its limiter.
        if td.gear > 2:
            return None
        if td.throttle < 0.85 or td.brake > 0.05:
            return None
        if td.speed_kmh <= Cfg.MIN_SPEED_KMH:
            return None
        if td.rpm_pct >= wot_pct - 0.015:
            return None
        if len(self._rpm_pct_history) < 10:
            return None
        recent = list(self._rpm_pct_history)[-10:]
        peak = max(recent)
        trough = min(recent)
        if peak < 0.87:
            return None
        if peak >= wot_pct - 0.02:
            return None
        if td.rpm_pct < peak - 0.02:
            return None
        early_avg = sum(recent[:3]) / 3
        late_avg = sum(recent[-3:]) / 3
        if late_avg - early_avg > 0.01:
            return None
        # Tight plateau: shift near the measured ceiling.
        if peak - trough <= 0.025:
            return peak
        # Low-gear speed wall: RPM oscillates but cannot approach WOT (issue logs).
        if td.gear <= 2 and td.speed_kmh >= 40.0 and peak >= 0.855 and peak < wot_pct - 0.04:
            return peak
        return None

    def _upshift_band_bounds(self, mode: Mode) -> tuple[float, float] | None:
        """(wot, mid) upshift fractions for the modes that have a band."""
        if mode == Mode.OFFROAD:
            return (
                self._config.get("offroad_up_wot", 90) / 100,
                self._config.get("offroad_up_mid", 72) / 100,
            )
        if mode == Mode.RACE:
            return (
                self._config.get("race_up_wot", 94) / 100,
                self._config.get("race_up_mid", 80) / 100,
            )
        return None

    def _wot_upshift_fallback_base(self, td: Telemetry, mode: Mode) -> float:
        """WOT upshift fraction from the configured, limiter and plateau evidence."""
        bounds = self._upshift_band_bounds(mode)
        if bounds is None:
            return self._config.get("comfort_up_wot", 82) / 100
        wot, mid = bounds
        high_gear_plateau = self._load_plateau_reached and self._load_plateau_key == (
            td.car_key,
            td.gear,
            mode.value,
        )
        ceiling_pct = self._upshift_ceiling_pct(td, wot)
        if ceiling_pct is not None:
            # A measured fuel cut wins outright: the engine physically cannot
            # go further, wherever the curve puts peak power.
            return min(wot, max(mid, ceiling_pct - 0.01))
        if high_gear_plateau and self._load_plateau_peak > 0.0:
            # The plateau may only shave the target down toward its own
            # confirmed peak — never to the mid threshold on the strength
            # of a road-speed pause alone.
            return min(wot, max(self._wall_evidence_floor(td, mid), self._load_plateau_peak - 0.01))
        return wot

    def _wall_evidence_floor(self, td: Telemetry, mid: float) -> float:
        """Lowest target that road-speed-wall evidence alone may justify.

        A car that stops accelerating below peak power is still pulling — only
        a measured rev ceiling may place the shift point there.
        """
        return max(mid, self._power_curve.peak_power_rpm(td.car_key) or 0.0)

    def _wot_upshift_fallback(self, td: Telemetry, *, mode: Mode | None = None) -> float:
        """WOT upshift RPM fraction for in-band timing and shift advisor."""
        m = mode if mode is not None else self.mode
        base = self._wot_upshift_fallback_base(td, m)
        bounds = self._upshift_band_bounds(m)
        if bounds is None:
            return base
        stalled = self._gear_stall_pct > 0.0 and self._gear_stall_key == (
            td.car_key,
            td.gear,
            m.value,
        )
        if stalled:
            # The stall was armed against the peak-power estimate of the time;
            # that estimate keeps moving, so re-apply it as a floor.
            floor = self._wall_evidence_floor(td, bounds[1])
            return min(base, max(floor, self._gear_stall_pct))
        return base

    def _effective_upshift_pct(
        self,
        td: Telemetry,
        offset: float,
        *,
        mode: Mode | None = None,
    ) -> float:
        """Bound the learned shift point by the configured/reachable fallback.

        The curve may pull the target down toward peak power but never past
        MAX_CURVE_REDUCTION below the fallback, and never below the mode's mid
        threshold — a bad fit must not be able to drop the car out of its
        power band.
        """
        m = mode if mode is not None else self.mode
        fallback = self._wot_upshift_fallback(td, mode=m)
        learned = self._power_curve.optimal_upshift_rpm(
            td,
            fallback=fallback,
            offset=offset,
        )
        bounds = self._upshift_band_bounds(m)
        if bounds is None:
            return min(learned, fallback)
        floor = max(bounds[1], fallback - self.MAX_CURVE_REDUCTION)
        return min(fallback, max(floor, learned))

    def _anti_hunt_upshift_pct(self, td: Telemetry) -> float:
        """Return the effective upshift point used to guard a downshift."""
        offset = 0.07 if self.mode == Mode.OFFROAD else 0.03
        return self._effective_upshift_pct(td, offset)

    def _downshift_would_hunt(self, td: Telemetry, target: int) -> bool:
        """Whether *target* lands inside the effective upshift guard band."""
        car_ratios = self._calibrator.get_ratios(td.car_key)
        if target not in car_ratios or td.engine_max_rpm <= 0:
            return False
        pct_in_target = car_ratios[target] * td.speed_kmh / td.engine_max_rpm
        return pct_in_target >= self._anti_hunt_upshift_pct(td) - 0.08

    def _track_upshift_in_band(
        self,
        td: Telemetry,
        now: float,
        offset: float,
        min_throttle: float = 0.05,
        *,
        downshift_lock_s: float = 1.0,
        traction_floor: float | None = None,
    ) -> bool:
        if td.throttle < min_throttle:
            return False
        if td.brake > 0.05:
            return False
        if now < self._no_upshift_until:
            return False
        if self._turbo_lag_block_upshift(td):
            return False
        if td.speed_kmh <= Cfg.MIN_SPEED_KMH:
            return False
        if (
            traction_floor is not None
            and self._driven_wheel_slip(td) > 1.2
            and not self._race_wheelspin_landing_allowed(td, traction_floor)
        ):
            self._tcu_state = "WHEELSPIN HOLD"
            self._tcu_state_sub = "next gear below power band"
            return True

        target_pct = self._effective_upshift_pct(td, offset)
        if td.rpm_pct < target_pct:
            return False
        return self._shift_up(td, 300, "UPSHIFT", "in band", downshift_lock_s=downshift_lock_s)

    def _should_engine_brake(self, td: Telemetry) -> bool:
        if not self._config.get("feat_engine_brake"):
            return False
        if td.throttle > 0.05 or td.brake > 0.05:
            return False
        if td.gear <= 2 or td.speed_kmh < 40.0:
            return False
        if len(self._speed_history) < 15:
            return False

        old_speed = sum(list(self._speed_history)[:5]) / 5
        new_speed = sum(list(self._speed_history)[-5:]) / 5
        return (new_speed - old_speed) > 2.0

    def _on_climb(self, td: Telemetry) -> bool:
        if td.throttle < 0.30 or td.brake > 0.05 or td.gear <= 1:
            return False
        if len(self._speed_history) < 15:
            return False
        recent = list(self._speed_history)
        old_speed = sum(recent[:5]) / 5
        new_speed = sum(recent[-5:]) / 5
        return (new_speed - old_speed) < -0.5

    # A gear this low in the rev range cannot hold the car: the TCU treats it
    # as a bad gear selection and steps back down. Everything that *chooses* a
    # gear must respect the same floor, otherwise two rules fight each other.
    MISMATCH_RPM_PCT = 0.25
    # Headroom a voluntary (fuel-saving) upshift must leave above that floor.
    # Without it the cruise-efficiency rule pushed Comfort into a gear that the
    # mismatch rule pulled out of ~0.4 s later, once per cruise-eff lock — a
    # stable two-gear oscillation at a constant speed (low-tier cars cruise
    # exactly in that band: gear 5->6 at 55 km/h on a 6-speed close-ratio box).
    CRUISE_EFF_MIN_RPM_PCT = 0.28

    def _min_sensible_speed_for(self, td: Telemetry, gear: int) -> float | None:
        """Road speed at which *gear* sits at the mismatch floor.

        ``None`` means the gearing for that gear is not learned yet: the
        measured RPM is then the only evidence, and guessing a speed from a
        linear formula invented bands the car never actually had (a 6-speed
        with three learned ratios was declared "too tall" at 95 km/h in 6th,
        which made the cruise/mismatch pair hunt all the way from 55 km/h).
        """
        if gear <= 1:
            return 0.0
        ratio_rpm_per_kmh = self._calibrator.get_ratios(td.car_key).get(gear)
        if ratio_rpm_per_kmh and ratio_rpm_per_kmh > 0 and td.engine_max_rpm > 0:
            return td.engine_max_rpm * self.MISMATCH_RPM_PCT / ratio_rpm_per_kmh
        return None

    def _gear_too_tall(self, td: Telemetry, gear: int) -> bool:
        """Whether *gear* at the current road speed is below the usable band."""
        min_speed = self._min_sensible_speed_for(td, gear)
        if min_speed is None:
            # Unlearned gearing: current RPM is ground truth only for the gear
            # the car is actually in.
            return gear == td.gear and td.rpm_pct < self.MISMATCH_RPM_PCT
        return td.speed_kmh < min_speed

    # Driven-wheel slip above this makes road speed worthless as a gearing
    # reference: the engine turns faster than the road. Both the upshift veto
    # and the mismatch rule must stay out of the way while it lasts, otherwise
    # they contradict each other on every launch (1st at 7500 rpm / 25 km/h).
    SLIP_BLIND_PCT = 0.8

    def _upshift_keeps_gear_usable(self, td: Telemetry) -> bool:
        """Project the *next* gear and reject upshifts that land below the floor.

        The projection is taken from engine RPM scaled by the gear step, not
        from road speed: under wheelspin the two disagree by 2x and only the
        RPM-based number describes where the engine will actually land.
        """
        target = td.gear + 1
        ratios = self._calibrator.get_ratios(td.car_key)
        current_ratio = ratios.get(td.gear)
        target_ratio = ratios.get(target)
        if current_ratio and target_ratio and current_ratio > 0:
            projected_pct = td.rpm_pct * target_ratio / current_ratio
            return projected_pct >= self.CRUISE_EFF_MIN_RPM_PCT
        projected = self._calibrator.project_rpm_after_shift(td, target)
        if projected is not None and td.engine_max_rpm > 0:
            return projected / td.engine_max_rpm >= self.CRUISE_EFF_MIN_RPM_PCT
        return True

    def _mismatch_evidence_valid(self, td: Telemetry) -> bool:
        """Road speed is only evidence of gearing while the tyres are hooked up."""
        return self._driven_wheel_slip(td) <= self.SLIP_BLIND_PCT

    # A traction-save upshift lands well below the normal downshift floor by
    # construction (that is the whole point: less torque at the tyre). Judging
    # it with that same floor pulls the gear straight back, the lower gear
    # spins the tyre again, and the box oscillates every ~1.5 s on loose
    # ground. So for a few seconds after such an upshift the gear is only
    # dropped when the engine is genuinely bogging, not merely below the band.
    TRACTION_HOLD_S = 4.0
    # Only a genuine bog is allowed to undo a traction upshift. 42% was too
    # tight for a launch: 1st->2nd out of a spinning start can land at ~30% by
    # construction (the gear exists precisely to shed torque), and dropping it
    # there put the car back on the spinning tyre — the 1-2-1 report.
    TRACTION_HOLD_RPM = 0.25

    def _traction_hold_floor(self, td: Telemetry, floor: float) -> float:
        if self._traction_hold_until <= time.time():
            return floor
        if td.gear != self._traction_hold_gear:
            return floor
        return min(floor, self.TRACTION_HOLD_RPM)

    def _traction_blind(self, td: Telemetry) -> bool:
        """True when the driven tyre is spinning faster than the road.

        Engine RPM then says nothing about the gear: the wheel is not rolling
        with the car, so "RPM is low, drop a gear" is a guess. On a loose
        surface that guess is also self-fulfilling — the lower gear spins the
        tyre again, the spin triggers the traction upshift, and the box trades
        the same two gears for as long as the driver holds the throttle.
        """
        return self._driven_wheel_slip(td) > self.SLIP_BLIND_PCT

    @staticmethod
    def _turbo_target(td: Telemetry) -> float:
        """Return boost demand on the normalized scale used by `_turbo_bar`."""
        if 0.01 < td.boost_raw < 5.0:
            return min(td.boost_raw, 1.8)
        estimate = td.throttle * td.rpm_pct * 1.8
        return max(0.0, min(estimate, 1.8))

    def _turbo_lag_block_upshift(self, td: Telemetry) -> bool:
        if not self._config.get("feat_turbo_compensate"):
            return False
        target = self._turbo_target(td)
        if target < 0.3 or td.throttle < 0.50:
            return False
        if td.rpm_pct > 0.85:
            return False
        return self._turbo_bar < target * 0.7

    def _update_turbo(self, td: Telemetry, dt: float):
        target = self._turbo_target(td)
        if target > self._turbo_bar:
            self._turbo_bar += 3.5 * dt * (target - self._turbo_bar)
        else:
            self._turbo_bar -= 4.2 * dt * (self._turbo_bar - target)
        self._turbo_bar = max(0.0, min(self._turbo_bar, 1.8))

    def _update_attitude(self, td: Telemetry):
        speed = td.speed_effective_ms
        if speed < 5.0:
            self._attitude = "NEUTRAL"
            self._attitude_sub = "low speed"
            self._grip_usage = 0.0
            return

        lat_g = abs(self._g_lat)
        self._grip_usage = min(1.0, lat_g / 1.2)
        yaw_abs = abs(td.ang_vel_z)

        if lat_g < 0.3 and yaw_abs < 0.1:
            self._attitude = "NEUTRAL"
            self._attitude_sub = "straight or gentle"
        elif lat_g > 1.0 and yaw_abs > 0.5:
            self._attitude = "OVER"
            self._attitude_sub = "oversteering"
        elif lat_g > 0.6 and yaw_abs < 0.2:
            self._attitude = "UNDER"
            self._attitude_sub = "understeering"
        else:
            self._attitude = "NEUTRAL"
            self._attitude_sub = "grip ok"

    def _compute_shift_advisor(self, td: Telemetry):
        thr = td.throttle
        base_mode = self._last_auto_mode

        if base_mode == Mode.RACE:
            up_pct = self._effective_upshift_pct(td, 0.03, mode=base_mode)
        elif base_mode == Mode.OFFROAD:
            up_pct = self._effective_upshift_pct(td, 0.07, mode=base_mode)
        elif base_mode == Mode.DRIFT:
            up_pct = self._config.get("drift_up", 92) / 100
        else:
            up_pct = self._curve(
                thr,
                self._config.get("comfort_up_idle", 40) / 100,
                self._config.get("comfort_up_mid", 58) / 100,
                self._config.get("comfort_up_wot", 82) / 100,
            )

        if td.rpm_pct >= up_pct and td.speed_kmh > Cfg.MIN_SPEED_KMH:
            self._shift_hint = f"↑ UP to {td.gear + 1}"
            self._shift_advice = "up"
        elif td.rpm_pct < 0.30 and td.gear > 2 and thr > 0.30:
            self._shift_hint = f"↓ DOWN to {td.gear - 1}"
            self._shift_advice = "down"
        elif td.brake > 0.50 and td.rpm_pct < 0.40 and td.gear > 1:
            self._shift_hint = f"↓ DOWN to {td.gear - 1} (brake)"
            self._shift_advice = "down"
        else:
            self._shift_hint = ""
            self._shift_advice = ""

    def _launch_control(self, td: Telemetry, now: float) -> bool:
        is_stationary = td.speed_effective_ms < 3.0
        if is_stationary and td.gear == 1 and td.brake > 0.30 and td.throttle > 0.70:
            if not self._launch_armed:
                self._launch_armed = True
                self._no_upshift_until = now + 999
            self._tcu_state = "LAUNCH ARMED"
            self._tcu_state_sub = "release brake — hold throttle"
            return True

        if self._launch_armed and is_stationary and td.brake < 0.10 and td.throttle > 0.70:
            self._launch_armed = False
            self._no_upshift_until = 0.0
            self._tcu_state = "LAUNCHING !"
            self._tcu_state_sub = "full send"
            self._lock_until = now + 0.3
            return True

        if self._launch_armed and (td.throttle < 0.40 or td.speed_kmh > 5.0):
            self._launch_armed = False
            self._no_upshift_until = 0.0
        return False

    def _blocked_by_transient(self) -> str | None:
        if self._config.get("feat_airtime_lock"):
            if self._airtime.is_airborne:
                return "AIRBORNE"
            if self._airtime.is_unweighted:
                return "UNWEIGHTED"
        if self._config.get("feat_transient_lock") and self._yaw_transient.is_blocking:
            return "CORRECTING"
        return None

    def _target_gear_for_braking(
        self, td: Telemetry, speed_override: float | None = None
    ) -> int | None:
        car_ratios = self._calibrator.get_ratios(td.car_key)
        if not car_ratios:
            return None
        speed = speed_override if speed_override is not None else td.speed_kmh
        if speed < 10.0:
            return 1

        peak_torque = self._power_curve.peak_torque_rpm(td.car_key)
        peak_power = self._power_curve.peak_power_rpm(td.car_key)
        if peak_torque is None or peak_power is None:
            target_rpm = td.engine_max_rpm * 0.70
        else:
            peak_power = max(peak_power, peak_torque)
            target_pct = peak_torque + (peak_power - peak_torque) * 0.6
            target_rpm = td.engine_max_rpm * target_pct

        best_gear = td.gear
        best_diff = float("inf")
        for gear, ratio in car_ratios.items():
            if gear < 1 or gear > 10:
                continue
            rpm_at_gear = ratio * speed
            if rpm_at_gear > self._rev_ceiling(td) * 0.95:
                continue
            diff = abs(rpm_at_gear - target_rpm)
            if diff < best_diff:
                best_diff = diff
                best_gear = gear
        return min(best_gear, td.gear)

    def _target_gear_for_power(self, td: Telemetry) -> int | None:
        """Pick the lowest gear that lands in the power band without over-rev,
        for power-demand downshifts. Aims between peak torque and peak power
        (torque side), falls back to 72% of redline with no curve data."""
        car_ratios = self._calibrator.get_ratios(td.car_key)
        if not car_ratios:
            return None
        speed = td.speed_kmh
        if speed < 10.0:
            return None

        peak_torque = self._power_curve.peak_torque_rpm(td.car_key)
        peak_power = self._power_curve.peak_power_rpm(td.car_key)
        if peak_torque is None or peak_power is None:
            target_pct = 0.72
        else:
            peak_power = max(peak_power, peak_torque)
            target_pct = peak_torque + (peak_power - peak_torque) * 0.45
        target_rpm = td.engine_max_rpm * target_pct
        rev_ceiling = self._rev_ceiling(td) * min(Cfg.OVER_REV_LIMIT, 0.98)

        best_gear = td.gear
        best_diff = float("inf")
        for gear, ratio in car_ratios.items():
            if gear < 1 or gear >= td.gear:
                continue
            rpm_at_gear = ratio * speed
            if rpm_at_gear > rev_ceiling:
                continue
            diff = abs(rpm_at_gear - target_rpm)
            if diff < best_diff:
                best_diff = diff
                best_gear = gear
        return best_gear if best_gear < td.gear else None

    def _track_power_demand_downshift(
        self,
        td: Telemetry,
        now: float,
        *,
        min_throttle: float = 0.68,
        target_floor: float = 0.60,
        lock_ms: int = 320,
        cascade_lock_s: float = 0.32,
    ) -> bool:
        """Race power-demand downshift: heavy throttle, low revs, not braking
        and not climbing-only. Returns to the power band on corner exit or a
        sudden floor-it from a tall cruising gear, without waiting for a hill."""
        if td.gear <= 2 or td.brake >= 0.08 or td.speed_kmh <= 25.0:
            return False
        if self._traction_blind(td):
            # More wheel torque cannot cure wheelspin. Hold the current gear
            # until grip returns instead of starting another hunt cycle.
            return False

        thr_gate = min_throttle
        # Just after a hard stop, a lighter throttle still means corner-exit
        # acceleration — drop the bar so the gear is ready.
        if (now - self._last_hard_brake_time) < 2.0:
            thr_gate = min(thr_gate, 0.45)
        if td.throttle < thr_gate:
            return False

        peak_torque = self._power_curve.peak_torque_rpm(td.car_key)
        if peak_torque is not None:
            threshold = max(0.58, peak_torque - 0.05)
        else:
            threshold = target_floor
        threshold = self._traction_hold_floor(td, threshold)
        if td.rpm_pct >= threshold:
            return False

        target = self._target_gear_for_power(td)
        if target is None:
            return False

        # Anti-hunting guard: if the target gear would land us at or above the
        # upshift threshold (within an 8% hysteresis buffer), the downshift would
        # immediately trigger a re-upshift and create gear hunting.
        if self._downshift_would_hunt(td, target):
            return False

        # Allow at most a double-down so we don't stack inputs on one demand.
        if target <= td.gear - 2 and td.gear >= 4:
            if self._shift_down_double(td, lock_ms, max(target, td.gear - 2)):
                self._no_upshift_until = now + 0.5
                return True

        sub = f"→{target}" if target < td.gear - 1 else "demand power"
        if not self._shift_down(td, lock_ms, "RACE POWER DOWN", sub, cascade_lock_s=cascade_lock_s):
            return False
        self._no_upshift_until = now + 0.4
        return True

    def _landing_recovery_downshift(self, td: Telemetry, now: float) -> bool:
        """Pull a gear right after touchdown when the car landed in too tall a
        gear to be back on power. Brake-side defers to the braking target."""
        if td.gear <= 1 or td.speed_kmh <= 20.0:
            return False
        ramping = self._throttle_ramp_up() > 0.30
        if td.throttle <= 0.35 and not ramping:
            return False

        peak_torque = self._power_curve.peak_torque_rpm(td.car_key)
        if peak_torque is not None:
            target_floor = max(0.55, peak_torque - 0.03)
        else:
            target_floor = 0.62
        if td.rpm_pct >= target_floor:
            return False

        if td.brake > 0.25:
            return self._track_brake_down(td, now, brake_thr=0.20, lock_ms=260)

        target = self._target_gear_for_power(td)
        sub = f"→{target}" if target is not None and target < td.gear else "recover"
        if not self._shift_down(td, 280, "LANDING DOWN", sub, cascade_lock_s=0.30):
            return False
        return True

    def _track_coast_downshift(self, td: Telemetry, now: float, coast_rpm: float) -> bool:
        """Sporty-mode coast / over-gear recovery. With no throttle and no
        brake — the state a car is left in after a crash, a spin, or just
        lifting into a corner — none of the demand-driven downshifts fire, so
        a too-tall gear would sit there bogging until the driver gets back on
        the throttle. Step down one gear at a time whenever revs fall below
        the coast floor, keeping a usable gear ready. Over-rev stays guarded
        inside :meth:`_shift_down`."""
        if td.gear <= 1 or td.speed_kmh <= Cfg.MIN_SPEED_KMH:
            return False
        if td.throttle > 0.05 or td.brake > 0.05:
            return False
        if td.rpm_pct >= coast_rpm:
            return False
        if not self._shift_down(td, 400, "COAST DOWN", "engine brake"):
            return False
        self._no_upshift_until = now + 0.3
        return True

    DESCENT_WINDOW_S = 1.0
    DESCENT_MIN_SPAN_S = 0.8
    DESCENT_MIN_SPEED_GAIN_KMH_S = 2.0
    DESCENT_MAX_RPM_PCT = 0.55

    def _track_descent_downshift(self, td: Telemetry, now: float) -> bool:
        """Race/Offroad engine-braking recovery on a sustained descent.

        The coast path requires zero pedals *and* RPM below the coast floor
        (~30%), but gravity normally keeps downhill RPM above that and light
        maintenance throttle/brake disables it entirely — leaving no Race
        branch that ever selects a descent gear. Detect the descent from a
        time-normalized window of low driver demand plus clearly increasing
        speed and step down one gear at a time; the exact-target over-rev
        guard inside :meth:`_shift_down` still applies."""
        if not self._config.get("feat_engine_brake"):
            self._descent_samples.clear()
            return False
        if td.gear <= 2 or td.speed_kmh < 40.0 or td.throttle > 0.15 or td.brake > 0.15:
            self._descent_samples.clear()
            return False

        self._descent_samples.append((now, td.speed_kmh))
        while self._descent_samples and now - self._descent_samples[0][0] > self.DESCENT_WINDOW_S:
            self._descent_samples.popleft()
        first_t, first_speed = self._descent_samples[0]
        span = now - first_t
        if span < self.DESCENT_MIN_SPAN_S:
            return False
        if (td.speed_kmh - first_speed) / span < self.DESCENT_MIN_SPEED_GAIN_KMH_S:
            return False
        if td.rpm_pct >= self.DESCENT_MAX_RPM_PCT:
            # Already turning fast enough for meaningful engine braking.
            return False
        if self._downshift_would_hunt(td, td.gear - 1):
            return False
        if not self._shift_down(td, 450, "ENGINE BRAKE", "descent"):
            return False
        self._no_upshift_until = now + 1.0
        return True

    def _is_spinning_not_traction(self, td: Telemetry) -> bool:
        if td.rear_slip < 1.2:
            return False
        if td.rpm_pct < 0.65:
            return False
        if len(self._speed_history) < 10:
            return False
        recent = list(self._speed_history)[-10:]
        old = sum(recent[:3]) / 3
        new = sum(recent[-3:]) / 3
        return (new - old) < 0.5

    def _mode_comfort(self, td: Telemetry, now: float):
        thr = td.throttle
        sporty = self._config.get("feat_drive_style") and self._drive_style.regime in (
            "ADAPTIVE",
            "SPORT",
        )
        brake_thr = self._config.get("brake_thr", 35) / 100 * (0.9 if sporty else 1.0)
        kd_pedal = self._config.get("kickdown_pedal", 78) / 100
        kd_rpm = self._config.get("kickdown_rpm", 50) / 100
        coast_rpm = self._config.get("coast_down_rpm", 28) / 100

        if (
            td.current_rpm < Cfg.ANTI_STALL_RPM
            and td.gear > 1
            and thr < 0.10
            and td.speed_kmh < 20.0
        ):
            self._shift_down(td, 350, "ANTI-STALL", "engine save")
            return

        if sporty:
            blocker = self._blocked_by_transient()
            if blocker is not None:
                self._tcu_state = blocker
                self._tcu_state_sub = "adaptive — hold"
                return

        brake_spd = 30.0 if sporty else 35.0
        if self._should_brake_downshift(td, brake_thr) and td.gear > 1 and td.speed_kmh > brake_spd:
            self._shift_down(
                td,
                280 if sporty else 300,
                "BRAKE DOWN",
                "" if sporty else ("panic brake" if self._config.get("feat_brake_curve") else ""),
            )
            self._no_upshift_until = now + (0.8 if sporty else 1.0)
            return

        ramp = self._throttle_ramp_up()
        if (
            ramp > (0.40 if sporty else 0.50)
            and thr > (0.70 if sporty else 0.80)
            and td.rpm_pct < (0.70 if sporty else 0.65)
            and td.gear > (1 if sporty else 2)
            and td.speed_kmh > (30.0 if sporty else 40.0)
            and now >= self._no_predictive_until
        ):
            self._shift_down(
                td,
                400 if sporty else 450,
                "PREDICTIVE",
                "stomp" if sporty else "hard accel",
            )
            self._no_upshift_until = now + (1.0 if sporty else 1.2)
            return

        kd_thr = self._kickdown_pedal_threshold(td, kd_pedal)
        if thr >= kd_thr and td.rpm_pct < kd_rpm and td.gear > 2:
            self._shift_down(td, 500, "KICKDOWN", "" if sporty else "demand power")
            self._no_upshift_until = now + 1.5
            return

        if self._wheelspin_upshift_now(td) and td.speed_kmh > 15.0:
            self._shift_up(td, 400, "WHEELSPIN", "traction save", require_usable_gear=False)
            return

        if self._should_engine_brake(td):
            self._shift_down(td, 500 if sporty else 600, "ENGINE BRAKE", "descent")
            self._no_upshift_until = now + (1.5 if sporty else 2.0)
            return

        if (
            thr > 0.20
            and td.brake < 0.05
            and now >= self._no_upshift_until
            and not self._turbo_lag_block_upshift(td)
        ):
            if sporty:
                up_pct = self._curve(
                    thr,
                    self._config.get("dynamic_up_idle", 42) / 100,
                    self._config.get("dynamic_up_mid", 58) / 100,
                    self._config.get("dynamic_up_wot", 82) / 100,
                )
            else:
                up_pct = self._curve(
                    thr,
                    self._config.get("comfort_up_idle", 40) / 100,
                    self._config.get("comfort_up_mid", 58) / 100,
                    self._config.get("comfort_up_wot", 82) / 100,
                )
            if td.rpm_pct >= up_pct:
                self._shift_up(td, 350, "UPSHIFT", "cruise" if sporty else "accelerating")
                return

        if (
            not sporty
            and thr > 0.05
            and thr < 0.55
            and td.brake < 0.05
            and td.gear >= 3
            and self._speed_stable(3.0)
            and td.rpm_pct > 0.30
            and abs(td.ang_vel_z) < 0.15
        ):
            self._shift_up(td, 2500, "CRUISE EFF", "saving fuel")
            return

        if (
            not sporty
            and thr < 0.05
            and td.brake < 0.05
            and td.rpm_pct < coast_rpm
            and td.gear > 1
            and td.speed_kmh > 50.0
            and abs(td.ang_vel_z) < 0.20
        ):
            self._shift_down(td, 400, "COAST DOWN", "engine brake")
            return

        self._tcu_state = "CRUISING"
        self._tcu_state_sub = "adaptive" if sporty else ""

    def _mode_race(self, td: Telemetry, now: float):
        thr = td.throttle
        brake_thr = self._config.get("brake_thr", 35) / 100 * 0.6

        if (
            td.current_rpm < Cfg.ANTI_STALL_RPM
            and td.gear > 1
            and thr < 0.10
            and td.speed_kmh < 20.0
        ):
            self._shift_down(td, 350, "ANTI-STALL", "engine save")
            return

        blocker = self._blocked_by_transient()
        if blocker is not None:
            self._tcu_state = blocker
            self._tcu_state_sub = "holding decisions"
            return

        if self._landing_recovery_until > now:
            self._tcu_state = "LANDING"
            self._tcu_state_sub = "recovering power"
            if self._landing_recovery_downshift(td, now):
                return

        if self._track_brake_down(td, now, brake_thr, lock_ms=250):
            return

        power_thr = self._config.get("race_power_thr", 68) / 100
        power_floor = self._config.get("race_power_floor", 60) / 100
        if self._track_power_demand_downshift(
            td, now, min_throttle=power_thr, target_floor=power_floor
        ):
            return

        coast_rpm = self._config.get("race_coast_rpm", 30) / 100
        if self._track_coast_downshift(td, now, coast_rpm):
            return

        if self._track_descent_downshift(td, now):
            return

        if (
            self._wheelspin_upshift_now(td)
            and td.speed_kmh > 15.0
            and self._race_wheelspin_landing_allowed(td, power_floor)
        ):
            self._shift_up(
                td, 400, "WHEELSPIN", "traction save", downshift_lock_s=0.5,
                require_usable_gear=False,
            )
            return

        if self._track_out_of_band_kickdown(td, now, climb_only=True):
            return

        cruise_quiet = self._config.get("feat_drive_style") and self._drive_style.regime == "CRUISE"
        up_offset = 0.0 if cruise_quiet else 0.03
        if self._track_upshift_in_band(
            td,
            now,
            offset=up_offset,
            downshift_lock_s=0.5,
            traction_floor=power_floor,
        ):
            return

        self._tcu_state = "RACE"
        self._tcu_state_sub = "cruise" if cruise_quiet else "in band"

    def _mode_drift(self, td: Telemetry, now: float):
        if td.speed_kmh < 30.0:
            self._tcu_state = "DRIFT"
            self._tcu_state_sub = "low speed"
            return
        if td.rpm_pct < 0.20 and td.gear > 1:
            self._shift_down(td, 350, "DRIFT HOLD", "save engine")
            return
        if td.rpm_pct < self._config.get("drift_down", 65) / 100 and td.gear > 1:
            self._shift_down(td, 300, "DRIFT HOLD", "rpm low")
            return
        if td.rpm_pct >= self._config.get("drift_up", 92) / 100:
            self._shift_up(td, 300, "DRIFT HOLD", "limiter")
            return
        self._tcu_state = "DRIFT HOLD"
        self._tcu_state_sub = "in power band"

    def _mode_offroad(self, td: Telemetry, now: float):
        thr = td.throttle
        brake_thr = self._config.get("brake_thr", 35) / 100

        if (
            td.current_rpm < Cfg.ANTI_STALL_RPM * 1.2
            and td.gear > 1
            and thr < 0.10
            and td.speed_kmh < 25.0
        ):
            self._shift_down(td, 400, "ANTI-STALL", "save engine")
            return

        blocker = self._blocked_by_transient()
        if blocker is not None:
            self._tcu_state = blocker
            self._tcu_state_sub = "offroad — hold"
            return

        if self._landing_recovery_until > now:
            self._tcu_state = "LANDING"
            self._tcu_state_sub = "recovering power"
            if self._landing_recovery_downshift(td, now):
                return

        if self._track_brake_down(td, now, brake_thr, lock_ms=300):
            return

        if (
            self._wheelspin_upshift_now(td)
            and td.speed_kmh > 15.0
            and not self._is_spinning_not_traction(td)
        ):
            self._shift_up(
                td, 400, "WHEELSPIN", "lose grip", downshift_lock_s=1.5,
                require_usable_gear=False,
            )
            return

        down_rpm = self._traction_hold_floor(
            td, self._config.get("offroad_down_rpm", 55) / 100
        )
        if (
            thr >= 0.40
            and td.rpm_pct < down_rpm
            and td.gear > 1
            and td.speed_kmh > 8.0
            and self._traction_blind(td)
        ):
            # Spinning: the gear is not too tall, the tyre is. Dropping a gear
            # adds torque the tyre cannot use and re-arms the traction upshift.
            self._tcu_state = "OFFROAD"
            self._tcu_state_sub = "spinning — hold gear"
            return
        if thr >= 0.40 and td.rpm_pct < down_rpm and td.gear > 1 and td.speed_kmh > 8.0:
            if self._downshift_would_hunt(td, td.gear - 1):
                self._tcu_state = "OFFROAD"
                self._tcu_state_sub = "hold gear — near upshift"
                return
            self._shift_down(td, 450, "TORQUE DOWN", "climbing")
            self._no_upshift_until = now + 1.5
            return

        coast_rpm = self._config.get("offroad_coast_rpm", 32) / 100
        if self._track_coast_downshift(td, now, coast_rpm):
            return

        if self._track_descent_downshift(td, now):
            return

        if self._track_out_of_band_kickdown(td, now):
            return

        if self._track_upshift_in_band(td, now, offset=0.07, min_throttle=0.20):
            return

        self._tcu_state = "OFFROAD"
        self._tcu_state_sub = "torque ready"

    def _push_fusion_logger(self, td: Telemetry):
        if self._config.get("feat_fusion_logger"):
            self._fusion_logger.push(td, self.snapshot(td))

    def trigger_fusion_snapshot(self, reason: str):
        if self._config.get("feat_fusion_logger"):
            self._fusion_logger.trigger_snapshot(reason)

    def dump_fusion_snapshot(self, reason: str) -> str | None:
        return self._fusion_logger.dump_snapshot(reason)
