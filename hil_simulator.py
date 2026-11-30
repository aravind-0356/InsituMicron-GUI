# hil_simulator.py
"""
Hardware-in-the-Loop (HIL) Plant + STM32 Firmware Digital Twin.

Faithfully mirrors the Uniaxial UTM hardware stack:
- Mechanical kinematics: 1 rev = 3/800 mm (0.00375 mm/rev), 10,000 encoder pulses/rev
- Motor drive limits: +/- 3000 RPM, Modbus init latency on START (~25 ms), single-frame VELSET (~3 ms)
- STM32 UART protocol (AGENTS.md §2.1 & §2.2 & Uniaxial_firmware.c):
    RX: VEL:<int>, ACC:<int>, DEC:<int>, START, VELSET:<int>, STOP
    TX: LOAD:<±float>,DISP:<±float>\\r\\n at 50 Hz
        E:<int32>\\r\\n at 20 Hz
        KILLSWITCH\\r\\n / OVERLOAD:<details>\\r\\n on fault injection
- Optional RS-485 bus-collision fault injection (drop_next_stops) to verify STOP retries.
- Drop-in pyserial.Serial-compatible VirtualSerialPort so SerialHandler runs unmodified.
"""

from __future__ import annotations

import queue
import random
import threading
import time
from typing import Optional


MM_PER_REV = 3.0 / 800.0        # 0.00375 mm per motor revolution
PULSES_PER_REV = 10000          # Encoder resolution
RPM_TO_MM_PER_S = MM_PER_REV / 60.0
MAX_MOTOR_RPM = 3000
MIN_MOTOR_RPM = -3000


class MechanicalPlant:
    """Simulated specimen + load train mechanics."""

    def __init__(
        self,
        stiffness_n_per_mm: float = 2000.0,
        slack_mm: float = 0.0,
        noise_load_std: float = 0.15,
        noise_disp_std: float = 0.0005,
        break_load_n: Optional[float] = None,
        seed: Optional[int] = 42,
    ):
        self.stiffness_n_per_mm = stiffness_n_per_mm
        self.slack_mm = abs(slack_mm)
        self.noise_load_std = noise_load_std
        self.noise_disp_std = noise_disp_std
        self.break_load_n = break_load_n
        self._rng = random.Random(seed)

        self.position_mm: float = 0.0
        self.load_n: float = 0.0
        self.encoder_pulses: int = 0
        self.broken: bool = False

    def reset(self, position_mm: float = 0.0) -> None:
        self.position_mm = position_mm
        self.broken = False
        self._update_outputs()

    def step(self, dt: float, actual_rpm: float) -> None:
        self.position_mm += actual_rpm * RPM_TO_MM_PER_S * dt
        self._update_outputs()

    def _update_outputs(self) -> None:
        self.encoder_pulses = int(round((self.position_mm / MM_PER_REV) * PULSES_PER_REV))
        if self.broken:
            self.load_n = 0.0
            return

        if self.position_mm > self.slack_mm:
            raw_load = self.stiffness_n_per_mm * (self.position_mm - self.slack_mm)
        elif self.position_mm < -self.slack_mm:
            raw_load = self.stiffness_n_per_mm * (self.position_mm + self.slack_mm)
        else:
            raw_load = 0.0

        if self.break_load_n is not None and abs(raw_load) >= abs(self.break_load_n):
            self.broken = True
            self.load_n = 0.0
        else:
            self.load_n = raw_load

    def read_sensors(self) -> tuple[float, float, int]:
        """Return noisy (load_n, disp_mm, encoder_pulses) matching STM32 I2C readings."""
        load = self.load_n + (self._rng.gauss(0.0, self.noise_load_std) if self.noise_load_std > 0 else 0.0)
        disp = self.position_mm + (self._rng.gauss(0.0, self.noise_disp_std) if self.noise_disp_std > 0 else 0.0)
        return load, disp, self.encoder_pulses


class STM32FirmwareEmulator:
    """
    Emulates the STM32 microcontroller + Modbus RTU motor drive.
    """

    def __init__(
        self,
        plant: Optional[MechanicalPlant] = None,
        drive_acc_rpm_s: float = 8000.0,
        drive_dec_rpm_s: float = 10000.0,
        start_latency_s: float = 0.025,
        velset_latency_s: float = 0.003,
    ):
        self.plant = plant or MechanicalPlant()
        self.drive_acc_rpm_s = drive_acc_rpm_s
        self.drive_dec_rpm_s = drive_dec_rpm_s
        self.start_latency_s = start_latency_s
        self.velset_latency_s = velset_latency_s

        # Firmware state mirroring Uniaxial_firmware.c
        self.current_velocity: int = 0
        self.current_acc: int = 50
        self.current_dec: int = 50
        self.motor_running: bool = False
        self.target_velocity: int = 0
        self.actual_velocity: float = 0.0
        self.kill_active: bool = False

        # Fault-injection / telemetry counters
        self.drop_next_stops: int = 0
        self.commands_received: list[str] = []
        self.stops_received: int = 0
        self.stops_dropped: int = 0

        # Delayed command activation timestamp (simulating Modbus UART transfer)
        self._pending_cmd_time: float = 0.0
        self._pending_target_vel: Optional[int] = None
        self._pending_running: Optional[bool] = None

        self._rx_buf = bytearray()
        self._lock = threading.Lock()

        # Schedule timers for 50 Hz sensor + 20 Hz encoder
        self._last_sensor_tx = 0.0
        self._last_enc_tx = 0.0

    def feed_bytes(self, data: bytes, now: float) -> None:
        """Accept raw UART2 bytes from host PC and process newline/CR-terminated commands."""
        with self._lock:
            for b in data:
                if b in (10, 13):  # '\n' or '\r'
                    if self._rx_buf:
                        cmd = self._rx_buf.decode("utf-8", errors="ignore").strip()
                        self._rx_buf.clear()
                        if cmd:
                            self._process_command(cmd, now)
                elif len(self._rx_buf) < 63:
                    self._rx_buf.append(b)

    def _process_command(self, cmd: str, now: float) -> None:
        self.commands_received.append(cmd)

        if cmd.startswith("VEL:"):
            try:
                v = int(cmd[4:].strip())
                if MIN_MOTOR_RPM <= v <= MAX_MOTOR_RPM:
                    self.current_velocity = v
            except ValueError:
                pass
        elif cmd.startswith("ACC:"):
            try:
                a = int(cmd[4:].strip())
                if 0 <= a <= 3000:
                    self.current_acc = a
            except ValueError:
                pass
        elif cmd.startswith("DEC:"):
            try:
                d = int(cmd[4:].strip())
                if 0 <= d <= 3000:
                    self.current_dec = d
            except ValueError:
                pass
        elif cmd == "START":
            if not self.kill_active:
                self._pending_running = True
                self._pending_target_vel = self.current_velocity
                self._pending_cmd_time = now + self.start_latency_s
        elif cmd.startswith("VELSET:"):
            if self.motor_running and not self.kill_active:
                try:
                    v = int(cmd[7:].strip())
                    v = max(MIN_MOTOR_RPM, min(MAX_MOTOR_RPM, v))
                    self._pending_target_vel = v
                    self._pending_cmd_time = now + self.velset_latency_s
                except ValueError:
                    pass
        elif cmd == "STOP":
            self.stops_received += 1
            if self.drop_next_stops > 0:
                self.drop_next_stops -= 1
                self.stops_dropped += 1
                return
            self.motor_running = False
            self.target_velocity = 0
            self._pending_running = None
            self._pending_target_vel = None

    def trigger_killswitch(self) -> list[bytes]:
        with self._lock:
            self.kill_active = True
            self.motor_running = False
            self.target_velocity = 0
            self.actual_velocity = 0.0
            return [b"KILLSWITCH\r\n"]

    def clear_killswitch(self) -> None:
        with self._lock:
            self.kill_active = False

    def step(self, dt: float, now: float) -> list[bytes]:
        """Advance motor & specimen physics by dt and return any UART TX frames due."""
        tx_frames: list[bytes] = []
        with self._lock:
            if self._pending_target_vel is not None and now >= self._pending_cmd_time:
                if self._pending_running is not None:
                    self.motor_running = self._pending_running
                    self._pending_running = None
                self.target_velocity = self._pending_target_vel
                self._pending_target_vel = None

            desired = float(self.target_velocity) if self.motor_running else 0.0
            diff = desired - self.actual_velocity
            rate = self.drive_acc_rpm_s if abs(desired) >= abs(self.actual_velocity) else self.drive_dec_rpm_s
            max_step = rate * dt
            if abs(diff) <= max_step:
                self.actual_velocity = desired
            elif diff > 0:
                self.actual_velocity += max_step
            else:
                self.actual_velocity -= max_step

            self.plant.step(dt, self.actual_velocity)

            # 50 Hz LOAD/DISP frame (every 20 ms)
            if self._last_sensor_tx == 0.0 or (now - self._last_sensor_tx) >= 0.020:
                self._last_sensor_tx = now
                load_n, disp_mm, _ = self.plant.read_sensors()
                line = f"LOAD:{load_n:+.2f},DISP:{disp_mm:+.3f}\r\n".encode("ascii")
                tx_frames.append(line)

            # 20 Hz Encoder frame (every 50 ms)
            if self._last_enc_tx == 0.0 or (now - self._last_enc_tx) >= 0.050:
                self._last_enc_tx = now
                _, _, pulses = self.plant.read_sensors()
                tx_frames.append(f"E:{pulses}\r\n".encode("ascii"))

        return tx_frames


class VirtualSerialPort:
    """
    pyserial.Serial-compatible in-process transport backed by STM32FirmwareEmulator.

    Runs the firmware + specimen physics in real time on a daemon thread so
    SerialHandler.read_loop() and SerialHandler.send_cmd()/send_velset() operate
    identically to a physical USB-UART connection.
    """

    def __init__(
        self,
        firmware: Optional[STM32FirmwareEmulator] = None,
        physics_dt: float = 0.005,
        time_scale: float = 1.0,
    ):
        self.firmware = firmware or STM32FirmwareEmulator()
        self.physics_dt = physics_dt
        self.time_scale = max(1.0, float(time_scale))
        self._rx_queue: queue.Queue[bytes] = queue.Queue(maxsize=2000)
        self.is_open = True
        self._running = True
        self._sim_now = 0.0
        self._time_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        last_wall = time.perf_counter()
        while self._running and self.is_open:
            wall = time.perf_counter()
            wall_dt = min(0.05, max(0.0, wall - last_wall))
            last_wall = wall
            sim_dt = wall_dt * self.time_scale
            if sim_dt > 0.0:
                with self._time_lock:
                    self._sim_now += sim_dt
                    now = self._sim_now
                frames = self.firmware.step(sim_dt, now)
                for frame in frames:
                    try:
                        self._rx_queue.put_nowait(frame)
                    except queue.Full:
                        try:
                            self._rx_queue.get_nowait()
                            self._rx_queue.put_nowait(frame)
                        except queue.Empty:
                            pass
            time.sleep(self.physics_dt)

    def readline(self) -> bytes:
        if not self.is_open:
            return b""
        try:
            return self._rx_queue.get(timeout=0.01)
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> int:
        if not self.is_open:
            return 0
        with self._time_lock:
            now = self._sim_now
        self.firmware.feed_bytes(data, now)
        return len(data)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        self.is_open = False
        self._running = False
        if self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def inject_line(self, line: bytes) -> None:
        """Inject a raw firmware line (e.g., OVERLOAD: or KILLSWITCH) into RX stream."""
        if self.is_open:
            self._rx_queue.put_nowait(line)


def attach_virtual_serial(serial_handler, port: VirtualSerialPort) -> None:
    """Attach a VirtualSerialPort to SerialHandler and start its real read_loop thread."""
    if serial_handler.is_connected():
        serial_handler.disconnect()
        time.sleep(0.05)

    serial_handler.ser = port
    serial_handler.running = True
    serial_handler._is_connected_status = True
    serial_handler.read_thread = threading.Thread(target=serial_handler.read_loop, daemon=True)
    serial_handler.read_thread.start()
    serial_handler.connection_status_changed.emit(True, "Connected to HIL STM32 Simulator @ 115200")
