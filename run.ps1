param(
    [string]$Proxy = "http://127.0.0.1:7897",
    [int]$Port = 8765,
    [switch]$NoSchedule,
    [switch]$Schedule
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$radarPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $radarPython)) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "Python environment setup failed. Install Python 3.11 or newer." }
}
$radarArgs = @()
if ($Proxy) {
    $radarProxyUri = [uri]$Proxy
    $radarClient = [System.Net.Sockets.TcpClient]::new()
    try {
        $radarConnect = $radarClient.ConnectAsync($radarProxyUri.Host, $radarProxyUri.Port)
        if ($radarConnect.Wait(800) -and $radarClient.Connected) {
            $env:HTTP_PROXY = $Proxy
            $env:HTTPS_PROXY = $Proxy
            $env:NO_PROXY = "localhost,127.0.0.1,::1"
            $radarArgs += @("--proxy", $Proxy)
            Write-Host "Using the local proxy."
        }
    } catch {
        Write-Host "Local proxy unavailable; using the existing network settings."
    } finally {
        $radarClient.Dispose()
    }
}
& $radarPython -c "import importlib.util, sys; sys.exit(0 if all(importlib.util.find_spec(name) for name in ('reader', 'flask', 'tzdata', 'pypdf')) else 1)"
if ($LASTEXITCODE -ne 0) {
    & $radarPython -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed. Check your network/proxy and retry." }
}
if (-not $env:RADAR_EVAL_WORKERS) { $env:RADAR_EVAL_WORKERS = "3" }
$radarArgs += @("serve", "--port", "$Port")
if ($NoSchedule) { $radarArgs += "--no-schedule" }
if ($Schedule) { $radarArgs += "--schedule" }
Write-Host "Research Radar: http://127.0.0.1:$Port"
Write-Host "Press Ctrl+C to stop the local website."
& $radarPython -m radar @radarArgs
exit $LASTEXITCODE
