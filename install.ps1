# Smart Objects + Filter Mask installer for GIMP 3.x (Windows).
#   .\install.ps1              install or update
#   .\install.ps1 -Uninstall   remove the plug-ins and the GEGL modules
# Works offline from the files next to this script. The GEGL modules
# (smart-fx-begin.dll / smart-fx-end.dll) are copied if prebuilt ones are in gegl-ops\.
# If scripts are blocked:  powershell -ExecutionPolicy Bypass -File .\install.ps1
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'

$Here    = Split-Path -Parent $MyInvocation.MyCommand.Path
$Plugins = @('smart-objects', 'smart-filter-mask-guard')
$Ops     = @('smart-fx-begin', 'smart-fx-end')

# GIMP plug-in folders (%APPDATA%\GIMP\3.x\plug-ins); Microsoft Store builds are virtualised by Windows
$PluginDirs = @()
foreach ($v in '3.2', '3.0') {
    $cfg = Join-Path $env:APPDATA "GIMP\$v"
    if (Test-Path $cfg) { $PluginDirs += (Join-Path $cfg 'plug-ins') }
}
if ($PluginDirs.Count -eq 0) {
    Write-Warning 'No GIMP 3.x configuration folder found; using the GIMP 3.2 default.'
    $PluginDirs += (Join-Path $env:APPDATA 'GIMP\3.2\plug-ins')
}
# GEGL looks for user modules in %LOCALAPPDATA%\gegl-0.4\plug-ins
$GeglDirs = @((Join-Path $env:LOCALAPPDATA 'gegl-0.4\plug-ins'))

if ($Uninstall) {
    foreach ($d in $PluginDirs) {
        foreach ($p in $Plugins) {
            $t = Join-Path $d $p
            if (Test-Path $t) { Remove-Item -Recurse -Force $t; Write-Host "removed $t" }
        }
    }
    foreach ($g in $GeglDirs) {
        foreach ($o in $Ops) {
            $t = Join-Path $g "$o.dll"
            if (Test-Path $t) { Remove-Item -Force $t; Write-Host "removed $t" }
        }
    }
    Write-Host 'Done. Restart GIMP.'
    return
}

foreach ($d in $PluginDirs) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
    foreach ($p in $Plugins) {
        $src = Join-Path $Here $p
        if (-not (Test-Path $src)) { Write-Warning "missing folder $p next to the installer; skipped."; continue }
        $dst = Join-Path $d $p
        if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
        New-Item -ItemType Directory -Force -Path $dst | Out-Null
        Get-ChildItem -Path $src -Recurse -File |
            Where-Object { $_.FullName -notmatch '\\(__pycache__|\.git)\\' -and $_.Extension -ne '.pyc' } |
            ForEach-Object {
                $rel = $_.FullName.Substring($src.Length).TrimStart('\')
                $target = Join-Path $dst $rel
                New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
                Copy-Item -Force $_.FullName $target
            }
        if (-not (Test-Path (Join-Path $dst "$p.py"))) { Write-Warning "$p.py not found inside $dst" }
        Write-Host "installed $dst"
    }
}

$missing = $false
foreach ($o in $Ops) {
    $found = @("gegl-ops\$o.dll", "gegl-ops\build\$o.dll") |
        ForEach-Object { Join-Path $Here $_ } | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $found) { $missing = $true; Write-Warning "$o.dll not found in gegl-ops\ (Filter Mask needs it)."; continue }
    foreach ($g in $GeglDirs) {
        New-Item -ItemType Directory -Force -Path $g | Out-Null
        Copy-Item -Force $found $g
        Write-Host "installed $(Join-Path $g (Split-Path -Leaf $found))"
    }
}
if ($missing) { Write-Host 'Smart Objects will work; Filter Mask stays unavailable until the GEGL modules are built for Windows.' }
Write-Host 'Done. Restart GIMP.'
