#ifndef AppVersion
  #define AppVersion "1.0.0rc1"
#endif
#ifndef AppBuildRoot
  #define AppBuildRoot "..\..\dist\windows\BreakoutDesk"
#endif
[Setup]
AppId={{41ADC749-7383-43DC-9D61-A0D6785E0BE3}
AppName=Breakout Desk
AppVersion={#AppVersion}
VersionInfoVersion=1.0.0.0
DefaultDirName={localappdata}\Programs\BreakoutDesk
DefaultGroupName=Breakout Desk
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputBaseFilename=BreakoutDesk-Go-MiniApp-Setup
OutputDir=..\..\dist\installers
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\BreakoutDesk.exe

[Tasks]
Name: "desktopicon"; Description: "Ярлык на рабочем столе"; Flags: unchecked

[Files]
Source: "{#AppBuildRoot}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\Breakout Desk"; Filename: "{app}\BreakoutDesk.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\Breakout Desk"; Filename: "{app}\BreakoutDesk.exe"; WorkingDir: "{app}"; Tasks: desktopicon

; User data and OAuth identity live outside {app}; upgrades and uninstall leave them intact.
