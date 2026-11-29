; ==============================================================================
; ContextAI Utility - Production Inno Setup Script
; Соответствует Windows Design Guidelines и Microsoft Security Best Practices
; ==============================================================================

#define MyAppName "ContextAI Utility"
#define MyAppVersion "2.2.0"
#define MyAppPublisher "ContextAI Team"
#define MyAppURL "https://github.com/ContextAI/Utility"
#define MyAppExeName "ContextAI.exe"
#define AppIdGUID "{8B5C0F9D-7E3B-4921-A9D6-3F8E01248C5B}"

[Setup]
; Уникальный GUID приложения в реестре Windows
AppId={{#AppIdGUID}}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}

; Каталог установки по умолчанию: C:\Program Files\ContextAI (64-бит)
DefaultDirName={autopf}\ContextAI
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes

; Права администратора требуются ТОЛЬКО установщику для записи в Program Files
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=dialog commandline

; Архитектура x64
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

; Выходной каталог и имя готового инсталлятора
OutputDir=dist_installer
OutputBaseFilename=ContextAI_Setup_v{#MyAppVersion}
SetupIconFile=ui\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}

; Максимальное сжатие LZMA2
Compression=lzma2/ultra64
SolidCompression=yes

; Современный стиль интерфейса установщика
WizardStyle=modern
WizardResizable=no

; Настройки деинсталлятора в Add/Remove Programs (Панель управления)
UninstallDisplayName={#MyAppName}
CloseApplications=yes
CloseApplicationsFilter={#MyAppExeName}
RestartApplications=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "Запускать ContextAI при входе в Windows"; GroupDescription: "Автозапуск:"; Flags: unchecked

[Files]
; Главный нативный исполняемый файл приложения (Rust, без внешних DLL/_internal)
Source: "dist\ContextAI\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion

; Статический веб-интерфейс (read-only)
Source: "dist\ContextAI\ui\*"; DestDir: "{app}\ui"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist

; Встроенные базовые шаблоны скиллов (read-only)
Source: "dist\ContextAI\skills\*"; DestDir: "{app}\skills"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist

; Подменю для главного меню ПКМ Windows 11 (ставится из настроек программы)
Source: "dist\ContextAI\win11_menu\*"; DestDir: "{app}\win11_menu"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist

[Icons]
; Ярлык в меню "Пуск"
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
; Ярлык на Рабочем столе (если выбран)
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Опциональный автозапуск для текущего пользователя
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "ContextAI"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: autostart

[UninstallDelete]
; ПРАВИЛО ЧИСТОГО УДАЛЕНИЯ:
; Очищаем только временные файлы внутри каталога Program Files, если такие возникли
Type: files; Name: "{app}\*.tmp"
Type: files; Name: "{app}\*.log"

; СТРОГОЕ ПРАВИЛО СОХРАННОСТИ ДАННЫХ ПОЛЬЗОВАТЕЛЯ:
; Каталоги {userappdata}\ContextAI (%AppData%) и {localappdata}\ContextAI (%LocalAppData%)
; ЗДЕСЬ НЕ УКАЗЫВАЮТСЯ И НЕ УДАЛЯЮТСЯ!
; База SQLite, конфигурация пользователя, скачанные модели и логи остаются в неприкосновенности.

[Run]
; Запуск приложения после завершения установки от имени обычного пользователя
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
// Корректное завершение работающего экземпляра перед установкой
function InitializeSetup(): Boolean;
var
  ErrorCode: Integer;
begin
  Result := True;
  Exec('taskkill.exe', '/F /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ErrorCode);
end;

// Корректное завершение работающего экземпляра перед деинсталляцией
function InitializeUninstall(): Boolean;
var
  ErrorCode: Integer;
begin
  Result := True;
  Exec('taskkill.exe', '/F /IM {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ErrorCode);
end;
