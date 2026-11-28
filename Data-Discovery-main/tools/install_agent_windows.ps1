param(
    [Parameter(Mandatory = $true)]
    [string]$AgentPackage,
    [Parameter(Mandatory = $true)]
    [string]$RunAsAccount,
    [string]$InstallDirectory = 'C:\Program Files\OMES Agent',
    [string]$DataDirectory = 'C:\ProgramData\OMES Agent',
    [string]$ExpectedSignerThumbprint,
    [switch]$AllowUnsignedForDevelopment,
    [switch]$PrepareOnly
)

$ErrorActionPreference = 'Stop'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this installer from an elevated PowerShell session.'
}
if (-not $AllowUnsignedForDevelopment) {
    if (-not $ExpectedSignerThumbprint) { throw 'Production installation requires -ExpectedSignerThumbprint.' }
    $scriptSignature = Get-AuthenticodeSignature -FilePath $PSCommandPath
    if ($scriptSignature.Status -ne 'Valid' -or
        $scriptSignature.SignerCertificate.Thumbprint -ne $ExpectedSignerThumbprint.Replace(' ', '').ToUpperInvariant()) {
        throw 'Installer script signature is invalid or does not match the expected publisher.'
    }
}

$sourceExe = Join-Path $AgentPackage 'omes-agent.exe'
$configPath = Join-Path $DataDirectory 'agent.json'
$taskName = 'OMES Access Scan Agent'
if (-not (Test-Path $sourceExe)) {
    throw 'Agent package is missing omes-agent.exe.'
}
if (-not (Test-Path $DataDirectory)) {
    New-Item -ItemType Directory -Path $DataDirectory -Force | Out-Null
}
$systemRule = 'NT AUTHORITY\SYSTEM:(OI)(CI)(F)'
$adminRule = 'BUILTIN\Administrators:(OI)(CI)(F)'
$dataAccountRule = "${RunAsAccount}:(OI)(CI)(M)"
& icacls $DataDirectory /inheritance:r /grant:r $systemRule $adminRule $dataAccountRule | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not secure the agent configuration directory.' }
if ($PrepareOnly) {
    Write-Host "Secured $DataDirectory. Save the one-time agent configuration as $configPath, then run this installer again without -PrepareOnly."
    exit 0
}
if (-not (Test-Path $configPath)) {
    throw "Create the agent configuration at $configPath before installing the task."
}
if (Test-Path $InstallDirectory) {
    throw "Install directory already exists: $InstallDirectory. Remove the old version using your change procedure first."
}

$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
if (-not $config.server_url.StartsWith('https://')) {
    throw 'The Windows agent requires an HTTPS OMES server URL.'
}
if (-not $config.token -or $config.token.Length -lt 32) {
    throw 'Agent bearer token is missing or too short.'
}
if (-not (Get-Command java.exe -ErrorAction SilentlyContinue)) {
    throw 'Java 17 must be installed and available on the system PATH.'
}

if (-not $AllowUnsignedForDevelopment) {
    $signature = Get-AuthenticodeSignature -FilePath $sourceExe
    if ($signature.Status -ne 'Valid' -or
        $signature.SignerCertificate.Thumbprint -ne $ExpectedSignerThumbprint.Replace(' ', '').ToUpperInvariant()) {
        throw 'Agent Authenticode signature is invalid or does not match the expected publisher.'
    }
}

$credential = Get-Credential -UserName $RunAsAccount -Message 'Enter the dedicated OMES agent account credential'
New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $DataDirectory 'logs') -Force | Out-Null
Copy-Item -LiteralPath $sourceExe -Destination (Join-Path $InstallDirectory 'omes-agent.exe')

$accountRule = "${RunAsAccount}:(OI)(CI)(RX)"
& icacls $InstallDirectory /inheritance:r /grant:r $systemRule $adminRule $accountRule | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not secure the agent installation directory.' }

$configAccountRule = "${RunAsAccount}:(R)"
& icacls $configPath /inheritance:r /grant:r 'NT AUTHORITY\SYSTEM:(F)' `
    'BUILTIN\Administrators:(F)' $configAccountRule | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not restrict the agent token file permissions.' }

$agentExecutable = Join-Path $InstallDirectory 'omes-agent.exe'
$action = New-ScheduledTaskAction -Execute $agentExecutable `
    -Argument "--config `"$configPath`"" -WorkingDirectory $InstallDirectory
$trigger = New-ScheduledTaskTrigger -AtStartup
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $RunAsAccount -LogonType Password -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -RestartCount 10 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero)
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $taskPrincipal -Settings $settings
$password = $credential.GetNetworkCredential().Password
if ($credential.UserName -ine $RunAsAccount) {
    throw 'Credential username must match -RunAsAccount.'
}
Register-ScheduledTask -TaskName $taskName -InputObject $task `
    -User $credential.UserName -Password $password -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Installed and started '$taskName'. Confirm its account has read-only access to the configured Access folders."