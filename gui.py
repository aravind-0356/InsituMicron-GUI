# gui.py
import time
import re
import csv
import os
import threading
import queue
import collections

# --- Camera Library ---
try:
    import PySpin
except ImportError:
    PySpin = None

# --- Computer Vision Library ---
try:
    import cv2
    HAS_CV2 = True
except ImportError:
    cv2 = None  # type: ignore[assignment]
    HAS_CV2 = False

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None  # type: ignore[assignment]

# --- PyQtGraph Imports ---
import pyqtgraph as pg

from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QListWidget, QStackedWidget, QLabel, QMessageBox, QSizePolicy
)
from PySide6.QtCore import (Qt, QTimer, Signal, QObject, Slot, QThread,
                            QMutex, QMutexLocker)
from PySide6.QtGui import QImage, QPixmap

from serial_handler import SerialHandler
from data_worker import DataWorker
from gui_panels import ConnectionPanel, SamplePanel, setup_plot_style
from gui_test_views import (
    UniaxialMotorControlPanel, SensorDisplayPanel, SampleInspectionPanel,
    TestDashboardPanel, ForceControlPanel, StrainControlPanel
)
from gui_analysis import AnalysisReportingPanel
from controllers import (
    ErrorManager, HomingController,
    RecordingController, GraphController,
    CaptureController
)

# --- Corporate Colors (centralized) ---
from constants import PRIMARY_COLOR, ACCENT_COLOR

# --- Logging ---
from logging_config import get_logger, resource_path
logger = get_logger(__name__)

# --- Pre-compiled regex for performance ---
UNIAXIAL_DATA_PATTERN = re.compile(r"LOAD:\s*(-?\d+\.?\d*)\s*kN,\s*DISP:\s*(-?\d+\.?\d*)\s*mm", re.IGNORECASE)

# =========================================================
# IMAGE SAVE WORKER (TIFF with No Compression)
# =========================================================
class ImageSaveWorker(QObject):
    def __init__(self, save_queue):
        super().__init__()
        self.save_queue = save_queue
        self.running = True
        self.images_saved = 0  # Counter for total images saved
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while self.running:
            try:
                item = self.save_queue.get(timeout=0.1)
                if item is None:
                    break

                img_data, path = item
                try:
                    if cv2 is not None:
                        # TIFF with NO COMPRESSION (1 = no compression in OpenCV)
                        cv2.imwrite(path, img_data, [cv2.IMWRITE_TIFF_COMPRESSION, 1])
                        self.images_saved += 1
                    elif PILImage is not None:
                        PILImage.fromarray(img_data).save(path, compression="raw")
                        self.images_saved += 1
                    else:
                        logger.error("ImageSaveWorker Error: neither cv2 nor Pillow is installed.")
                except Exception as e:
                    logger.error("ImageSaveWorker Error: %s", e)
                finally:
                    self.save_queue.task_done()
            except queue.Empty:
                continue

    def stop(self):
        """Stop the save worker immediately (may lose queued images)."""
        self.running = False
        self.save_queue.put(None)
        self.thread.join(timeout=2.0)

    def stop_and_drain(self):
        """Flush all pending images, then stop the worker thread."""
        try:
            self.save_queue.join()  # Wait for all queued items to be saved
        except Exception:
            pass
        self.running = False
        self.save_queue.put(None)
        self.thread.join(timeout=5.0)

# =========================================================
# CSV STREAMING WRITER (Replaces Excel Worker)
# =========================================================
class CameraWorker(QObject):
    """
    FLIR camera acquisition worker. Lives on a dedicated QThread via moveToThread().

    Thread-Safety Contract:
        - All cross-thread commands are dispatched via Qt signals/slots.
        - Public methods (set_gain, set_exposure, etc.) emit internal signals
          that are delivered to the worker thread's event loop as slot calls.
        - No QMutex, no manual command queue — Qt handles dispatch.
        - Acquisition uses QTimer.singleShot(0, _acquire_frame) cooperative
          scheduling so the event loop can service slot calls between frames.
    """

    # --- Public signals (emitted TO the GUI thread) ---
    image_received = Signal(QImage)
    error_occurred = Signal(str)
    stats_updated = Signal(float)
    limits_ready = Signal(dict)
    capture_saved = Signal(str)  # Emitted with file path after manual capture

    # --- Internal signals (dispatched TO the worker thread) ---
    _do_start_stream = Signal()
    _do_set_gain = Signal(float, bool)
    _do_set_exposure = Signal(float, bool)
    _do_set_black_level = Signal(float, bool)
    _do_set_gamma = Signal(float)
    _do_capture_frame = Signal(str)  # Emits target file path for standalone capture

    def __init__(self):
        super().__init__()
        self.running = False
        self._shutting_down = False
        self.system = None
        self.cam = None

        self.recording = False
        self.record_dir = ""
        self.snapshot_pending_paths = []  # List of requested absolute file paths
        self.snapshot_lock = threading.Lock()  # Thread-safe access to list

        self.save_queue = queue.Queue(maxsize=500)
        self.save_worker = ImageSaveWorker(self.save_queue)

        self.last_display_time = 0.0

        # --- Pre-allocated locals for acquisition loop ---
        self._processor = None
        self._cam_list = None
        self._frame_count = 0
        self._last_fps_time = 0.0

        # Standalone capture support (manual Capture Image button)
        self._standalone_capture_path = None  # Set by request_capture(), consumed by _acquire_frame()
        self._capture_lock = threading.Lock()  # Protects _standalone_capture_path

        self._recording_start_time = 0.0  # Time anchor for relative timestamps

        # Connect internal command signals to @Slot handlers
        self._do_start_stream.connect(self._start_stream)
        self._do_set_gain.connect(self._apply_gain)
        self._do_set_exposure.connect(self._apply_exposure)
        self._do_set_black_level.connect(self._apply_black_level)
        self._do_set_gamma.connect(self._apply_gamma)
        self._do_capture_frame.connect(self._capture_single_frame)

    # =========================================================
    # PUBLIC API (called from GUI thread — thread-safe dispatchers)
    # =========================================================

    def request_start(self):
        """Thread-safe: signal the worker thread to start camera stream."""
        self._shutting_down = False
        self._do_start_stream.emit()

    def request_stop(self):
        """Thread-safe: request camera stream stop. Non-blocking."""
        self.running = False

    def set_gain(self, value, is_auto):
        """Thread-safe: dispatch gain change to worker thread."""
        self._do_set_gain.emit(value, is_auto)

    def set_exposure(self, value, is_auto):
        """Thread-safe: dispatch exposure change to worker thread."""
        self._do_set_exposure.emit(value, is_auto)

    def set_black_level(self, value, is_auto):
        """Thread-safe: dispatch black level change to worker thread."""
        self._do_set_black_level.emit(value, is_auto)

    def set_gamma(self, value):
        """Thread-safe: dispatch gamma change to worker thread."""
        self._do_set_gamma.emit(value)

    def start_recording(self, folder_path):
        """Thread-safe: start image recording to the specified folder."""
        self.record_dir = folder_path
        self._recording_start_time = time.time()
        self.recording = True
        with self.snapshot_lock:
            self.snapshot_pending_paths.clear()
        self.save_worker.images_saved = 0  # Reset counter
        logger.info("Camera recording STARTED - Folder: %s", folder_path)

    def stop_recording(self):
        """Thread-safe: stop image recording."""
        self.recording = False
        logger.info("Camera recording STOPPED - Total images saved: %d", self.save_worker.images_saved)

    @Slot(str)
    def trigger_save_snapshot(self, img_path):
        """Thread-safe append of snapshot request path."""
        if self.recording:
            with self.snapshot_lock:
                self.snapshot_pending_paths.append(img_path)

    def request_capture(self, save_path):
        """Thread-safe: request a standalone frame capture to save_path. Called from GUI thread."""
        self._do_capture_frame.emit(save_path)

    @Slot(str)
    def _capture_single_frame(self, save_path):
        """Set the standalone capture path. The next _acquire_frame iteration will consume it."""
        with self._capture_lock:
            self._standalone_capture_path = save_path

    # =========================================================
    # STREAM LIFECYCLE (runs on worker thread)
    # =========================================================

    def _ensure_save_worker_running(self):
        """
        Ensure the ImageSaveWorker is running. If it was stopped (due to stream stop),
        reinitialize it with a fresh queue and worker.
        """
        if not self.save_worker.running or not self.save_worker.thread.is_alive():
            # Clear any stale items from old queue
            while not self.save_queue.empty():
                try:
                    self.save_queue.get_nowait()
                except queue.Empty:
                    break

            # Create fresh queue and worker
            self.save_queue = queue.Queue(maxsize=500)
            self.save_worker = ImageSaveWorker(self.save_queue)
            logger.debug("ImageSaveWorker reinitialized for new stream session")

    @Slot()
    def _start_stream(self):
        """
        Initialize camera and begin acquisition loop.
        Runs on worker thread, invoked via _do_start_stream signal.
        """
        logger.info("CameraWorker: _start_stream invoked on worker thread.")
        if PySpin is None:
            logger.error("CameraWorker: PySpin library not found.")
            self.error_occurred.emit("PySpin library not found.")
            return

        # Ensure ImageSaveWorker is running (fixes issue after stream restart)
        self._ensure_save_worker_running()

        try:
            logger.info("CameraWorker: Calling PySpin.System.GetInstance()...")
            self.system = PySpin.System.GetInstance()
            logger.info("CameraWorker: Calling system.GetCameras()...")
            self._cam_list = self.system.GetCameras()
            cam_count = self._cam_list.GetSize()
            logger.info("CameraWorker: Cameras detected = %d", cam_count)

            if cam_count == 0:
                self.error_occurred.emit("No camera detected.")
                self._cam_list.Clear()
                self.system.ReleaseInstance()
                self._cam_list = None
                self.system = None
                return

            self.cam = self._cam_list.GetByIndex(0)
            
            # Hardware recovery: if the app was force-killed previously, the camera might still be streaming,
            # which causes Init() to throw a [-1004] SpinnakerException.
            try:
                self.cam.Init()
            except PySpin.SpinnakerException as e:
                err_str = str(e).lower()
                if "-1004" in err_str or "already streaming" in err_str:
                    logger.warning("Camera left in streaming state from prior run. Forcing EndAcquisition to recover.")
                    try:
                        self.cam.EndAcquisition()
                    except:
                        pass
                    # Retry Initialization after stopping the abandoned stream
                    self.cam.Init()
                else:
                    raise e

            limits = self._extract_limits()
            self.limits_ready.emit(limits)

            s_node_map = self.cam.GetTLStreamNodeMap()
            handling_mode = PySpin.CEnumerationPtr(s_node_map.GetNode('StreamBufferHandlingMode'))
            if PySpin.IsWritable(handling_mode):
                handling_mode_entry = handling_mode.GetEntryByName('NewestOnly')
                handling_mode.SetIntValue(handling_mode_entry.GetValue())

            self.cam.BeginAcquisition()
            self.running = True
            logger.info("CameraWorker: Stream acquisition started.")

            self._processor = PySpin.ImageProcessor()
            self._frame_count = 0
            self._last_fps_time = time.time()

            # Kick off the cooperative acquisition loop
            # QTimer.singleShot(0, ...) yields to the event loop each iteration,
            # allowing pending slot calls (set_gain, etc.) to execute between frames.
            QTimer.singleShot(0, self._acquire_frame)

        except Exception as e:
            logger.error("CameraWorker: _start_stream failed: %s", e)
            self.error_occurred.emit(f"Critical Error: {e}")
            self._cleanup()

    def _acquire_frame(self):
        """
        Acquire a single frame and reschedule. Cooperative acquisition loop.

        Each call processes one frame, then schedules the next iteration via
        QTimer.singleShot(0, ...). This yields control to the event loop between
        frames, allowing pending slot calls to execute. The loop exits when
        self.running is set to False.
        """
        if not self.running:
            self._on_loop_finished()
            return

        # Validate camera connection before acquisition
        if self.cam is None or not self.cam.IsValid():
            self.error_occurred.emit("Camera disconnected")
            self._on_loop_finished()
            return

        image_result = None
        try:
            image_result = self.cam.GetNextImage(1000)

            if image_result.IsIncomplete():
                pass
            else:
                width = image_result.GetWidth()
                height = image_result.GetHeight()

                try:
                    image_converted = self._processor.Convert(image_result, PySpin.PixelFormat_Mono8)
                    image_data = image_converted.GetNDArray()

                    if self.recording:
                        # Get pending paths atomically
                        with self.snapshot_lock:
                            pending = self.snapshot_pending_paths.copy()
                            self.snapshot_pending_paths.clear()

                        # Save all pending images
                        for path in pending:
                            try:
                                save_copy = image_data.copy()
                                self.save_queue.put((save_copy, path), block=False)
                            except queue.Full:
                                logger.error("Snapshot Queue FULL! Dropping frame for path: %s", path)
                            except Exception as e:
                                logger.error("Snapshot Queue Error: %s", e)

                    # --- Standalone Manual Capture (Capture Image button) ---
                    with self._capture_lock:
                        capture_path = self._standalone_capture_path
                        self._standalone_capture_path = None

                    if capture_path:
                        try:
                            save_copy = image_data.copy()
                            
                            # If recording is active, override standard timestamp with relative time
                            if self.recording:
                                t_rel = time.time() - self._recording_start_time
                                captures_dir = os.path.dirname(capture_path)
                                filename = f"capture_{t_rel:08.3f}s.tiff"
                                capture_path = os.path.join(captures_dir, filename)

                            self.save_queue.put((save_copy, capture_path), timeout=0.5)
                            self.capture_saved.emit(capture_path)
                            logger.info("Manual capture queued: %s", capture_path)
                        except queue.Full:
                            logger.error("Manual Capture Queue FULL! Dropping frame: %s", capture_path)
                            self.error_occurred.emit("Capture queue full — frame dropped")
                        except Exception as e:
                            logger.error("Manual Capture Queue Error: %s", e)
                            self.error_occurred.emit(f"Capture save failed: {e}")

                    if time.time() - self.last_display_time > 0.1:
                        stride = image_converted.GetStride()
                        data_bytes = image_data.tobytes()
                        q_img = QImage(data_bytes, width, height, stride, QImage.Format_Grayscale8).copy()

                        display_img = q_img.scaled(800, 600, Qt.KeepAspectRatio, Qt.FastTransformation)
                        self.image_received.emit(display_img)
                        self.last_display_time = time.time()

                    self._frame_count += 1
                    curr_time = time.time()
                    if curr_time - self._last_fps_time > 1.0:
                        fps = self._frame_count / (curr_time - self._last_fps_time)
                        self.stats_updated.emit(fps)
                        self._frame_count = 0
                        self._last_fps_time = curr_time

                except PySpin.SpinnakerException as ex:
                    self.error_occurred.emit(f"Conversion Error: {ex}")

            image_result.Release()
            image_result = None

        except PySpin.SpinnakerException as ex:
            error_str = str(ex)
            if image_result is not None:
                try:
                    image_result.Release()
                except:
                    pass
                image_result = None

            if "Timeout" not in error_str:
                # Check for disconnection-related errors
                if "-1010" in error_str or "not initialized" in error_str.lower():
                    self.error_occurred.emit("Camera disconnected during recording")
                    self._on_loop_finished()
                    return
                self.error_occurred.emit(f"Acquisition Error: {ex}")

        # Reschedule next frame — yields to event loop so pending slots can execute
        if self.running:
            QTimer.singleShot(0, self._acquire_frame)
        else:
            self._on_loop_finished()

    def _on_loop_finished(self):
        """Called when the acquisition loop exits. Performs camera cleanup."""
        self._cleanup()

    # =========================================================
    # CAMERA HARDWARE INTERACTION (runs on worker thread via slots)
    # =========================================================

    def _extract_limits(self):
        """Read min/max limits for all configurable camera parameters."""
        limits = {}
        try:
            if PySpin.IsReadable(self.cam.Gain):
                limits['Gain'] = (self.cam.Gain.GetMin(), self.cam.Gain.GetMax())
            if PySpin.IsReadable(self.cam.ExposureTime):
                limits['Exposure'] = (self.cam.ExposureTime.GetMin(), self.cam.ExposureTime.GetMax())
            if PySpin.IsReadable(self.cam.BlackLevel):
                limits['BlackLevel'] = (self.cam.BlackLevel.GetMin(), self.cam.BlackLevel.GetMax())
            if PySpin.IsReadable(self.cam.Gamma):
                limits['Gamma'] = (self.cam.Gamma.GetMin(), self.cam.Gamma.GetMax())
        except Exception as e:
            logger.warning("Error reading limits: %s", e)
        return limits

    def _cleanup(self):
        """Proper ordered cleanup to prevent [-1004] interface error."""
        try:
            # Step 1: Stop acquisition if running
            if self.cam is not None:
                try:
                    if self.cam.IsValid() and self.cam.IsStreaming():
                        self.cam.EndAcquisition()
                except:
                    pass  # Camera may already be disconnected

                # Step 2: Deinitialize camera
                try:
                    if self.cam.IsValid():
                        self.cam.DeInit()
                except:
                    pass

                # Step 3: Explicitly release reference
                self.cam = None

            # Step 4: Release processor
            self._processor = None

            # Step 5: Release camera list
            if self._cam_list is not None:
                try:
                    self._cam_list.Clear()
                except:
                    pass
                self._cam_list = None

            # Step 6: Release system (must be after camera is fully released)
            if self.system is not None:
                try:
                    self.system.ReleaseInstance()
                except:
                    pass
                self.system = None

        except Exception as e:
            logger.error("Cleanup Error: %s", e)

    def shutdown(self):
        """
        Full synchronous shutdown: stop stream, drain image queue, stop save worker.
        Called only during app exit (closeEvent) where blocking is acceptable.
        """
        self.running = False
        self._cleanup()
        self.save_worker.stop_and_drain()

    @Slot(float, bool)
    def _apply_gain(self, value, is_auto):
        """Set camera gain. Runs on worker thread via signal dispatch."""
        if not self.cam: return
        try:
            if PySpin.IsWritable(self.cam.GainAuto):
                if is_auto:
                    self.cam.GainAuto.SetValue(PySpin.GainAuto_Continuous)
                    return
                else:
                    self.cam.GainAuto.SetValue(PySpin.GainAuto_Off)

            if PySpin.IsWritable(self.cam.Gain):
                val = max(self.cam.Gain.GetMin(), min(value, self.cam.Gain.GetMax()))
                self.cam.Gain.SetValue(val)
        except PySpin.SpinnakerException as e:
            logger.error("Set Gain Error: %s", e)

    @Slot(float, bool)
    def _apply_exposure(self, value, is_auto):
        """Set camera exposure time. Runs on worker thread via signal dispatch."""
        if not self.cam: return
        try:
            if PySpin.IsWritable(self.cam.ExposureAuto):
                if is_auto:
                    self.cam.ExposureAuto.SetValue(PySpin.ExposureAuto_Continuous)
                    return
                else:
                    self.cam.ExposureAuto.SetValue(PySpin.ExposureAuto_Off)

            if PySpin.IsWritable(self.cam.ExposureMode):
                self.cam.ExposureMode.SetValue(PySpin.ExposureMode_Timed)

            if PySpin.IsWritable(self.cam.ExposureTime):
                val = max(self.cam.ExposureTime.GetMin(), min(value, self.cam.ExposureTime.GetMax()))
                self.cam.ExposureTime.SetValue(val)
        except PySpin.SpinnakerException as e:
            logger.error("Set Exposure Error: %s", e)

    @Slot(float, bool)
    def _apply_black_level(self, value, is_auto):
        """Set camera black level. Runs on worker thread via signal dispatch."""
        if not self.cam: return
        try:
            if PySpin.IsWritable(self.cam.BlackLevel):
                val = max(self.cam.BlackLevel.GetMin(), min(value, self.cam.BlackLevel.GetMax()))
                self.cam.BlackLevel.SetValue(val)
        except PySpin.SpinnakerException as e:
            logger.error("Set BlackLevel Error: %s", e)

    @Slot(float)
    def _apply_gamma(self, value):
        """Set camera gamma. Runs on worker thread via signal dispatch."""
        if not self.cam: return
        try:
            if PySpin.IsWritable(self.cam.GammaEnable):
                self.cam.GammaEnable.SetValue(True)
            if PySpin.IsWritable(self.cam.Gamma):
                val = max(self.cam.Gamma.GetMin(), min(value, self.cam.Gamma.GetMax()))
                self.cam.Gamma.SetValue(val)
        except PySpin.SpinnakerException as e:
            logger.error("Set Gamma Error: %s", e)


# =========================================================
# MAIN WINDOW — Application shell, signal wiring
# =========================================================
class MainWindow(QMainWindow):
    show_error_signal = Signal(str, str)
    _start_preload_signal = Signal(float, int)
    _clear_safety_latch_signal = Signal()
    _unfreeze_plots_signal = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle("InsituMicron GUI")
        self.resize(1300, 850)

        self.serial_handler = SerialHandler()

        # Data Worker Thread
        self.data_thread = QThread()
        self.data_worker = DataWorker(self.serial_handler)
        self.data_worker.moveToThread(self.data_thread)

        self.serial_handler.data_received.connect(self.data_worker.process_line)
        self.data_worker.ui_update.connect(self.update_labels)
        self.data_worker.plot_update.connect(self.update_graphs)
        self.data_worker.break_detected_stop.connect(self.handle_break_stop)
        self.data_worker.overload_detected.connect(self.handle_overload_stop)
        self.data_worker.recording_error.connect(self.handle_recording_error)
        self.data_worker.preload_finished.connect(self.handle_preload_finished)
        
        # New Signals
        self.data_worker.test_phase_changed.connect(self.handle_test_phase_changed)
        self.data_worker.test_complete.connect(self.handle_test_complete)
        self.data_worker.test_aborted.connect(self.handle_test_aborted)
        self.data_worker.pid_status_update.connect(self.handle_pid_status_update)

        self.show_error_signal.connect(self.show_critical_error_box)
        self._clear_safety_latch_signal.connect(self.data_worker.clear_safety_latch)
        self._unfreeze_plots_signal.connect(self.data_worker.unfreeze_plots)

        self.data_thread.start()

        self._is_connected = False
        self._output_folder = ""
        self._last_preload_target = 0.0
        self._save_sensor_data = True
        self._save_images = True
        self._sync_record_enabled = False

        self._sample_id = "Default"
        self._sample_type = "Rectangular"
        self._sample_width = 10.0
        self._sample_thickness = 1.0
        self._sample_radius = 5.0
        self._sample_gauge_length = 50.0
        self._sample_extra_dims = ""

        # UI Panels
        self.conn_panel = ConnectionPanel(self.serial_handler)
        self.sample_panel = SamplePanel(
            init_sample_id=self._sample_id,
            init_sample_type=self._sample_type,
            init_width=self._sample_width,
            init_thick=self._sample_thickness,
            init_rad=self._sample_radius,
            init_gauge=self._sample_gauge_length,
            init_extra=self._sample_extra_dims
        )
        self.sample_panel.sample_parameters_changed.connect(self.update_sample_parameters)
        self.sample_panel.output_folder_changed.connect(self.set_output_folder)
        self.sample_panel.save_sensor_changed.connect(self.set_save_sensor)
        self.sample_panel.save_images_changed.connect(self.set_save_images)

        self.error_mgr = ErrorManager(self)
        self.camera_panel = SampleInspectionPanel()
        self.camera_panel.camera_error.connect(lambda msg: self.show_critical_error_box("Camera Error", msg))

        # Image save triggers
        self.data_worker.request_image_save.connect(self.camera_panel.worker.trigger_save_snapshot)

        self.dashboard_panel = TestDashboardPanel()

        self.capture_ctrl = CaptureController(self, self.camera_panel, self.dashboard_panel)
        self.camera_panel.capture_image_requested.connect(self.capture_ctrl.capture_image)
        self.capture_ctrl.capture_success.connect(self.camera_panel.show_capture_success)
        self.capture_ctrl.capture_error.connect(self.camera_panel.show_capture_error)
        self.camera_panel.worker.capture_saved.connect(self.capture_ctrl.capture_success)
        self.camera_panel.worker.image_received.connect(self.dashboard_panel.update_image)
        self.dashboard_panel.stop_all_requested.connect(self.data_worker.emergency_stop)
        self.dashboard_panel.stop_rec_requested.connect(self.stop_record)
        self.dashboard_panel.capture_requested.connect(self.capture_ctrl.capture_image)
        self.capture_ctrl.capture_success.connect(self.dashboard_panel.show_capture_success)
        self.capture_ctrl.capture_error.connect(self.dashboard_panel.show_capture_error)

        self.graph_ctrl = GraphController(self, self.dashboard_panel)
        self.dashboard_panel.bl_graph_changed.connect(self.graph_ctrl.on_bl_graph_changed)

        self.uni_control = UniaxialMotorControlPanel(self.serial_handler)
        self.uni_control.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

        self.sensor_panel = SensorDisplayPanel()
        self.sensor_panel.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        self.sensor_panel.set_zero_uni_load.connect(self.data_worker.zero_uni_load)
        self.sensor_panel.set_zero_uni_disp.connect(self.data_worker.zero_uni_disp)

        # Recording Controller
        self.rec_ctrl = RecordingController(
            self, self.data_worker, self.camera_panel
        )
        self.sensor_panel.request_start_rec.connect(self.start_record)
        self.sensor_panel.request_stop_rec.connect(self.stop_record)
        self.sensor_panel.auto_record_changed.connect(self.set_sync_record)
        self.sensor_panel.break_detection_changed.connect(self.data_worker.set_break_detection)
        self.sensor_panel.sampling_rate_changed.connect(self.data_worker.update_sampling_rate)

        # Preload handling
        self._start_preload_signal.connect(self.data_worker.start_preload)
        self.uni_control.preload_start.connect(self.handle_preload_start)
        self.uni_control.preload_stop.connect(self.data_worker.stop_preload)
        self.uni_control.btn_stop.clicked.connect(self.data_worker.stop_preload)

        self.uni_control.motor_started.connect(self.handle_motor_started)
        self.uni_control.motor_started.connect(self.data_worker._cancel_stop_retries)

        # Homing Controller
        self.homing_ctrl = HomingController(self.serial_handler, self.uni_control, self)
        self.uni_control.set_home.connect(self.homing_ctrl.set_home)
        self.uni_control.clear_home.connect(self.homing_ctrl.clear_home)
        self.uni_control.go_home.connect(self.homing_ctrl.start_homing)
        self.uni_control.cancel_home.connect(self.homing_ctrl.stop_homing)
        self.data_worker.encoder_updated.connect(self.homing_ctrl.on_encoder_updated)

        # --- Force Control Panel (must be created before setup_layout) ---
        self.force_panel = ForceControlPanel()
        self.force_panel.start_ramp.connect(self.data_worker.start_force_ramp)
        self.force_panel.stop_ramp.connect(self.data_worker.stop_force_control)
        self.force_panel.gains_changed.connect(self.data_worker.update_fc_pid_gains)
        self.data_worker.force_control_state_changed.connect(self.force_panel.on_state_changed)
        self.data_worker.force_control_status_update.connect(self.force_panel.on_fc_status)
        self.data_worker.ui_update.connect(self.force_panel.on_sensor_update)

        # --- Strain Control Panel (must be created before setup_layout) ---
        self.strain_panel = StrainControlPanel()
        self.strain_panel.start_ramp.connect(self.data_worker.start_strain_ramp)
        self.strain_panel.stop_ramp.connect(self.data_worker.stop_strain_control)
        self.strain_panel.gains_changed.connect(self.data_worker.update_sc_pid_gains)
        self.data_worker.strain_control_state_changed.connect(self.strain_panel.on_state_changed)
        self.data_worker.strain_control_status_update.connect(self.strain_panel.on_sc_status)
        self.data_worker.ui_update.connect(self.strain_panel.on_sensor_update)

        self.setup_layout()
        self.uni_control.update_home_label(self.homing_ctrl.home_position)

        # Wire new controller stubs
        from controllers import TestMethodController, PIDConfigController
        self.test_method_ctrl = TestMethodController(self)
        self.pid_config_ctrl = PIDConfigController(self)

    def setup_layout(self):
        main = QWidget()
        self.setCentralWidget(main)
        layout = QHBoxLayout(main)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.sidebar_drawer = QWidget()
        self.sidebar_drawer.setFixedWidth(250)
        self.sidebar_drawer.setStyleSheet("background-color: #ecf0f1; border-right: 1px solid #bdc3c7;")
        drawer_layout = QVBoxLayout(self.sidebar_drawer)
        drawer_layout.setContentsMargins(0, 10, 0, 0)

        from logging_config import resource_path
        logo_path = resource_path("InsituMicronlogo.jpg")
        self.logo_label = QLabel()
        self.logo_label.setAlignment(Qt.AlignCenter)
        self.logo_label.setStyleSheet("background-color: white; margin: 8px 8px 5px 8px; padding: 5px; border-radius: 4px;")
        import os
        if os.path.exists(logo_path):
            logo_pixmap = QPixmap(logo_path)
            self.logo_label.setPixmap(logo_pixmap.scaledToHeight(35, Qt.SmoothTransformation))
        drawer_layout.addWidget(self.logo_label)

        self.lbl_menu = QLabel("MENU")
        self.lbl_menu.setStyleSheet("font-weight: bold; font-size: 22px; color: #2c3e50; margin-left: 15px; margin-bottom: 10px;")
        self.sidebar = QListWidget()
        self.sidebar.addItems([
            "Connection",
            "Test Configuration",
            "Test Setup",
            "Force Control",
            "Strain Control",
            "Image Setup",
            "Test Dashboard",
            "Analysis & Reporting",
        ])
        
        from constants import PRIMARY_COLOR
        self.sidebar.setStyleSheet(f"QListWidget {{ background-color: transparent; border: none; font-size: 20px; }} QListWidget::item {{ padding: 16px; margin: 2px 5px; color: #2c3e50; }} QListWidget::item:selected {{ background-color: {PRIMARY_COLOR}; color: white; border-radius: 5px; }} QListWidget::item:hover:!selected {{ background-color: #dfe6e9; border-radius: 5px; }}")
        self.sidebar.currentRowChanged.connect(self.change_page)

        drawer_layout.addWidget(self.lbl_menu)
        drawer_layout.addWidget(self.sidebar)

        content_widget = QWidget()
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(10, 10, 10, 10)

        self.pages = QStackedWidget()
        self.pages.addWidget(self.conn_panel)
        self.pages.addWidget(self.sample_panel)

        self.test_setup_page = QWidget()
        ts_layout = QVBoxLayout(self.test_setup_page)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        top_row.setContentsMargins(0, 0, 0, 0)

        motion_container = QWidget()
        mc_layout = QVBoxLayout(motion_container)
        mc_layout.setContentsMargins(0, 0, 0, 0)
        mc_layout.addWidget(self.uni_control)
        mc_layout.addStretch()

        sensor_container = QWidget()
        sc_layout = QVBoxLayout(sensor_container)
        sc_layout.setContentsMargins(0, 0, 0, 0)
        sc_layout.addWidget(self.sensor_panel)
        sc_layout.addStretch()

        top_row.addWidget(motion_container, 7)
        top_row.addWidget(sensor_container, 3)

        ts_layout.addLayout(top_row, 0)

        import pyqtgraph as pg
        from gui_panels import setup_plot_style
        self.plot_uni_lt = pg.PlotWidget()
        setup_plot_style(self.plot_uni_lt, "Uniaxial Load vs Time", "Time (s)", "Load (N)")
        self.uni_curve = self.plot_uni_lt.plot(pen=pg.mkPen(color='#2980b9', width=3))
        
        ts_layout.addWidget(self.plot_uni_lt, 1)

        self.pages.addWidget(self.test_setup_page)
        self.pages.addWidget(self.force_panel)       # index 3 — Force Control
        self.pages.addWidget(self.strain_panel)      # index 4 — Strain Control
        self.pages.addWidget(self.camera_panel)      # index 5 — Image Setup
        self.pages.addWidget(self.dashboard_panel)   # index 6 — Test Dashboard

        self.analysis_panel = AnalysisReportingPanel()
        self.sample_panel.sample_parameters_changed.connect(self.analysis_panel.update_from_sample_params)
        self.pages.addWidget(self.analysis_panel)    # index 7 — Analysis

        content_layout.addWidget(self.pages)
        layout.addWidget(self.sidebar_drawer)
        layout.addWidget(content_widget)
        
        # Dashboard Uniaxial
        self.graph_ctrl.setup_curves("Uniaxial")
        self.dashboard_panel.update_dashboard_title("Uniaxial")
        self.sensor_panel.set_mode("Uniaxial")

    def change_page(self, idx):
        self.pages.setCurrentIndex(idx)

    @Slot(str)
    def set_output_folder(self, folder):
        self._output_folder = folder

    @Slot(dict)
    def update_sample_parameters(self, params):
        self._sample_id = params["sample_id"]
        self._sample_type = params["sample_type"]
        self._sample_width = params["width"]
        self._sample_thickness = params["thickness"]
        self._sample_radius = params["radius"]
        self._sample_gauge_length = params["gauge_length"]
        self._sample_extra_dims = params["extra_dims"]
        # Propagate gauge length to Strain Control Panel
        gl = params.get("gauge_length", 0.0)
        if gl and gl > 0:
            self.strain_panel.set_gauge_length(float(gl))

    @Slot(bool)
    def set_save_sensor(self, enabled):
        self._save_sensor_data = enabled

    @Slot(bool)
    def set_save_images(self, enabled):
        self._save_images = enabled

    @Slot(bool)
    def set_sync_record(self, enabled):
        self._sync_record_enabled = enabled

    @Slot()
    def handle_motor_started(self):
        self._unfreeze_plots_signal.emit()
        self._clear_safety_latch_signal.emit()
        if self._sync_record_enabled and not self.data_worker.is_recording():
            self.start_record()
            self._sync_record_enabled = False

    @Slot(dict)
    def update_labels(self, data):
        self.homing_ctrl.current_raw_disp = data["uni_disp"] + data["uni_zero_D"]
        self.sensor_panel.update_uni(data["uni_load"], data["uni_disp"])
        self.sensor_panel.update_uni_offset(data["uni_zero_L"], data["uni_zero_D"])
        self.dashboard_panel.update_side_readouts(data["uni_load"], data["uni_disp"])

    @Slot(dict)
    def update_graphs(self, data):
        self.graph_ctrl.update_graphs(data)

    @Slot(str)
    def handle_break_stop(self, msg):
        if hasattr(self.sensor_panel, "chk_bd_uni"):
            self.sensor_panel.chk_bd_uni.blockSignals(True)
            self.sensor_panel.chk_bd_uni.setChecked(False)
            self.sensor_panel.chk_bd_uni.blockSignals(False)
        if self.rec_ctrl._is_recording or self.data_worker.is_recording():
            self.stop_record()
        QMessageBox.information(self, "Auto-Stop Triggered", msg)

    @Slot(str)
    def handle_overload_stop(self, msg):
        if self.rec_ctrl._is_recording or self.data_worker.is_recording():
            self.stop_record()
        QMessageBox.critical(self, "Safety Overload", msg)

    @Slot(str)
    def handle_recording_error(self, msg):
        self.error_mgr.collect("Recording", msg)

    @Slot(float, int)
    def handle_preload_start(self, target, rpm):
        if not self.serial_handler.is_connected():
            QMessageBox.critical(self, "Connection Error", "USB is disconnected!")
            return
        if not self.data_worker._has_valid_frame:
            QMessageBox.warning(
                self,
                "Sensor Not Ready",
                "No valid sensor reading received yet. Wait for live load data before starting preload."
            )
            return
        if self.data_worker._overload_fired:
            from machine_config import MCfg
            curr_load = self.data_worker._uni_load_filtered - self.data_worker._uni_load_offset
            if abs(curr_load) > MCfg.load_cell_capacity_n():
                QMessageBox.critical(
                    self,
                    "Load Safety Limit Active",
                    f"Current load ({curr_load:.1f} N) exceeds ±{MCfg.load_cell_capacity_n():.0f} N.\n"
                    "Relieve the load before starting preload."
                )
                return
            reply = QMessageBox.question(
                self,
                "Reset Load Safety Latch?",
                f"The ±{MCfg.load_cell_capacity_n():.0f} N load safety latch was triggered earlier.\n"
                f"Current load ({curr_load:.1f} N) is now within safe limits.\n\n"
                "Reset the safety latch and start preload?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if reply != QMessageBox.Yes:
                return
            self._clear_safety_latch_signal.emit()
        self._last_preload_target = target
        self._start_preload_signal.emit(target, rpm)

    @Slot()
    def handle_preload_finished(self):
        logger.info("Preload finished (target=%.2f N)", self._last_preload_target)
        QMessageBox.information(
            self,
            "Preload Complete",
            f"Preload target ({self._last_preload_target:g} N) reached.\nMotor stopped."
        )

    @Slot(bool, str)
    def handle_connection_status(self, is_connected, msg):
        self.conn_panel.update_status_display(is_connected, msg)

    @Slot()
    def start_record(self):
        self.rec_ctrl.start_record()

    @Slot()
    def stop_record(self):
        self.rec_ctrl.stop_record()

    def show_critical_error_box(self, title, message):
        QMessageBox.critical(self, title, message)

    def closeEvent(self, event):
        reply = QMessageBox.question(
            self, 'Confirm Exit',
            "Are you sure you want to close InsituMicronGUI?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.serial_handler.disconnect()
            if hasattr(self.camera_panel, 'worker'):
                self.camera_panel.worker.request_stop()
            if hasattr(self.camera_panel, '_cam_thread'):
                self.camera_panel._cam_thread.quit()
                self.camera_panel._cam_thread.wait(3000)
            if hasattr(self.camera_panel, 'worker'):
                self.camera_panel.worker.shutdown()
            if hasattr(self, 'data_thread'):
                self.data_thread.quit()
                self.data_thread.wait(3000)
            event.accept()
        else:
            event.ignore()

    # --- New Handlers ---
    @Slot(str, int)
    def handle_test_phase_changed(self, name, idx):
        pass # UI to be added

    @Slot(dict)
    def handle_test_complete(self, summary):
        pass

    @Slot(str)
    def handle_test_aborted(self, reason):
        pass

    @Slot(dict)
    def handle_pid_status_update(self, data):
        pass
