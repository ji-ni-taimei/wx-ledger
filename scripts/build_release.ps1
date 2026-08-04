[CmdletBinding()]
param(
    [string]$OutputRoot,
    [switch]$KeepBuild
)

$ErrorActionPreference = "Stop"
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if ([string]::IsNullOrWhiteSpace($OutputRoot)) {
    $OutputRoot = Join-Path ([IO.Path]::GetTempPath()) "wx-ledger-release"
}
$releaseRoot = [IO.Path]::GetFullPath($OutputRoot)
$tempRoot = [IO.Path]::GetFullPath(([IO.Path]::GetTempPath())).TrimEnd([char[]]"\/")
$allowedTempRoots = @($tempRoot)
if ($env:RUNNER_TEMP) {
    $allowedTempRoots += [IO.Path]::GetFullPath($env:RUNNER_TEMP).TrimEnd([char[]]"\/")
}
$isAllowedTempPath = $false
foreach ($allowedTempRoot in $allowedTempRoots) {
    if (
        $releaseRoot.StartsWith($allowedTempRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -and
        -not $releaseRoot.Equals($allowedTempRoot, [StringComparison]::OrdinalIgnoreCase)
    ) {
        $isAllowedTempPath = $true
        break
    }
}
if (-not $isAllowedTempPath) {
    throw "OutputRoot must be inside a temporary directory"
}
if ($releaseRoot.StartsWith($projectRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Build output cannot be inside the source checkout"
}

if (Test-Path -LiteralPath $releaseRoot) {
    Remove-Item -LiteralPath $releaseRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $releaseRoot | Out-Null
$sourceRoot = Join-Path $releaseRoot "source"
$distRoot = Join-Path $releaseRoot "dist"
$workRoot = Join-Path $releaseRoot "work"
New-Item -ItemType Directory -Path $sourceRoot | Out-Null

# Use the index as the build input so ignored files and an unreviewed working
# tree can never enter a release by accident.
$prefix = $sourceRoot + [IO.Path]::DirectorySeparatorChar
& git -C $projectRoot checkout-index --all --prefix="$prefix"
if ($LASTEXITCODE -ne 0) {
    throw "Unable to check out staged build sources"
}

$env:WX_LEDGER_DATA_DIR = Join-Path $releaseRoot "runtime-data"
$specPath = Join-Path $sourceRoot "WxLedger.spec"
& pyinstaller --noconfirm --clean --distpath $distRoot --workpath $workRoot $specPath
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed"
}

$portablePath = Join-Path $distRoot "WxLedger"
& python (Join-Path $sourceRoot "scripts\release_gate.py") $portablePath
if ($LASTEXITCODE -ne 0) {
    throw "Release directory gate failed"
}

$archivePath = Join-Path $releaseRoot "WxLedger-Windows-x64.zip"
Compress-Archive -Path (Join-Path $portablePath "*") -DestinationPath $archivePath
& python (Join-Path $sourceRoot "scripts\release_gate.py") $archivePath
if ($LASTEXITCODE -ne 0) {
    throw "Release ZIP gate failed"
}

$archiveListing = & pyi-archive_viewer -l (Join-Path $portablePath "WxLedger.exe")
if ($archiveListing -match "(?i)(^|[\\/])tests?[\\/]|test_(core|app|advice)|synthetic-|qa_ledger") {
    throw "PyInstaller archive contains test or QA modules"
}
& (Join-Path $portablePath "WxLedger.exe") --help | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Portable executable help check failed"
}

$hash = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash
Write-Output "Release build passed: $archivePath"
Write-Output "SHA-256: $hash"

if (-not $KeepBuild) {
    Remove-Item -LiteralPath (Join-Path $releaseRoot "source") -Recurse -Force
    Remove-Item -LiteralPath (Join-Path $releaseRoot "dist") -Recurse -Force
    Remove-Item -LiteralPath (Join-Path $releaseRoot "work") -Recurse -Force
    Remove-Item -LiteralPath (Join-Path $releaseRoot "runtime-data") -Recurse -Force -ErrorAction SilentlyContinue
}
