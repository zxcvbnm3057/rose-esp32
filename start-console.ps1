param(
    [string]$DeviceHost = $env:ROSE_DEVICE_HOST,
    [ValidateRange(1, 65535)][int]$DevicePort = $(if ($env:ROSE_DEVICE_PORT) { $env:ROSE_DEVICE_PORT } else { 8080 }),
    [ValidateRange(1, 65535)][int]$Port = 8000,
    [switch]$Offline
)

$ErrorActionPreference = 'Stop'
$console = Join-Path $PSScriptRoot 'console'
$platform = Join-Path $PSScriptRoot 'platform'
$localPython = Join-Path $PSScriptRoot '.conda\python.exe'
$runnerArgs = @()
if (Test-Path $localPython) {
    $runner = $localPython
} elseif (Get-Command conda -ErrorAction SilentlyContinue) {
    $runner = 'conda'
    $runnerArgs = @('run', '-n', 'homeassistant', '--no-capture-output', 'python')
} else {
    $runner = 'python'
}

& $runner @runnerArgs -c 'import fastapi, uvicorn, sqlalchemy, aiosqlite'
if ($LASTEXITCODE -ne 0) {
    throw 'Console Python environment is unavailable or missing dependencies. See deploy\README.md.'
}

Push-Location $console
try {
    if (!(Test-Path 'node_modules\.bin\vite.cmd')) {
        npm.cmd ci
        if ($LASTEXITCODE -ne 0) { throw 'Console npm ci failed.' }
    }
    npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw 'Console build failed.' }
} finally {
    Pop-Location
}

$names = 'ROSE_DEVICE_HOST', 'ROSE_DEVICE_PORT', 'ROSE_DEVICE_TOKEN', 'ROSE_CONSOLE_DIR'
$previous = @{}
foreach ($name in $names) { $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process') }

Push-Location $platform
try {
    if ($Offline) {
        $env:ROSE_DEVICE_HOST = ''
    } else {
        if ([string]::IsNullOrWhiteSpace($DeviceHost)) { $DeviceHost = Read-Host 'ESP32 hostname or IPv4' }
        if ([string]::IsNullOrWhiteSpace($DeviceHost)) { throw 'An ESP32 hostname or IPv4 is required.' }
        if (!$env:ROSE_DEVICE_TOKEN) {
            $secret = Read-Host 'ESP32 access token' -AsSecureString
            $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
            try { $env:ROSE_DEVICE_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
            finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr); $secret.Dispose() }
        }
        if ($env:ROSE_DEVICE_TOKEN -cnotmatch '\A[!-~]{1,64}\z') { throw 'Invalid ESP32 access token.' }
        $env:ROSE_DEVICE_HOST = $DeviceHost.Trim()
        $env:ROSE_DEVICE_PORT = [string]$DevicePort
    }
    $env:ROSE_CONSOLE_DIR = Join-Path $console 'dist'
    Write-Host "Rose Console: http://127.0.0.1:$Port/console/ (Ctrl+C to stop)"
    & $runner @runnerArgs -m uvicorn src.main:app --host 127.0.0.1 --port $Port
    if ($LASTEXITCODE -ne 0) { throw "Console server exited with code $LASTEXITCODE." }
} finally {
    foreach ($name in $names) { [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process') }
    Pop-Location
}
