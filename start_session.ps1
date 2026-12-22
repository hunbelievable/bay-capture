# GSPro session startup
# Launches both log collectors (GSPro 4, and older versions), round file collector, projector, wire_collector, dashboard API,
# iPad server and floor capture.
#
# Run this before teeing off. Leave all the windows open during play.
# The collector always reads from the beginning of the current log and resumes
# from its last position after a restart -- no duplicates, no missed lines.
# Never close the collector window mid-session; lines written while it is down
# are permanently lost from raw_events.

# Paths and ports come from config.toml (see config.example.toml), like the services.
$ProjectDir = $PSScriptRoot
Push-Location $ProjectDir
$LogBase    = (python sim_config.py --get paths.gspro_data)
$ApiPort    = [int](python sim_config.py --get ports.api)
$OpsDir     = Join-Path (Split-Path $ProjectDir -Parent) "bay-ops"
$LanIp      = (python (Join-Path $OpsDir "health.py") --lan-ip)
Pop-Location

Write-Host ""
Write-Host "=== GSPro Session Startup ===" -ForegroundColor Cyan

# 1. Both log collectors run, one per build's log: which build is in play cannot be
#    known before GSPro starts, and guessing from the newest log picks the last
#    build used. The collector for the other build just waits on its log.

# 2. Stop any existing API server on its port
$existing = Get-NetTCPConnection -LocalPort $ApiPort -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    $existing | Select-Object -ExpandProperty OwningProcess | Sort-Object -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 400
    Write-Host "Stopped previous API server" -ForegroundColor Gray
}

# 3. Launch the processes in visible windows
Write-Host ""
Write-Host "Starting processes..." -ForegroundColor White

# CPU logger: per-process CPU share every 5 s -> logs\cpu\ (what's using the CPU during a
# round). Report afterwards: python ..\bay-ops\cpu_logger.py --report logs\cpu\<file>.csv
Start-Process python `
    -ArgumentList @((Join-Path $OpsDir "cpu_logger.py")) `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Minimized

# Collectors: lossless raw capture (no parsing), GSPro 4 and older versions
foreach ($collectorScript in @("mcp\collector.py", "mcp\collector_beta.py")) {
    Start-Process python `
        -ArgumentList @($collectorScript) `
        -WorkingDirectory $ProjectDir `
        -WindowStyle Normal
}

# Round file collector: snapshots currentRound.dat / Settings.vgs (player names,
# GSPro's own per-shot records, rotation style). GSPro overwrites these files, so
# like the log they can only be captured live.
Start-Process python `
    -ArgumentList @("mcp\round_file_collector.py") `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Normal

# HUD collector: the lie slope and wind strips off GSPro's screen ([hud] in
# config.toml). Nothing else records them, so like the log they are live only.
Start-Process python `
    -ArgumentList @("mcp\hud_collector.py") `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Normal

# Projector: reads raw_events / raw_events_beta, writes structured tables
Start-Process python `
    -ArgumentList @("mcp\projector.py") `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Normal

# Wire collector: Open Connect loopback capture for club data
Start-Process python `
    -ArgumentList @("mcp\wire_collector.py") `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Normal

# Dashboard API
Start-Process python `
    -ArgumentList @("dashboard\api.py") `
    -WorkingDirectory $ProjectDir `
    -WindowStyle Normal

# TV picture, iPad remote and floor projection: sibling repos, each its own process
# (the Ops launcher, bay-ops\start_managed.bat, is the one that follows [services.external]).
foreach ($svc in @(@("bay-scoreboard", "scoreboard_server.py"), @("bay-tv", "tv_server.py"), @("bay-remote", "ipad_server.py"), @("bay-floor", "floor_server.py"))) {
    Start-Process python `
        -ArgumentList @($svc[1]) `
        -WorkingDirectory (Join-Path (Split-Path $ProjectDir -Parent) $svc[0]) `
        -WindowStyle Normal
}

Write-Host ""
Write-Host "All eleven processes started (CPU logger minimized)." -ForegroundColor Green
Write-Host "Dashboard -> http://localhost:$(python sim_config.py --get ports.scoreboard)"
Write-Host "iPad     -> http://${LanIp}:$(python sim_config.py --get ports.ipad)/"
Write-Host ""
Write-Host "Keep all console windows open while you play." -ForegroundColor Gray
Write-Host "To rebuild projections after a parser change: python mcp\projector.py --replay" -ForegroundColor Gray
Write-Host ""
