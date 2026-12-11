#ifndef Version
  #error Version is required
#endif
#ifndef Stage
  #error Stage is required
#endif

[Setup]
AppId={{E31B623F-790C-4FD4-9E55-6628D1BD09AA}
AppName=PIA
AppVersion={#Version}
VersionInfoVersion={#Version}.0
DefaultDirName={localappdata}\Programs\PIA
DefaultGroupName=PIA
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
UninstallDisplayIcon={app}\PIA.exe
SetupIconFile={#Stage}\seed\src\images\pia.ico
OutputBaseFilename=PIA-Setup-{#Version}
Compression=lzma2
SolidCompression=yes
CloseApplications=no
WizardStyle=modern

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar um atalho na Área de Trabalho"; Flags: unchecked
Name: "autostart"; Description: "Iniciar a PIA ao entrar no Windows"; Check: CanOfferAutostart

[Files]
Source: "{#Stage}\PIA.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\seed\packaging\bootstrap.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\seed.version"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#Stage}\seed\*"; DestDir: "{app}\seed\{#Version}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Stage}\seed\*"; DestDir: "{app}\releases\{#Version}"; Flags: onlyifdoesntexist recursesubdirs createallsubdirs
Source: "{#Stage}\tools\*"; DestDir: "{app}\tools"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\PIA"; Filename: "{app}\PIA.exe"; WorkingDir: "{app}"
Name: "{userdesktop}\PIA"; Filename: "{app}\PIA.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userstartup}\PIA"; Filename: "{app}\PIA.exe"; WorkingDir: "{app}"; Tasks: autostart; Check: ShouldCreateStartup; Flags: uninsneveruninstall

[Run]
Filename: "{app}\PIA.exe"; WorkingDir: "{app}"; Description: "Abrir a PIA"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\state.json"
Type: files; Name: "{app}\state.lock"
Type: files; Name: "{app}\worker.lock"
Type: files; Name: "{app}\launch.lock"
Type: filesandordirs; Name: "{app}\releases"
Type: filesandordirs; Name: "{app}\environments"
Type: filesandordirs; Name: "{app}\staging"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\cache"
Type: filesandordirs; Name: "{app}\logs"
Type: dirifempty; Name: "{app}"

[Code]
var
  ExistingInstall: Boolean;

procedure InitializeWizard;
begin
  ExistingInstall := FileExists(AddBackslash(WizardDirValue()) + 'PIA.exe');
end;

function CanOfferAutostart: Boolean;
begin
  Result := not ExistingInstall;
end;

function ShouldCreateStartup: Boolean;
begin
  Result := not WizardSilent() and not ExistingInstall;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  StartupLink: String;
  Shell, Shortcut: Variant;
begin
  if CurUninstallStep <> usUninstall then
    Exit;
  StartupLink := ExpandConstant('{userstartup}\PIA.lnk');
  if not FileExists(StartupLink) then
    Exit;
  try
    Shell := CreateOleObject('WScript.Shell');
    Shortcut := Shell.CreateShortcut(StartupLink);
    if CompareText(Shortcut.TargetPath, ExpandConstant('{app}\PIA.exe')) = 0 then
      DeleteFile(StartupLink);
  except
    Log('Não foi possível verificar o atalho de inicialização da PIA.');
  end;
end;
