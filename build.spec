# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, copy_metadata

# 1. Collect all third-party libraries and native binaries
ps_datas, ps_binaries, ps_hiddenimports = collect_all('PySpin')      # FLIR Spinnaker SDK & native camera DLLs
cv_datas, cv_binaries, cv_hiddenimports = collect_all('cv2')         # OpenCV native binaries & modules
ox_datas, ox_binaries, ox_hiddenimports = collect_all('openpyxl')    # Excel reporting
rl_datas, rl_binaries, rl_hiddenimports = collect_all('reportlab')   # PDF generation
sp_datas, sp_binaries, sp_hiddenimports = collect_all('scipy')       # Material analysis engine
pg_datas, pg_binaries, pg_hiddenimports = collect_all('pyqtgraph')   # Real-time curve plotting
ser_datas, ser_binaries, ser_hiddenimports = collect_all('serial')   # PySerial motor communication
pil_datas, pil_binaries, pil_hiddenimports = collect_all('PIL')      # Image processing & graph burning
np_datas, np_binaries, np_hiddenimports = collect_all('numpy')       # High-speed signal processing

all_binaries = ps_binaries + cv_binaries + ox_binaries + rl_binaries + sp_binaries + pg_binaries + ser_binaries + pil_binaries + np_binaries
all_datas = ps_datas + cv_datas + ox_datas + rl_datas + sp_datas + pg_datas + ser_datas + pil_datas + np_datas
all_hiddenimports = ps_hiddenimports + cv_hiddenimports + ox_hiddenimports + rl_hiddenimports + sp_hiddenimports + pg_hiddenimports + ser_hiddenimports + pil_hiddenimports + np_hiddenimports

metadata = (
    copy_metadata('openpyxl') +
    copy_metadata('reportlab') +
    copy_metadata('scipy') +
    copy_metadata('pyqtgraph') +
    copy_metadata('pillow') +
    copy_metadata('numpy') +
    copy_metadata('PySide6')
)

a = Analysis(
    ['main.py'],
    pathex=['.'],
    binaries=all_binaries,
    datas=[
        ('LICENSES', 'LICENSES'),
        ('config', 'config'),
        ('methods', 'methods'),
        ('execution', 'execution'),
        ('app_icon.ico', '.'),
        ('app_icon_new.ico', '.'),
        ('InsituMicronlogo.jpg', '.'),
        ('IM_logo_only.jpg', '.'),
    ] + all_datas + metadata,
    hiddenimports=[
        # PySide6 Qt modules
        'PySide6.QtCore',
        'PySide6.QtWidgets',
        'PySide6.QtGui',
        'PySide6.QtPrintSupport',
        'PySide6.QtSvg',
        'PySide6.QtSvgWidgets',
        # Serial port enumerators
        'serial.tools.list_ports',
        'serial.tools.list_ports_windows',
        # Application modules and execution package
        'execution',
        'execution.material_analysis',
        'execution.pdf_reporter',
        'gui',
        'gui_panels',
        'gui_test_views',
        'gui_analysis',
        'gui_execution',
        'gui_method_builder',
        'controllers',
        'data_worker',
        'pid_controller',
        'test_engine',
        'serial_handler',
        'machine_config',
        'settings',
        'constants',
        'theme',
        'logging_config',
        'interfaces',
        # NumPy internals
        'numpy.core._methods',
        'numpy.lib.format',
    ] + all_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter',
        'matplotlib',
        'pandas',
        'pytest',
    ],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='InsituMicronGUI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # Disabled - UPX can corrupt Qt/NumPy/Spinnaker DLLs
    upx_exclude=[],
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='app_icon.ico',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='InsituMicronGUI',
)
