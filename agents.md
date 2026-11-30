# AGENTS.md
# Universal Testing Machine — Uniaxial Control Software
# Version: 4.1.1 (Tier-1 Development)
# Last Updated: 2026
# Owner: Sa

---

## HOW TO USE THIS DOCUMENT

This file is the single source of truth for every AI agent and human developer
working in this repository. It is organized into three layers of decreasing
abstraction:

- **Layer 1 — Directive:** Non-negotiable identity and safety rules. Read this
  first. No task description overrides anything in Layer 1.
- **Layer 2 — Orchestration:** Architecture, threading, data flow, and system
  design. Read this before writing any new class, file, or signal.
- **Layer 3 — Execution:** Naming conventions, file structure, coding standards,
  and format specs. Read this before writing any function or method.

After every completed task, run the **Self-Annealing Loop** at the bottom of
this document. An agent that skips this step has not completed its task.

---

## LAYER 1 — DIRECTIVE (Project Identity and Absolute Rules)

### 1.1 Project Identity

This is a **production-grade, industrial desktop application** for controlling a
Uniaxial Universal Testing Machine (UTM). It is built with Python and PySide6.

This software is the **sole operator interface** for real electromechanical
hardware that applies physical force to test specimens. Errors in control logic,
threading, or safety handling have direct physical consequences. Treat every
line of code as safety-critical.

**This is not a prototype, demo, or hobby project.**

The design standard is equivalent to commercial UTM software (Instron Bluehill,
Zwick testXpert III, MTS TestSuite). All architectural decisions must be made
with that bar in mind.

### 1.2 Scope — Uniaxial Only

This codebase handles **only the Uniaxial test mode**. There is no Biaxial
mode, no NI-DAQmx dependency, and no CDAQ hardware. The following are
permanently out of scope and must never be re-introduced:

- `DAQWorker`, `DAQController`, `CDAQWorker`
- `LightController`, `daq_handler.py`, `cdaq_handler.py`
- `BiaxialMotorControlPanel`
- Any NI-DAQmx import or settings key
- Any reference to biaxial sensors, biaxial preload, or 4-channel load arrays

If any file from the legacy codebase is copied into this project, strip all
Biaxial and NI DAQ code before use. The agent must verify no such code exists
before marking a task complete.

### 1.3 Absolute Rules — Never Violate

These rules apply to every file, every function, and every task. No exception
is acceptable regardless of how the task is framed.

- **NEVER** write to hardware (serial send, motor command) without an explicit
  user confirmation gate when the action is not part of a running test sequence.
- **NEVER** write to a shared data structure from two threads without lock
  protection (`threading.Lock` or `QMutexLocker`).
- **NEVER** emit a Qt Signal that carries a `list` or `dict` without `.copy()`
  on the payload at the point of emission. Raw references across thread
  boundaries are a data race.
- **NEVER** call `QWidget` methods or modify UI state from any thread other than
  the main Qt GUI thread. Use signals to cross thread boundaries.
- **NEVER** use `time.sleep()` in any hot path, event loop, or thread that
  services the GUI. It blocks the event loop and corrupts control timing.
- **NEVER** suppress an exception with a bare `except: pass` in any code path
  that touches hardware, file I/O, or the PID control loop.
- **NEVER** commit placeholder logic (e.g., `TODO`, `pass`, stub functions) in
  any safety-critical path: motor stop, overload handling, latch reset,
  phase exit conditions.
- **NEVER** use `time.strftime` or `datetime.now()` as a precision timing source
  inside the control loop. Use `time.perf_counter()` exclusively for dt
  computation.
- **NEVER** place `import` statements inside a hot-path method (e.g.,
  `process_line`). All imports must be at module level. Importing inside a loop
  that runs at 50 Hz causes repeated module lookup overhead and breaks
  PyInstaller static analysis.

### 1.4 Hardware Safety Contract

Before any code that commands motor motion is executed, all three of the
following conditions must be true:

1. Serial connection to STM32 is confirmed — `SerialHandler.is_connected()`
   returns `True`
2. Load cell and displacement sensor are returning valid (non-NaN, non-zero)
   readings — at least one serial frame has been successfully parsed since
   connection
3. No safety latch is currently active — `_overload_fired` is `False`,
   `_disp_upper_latch` is `False`, `_disp_lower_latch` is `False`

If any condition is false, the motion command must be rejected silently and
logged at WARNING level. A `QMessageBox` is shown only for operator-initiated
actions, not for automated control loop rejections.

---

## LAYER 2 — ORCHESTRATION (Architecture and System Design)

### 2.1 Hardware Stack

```
Load Cell
    └── Digital Signal Conditioner (I2C)
            └── STM32 (reads via I2C, scans at 50 Hz)
                    └── UART/USB (115200 baud, pyserial)
                            └── SerialHandler → DataWorker → GUI

LVDT Displacement Sensor
    └── Digital Signal Conditioner (I2C)
            └── STM32 (reads via I2C, same scan loop as load cell)
                    └── UART/USB (same serial port as above)
                            └── SerialHandler → DataWorker → GUI

Motor Drive (Modbus RTU)
    └── USART1 on STM32
            └── STM32 receives velocity commands from GUI via UART/USB
                    └── GUI → SerialHandler → STM32 → Modbus → Motor

FLIR Camera
    └── USB3 → CameraWorker (PySpin SDK) → ImageSaveWorker → TIFF files
```

**Serial data format from STM32 — confirmed working format:**

```
LOAD:+1523.45,DISP:+4.872\r\n
```

- Load is in **Newtons (N)** — no unit conversion required in the parser
- Displacement is in **millimetres (mm)**
- Both values are signed floats with 2 decimal places minimum
- The tagged format (`LOAD:`, `DISP:`) is mandatory
- The bare-CSV fallback parser in the current `data_worker.py` is a temporary
  measure only and must be removed once firmware output is validated on hardware

**Encoder position messages:**

```
E:<int32>\r\n
```

**Firmware safety events:**

```
KILLSWITCH\r\n
OVERLOAD:<details>\r\n
```

All other line formats are silently discarded by `DataWorker`.

### 2.2 Serial Command Set (GUI → STM32)

| Command | Direction | Description |
|---|---|---|
| `VEL:<int>` | GUI → STM32 | Set velocity (RPM). Takes effect on next START. |
| `START` | GUI → STM32 | Start motor using full Modbus init sequence. Used **once per phase**. |
| `STOP` | GUI → STM32 | Stop motor immediately (single Modbus frame). |
| `VELSET:<int>` | GUI → STM32 | Update running motor velocity without re-init. Used exclusively by PID loop during test. |
| `ACC:<int>` | GUI → STM32 | Set acceleration profile (RPM/s). |
| `DEC:<int>` | GUI → STM32 | Set deceleration profile (RPM/s). |

**Critical rule:** `START` is sent **once** at the beginning of each test phase
to initialize the motor drive. All subsequent velocity adjustments during that
phase use `VELSET:` only — a single Modbus register write at ~2ms latency.
Sending `START` mid-phase resets the drive state and causes a velocity spike.

### 2.3 Software Architecture — Three Layers

```
┌──────────────────────────────────────────────────────────┐
│  PRESENTATION LAYER  (Qt main thread)                    │
│  MainWindow, Panels, Controllers, Dialogs                │
│  Reads state — emits user signals — renders updates      │
│                                                          │
│  Files: gui.py, gui_panels.py, gui_test_views.py,        │
│         gui_method_builder.py, gui_execution.py,         │
│         gui_analysis.py, controllers.py                  │
└────────────────────────┬─────────────────────────────────┘
                         │ Qt Signals / Slots (queued, cross-thread safe)
┌────────────────────────▼─────────────────────────────────┐
│  CONTROL LAYER  (data_thread)                            │
│  DataWorker, TestEngine, PIDController, RampGenerator    │
│  Runs hot loop — parses serial — commands motor          │
│                                                          │
│  Files: data_worker.py, test_engine.py, pid_controller.py│
└────────────────────────┬─────────────────────────────────┘
                         │ SerialHandler (thread-safe write lock)
┌────────────────────────▼─────────────────────────────────┐
│  HARDWARE LAYER                                          │
│  SerialHandler → STM32 → Modbus → Motor Drive            │
│  STM32 → I2C → Signal Conditioners → Sensors            │
│                                                          │
│  Files: serial_handler.py                                │
└──────────────────────────────────────────────────────────┘
```

The Presentation Layer **never** touches hardware directly. All motor commands
route through `SerialHandler` methods only. The Control Layer **never** touches
Qt widgets directly. It emits signals and returns.

### 2.4 Thread Model

| Thread | Owner Object | Responsibility |
|---|---|---|
| Main (Qt GUI) | Qt event loop | All widget rendering, event handling, user input |
| `data_thread` | `DataWorker` | Serial parsing, PID loop, TestEngine tick, CSV recording |
| `cam_thread` | `CameraWorker` | FLIR camera acquisition, image display dispatch |
| `save_thread` | `ImageSaveWorker` | TIFF write from queue (daemon thread) |
| `rec_thread` | `DataWorker._recording_loop` | Timed CSV snapshot loop (daemon thread) |

There are **no other threads**. Do not introduce additional threads without
updating this table and documenting the lock contract in a code comment at the
thread boundary.

`DataWorker` lives on `data_thread` via `moveToThread()`. All its `@Slot`
methods execute on `data_thread`. All its `Signal` emissions cross to the main
thread via Qt's queued connection. This pattern must not be changed.

### 2.5 DataWorker — Full Responsibility Inventory

`DataWorker` (in `data_worker.py`) is the most critical class in the codebase.

**Owns:**
- Parsing incoming serial lines from STM32
- Maintaining `_uni_load_filtered` and `_uni_disp_filtered` (3-sample median filter)
- Maintaining `_uni_load_offset` and `_uni_disp_offset` (software tare)
- Ticking `PIDController` on every valid incoming data frame
- Ticking `TestEngine` state machine on every valid incoming data frame
- Dispatching `VELSET:` commands to `SerialHandler` during closed-loop control
- Rate-limited emission of `ui_update` (30 Hz) and `plot_update` (10 Hz)
- CSV recording via `CSVWriter` on a background `rec_thread`
- Break detection (mutex-protected via `_break_mutex`)
- Encoder data forwarding via `encoder_updated` signal
- Overload and kill switch detection and abort propagation

**Does not own:**
- UI state of any kind
- QWidget references
- Plot curve objects
- Recording folder paths (passed in from `RecordingController`)
- Camera worker references

### 2.6 DataWorker Signal Inventory

| Signal | Signature | Approx. Rate | Notes |
|---|---|---|---|
| `ui_update` | `Signal(dict)` | 30 Hz | Keys: `_source`, `uni_load`, `uni_disp`, `uni_zero_L`, `uni_zero_D` |
| `plot_update` | `Signal(dict)` | 10 Hz | Keys: `_source`, `time`, `uni_L`, `uni_D`. Lists must be `.copy()`'d. |
| `break_detected_stop` | `Signal(str)` | Event | Message string only |
| `overload_detected` | `Signal(str)` | Event | Raw line from STM32 |
| `request_image_save` | `Signal()` | Recording rate | No payload |
| `recording_error` | `Signal(str)` | Event | Error description |
| `encoder_updated` | `Signal(int)` | ~20 Hz | Raw encoder pulse count |
| `test_state_changed` | `Signal(str)` | Event | One of: `IDLE`, `RUNNING`, `PHASE_COMPLETE`, `TEST_COMPLETE`, `ABORTED` |
| `test_phase_changed` | `Signal(str, int)` | Event | `(phase_name, phase_index)` |
| `test_complete` | `Signal(dict)` | Event | Keys: `peak_load`, `peak_disp`, `break_detected` |
| `test_aborted` | `Signal(str)` | Event | Abort reason string |
| `pid_status_update` | `Signal(dict)` | 10 Hz | Keys: `setpoint`, `actual`, `error`, `velocity_cmd` |
| `phase_progress_update` | `Signal(float)` | Per frame | 0.0–1.0 ramp completion fraction |
| `preload_finished` | `Signal()` | Event | No payload |

### 2.7 PID Controller Architecture

Two separate `PIDController` instances exist in `DataWorker`:

- `_pid_force` — active when `TestPhase.control_mode == "force"`
- `_pid_disp` — active when `TestPhase.control_mode == "displacement"`

Both share the same class but have independent state and independent gains
loaded from `settings.py`. The active controller is selected at phase start.

**Design decisions that must not be changed:**

- `dt` computed from `time.perf_counter()` delta between frames — never assumed
  constant
- Anti-windup: integral is frozen when output is saturated
- Derivative on measurement, not error — prevents derivative kick at setpoint
  step changes
- Output in RPM, clamped to `[velset_min_rpm, velset_max_rpm]`
- PID state is **reset at every phase transition** via `pid.reset()`

### 2.8 Ramp Generator

`RampGenerator` (in `pid_controller.py`) provides the moving setpoint.

- `start(value_start, value_target, rate)` — called once at phase start
- `tick()` — called each PID frame, returns current setpoint
- Formula: `setpoint = value_start + rate × (t - t_start)`, clamped to target
- `is_complete` is set to `True` when setpoint reaches target
- Rate units: N/s for force, mm/s for displacement

### 2.9 Test Engine State Machine

`TestEngine` (in `test_engine.py`) sequences test phases, ticked by `DataWorker`
on every incoming serial frame.

**States:**

```
IDLE ──► RUNNING ──► PHASE_COMPLETE ──► RUNNING  (next phase)
                  └──────────────────► TEST_COMPLETE
                  └──────────────────► ABORTED
```

**Per-frame execution order in `DataWorker.process_line()`:**

```
1. Parse serial line → raw_load, raw_disp
2. Apply median filter → filtered values
3. Apply tare offsets → tared_load, tared_disp
4. If engine.state == RUNNING:
       a. tick RampGenerator → setpoint
       b. tick active PIDController(setpoint, measured) → vel_cmd
       c. SerialHandler.send_velset(vel_cmd)
       d. check exit condition for current phase
       e. if met → _complete_phase() → _start_current_phase() if phases remain
5. Check global safety limits
6. If breached → abort() + STOP
7. Rate-limited emissions: ui_update, plot_update, pid_status_update
```

**Exit condition types:**

| Class | Trigger |
|---|---|
| `ForceReached` | `abs(load - target) <= tolerance` for N consecutive samples |
| `DisplacementReached` | `abs(disp - target) <= tolerance` |
| `TimeElapsed` | Phase active for `duration_s` seconds |
| `BreakDetected` | Load dropped by `drop_threshold_n` from peak for N samples |

### 2.10 Test Method File Format (.utm)

Test methods are JSON files with `.utm` extension. They are user data stored
in a writable directory — never bundled inside the PyInstaller executable.

```json
{
  "format_version": 1,
  "name": "ISO 527 Tensile Test",
  "author": "",
  "created": "2025-01-01T00:00:00",
  "gauge_length_mm": 50.0,
  "global_limits": {
    "force_upper_n": 5000.0,
    "force_lower_n": -5000.0,
    "disp_upper_mm": 50.0,
    "disp_lower_mm": 0.0
  },
  "phases": [
    {
      "name": "Preload",
      "control_mode": "force",
      "target": 10.0,
      "rate": 5.0,
      "hold_time_s": 0.0,
      "auto_zero_on_complete": true,
      "exit_condition": {
        "type": "force_reached",
        "target": 10.0,
        "tolerance": 1.0,
        "persist_samples": 10
      }
    },
    {
      "name": "Ramp to Failure",
      "control_mode": "displacement",
      "target": 50.0,
      "rate": 5.0,
      "hold_time_s": 0.0,
      "auto_zero_on_complete": false,
      "exit_condition": {
        "type": "break_detected",
        "drop_threshold_n": 500.0,
        "persist_samples": 5
      }
    },
    {
      "name": "Return to Home",
      "control_mode": "displacement",
      "target": 0.0,
      "rate": 20.0,
      "hold_time_s": 0.0,
      "auto_zero_on_complete": false,
      "exit_condition": {
        "type": "position_reached",
        "tolerance": 0.1
      }
    }
  ]
}
```

### 2.11 Controller Pattern

All domain logic that does not belong in a worker thread or in a widget is
isolated in a `Controller` class — a `QObject` subclass on the main thread.

**Existing controllers (retained, functional):**
- `HomingController` — encoder-based homing state machine, config persistence
- `RecordingController` — folder creation, CSV/Excel export, camera recording
- `CaptureController` — manual single-frame capture, path resolution
- `ErrorManager` — 3-second debounce for device disconnection popups
- `GraphController` — dashboard curve management, stress/strain axis switching

**New controllers to build (Tier-1):**
- `TestMethodController` — loads `.utm` files, validates, submits to DataWorker
- `PIDConfigController` — manages gain profiles, live updates to DataWorker

Controllers own signal-to-slot wiring between panels and workers. `MainWindow`
instantiates and wires controllers. It does not contain logic.

---

## LAYER 3 — EXECUTION (Implementation Standards)

### 3.1 File Structure

```
project_root/
├── AGENTS.md                    ← This file (update when arch changes)
├── main.py                      ← Entry point, DPI config, app init
├── gui.py                       ← MainWindow, CameraWorker, ImageSaveWorker
├── data_worker.py               ← DataWorker, CSVWriter
├── controllers.py               ← All QObject controllers
├── gui_panels.py                ← ConnectionPanel, SamplePanel, plot utilities
├── gui_test_views.py            ← UniaxialMotorControlPanel, SensorDisplayPanel,
│                                   TestDashboardPanel, StyledCheckBox
├── gui_method_builder.py        ← [TO BUILD] TestMethodBuilderPanel, PhaseCard
├── gui_execution.py             ← [TO BUILD] TestExecutionPanel, PhaseTimelineWidget,
│                                   PIDStatusStrip, PhaseProgressWidget
├── test_engine.py               ← TestEngine FSM, TestPhase, TestMethod, ExitConditions
├── pid_controller.py            ← PIDController, RampGenerator
├── serial_handler.py            ← SerialHandler (send_velset added)
├── settings.py                  ← Persistent settings, DEFAULT_SETTINGS
├── constants.py                 ← PRIMARY_COLOR, ACCENT_COLOR
├── theme.py                     ← GLOBAL_STYLESHEET
├── logging_config.py            ← Logging setup, resource_path helper
├── interfaces.py                ← TypedDict payload contracts, Protocol definitions
├── gui_analysis.py              ← Analysis & Reporting panel
├── gui_method_builder.py        ← [TO BUILD — Tier-1] TestMethodBuilderPanel, PhaseCard
├── gui_execution.py             ← [TO BUILD — Tier-1] TestExecutionPanel, PhaseTimelineWidget,
│                                   PIDStatusStrip, PhaseProgressWidget
├── config/
│   └── home_config.json         ← Persisted home encoder position
├── execution/                   ← Analysis engine sub-package (NOT a Qt module)
│   ├── material_analysis.py     ← MaterialAnalysisEngine (scipy-based)
│   └── pdf_reporter.py          ← PDFReporter (reportlab-based)
├── methods/                     ← Saved test method files (.utm JSON)
│   ├── iso_527_tensile.utm
│   └── compression_default.utm
└── logs/                        ← Rotating log files
```

**Permanently removed (must not be re-added):**
`daq_handler.py`, `cdaq_handler.py`, `light_controller.py`

### 3.2 Naming Conventions

| Item | Convention | Example |
|---|---|---|
| Classes | `PascalCase` | `TestMethodController` |
| Methods / variables | `snake_case` | `load_test_method` |
| Private attributes | `_leading_underscore` | `_pid_force` |
| Qt Signals | Descriptive noun phrase | `phase_progress_update` |
| Qt Slots | `@Slot(...)` decorated, typed | `@Slot(str)` |
| Constants | `ALL_CAPS_SNAKE` | `PRIMARY_COLOR` |
| Phase names | Plain English strings | `"Ramp to Failure"` |
| Method files | Lowercase underscores | `iso_527_tensile.utm` |

### 3.3 Signal Payload Rules

- All `list` payloads must be `.copy()`'d at the point of emission.
- Dict payloads containing lists must have those lists `.copy()`'d before the
  dict is constructed for emission.
- Dict payload structures must have a matching `TypedDict` defined in
  `interfaces.py`.
- Never emit a numpy array in a signal — convert to Python `list` first.
- Never emit a `QWidget` reference in a signal.
- Dict literals created fresh at the emission site do not need an explicit
  `.copy()` — but must not reuse a dict reference that could be mutated
  elsewhere.

### 3.4 Settings Keys Reference

All keys that must exist in `DEFAULT_SETTINGS` in `settings.py`:

```
# General
sampling_rate              : int    (default 4)
break_threshold_n          : float  (default 1000.0)
last_output_folder         : str    (default "")
last_sample_id             : str    (default "Default")
save_images                : bool   (default True)
serial_baud_rate           : int    (default 115200)
window_maximized           : bool   (default True)

# PID — Force Control
pid_force_kp               : float  (default 0.5)
pid_force_ki               : float  (default 0.05)
pid_force_kd               : float  (default 0.01)

# PID — Displacement Control
pid_disp_kp                : float  (default 1.0)
pid_disp_ki                : float  (default 0.1)
pid_disp_kd                : float  (default 0.005)

# Safety limits
force_safety_upper_n       : float  (default 5000.0)
force_safety_lower_n       : float  (default -5000.0)
disp_safety_upper_mm       : float  (default 50.0)
disp_safety_lower_mm       : float  (default 0.0)

# Control loop
pid_update_rate_hz         : int    (default 50)
velset_max_rpm             : int    (default 300)
velset_min_rpm             : int    (default -300)

# Methods
methods_directory          : str    (default "./methods")

# Serial
serial_data_rate_hz        : int    (default 50)
```

### 3.5 Error Handling Standards

- All hardware interaction wrapped in `try/except` with specific exception types.
- Exceptions in the PID loop: catch, log at `ERROR`, trigger emergency `STOP`.
  Never silently swallow.
- Serial send failures: `SerialHandler` emits `connection_status_changed` →
  `ErrorManager` handles the popup.
- CSV write failures: stop recording, emit `recording_error` signal.
- Test engine phase transition failures: log at `CRITICAL`, transition to
  `ABORTED`.
- `QMessageBox` dialogs for operator-initiated actions only. Automated loop
  errors go to log and status labels.

### 3.6 Logging Standards

```python
from logging_config import get_logger
logger = get_logger(__name__)
```

| Level | When to use |
|---|---|
| `DEBUG` | PID tick values, setpoints, individual frames. High volume, file only. |
| `INFO` | Phase transitions, test start/stop, motor commands, recording events. |
| `WARNING` | Non-fatal anomalies: frame parse fail, PID saturated >2s. |
| `ERROR` | Hardware errors, CSV write failure, serial disconnect. |
| `CRITICAL` | Safety system activation, test engine state corruption. |

Never call `logger.debug()` unconditionally in the PID hot path. Gate with a
settings flag: `if get_setting("debug_pid_logging", False): logger.debug(...)`.

### 3.7 PyInstaller Compatibility

- All resource paths use `resource_path()` from `logging_config.py`.
- Method files (`.utm`) live in a writable user directory resolved at runtime.
- No `__file__` references in any module that will be frozen.
- All `import` statements at module level — never inside functions.

### 3.8 UI Component Standards

- Checkboxes: `StyledCheckBox` from `gui_test_views.py`
- Group boxes: `QGroupBox` with stylesheet pattern from `theme.py`
- Plot widgets: styled via `setup_plot_style()` from `gui_panels.py`
- Panel constructor: `__init__(self)` calls `self.init_ui()` only — no logic
- Signals at class level with a one-line docstring
- No inline `lambda` for connections with logic — extract to a named `@Slot`
- Font sizes from `theme.py` only — no hardcoded sizes in widget files

---

## CURRENT DEVELOPMENT STATE — TIER 1

### Completed Steps

| Step | Item | Status | Notes |
|---|---|---|---|
| 1 | `pid_controller.py` — PIDController, RampGenerator | **COMPLETE** | Anti-windup, derivative on measurement, perf_counter dt |
| 2 | `test_engine.py` — TestEngine FSM, all ExitConditions | **COMPLETE** | ForceReached, DisplacementReached, TimeElapsed, BreakDetected |
| 3 | `data_worker.py` — DataWorker refactored and extracted | **COMPLETE — issues flagged** | See Known Issues below |
| 4 | `serial_handler.py` — send_velset() wrapper added | **COMPLETE** | |
| 8 | `MainWindow` — Biaxial/NI DAQ wiring stripped | **COMPLETE** | New test engine signals wired |
| 9 | `settings.py` — All new DEFAULT_SETTINGS keys | **COMPLETE** | PID, safety, control, methods keys all present |

### In Progress

| Step | Item | Blocked By |
|---|---|---|
| 5 | `gui_method_builder.py` — TestMethodBuilderPanel, PhaseCard | Nothing — ready to start |
| 6 | `gui_execution.py` — TestExecutionPanel, PIDStatusStrip, PhaseTimeline | Nothing — ready to start |
| 7 | `controllers.py` — TestMethodController, PIDConfigController | Steps 5 and 6 must exist first |
| 10 | Firmware — VELSET: command, 50 Hz serial output rate | Owner action — hardware access required |

### Known Issues — Must Fix Before GUI Build Begins

These issues exist in the current backend and must be resolved before new GUI
panels are built on top of this code.

**Issue 1 — `import re` inside hot path (CRITICAL)**
`data_worker.py`, inside `process_line()`.
The regex module is imported conditionally inside the method that runs at 50 Hz.
This triggers a module lookup on every call to the `LOAD:` branch.
Fix: move `import re` to the top of `data_worker.py`. Move the pre-compiled
`UNIAXIAL_DATA_PATTERN` constant from `gui.py` to `data_worker.py` where it is
actually consumed.

**Issue 2 — Unit conversion ambiguity (HIGH)**
`data_worker.py`, bare-CSV parser branch (~line 212).
The `* 1000.0` multiplier has an inline comment: "Wait, format implies N?"
This is an unresolved ambiguity in production code. Once STM32 firmware output
is confirmed as Newtons, the bare-CSV branch must be removed entirely and no
unit conversion applied in the tagged-format branch.

**Issue 3 — Bare `pass` in `_on_phase_complete` (MEDIUM)**
`data_worker.py`, `_on_phase_complete` method.
Contains only `pass`. Must at minimum emit `test_state_changed` so the UI
can respond to individual phase completions without polling.

**Issue 4 — Misleading comment in `gui.py` (LOW)**
`gui.py`, ~line 592.
The comment `# DATA WORKER (CSV Streaming)` appears directly above `MainWindow`.
It is a leftover from before `DataWorker` was extracted. Remove it.

**Issue 5 — Pre-compiled regex in wrong module (LOW)**
`gui.py`, line 56.
`UNIAXIAL_DATA_PATTERN` is defined in `gui.py` but belongs in `data_worker.py`
where it is consumed. Move it as part of Issue 1 fix.

---

## SELF-ANNEALING LOOP

Run all seven checks after every completed task. Do not mark a task complete
until all checks pass.

**Check 1 — Thread safety**
Does any new code read or write a shared variable from a thread that does not
hold the appropriate lock? If yes: add the lock before marking complete.

**Check 2 — Signal payload copy**
Does any new or modified signal carry a `list` or a `dict` containing a `list`?
If yes: confirm `.copy()` is called at the emission point, not after.

**Check 3 — Hardware gate**
Does any new code call `send_cmd()` or `send_velset()`?
If yes: confirm all three conditions in Section 1.4 are checked before the call.

**Check 4 — Settings default**
Does any new feature read a configurable value via `get_setting()`?
If yes: confirm the key exists in `DEFAULT_SETTINGS` with a correct default.

**Check 5 — Logger present**
Does the modified or new module have `logger = get_logger(__name__)` at module
level? If not: add it.

**Check 6 — Import hygiene**
Does any new code contain an `import` statement inside a method or function
body? If yes: move it to module level before marking complete.

**Check 7 — AGENTS.md currency**
Did the task add a new file, new signal, new hardware command, new settings key,
or change the thread model?
If yes: update the relevant section of this document before marking complete.

---

## RESOLVED DECISIONS

| # | Question | Decision |
|---|---|---|
| 1 | STM32 serial format | Tagged format: `LOAD:±xxx.xx,DISP:±xxx.xx\r\n`. Load in N, disp in mm. Bare-CSV fallback removed after firmware validation. |
| 2 | Signal conditioner I2C update rate | 50 Hz for Tier-1. Increasable to 100 Hz in Tier-2. |
| 3 | `VELSET:` firmware command | Confirmed for implementation. Hardware validation pending. |
| 4 | STM32 output rate | 50 Hz for Tier-1. |
| 5 | Force-reached tolerance | Tolerance is user-configurable per phase in method builder. Persist count defaults to 10 samples. |
| 6 | Test method v1 scope | Linear ramps only. Step inputs deferred to Tier-2. |
| 7 | PID auto-tune | Deferred to Tier-2. Manual gain entry only in Tier-1. |
| 8 | Method file directory | User-configurable via settings. Default: `./methods`. Frozen builds: APPDATA subdirectory. |

---

*This document is a living specification. Update it whenever the architecture
changes. An outdated AGENTS.md is more dangerous than no AGENTS.md.*