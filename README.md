# InsituMicron GUI - v4.1 (IITM LAB Uniaxial System)

> Production-grade desktop control, real-time data acquisition, and material analysis software for the **InsituMicron Uniaxial Universal Testing Machine (UTM)**.  
> Official Repository: [https://github.com/aravind-0356/InsituMicron-GUI](https://github.com/aravind-0356/InsituMicron-GUI)  
> Version: **v4.1.1 (Tier-1 Development)**  
> Target Deployment: **IITM LAB UNIAXIAL SYSTEM ONLY**

---

> [!IMPORTANT]
> ### SYSTEM DEPLOYMENT MATRIX AND SCOPE NOTICE
> - **v4.1 (This Software Release)**: Configured, tuned, and validated **exclusively for the IITM LAB UNIAXIAL system**. All legacy biaxial panels, NI-DAQmx hardware dependencies, and CDAQ modules have been permanently removed.
> - **v3.2**: Maintained strictly and used for **IIT PATNA and IITM LAB BIAXIAL only**.
>
> Never deploy v4.1 on Biaxial or NI-DAQ hardware rigs. Operating parameters, kinematics, Modbus registers, and sensor communication protocols in this repository are hardwired to the IITM Lab Uniaxial electromechanical frame.

---

## 1. Summary of Changes: v3.2 to v4.1

The table below outlines the complete architectural, electrical, and control divergence between legacy v3.2 and production v4.1:

| Architectural Area | Legacy v3.2 (IIT Patna / IITM Biaxial) | Production v4.1 (IITM Lab Uniaxial Only) |
|---|---|---|
| **Target Deployment** | IIT Patna (Uniaxial) and IITM Lab (Biaxial) | **IITM LAB UNIAXIAL system only** |
| **Testing Scope** | Uniaxial (primary) with legacy Biaxial UI retained | **Strictly Uniaxial only**. All multi-axis code permanently removed |
| **Sensor Interface** | NI-DAQ USB-6001 analog voltage acquisition (AI0, AI1) | **Pure Embedded Digital**: Seetharaman load cell (I2C2) + Micro-Epsilon LVDT (USART3) |
| **External DAQ Hardware** | Required (NI-DAQmx runtime, USB-6001 card, analog breakout) | **Stripped completely**: 0 external DAQ card dependencies; direct STM32 telemetry |
| **Actuator & Drive** | Generic velocity drive commands via UART | **Leadshine ELD2-RS7020B** DC servo driver via isolated Modbus RTU (USART1, 115200 8N2) |
| **Motor & Feedback** | Standard stepper/servo without absolute feedback | **Leadshine ELVM4010V48EH-M17-HD** servo motor with 17-bit magnetic multiturn absolute encoder |
| **Encoder Memory** | None (position lost on power-off) | **Battery-backed multiturn memory** (CABLE-BMAD*M*-223, 3+ year battery lifespan) |
| **Mechanical Kinematics** | Direct drive / generic lead screw | **800:1 planetary gearbox reduction** + 3.0 mm pitch lead screw (0.375 nm/pulse resolution) |
| **Crosshead Speed Range** | Uncalibrated RPM | **0.001 to 11.25 mm/min** (0.1875 mm/s max at 3000 RPM; conversion: `RPM = mm/min * 266.6667`) |
| **Electrical Safety** | Software-only threshold stop in DAQWorker | **Hardwired 230V AC Schneider contactor latching (K1)** + PB4 Modbus STOP interlock + dual software bounds |
| **Closed-Loop Control** | Manual jog and basic preload auto-stop | **Independent Force & Displacement PID loops** (`PIDController`) with live `VELSET:` writes (~2 ms) |
| **Multi-Phase Testing** | Single manual test execution | **TestEngine FSM** supporting multi-phase test recipes (`.utm` JSON format in `methods/`) |
| **Material Analysis** | Post-test raw CSV / Excel export only | **Integrated MaterialAnalysisEngine** (SciPy modulus, yield, UTS, toughness) + automated PDF reporter |
| **Illumination Control** | Edmund Optics coaxial spot light via DAQ AO0 (0-10V) | **Stripped**: Machine vision handled via FLIR USB3 industrial camera under PySpin SDK |

---

## 2. Safety Systems and Electrical Interlocks

Safety-critical hardware and firmware interlocks take precedence over all software commands:

```
[ 230V AC Mains ]
       │
       ▼
[ 2-Pole 10A MCB ]
       │
       ├──[ Green Start Button ]──( Energizes Coil K1 )──┐
       │                                                 ▼
       ├──[ Red Mushroom E-Stop ]──( Breaks Coil K1 )──► [ Schneider LC1E0910M7 Contactor ]
       │                                                 │   ├── Latch: Pole 1 maintains coil circuit
       │                                                 │   └── Power: Poles 2 & 3 switch 230V AC
       │                                                 ▼
       │                                        [ Mean Well LRS-350-24 SMPS (24V DC) ]
       │                                                 │
       │                                                 ▼
       │                                        [ Leadshine ELD2-RS7020B Servo Driver ]
       │
       └──[ E-Stop Auxiliary NO Contact ]
                 │
                 ▼ (Pulls STM32 PB4 LOW upon E-stop actuation)
          [ STM32 Nucleo-F446RE ] ──( Modbus STOP via USART1 )──► Motor decelerates actively
```

### Safety Features in v4.1:
1. **Physical 230V AC Contactor Isolation**: Hitting the front-panel Emergency Stop button mechanically breaks the 230V AC coil circuit to contactor K1, instantly removing AC mains from the Mean Well 24V SMPS.
2. **Auxiliary Modbus STOP Interlock**: A dedicated normally-open auxiliary contact on the E-stop switch pulls STM32 pin PB4 to GND when hit. The firmware superloop immediately transmits high-priority Modbus STOP frames over USART1 to decelerate the motor actively while the SMPS capacitor bank discharges.
3. **Dual Software Guard Bounds**: `machine_config.json` enforces hard cutoffs:
   - Maximum Load: `+10,000 N` (tension) / `-10,000 N` (compression)
   - Crosshead Displacement: `0.0 mm` to `10.0 mm` linear travel
   - Breach triggers instant `STOP`, halts CSV recording, and locks out motion until manually cleared.

---

## 3. System Architecture and Hardware Stack

The IITM Lab Uniaxial test frame combines sub-nanometer drive precision with direct digital sensor acquisition:

```
┌──────────────────────────────────────────────────────────────────────────┐
│  HOST OPERATOR PC (Windows 10/11 x64)                                    │
│  GUI_v4 Application (PySide6 Qt6)                                        │
│  - Real-time pyqtgraph visualization @ 10 Hz                             │
│  - Multi-threaded serial telemetry handler @ 20 Hz                       │
│  - SciPy material analysis engine & automated PDF test reporter          │
└─────────────────────────────────┬────────────────────────────────────────┘
                                  │ USB Virtual COM Port (115200 baud, 8N1)
                                  ▼
┌──────────────────────────────────────────────────────────────────────────┐
│  EMBEDDED CONTROLLER: STM32 Nucleo-F446RE (ARM Cortex-M4 @ 84 MHz)       │
│  Firmware: Uniaxial_I2C (STM32CubeIDE v1.18.1)                           │
├──────────────────────────────────────────────────────────────────────────┤
│  USART1 (115200 8N2) ──► Waveshare RS-485 Isolator ──► Leadshine Driver  │
│  USART2 (115200 8N1) ──► Host PC USB-Serial Stream (LOAD:...,DISP:...)   │
│  USART3 (256000 9N1) ──► Micro-Epsilon DTD-10G8 LVDT Controller          │
│  I2C2   (100 kHz)    ──► Seetharaman Sanket-S Load Cell Conditioner      │
│  PB4    (EXTI Falling)──► E-Stop Auxiliary Status Input                  │
└─────────────────────────────────┬────────────────────────────────────────┘
                                  │
      ┌───────────────────────────┼───────────────────────────┐
      ▼                           ▼                           ▼
[ Leadshine Servo Drive ]   [ Micro-Epsilon LVDT ]     [ Seetharaman Load Cell ]
ELD2-RS7020B (Modbus ID 1)  DTD-10G8 Controller        Sanket-S DIN Conditioner
ELVM4010V48EH-M17-HD Motor  17-byte binary stream      7-bit I2C address 0x17
800:1 Planetary Gearbox     -6.0 mm firmware tare      Vendor calibrated 10 kN
3.0 mm pitch lead screw     0.0 to 10.0 mm stroke      Auto 9-clock I2C recovery
Resolution: 0.375 nm/pulse
```

### Motion and Kinematics Conversion Formulas
- **Gearbox Reduction**: 800:1 planetary reducer
- **Lead Screw Pitch**: 3.0 mm per shaft revolution
- **Electronic Gear Ratio**: 10,000 pulses/motor rev (`PA0.08 = 10000`)
- **Linear Resolution**: `3.0 mm / (800 * 10,000) = 0.375 nm / pulse` (`3.75e-7 mm/pulse`)
- **Maximum Speed**: 3000 RPM motor velocity = `11.25 mm/min` (`0.1875 mm/s`)
- **Velocity Conversion**:
  $$\text{Motor RPM} = \text{Crosshead Speed (mm/min)} \times 266.6667$$

---

## 4. Software Architecture (GUI_v4)

The software architecture strictly decouples the high-speed serial control loop from the Qt user interface:

```
┌──────────────────────────────────────────────────────────┐
│  PRESENTATION LAYER (Main GUI Thread)                    │
│  MainWindow, Panels, Controllers, Dialogs                │
│  - Reads state, emits user signals, renders pyqtgraph    │
│  - Files: gui.py, gui_panels.py, gui_test_views.py,     │
│           gui_analysis.py, controllers.py                │
└────────────────────────┬─────────────────────────────────┘
                         │ Qt Queued Signals (Payloads copied with .copy())
┌────────────────────────▼─────────────────────────────────┐
│  CONTROL LAYER (data_thread)                             │
│  DataWorker, TestEngine, PIDController, RampGenerator    │
│  - Parses 20 Hz serial frames (LOAD, DISP, E:...)        │
│  - Computes independent Force/Displacement PID loops     │
│  - Dispatches VELSET: Modbus writes via SerialHandler    │
│  - Files: data_worker.py, pid_controller.py,             │
│           test_engine.py                                 │
└────────────────────────┬─────────────────────────────────┘
                         │ SerialHandler (Thread-safe write lock)
┌────────────────────────▼─────────────────────────────────┐
│  HARDWARE INTERFACE LAYER                                │
│  SerialHandler -> STM32 Virtual COM Port                 │
│  Files: serial_handler.py                                │
└──────────────────────────────────────────────────────────┘
```

### Core Software Modules

| Module | Location | Description |
|---|---|---|
| `main.py` | Root | Application entry point, high-DPI scaling, application icon initialization |
| `gui.py` | Root | `MainWindow` container, tab management, camera acquisition dispatch |
| `data_worker.py` | Root | Core background worker on `data_thread`: serial parser, tare offsets, PID dispatch, CSV writer |
| `controllers.py` | Root | Decoupled controllers: `HomingController`, `RecordingController`, `GraphController`, `ErrorManager` |
| `gui_test_views.py` | Root | Production test views: `UniaxialMotorControlPanel`, `SensorDisplayPanel`, `TestDashboardPanel` |
| `pid_controller.py` | Root | Anti-windup `PIDController` (derivative-on-measurement) and linear `RampGenerator` |
| `test_engine.py` | Root | State machine for sequencing multi-phase `.utm` test methods and exit conditions |
| `serial_handler.py` | Root | Thread-safe serial communications wrapper with low-latency `send_velset` method |
| `gui_analysis.py` | Root | Post-test analysis panel: curve smoothing, yield offset calculation, interactive inspection |
| `execution/material_analysis.py` | `execution/` | SciPy-based material properties calculation (Young's modulus, 0.2% yield, UTS, toughness) |
| `execution/pdf_reporter.py` | `execution/` | ReportLab PDF report generation engine with corporate branding and specimen curves |
| `machine_config.py` | Root | Hardware limit definitions and configuration loader (`config/machine_config.json`) |
| `settings.py` | Root | Persistent operator preferences, PID gains, and serial baud rates |
| `theme.py` | Root | Centralized corporate dark/teal desktop stylesheet |

---

## 5. Installation and Running from Source

### Prerequisites
- Windows 10 or Windows 11 x64
- Python 3.10.x or Python 3.11.x
- STM32 Virtual COM Port Driver (included in `drivers/stsw-stm32102`)
- Teledyne FLIR Spinnaker SDK (required only for FLIR machine vision camera acquisition)

### Setup Virtual Environment

```powershell
# Navigate to GUI_v4 root
cd "C:\Users\rohit\work\GUI files\GUI_v4"

# Create virtual environment
python -m venv venv

# Activate virtual environment
.\venv\Scripts\Activate.ps1

# Upgrade pip and install dependencies
python -m pip install --upgrade pip
pip install -r requirements.txt

# Verify openpyxl is installed for Excel data export
pip install openpyxl==3.1.5
```

### Launch Application

```powershell
python main.py
```

---

## 6. Building Standalone Executable and Installer

### 1. Compile PyInstaller Distribution
To package the desktop application into a standalone executable bundle:

```powershell
pyinstaller build.spec --noconfirm --clean
```
The compiled application output will be generated in `dist/InsituMicron_GUI/`.

### 2. Generate Inno Setup Windows Installer
Open [`installer.iss`](installer.iss) in **Inno Setup Compiler 6** and click **Compile** (or run via CLI):

```powershell
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
```
The final installer `InsituMicron_GUI_v4.1.1_Setup.exe` will be generated in `Output/`.

---

## 7. License and Custodial Ownership

- **Lead Organization**: InsituMicron Mechanical Testing Systems
- **Deployment Rig**: IITM LAB UNIAXIAL System
- **Repository**: [https://github.com/aravind-0356/InsituMicron-GUI](https://github.com/aravind-0356/InsituMicron-GUI)
- **Third-Party Libraries**:
  - PySide6: LGPL v3
  - NumPy / SciPy: BSD 3-Clause
  - PyQtGraph: MIT License
  - ReportLab: BSD License
  - openpyxl: MIT License
