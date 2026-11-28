param(
    [Parameter(Mandatory = $true)]
    [string]$AgentPackage,
    [string]$ExpectedSignerThumbprint,
    [string]$InstallDirectory = 'C:\Program Files\OMES Agent',
    [switch]$AllowUnsignedForDevelopment
)

$ErrorActionPreference = 'Stop'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this updater from an elevated PowerShell session.'
}
if (-not $AllowUnsignedForDevelopment) {
    if (-not $ExpectedSignerThumbprint) { throw 'Production updates require -ExpectedSignerThumbprint.' }
    $scriptSignature = Get-AuthenticodeSignature -FilePath $PSCommandPath
    if ($scriptSignature.Status -ne 'Valid' -or
        $scriptSignature.SignerCertificate.Thumbprint -ne $ExpectedSignerThumbprint.Replace(' ', '').ToUpperInvariant()) {
        throw 'Updater script signature is invalid or does not match the expected publisher.'
    }
}

$sourceExe = Join-Path $AgentPackage 'omes-agent.exe'
$targetExe = Join-Path $InstallDirectory 'omes-agent.exe'
$taskName = 'OMES Access Scan Agent'
if (-not (Test-Path $sourceExe) -or -not (Test-Path $targetExe)) {
    throw 'Agent package or existing installation is missing.'
}
if (-not $AllowUnsignedForDevelopment) {
    $signature = Get-AuthenticodeSignature -FilePath $sourceExe
    if ($signature.Status -ne 'Valid' -or
        $signature.SignerCertificate.Thumbprint -ne $ExpectedSignerThumbprint.Replace(' ', '').ToUpperInvariant()) {
        throw 'Agent Authenticode signature is invalid or does not match the expected publisher.'
    }
}

$backupExe = "$targetExe.previous"
$stagedExe = "$targetExe.new"
$wasRunning = (Get-ScheduledTask -TaskName $taskName -ErrorAction Stop).State -eq 'Running'
try {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Copy-Item -LiteralPath $targetExe -Destination $backupExe -Force
    Copy-Item -LiteralPath $sourceExe -Destination $stagedExe -Force
    Move-Item -LiteralPath $stagedExe -Destination $targetExe -Force
    Start-ScheduledTask -TaskName $taskName
    Remove-Item -LiteralPath $backupExe -Force
    Write-Host 'OMES agent update installed. The enrollment token and local root configuration were preserved.'
} catch {
    if (Test-Path $backupExe) {
        Copy-Item -LiteralPath $backupExe -Destination $targetExe -Force
        if ($wasRunning) { Start-ScheduledTask -TaskName $taskName }
    }
    throw
} finally {
    if (Test-Path $stagedExe) { Remove-Item -LiteralPath $stagedExe -Force }
}