<#
.SYNOPSIS
    Startar Blocket Sniper (1x gather över alla modeller -> oändlig find-deals-loop).
    Håller Windows vaken medan skriptet körs och återställer viloläget vid avslut.
#>

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$pythonExe = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pythonExe)) {
    Write-Host "FEL: Hittar inte $pythonExe. Kontrollera att .venv finns." -ForegroundColor Red
    exit 1
}

# Läs in User-miljövariabler om de saknas i den aktuella terminalen
foreach ($varName in @("GEMINI_API_KEY", "GOOGLE_API_KEY", "DISCORD_WEBHOOK_URL")) {
    $currentVal = [Environment]::GetEnvironmentVariable($varName, "Process")
    if ([string]::IsNullOrWhiteSpace($currentVal)) {
        $userVal = [Environment]::GetEnvironmentVariable($varName, "User")
        if (-not [string]::IsNullOrWhiteSpace($userVal)) {
            [Environment]::SetEnvironmentVariable($varName, $userVal, "Process")
        }
    }
}

$hasGemini = -not [string]::IsNullOrWhiteSpace($env:GEMINI_API_KEY) -or -not [string]::IsNullOrWhiteSpace($env:GOOGLE_API_KEY)
$hasDiscord = -not [string]::IsNullOrWhiteSpace($env:DISCORD_WEBHOOK_URL)

Write-Host "=== Blocket Sniper (Göteborg + Halland) ===" -ForegroundColor Cyan
Write-Host "Gemini API-nyckel: $(if ($hasGemini) { 'OK' } else { 'SAKNAS (fallback utan AI)' })"
Write-Host "Discord Webhook:   $(if ($hasDiscord) { 'OK' } else { 'SAKNAS (inga notiser skickas)' })"
Write-Host "Tryck Ctrl+C när som helst för att avbryta.`n"

# Förhindra att Windows går i viloläge under körning (skärmen får fortfarande släckas)
Add-Type -TypeDefinition @"
using System.Runtime.InteropServices;
public static class SleepGuard {
    [DllImport("kernel32.dll")]
    private static extern uint SetThreadExecutionState(uint esFlags);
    public static uint PreventSleep() { return SetThreadExecutionState(0x80000001u); }
    public static uint AllowSleep()   { return SetThreadExecutionState(0x80000000u); }
}
"@

$models = @(
    "iPhone 12",
    "iPhone 13",
    "iPhone 14",
    "iPhone 15",
    "iPhone 16",
    "iPhone 17",
    "iPhone SE"
)

$reportsDir = Join-Path $PSScriptRoot "reports"
if (-not (Test-Path $reportsDir)) {
    New-Item -ItemType Directory -Path $reportsDir | Out-Null
}
$httpProc = $null

try {
    [SleepGuard]::PreventSleep() | Out-Null
    Write-Host "[Viloläge] Windows hålls vaket medan skriptet körs." -ForegroundColor DarkGray

    # Starta Tailscale-bunden HTTP-server för reports/ om Tailscale är aktivt
    $tailscaleIp = $null
    $tailscaleExe = $null
    $tsCmd = Get-Command "tailscale" -ErrorAction SilentlyContinue
    if ($tsCmd) {
        $tailscaleExe = $tsCmd.Source
    } elseif (Test-Path "$env:ProgramFiles\Tailscale\tailscale.exe") {
        $tailscaleExe = "$env:ProgramFiles\Tailscale\tailscale.exe"
    }

    if ($tailscaleExe) {
        $tailscaleIp = ((& $tailscaleExe ip -4 2>$null) | Select-Object -First 1)
    }
    if (-not $tailscaleIp -or ($tailscaleIp.Trim() -notmatch '^\d{1,3}(\.\d{1,3}){3}$')) {
        $tailscaleIp = (Get-NetIPAddress -InterfaceAlias "*Tailscale*" -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty IPAddress)
    }

    if ($tailscaleIp -and ($tailscaleIp.Trim() -match '^\d{1,3}(\.\d{1,3}){3}$')) {
        $tailscaleIp = $tailscaleIp.Trim()
        $httpProc = Start-Process -FilePath $pythonExe `
            -ArgumentList "-m", "http.server", "8000", "--bind", $tailscaleIp, "--directory", $reportsDir `
            -PassThru -WindowStyle Hidden
        Start-Sleep -Milliseconds 300
        if (-not $httpProc.HasExited) {
            Write-Host "[Reports]  Webbserver igång: http://${tailscaleIp}:8000/" -ForegroundColor Cyan
        } else {
            $httpProc = $null
            Write-Host "[Reports]  Kunde inte binda port 8000 på $tailscaleIp (kanske redan igång?)." -ForegroundColor Yellow
        }
    } else {
        Write-Host "[Reports]  Tailscale IP hittades inte - fortsätter utan fjärr-HTTP-server." -ForegroundColor DarkGray
    }

    # ------------------------------------------------------------------
    # FAS 1: En full gather-runda för att synka databasen vid uppstart
    # ------------------------------------------------------------------
    Write-Host "`n--- FAS 1: Startar initial gather-runda ---" -ForegroundColor Yellow
    for ($i = 0; $i -lt $models.Count; $i++) {
        $model = $models[$i]
        Write-Host "`n[$(Get-Date -Format 'HH:mm:ss')] Gather: $model" -ForegroundColor Green
        & $pythonExe main.py gather --model $model --pages 100
        if ($LASTEXITCODE -ne 0) {
            Write-Host "Varning: gather avslutades med kod $LASTEXITCODE för $model." -ForegroundColor Yellow
        }

        if ($i -lt ($models.Count - 1)) {
            $pause = Get-Random -Minimum 5 -Maximum 11
            Write-Host "Pausar ${pause}s innan nästa modell..." -ForegroundColor DarkGray
            Start-Sleep -Seconds $pause
        }
    }

    # ------------------------------------------------------------------
    # FAS 2: Oändlig find-deals-loop
    # ------------------------------------------------------------------
    Write-Host "`n--- FAS 2: Övergår till kontinuerlig find-deals ---" -ForegroundColor Yellow
    $round = 1
    while ($true) {
        Write-Host "`n=== Varv #$round startar ($(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')) ===" -ForegroundColor Cyan
        for ($i = 0; $i -lt $models.Count; $i++) {
            $model = $models[$i]
            Write-Host "`n[$(Get-Date -Format 'HH:mm:ss')] Find-deals: $model" -ForegroundColor Green
            & $pythonExe main.py find-deals --model $model --pages 100
            if ($LASTEXITCODE -ne 0) {
                Write-Host "Varning: find-deals avslutades med kod $LASTEXITCODE för $model." -ForegroundColor Yellow
            }

            if ($i -lt ($models.Count - 1)) {
                $modelPause = Get-Random -Minimum 2 -Maximum 6
                Start-Sleep -Seconds $modelPause
            }
        }

        $roundPause = Get-Random -Minimum 45 -Maximum 76
        Write-Host "`n[$(Get-Date -Format 'HH:mm:ss')] Varv #$round klart. Väntar ${roundPause}s innan nästa varv..." -ForegroundColor DarkGray
        Start-Sleep -Seconds $roundPause
        $round++
    }
}
finally {
    if ($httpProc -and -not $httpProc.HasExited) {
        Stop-Process -Id $httpProc.Id -Force -ErrorAction SilentlyContinue
        Write-Host "`n[Reports]  Webbserver stoppad." -ForegroundColor DarkGray
    }
    [SleepGuard]::AllowSleep() | Out-Null
    Write-Host "[Viloläge] Återställt till normalt. Avslutat." -ForegroundColor DarkGray
}
