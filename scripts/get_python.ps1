# Installs Python for the current user when Run.cmd finds none.
# 1. offline\python\python-*-amd64.exe (made by scripts\make_offline.ps1): no internet needed.
# 2. With winget: winget install.
# 3. Without winget (Windows Server, LTSC, locked-down images): downloads the
#    official installer from python.org.
# Every installer file is run only if its Authenticode signature is from the
# Python Software Foundation; it is run silently, per user.
# Exit code 0 when the installer succeeded. Keep this file ASCII-only.
param([string]$Version = '3.14.10')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # the progress bar makes Invoke-WebRequest very slow on PowerShell 5.1

function Test-PsfSigned([string]$Path) {
    $sig = Get-AuthenticodeSignature $Path
    if ($sig.Status -eq 'Valid' -and $sig.SignerCertificate.Subject -like '*O=Python Software Foundation*') { return $true }
    Write-Host "$Path is not signed by the Python Software Foundation ($($sig.Status)); not running it."
    return $false
}

function Install-From([string]$Exe) {
    Write-Host "Installing Python from $Exe (per user, takes a minute)..."
    $p = Start-Process -FilePath $Exe -ArgumentList '/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_test=0' -Wait -PassThru
    return $p.ExitCode
}

try {
    $offline = Join-Path (Split-Path -Parent $PSScriptRoot) 'offline\python'
    $local = Get-ChildItem $offline -Filter 'python-*-amd64.exe' -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending | Select-Object -First 1
    if ($local) {
        if (-not (Test-PsfSigned $local.FullName)) { exit 1 }
        exit (Install-From $local.FullName)
    }

    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Installing Python $Version with winget..."
        winget install -e --id Python.Python.3.14 --scope user
        exit $LASTEXITCODE
    }

    Write-Host "winget not found; downloading Python $Version from python.org..."
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $exe = Join-Path $env:TEMP "python-$Version-amd64.exe"
    Invoke-WebRequest -Uri "https://www.python.org/ftp/python/$Version/python-$Version-amd64.exe" -OutFile $exe -UseBasicParsing

    if (-not (Test-PsfSigned $exe)) {
        Remove-Item $exe -Force -ErrorAction SilentlyContinue
        exit 1
    }
    $code = Install-From $exe
    Remove-Item $exe -Force -ErrorAction SilentlyContinue
    exit $code
} catch {
    Write-Host "Installing Python failed: $($_.Exception.Message)"
    exit 1
}
