param(
    [string[]]$EstateRoot,
    [int]$Port = 8080,
    [string]$BindAddress = "127.0.0.1"
)

$ErrorActionPreference = 'Stop'
$packageRoot = Split-Path $PSScriptRoot -Parent
$appRoot = Join-Path $packageRoot 'app'
$python = Join-Path $packageRoot 'runtime\python\python.exe'
$javaBin = Join-Path $packageRoot 'runtime\java\bin'

if ($env:OMES_ENV -ne 'production' -and $BindAddress -notin @('127.0.0.1', 'localhost', '::1')) {
    throw 'Development mode only listens on localhost; configure production auth before exposing it.'
}

if (-not (Test-Path $python)) { throw "Bundled Python runtime is missing: $python" }
if (-not (Test-Path (Join-Path $javaBin 'java.exe'))) { throw "Bundled Java runtime is missing: $javaBin" }
if (-not $EstateRoot -or $EstateRoot.Count -eq 0) {
    $EstateRoot = @((Join-Path $appRoot 'sample_estate'))
}

$roots = @()
foreach ($value in $EstateRoot) {
    $resolved = Resolve-Path -LiteralPath $value -ErrorAction Stop
    if (-not (Test-Path -LiteralPath $resolved.Path -PathType Container)) {
        throw "Estate root must be a directory: $value"
    }
    $roots += $resolved.Path
}

$rootList = $roots -join [IO.Path]::PathSeparator
$env:OMES_ALLOWED_ESTATE_ROOTS = $rootList
$env:OMES_FRONTEND_DIST = Join-Path $appRoot 'frontend\dist'
$env:PATH = "$javaBin;$env:PATH"

Set-Location $appRoot
Write-Host "Starting OMES. Sign in, then choose a folder from Discovery Jobs: $($roots -join ', ')"
Write-Host "Open http://127.0.0.1:$Port/"
& $python -m uvicorn review.api:app --app-dir $appRoot --host $BindAddress --port $Port
if ($LASTEXITCODE -ne 0) { throw "OMES exited with code $LASTEXITCODE" }