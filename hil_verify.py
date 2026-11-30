# hil_verify.py
"""
Hardware-in-the-Loop (HIL) Verification Suite for Uniaxial Force Control,
Strain Control, Preload, Safety Latches, and Plot Lifecycle.

Runs real SerialHandler (read_loop thread) -> DataWorker (data_thread) ->
ForceControlPanel / StrainControlPanel (Qt main thread) against the
STM32FirmwareEmulator + MechanicalPlant digital twin.

Usage:
    .\venv\Scripts\python.exe hil_verify.py            # Run automated HIL test suite
    .\venv\Scripts\python.exe hil_verify.py --gui      # Launch full GUI connected to HIL simulator
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional

from PySide6.QtCore import QEventLoop, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

from data_worker import DataWorker
from gui_test_views import ForceControlPanel, StrainControlPanel
from hil_simulator import MechanicalPlant, STM32FirmwareEmulator, VirtualSerialPort, attach_virtual_serial
from serial_handler import SerialHandler


@dataclass
class HILScenarioResult:
    name: str
    passed: bool
    duration_s: float
    details: str


class HILHarness(QObject):
    """Connects SerialHandler + DataWorker (on QThread) + UI panels to VirtualSerialPort."""

    _sig_start_fc = Signal(float, float, bool, float, bool, float, float, bool)
    _sig_stop_fc = Signal()
    _sig_fc_gains = Signal(float, float, float)

    _sig_start_sc = Signal(float, float, bool, float, bool, float, float, float, bool)
    _sig_stop_sc = Signal()
    _sig_sc_gains = Signal(float, float, float)

    _sig_start_preload = Signal(float, int)
    _sig_stop_preload = Signal()
    _sig_zero_load = Signal()
    _sig_zero_disp = Signal()
    _sig_clear_latch = Signal()

    def __init__(
        self,
        stiffness_n_per_mm: float = 4000.0,
        noise_load_std: float = 0.15,
        noise_disp_std: float = 0.0005,
        time_scale: float = 1.0,
    ):
        super().__init__()
        self.plant = MechanicalPlant(
            stiffness_n_per_mm=stiffness_n_per_mm,
            noise_load_std=noise_load_std,
            noise_disp_std=noise_disp_std,
        )
        self.firmware = STM32FirmwareEmulator(self.plant)
        self.vport = VirtualSerialPort(self.firmware, physics_dt=0.005, time_scale=time_scale)
        self.serial = SerialHandler()

        self.data_thread = QThread()
        self.worker = DataWorker(self.serial)
        self.worker.moveToThread(self.data_thread)

        self.fc_panel = ForceControlPanel()
        self.sc_panel = StrainControlPanel()

        # Wire Serial -> DataWorker
        self.serial.data_received.connect(self.worker.process_line)

        # Wire Control Panels <-> DataWorker (matches MainWindow wiring)
        self.fc_panel.start_ramp.connect(self.worker.start_force_ramp)
        self.fc_panel.stop_ramp.connect(self.worker.stop_force_control)
        self.fc_panel.gains_changed.connect(self.worker.update_fc_pid_gains)
        self.worker.force_control_state_changed.connect(self.fc_panel.on_state_changed)
        self.worker.force_control_status_update.connect(self.fc_panel.on_fc_status)
        self.worker.ui_update.connect(self.fc_panel.on_sensor_update)

        self.sc_panel.start_ramp.connect(self.worker.start_strain_ramp)
        self.sc_panel.stop_ramp.connect(self.worker.stop_strain_control)
        self.sc_panel.gains_changed.connect(self.worker.update_sc_pid_gains)
        self.worker.strain_control_state_changed.connect(self.sc_panel.on_state_changed)
        self.worker.strain_control_status_update.connect(self.sc_panel.on_sc_status)
        self.worker.ui_update.connect(self.sc_panel.on_sensor_update)

        # Harness control signals
        self._sig_start_fc.connect(self.worker.start_force_ramp)
        self._sig_stop_fc.connect(self.worker.stop_force_control)
        self._sig_fc_gains.connect(self.worker.update_fc_pid_gains)
        self._sig_start_sc.connect(self.worker.start_strain_ramp)
        self._sig_stop_sc.connect(self.worker.stop_strain_control)
        self._sig_sc_gains.connect(self.worker.update_sc_pid_gains)
        self._sig_start_preload.connect(self.worker.start_preload)
        self._sig_stop_preload.connect(self.worker.stop_preload)
        self._sig_zero_load.connect(self.worker.zero_uni_load)
        self._sig_zero_disp.connect(self.worker.zero_uni_disp)
        self._sig_clear_latch.connect(self.worker.clear_safety_latch)

        # Event logs
        self.fc_states: list[str] = []
        self.sc_states: list[str] = []
        self.fc_samples: list[dict] = []
        self.sc_samples: list[dict] = []
        self.preload_done_count: int = 0
        self.overload_events: list[str] = []

        self.worker.force_control_state_changed.connect(self.fc_states.append)
        self.worker.strain_control_state_changed.connect(self.sc_states.append)
        self.worker.force_control_status_update.connect(self.fc_samples.append)
        self.worker.strain_control_status_update.connect(self.sc_samples.append)
        self.worker.preload_finished.connect(self._on_preload_done)
        self.worker.overload_detected.connect(self.overload_events.append)

        self.data_thread.start()
        attach_virtual_serial(self.serial, self.vport)

        # Wait until at least one 50 Hz sensor frame is parsed by DataWorker
        self.wait_until(lambda: self.worker._has_valid_frame, timeout_s=2.0)

    @Slot()
    def _on_preload_done(self) -> None:
        self.preload_done_count += 1

    def wait_until(self, predicate: Callable[[], bool], timeout_s: float = 10.0, poll_ms: int = 20) -> bool:
        """Pump Qt events until predicate() is True or timeout_s expires."""
        loop = QEventLoop()
        deadline = time.perf_counter() + timeout_s
        timed_out = False

        timer = QTimer()
        timer.setInterval(poll_ms)

        def _check():
            nonlocal timed_out
            if predicate():
                timer.stop()
                loop.quit()
            elif time.perf_counter() >= deadline:
                timed_out = True
                timer.stop()
                loop.quit()

        timer.timeout.connect(_check)
        timer.start()
        _check()
        if timer.isActive():
            loop.exec()
        return not timed_out

    def sleep_events(self, duration_s: float) -> None:
        self.wait_until(lambda: False, timeout_s=duration_s, poll_ms=15)

    def reset_plant_and_logs(self, stiffness: float = 4000.0) -> None:
        self._sig_stop_preload.emit()
        self.sleep_events(0.08)
        self.firmware.drop_next_stops = 0
        self.firmware.clear_killswitch()
        self.plant.stiffness_n_per_mm = stiffness
        self.plant.reset(0.0)
        self.firmware.actual_velocity = 0.0
        self.firmware.target_velocity = 0
        self.firmware.motor_running = False
        self.sleep_events(0.10)  # Let 3-sample median buffer flush at 50 Hz
        self._sig_zero_load.emit()
        self._sig_zero_disp.emit()
        self._sig_clear_latch.emit()
        self.sleep_events(0.05)

        self.fc_states.clear()
        self.sc_states.clear()
        self.fc_samples.clear()
        self.sc_samples.clear()
        self.overload_events.clear()
        self.preload_done_count = 0

    def shutdown(self) -> None:
        self.serial.disconnect()
        self.vport.close()
        self.data_thread.quit()
        self.data_thread.wait(3000)


# =========================================================================
# HIL SCENARIOS
# =========================================================================

def run_hil_suite() -> list[HILScenarioResult]:
    results: list[HILScenarioResult] = []
    h = HILHarness(stiffness_n_per_mm=4000.0, time_scale=1.0)

    def record(name: str, fn: Callable[[], str]) -> None:
        t0 = time.perf_counter()
        try:
            details = fn()
            results.append(HILScenarioResult(name, True, time.perf_counter() - t0, details))
        except AssertionError as e:
            results.append(HILScenarioResult(name, False, time.perf_counter() - t0, f"ASSERTION FAILED: {e}"))
        except Exception as e:
            results.append(HILScenarioResult(name, False, time.perf_counter() - t0, f"ERROR: {e}"))

    try:
        # -----------------------------------------------------------------
        # FC-1: Compression Ramp + Hold + Auto Return + Plot Stop
        # -----------------------------------------------------------------
        def sc_fc_1() -> str:
            h.reset_plant_and_logs(stiffness=4000.0)
            h._sig_fc_gains.emit(5.0, 2.0, 0.05)
            h.sleep_events(0.05)
            # Ramp 0 -> 120 N at 1800 N/min (30 N/s -> 4s ramp), hold 0.6s, return to 0
            h._sig_start_fc.emit(120.0, 1800.0, True, 0.6, False, 10000.0, -10000.0, True)
            assert h.wait_until(lambda: "FC_HOLDING" in h.fc_states, timeout_s=6.0), f"Did not reach FC_HOLDING: {h.fc_states}"
            assert h.wait_until(lambda: h.fc_states and h.fc_states[-1] == "FC_IDLE", timeout_s=8.0), f"Did not return to FC_IDLE: {h.fc_states}"
            h.sleep_events(0.25)

            hold_loads = [s["actual"] for s in h.fc_samples if s["state"] == "FC_HOLDING"]
            assert hold_loads, "No FC_HOLDING samples captured"
            peak_err = max(abs(x - 120.0) for x in hold_loads[-5:])
            assert peak_err < 12.0, f"Hold steady error too high: {peak_err:.2f} N"
            assert abs(h.plant.load_n) < 10.0, f"Did not return close to 0 N: {h.plant.load_n:.2f} N"
            assert not h.firmware.motor_running and abs(h.firmware.actual_velocity) < 5.0, "Motor still moving after FC_IDLE"

            pts_at_stop = len(h.fc_panel._plot_t)
            h.sleep_events(0.25)
            assert len(h.fc_panel._plot_t) == pts_at_stop, "ForceControlPanel plot kept growing after FC_IDLE"
            return f"states={h.fc_states}, hold_err={peak_err:.2f}N, final_load={h.plant.load_n:.2f}N, plot_pts={pts_at_stop}"

        record("FC-1 Compression Ramp + Hold + Return + Plot Stop", sc_fc_1)

        # -----------------------------------------------------------------
        # FC-2: Tension Ramp (-100 N) + Hold + Auto Return
        # -----------------------------------------------------------------
        def sc_fc_2() -> str:
            h.reset_plant_and_logs(stiffness=4000.0)
            h._sig_fc_gains.emit(5.0, 2.0, 0.05)
            h.sleep_events(0.05)
            h._sig_start_fc.emit(-100.0, 1800.0, True, 0.5, False, 10000.0, -10000.0, True)
            assert h.wait_until(lambda: "FC_HOLDING" in h.fc_states, timeout_s=6.0), f"States: {h.fc_states}"
            assert h.wait_until(lambda: h.fc_states[-1] == "FC_IDLE", timeout_s=8.0), f"States: {h.fc_states}"
            h.sleep_events(0.25)
            hold_loads = [s["actual"] for s in h.fc_samples if s["state"] == "FC_HOLDING"]
            min_load = min(hold_loads)
            assert min_load <= -85.0, f"Did not reach tension target: min={min_load:.2f} N"
            assert not h.firmware.motor_running
            return f"min_hold_load={min_load:.2f}N, final_load={h.plant.load_n:.2f}N"

        record("FC-2 Tension Ramp (-100 N) + Hold + Return", sc_fc_2)

        # -----------------------------------------------------------------
        # FC-3: Force Safety Limit Guard (UI Limit +100 N on 300 N target)
        # -----------------------------------------------------------------
        def sc_fc_3() -> str:
            h.reset_plant_and_logs(stiffness=4000.0)
            h._sig_fc_gains.emit(5.0, 2.0, 0.05)
            h.sleep_events(0.05)
            h._sig_start_fc.emit(300.0, 2400.0, True, 1.0, True, 100.0, -100.0, True)
            assert h.wait_until(lambda: "FC_RETURNING" in h.fc_states, timeout_s=6.0), f"Limit did not trigger return: {h.fc_states}"
            assert h.wait_until(lambda: h.fc_states[-1] == "FC_IDLE", timeout_s=6.0)
            assert "FC_HOLDING" not in h.fc_states, "Should abort straight to return, not hold"
            assert len(h.overload_events) == 0, "UI limit should return safely without tripping ±10kN latch"
            return f"states={h.fc_states}"

        record("FC-3 UI Force Safety Limit Return", sc_fc_3)

        # -----------------------------------------------------------------
        # FC-4: Two-Click Immediate Stop during FC_RETURNING + Plot Freeze
        # -----------------------------------------------------------------
        def sc_fc_4() -> str:
            h.reset_plant_and_logs(stiffness=4000.0)
            h._sig_fc_gains.emit(5.0, 2.0, 0.05)
            h.sleep_events(0.05)
            h._sig_start_fc.emit(200.0, 3000.0, False, 0.0, False, 10000.0, -10000.0, True)
            assert h.wait_until(lambda: any(s["actual"] > 60.0 for s in h.fc_samples), timeout_s=5.0)
            h._sig_stop_fc.emit()  # 1st click -> FC_RETURNING
            assert h.wait_until(lambda: "FC_RETURNING" in h.fc_states, timeout_s=2.0)
            h._sig_stop_fc.emit()  # 2nd click -> immediate FC_IDLE
            assert h.wait_until(lambda: h.fc_states[-1] == "FC_IDLE", timeout_s=2.0)
            h.sleep_events(0.25)
            assert not h.firmware.motor_running
            pts = len(h.fc_panel._plot_t)
            h.sleep_events(0.25)
            assert len(h.fc_panel._plot_t) == pts, "Plot continued after immediate stop"
            return f"states={h.fc_states}, frozen_pts={pts}"

        record("FC-4 Two-Click Immediate Stop & Plot Freeze", sc_fc_4)

        # -----------------------------------------------------------------
        # FC-5: Global ±10 kN Load Overload Safety Latch (No Disp Latch)
        # -----------------------------------------------------------------
        def sc_fc_5() -> str:
            h.reset_plant_and_logs(stiffness=250000.0)  # Very stiff so 10 kN reached quickly
            h._sig_fc_gains.emit(5.0, 2.0, 0.05)
            h.sleep_events(0.05)
            h._sig_start_fc.emit(0.0, 60000.0, False, 0.0, False, 10000.0, -10000.0, False)
            assert h.wait_until(lambda: len(h.overload_events) > 0, timeout_s=8.0), "10 kN overload latch did not fire"
            assert h.worker._overload_fired is True
            assert h.fc_states[-1] == "FC_IDLE"
            h.sleep_events(0.25)
            assert not h.firmware.motor_running
            return f"overload='{h.overload_events[0]}', load={h.plant.load_n:.1f}N"

        record("FC-5 Global ±10 kN Load Overload Latch", sc_fc_5)

        # -----------------------------------------------------------------
        # SC-1: Compression Strain Ramp (+0.50%) + Hold + Auto Return + Plot Stop
        # -----------------------------------------------------------------
        def sc_sc_1() -> str:
            h.reset_plant_and_logs(stiffness=200.0)
            # 1 mm/s = 16000 RPM -> Kp ~ 12000 RPM/mm gives tight displacement tracking
            h._sig_sc_gains.emit(12000.0, 4000.0, 20.0)
            h.sleep_events(0.05)
            # Gauge length 50 mm: 0.50% = 0.25 mm, rate 15%/min = 7.5 mm/min (2s ramp)
            h._sig_start_sc.emit(0.50, 15.0, True, 0.6, False, 100.0, -100.0, 50.0, True)
            assert h.wait_until(lambda: "SC_HOLDING" in h.sc_states, timeout_s=8.0), f"States: {h.sc_states}"
            assert h.wait_until(lambda: h.sc_states[-1] == "SC_IDLE", timeout_s=14.0), f"States: {h.sc_states}"
            h.sleep_events(0.25)
            hold_strains = [s["actual_pct"] for s in h.sc_samples if s["state"] == "SC_HOLDING"]
            assert hold_strains, "No SC_HOLDING samples"
            err_pct = max(abs(x - 0.50) for x in hold_strains[-5:])
            assert err_pct < 0.05, f"Strain hold error too large: {err_pct:.4f}%"
            assert abs(h.plant.position_mm) < 0.015, f"Did not return close to 0 mm: {h.plant.position_mm:.4f}mm"
            assert not h.firmware.motor_running
            pts = len(h.sc_panel._plot_t)
            h.sleep_events(0.25)
            assert len(h.sc_panel._plot_t) == pts, "StrainControlPanel plot kept growing after SC_IDLE"
            return f"states={h.sc_states}, hold_err={err_pct:.4f}%, final_disp={h.plant.position_mm:.4f}mm"

        record("SC-1 Compression Strain Ramp + Hold + Return + Plot Stop", sc_sc_1)

        # -----------------------------------------------------------------
        # SC-2: Tension Strain (-0.40% -> negative disp) & Large >10mm Strain Check
        # -----------------------------------------------------------------
        def sc_sc_2() -> str:
            h.reset_plant_and_logs(stiffness=100.0)
            h._sig_sc_gains.emit(12000.0, 4000.0, 20.0)
            h.sleep_events(0.05)
            h._sig_start_sc.emit(-0.40, 15.0, False, 0.0, False, 100.0, -100.0, 50.0, True)
            assert h.wait_until(lambda: "SC_RETURNING" in h.sc_states, timeout_s=8.0), f"States: {h.sc_states}"
            assert h.wait_until(lambda: h.sc_states[-1] == "SC_IDLE", timeout_s=14.0)
            assert len(h.overload_events) == 0, f"Negative displacement tripped unexpected latch: {h.overload_events}"
            min_pct = min(s["actual_pct"] for s in h.sc_samples)
            assert min_pct <= -0.35, f"Did not reach tension strain: min={min_pct:.3f}%"

            # Verify > 10 mm displacement does NOT trip any displacement latch either
            h.plant.reset(11.5)
            h.sleep_events(0.15)
            assert len(h.overload_events) == 0, "Displacement > 10 mm tripped unexpected latch"
            return f"min_tension_strain={min_pct:.3f}%, no_disp_latch_at_11.5mm=OK"

        record("SC-2 Tension Strain (-0.40%) & >10mm No Disp Latch", sc_sc_2)

        # -----------------------------------------------------------------
        # SC-3: UI Strain Safety Limit + Two-Click Immediate Stop
        # -----------------------------------------------------------------
        def sc_sc_3() -> str:
            h.reset_plant_and_logs(stiffness=100.0)
            h._sig_sc_gains.emit(12000.0, 4000.0, 20.0)
            h.sleep_events(0.05)
            h._sig_start_sc.emit(2.0, 15.0, True, 1.0, True, 0.35, -0.35, 50.0, True)
            assert h.wait_until(lambda: "SC_RETURNING" in h.sc_states, timeout_s=6.0), f"Limit did not trigger return: {h.sc_states}"
            h._sig_stop_sc.emit()  # 2nd stop during returning -> immediate SC_IDLE
            assert h.wait_until(lambda: h.sc_states[-1] == "SC_IDLE", timeout_s=2.0)
            h.sleep_events(0.2)
            assert not h.firmware.motor_running
            return f"states={h.sc_states}"

        record("SC-3 Strain Safety Limit + Immediate Stop", sc_sc_3)

        # -----------------------------------------------------------------
        # PL-1: Preload Compression & Tension with RS-485 STOP Collision
        # -----------------------------------------------------------------
        def sc_pl_1() -> str:
            # Compression +40 N with 2 dropped STOPs simulating RS-485 bus collisions
            h.reset_plant_and_logs(stiffness=1000.0)
            h.firmware.drop_next_stops = 2
            h._sig_start_preload.emit(40.0, 1333)
            assert h.wait_until(lambda: h.preload_done_count == 1, timeout_s=5.0), "Compression preload did not finish"
            h.sleep_events(0.35)  # Allow STOP retries (every 60 ms) to land
            assert not h.firmware.motor_running, "Motor kept running after RS-485 STOP retry!"
            assert h.firmware.stops_dropped == 2

            # Tension -40 N (entered as +40 N magnitude with -1333 RPM)
            h.reset_plant_and_logs(stiffness=1000.0)
            h.firmware.drop_next_stops = 1
            h._sig_start_preload.emit(40.0, -1333)
            assert h.wait_until(lambda: h.preload_done_count == 1, timeout_s=5.0), "Tension preload did not finish"
            h.sleep_events(0.35)
            assert not h.firmware.motor_running, "Motor kept running on tension preload!"
            assert h.plant.load_n <= -35.0
            return f"comp_&_tens_OK, final_tens_load={h.plant.load_n:.2f}N"

        record("PL-1 Preload Compression & Tension w/ RS-485 Collision", sc_pl_1)

        # -----------------------------------------------------------------
        # DIAG-1: Default settings.py PID Gain Check (Diagnostic Report)
        # -----------------------------------------------------------------
        def sc_diag_default_gains() -> str:
            h.reset_plant_and_logs(stiffness=4000.0)
            # Test Strain Control with default settings.py Kp=1.0, Ki=0.1, Kd=0.005
            h._sig_sc_gains.emit(1.0, 0.1, 0.005)
            h.sleep_events(0.05)
            h._sig_start_sc.emit(0.50, 15.0, False, 0.0, False, 100.0, -100.0, 50.0, True)
            h.sleep_events(1.5)
            max_pct = max((s["actual_pct"] for s in h.sc_samples), default=0.0)
            h._sig_stop_sc.emit()
            h.sleep_events(0.05)
            h._sig_stop_sc.emit()
            h.wait_until(lambda: h.sc_states and h.sc_states[-1] == "SC_IDLE", timeout_s=2.0)
            return f"default_disp_kp=1.0 reached {max_pct:.4f}% of 0.50% in 1.5s (1 mm/s = 16000 RPM)"

        record("DIAG-1 Default Strain PID Gain Response", sc_diag_default_gains)

    finally:
        h.shutdown()

    return results


def launch_gui_with_hil(stiffness: float = 4000.0) -> int:
    """Launch the full InsituMicron MainWindow wired to the live HIL simulator."""
    from gui import MainWindow
    from theme import GLOBAL_STYLESHEET

    app = QApplication(sys.argv)
    app.setStyleSheet(GLOBAL_STYLESHEET)

    plant = MechanicalPlant(stiffness_n_per_mm=stiffness)
    fw = STM32FirmwareEmulator(plant)
    vport = VirtualSerialPort(fw, physics_dt=0.005, time_scale=1.0)

    mw = MainWindow()
    mw.setWindowTitle("InsituMicron GUI [HIL SIMULATOR ATTACHED]")
    mw.conn_panel._user_disconnected = True
    mw.conn_panel.auto_refresh_timer.stop()
    attach_virtual_serial(mw.serial_handler, vport)
    mw.showMaximized()

    code = app.exec()
    vport.close()
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description="HIL Verification for Force & Strain Control")
    parser.add_argument("--gui", action="store_true", help="Launch full GUI attached to live HIL simulator")
    parser.add_argument("--stiffness", type=float, default=4000.0, help="Simulated specimen stiffness (N/mm)")
    args = parser.parse_args()

    if args.gui:
        return launch_gui_with_hil(stiffness=args.stiffness)

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication(sys.argv)

    print("=" * 78)
    print("  InsituMicron HIL Verification Suite (STM32 + Modbus + Plant Twin)")
    print("=" * 78)
    results = run_hil_suite()

    passed = 0
    for r in results:
        tag = "PASS" if r.passed else "FAIL"
        if r.passed:
            passed += 1
        print(f"[{tag}] {r.name:<54} ({r.duration_s:5.2f}s) | {r.details}")

    print("-" * 78)
    print(f"Summary: {passed}/{len(results)} HIL scenarios passed.")
    print("=" * 78)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
