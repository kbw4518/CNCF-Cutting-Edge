param(
    [string]$Proxy = 'http://127.0.0.1:7897',
    [switch]$Notify
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

function Send-RadarNotification {
    param([int]$ExitCode)
    if (-not $Notify) { return }
    try {
        $pythonw = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
        if (-not (Test-Path -LiteralPath $pythonw)) { $pythonw = Join-Path $PSScriptRoot '.venv\Scripts\python.exe' }
        & $pythonw (Join-Path $PSScriptRoot 'run_scheduled.pyw') --notify-last $ExitCode
    } catch {
        Write-Host "Notification skipped: $($_.Exception.Message)"
    }
}
$radarPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $radarPython)) { throw 'Run start.cmd once to install dependencies.' }
$radarSite = 'http://127.0.0.1:8765'
$radarStatus = $null
try { $radarStatus = Invoke-RestMethod -Uri "$radarSite/api/status" -TimeoutSec 5 } catch { }
if ($radarStatus -and $radarStatus.next_run -and $null -ne $radarStatus.rankings -and $null -ne $radarStatus.ai) {
    $radarWasCollecting = $radarStatus.running
    $previousRun = $radarStatus.last_run.started
    while ($radarStatus.running -or $radarStatus.ai.running -or $radarStatus.library.running -or $radarStatus.rankings.running) {
        Start-Sleep -Seconds 5
        $radarStatus = Invoke-RestMethod -Uri "$radarSite/api/status" -TimeoutSec 20
    }
    if ([DateTimeOffset]::Now -ge [DateTimeOffset]::Parse($radarStatus.next_run)) {
        # Keep newly discovered conference sources in the running website.
        $radarPage = Invoke-WebRequest -Uri "$radarSite/" -UseBasicParsing -SessionVariable radarSession -TimeoutSec 30
        $radarMatch = [regex]::Match($radarPage.Content, 'name="csrf" value="([A-Za-z0-9_-]+)"')
        if (-not $radarMatch.Success) { throw 'Cannot read the local website form token.' }
        $null = Invoke-WebRequest -Uri "$radarSite/collect" -Method Post -WebSession $radarSession -UseBasicParsing -Body @{ csrf = $radarMatch.Groups[1].Value; due_only = '1' } -TimeoutSec 30
        do {
            $radarStatus = Invoke-RestMethod -Uri "$radarSite/api/status" -TimeoutSec 20
            if ($radarStatus.running) { Start-Sleep -Seconds 5 }
        } while ($radarStatus.running)
        if ($radarStatus.last_run.started -eq $previousRun -and [DateTimeOffset]::Now -ge [DateTimeOffset]::Parse($radarStatus.next_run)) {
            throw 'The local website did not start the due collection.'
        }
    }
    if (-not $radarWasCollecting -and $radarStatus.last_run.started -eq $previousRun) {
        @{ status = 'skipped'; next_run = $radarStatus.next_run } | ConvertTo-Json
        exit 0
    }
    $radarStatus.last_run | ConvertTo-Json -Depth 8
    $code = if ($radarStatus.last_run.status -in @('ok', 'partial')) { 0 } else { 1 }
    Send-RadarNotification -ExitCode $code
    exit $code
}
$radarArguments = @()
if ($Proxy) {
    $radarProxyUri = [uri]$Proxy
    $radarClient = [System.Net.Sockets.TcpClient]::new()
    try {
        if ($radarClient.ConnectAsync($radarProxyUri.Host, $radarProxyUri.Port).Wait(800) -and $radarClient.Connected) {
            $radarArguments += @('--proxy', $Proxy)
        }
    } catch {
        Write-Host 'Local proxy unavailable; using existing network settings.'
    } finally { $radarClient.Dispose() }
}
$env:PYTHONUTF8 = '1'
if (-not $env:RADAR_EVAL_WORKERS) { $env:RADAR_EVAL_WORKERS = '3' }
& $radarPython -m radar @radarArguments daily
$code = $LASTEXITCODE
Send-RadarNotification -ExitCode $code
exit $code
