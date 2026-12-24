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

REM 1) Git for Windows registry (installer records InstallPath; may be on D: etc.)
call :query_reg_root "HKLM\SOFTWARE\GitForWindows"
if not defined BASH call :query_reg_root "HKCU\SOFTWARE\GitForWindows"
if not defined BASH call :query_reg_root "HKLM\SOFTWARE\WOW6432Node\GitForWindows"

REM 2) Known default locations (all letters, since Git is often installed off C:)
if not defined BASH call :scan_common_drives

REM 3) Derive root from `where git` (cmd\git.exe / bin / ucrt64\bin / mingw64\bin)
if not defined BASH (
    for /f "delims=" %%i in ('where git 2^>nul') do call :try_git_exe "%%i"
)

REM 4) PATH fallback: accept only a Git/MSYS/Cygwin bash (rejects WSL System32 bash
REM    and banner noise such as a cmd AutoRun "Active code page" line)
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

:query_reg_root
if defined BASH goto :eof
for /f "tokens=2,*" %%A in ('reg query "%~1" /v InstallPath 2^>nul ^| findstr /i "InstallPath"') do (
    if not defined BASH call :try_git_root "%%B"
)
goto :eof

:scan_common_drives
for %%D in (C D E F G) do call :try_drive %%D
goto :eof

:try_drive
if defined BASH goto :eof
set "DRV=%~1"
if not defined BASH call :try_git_root "%DRV%:\Program Files\Git"
if not defined BASH call :try_git_root "%DRV%:\Program Files (x86)\Git"
if not defined BASH call :try_git_root "%DRV%:\Git"
goto :eof

:try_git_exe
if defined BASH goto :eof
for %%U in ("%~dp1." "%~dp1.." "%~dp1..\.." "%~dp1..\..\..") do (
    if not defined BASH call :try_git_root "%%~fU"
)
goto :eof

:try_git_root
if defined BASH goto :eof
if exist "%~1\bin\bash.exe" call :try_bash "%~1\bin\bash.exe"
if not defined BASH if exist "%~1\usr\bin\bash.exe" call :try_bash "%~1\usr\bin\bash.exe"
goto :eof

:try_bash
if defined BASH goto :eof
if not exist "%~1" goto :eof
"%~1" --version 2>nul | findstr /i /c:"msys" /c:"mingw" /c:"cygwin" >nul || goto :eof
set "BASH=%~1"
goto :eof
