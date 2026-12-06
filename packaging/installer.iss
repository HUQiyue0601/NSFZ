#define MyAppName "南山访知"
#define MyAppVersion "0.1.0"
#define MyAppPublisher "MuchoHuan_Mini"
#define MyAppExeName "start.cmd"

#ifndef StageDir
  #define StageDir "stage\nanshanfangzhi-0.1.0"
#endif

[Setup]
AppId={{7EBD186D-DA87-40D4-906B-B2BECB1E6541}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppComments=把一本书变成一张会动的知识地图
DefaultDirName={localappdata}\NanshanFangzhi
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=nanshanfangzhi-{#MyAppVersion}-setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\{#MyAppExeName}
VersionInfoVersion=0.1.0.0
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} 安装程序
VersionInfoProductName={#MyAppName}

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "tests\check_prereqs.ps1"; DestDir: "{tmp}"; Flags: dontcopy

[Icons]
Name: "{userprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{userdesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\packaging\install-from-installer.ps1"" -Python {param:PYTHON|python}"; StatusMsg: "正在安装 Python 依赖并构建前端（首次需要几分钟）..."; Flags: waituntilterminated
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\fz-ctx-manager-repository\.venv"
Type: filesandordirs; Name: "{app}\manim-modification-repository\.venv"
Type: filesandordirs; Name: "{app}\knoledge-relevancy-graph\.venv"
Type: filesandordirs; Name: "{app}\board\node_modules"
Type: filesandordirs; Name: "{app}\board\dist"
Type: files; Name: "{app}\start.cmd"
Type: files; Name: "{app}\install.log"

[Code]
function RunCheck(const Exe, Params: string): Boolean;
var
  ResultCode: Integer;
  Ok: Boolean;
begin
  Ok := Exec(Exe, Params, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Log('preflight: ' + Exe + ' ' + Params + ' -> code=' + IntToStr(ResultCode));
  Result := Ok and (ResultCode = 0);
end;

function InitializeSetup(): Boolean;
begin
  Result := True;

  ExtractTemporaryFile('check_prereqs.ps1');
  if not RunCheck('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File ' + ExpandConstant('{tmp}\check_prereqs.ps1')) then
  begin
    SuppressibleMsgBox('前置检查未通过：需要 Python 3.12+、Node.js 20.19+（或 22.12+）和 ffmpeg。'#13#10 +
      '请安装后重新运行安装程序；详细结果见安装日志。',
      mbError, MB_OK, IDOK);
    Result := False;
    Exit;
  end;
end;

