# controllers.py
"""
Dedicated controllers extracted from MainWindow.
Each controller is a QObject that owns a specific domain of logic.
"""
import os
import re
import csv
import json
import math
import time
import zipfile
from xml.sax.saxutils import escape

import pyqtgraph as pg

from PySide6.QtCore import QObject, QTimer, Signal, Slot, Qt, QThread
from PySide6.QtWidgets import QMessageBox, QProgressDialog

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from interfaces import SensorWorkerProtocol

from logging_config import get_logger, get_user_config_dir
logger = get_logger(__name__)

# =========================================================
# ERROR MANAGER — Device error debounce
# =========================================================
class ErrorManager(QObject):
    """
    Collects device disconnection errors and shows a single consolidated
    popup after a 3-second debounce window.  If multiple devices report
    errors (hub unplug), one popup covers all of them.
    """

    def __init__(self, parent_widget):
        super().__init__(parent_widget)
        self._parent = parent_widget
        self._buffer = []           # List of (device_name, error_msg)
        self._last_flush_time = 0.0

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self._flush)

    def collect(self, device_name, error_msg):
        """Buffer a device error. Deduplicates by device name."""
        # Suppress late arrivals if a batch was shown within the last 5s
        if time.time() - self._last_flush_time < 5.0:
            logger.debug("%s error suppressed (recent flush): %s", device_name, error_msg)
            return

        existing = {e[0] for e in self._buffer}
        if device_name in existing:
            logger.debug("%s error skipped (duplicate): %s", device_name, error_msg)
            return

        self._buffer.append((device_name, error_msg))
        logger.error("%s error collected: %s", device_name, error_msg)

        if not self._timer.isActive():
            self._timer.start()

    def _flush(self):
        """Show consolidated or individual popup."""
        self._last_flush_time = time.time()
        errors = self._buffer.copy()
        self._buffer.clear()

        if not errors:
            return

        unique_names = list(dict.fromkeys(e[0] for e in errors))
        details = "\n\n".join(f"{name}:\n{msg}" for name, msg in errors)

        if len(unique_names) >= 2:
            msg_box = QMessageBox(self._parent)
            msg_box.setIcon(QMessageBox.Critical)
            msg_box.setWindowTitle("USB Hub Disconnected")
            msg_box.setText(
                f"Multiple devices lost connection simultaneously.\n\n"
                f"Affected: {', '.join(unique_names)}\n\n"
                f"Check the USB hub cable connection.")
            msg_box.setDetailedText(details)
            msg_box.setMinimumWidth(600)
            msg_box.setStyleSheet("QTextEdit { min-width: 550px; min-height: 300px; }")
            msg_box.exec()
        else:
            device_name, error_msg = errors[0]
            msg_box = QMessageBox(self._parent)
            msg_box.setIcon(QMessageBox.Critical)
            msg_box.setWindowTitle(f"{device_name} Disconnected")
            msg_box.setText(
                f"{device_name} lost connection.\n\n"
                f"Check the USB cable for this device.")
            msg_box.setDetailedText(error_msg)
            msg_box.setMinimumWidth(500)
            msg_box.setStyleSheet("QTextEdit { min-width: 450px; min-height: 200px; }")
            msg_box.exec()

# =========================================================
# HOMING CONTROLLER — encoder-based homing state machine
# =========================================================
class HomingController(QObject):
    """Manages encoder-based homing logic and config persistence."""

    home_position_changed = Signal(object)  # Emits new home pos (int or None)
    motor_direction_request = Signal(int)    # Request motor direction change (1, -1, 0)

    HOME_CONFIG_FILE = os.path.join(get_user_config_dir(), "home_config.json")

    def __init__(self, serial_handler, uni_control, main_window):
        super().__init__(main_window)
        self._serial = serial_handler
        self._uni = uni_control
        self._mw = main_window

        self._current_encoder_pos = 0
        self._home_encoder_pos = None
        self._homing_active = False
        self._last_homing_cmd = ""
        self._current_raw_disp = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._homing_loop)

        self._load_config()

    def _load_config(self):
        """Load saved home position from JSON file."""
        try:
            if os.path.exists(self.HOME_CONFIG_FILE):
                with open(self.HOME_CONFIG_FILE, 'r') as f:
                    data = json.load(f)
                    self._home_encoder_pos = data.get("home_encoder_position")
                    logger.info("Loaded home position: %s", self._home_encoder_pos)
        except (json.JSONDecodeError, IOError) as e:
            logger.warning("Could not load home config: %s", e)
            self._home_encoder_pos = None

    def _save_config(self):
        """Save home position to JSON file."""
        try:
            with open(self.HOME_CONFIG_FILE, 'w') as f:
                json.dump({"home_encoder_position": self._home_encoder_pos}, f)
            logger.info("Saved home position: %s", self._home_encoder_pos)
        except IOError as e:
            logger.error("Could not save home config: %s", e)

    @property
    def home_position(self):
        return self._home_encoder_pos

    @property
    def current_raw_disp(self):
        return self._current_raw_disp

    @current_raw_disp.setter
    def current_raw_disp(self, val):
        self._current_raw_disp = val

    @staticmethod
    def pulses_to_mm(pulses):
        """Convert encoder pulses to mm: (pulses/10000) * (3/800)."""
        return (pulses / 10000.0) * (3.0 / 800.0)

    @Slot(int)
    def on_encoder_updated(self, pos):
        """Receive encoder pulse count from STM32."""
        self._current_encoder_pos = pos

    def set_home(self):
        """Capture current encoder value as the home position."""
        self._home_encoder_pos = self._current_encoder_pos
        self._save_config()
        self._uni.update_home_label(self._home_encoder_pos)
        mm = self.pulses_to_mm(self._home_encoder_pos)
        QMessageBox.information(
            self._mw, "Home Position Set",
            f"Home position saved successfully!\n{mm:.4f} mm ({self._home_encoder_pos:,} pulses)"
        )
        logger.info("Home position SET to encoder: %d", self._home_encoder_pos)

    def clear_home(self):
        """Clear saved home position after user confirmation."""
        if self._home_encoder_pos is None:
            QMessageBox.information(self._mw, "No Home Position", "No home position is currently set.")
            return
        mm = self.pulses_to_mm(self._home_encoder_pos)
        reply = QMessageBox.question(
            self._mw, "Clear Home Position",
            f"Are you sure you want to clear the home position?\nCurrent: {mm:.4f} mm ({self._home_encoder_pos:,} pulses)",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            old_pos = self._home_encoder_pos
            self._home_encoder_pos = None
            self._save_config()
            self._uni.update_home_label(None)
            logger.info("Home position CLEARED (was: %d)", old_pos)

    def start_homing(self, rpm):
        """Start encoder-based homing."""
        if self._home_encoder_pos is None:
            QMessageBox.warning(self._mw, "No Home Position",
                                "No home position is set. Click 'Set Home' first.")
            return
        if not self._serial.is_connected():
            QMessageBox.critical(self._mw, "Connection Error", "USB is disconnected!")
            return

        self._homing_active = True
        self._homing_rpm = abs(rpm)
        self._last_homing_cmd = ""
        self._homing_initial_diff_sign = None  # Will be set on first motor command
        self._uni.lbl_live_encoder.setVisible(True)
        self._timer.start()
        logger.info("Homing STARTED — target encoder: %d, speed: %d RPM",
                    self._home_encoder_pos, self._homing_rpm)

    def stop_homing(self):
        """Stop homing and halt motor."""
        self._homing_active = False
        self._timer.stop()
        self._serial.send_cmd("STOP")
        self.motor_direction_request.emit(0)
        self._uni.lbl_live_encoder.setVisible(False)
        logger.info("Homing STOPPED")

    def _homing_loop(self):
        """Timer-driven loop: monitor encoder position, stop when close."""
        if not self._homing_active:
            return
        curr = self._current_encoder_pos
        target = self._home_encoder_pos
        diff = curr - target

        curr_mm = self.pulses_to_mm(curr)
        self._uni.lbl_live_encoder.setText(f"Live Position: {curr_mm:.4f} mm ({curr:,} pulses)")
        if abs(diff) <= 5000:
            self.stop_homing()
            logger.info("Homing COMPLETE — encoder at %d (target: %d)", curr, target)
            QMessageBox.information(self._mw, "Homing Complete",
                                    f"Home position reached!\n{curr_mm:.4f} mm ({curr:,} pulses)")
            self._uni.lbl_live_encoder.setText(f"Encoder: {curr:,} pulses") # Added this line based on user's snippet, corrected placement
            return

        # Determine direction and command based on current position relative to target
        if self._current_encoder_pos < self._home_encoder_pos:
            cmd = f"VEL:{self._homing_rpm}"
            dir_val = 1
        else:
            cmd = f"VEL:-{self._homing_rpm}"
            dir_val = -1

        # Only send command if direction changes or it's the first command
        if cmd != self._last_homing_cmd:
            self._serial.send_cmd(cmd)
            self._serial.send_cmd("START")
            self.motor_direction_request.emit(dir_val)
            self._last_homing_cmd = cmd
            # The initial diff sign is used to detect if we've crossed the target.
            # This should be set when the motor *starts* moving in a particular direction.
            # If the command changes, the initial direction for this new segment of homing also changes.
            self._homing_initial_diff_sign = (diff > 0)

        if self._homing_initial_diff_sign is not None:
            current_sign = (diff > 0)
            if current_sign != self._homing_initial_diff_sign:
                self.stop_homing()
                logger.info("Homing COMPLETE (crossed target) — encoder at %d (target: %d)", curr, target)
                QMessageBox.information(self._mw, "Homing Complete",
                                        f"Home position reached!\n{curr_mm:.4f} mm ({curr:,} pulses)")
                return

# =========================================================
# PRELOAD CONTROLLER — preload sequencing
# =========================================================
# =========================================================
# EXCEL EXPORT WORKER (Background Thread)
# =========================================================
class ExcelExportWorker(QObject):
    """Runs CSV-to-Excel conversion on a background thread to prevent GUI freeze."""
    finished = Signal()
    error = Signal(str)

    def __init__(self, save_dir, sample_id, sample_type, width, thickness, radius, gauge_length):
        super().__init__()
        self._save_dir = save_dir
        self._sample_id = sample_id
        self._sample_type = sample_type
        self._width = width
        self._thickness = thickness
        self._radius = radius
        self._gauge_length = gauge_length

    @staticmethod
    def _col_letter(idx: int) -> str:
        """Convert 0-based column index to Excel column name (A, B, ..., AA)."""
        res = []
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            res.append(chr(65 + rem))
        return "".join(reversed(res))

    @classmethod
    def _sheet_xml(cls, rows: list[list]) -> str:
        lines = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
            '<sheetData>',
        ]
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, val in enumerate(row):
                ref = f"{cls._col_letter(c_idx)}{r_idx}"
                if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    text = "" if val is None else str(val)
                    try:
                        num = float(text)
                        if math.isfinite(num) and text.strip() != "":
                            cells.append(f'<c r="{ref}"><v>{num}</v></c>')
                            continue
                    except ValueError:
                        pass
                    cells.append(
                        f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'
                    )
            lines.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        lines.append('</sheetData></worksheet>')
        return "".join(lines)

    @classmethod
    def _write_minimal_xlsx(cls, excel_path: str, sheets: list[tuple[str, list[list]]]) -> None:
        """Write a valid OOXML .xlsx file using Python's built-in zipfile (no openpyxl required)."""
        content_types = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
            '<Default Extension="xml" ContentType="application/xml"/>',
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        ]
        wb_sheets = []
        wb_rels = []
        for idx, (title, _) in enumerate(sheets, start=1):
            content_types.append(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
                f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            wb_sheets.append(f'<sheet name="{escape(title)}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx}.xml"/>'
            )
        content_types.append('</Types>')

        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            '</Relationships>'
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets>'
            '</workbook>'
        )
        workbook_rels_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(wb_rels)}'
            '</Relationships>'
        )

        with zipfile.ZipFile(excel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "".join(content_types))
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("xl/workbook.xml", workbook_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
            for idx, (_, rows) in enumerate(sheets, start=1):
                zf.writestr(f"xl/worksheets/sheet{idx}.xml", cls._sheet_xml(rows))

    @Slot()
    def run(self):
        try:
            excel_path = os.path.join(self._save_dir, "test_results.xlsx")
            csv_path = os.path.join(self._save_dir, "test_result(csv format).csv")

            sensor_rows = []
            if os.path.exists(csv_path):
                with open(csv_path, "r", encoding="utf-8") as f:
                    sensor_rows = list(csv.reader(f))

            param_rows = [
                ["Parameter", "Value"],
                ["Sample ID", self._sample_id],
                ["Sample Type", self._sample_type],
            ]
            if self._sample_type == "Rectangular":
                param_rows.extend([
                    ["Width (mm)", self._width],
                    ["Thickness (mm)", self._thickness],
                    ["Gauge Length (mm)", self._gauge_length],
                ])
            else:
                param_rows.extend([
                    ["Radius (mm)", self._radius],
                    ["Gauge Length (mm)", self._gauge_length],
                ])

            try:
                from openpyxl import Workbook
                wb = Workbook()
                ws_data = wb.active
                ws_data.title = "Sensor Data"
                for row in sensor_rows:
                    ws_data.append(row)
                ws_params = wb.create_sheet("Sample Parameters")
                for row in param_rows:
                    ws_params.append(row)
                wb.save(excel_path)
            except ImportError:
                logger.info("openpyxl not installed — writing .xlsx using built-in OOXML exporter.")
                self._write_minimal_xlsx(
                    excel_path,
                    [("Sensor Data", sensor_rows), ("Sample Parameters", param_rows)],
                )

            self.finished.emit()
        except Exception as e:
            self.error.emit(str(e))

# =========================================================
# RECORDING CONTROLLER — start/stop, folder, CSV/Excel
# =========================================================
class RecordingController(QObject):
    recording_started = Signal()
    recording_stopped = Signal()

    def __init__(self, main_window, data_worker, camera_panel):
        super().__init__(main_window)
        self._mw = main_window
        self._data_worker = data_worker
        self._camera = camera_panel
        self.current_save_dir = ""
        self.manual_captures_dir = None
        self._is_recording = False

    def start_record(self):
        if self._is_recording:
            return
        mw = self._mw
        if not mw.serial_handler.is_connected():
            QMessageBox.critical(mw, "Connection Error", "USB is disconnected! Please connect to the device.")
            return
        if mw._save_images and not self._camera.is_live():
            QMessageBox.critical(mw, "Camera Error", "Camera feed is not live! Please start the stream in Image Setup tab.")
            return
        if not getattr(mw, "_output_folder", None):
            QMessageBox.critical(mw, "No Output Folder Selected", "Please select an output folder before starting recording.")
            return
        if not getattr(mw, "_save_sensor_data", False) and not getattr(mw, "_save_images", False):
            QMessageBox.critical(mw, "No Save Options Selected", "Please select at least one save option.")
            return
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        raw_id = getattr(mw, '_sample_id', 'Test') or 'Test'
        safe_id = re.sub(r'[<>:"/\\|?*]+', '_', raw_id).strip() or 'Test'
        test_folder_name = f"{safe_id}_{timestamp}"
        self.current_save_dir = os.path.join(mw._output_folder, test_folder_name)
        try:
            os.makedirs(self.current_save_dir, exist_ok=True)
            self.manual_captures_dir = os.path.join(self.current_save_dir, "Manual_Image_Captures")
            os.makedirs(self.manual_captures_dir, exist_ok=True)
            if mw._save_images:
                self.images_dir = os.path.join(self.current_save_dir, "Auto_Record_Image_Captures")
                os.makedirs(self.images_dir, exist_ok=True)
            else:
                self.images_dir = None
        except Exception as e:
            QMessageBox.critical(mw, "Folder Creation Error", f"Failed to create test folder:\n{e}")
            return
        if mw._save_images and getattr(self, "images_dir", None):
            self._camera.worker.start_recording(self.images_dir)
        csv_path = ""
        if getattr(mw, "_save_sensor_data", False):
            csv_path = os.path.join(self.current_save_dir, "test_result(csv format).csv")
        img_pass_dir = self.images_dir if getattr(self, "images_dir", None) and mw._save_images else ""
        self._data_worker.request_start_recording(csv_path, img_pass_dir)
        if hasattr(mw, "sensor_panel") and hasattr(mw.sensor_panel, "set_recording_state"):
            mw.sensor_panel.set_recording_state(True)
        if hasattr(mw, "dashboard_panel"):
            mw.dashboard_panel.bl_graph_combo.setEnabled(False)
            mw.dashboard_panel.start_rec_timer()
        self._is_recording = True
        self.recording_started.emit()

    def stop_record(self):
        if not self._is_recording:
            return
        mw = self._mw
        if getattr(mw, "_save_images", False):
            self._camera.worker.stop_recording()
        self._data_worker.stop_recording()
        if hasattr(mw, "sensor_panel") and hasattr(mw.sensor_panel, "set_recording_state"):
            mw.sensor_panel.set_recording_state(False)
        if hasattr(mw, "dashboard_panel"):
            mw.dashboard_panel.bl_graph_combo.setEnabled(True)
            mw.dashboard_panel.stop_rec_timer()
        if getattr(mw, "_save_sensor_data", False):
            self._run_excel_export()
        else:
            self._show_save_complete()
        self._is_recording = False
        self.manual_captures_dir = None
        self.recording_stopped.emit()

    def _run_excel_export(self):
        mw = self._mw
        self._export_progress = QProgressDialog("Exporting data to Excel...", None, 0, 0, mw)
        self._export_progress.setWindowTitle("Saving")
        self._export_progress.setMinimumWidth(320)
        self._export_progress.setMinimumDuration(0)
        self._export_progress.setCancelButton(None)
        self._export_progress.setModal(True)
        self._export_progress.show()
        self._export_thread = QThread()
        self._export_worker = ExcelExportWorker(
            self.current_save_dir, 
            getattr(mw, "_sample_id", "Test"),
            getattr(mw, "_sample_type", "Rectangular"),
            getattr(mw, "_sample_width", 0),
            getattr(mw, "_sample_thickness", 0),
            getattr(mw, "_sample_radius", 0),
            getattr(mw, "_sample_gauge_length", 0)
        )
        self._export_worker.moveToThread(self._export_thread)
        self._export_thread.started.connect(self._export_worker.run)
        self._export_worker.finished.connect(self._export_thread.quit)
        self._export_worker.error.connect(self._export_thread.quit)
        self._export_worker.finished.connect(self._on_export_finished)
        self._export_worker.error.connect(self._on_export_error)
        self._export_thread.start()

    def _shutdown_export_thread(self):
        if hasattr(self, "_export_progress") and self._export_progress is not None:
            self._export_progress.close()
        if hasattr(self, "_export_thread") and self._export_thread is not None:
            self._export_thread.quit()
            self._export_thread.wait(3000)

    def _on_export_finished(self):
        self._shutdown_export_thread()
        self._show_save_complete()

    def _on_export_error(self, error_msg):
        self._shutdown_export_thread()
        logger.error("Excel export error: %s", error_msg)
        QMessageBox.warning(
            self._mw,
            "Excel Export Failed",
            f"Raw CSV data was saved to:\n{self.current_save_dir}\n\n"
            f"However, Excel (.xlsx) export failed:\n{error_msg}"
        )

    def _show_save_complete(self):
        mw = self._mw
        saved_items = []
        if getattr(mw, "_save_sensor_data", False): saved_items.append("Sensor data (Excel)")
        if getattr(mw, "_save_images", False): saved_items.append("Camera images")
        QMessageBox.information(mw, "Recording Saved", f"{' and '.join(saved_items)} saved to:\n\n{self.current_save_dir}")

# =========================================================
# CAPTURE CONTROLLER — manual single-image capture
# =========================================================
class CaptureController(QObject):
    """Handles manual image capture: validation, folder creation, and save dispatch.
    
    Always saves to Manual_Captures/ subfolder inside the user's output folder,
    regardless of whether a recording is active.
    """

    capture_success = Signal(str)   # Emits the saved file path
    capture_error = Signal(str)     # Emits error message for status label

    def __init__(self, main_window, camera_panel, dashboard_panel=None):
        super().__init__(main_window)
        self._mw = main_window
        self._camera = camera_panel
        self._dashboard = dashboard_panel

    def capture_image(self):
        """Validate conditions and dispatch a single frame capture."""
        mw = self._mw

        # --- VALIDATION 1: Camera stream must be live ---
        if not self._camera.is_live():
            QMessageBox.warning(
                mw, "Camera Not Active",
                "Camera stream is not active.\n\n"
                "Please start the camera stream in the 'Image Setup' tab before capturing."
            )
            self.capture_error.emit("Stream not active")
            return

        # --- VALIDATION 2: Output folder must be set ---
        if not mw._output_folder:
            QMessageBox.warning(
                mw, "No Save Location",
                "No output folder selected.\n\n"
                "Please set a save location in the 'Test Configuration' tab."
            )
            self.capture_error.emit("No save location")
            return

        # --- VALIDATION 3: Output folder must still exist ---
        if not os.path.isdir(mw._output_folder):
            QMessageBox.warning(
                mw, "Save Location Invalid",
                "The selected output folder no longer exists.\n\n"
                "Please select a new save location in 'Test Configuration'."
            )
            self.capture_error.emit("Folder missing")
            return

        # --- Decide where to save based on recording state ---
        # If currently recording, save inside that test's specific manual captures folder
        if hasattr(mw, 'rec_ctrl') and mw.rec_ctrl._is_recording and mw.rec_ctrl.manual_captures_dir:
            captures_dir = mw.rec_ctrl.manual_captures_dir
        else:
            # Otherwise use global fallback folder in output dir
            captures_dir = os.path.join(mw._output_folder, "Manual_Image_Captures")
            try:
                os.makedirs(captures_dir, exist_ok=True)
            except Exception as e:
                QMessageBox.critical(
                    mw, "Folder Creation Error",
                    f"Failed to create captures folder:\n{e}"
                )
                self.capture_error.emit("Folder creation failed")
                return

        # --- Generate unique filename ---
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        microseconds = f"{time.time() % 1:.6f}"[2:]  # Extract fractional part
        filename = f"capture_{timestamp}_{microseconds}.tiff"
        save_path = os.path.join(captures_dir, filename)

        # --- Brief button disable for feedback (200ms) on BOTH tabs ---
        if hasattr(self._camera, 'btn_capture'):
            self._camera.btn_capture.setEnabled(False)
            QTimer.singleShot(200, lambda: self._camera.btn_capture.setEnabled(True))
            
        if self._dashboard and hasattr(self._dashboard, 'btn_capture_dash'):
            self._dashboard.btn_capture_dash.setEnabled(False)
            QTimer.singleShot(200, lambda: self._dashboard.btn_capture_dash.setEnabled(True))

        # --- Dispatch capture to camera worker (thread-safe) ---
        self._camera.worker.request_capture(save_path)
        logger.info("Manual capture requested: %s", save_path)

# =========================================================
# GRAPH CONTROLLER — dashboard curves & graph type switching
# =========================================================
class GraphController(QObject):
    """Manages dashboard graph curves and data routing."""

    def __init__(self, main_window, dashboard_panel):
        super().__init__(main_window)
        self._mw = main_window
        self._dash = dashboard_panel

        self._bl_graph_mode = "Load vs Displacement"

        # Dashboard curves (initialized in setup_curves)
        self.uni_curve = None
        self.uni_ld_curve = None
        self.uni_dt_curve = None
        self.bi_curves = []

    def setup_curves(self, mode):
        """Clear and recreate dashboard curves for the given mode."""
        self._dash.plot_load_time.clear()
        self._dash.plot_load_disp.clear()
        self._dash.plot_disp_time.clear()
        self._dash.plot_bi_loads.clear()

        # Remove old legend
        legend = self._dash.plot_bi_loads.plotItem.legend
        if legend is not None:
            scene = legend.scene()
            if scene is not None:
                scene.removeItem(legend)
            self._dash.plot_bi_loads.plotItem.legend = None

        if mode == "Uniaxial":
            self.uni_curve = self._dash.plot_load_time.plot(
                pen=pg.mkPen(color='#2980b9', width=3)
            )
            self.uni_ld_curve = self._dash.plot_load_disp.plot(
                pen=pg.mkPen(color='#27ae60', width=3)
            )
            self.uni_dt_curve = self._dash.plot_disp_time.plot(
                pen=pg.mkPen(color='#e67e22', width=3)
            )
            self.bi_curves = []
        else:
            self._dash.plot_bi_loads.addLegend(labelTextSize='14pt', offset=(30, 30))
            self.uni_curve = None
            self.uni_ld_curve = None
            self.uni_dt_curve = None
            colors = ['#c0392b', '#27ae60', '#2980b9', '#8e44ad']
            self.bi_curves = [
                self._dash.plot_bi_loads.plot(
                    pen=pg.mkPen(color=c, width=3), name=f"Load {i + 1}")
                for i, c in enumerate(colors)
            ]

    def on_bl_graph_changed(self, mode):
        """Handle bottom-left graph switch between Load vs Disp and Stress vs Strain."""
        if mode == "Stress vs Strain" and self._mw._sample_type == "Biaxial":
            QMessageBox.warning(
                self._mw, "Not Available",
                "Stress vs Strain is not available for Biaxial sample type.\n"
                "Please select Rectangular or Circular sample type in Test Configuration."
            )
            self._dash.bl_graph_combo.blockSignals(True)
            self._dash.bl_graph_combo.setCurrentText("Load vs Displacement")
            self._dash.bl_graph_combo.blockSignals(False)
            self._dash._on_bl_graph_switch("Load vs Displacement")
            return
        self._bl_graph_mode = mode

    def _get_cross_section_area(self):
        """Calculate cross-sectional area based on sample type."""
        if self._mw._sample_type == "Rectangular":
            return self._mw._sample_width * self._mw._sample_thickness
        elif self._mw._sample_type == "Circular":
            return math.pi * self._mw._sample_radius ** 2
        return 0.0

    @Slot(dict)
    def update_graphs(self, data):
        """Route uniaxial plot data to the Test Setup and Dashboard curves."""
        time_arr = data.get("time", [])
        uni_l = data.get("uni_L", [])
        uni_d = data.get("uni_D", [])

        # Main Test Setup Load vs Time curve
        if hasattr(self._mw, "uni_curve") and self._mw.uni_curve is not None:
            self._mw.uni_curve.setData(time_arr, uni_l)

        if self.uni_curve is not None:
            self.uni_curve.setData(time_arr, uni_l)

        if self.uni_ld_curve is not None and uni_d:
            if self._bl_graph_mode == "Stress vs Strain":
                area = self._get_cross_section_area()
                gauge = self._mw._sample_gauge_length
                if area > 0 and gauge > 0:
                    stress = [l / area for l in uni_l]
                    strain = [d / gauge for d in uni_d]
                    self.uni_ld_curve.setData(strain, stress)
            else:
                self.uni_ld_curve.setData(uni_d, uni_l)

        if self.uni_dt_curve is not None and uni_d:
            self.uni_dt_curve.setData(time_arr, uni_d)

class TestMethodController(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)

class PIDConfigController(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
