; AETHER 1.0 per-user Windows installer.
; Build dist/AETHER with aether.spec before compiling this script with ISCC.exe.

#define AppName "AETHER"
#define AppVersion "1.1.4"
#define AppPublisher "AETHER contributors"
#define AppExeName "AETHER.exe"

[Setup]
AppId={{6F35C4B7-2E2F-4B5E-9E52-6C4D1A8E1000}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
VersionInfoVersion=1.1.4.0
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppName} Setup
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}
DefaultDirName={autopf}\AETHER
DefaultGroupName=AETHER
DisableProgramGroupPage=yes
AllowNoIcons=yes
OutputDir=..\dist
OutputBaseFilename=AETHER-Setup-Windows-x64
SetupIconFile=..\assets\icon.ico
UninstallDisplayName={#AppName}
UninstallDisplayIcon={app}\{#AppExeName}
LicenseFile=..\LICENSE
Compression=lzma2/ultra64
SolidCompression=yes
LZMAUseSeparateProcess=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
MinVersion=10.0.10240
CloseApplications=yes
CloseApplicationsFilter=AETHER.exe
RestartApplications=no
UsePreviousAppDir=yes
UsePreviousTasks=yes
SetupLogging=yes

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: unchecked
Name: "startup"; Description: "Launch AETHER when I &sign in to Windows"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "..\dist\AETHER\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\AETHER\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\AETHER"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"
Name: "{autodesktop}\AETHER"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Registry]
; This is the same per-user Run value maintained by AETHER's Settings dialog.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "AETHER"; ValueData: """{app}\{#AppExeName}"""; Tasks: startup; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName} and prepare the local model"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent unchecked

; Deliberately no [UninstallDelete] entries: settings, screenshots, caches, and
; downloaded models under %LOCALAPPDATA%\AETHER survive uninstall. Users can
; back up or remove that directory explicitly after uninstalling.
