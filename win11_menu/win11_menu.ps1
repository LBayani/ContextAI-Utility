<#
  Подменю ContextAI в главном меню ПКМ Windows 11.

    -Action Install    собрать, подписать и установить пакет
    -Action Uninstall  удалить пакет и доверие к сертификату
    -Action Check      только собрать неподписанный пакет во временной папке

  Скрипт работает от обычного пользователя. Права администратора нужны одному
  шагу: добавить сертификат ContextAI в LocalMachine\TrustedPeople (или убрать).
  Закрытый ключ не экспортируется и удаляется сразу после подписи пакета.
  Последняя строка вывода - результат для пользователя, код 0 - успех.
#>
[CmdletBinding()]
param(
    [ValidateSet('Install', 'Uninstall', 'Check')]
    [string]$Action = 'Install',
    [string]$Exe
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch { }

$PackageName = 'ContextAI.ExplorerMenu'
$Subject = 'CN=ContextAI Explorer Menu'
$ShellDir = Join-Path $env:LOCALAPPDATA 'ContextAI\shell'
$Payload = 'contextai_shell.dll', 'contextai_menu_host.exe'

function Find-SdkTool([string]$Name) {
    $root = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
    $tool = Get-ChildItem -Path (Join-Path $root "10.*\x64\$Name") -ErrorAction SilentlyContinue |
        Sort-Object { [version]$_.Directory.Parent.Name } -Descending | Select-Object -First 1
    if (-not $tool) { throw "Не найден $Name. Установите Windows SDK (компонент «Windows SDK Signing Tools»)." }
    $tool.FullName
}

function Invoke-Tool([string]$Tool, [string[]]$Arguments) {
    # 5.1 превращает stderr программ в ошибки при 'Stop' - проверяем код выхода сами.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $output = & $Tool @Arguments 2>&1 | Out-String } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw "$(Split-Path $Tool -Leaf): код $LASTEXITCODE. $($output.Trim())" }
}

function New-Package([string]$Work) {
    $stage = Join-Path $Work 'package'
    New-Item -ItemType Directory -Path $stage -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Assets') -Destination $stage -Recurse

    # Версия растёт с каждой установкой, иначе Windows не заменит прежний пакет.
    $now = Get-Date
    $version = '1.{0}.{1}.{2}' -f [int]($now.ToString('yy') + $now.DayOfYear.ToString('000')),
        ($now.Hour * 100 + $now.Minute), $now.Second
    $manifest = New-Object System.Xml.XmlDocument
    $manifest.Load((Join-Path $PSScriptRoot 'AppxManifest.xml'))
    if ($manifest.Package.Identity.Name -cne $PackageName -or $manifest.Package.Identity.Publisher -cne $Subject) {
        throw 'AppxManifest.xml не совпадает с именем пакета или сертификата в скрипте.'
    }
    $manifest.Package.Identity.SetAttribute('Version', $version)
    $manifest.Save((Join-Path $stage 'AppxManifest.xml'))

    $msix = Join-Path $Work 'ContextAI.ExplorerMenu.msix'
    # /nv: DLL и exe лежат вне пакета, makeappx не должен искать их внутри.
    Invoke-Tool (Find-SdkTool 'makeappx.exe') @('pack', '/o', '/nv', '/d', $stage, '/p', $msix)
    [pscustomobject]@{ Path = $msix; Version = $version }
}

function Invoke-Elevated([string]$Script) {
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Script))
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    try {
        $process = Start-Process -FilePath $powershell -Verb RunAs -WindowStyle Hidden -Wait -PassThru `
            -ArgumentList "-NoProfile -NonInteractive -EncodedCommand $encoded"
    } catch {
        throw 'Запрос администратора отклонён, изменения не внесены.'
    }
    if ($process.ExitCode -ne 0) { throw "Не удалось изменить список доверенных сертификатов (код $($process.ExitCode))." }
}

function Get-TrustedCertificates {
    @(Get-ChildItem Cert:\LocalMachine\TrustedPeople | Where-Object { $_.Subject -ceq $Subject })
}

# Заменяет все сертификаты ContextAI одним новым; без параметра - только удаляет.
# Сертификат передаётся в самой команде: файл между шагами можно было бы подменить.
function Set-Trust([string]$CertificateBase64 = '') {
    Invoke-Elevated @"
`$ErrorActionPreference = 'Stop'
try {
    `$store = New-Object Security.Cryptography.X509Certificates.X509Store('TrustedPeople', 'LocalMachine')
    `$store.Open('ReadWrite')
    foreach (`$old in @(`$store.Certificates | Where-Object { `$_.Subject -ceq '$Subject' })) { `$store.Remove(`$old) }
    if ('$CertificateBase64') {
        `$bytes = [Convert]::FromBase64String('$CertificateBase64')
        `$store.Add((New-Object Security.Cryptography.X509Certificates.X509Certificate2(, `$bytes)))
    }
    `$store.Close()
    exit 0
} catch { exit 1 }
"@
}

function Remove-SigningCertificates {
    # Вместе с закрытым ключом; копию сертификата New-SelfSignedCertificate кладёт и в CA.
    Get-ChildItem Cert:\CurrentUser\My | Where-Object { $_.Subject -ceq $Subject } |
        ForEach-Object { Remove-Item -LiteralPath $_.PSPath -DeleteKey -Force }
    Get-ChildItem Cert:\CurrentUser\CA | Where-Object { $_.Subject -ceq $Subject } |
        ForEach-Object { Remove-Item -LiteralPath $_.PSPath -Force }
}

function Remove-OldFolders([string]$Keep = '') {
    if (-not (Test-Path -LiteralPath $ShellDir)) { return }
    # Только папки версий; занятую DLL Windows отпустит позже - удалим в следующий раз.
    Get-ChildItem -LiteralPath $ShellDir -Directory |
        Where-Object { $_.Name -match '^v[\d.]+$' -and $_.FullName -ne $Keep } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue }
}

function Install-Menu([string]$Work) {
    if ([Environment]::OSVersion.Version.Build -lt 22000) { throw 'Нужна Windows 11.' }
    foreach ($file in $Payload) {
        if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $file))) {
            throw "Нет файла $file. Сначала соберите программу через build.bat."
        }
    }

    # Команды меню и путь к exe записывает сама программа.
    $menuFile = Join-Path $ShellDir 'menu.json'
    if ($Exe) {
        $Exe = (Resolve-Path -LiteralPath $Exe).ProviderPath
        $layers = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers' -ErrorAction SilentlyContinue
        if ($layers -and "$($layers.$Exe)" -match 'RUNASADMIN') {
            throw "У $Exe включён запуск от имени администратора. Снимите его: Свойства - Совместимость."
        }
        $process = Start-Process -FilePath $Exe -ArgumentList '--write-win11-menu' -Wait -PassThru
        if ($process.ExitCode -ne 0) { throw 'ContextAI не смог записать список команд меню.' }
    }
    if (-not (Test-Path -LiteralPath $menuFile)) { throw 'Нет списка команд. Запустите ContextAI и повторите установку.' }

    $package = New-Package $Work
    Remove-SigningCertificates
    try {
        $certificate = New-SelfSignedCertificate -Type Custom -Subject $Subject -FriendlyName 'ContextAI Explorer Menu' `
            -CertStoreLocation Cert:\CurrentUser\My -KeyUsage DigitalSignature -KeyExportPolicy NonExportable `
            -HashAlgorithm SHA256 -NotAfter (Get-Date).AddYears(5) `
            -TextExtension @('2.5.29.37={text}1.3.6.1.5.5.7.3.3', '2.5.29.19={text}')
        Invoke-Tool (Find-SdkTool 'signtool.exe') @('sign', '/fd', 'SHA256', '/s', 'My', '/sha1', $certificate.Thumbprint, $package.Path)
        $publicPart = [Convert]::ToBase64String($certificate.RawData)
    } finally {
        Remove-SigningCertificates
    }

    $target = Join-Path $ShellDir "v$($package.Version)"
    New-Item -ItemType Directory -Path $target -Force | Out-Null
    try {
        foreach ($file in $Payload) { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination $target }
        Set-Trust $publicPart
        Add-AppxPackage -Path $package.Path -ExternalLocation $target -ForceApplicationShutdown
    } catch {
        $failure = $_
        Remove-Item -LiteralPath $target -Recurse -Force -ErrorAction SilentlyContinue
        # Не оставляем доверие к сертификату, если пакет так и не установлен.
        if (-not (Get-AppxPackage -Name $PackageName) -and (Get-TrustedCertificates).Count) {
            try { Set-Trust } catch { Write-Output 'Сертификат ContextAI остался в доверенных: запустите удаление меню.' }
        }
        throw $failure
    }
    Remove-OldFolders $target
    Write-Output 'Готово: «ContextAI» добавлен в главное меню Windows 11. Если пункта нет, перезапустите Проводник.'
}

function Uninstall-Menu {
    Get-AppxPackage -Name $PackageName | ForEach-Object { Remove-AppxPackage -Package $_.PackageFullName }
    Remove-OldFolders
    Remove-SigningCertificates
    if ((Get-TrustedCertificates).Count) {
        try { Set-Trust } catch { throw "Меню удалено, но сертификат остался в доверенных. $($_.Exception.Message)" }
    }
    Write-Output 'Готово: «ContextAI» убран из главного меню Windows 11, сертификат удалён.'
}

$work = Join-Path ([IO.Path]::GetTempPath()) ('contextai-menu-' + [guid]::NewGuid().ToString('N'))
$code = 0
try {
    New-Item -ItemType Directory -Path $work | Out-Null
    switch ($Action) {
        'Install' { Install-Menu $work }
        'Uninstall' { Uninstall-Menu }
        'Check' {
            $package = New-Package $work
            Write-Output "Пакет собирается: версия $($package.Version), $((Get-Item -LiteralPath $package.Path).Length) байт."
        }
    }
} catch {
    Write-Output ('Ошибка: ' + ($_.Exception.Message -replace '\s+', ' '))
    $code = 1
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}
exit $code
