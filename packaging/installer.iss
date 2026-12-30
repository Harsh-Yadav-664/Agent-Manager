; Inno Setup: installs for the current user, so Windows asks for no administrator rights.
; Build with: iscc /DVersion=0.1.0 packaging\installer.iss
#ifndef Version
  #define Version "0.0.0"
#endif

[Setup]
AppId={{7B0E0C53-6C55-4B7B-9F0B-2F6D3A0B7E11}
AppName=Agent Manager
AppVersion={#Version}
AppPublisher=Harsh Yadav
AppPublisherURL=https://github.com/Harsh-Yadav-664/Agent-Manager
DefaultDirName={localappdata}\Programs\Agent Manager
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
LicenseFile=..\LICENSE
SetupIconFile=..\src\agent_manager\web\icon.ico
UninstallDisplayIcon={app}\AgentManager.exe
OutputDir=..\dist
OutputBaseFilename=AgentManager-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
; PrepareToInstall ends our own programs. Windows' way would send Ctrl+C to an agent's console.
CloseApplications=no

[Tasks]
Name: desktopicon; Description: "Add a shortcut to the desktop"; Flags: unchecked

[InstallDelete]
; Files of the version before, so that none is left over. User data is somewhere else.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\AgentManager\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Agent Manager"; Filename: "{app}\AgentManager.exe"; AppUserModelID: "AgentManager.App"
Name: "{autodesktop}\Agent Manager"; Filename: "{app}\AgentManager.exe"; AppUserModelID: "AgentManager.App"; Tasks: desktopicon

[Run]
Filename: "{app}\AgentManager.exe"; Description: "Open Agent Manager"; Flags: nowait postinstall skipifsilent

[UninstallRun]
; Removes only what would point at the deleted program. Tasks, settings and backups stay.
Filename: "{app}\agm.exe"; Parameters: "app --prepare-uninstall"; Flags: runhidden; RunOnceId: "Forget"

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  { Ends the app and the copies that agents started. }
  if FileExists(ExpandConstant('{app}\agm.exe')) then
  begin
    Code := -1;
    Exec(ExpandConstant('{app}\agm.exe'), 'app --stop', '', SW_HIDE, ewWaitUntilTerminated, Code);
    Log('Closing the old version gave ' + IntToStr(Code));
  end;
  Result := '';
end;
