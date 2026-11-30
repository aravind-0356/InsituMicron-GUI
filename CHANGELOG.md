# Changelog

All notable changes to the InsituMicron GUI are documented in this file.

## [4.1.0] - 2026-11-30

### Added
- **IITM LAB Uniaxial System Architecture**:
  - Dedicated Uniaxial testing architecture designed and calibrated exclusively for the IITM LAB Uniaxial UTM test frame.
  - Removed all legacy multi-axis UI and secondary acquisition card dependencies.
- **Pure Digital Sensor Pipeline**:
  - Direct digital acquisition of Seetharaman 10 kN load cell via Sanket-S DIN-rail signal conditioner on STM32 I2C2 (slave address 0x17) with automated 9-pulse bus recovery.
  - Direct digital acquisition of Micro-Epsilon InduSensor DTD-10G8 LVDT controller on STM32 USART3 at 256000 baud (9N1 binary stream) with firmware hardware datum offset (-6.0 mm).
- **Sub-Nanometer Closed-Loop Actuation**:
  - Modbus RTU interface (115200 8N2) to Leadshine ELD2-RS7020B DC servo driver driving ELVM4010V48EH-M17-HD brushless servo motor.
  - 800:1 planetary gearbox reduction and 3.0 mm lead screw yielding 0.375 nm/pulse resolution and 11.25 mm/min maximum crosshead speed at 3000 RPM.
  - Multi-turn magnetic absolute encoder position tracking with battery backup memory (CABLE-BMAD*M*-223).
  - High-speed `VELSET:` single-register Modbus velocity updates (~2 ms latency) during closed-loop control.
- **Independent PID Control Loops**:
  - Anti-windup, derivative-on-measurement `PIDController` in `pid_controller.py` with separate gain sets for Force Control and Displacement Control.
  - Linear `RampGenerator` for dynamic moving setpoint generation.
- **Multi-Phase Test Engine**:
  - State machine (`test_engine.py`) executing multi-phase `.utm` JSON test recipes with configurable exit conditions (force reached, displacement reached, break detected, time elapsed).
- **Integrated Material Analysis Engine**:
  - Post-test material properties extraction in `execution/material_analysis.py` using SciPy (Young's modulus, 0.2% offset yield strength, ultimate tensile strength, toughness).
  - Automated PDF report generation via ReportLab in `execution/pdf_reporter.py` with embedded curves and specimen data.
- **Hardware Safety Systems**:
  - Hardwired 230V AC Schneider contactor latching circuit (K1) de-energized by emergency stop button.
  - STM32 PB4 auxiliary contact sensing for instant Modbus STOP broadcast over RS-485 while 24V SMPS decays.
  - Dual software safety limits (+/- 10,000 N force, 0 to 10 mm displacement) in `machine_config.json`.

### Changed
- **Removed External DAQ Dependencies**: Completely stripped NI-DAQmx, USB-6001 dependencies, and analog breakout requirements.
- **Unified 20 Hz Telemetry**: Telemetry stream direct from STM32 Virtual COM port (`LOAD:%.3f,DISP:%.4f\r\n` and `E:%ld\r\n`).
- **Thread Boundary Integrity**: Strict queued signals between `DataWorker` on `data_thread` and GUI widgets with deep copies on emitted payloads.

---

## [3.2.1] - 2026-11-18

### Fixed
- **Displacement Safety Guard Spam & Ghost Value Prevention**:
  - Filtered out simulated devices from `detect_daq_device()` in `daq_handler.py`.
  - Added hysteresis deadbands to displacement lower and upper safety guards in `daq_handler.py`.
  - Added system mode gating to prevent Uniaxial guards from false triggering during Biaxial operations.

---

## [3.2.0] - 2026-06-24

### Added
- **Analysis & Reporting Page**: Added comprehensive analysis tab linked to `MaterialAnalysisEngine`.
- **Scalebar Annotation Burning**: Integrated scale bar utility for Navitar zoom positions.
- **Manual Image Capture**: Single-frame capture capability.
- **Dual-Protection Actuator Safety Latches**: Continuous load monitoring safeguard.
- **Edmund Optics Coaxial Spot Light Controller**: Added `light_controller.py` via NI-DAQ AO0.

---

## [2.1.1] - Legacy (IIT Jammu Deployment)
- Original release using STM32 + ADS1115 (I2C ADC) over serial stream.
