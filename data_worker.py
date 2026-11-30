import os
import re
import math
import time
import csv
import threading
import collections
from PySide6.QtCore import QObject, Signal, Slot, QMutex, QMutexLocker, QTimer
from logging_config import get_logger
from pid_controller import PIDController, RampGenerator
from test_engine import TestEngine, TestMethod, EngineState
from settings import get_setting
from machine_config import MCfg

# Pre-compiled pattern for the tagged serial format: LOAD:±xxx.xx,DISP:±xxx.xx
# Load value is in Newtons (N) — no unit conversion required.
# Displacement value is in millimetres (mm) — no unit conversion required.
_LOAD_DISP_RE = re.compile(
    r"LOAD:\s*([+-]?\d+\.?\d*).*?DISP:\s*([+-]?\d+\.?\d*)",
    re.IGNORECASE
)

logger = get_logger(__name__)

class CSVWriter(QObject):
    """Streams data rows to CSV file in real-time during recording."""
    def __init__(self):
        super().__init__()
        self.csv_file = None
        self.csv_writer_obj = None
        self.is_open = False
        self.rows_written = 0

    def open_file(self, path, headers):
        try:
            self.csv_file = open(path, 'w', newline='', encoding='utf-8')
            self.csv_writer_obj = csv.writer(self.csv_file)
            self.csv_writer_obj.writerow(headers)
            self.csv_file.flush()
            self.is_open = True
            self.rows_written = 0
            logger.info("CSV file opened: %s", path)
            return True
        except Exception as e:
            logger.error("CSV Writer Error opening file: %s", e)
            return False

    def write_row(self, row_data):
        if not self.is_open or self.csv_writer_obj is None:
            return False
        try:
            self.csv_writer_obj.writerow(row_data)
            self.csv_file.flush()
            self.rows_written += 1
            return True
        except Exception as e:
            logger.error("CSV Writer Error writing row: %s", e)
            return False

    def close_file(self):
        if self.is_open and self.csv_file:
            try:
                self.csv_file.close()
                self.is_open = False
                logger.info("CSV file closed successfully")
            except Exception as e:
                logger.error("CSV Writer Error closing file: %s", e)


class DataWorker(QObject):
    # --- Live sensor signals ---
    ui_update = Signal(dict)
    plot_update = Signal(dict)
    break_detected_stop = Signal(str)
    overload_detected = Signal(str)
    request_image_save = Signal(str)
    recording_error = Signal(str)
    preload_finished = Signal()
    encoder_updated = Signal(int)

    # --- Test engine signals ---
    test_state_changed = Signal(str)
    test_phase_changed = Signal(str, int)
    test_complete = Signal(dict)
    test_aborted = Signal(str)
    pid_status_update = Signal(dict)
    phase_progress_update = Signal(float)

    # --- Force Control signals ---
    force_control_state_changed = Signal(str)   # FC_IDLE / FC_RAMPING / FC_HOLDING / FC_RETURNING / FC_STOPPED
    force_control_status_update = Signal(dict)  # setpoint, actual, error, velocity_cmd

    # --- Strain Control signals ---
    strain_control_state_changed = Signal(str)  # SC_IDLE / SC_RAMPING / SC_HOLDING / SC_RETURNING
    strain_control_status_update = Signal(dict) # setpoint_pct, actual_pct, error_pct, gauge_length_mm

    def __init__(self, serial_handler):
        super().__init__()
        self.serial = serial_handler

        self._uni_load_filtered = 0.0
        self._uni_disp_filtered = 0.0
        self._uni_load_offset = 0.0
        self._uni_disp_offset = 0.0

        self._is_recording = False
        self._start_time = 0.0
        self.csv_writer = None
        self._images_dir = ""

        self.last_ui_update = 0.0
        self.last_plot_update = 0.0
        self._last_pid_update = 0.0

        self._time_data = []
        self._load_data = []
        self._disp_data = []
        
        self._uni_med_buf = collections.deque(maxlen=3)

        self._break_detection_enabled = False
        self._break_drop_threshold = 1000.0
        self._peak_load = 0.0
        self._break_persist_count_uni = 0

        self._sampling_rate = 4
        self._rec_thread = None
        self._break_mutex = QMutex()
        self._plot_lock = threading.Lock()
        self._rec_state_lock = threading.Lock()
        self._max_plot_buffer_size = 10000

        self._has_valid_frame = False
        self._preload_active = False
        self._preload_target = 0.0
        self._preload_mode = "ge"  # "ge" (>= target), "le" (<= target), "abs_ge" (abs >= target)
        self._freeze_plots = False
        self._overload_fired = False

        # Non-blocking STOP retry timer (guards against single-frame RS-485 bus collisions)
        self._stop_retry_remaining = 0
        self._stop_retry_timer = QTimer(self)
        self._stop_retry_timer.setInterval(60)
        self._stop_retry_timer.timeout.connect(self._on_stop_retry_timeout)

        # --- New control structures ---
        self._pid_force = PIDController(
            kp=get_setting("pid_force_kp", 0.5),
            ki=get_setting("pid_force_ki", 0.05),
            kd=get_setting("pid_force_kd", 0.01),
            out_min=MCfg.motor_min_rpm(),
            out_max=MCfg.motor_max_rpm()
        )
        self._pid_disp = PIDController(
            kp=get_setting("pid_disp_kp", 1.0),
            ki=get_setting("pid_disp_ki", 0.1),
            kd=get_setting("pid_disp_kd", 0.005),
            out_min=MCfg.motor_min_rpm(),
            out_max=MCfg.motor_max_rpm()
        )
        self._ramp_gen = RampGenerator()

        # --- Force Control state machine ---
        # Uses a dedicated PID and RampGenerator so it never conflicts with TestEngine.
        self._fc_pid = PIDController(
            kp=get_setting("pid_force_kp", 0.5),
            ki=get_setting("pid_force_ki", 0.05),
            kd=get_setting("pid_force_kd", 0.01),
            out_min=MCfg.motor_min_rpm(),
            out_max=MCfg.motor_max_rpm()
        )
        self._fc_ramp = RampGenerator()

        # FC state: FC_IDLE | FC_RAMPING | FC_HOLDING | FC_RETURNING | FC_STOPPED
        self._fc_state = "FC_IDLE"
        self._fc_target_n = 0.0
        self._fc_hold_enabled = False
        self._fc_hold_duration_s = 0.0    # 0 = hold indefinitely
        self._fc_hold_start_time: float | None = None
        self._fc_use_limits = False
        self._fc_upper_n = MCfg.load_cell_capacity_n()
        self._fc_lower_n = MCfg.load_cell_min_n()
        self._fc_return_rate_ns = get_setting("fc_default_return_rate_n_per_min", 6000.0) / 60.0
        self._fc_use_target = True
        self._fc_ramp_end_time: float | None = None
        self._last_fc_status_update = 0.0
        self._last_fc_vel_cmd = 0.0

        # --- Strain Control state machine ---
        # Operates in displacement (mm) space internally; UI displays percent strain.
        # Uses a dedicated PID/ramp — never conflicts with FC or TestEngine.
        self._sc_pid = PIDController(
            kp=get_setting("pid_disp_kp", 1.0),
            ki=get_setting("pid_disp_ki", 0.1),
            kd=get_setting("pid_disp_kd", 0.005),
            out_min=MCfg.motor_min_rpm(),
            out_max=MCfg.motor_max_rpm()
        )
        self._sc_ramp = RampGenerator()

        # SC state: SC_IDLE | SC_RAMPING | SC_HOLDING | SC_RETURNING
        self._sc_state = "SC_IDLE"
        self._sc_gauge_length_mm = 50.0          # updated before each ramp start
        self._sc_target_pct = 0.0
        self._sc_hold_enabled = False
        self._sc_hold_duration_s = 0.0           # 0 = hold indefinitely
        self._sc_hold_start_time: float | None = None
        self._sc_use_limits = False
        self._sc_upper_pct = 100.0
        self._sc_lower_pct = -100.0
        self._sc_return_rate_mms = MCfg.default_return_speed_mm_per_min() / 60.0
        self._sc_use_target = True
        self._sc_ramp_end_time: float | None = None
        self._last_sc_status_update = 0.0
        
        # We pass self._pid_force by default, but TestEngine tick inside process_line will be bypassed
        # and instead we'll tick PID here as requested. Let's adapt test_engine interaction slightly.
        self._test_engine = TestEngine(self._pid_force, self._ramp_gen, self.serial)
        
        # Wire TestEngine callbacks to our signals
        self._test_engine.on_phase_start = self._on_phase_start
        self._test_engine.on_phase_complete = self._on_phase_complete
        self._test_engine.on_test_complete = self._on_test_complete
        self._test_engine.on_abort = self._on_test_aborted

    def _on_phase_start(self, phase):
        self._pid_disp.reset()
        self.test_phase_changed.emit(phase.name, self._test_engine.current_phase_idx)
        self.test_state_changed.emit(self._test_engine.state)

    def _on_phase_complete(self, phase):
        """Called by TestEngine when the current phase exit condition is met."""
        logger.info("Phase complete: %s", phase.name)
        self.test_state_changed.emit(EngineState.PHASE_COMPLETE)

    def _on_test_complete(self):
        self.test_state_changed.emit(self._test_engine.state)
        with self._plot_lock:
            peak_disp = max(self._disp_data) if self._disp_data else 0.0
        self.test_complete.emit({
            "peak_load": self._peak_load,
            "peak_disp": peak_disp,
            "break_detected": self._break_persist_count_uni >= 10
        })

    def _on_test_aborted(self, reason):
        self.test_state_changed.emit(self._test_engine.state)
        self.test_aborted.emit(reason)

    @Slot(object)
    def load_test_method(self, method: TestMethod):
        self._test_engine.load_method(method)
        self.test_state_changed.emit(self._test_engine.state)

    @Slot()
    def start_test(self):
        if not self.serial.is_connected():
            logger.warning("TestEngine: Cannot start — serial not connected.")
            return
        if not self._has_valid_frame:
            logger.warning("TestEngine: Cannot start — no valid sensor frame received yet.")
            return
        if self._overload_fired:
            logger.warning("TestEngine: Cannot start — load safety latch is active.")
            return
        if self._preload_active or self._fc_state != "FC_IDLE" or self._sc_state != "SC_IDLE":
            logger.warning("TestEngine: Cannot start — another control mode is active.")
            return
        self._cancel_stop_retries()
        current_load = self._uni_load_filtered - self._uni_load_offset
        current_disp = self._uni_disp_filtered - self._uni_disp_offset

        self._test_engine.start_test(current_load, current_disp)
        if self._test_engine.state == EngineState.RUNNING:
            self.test_state_changed.emit(EngineState.RUNNING)

    @Slot()
    def abort_test(self):
        self._test_engine.abort("Manual Stop")

    @Slot(str)
    def process_line(self, line):
        current_time = time.perf_counter()

        try:
            # --- Encoder Data ---
            if line.startswith("E:"):
                try:
                    pos = int(line[2:].strip())
                    self.encoder_updated.emit(pos)
                except ValueError:
                    pass
                return

            # --- Overload Detection ---
            if line.startswith("OVERLOAD:") or line.startswith("KILLSWITCH"):
                self._overload_fired = True
                self._preload_active = False
                self._freeze_plots = True
                self._is_recording = False
                self._issue_stop()
                if self._test_engine.state == EngineState.RUNNING:
                    self._test_engine.abort("Hardware Overload")
                self.overload_detected.emit(line.strip())
                return

            # Primary parser: tagged format  LOAD:±xxx.xx,DISP:±xxx.xx
            # Per AGENTS.md §2.1 — Load is already in Newtons (N),
            # displacement is already in millimetres (mm). No conversion needed.
            # The bare-CSV fallback below is a TEMPORARY measure and must be
            # removed once firmware output is validated on hardware.
            raw_load, raw_disp = None, None
            if line.startswith("LOAD:"):
                m = _LOAD_DISP_RE.match(line)
                if m:
                    raw_load = float(m.group(1))  # N
                    raw_disp = float(m.group(2))  # mm
            elif "," in line:
                # Bare-CSV fallback: +1523.45,+4.872  (N, mm)
                parts = line.split(',')
                if len(parts) == 2:
                    try:
                        raw_load = float(parts[0].strip())  # N — no conversion
                        raw_disp = float(parts[1].strip())  # mm — no conversion
                    except ValueError:
                        pass

            if raw_load is not None and raw_disp is not None:
                if math.isnan(raw_load) or math.isnan(raw_disp) or math.isinf(raw_load) or math.isinf(raw_disp):
                    return
                self._has_valid_frame = True

                # Median Filter
                self._uni_med_buf.append(raw_load)
                self._uni_load_filtered = sorted(self._uni_med_buf)[len(self._uni_med_buf) // 2]
                self._uni_disp_filtered = raw_disp

                tared_load = self._uni_load_filtered - self._uni_load_offset
                tared_disp = self._uni_disp_filtered - self._uni_disp_offset

                # --- Global Physical Safety Limits (±10 kN load cell latch only) ---
                if abs(tared_load) > MCfg.load_cell_capacity_n():
                    if not self._overload_fired:
                        self._overload_fired = True
                        self._preload_active = False
                        self._freeze_plots = True
                        self._is_recording = False
                        self._issue_stop()
                        reason = f"Force Overload ({tared_load:.1f} N)"
                        logger.critical("SAFETY: %s triggered! EMERGENCY STOP issued.", reason)

                        if self._test_engine.state == EngineState.RUNNING:
                            self._test_engine.abort(reason)

                        # Abort any active FC/SC modes
                        self._fc_state = "FC_IDLE"
                        self._sc_state = "SC_IDLE"
                        self.force_control_state_changed.emit("FC_IDLE")
                        self.strain_control_state_changed.emit("SC_IDLE")

                        self.overload_detected.emit(f"SAFETY ABORT: {reason}")
                    return

                # PID and TestEngine integration
                vel_cmd = 0.0
                setpoint = 0.0
                error = 0.0
                if self._test_engine.state == EngineState.RUNNING and self._test_engine.current_phase:
                    phase = self._test_engine.current_phase
                    setpoint = self._ramp_gen.tick()
                    
                    if phase.control_mode == "force":
                        error = setpoint - tared_load
                        vel_cmd = self._pid_force.compute(setpoint, tared_load)
                    else:
                        error = setpoint - tared_disp
                        vel_cmd = self._pid_disp.compute(setpoint, tared_disp)
                        
                    # Command motor
                    rpm_cmd = int(round(vel_cmd))
                    self.serial.send_velset(rpm_cmd)
                    
                    # Check exit conditions
                    if phase.exit_condition.check(current_time, tared_load, tared_disp):
                        self._test_engine._complete_phase()
                        if self._test_engine.state == EngineState.RUNNING:
                            # Advance automatically if RUNNING
                            self._test_engine._start_current_phase(tared_load, tared_disp)

                    # Update PID status at ~10 Hz
                    if current_time - self._last_pid_update >= 0.1:
                        self.pid_status_update.emit({
                            "setpoint": setpoint,
                            "actual": tared_load if phase.control_mode == "force" else tared_disp,
                            "error": error,
                            "velocity_cmd": vel_cmd
                        })
                        self._last_pid_update = current_time
                        
                    # Update Phase Progress
                    if self._ramp_gen.value_start != self._ramp_gen.value_target:
                        fraction = abs((setpoint - self._ramp_gen.value_start) / (self._ramp_gen.value_target - self._ramp_gen.value_start))
                        self.phase_progress_update.emit(fraction)

                # --- Preload target monitoring ---
                if self._preload_active:
                    if self._preload_mode == "ge":
                        reached = tared_load >= self._preload_target
                    elif self._preload_mode == "le":
                        reached = tared_load <= self._preload_target
                    else:  # "abs_ge"
                        reached = abs(tared_load) >= abs(self._preload_target)

                    if reached:
                        self._preload_active = False
                        self._issue_stop()
                        logger.info(
                            "Preload target reached: load=%.2f N (target=%.2f N, mode=%s). Motor STOP issued.",
                            tared_load, self._preload_target, self._preload_mode
                        )
                        self.preload_finished.emit()

                # --- Force Control state machine ---
                self._tick_force_control(tared_load, current_time)

                # --- Strain Control state machine ---
                self._tick_strain_control(tared_disp, current_time)

                # Break detection
                with QMutexLocker(self._break_mutex):
                    if self._break_detection_enabled:
                        current_mag = abs(tared_load)
                        self._peak_load = max(self._peak_load, current_mag)
                        drop = self._peak_load - current_mag
                        if drop > self._break_drop_threshold:
                            self._break_persist_count_uni += 1
                            if self._break_persist_count_uni > 10:
                                self._issue_stop()
                                self._freeze_plots = True
                                self._is_recording = False
                                self._break_detection_enabled = False
                                self._preload_active = False
                                
                                # Abort any active FC/SC modes on break
                                if self._fc_state != "FC_IDLE":
                                    self._fc_state = "FC_IDLE"
                                    self.force_control_state_changed.emit("FC_IDLE")
                                if self._sc_state != "SC_IDLE":
                                    self._sc_state = "SC_IDLE"
                                    self.strain_control_state_changed.emit("SC_IDLE")

                                if self._test_engine.state == EngineState.RUNNING:
                                    self._test_engine.abort("Break Detected")
                                self.break_detected_stop.emit(f"Break Detected! Drop: {drop:.1f} N")
                        else:
                            self._break_persist_count_uni = 0

            # Rate-limited UI updates
            if current_time - self.last_ui_update >= 0.033:
                data = {
                    "_source": "serial",
                    "uni_load": self._uni_load_filtered - self._uni_load_offset,
                    "uni_disp": self._uni_disp_filtered - self._uni_disp_offset,
                    "uni_zero_L": self._uni_load_offset,
                    "uni_zero_D": self._uni_disp_offset,
                }
                self.ui_update.emit(data)
                self.last_ui_update = current_time

            if current_time - self.last_plot_update >= 0.1 and not self._freeze_plots:
                with self._plot_lock:
                    plot_data = {
                        "_source": "serial",
                        "time": self._time_data.copy(),
                        "uni_L": self._load_data.copy(),
                        "uni_D": self._disp_data.copy(),
                    }
                self.plot_update.emit(plot_data)
                self.last_plot_update = current_time

        except Exception as e:
            logger.error("DataWorker Error: %s", e)

    def record_snapshot(self):
        t_rel = time.time() - self._start_time
        l = self._uni_load_filtered - self._uni_load_offset
        d = self._uni_disp_filtered - self._uni_disp_offset
        
        phase_name = self._test_engine.current_phase.name if self._test_engine.current_phase else ""
        setpoint = self._ramp_gen.tick() if self._test_engine.state == EngineState.RUNNING else 0.0

        with self._plot_lock:
            self._time_data.append(t_rel)
            self._load_data.append(l)
            self._disp_data.append(d)

            if len(self._time_data) > self._max_plot_buffer_size:
                trim_count = self._max_plot_buffer_size // 5
                self._time_data = self._time_data[trim_count:]
                self._load_data = self._load_data[trim_count:]
                self._disp_data = self._disp_data[trim_count:]

        row_data = [f"{t_rel:.3f}", f"{l:.2f}", f"{d:.4f}", f"{setpoint:.2f}", phase_name]
        
        img_path = ""
        if self._images_dir:
            img_filename = f"img_{t_rel:08.3f}s.tiff"
            img_path = os.path.normpath(os.path.join(self._images_dir, img_filename))
            row_data.append(img_path)

        if self.csv_writer and self.csv_writer.is_open:
            if not self.csv_writer.write_row(row_data):
                self._is_recording = False
                self.recording_error.emit("CSV write failed - recording stopped to prevent data loss")
                return

        if img_path:
            self.request_image_save.emit(img_path)

    def _recording_loop(self):
        start_time = time.time()
        count = 0
        while self._is_recording:
            self.record_snapshot()
            count += 1
            target_time = start_time + (count * (1.0 / self._sampling_rate))
            now = time.time()
            sleep_time = target_time - now
            if sleep_time > 0:
                time.sleep(sleep_time)

    @Slot(str, str)
    def start_recording(self, csv_path, images_dir=""):
        with self._rec_state_lock:
            with QMutexLocker(self._break_mutex):
                self._peak_load = 0.0
            with self._plot_lock:
                self._time_data.clear()
                self._load_data.clear()
                self._disp_data.clear()

            self._images_dir = images_dir
            self.csv_writer = CSVWriter()
            headers = ["Time(s)", "Load(N)", "Disp(mm)", "Setpoint", "Phase"]
            if self._images_dir:
                headers.append("Image Path")

            if csv_path:
                if not self.csv_writer.open_file(csv_path, headers):
                    logger.error("ERROR: Failed to open CSV file for writing")
                    return

            self._start_time = time.time()
            self._is_recording = True
            self._rec_thread = threading.Thread(target=self._recording_loop, daemon=True)
            self._rec_thread.start()

    def request_start_recording(self, csv_path, images_dir=""):
        self.start_recording(csv_path, images_dir)

    @Slot()
    def stop_recording(self):
        with self._rec_state_lock:
            self._is_recording = False
            if self._rec_thread:
                self._rec_thread.join(timeout=1.0)
                self._rec_thread = None
            if self.csv_writer:
                self.csv_writer.close_file()
                self.csv_writer = None
                logger.info("Data recording STOPPED")

    def is_recording(self):
        return self._is_recording

    @Slot(bool, float)
    def set_break_detection(self, enabled, threshold):
        with QMutexLocker(self._break_mutex):
            self._break_detection_enabled = enabled
            self._break_drop_threshold = abs(threshold)
            if enabled:
                self._peak_load = 0.0
                self._break_persist_count_uni = 0

    @Slot(int)
    def update_sampling_rate(self, rate):
        if rate > 0:
            self._sampling_rate = rate

    @Slot()
    def zero_uni_load(self):
        self._uni_load_offset = self._uni_load_filtered

    @Slot()
    def zero_uni_disp(self):
        self._uni_disp_offset = self._uni_disp_filtered

    @Slot()
    def clear_safety_latch(self):
        """Reset load overload latch only if current load is within ±10 kN capacity."""
        tared_load = self._uni_load_filtered - self._uni_load_offset
        if abs(tared_load) <= MCfg.load_cell_capacity_n():
            self._overload_fired = False
            self._freeze_plots = False
            logger.info("Safety latch cleared (current load=%.1f N).", tared_load)
        else:
            logger.warning("Cannot clear safety latch — load %.1f N exceeds ±%.1f N.",
                           tared_load, MCfg.load_cell_capacity_n())

    @Slot()
    def unfreeze_plots(self):
        self._freeze_plots = False

    # =========================================================
    # RELIABLE STOP & PRELOAD CONTROL
    # =========================================================

    @Slot()
    def _cancel_stop_retries(self) -> None:
        """Cancel any pending STOP retry frames before starting new motion."""
        self._stop_retry_remaining = 0
        if self._stop_retry_timer.isActive():
            self._stop_retry_timer.stop()

    def _issue_stop(self, retries: int = 4) -> None:
        """Send STOP immediately and schedule non-blocking retries to survive RS-485 collisions."""
        self.serial.send_cmd("STOP")
        self._stop_retry_remaining = retries
        if retries > 0 and not self._stop_retry_timer.isActive():
            self._stop_retry_timer.start()

    @Slot()
    def _on_stop_retry_timeout(self) -> None:
        if self._stop_retry_remaining <= 0 or not self.serial.is_connected():
            self._cancel_stop_retries()
            return
        self._stop_retry_remaining -= 1
        self.serial.send_cmd("STOP")
        if self._stop_retry_remaining <= 0:
            self._stop_retry_timer.stop()

    @Slot(float, int)
    def start_preload(self, target_n: float, rpm: int) -> None:
        """Arm preload monitoring and start the motor toward target_n."""
        if not self.serial.is_connected():
            logger.warning("Preload: Cannot start — serial not connected.")
            return
        if not self._has_valid_frame:
            logger.warning("Preload: Cannot start — no valid sensor frame received yet.")
            return
        if self._overload_fired:
            logger.warning("Preload: Cannot start — overload safety latch is active.")
            return
        if (
            self._fc_state != "FC_IDLE"
            or self._sc_state != "SC_IDLE"
            or self._test_engine.state == EngineState.RUNNING
        ):
            logger.warning("Preload: Cannot start — another control mode is active.")
            return
        if rpm == 0 or target_n == 0.0:
            logger.warning("Preload: Invalid target (%.2f N) or speed (%d RPM).", target_n, rpm)
            return

        tared_load = self._uni_load_filtered - self._uni_load_offset

        # Determine motor direction and stop condition for both compression and tension.
        if target_n < 0.0:
            # Explicit negative target -> tension (-N)
            cmd_rpm = -abs(rpm)
            signed_target = target_n
            mode = "le"
            already_met = tared_load <= signed_target
        elif rpm > 0:
            # Positive target & positive speed -> compression (+N)
            cmd_rpm = abs(rpm)
            signed_target = target_n
            mode = "ge"
            already_met = tared_load >= signed_target
        else:
            # Positive magnitude with negative speed (rpm < 0):
            # - If starting load is already >= target_n (unloading from compression), stop when load <= target_n.
            # - Otherwise (starting near 0 in tension), stop when abs(load) >= target_n (handles either load polarity).
            cmd_rpm = -abs(rpm)
            signed_target = target_n
            if tared_load >= target_n:
                mode = "le"
                already_met = False
            else:
                mode = "abs_ge"
                already_met = abs(tared_load) >= target_n

        if already_met:
            self._preload_active = False
            self._issue_stop()
            logger.info(
                "Preload already satisfied: load=%.2f N, target=%.2f N (mode=%s).",
                tared_load, signed_target, mode
            )
            self.preload_finished.emit()
            return

        self._cancel_stop_retries()
        self._preload_target = signed_target
        self._preload_mode = mode
        self._preload_active = True
        self.serial.send_cmd(f"VEL:{cmd_rpm}")
        self.serial.send_cmd("START")
        logger.info(
            "Preload started: start_load=%.2f N, target=%.2f N, mode=%s, speed=%d RPM.",
            tared_load, signed_target, mode, cmd_rpm
        )

    @Slot()
    def stop_preload(self) -> None:
        """Cancel active preload monitoring and stop the motor."""
        tared_load = self._uni_load_filtered - self._uni_load_offset
        if self._preload_active:
            self._preload_active = False
            logger.info(
                "Preload stopped manually (load=%.2f N, target=%.2f N).",
                tared_load, self._preload_target
            )
        self._issue_stop()

    @Slot()
    def emergency_stop(self) -> None:
        """Stop motor and clear all active control modes on DataWorker."""
        self._issue_stop()
        self._preload_active = False
        if self._fc_state != "FC_IDLE":
            self._fc_pid.reset()
            self._fc_state = "FC_IDLE"
            self.force_control_state_changed.emit("FC_IDLE")
        if self._sc_state != "SC_IDLE":
            self._sc_pid.reset()
            self._sc_state = "SC_IDLE"
            self.strain_control_state_changed.emit("SC_IDLE")
        if self._test_engine.state == EngineState.RUNNING:
            self._test_engine.abort("Emergency Stop")
        logger.warning("DataWorker: Emergency stop executed.")

    # =========================================================
    # FORCE CONTROL STATE MACHINE
    # =========================================================

    def _tick_force_control(self, tared_load: float, current_time: float) -> None:
        """
        Called every serial frame from process_line() when the FC state is active.
        Drives the dedicated _fc_pid and _fc_ramp independently of TestEngine.
        All motor commands go through SerialHandler.send_velset().
        """
        if self._fc_state == "FC_IDLE":
            return

        if self._fc_state == "FC_RAMPING":
            setpoint = self._fc_ramp.tick()
            vel_cmd = self._fc_pid.compute(setpoint, tared_load)
            self._last_fc_vel_cmd = float(int(round(vel_cmd)))
            self.serial.send_velset(int(round(vel_cmd)))

            # Force limit guard
            if self._fc_use_limits:
                if tared_load > self._fc_upper_n or tared_load < self._fc_lower_n:
                    logger.warning("FC: Force limit breached (%.1f N) — starting return.", tared_load)
                    self._fc_start_return(tared_load)
                    return

            # Ramp complete — wait briefly for actual force to settle to target before transitioning
            if self._fc_ramp.is_complete:
                if not self._fc_use_target:
                    logger.info("FC: Infinite ramp reached machine capacity — stopping.")
                    self._issue_stop()
                    self._fc_state = "FC_IDLE"
                    self.force_control_state_changed.emit("FC_IDLE")
                else:
                    if self._fc_ramp_end_time is None:
                        self._fc_ramp_end_time = current_time
                    tol_n = max(2.0, 0.02 * abs(self._fc_target_n))
                    settled = abs(tared_load - self._fc_target_n) <= tol_n
                    timed_out = (current_time - self._fc_ramp_end_time) >= 3.0
                    if settled or timed_out:
                        self._fc_ramp_end_time = None
                        if self._fc_hold_enabled:
                            self._fc_state = "FC_HOLDING"
                            self._fc_hold_start_time = current_time
                            logger.info("FC: Ramp complete — entering HOLD at %.1f N.", self._fc_target_n)
                            self.force_control_state_changed.emit("FC_HOLDING")
                        else:
                            logger.info("FC: Ramp complete — no hold configured, returning to 0 N.")
                            self._fc_start_return(tared_load)

        elif self._fc_state == "FC_HOLDING":
            # Maintain target force
            vel_cmd = self._fc_pid.compute(self._fc_target_n, tared_load)
            self._last_fc_vel_cmd = float(int(round(vel_cmd)))
            self.serial.send_velset(int(round(vel_cmd)))

            # Force limit guard
            if self._fc_use_limits:
                if tared_load > self._fc_upper_n or tared_load < self._fc_lower_n:
                    logger.warning("FC: Force limit breached during hold — returning.")
                    self._fc_start_return(tared_load)
                    return

            # Hold duration check (0 = hold indefinitely)
            if self._fc_hold_duration_s > 0.0 and self._fc_hold_start_time is not None:
                elapsed = current_time - self._fc_hold_start_time
                if elapsed >= self._fc_hold_duration_s:
                    logger.info("FC: Hold duration elapsed (%.1f s) — returning to 0 N.", elapsed)
                    self._fc_start_return(tared_load)

        elif self._fc_state == "FC_RETURNING":
            setpoint = self._fc_ramp.tick()
            vel_cmd = self._fc_pid.compute(setpoint, tared_load)
            self._last_fc_vel_cmd = float(int(round(vel_cmd)))
            self.serial.send_velset(int(round(vel_cmd)))

            if self._fc_ramp.is_complete:
                if self._fc_ramp_end_time is None:
                    self._fc_ramp_end_time = current_time
                settled = abs(tared_load) <= 2.0
                timed_out = (current_time - self._fc_ramp_end_time) >= 3.0
                if settled or timed_out:
                    self._fc_ramp_end_time = None
                    self._issue_stop()
                    self._fc_pid.reset()
                    self._fc_state = "FC_IDLE"
                    self._last_fc_vel_cmd = 0.0
                    logger.info("FC: Return to 0 N complete (load=%.2f N) — motor stopped.", tared_load)
                    self.force_control_state_changed.emit("FC_IDLE")

        # Rate-limited status update to UI (~10 Hz)
        if self._fc_state != "FC_IDLE" and (current_time - self._last_fc_status_update) >= 0.1:
            if self._fc_state == "FC_RAMPING":
                sp = self._fc_ramp.tick()
            elif self._fc_state == "FC_HOLDING":
                sp = self._fc_target_n
            else:
                sp = self._fc_ramp.tick()

            self.force_control_status_update.emit({
                "setpoint": sp,
                "actual": tared_load,
                "error": sp - tared_load,
                "velocity_cmd": self._last_fc_vel_cmd,
                "state": self._fc_state,
            })
            self._last_fc_status_update = current_time

    def _fc_start_return(self, current_load: float) -> None:
        """Begin the return-to-zero ramp."""
        self._fc_ramp_end_time = None
        self._fc_ramp.start(current_load, 0.0, self._fc_return_rate_ns)
        self._fc_state = "FC_RETURNING"
        self._fc_pid.reset()
        logger.info("FC: Starting return ramp from %.1f N to 0 N.", current_load)
        self.force_control_state_changed.emit("FC_RETURNING")

    @Slot(float, float, bool, float, bool, float, float, bool)
    def start_force_ramp(
        self,
        target_n: float,
        rate_n_per_min: float,
        hold_enabled: bool,
        hold_duration_s: float,
        use_limits: bool,
        upper_limit_n: float,
        lower_limit_n: float,
        use_target: bool = True,
    ) -> None:
        """
        Start a closed-loop force ramp.

        Args:
            target_n:        Target force in Newtons (+compression, -tension).
            rate_n_per_min:  Ramp speed in N/min (converted to N/s internally).
            hold_enabled:    Whether to hold force at target after ramp.
            hold_duration_s: Hold duration in seconds (0 = indefinite).
            use_limits:      Whether to enforce force safety limits.
            upper_limit_n:   Upper force safety limit (N).
            lower_limit_n:   Lower force safety limit (N).
        """
        if not self.serial.is_connected():
            logger.warning("FC: Cannot start — serial not connected.")
            return
        if not self._has_valid_frame:
            logger.warning("FC: Cannot start — no valid sensor frame received yet.")
            return
        if self._fc_state not in ("FC_IDLE",):
            logger.warning("FC: Cannot start — already active (state=%s).", self._fc_state)
            return
        if self._sc_state != "SC_IDLE" or self._preload_active or self._test_engine.state == EngineState.RUNNING:
            logger.warning("FC: Cannot start — another control mode is active.")
            return

        # Hardware gate (AGENTS §1.4)
        if self._overload_fired:
            logger.warning("FC: Cannot start — overload latch is active.")
            return

        tared_load = self._uni_load_filtered - self._uni_load_offset
        rate_ns = max(0.1, abs(rate_n_per_min)) / 60.0  # N/min → N/s

        self._fc_target_n = target_n if use_target else MCfg.load_cell_capacity_n()
        self._fc_use_target = use_target
        self._fc_hold_enabled = hold_enabled if use_target else False
        self._fc_hold_duration_s = hold_duration_s
        self._fc_hold_start_time = None
        self._fc_ramp_end_time = None
        self._fc_use_limits = use_limits
        self._fc_upper_n = upper_limit_n
        self._fc_lower_n = lower_limit_n
        self._fc_return_rate_ns = get_setting("fc_default_return_rate_n_per_min", 6000.0) / 60.0

        self._fc_pid.reset()
        self._fc_ramp.start(tared_load, self._fc_target_n, rate_ns)
        self._fc_state = "FC_RAMPING"

        # Send START once to initialise the drive
        self._cancel_stop_retries()
        self.serial.send_cmd("START")
        logger.info(
            "FC: Ramp started (target_on=%s) → target=%.1f N, rate=%.1f N/min, hold=%s",
            use_target, self._fc_target_n, rate_n_per_min, self._fc_hold_enabled
        )
        self.force_control_state_changed.emit("FC_RAMPING")

    @Slot()
    def stop_force_control(self) -> None:
        """Immediately abort force control and ramp back to 0 N (or halt on second click)."""
        if self._fc_state == "FC_IDLE":
            return
        if self._fc_state == "FC_RETURNING":
            self._issue_stop()
            self._fc_pid.reset()
            self._fc_state = "FC_IDLE"
            self._last_fc_vel_cmd = 0.0
            logger.info("FC: Immediate stop requested during return — motor stopped.")
            self.force_control_state_changed.emit("FC_IDLE")
            return
        tared_load = self._uni_load_filtered - self._uni_load_offset
        logger.info("FC: Manual stop requested — returning to 0 N from %.1f N.", tared_load)
        self._fc_start_return(tared_load)

    @Slot(float, float, float)
    def update_fc_pid_gains(self, kp: float, ki: float, kd: float) -> None:
        """Update force-control PID gains live (applied on next frame)."""
        self._fc_pid.update_gains(kp, ki, kd)
        logger.info("FC: PID gains updated — Kp=%.4f, Ki=%.4f, Kd=%.4f", kp, ki, kd)

    # =========================================================
    # STRAIN CONTROL STATE MACHINE
    # =========================================================

    def _tick_strain_control(self, tared_disp: float, current_time: float) -> None:
        """
        Called every serial frame from process_line() when SC state is active.
        All internal computation is in mm displacement space.
        Status updates to UI are converted to percent strain for display.
        """
        if self._sc_state == "SC_IDLE":
            return

        gl = self._sc_gauge_length_mm
        if gl <= 0.0:
            logger.error("SC: Gauge length is zero or negative — aborting.")
            self._issue_stop()
            self._sc_state = "SC_IDLE"
            self.strain_control_state_changed.emit("SC_IDLE")
            return

        current_strain_pct = (tared_disp / gl) * 100.0

        if self._sc_state == "SC_RAMPING":
            setpoint_mm = self._sc_ramp.tick()
            vel_cmd = self._sc_pid.compute(setpoint_mm, tared_disp)
            self.serial.send_velset(int(round(vel_cmd)))

            # Strain limit guard
            if self._sc_use_limits:
                if current_strain_pct > self._sc_upper_pct or current_strain_pct < self._sc_lower_pct:
                    logger.warning("SC: Strain limit breached (%.2f%%) — starting return.", current_strain_pct)
                    self._sc_start_return(tared_disp)
                    return

            if self._sc_ramp.is_complete:
                if not self._sc_use_target:
                    logger.info("SC: Infinite ramp complete — stopping.")
                    self._issue_stop()
                    self._sc_state = "SC_IDLE"
                    self.strain_control_state_changed.emit("SC_IDLE")
                else:
                    if self._sc_ramp_end_time is None:
                        self._sc_ramp_end_time = current_time
                    tol_pct = max(0.02, 0.02 * abs(self._sc_target_pct))
                    settled = abs(current_strain_pct - self._sc_target_pct) <= tol_pct
                    timed_out = (current_time - self._sc_ramp_end_time) >= 3.0
                    if settled or timed_out:
                        self._sc_ramp_end_time = None
                        if self._sc_hold_enabled:
                            self._sc_state = "SC_HOLDING"
                            self._sc_hold_start_time = current_time
                            logger.info("SC: Ramp complete — entering HOLD at %.2f%%.", self._sc_target_pct)
                            self.strain_control_state_changed.emit("SC_HOLDING")
                        else:
                            logger.info("SC: Ramp complete — no hold configured, returning to 0%%.")
                            self._sc_start_return(tared_disp)

        elif self._sc_state == "SC_HOLDING":
            target_mm = (self._sc_target_pct / 100.0) * gl
            vel_cmd = self._sc_pid.compute(target_mm, tared_disp)
            self.serial.send_velset(int(round(vel_cmd)))

            # Strain limit guard
            if self._sc_use_limits:
                if current_strain_pct > self._sc_upper_pct or current_strain_pct < self._sc_lower_pct:
                    logger.warning("SC: Strain limit breached during hold — returning.")
                    self._sc_start_return(tared_disp)
                    return

            # Hold duration check (0 = hold indefinitely)
            if self._sc_hold_duration_s > 0.0 and self._sc_hold_start_time is not None:
                elapsed = current_time - self._sc_hold_start_time
                if elapsed >= self._sc_hold_duration_s:
                    logger.info("SC: Hold complete (%.1f s) — returning to 0%%.", elapsed)
                    self._sc_start_return(tared_disp)

        elif self._sc_state == "SC_RETURNING":
            setpoint_mm = self._sc_ramp.tick()
            vel_cmd = self._sc_pid.compute(setpoint_mm, tared_disp)
            self.serial.send_velset(int(round(vel_cmd)))

            if self._sc_ramp.is_complete:
                if self._sc_ramp_end_time is None:
                    self._sc_ramp_end_time = current_time
                settled = abs(tared_disp) <= 0.005
                timed_out = (current_time - self._sc_ramp_end_time) >= 3.0
                if settled or timed_out:
                    self._sc_ramp_end_time = None
                    self._issue_stop()
                    self._sc_pid.reset()
                    self._sc_state = "SC_IDLE"
                    logger.info("SC: Return to 0%% complete (disp=%.4f mm) — motor stopped.", tared_disp)
                    self.strain_control_state_changed.emit("SC_IDLE")

        # Rate-limited status update to UI (~10 Hz)
        if self._sc_state != "SC_IDLE" and (current_time - self._last_sc_status_update) >= 0.1:
            if self._sc_state == "SC_RAMPING":
                sp_mm = self._sc_ramp.tick()
                sp_pct = (sp_mm / gl) * 100.0
            elif self._sc_state == "SC_HOLDING":
                sp_pct = self._sc_target_pct
            else:  # SC_RETURNING
                sp_mm = self._sc_ramp.tick()
                sp_pct = (sp_mm / gl) * 100.0

            self.strain_control_status_update.emit({
                "setpoint_pct": sp_pct,
                "actual_pct": current_strain_pct,
                "error_pct": sp_pct - current_strain_pct,
                "gauge_length_mm": gl,
                "state": self._sc_state,
            })
            self._last_sc_status_update = current_time

    def _sc_start_return(self, current_disp: float) -> None:
        """Begin the return-to-zero displacement ramp."""
        self._sc_ramp_end_time = None
        self._sc_ramp.start(current_disp, 0.0, self._sc_return_rate_mms)
        self._sc_state = "SC_RETURNING"
        self._sc_pid.reset()
        logger.info("SC: Starting return ramp from %.4f mm to 0 mm.", current_disp)
        self.strain_control_state_changed.emit("SC_RETURNING")

    @Slot(float, float, bool, float, bool, float, float, float, bool)
    def start_strain_ramp(
        self,
        target_pct: float,
        rate_pct_per_min: float,
        hold_enabled: bool,
        hold_duration_s: float,
        use_limits: bool,
        upper_pct: float,
        lower_pct: float,
        gauge_length_mm: float,
        use_target: bool = True,
    ) -> None:
        """
        Start a closed-loop strain ramp.

        Args:
            target_pct:       Target strain in % (+compression, -tension).
            rate_pct_per_min: Ramp speed in %/min (converted to mm/s internally).
            hold_enabled:     Whether to hold at target strain after ramp.
            hold_duration_s:  Hold duration in seconds (0 = indefinite).
            use_limits:       Whether to enforce strain safety limits.
            upper_pct:        Upper strain limit (%).
            lower_pct:        Lower strain limit (%).
            gauge_length_mm:  Gauge length from sample configuration (mm).
        """
        if not self.serial.is_connected():
            logger.warning("SC: Cannot start — serial not connected.")
            return
        if not self._has_valid_frame:
            logger.warning("SC: Cannot start — no valid sensor frame received yet.")
            return
        if self._sc_state not in ("SC_IDLE",):
            logger.warning("SC: Cannot start — already active (state=%s).", self._sc_state)
            return
        if self._fc_state != "FC_IDLE" or self._preload_active or self._test_engine.state == EngineState.RUNNING:
            logger.warning("SC: Cannot start — another control mode is active.")
            return
        if self._overload_fired:
            logger.warning("SC: Cannot start — overload latch is active.")
            return
        if gauge_length_mm <= 0.0:
            logger.error("SC: Cannot start — gauge length is zero or negative.")
            return

        self._sc_gauge_length_mm = gauge_length_mm

        tared_disp = self._uni_disp_filtered - self._uni_disp_offset
        # Convert rate from %/min → mm/s
        rate_mm_s = max(0.001, abs(rate_pct_per_min) / 100.0 * gauge_length_mm) / 60.0
        # Convert target from % → mm (infinite mode targets +1000 mm; stopped by load/break limit or user)
        target_mm = (target_pct / 100.0) * gauge_length_mm if use_target else 1000.0

        self._sc_target_pct = target_pct
        self._sc_use_target = use_target
        self._sc_hold_enabled = hold_enabled if use_target else False
        self._sc_hold_duration_s = hold_duration_s
        self._sc_hold_start_time = None
        self._sc_ramp_end_time = None
        self._sc_use_limits = use_limits
        self._sc_upper_pct = upper_pct
        self._sc_lower_pct = lower_pct
        self._sc_return_rate_mms = MCfg.default_return_speed_mm_per_min() / 60.0

        self._sc_pid.reset()
        self._sc_ramp.start(tared_disp, target_mm, rate_mm_s)
        self._sc_state = "SC_RAMPING"

        # Send START once to initialise the drive
        self._cancel_stop_retries()
        self.serial.send_cmd("START")
        logger.info(
            "SC: Ramp started (target_on=%s) → target=%.2f%%, rate=%.2f%%/min, gl=%.1fmm",
            use_target, target_pct, rate_pct_per_min, gauge_length_mm
        )
        self.strain_control_state_changed.emit("SC_RAMPING")

    @Slot()
    def stop_strain_control(self) -> None:
        """Immediately abort strain control and ramp back to 0% strain (or halt on second click)."""
        if self._sc_state == "SC_IDLE":
            return
        if self._sc_state == "SC_RETURNING":
            self._issue_stop()
            self._sc_pid.reset()
            self._sc_state = "SC_IDLE"
            logger.info("SC: Immediate stop requested during return — motor stopped.")
            self.strain_control_state_changed.emit("SC_IDLE")
            return
        tared_disp = self._uni_disp_filtered - self._uni_disp_offset
        logger.info("SC: Manual stop requested — returning to 0 from %.4f mm.", tared_disp)
        self._sc_start_return(tared_disp)

    @Slot(float, float, float)
    def update_sc_pid_gains(self, kp: float, ki: float, kd: float) -> None:
        """Update strain-control PID gains live (applied on next frame)."""
        self._sc_pid.update_gains(kp, ki, kd)
        logger.info("SC: PID gains updated — Kp=%.4f, Ki=%.4f, Kd=%.4f", kp, ki, kd)

