#define MyAppName "快乐跑步"
#ifndef MyBuildDir
  #define MyBuildDir "dist\KuailePaobu"
#endif
#ifndef MyInstallerDir
  #define MyInstallerDir "dist\installer"
#endif
#define MyAppVersion GetStringFileInfo(MyBuildDir + "\快乐跑步.exe", "ProductVersion")
#define MyAppPublisher "快乐跑步"
#define MyAppExeName "快乐跑步.exe"

[Setup]
AppId={{8DB6C5C5-4F4D-4AA8-AF5A-2EAA4A153C5F}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
OutputDir={#MyInstallerDir}
OutputBaseFilename=快乐跑步-Setup
Compression=lzma
SolidCompression=yes
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64
WizardStyle=modern
AppMutex=Local\KuailePaobuGui
CloseApplications=no

[Files]
Source: "{#MyBuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autodesktop}\快乐跑步"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{group}\快乐跑步"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动快乐跑步"; Flags: nowait postinstall skipifsilent
