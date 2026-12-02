# Confirm a PyInstaller onedir layout can load python312.dll on another PC.
# Usage: pwsh -File scripts\check_windows_runtime.ps1 -AppDir dist\VideoCompliance
# The name python312.dll follows the workflow pin, actions/setup-python 3.12.

param(
    [Parameter(Mandatory = $true)]
    [string]$AppDir
)

$ErrorActionPreference = "Stop"
$internal = Join-Path $AppDir "_internal"
if (-not (Test-Path -LiteralPath $internal)) {
    throw "missing $internal"
}

foreach ($name in @("python312.dll", "python3.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll")) {
    $path = Join-Path $internal $name
    if (-not (Test-Path -LiteralPath $path)) {
        throw "missing $path"
    }
}

$forbidden = @(
    Get-ChildItem -LiteralPath $internal -Recurse -File | Where-Object {
        $_.Name -like "api-ms-win-*.dll" -or
            $_.Name -like "ext-ms-win-*.dll" -or
            $_.Name -eq "ucrtbase.dll"
    }
)
if ($forbidden.Count -gt 0) {
    $names = $forbidden | ForEach-Object { $_.FullName }
    throw ("OS DLLs must not be bundled: " + ($names -join ", "))
}

Write-Host "Windows runtime layout ok: $internal"
