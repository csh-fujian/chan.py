@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
REM ============================================================================
REM lan_win.bat -- Windows LAN mode launcher (delegates to Script/lan_win.sh)
REM
REM Usage:
REM   Script\lan_win.bat
REM   Script\lan_win.bat --host 192.168.1.50 --token <token>
REM   Script\lan_win.bat --no-start
REM ============================================================================

set "BASH="
for %%P in (
    "%ProgramFiles%\Git\bin\bash.exe"
    "%ProgramFiles(x86)%\Git\bin\bash.exe"
    "%LOCALAPPDATA%\Programs\Git\bin\bash.exe"
) do (
    if not defined BASH if exist %%~P set "BASH=%%~P"
)
if not defined BASH (
    for /f "delims=" %%i in ('where bash 2^>nul') do if not defined BASH set "BASH=%%i"
)
if not defined BASH (
    echo [lan_win] 未找到 Git Bash，请先安装 Git for Windows后重试
    exit /b 1
)

set "SCRIPT=%~dp0lan_win.sh"
set "SCRIPT=%SCRIPT:\=/%"
"%BASH%" "%SCRIPT%" %*
exit /b %errorlevel%
