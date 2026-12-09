@echo off
chcp 65001 >nul
title Blocket Sniper
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_sniper.ps1"
if errorlevel 1 (
    echo.
    echo Blocket Sniper avslutades med ett fel. Tryck valfri tangent...
    pause >nul
)
