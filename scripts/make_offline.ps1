# Builds the offline folder for installing SaiHarness without internet access
# (Windows 11 / Windows Server 2025 in an isolated network):
#   offline\wheels  every package from requirements.txt with all dependencies, as wheels
#                   for Python 3.11-3.14 (64-bit Windows); bootstrap.py installs from here
#   offline\python  the official Python installer (signature checked); get_python.ps1 uses it
#   offline\filters the browser's ad and tracker filter lists (EasyList, EasyPrivacy)
# Run it on a computer WITH internet, after every change of requirements.txt, then copy
# the whole SaiHarness folder (with offline\) to the isolated computer and start Run.cmd.
# Keep this file ASCII-only.
param(
    [string]$PythonVersion = '3.14.10',
    [string[]]$Targets = @('3.11', '3.12', '3.13', '3.14'),
    [switch]$NoPython
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # the progress bar makes Invoke-WebRequest very slow on PowerShell 5.1

$root = Split-Path -Parent $PSScriptRoot
$wheels = Join-Path $root 'offline\wheels'
$pydir = Join-Path $root 'offline\python'
$req = Join-Path $root 'requirements.txt'

# an interpreter to run pip with: the project's .venv, else the py launcher, else python on PATH
$py = $null; $pyArgs = @()
if (Test-Path (Join-Path $root '.venv\Scripts\python.exe')) { $py = Join-Path $root '.venv\Scripts\python.exe' }
elseif (Get-Command py -ErrorAction SilentlyContinue) { $py = 'py'; $pyArgs = @('-3') }
elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = 'python' }
else { Write-Host 'Python is needed to download the packages (pip download).'; exit 1 }

New-Item -ItemType Directory -Force -Path $wheels | Out-Null
foreach ($t in $Targets) {
    Write-Host "Downloading wheels for Python $t ..."
    & $py @pyArgs -m pip download --disable-pip-version-check -q -r $req -d $wheels `
        --only-binary=:all: --platform win_amd64 --python-version $t --implementation cp
    if ($LASTEXITCODE -ne 0) { Write-Host "pip download failed for Python $t."; exit 1 }
}

# the browser's shield filter lists (core\browser\shields.py LISTS): an isolated computer cannot download them,
# so the browser seeds data\browser\filters from here on its first start
$filters = Join-Path $root 'offline\filters'
New-Item -ItemType Directory -Force -Path $filters | Out-Null
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
foreach ($list in @('easylist', 'easyprivacy')) {
    Write-Host "Downloading the $list filter list ..."
    $target = Join-Path $filters "$list.txt"
    Invoke-WebRequest -Uri "https://easylist.to/easylist/$list.txt" -OutFile "$target.part" -UseBasicParsing
    Move-Item "$target.part" $target -Force
}

if (-not $NoPython) {
    New-Item -ItemType Directory -Force -Path $pydir | Out-Null
    $name = "python-$PythonVersion-amd64.exe"
    $exe = Join-Path $pydir $name
    if (-not (Test-Path $exe)) {
        Get-ChildItem $pydir -Filter 'python-*-amd64.exe' | Remove-Item -Force   # keep one installer only
        Write-Host "Downloading $name from python.org ..."
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri "https://www.python.org/ftp/python/$PythonVersion/$name" -OutFile "$exe.part" -UseBasicParsing
        Move-Item "$exe.part" $exe -Force
    }
    $sig = Get-AuthenticodeSignature $exe
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notlike '*O=Python Software Foundation*') {
        Remove-Item $exe -Force
        Write-Host "$name is not signed by the Python Software Foundation ($($sig.Status)); removed."
        exit 1
    }
}

$size = (Get-ChildItem (Join-Path $root 'offline') -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
$count = (Get-ChildItem $wheels -File).Count
Write-Host ("Done: {0} wheels, offline folder {1:N0} MB." -f $count, $size)
exit 0
