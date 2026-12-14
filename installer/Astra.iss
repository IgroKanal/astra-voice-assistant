#ifndef PreviewDir
  #error "Pass /DPreviewDir=<verified Astra preview directory>"
#endif
#ifndef AstraVersion
  #error "Pass /DAstraVersion=<product version>"
#endif

[Setup]
AppId={{8C789EB9-22D1-4FB4-8A80-BF29697963A7}
AppName=Astra Voice Assistant
SetupIconFile={#PreviewDir}\assets\branding\astra.ico
AppVersion={#AstraVersion}
AppPublisher=Astra Voice Assistant
DefaultDirName={localappdata}\Programs\Astra Voice Assistant
DefaultGroupName=Astra Voice Assistant
PrivilegesRequired=lowest
UsePreviousAppDir=yes
DisableProgramGroupPage=yes
OutputBaseFilename=Astra-Setup-{#AstraVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
SetupLogging=no
UninstallDisplayName=Astra Voice Assistant
UninstallDisplayIcon={app}\{#AstraVersion}\Astra.exe
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
VersionInfoCompany=Astra Voice Assistant
VersionInfoDescription=Astra Voice Assistant installer
VersionInfoProductName=Astra Voice Assistant
VersionInfoProductVersion={#AstraBinaryVersion}
VersionInfoTextVersion={#AstraVersion}

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
russian.DesktopIcon=Создать ярлык на рабочем столе
english.DesktopIcon=Create a desktop shortcut
russian.AdditionalIcons=Дополнительные ярлыки:
english.AdditionalIcons=Additional shortcuts:
russian.LaunchAstra=Запустить Astra Voice Assistant
english.LaunchAstra=Launch Astra Voice Assistant

[Tasks]
Name: "desktopicon"; Description: "{cm:DesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#PreviewDir}\*"; DestDir: "{app}\{#AstraVersion}"; Excludes: "logs\*,*.log,*.tmp"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#LauncherDir}\AstraLaunch.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#LauncherDir}\current"; DestDir: "{app}"; Flags: onlyifdoesntexist
#ifdef TrustedKey
Source: "{#TrustedKey}"; DestDir: "{app}"; DestName: "trusted-release.pub"; Flags: ignoreversion
#endif

[Icons]
Name: "{autoprograms}\Astra Voice Assistant"; Filename: "{app}\AstraLaunch.exe"; WorkingDir: "{app}"; IconFilename: "{app}\{#AstraVersion}\Astra.exe"
Name: "{autodesktop}\Astra Voice Assistant"; Filename: "{app}\AstraLaunch.exe"; WorkingDir: "{app}"; Tasks: desktopicon; IconFilename: "{app}\{#AstraVersion}\Astra.exe"

[Run]
Filename: "{app}\AstraLaunch.exe"; Description: "{cm:LaunchAstra}"; WorkingDir: "{app}"; Flags: postinstall skipifsilent nowait

; User data lives in %LOCALAPPDATA%\AstraVoiceAssistant and is deliberately
; absent from [UninstallDelete], so uninstall never removes settings, memory,
; reminders, TTS cache, or logs.
