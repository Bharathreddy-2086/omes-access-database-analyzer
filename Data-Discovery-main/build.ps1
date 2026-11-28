# build.ps1 — Builds omes.exe and assembles the distributable package
# Run from: d:\OM\omes-portable
# Requires: Python 3.11+ on PATH  (https://www.python.org/downloads/)

$ErrorActionPreference = 'Stop'
$root    = $PSScriptRoot
$distDir = Join-Path $root 'dist\omes-release'

# Use system Python
$python = (Get-Command python  -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = (Get-Command python3 -ErrorAction SilentlyContinue).Source }
if (-not $python) { throw "System Python not found. Install from https://www.python.org/downloads/" }
Write-Host "Using Python: $python" -ForegroundColor Gray

Write-Host "=== Step 1: Install dependencies ===" -ForegroundColor Cyan
& $python -m pip install pyinstaller fastapi uvicorn pydantic anyio starlette h11 click --quiet
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

Write-Host "=== Step 2: Build omes.exe ===" -ForegroundColor Cyan
Set-Location $root
& $python -m PyInstaller omes.spec --clean --noconfirm
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

Write-Host "=== Step 3: Assemble release folder ===" -ForegroundColor Cyan
if (Test-Path $distDir) { Remove-Item $distDir -Recurse -Force }
New-Item -ItemType Directory -Path $distDir | Out-Null

# 1. The compiled exe
Copy-Item (Join-Path $root 'dist\omes.exe') $distDir

# 2. Java runtime (needed for subprocess calls to java.exe)
Copy-Item (Join-Path $root 'runtime\java') (Join-Path $distDir 'runtime\java') -Recurse

# 3. JARs copied NEXT TO the exe (NOT bundled inside — PyInstaller can't compress JARs)
$javaAppDir = Join-Path $distDir 'app\java\lib'
New-Item -ItemType Directory -Path $javaAppDir -Force | Out-Null
Copy-Item (Join-Path $root 'app\java\poc-tool.jar')      (Join-Path $distDir 'app\java')
Copy-Item (Join-Path $root 'app\java\lib\jackcess.jar')  $javaAppDir

# 4. Output folder (writable by the app at runtime)
New-Item -ItemType Directory -Path (Join-Path $distDir 'app\output') -Force | Out-Null
Copy-Item (Join-Path $root 'AWS_DEPLOYMENT.md') $distDir

# 5. README
@"
OMES Access Estate Review
=========================

Double-click omes.exe  — or run from PowerShell:

	.\omes.exe
	.\omes.exe --port 9090 --no-browser

Sign in at http://127.0.0.1:8080/, then enter a folder in Discovery Jobs.
The local development trial is 24 hours and allows up to two database files.
Local trial checks are not tamper-proof; see AWS_DEPLOYMENT.md for hosted licensing.
Press Ctrl+C in the console window to stop.

Requirements: Windows 10/11 x64. No Python or Java installation needed.
"@ | Set-Content (Join-Path $distDir 'README.txt')

Write-Host ""
Write-Host "=== Build complete ===" -ForegroundColor Green
Write-Host "Output: $distDir"
Write-Host ""
Write-Host "Release contents:"
Get-ChildItem $distDir | Select-Object Name, Length
