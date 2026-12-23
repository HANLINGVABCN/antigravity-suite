; Antigravity Suite Windows Installer (Inno Setup 6, per-user non-UAC)
#ifndef AppVersion
  #define AppVersion "0.13.6"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\dist\AntigravitySuite"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif
#ifndef IconFile
  #define IconFile "..\..\dist\AntigravitySuite.ico"
#endif

[Setup]
AppId={{8F54B2E1-6D93-4D6A-9E6A-2C1B84A71F02}
AppName=Antigravity Suite
AppVersion={#AppVersion}
AppPublisher=HANLINGVABCN
AppPublisherURL=https://github.com/HANLINGVABCN/antigravity-suite
AppSupportURL=https://github.com/HANLINGVABCN/antigravity-suite/issues
DefaultDirName={localappdata}\Programs\AntigravitySuite
DefaultGroupName=Antigravity Suite
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma2/fast
SolidCompression=no
WizardStyle=modern
OutputDir={#OutputDir}
OutputBaseFilename=AntigravitySuite-v{#AppVersion}-win64-setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\AntigravitySuite.exe
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "default"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Antigravity Suite)"; GroupDescription: "附加选项:"
Name: "autostart"; Description: "开机自动启动（当前用户，常驻托盘与防直连守护）"; GroupDescription: "附加选项:"
Name: "takeover"; Description: "接管桌面/开始菜单 Antigravity 快捷方式（卸载时自动恢复）"; GroupDescription: "附加选项:"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Antigravity Suite"; Filename: "{app}\AntigravitySuite.exe"
Name: "{autodesktop}\Antigravity Suite"; Filename: "{app}\AntigravitySuite.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\AntigravitySuite.exe"; Parameters: "--repair-permissions"; Flags: runhidden waituntilterminated; Check: IsAdminNormalInstall
Filename: "{app}\AntigravitySuite.exe"; Parameters: "--install-autostart"; Flags: runhidden waituntilterminated runasoriginaluser; Tasks: autostart; Check: IsNormalInstall
Filename: "{app}\AntigravitySuite.exe"; Parameters: "--takeover-shortcuts"; Flags: runhidden waituntilterminated runasoriginaluser; Tasks: takeover; Check: IsNormalInstall
Filename: "{app}\AntigravitySuite.exe"; Description: "启动 Antigravity Suite 本地控制中心"; Flags: nowait postinstall skipifsilent runasoriginaluser
Filename: "{app}\AntigravitySuite.exe"; Flags: nowait runasoriginaluser; Check: HasAutoUpdateRelaunch

[UninstallRun]
Filename: "{app}\AntigravitySuite.exe"; Parameters: "--restore-shortcuts"; Flags: runhidden waituntilterminated; RunOnceId: "RestoreAntigravityShortcuts"
Filename: "{app}\AntigravitySuite.exe"; Parameters: "--uninstall-autostart"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveAntigravityAutostart"

[Code]
function HasAutoUpdateRelaunch: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/RELAUNCH') = 0 then
    begin
      Result := True;
      Exit;
    end;
end;

function IsNormalInstall: Boolean;
begin
  Result := not HasAutoUpdateRelaunch;
end;

function IsAdminNormalInstall: Boolean;
begin
  Result := IsAdmin and (not HasAutoUpdateRelaunch);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  // Stop any running AntigravitySuite.exe (main + overlay) without /T so an installer spawned by
  // in-app auto-update is never terminated and running Antigravity.exe stays untouched.
  if Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM AntigravitySuite.exe /F', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if ResultCode = 0 then
      Sleep(200);
  end;
end;
