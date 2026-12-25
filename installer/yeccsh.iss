; yeccsh 安装包脚本（Inno Setup 6）
;
; 构建前先跑 build\build.ps1 或 pyinstaller build\yeccsh.spec，确保 ..\dist\yeccsh\ 存在。
;   iscc installer\yeccsh.iss
;   iscc /DAppVersion=0.1.1 installer\yeccsh.iss   ; 覆盖版本号（CI 用 tag 覆盖）
;
; 设计要点：
;   - 按用户安装（PrivilegesRequired=lowest），装到 %LOCALAPPDATA%\Programs\yeccsh，不需要管理员权限
;   - 卸载只删除安装目录与快捷方式；用户数据（%APPDATA%\yeccsh 及自定义存储目录）一律保留

#ifndef AppVersion
  #define AppVersion "0.1.1"
#endif

#define AppName "yeccsh"
#define AppPublisher "yeccsh contributors"
#define AppExeName "yeccsh.exe"
; 固定 GUID：升级时沿用同一个 AppId，才能正确识别旧版本
#define AppId "{{7C2F5B10-9A3D-4E6B-8F41-2D5C7A9E3B64}"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppCopyright=Copyright (c) 2026 yeccsh contributors. MIT License.
VersionInfoVersion={#AppVersion}
VersionInfoDescription={#AppName} Setup
DefaultDirName={localappdata}\Programs\yeccsh
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=yeccsh-setup-{#AppVersion}
SetupIconFile=..\assets\yeccsh.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName} {#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
CloseApplications=yes
RestartApplications=no
AllowNoIcons=yes

[Languages]
; 中文语言文件随仓库提供（Inno Setup 6.7 起不再自带），CI 装完 Inno 也能直接编译
Name: "chinesesimplified"; MessagesFile: "ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加任务:"
Name: "autostart"; Description: "开机自动启动 yeccsh(&A)"; GroupDescription: "启动选项:"; Flags: unchecked

[Files]
Source: "..\dist\yeccsh\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Registry]
; 开机自启写 HKCU，不需要管理员权限；卸载时删掉这个值
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#AppName}"; ValueData: """{app}\{#AppExeName}"""; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#AppExeName}"; Description: "启动 {#AppName}"; Flags: nowait postinstall skipifsilent

; [UninstallDelete] 刻意不写任何条目：
;   - {userappdata}\yeccsh（设置、消息、知识库、备份、日志、Telegram 凭据）属于用户数据，卸载时保留
;   - 用户在「设置 → 数据设置」里自定义的存储目录更不在安装器管辖范围内
;   - 安装目录内的文件由 Inno Setup 按安装清单自动删除
