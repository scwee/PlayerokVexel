param([switch]$BuildOnly, [switch]$Banner)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
function Install-Dependency([string]$Package, [string[]]$Extra = @()) {
    winget install --id $Package --exact --source winget @Extra
    if ($LASTEXITCODE -ne 0) { throw "Install $Package and retry Setup.bat" }
    $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User') + ';' + $env:Path
}
function Find-Python {
    foreach ($v in '3.12','3.13','3.11','3.10') {
        $exe = "$env:LocalAppData\Programs\Python\Python$($v.Replace('.',''))\python.exe"
        if (Test-Path $exe) { return $exe }
        if (Get-Command py.exe -ErrorAction SilentlyContinue) {
            $exe = & py.exe "-$v" -c 'import sys; print(sys.executable)' 2>$null
            if ($LASTEXITCODE -eq 0) { return $exe }
        }
    }
}
$python = Find-Python
if (!$python) {
    Install-Dependency 'Python.Python.3.12'
    $python = Find-Python
    if (!$python) { throw 'Reopen your terminal after Python installation.' }
}
if ($Banner) { & $python bot/vexel/banner.py; exit $LASTEXITCODE }
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (!(Test-Path $vswhere) -or !(& $vswhere -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath)) {
    Install-Dependency 'Microsoft.VisualStudio.2022.BuildTools' @('--override','--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended')
}
if (!(Get-Command cargo.exe -ErrorAction SilentlyContinue)) { Install-Dependency 'Rustlang.Rustup' }
$extraArgs = @()
if ($BuildOnly) { $extraArgs += '--build-only' }
& $python bot/bootstrap.py @extraArgs
exit $LASTEXITCODE
