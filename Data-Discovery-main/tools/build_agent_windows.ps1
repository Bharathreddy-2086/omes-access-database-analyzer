param(
    [string]$CertificateThumbprint,
    [string]$PythonPath,
    [switch]$AllowUnsignedForDevelopment
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $PythonPath) { $PythonPath = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $PythonPath) { throw 'Python 3.12 is required to build the Windows agent.' }
$python = $PythonPath
& $python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)"
if ($LASTEXITCODE -ne 0) { throw 'Use Python 3.12 or newer to build the agent.' }
& $python -m pip install PyInstaller==6.22.3
if ($LASTEXITCODE -ne 0) { throw 'Could not install the pinned PyInstaller version.' }

Push-Location $root
try {
    & $python -m PyInstaller omes-agent.spec --clean --noconfirm
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed to build omes-agent.exe' }

    $agentExe = Join-Path $root 'dist\omes-agent.exe'
    if (-not (Test-Path $agentExe)) { throw 'PyInstaller did not create dist\omes-agent.exe' }
    if ($AllowUnsignedForDevelopment) {
        Write-Warning 'Building an unsigned development package. Do not distribute it to production customers.'
    } else {
        if (-not $CertificateThumbprint) {
            throw 'Production builds require -CertificateThumbprint for Authenticode signing.'
        }
        $normalizedThumbprint = $CertificateThumbprint.Replace(' ', '').ToUpperInvariant()
        $certificate = Get-ChildItem "Cert:\CurrentUser\My\$normalizedThumbprint" -ErrorAction SilentlyContinue
        if (-not $certificate -or -not $certificate.HasPrivateKey) {
            throw 'The requested code-signing certificate with private key was not found.'
        }
        $signature = Set-AuthenticodeSignature -FilePath $agentExe -Certificate $certificate `
            -TimestampServer 'http://timestamp.digicert.com'
        if ($signature.Status -ne 'Valid') { throw "Authenticode signing failed: $($signature.Status)" }
    }

    $stage = Join-Path $env:TEMP ("omes-agent-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        Copy-Item $agentExe (Join-Path $stage 'omes-agent.exe')
        Copy-Item (Join-Path $PSScriptRoot 'install_agent_windows.ps1') $stage
        Copy-Item (Join-Path $PSScriptRoot 'update_agent_windows.ps1') $stage
        Copy-Item (Join-Path $PSScriptRoot 'agent-config.example.json') $stage
        if (-not $AllowUnsignedForDevelopment) {
            foreach ($scriptName in @('install_agent_windows.ps1', 'update_agent_windows.ps1')) {
                $scriptPath = Join-Path $stage $scriptName
                $scriptSignature = Set-AuthenticodeSignature -FilePath $scriptPath -Certificate $certificate `
                    -TimestampServer 'http://timestamp.digicert.com'
                if ($scriptSignature.Status -ne 'Valid') {
                    throw "Authenticode signing failed for $scriptName`: $($scriptSignature.Status)"
                }
            }
        }
        $package = Join-Path $root 'dist\omes-agent-windows.zip'
        Compress-Archive -Path (Join-Path $stage '*') -DestinationPath $package -Force
        Write-Host "Agent package created: $package"
    } finally {
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
} finally {
    Pop-Location
}