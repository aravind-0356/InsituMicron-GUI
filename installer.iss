; installer.iss
; Inno Setup Script for InsituMicron GUI v4.1.1 (IITM LAB Uniaxial System)
; Bundles PyInstaller output directory and automates STM32 VCP driver installation.

#define MyAppName "InsituMicron GUI"
#define MyAppVersion "4.1.1"
#define MyAppPublisher "InsituMicron"
#define MyAppExeName "InsituMicronGUI.exe"

[Setup]
; App Information
AppId={{D1B4F4A5-E1A7-44E2-81D6-8F8D0B7A5C22}}
AppName={#MyAppName} Version {#MyAppVersion}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL=https://github.com/aravind-0356/InsituMicron-GUI
AppSupportURL=https://github.com/aravind-0356/InsituMicron-GUI
AppUpdatesURL=https://github.com/aravind-0356/InsituMicron-GUI
DefaultDirName={autopf}\{#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=LICENSES\LICENSE.txt
SetupMutex=InsituMicronGUISetupMutex

; Installer executable metadata
VersionInfoVersion=4.1.1.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} Installer
VersionInfoCopyright=Copyright (C) 2026 {#MyAppPublisher}

; Output configuration
OutputDir=Output
OutputBaseFilename=InsituMicron_GUI_v{#MyAppVersion}_Setup
SetupIconFile=app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern

; Requires admin privileges to install drivers
PrivilegesRequired=admin
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
; Main PyInstaller Output Directory
Source: "dist\InsituMicronGUI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; License Files
Source: "LICENSES\*"; DestDir: "{app}\LICENSES"; Flags: ignoreversion recursesubdirs createallsubdirs
; STM32 Virtual COM Port Driver Installer (extracted to temp dir during install)
Source: "drivers\stsw-stm32102\VCP_V1.5.0_Setup_W8_x64_64bits.exe"; DestDir: "{tmp}"; Flags: ignoreversion

[Icons]
; Start Menu Shortcut
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0
; Desktop Shortcut
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon; IconFilename: "{app}\{#MyAppExeName}"; IconIndex: 0

[Run]
; 1. Run the STM32 VCP Driver installer silently
Filename: "{tmp}\VCP_V1.5.0_Setup_W8_x64_64bits.exe"; Parameters: "/S"; StatusMsg: "Installing STM32 Virtual COM Port Driver..."; Flags: waituntilterminated; Check: NeedsSTM32Driver
; 2. Option to launch application after setup completes
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Messages]
FinishedHeadingLabel=Setup has finished installing [name].
FinishedLabel=Setup has installed [name] on your computer.%n%n1. CAMERA DRIVER:%n   The FLIR Spinnaker SDK runtime is bundled. If camera is not detected, ensure FLIR USB3 driver is active.%n%n2. LGPL COMPLIANCE:%n   PySide6 is licensed under LGPL v3. See {app}\LICENSES\ for details.%n%nA system restart may be required before first use.

[Code]
function NeedsSTM32Driver(): Boolean;
var
  Installed: Boolean;
begin
  Installed := 
    RegKeyExists(HKLM, 'SOFTWARE\STMicroelectronics\Virtual COM Port Driver') or
    RegKeyExists(HKLM, 'SOFTWARE\WOW6432Node\STMicroelectronics\Virtual COM Port Driver');

  if Installed then
    Log('NeedsSTM32Driver: STM32 VCP driver already installed - skipping.')
  else
    Log('NeedsSTM32Driver: STM32 VCP driver not found - will install.');

  Result := not Installed;
end;
