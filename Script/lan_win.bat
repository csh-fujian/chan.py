@echo off
REM ============================================================================
REM lan_win.bat -- Windows LAN mode launcher (delegates to Script\lan_win.sh)
REM
REM Usage:
REM   Script\lan_win.bat
REM   Script\lan_win.bat --host 192.168.1.50 --token <token>
REM   Script\lan_win.bat --no-start
REM
REM Keep this file ASCII-only with CRLF line endings: cmd.exe mis-parses batch
REM files that mix multi-byte UTF-8 text with chcp 65001.
REM ============================================================================

setlocal
set "BASH="

if not exist "%~dp0lan_win.sh" (
    echo [lan_win] Script\lan_win.sh not found next to this file.
    exit /b 1
)

REM 1) Known Git for Windows locations
for %%P in (
    "%ProgramFiles%\Git\bin\bash.exe"
    "%ProgramFiles%\Git\usr\bin\bash.exe"
    "%ProgramW6432%\Git\bin\bash.exe"
    "%ProgramFiles(x86)%\Git\bin\bash.exe"
    "%LOCALAPPDATA%\Programs\Git\bin\bash.exe"
) do (
    if not defined BASH if exist %%~P set "BASH=%%~P"
)

REM 2) Fallback: scan PATH, accepting only a Git Bash that really exists.
REM    - rejects WSL's C:\Windows\System32\bash.exe (it cannot run Script\lan_win.sh)
REM    - rejects banner noise on the child's stdout (e.g. a cmd AutoRun
REM      "Active code page" line), which a bare `for /f` would happily capture
if not defined BASH (
    for /f "delims=" %%i in ('where bash 2^>nul') do (
        if not defined BASH call :try_bash "%%i"
    )
)

if not defined BASH (
    echo [lan_win] Git Bash not found. Install Git for Windows, or run:
    echo [lan_win]   bash Script/lan_win.sh
    exit /b 1
)

set "SCRIPT=%~dp0lan_win.sh"
set "SCRIPT=%SCRIPT:\=/%"
"%BASH%" "%SCRIPT%" %*
exit /b %errorlevel%

:try_bash
if defined BASH goto :eof
if not exist "%~1" goto :eof
echo "%~1" | findstr /i /c:"git" >nul || goto :eof
"%~1" --version 2>nul | findstr /i /c:"msys" /c:"mingw" /c:"cygwin" >nul || goto :eof
set "BASH=%~1"
goto :eof
